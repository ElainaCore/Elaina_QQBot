"""按会话顺序分发事件，并限制框架全局并发量。"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger('ElainaQQ.event_dispatcher')

EventProcessor = Callable[[Any], Awaitable[None]]
DEFAULT_CONCURRENCY = 32
DEFAULT_PENDING = 2000
DEFAULT_PENDING_BYTES = 128 * 1024 * 1024


@dataclass(slots=True)
class DispatchItem:
    event: Any
    size: int
    context: contextvars.Context
    load: Callable[[], Awaitable[Any]] | None = None
    completed: Callable[[], None] | None = None
    on_accepted: Callable[[], None] | None = None

    def accept(self) -> None:
        """只在缓冲区或调度器首次取得事件所有权时确认一次。"""
        callback, self.on_accepted = self.on_accepted, None
        if callback is not None:
            callback()


class EventDispatcher:
    """同一会话串行、不同会话并行的有界事件调度器。"""

    def __init__(
        self,
        processor: EventProcessor,
        *,
        max_concurrency: int = DEFAULT_CONCURRENCY,
        max_pending: int = DEFAULT_PENDING,
        max_pending_per_session: int = 0,
        max_pending_bytes: int = DEFAULT_PENDING_BYTES,
        shutdown_timeout: float = 10.0,
    ) -> None:
        self._processor = processor
        self._concurrency = max(1, int(max_concurrency))
        self._max_pending = max(1, int(max_pending))
        self._session_limit = max(0, int(max_pending_per_session))
        self._session_overloaded = 0
        self._shutdown_timeout = max(0.1, float(shutdown_timeout))
        self._queues: dict[str, deque[DispatchItem]] = {}
        self._max_pending_bytes = max(1, int(max_pending_bytes))
        self._pending_bytes = 0
        self._running: dict[str, DispatchItem] = {}
        self.on_capacity: Callable[[], None] | None = None
        self._ready: deque[str] = deque()
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._idle = asyncio.Event()
        self._pending = 0
        self._accepting = True
        self._aborting = False

    @property
    def pending_count(self) -> int:
        return self._pending

    @property
    def byte_limit(self) -> int:
        return self._max_pending_bytes

    @property
    def shutdown_timeout(self) -> float:
        return self._shutdown_timeout

    @property
    def available_bytes(self) -> int:
        if not self._accepting or self._pending >= self._max_pending:
            return 0
        return self._max_pending_bytes - self._pending_bytes

    @property
    def capacity(self) -> dict[str, int]:
        return {
            'pending': self._pending,
            'limit': self._max_pending,
            'pending_bytes': self._pending_bytes,
            'limit_bytes': self._max_pending_bytes,
            'running': len(self._running),
            'waiting': self._pending - len(self._running),
            'concurrency': self._concurrency,
            'session_limit': self._session_limit,
            'session_overloaded': self._session_overloaded,
        }

    def apply_config(self, settings: dict) -> None:
        """应用完整 events 快照。降低上限只限制后续接收和调度，不取消在途事件。"""
        self._concurrency = max(1, int(settings.get('max_concurrency', DEFAULT_CONCURRENCY)))
        self._max_pending = max(1, int(settings.get('max_pending', DEFAULT_PENDING)))
        self._session_limit = max(0, int(settings.get('max_pending_per_session', 0)))
        self.set_byte_limit(settings.get('max_pending_bytes', DEFAULT_PENDING_BYTES))
        # 调高并发时，已有的慢任务可能长时间不结束，立即让等待中的会话使用空位。
        while self._accepting and self._ready and len(self._workers) < self._concurrency:
            self._start_next()
        if self.on_capacity:
            self.on_capacity()

    def set_byte_limit(self, limit: int) -> None:
        # 下调预算只影响后续入队，已接收的事件继续处理。
        self._max_pending_bytes = max(1, int(limit))

    async def submit(self, ordering_key: str, event: Any, *, size_bytes: int = 0) -> bool:
        """提交事件；成功进入有界队列后立即返回。"""
        return self.try_submit(ordering_key, DispatchItem(event, size_bytes, contextvars.copy_context()))

    def try_submit(self, ordering_key: str, item: DispatchItem, *, buffered: bool = False) -> bool:
        """已接收的缓冲项重新调度时不重复计入超限统计。"""
        if item.size < 0:
            raise ValueError('事件大小不能为负数')
        if not self._accepting or self._pending >= self._max_pending:
            return False
        # 热更新调低预算后，旧预算下已接收的大帧仅在队列完全空闲时单独运行。
        if self._pending_bytes + item.size > self._max_pending_bytes and not (buffered and self._pending == 0):
            return False

        queue = self._queues.get(ordering_key)
        if self._session_limit and queue is not None and len(queue) + (ordering_key in self._running) >= self._session_limit:
            if not buffered:
                self._session_overloaded += 1
            return False

        self._pending += 1
        self._pending_bytes += item.size
        item.accept()
        if queue is not None:
            queue.append(item)
            return True
        self._queues[ordering_key] = deque([item])
        self._ready.append(ordering_key)
        self._idle.clear()
        self._start_next()
        return True

    def _start_next(self) -> None:
        """未取得并发名额的会话仅排队，避免为每个会话创建等待任务。"""
        if not self._ready or len(self._workers) >= self._concurrency:
            return
        key = self._ready.popleft()
        item = self._queues[key].popleft()
        self._running[key] = item
        worker = asyncio.create_task(self._process_one(key, item), name=f'事件分发:{key[-48:]}', context=item.context)
        self._workers[key] = worker

        def finished(task: asyncio.Task[None]) -> None:
            # 首次调度前被取消时，协程内的 finally 不会执行。
            self._release(key)
            self._workers.pop(key, None)
            if self._aborting:
                return
            if self._queues[key]:
                # 即使处理器没有实际挂起，也给网络、定时器和其他会话运行机会。
                self._ready.append(key)
            else:
                del self._queues[key]
            self._start_next()
            if not self._workers:
                self._idle.set()

        # 调度器的回调不应沿会话链持有最初提交者的请求上下文。
        worker.add_done_callback(finished, context=contextvars.Context())

    def _release(self, key: str) -> None:
        item = self._running.pop(key, None)
        if item is not None:
            self._pending -= 1
            self._pending_bytes -= item.size
            if item.completed:
                item.completed()
            if self.on_capacity and self._accepting:
                self.on_capacity()

    async def _process_one(self, key: str, item: DispatchItem) -> None:
        try:
            event = await item.load() if item.load else item.event
            await self._processor(event)
        except asyncio.CancelledError:
            worker = asyncio.current_task()
            if worker is None or worker.cancelling():
                raise
            log.warning('当前事件的处理任务被取消，继续分发同一会话的后续事件')
        except Exception as error:
            log.error('事件处理失败: %s', error, exc_info=error)
        finally:
            # 处理完即释放容量，避免完成回调执行前错误拒绝上游重试。
            self._release(key)

    async def shutdown(self, *, deadline: float | None = None) -> None:
        """停止接收新事件，并等待已经接收的事件处理完毕。"""
        self._accepting = False
        if not self._workers:
            return

        try:
            if deadline is None:
                deadline = asyncio.get_running_loop().time() + self._shutdown_timeout
            async with asyncio.timeout_at(deadline):
                await self._idle.wait()
        except TimeoutError:
            log.warning('事件管线关闭超时，取消 %d 个会话任务，剩余 %d 条事件', len(self._workers), self._pending)
        finally:
            self._aborting = True
            tasks = tuple(self._workers.values())
            for task in tasks:
                task.cancel()
            try:
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                self._ready.clear()
                self._queues.clear()
                self._workers.clear()
                self._running.clear()
                self._pending = 0
                self._pending_bytes = 0
                self._idle.set()
