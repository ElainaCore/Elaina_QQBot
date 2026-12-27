"""按会话顺序分发事件，并限制框架全局并发量。"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger('ElainaQQ.event_dispatcher')

EventProcessor = Callable[[Any], Awaitable[None]]


class EventDispatcher:
    """同一会话串行、不同会话并行的有界事件调度器。"""

    def __init__(
        self,
        processor: EventProcessor,
        *,
        max_concurrency: int = 32,
        max_pending: int = 2000,
        shutdown_timeout: float = 10.0,
    ) -> None:
        self._processor = processor
        self._concurrency = max(1, max_concurrency)
        self._max_pending = max(1, max_pending)
        self._shutdown_timeout = max(0.1, float(shutdown_timeout))
        self._queues: dict[str, deque[tuple[Any, contextvars.Context]]] = {}
        self._ready: deque[str] = deque()
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._idle = asyncio.Event()
        self._pending = 0
        self._accepting = True
        self._aborting = False

    @property
    def pending_count(self) -> int:
        return self._pending

    async def submit(self, ordering_key: str, event: Any) -> bool:
        """提交事件；成功进入有界队列后立即返回。"""
        if not self._accepting or self._pending >= self._max_pending:
            return False

        self._pending += 1
        # 上下文属于本次提交。同一会话后续消息可能来自不同连接或请求。
        item = (event, contextvars.copy_context())
        queue = self._queues.get(ordering_key)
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
        event, context = self._queues[key].popleft()
        worker = asyncio.create_task(self._process_one(event), name=f'事件分发:{key[-48:]}', context=context)
        self._workers[key] = worker

        def finished(task: asyncio.Task[None]) -> None:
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

        worker.add_done_callback(finished)

    async def _process_one(self, event: Any) -> None:
        try:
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
            self._pending -= 1

    async def shutdown(self) -> None:
        """停止接收新事件，并等待已经接收的事件处理完毕。"""
        self._accepting = False
        if not self._workers:
            return

        try:
            async with asyncio.timeout(self._shutdown_timeout):
                await self._idle.wait()
        except TimeoutError:
            log.warning('事件管线关闭超时，取消 %d 个会话任务，剩余 %d 条事件', len(self._workers), self._pending)
        finally:
            self._aborting = True
            tasks = tuple(self._workers.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._ready.clear()
            self._queues.clear()
            self._workers.clear()
            self._pending = 0
            self._idle.set()
