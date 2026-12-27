"""WS 上报独立于回包的有界缓冲。只在调度器繁忙时使用。"""

from __future__ import annotations

import asyncio
import contextvars
import json
import sqlite3
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any, TypeVar

from core.foundation.logging import SYSTEM, get_logger
from core.foundation.tasks import finish_before_cancel
from core.protocols.onebot.adapter import OneBotAdapter
from core.protocols.onebot.event import MessageEvent, OneBotEvent
from core.runtime.event_dispatcher import DispatchItem, EventDispatcher

log = get_logger(SYSTEM, 'WS 事件缓冲')
DEFAULT_BUFFER_BYTES = 8 * 1024 * 1024
DEFAULT_SPOOL_BYTES = 512 * 1024 * 1024
DEFAULT_BACKLOG = 65536
DEFAULT_REPLY_RESERVE = 4 * 1024 * 1024
_MAX_RESERVE_ITEMS = 4096
_BLOCKED_ACTION_GRACE = 1.0
_T = TypeVar('_T')


class _TemporaryStore:
    """连接只在串行的后台操作中访问。空文件名让 SQLite 创建并清理临时数据库。"""

    def __init__(self) -> None:
        self.db: sqlite3.Connection | None = None
        self.rows = 0

    def put(self, event: OneBotEvent) -> int:
        if self.db is None:
            db = sqlite3.connect('', isolation_level=None, check_same_thread=False)
            try:
                db.execute('PRAGMA cache_size=-1024')
                db.execute('CREATE TABLE backlog(id INTEGER PRIMARY KEY, body BLOB NOT NULL)')
            except BaseException:
                db.close()
                raise
            self.db = db
        # 规范化后部分顶层扩展字段与 _extra 引用同一对象，预算只计算一次。
        # 仅记录确实共享的键，防止同名扩展字段覆盖独立的标准字段。
        raw = event.raw_data
        shared = [key for key, value in (event.extra or {}).items() if key in raw and raw[key] is value]
        if shared:
            raw = raw.copy()
            for key in shared:
                raw[key] = None
        body = json.dumps((raw, shared), separators=(',', ':'), ensure_ascii=False).encode('utf-8', 'surrogatepass')
        row = self.db.execute('INSERT INTO backlog(body) VALUES(?)', (body,)).lastrowid
        assert row is not None
        self.rows += 1
        return row

    def take(self, row: int, kind: type[OneBotEvent]) -> OneBotEvent:
        assert self.db is not None
        body = self.db.execute('SELECT body FROM backlog WHERE id=?', (row,)).fetchone()[0]
        raw, shared = json.loads(body)
        for key in shared:
            raw[key] = raw['_extra'][key]
        # 入口已完成账号解析和消息规范化。避免换线后的别名映射改变原始归属。
        event = MessageEvent(raw, _normalized=True) if kind is MessageEvent else kind(raw)
        self.db.execute('DELETE FROM backlog WHERE id=?', (row,))
        self.rows -= 1
        if not self.rows:
            self.close()
        return event

    def close(self) -> None:
        if self.db is not None:
            self.db.close()
            self.db = None
            self.rows = 0


@dataclass(slots=True, eq=False)
class _Entry:
    item: DispatchItem
    ready: bool = False
    reserved: bool = False
    removed: bool = False


class WebSocketAdmission:
    """同一帧只申请一份容量，同时跟踪被它阻塞的各条 WS 连接。"""

    def __init__(self, owner, space: asyncio.Event) -> None:
        self.done = asyncio.Event()
        self._space = space
        self.owners: dict[object, Any] = {} if owner is None else {object(): owner}

    async def wait(self, owner) -> None:
        # 按等待者登记，取消一个等待者时不影响同连接上的其他等待者。
        reader = object()
        if owner is not None:
            self.owners[reader] = owner
            self._space.set()
        try:
            await self.done.wait()
        finally:
            self.owners.pop(reader, None)


