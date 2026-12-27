"""统一四渠道事件入口。"""

from __future__ import annotations

import asyncio
import contextvars
import sys
import time
from collections import OrderedDict
from functools import partial

from core.foundation.json_utils import estimate_json_bytes
from core.foundation.logging import SYSTEM, get_logger
from core.protocols.onebot.adapter import OneBotAdapter
from core.protocols.onebot.contract import event_deduplication_key, event_ordering_key
from core.protocols.onebot.event import MessageEvent, OneBotEvent
from core.runtime.event_dispatcher import DispatchItem, EventDispatcher
from core.runtime.ws_backlog import WebSocketAdmission, WebSocketBacklog

log = get_logger(SYSTEM, '事件管线')


def _event_size(event: OneBotEvent, limit: int) -> int:
    """按入队时保留的对象计费，CQ 文本、数组和简写共用同一规则。"""
    size = sys.getsizeof(event)
    if isinstance(event, MessageEvent):
        # raw_data 包含规范化后的完整消息。可编辑副本只额外持有浅复制的容器。
        size += sys.getsizeof(event.message)
        for segment in event.message:
            size += sys.getsizeof(segment) + sys.getsizeof(segment['data'])
            if size > limit:
                return size
    if size <= limit:
        size += estimate_json_bytes(event.raw_data, limit=limit - size)
    return size


