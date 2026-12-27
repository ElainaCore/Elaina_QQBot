"""事件循环与同步工作线程之间的调用边界。"""

import asyncio
import inspect
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar('T')


async def finish_before_cancel(worker: asyncio.Future[T]) -> T:
    """等待已开始的操作结束，保留调用方的取消语义。"""
    cancelled = None
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception:
            break
    if cancelled is not None:
        if not worker.cancelled() and worker.exception() is not None:
            raise cancelled from worker.exception()
        raise cancelled
    return worker.result()


async def finish_in_thread(operation: Callable[..., T], /, *args, **kwargs) -> T:
    """等待写入结束后再传播取消，避免提前回滚、关闭资源或释放锁。"""
    return await finish_before_cancel(asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs)))


def _discard_callback_result(worker: asyncio.Task) -> None:
    """同步装饰器在调用方超时后才返回的协程也要显式关闭。"""
    if not worker.cancelled() and worker.exception() is None:
        result = worker.result()
        if inspect.iscoroutine(result):
            result.close()


async def invoke_callback(callback: Callable, /, *args, **kwargs) -> Any:
    """协程在当前循环执行，兼容同步函数和返回可等待对象的装饰器。"""
    if inspect.iscoroutinefunction(callback) or inspect.iscoroutinefunction(type(callback).__call__):
        return await callback(*args, **kwargs)
    worker = asyncio.create_task(asyncio.to_thread(callback, *args, **kwargs))
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        worker.add_done_callback(_discard_callback_result)
        raise
    return await result if inspect.isawaitable(result) else result