class WebSocketBacklog:
    """同会话只允许队首进入调度器，不同会话轮转。回包无需取得事件调度名额。"""

    def __init__(self, dispatcher: EventDispatcher, adapter: OneBotAdapter) -> None:
        self._dispatcher = dispatcher
        self._adapter = adapter
        self._queues: OrderedDict[str, deque[_Entry]] = OrderedDict()
        self._store = _TemporaryStore()
        self._io = asyncio.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._write: asyncio.Future[int] | None = None
        self._empty = asyncio.Event()
        self._empty.set()
        self._space = asyncio.Event()
        self._scheduled: asyncio.Handle | None = None
        self._scan_left = 0
        self._min_size = 0
        self._closing = False
        self._count = self._memory = self._disk = self._rows = 0
        self._deferred = self._spilled = self._waiting = self._failed = 0
        self._abandoned = 0
        self._reserved = self._reserved_bytes = self._reserve_uses = 0
        self._io_errors = self._pressure_waits = self._unconfirmed = 0
        self._next_warning = 0.0
        self.configure({})

    def configure(self, settings: dict) -> None:
        self._memory_limit = max(1, int(settings.get('ws_buffer_bytes', DEFAULT_BUFFER_BYTES)))
        self._disk_limit = max(1, int(settings.get('ws_spool_bytes', DEFAULT_SPOOL_BYTES)))
        self._limit = max(1, int(settings.get('ws_max_buffered', DEFAULT_BACKLOG)))
        self._reserve_limit = max(1, int(settings.get('ws_reply_reserve_bytes', DEFAULT_REPLY_RESERVE)))
        self._space.set()
        self._notify()

    @property
    def stats(self) -> dict[str, int]:
        return {
            'ws_buffered': self._count,
            'ws_buffer_bytes': self._memory,
            'ws_spooled': self._rows,
            'ws_spool_bytes': self._disk,
            'ws_deferred': self._deferred,
            'ws_spilled': self._spilled,
            'ws_waiting': self._waiting,
            'ws_overflow': self._failed,
            'ws_abandoned': self._abandoned,
            'ws_buffer_limit': self._limit,
            'ws_buffer_limit_bytes': self._memory_limit,
            'ws_spool_limit_bytes': self._disk_limit,
            'ws_reply_reserved': self._reserved,
            'ws_reply_bytes': self._reserved_bytes,
            'ws_reply_limit_bytes': self._reserve_limit,
            'ws_reserve_uses': self._reserve_uses,
            'ws_spool_errors': self._io_errors,
            'ws_pressure_waits': self._pressure_waits,
            'ws_unconfirmed': self._unconfirmed,
        }

    def has_session(self, session: str) -> bool:
        return session in self._queues

    def admission(self, owner) -> WebSocketAdmission:
        return WebSocketAdmission(owner, self._space)

    async def submit(self, session: str, item: DispatchItem, admission: WebSocketAdmission) -> bool:
        if item.size > self._dispatcher.byte_limit:
            self._failed += 1
            return False
        entry = _Entry(item)
        queue = self._queues.setdefault(session, deque())
        previous = queue[-1] if queue and not queue[-1].ready else None
        queue.append(entry)
        self._empty.clear()
        self._dispatcher.on_capacity = self._notify
        disk_enabled = True
        waiting = False
        action_since: dict[object, float] = {}
        try:
            while True:
                if self._closing:
                    return False
                # 旧连接有尚未取得预算的帧时，新连接不能占用其最后一个空位。
                ordered = previous is None or previous.ready or previous.removed
                if ordered and self._count - self._reserved < self._limit:
                    if self._memory + item.size <= self._memory_limit:
                        self._count += 1
                        self._memory += item.size
                        self._ready(entry)
                        return True
                    if disk_enabled and self._disk + item.size <= self._disk_limit:
                        self._count += 1
                        self._disk += item.size
                        self._rows += 1
                        try:
                            return await finish_before_cancel(asyncio.create_task(self._spill(entry)))
                        except (sqlite3.Error, OSError, ValueError, RecursionError) as error:
                            self._report_io_error(error)
                            disk_enabled = False
                            continue

                # 超过单层预算的大帧也可等到调度器空闲后直接交接。
                if queue[0] is entry and self._dispatcher.try_submit(session, item, buffered=True):
                    queue.popleft()
                    entry.ready = True
                    if not queue:
                        del self._queues[session]
                    self._notify()
                    return True

                # 换线后，新旧连接可能同时等待这一帧。任意一条需要读回包时只预留一份容量。
                blocked = {reader: ws for reader, ws in admission.owners.items() if self._adapter.has_pending_actions(ws)}
                if blocked:
                    if ordered and self._reserved < _MAX_RESERVE_ITEMS and self._reserved_bytes + item.size <= self._reserve_limit:
                        self._count += 1
                        self._reserved += 1
                        self._reserved_bytes += item.size
                        self._reserve_uses += 1
                        entry.reserved = True
                        self._ready(entry)
                        return True
                    now = time.monotonic()
                    action_since = {reader: action_since.get(reader, now) for reader in blocked}
                    for reader, ws in blocked.items():
                        if now - action_since[reader] >= _BLOCKED_ACTION_GRACE:
                            self._unconfirmed += self._adapter.fail_blocked_actions(ws)
                            del action_since[reader]
                else:
                    action_since.clear()
                if not waiting:
                    waiting = True
                    self._pressure_waits += 1
                    self._waiting += 1
                self._space.clear()
                # 进入等待后插件仍可能新发动作。仅预算耗尽时检查相关连接的回包状态。
                try:
                    async with asyncio.timeout(0.05 if admission.owners else None):
                        await self._space.wait()
                except TimeoutError:
                    pass
        finally:
            if waiting:
                self._waiting -= 1
            if not entry.ready:
                self._failed += 1
                entry.removed = True
                queue.remove(entry)
                if not queue:
                    self._queues.pop(session, None)
                self._notify()

    def _report_io_error(self, error: Exception) -> None:
        self._io_errors += 1
        now = time.monotonic()
        if now >= self._next_warning:
            self._next_warning = now + 10
            log.warning('WS 临时库读写失败，保留当前帧等待恢复: %s', error)

    def _ready(self, entry: _Entry) -> None:
        entry.ready = True
        entry.item.accept()
        # 本次积压期间见过的最小事件。即使该帧已经移走，旧下界也只会多检查，
        # 不会让仍可装入的帧错过调度。
        if not self._min_size or entry.item.size < self._min_size:
            self._min_size = entry.item.size
        self._deferred += 1
        self._notify()

    def _run_io(self, operation: Callable[..., _T], *args: Any) -> asyncio.Future[_T]:
        # 插件的同步工作可能占满默认线程池，临时库必须仍可读写以便同连接继续接收回包。
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ws-spool')
        return asyncio.get_running_loop().run_in_executor(self._executor, operation, *args)

    async def _spill(self, entry: _Entry) -> bool:
        item = entry.item
        try:
            async with self._io:
                if self._closing:
                    return False
                # 提交者断线时由 submit 等待本次交接完成。只有缓冲层放弃队列时
                # 才撤销写入等待，已经开始的 SQLite 操作仍由同一工作线程收尾。
                self._write = self._run_io(self._store.put, item.event)
                try:
                    row = await self._write
                except asyncio.CancelledError:
                    if self._closing:
                        return False
                    raise
                finally:
                    self._write = None
        except BaseException:
            if not self._closing:
                self._count -= 1
                self._release_disk(item.size)
            raise
        # 排空超时后队列已被放弃，迟到的写入交给 close_store 清理，不再确认接收。
        if self._closing:
            return False
        item.load = partial(self._load, row, type(item.event), item.size)
        item.event = None
        self._spilled += 1
        self._ready(entry)
        return True

    def _release_disk(self, size: int) -> None:
        self._rows -= 1
        self._disk -= size
        self._space.set()

    async def _load(self, row: int, kind: type[OneBotEvent], size: int) -> OneBotEvent:
        while True:
            try:
                async with self._io:
                    event = await self._run_io(self._store.take, row, kind)
                    self._release_disk(size)
                    return event
            except (sqlite3.Error, OSError) as error:
                self._report_io_error(error)
                await asyncio.sleep(0.25)

    def _notify(self) -> None:
        if self._waiting:
            self._space.set()
        if self._closing or not self._queues:
            self._min_size = self._scan_left = 0
            self._dispatcher.on_capacity = None
            self._empty.set()
            return
        self._scan_left = len(self._queues)
        self._schedule_scan()

    def _can_fit(self) -> bool:
        # 预算热调低时仍允许一个旧帧在空调度器中独立执行。
        return not self._dispatcher.pending_count or self._dispatcher.available_bytes >= max(1, self._min_size)

    def _schedule_scan(self) -> None:
        if self._scheduled is None and self._scan_left and self._can_fit():
            self._scheduled = asyncio.get_running_loop().call_soon(self._drain, context=contextvars.Context())

    def _drain(self) -> None:
        self._scheduled = None
        # 连续不满足字节或单会话限制时也要让出事件循环。完整轮转一次无进展
        # 后只等容量变化或新帧就绪，不能空转。
        for _ in range(64):
            if not self._scan_left or not self._can_fit():
                return
            session = next(iter(self._queues))
            queue = self._queues[session]
            self._queues.move_to_end(session)
            entry = queue[0]
            if not entry.ready or not self._dispatcher.try_submit(session, entry.item, buffered=True):
                self._scan_left -= 1
                continue
            queue.popleft()
            if not queue:
                del self._queues[session]
            self._count -= 1
            if entry.reserved:
                self._reserved -= 1
                self._reserved_bytes -= entry.item.size
            elif entry.item.load is None:
                self._memory -= entry.item.size
            self._space.set()
            if not self._queues:
                self._notify()
                return
            self._scan_left = len(self._queues)
        self._schedule_scan()

    async def shutdown(self) -> None:
        try:
            await self._empty.wait()
        finally:
            self._closing = True
            self._space.set()
            if self._write is not None:
                self._write.cancel()
            if self._scheduled:
                self._scheduled.cancel()
                self._scheduled = None
            self._dispatcher.on_capacity = None
            if self._count:
                self._abandoned += self._count
                log.warning('停止时仍有 %d 条 WS 缓冲事件未调度', self._count)
            self._queues.clear()
            self._empty.set()
            self._memory = self._count = 0
            self._reserved = self._reserved_bytes = 0

    async def close_store(self, deadline: float) -> None:
        """停止调度后，将关闭操作作为串行工作队列的最后一项。"""
        self._disk = self._rows = 0
        executor, self._executor = self._executor, None
        if executor is None:
            return
        loop = asyncio.get_running_loop()
        # 未完成的 put 可能尚未创建连接。无论此时 db 是否为空，都必须排队关闭。
        try:
            closed = loop.run_in_executor(executor, self._store.close)
        finally:
            executor.shutdown(wait=False)

        # 过了关停期限也要观察工作线程的结果，避免丢失迟到的关库异常。
        def observe_close(result: asyncio.Future[None]) -> None:
            if not result.cancelled() and (error := result.exception()) is not None:
                log.warning('WS 临时库关闭失败: %s', error)

        closed.add_done_callback(observe_close, context=contextvars.Context())
        # wait 超时或调用方取消都不会撤销已排队的关库操作。
        await asyncio.wait([closed], timeout=max(0.0, deadline - loop.time()))