class EventPipeline:
    """规范化、幂等和排队的单一入口。"""

    def __init__(
        self,
        adapter: OneBotAdapter,
        dispatcher: EventDispatcher,
        *,
        dedup_ttl: float = 5.0,
        dedup_limit: int = 8192,
    ) -> None:
        self._adapter = adapter
        self._dispatcher = dispatcher
        self._backlog = WebSocketBacklog(dispatcher, adapter)
        self._admitting: dict[tuple[str, ...], WebSocketAdmission] = {}
        self._inflight: set[tuple[str, ...]] = set()
        self._dedup_ttl = max(0.0, float(dedup_ttl))
        self._dedup_limit = max(128, int(dedup_limit))
        self._recent: OrderedDict[tuple[str, ...], float] = OrderedDict()
        self._expiry: asyncio.TimerHandle | None = None
        self._dropped_duplicates = 0
        self._accepted = 0
        self._invalid = 0
        self._overloaded = 0
        self._closing = False
        self._next_warning = 0.0
        self._next_invalid_warning = 0.0

    def apply_config(self, settings: dict) -> None:
        """在现有管线上更新调度容量，保留已接收的事件和去重记录。"""
        self._dispatcher.apply_config(settings)
        self._backlog.configure(settings)

    @property
    def stats(self) -> dict[str, int]:
        return {
            'accepted': self._accepted,
            'rejected': self._invalid + self._overloaded,
            'invalid': self._invalid,
            'overloaded': self._overloaded,
            'duplicates': self._dropped_duplicates,
            'ws_inflight_keys': len(self._inflight),
            'ws_admitting_keys': len(self._admitting),
            **self._backlog.stats,
            **self._dispatcher.capacity,
        }

    async def ingest(
        self,
        payload: dict,
        default_self_id: str = '',
        *,
        source: str = '',
        websocket: bool = False,
    ) -> bool:
        if self._closing:
            return False
        event = self._adapter.parse_event(payload, default_self_id, source)
        if event is None:
            self._invalid += 1
            now = time.monotonic()
            if now >= self._next_invalid_warning:
                self._next_invalid_warning = now + 10
                log.warning('无法解析 OneBot 事件，累计拒绝 %d 条无效事件', self._invalid)
            return False
        key = event_deduplication_key(event) if self._dedup_ttl > 0 else None
        # 同一事件可能同时来自新旧连接。只有前一份已入队才能应答成功。
        # WS 没有逐帧重试协议，等待前一份确认或撤销，再重新判断。
        owner = self._adapter.get_bot_ws(event.self_id) if websocket else None
        if key is not None and websocket:
            while (pending := self._admitting.get(key)) is not None:
                await pending.wait(owner)
                if self._closing:
                    return False
        now = time.monotonic()
        if key is not None and (key in self._inflight or self._is_duplicate(key, now)):
            self._dropped_duplicates += 1
            return True
        remaining = self._dispatcher.byte_limit if websocket else self._dispatcher.available_bytes
        size = _event_size(event, remaining)
        accepted = False
        session = event_ordering_key(event)
        if websocket:
            item = DispatchItem(event, size, contextvars.copy_context())
            item.on_accepted = partial(self._accept_ws, key)
            if key is not None:
                item.completed = partial(self._complete_ws, key)
            if not self._backlog.has_session(session):
                accepted = self._dispatcher.try_submit(session, item)
            if not accepted:
                admission = self._backlog.admission(owner)
                if key is not None:
                    self._admitting[key] = admission
                try:
                    accepted = await self._backlog.submit(session, item, admission)
                finally:
                    if key is not None:
                        self._admitting.pop(key).done.set()
        elif size <= remaining and key not in self._admitting and not self._backlog.has_session(session):
            accepted = await self._dispatcher.submit(session, event, size_bytes=size)
            if accepted:
                self._accepted += 1
                if key is not None:
                    self._remember(key, now)
        if not accepted:
            self._overloaded += 1
            if now >= self._next_warning:
                self._next_warning = now + 10
                log.warning('事件队列达到容量上限，累计拒绝 %d 条，其中单会话超限 %d 条', self._overloaded, self._dispatcher.capacity['session_overloaded'])
        return accepted

    def _accept_ws(self, key: tuple[str, ...] | None) -> None:
        self._accepted += 1
        if key is not None:
            self._inflight.add(key)

    def _complete_ws(self, key: tuple[str, ...]) -> None:
        self._inflight.discard(key)
        if not self._closing:
            self._remember(key, time.monotonic())

    def _remember(self, key: tuple[str, ...], now: float) -> None:
        self._recent[key] = now
        if len(self._recent) > self._dedup_limit:
            self._recent.popitem(last=False)
        if self._expiry is None:
            self._schedule_expiry(self._dedup_ttl)

    def _is_duplicate(self, key: tuple[str, ...], now: float) -> bool:
        # 按首次接收时间判断，定时清理晚到也不能延长去重窗口。
        first_seen = self._recent.get(key)
        if first_seen is None:
            return False
        if now - first_seen <= self._dedup_ttl:
            return True
        del self._recent[key]
        return False

    def _schedule_expiry(self, delay: float) -> None:
        # 每条管线只保留一个定时器，避免把请求上下文留到过期时。
        self._expiry = asyncio.get_running_loop().call_later(delay, self._expire_recent, context=contextvars.Context())

    def _expire_recent(self) -> None:
        self._expiry = None
        now = time.monotonic()
        # 突发后分批回收，避免下一帧承担整个窗口的清理开销。
        for _ in range(256):
            if not self._recent:
                break
            remaining = self._dedup_ttl - (now - next(iter(self._recent.values())))
            if remaining >= 0:
                self._schedule_expiry(max(remaining, min(self._dedup_ttl, 0.25)))
                return
            self._recent.popitem(last=False)
        if self._recent:
            self._schedule_expiry(0)
        else:
            self._recent.clear()  # 同时释放高水位时分配的索引空间。

    def stop_accepting(self) -> None:
        self._closing = True
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None

    async def shutdown(self) -> None:
        self.stop_accepting()
        self._recent.clear()
        # 缓冲和调度器共享同一排空期限，卡住的处理器不能令关停无限等待。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._dispatcher.shutdown_timeout
        try:
            async with asyncio.timeout_at(deadline):
                await self._backlog.shutdown()
        except TimeoutError:
            log.warning('WS 缓冲排空超时')
        except asyncio.CancelledError:
            deadline = loop.time()
            raise
        finally:
            try:
                await self._dispatcher.shutdown(deadline=deadline)
            finally:
                self._inflight.clear()
                await self._backlog.close_store(deadline)
                # 关库已排队，等提交者撤销剩余占位并唤醒换线等待者。
                for admission in tuple(self._admitting.values()):
                    await admission.done.wait()


__all__ = ['EventPipeline']
