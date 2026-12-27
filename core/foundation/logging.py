"""日志系统"""

import asyncio
import contextlib
import copy
import inspect
import logging
import queue
import sys
import traceback
from collections.abc import Callable
from datetime import datetime
from logging.handlers import QueueHandler, QueueListener
from typing import Any

from core.foundation.branding import PRODUCT_NAME, public_text
from core.foundation.tasks import finish_in_thread, invoke_callback

SYSTEM = 'system'
FRAMEWORK = 'framework'
EXTENSION = 'extension'
PLUGIN = 'plugin'

_FW_NAME = PRODUCT_NAME


class _ConsoleListener(QueueListener):
    queue: queue.Queue[Any]
    _sentinel: object

    def enqueue_sentinel(self) -> None:
        # 关闭在工作线程中进行。满队列也必须等到可以放入结束标志。
        self.queue.put(self._sentinel)


class _ConsoleQueue(QueueHandler):
    """控制台写入和异常堆栈格式化在独立线程中执行。"""

    def __init__(self, output: logging.Handler):
        super().__init__(queue.Queue(maxsize=4096))
        self.previous_handlers = list(logging.getLogger().handlers)
        self.previous_levels = {logging.getLogger(): logging.getLogger().level}
        self.listener = _ConsoleListener(self.queue, output)
        self.dropped = 0
        self.listener.start()

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # 固定消息参数，避免输出线程看到调用方稍后改写的字典或列表。
        snapshot = copy.copy(record)
        snapshot.msg = record.getMessage()
        snapshot.args = ()
        return snapshot

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            self.dropped += 1


_console: _ConsoleQueue | None = None


class _PublicNameFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return public_text(super().format(record))


def _stop_console() -> None:
    global _console
    handler, _console = _console, None
    if handler is not None:
        root = logging.getLogger()
        root.removeHandler(handler)
        for previous in handler.previous_handlers:
            root.addHandler(previous)
        for logger, level in handler.previous_levels.items():
            logger.setLevel(level)
        handler.listener.stop()
        if handler.dropped:
            handler.listener.handlers[0].handle(logging.LogRecord(
                _FW_NAME, logging.WARNING, __file__, 0, '控制台队列已满，共跳过 %d 条输出', (handler.dropped,), None,
            ))
        handler.close()


async def shutdown() -> None:
    """刷新控制台队列并等待输出线程退出。"""
    await finish_in_thread(_stop_console)


def setup(framework_name: str = PRODUCT_NAME, level: int = logging.INFO):
    """初始化日志系统"""
    global _FW_NAME, _console
    _stop_console()
    _FW_NAME = framework_name

    root = logging.getLogger()
    formatter = _PublicNameFormatter(f'[{framework_name}] %(asctime)s - %(levelname)s - %(message)s', datefmt='%m-%d %H:%M:%S')
    # Windows 默认控制台可能仍使用 GBK，遇到插件日志中的非 ASCII 字符会触发
    stream = sys.stdout
    with contextlib.suppress(AttributeError, OSError, ValueError):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is not None:
            reconfigure(encoding='utf-8', errors='backslashreplace')
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)
    _console = _ConsoleQueue(handler)
    for previous in _console.previous_handlers:
        root.removeHandler(previous)
    root.setLevel(level)
    root.addHandler(_console)

    for name in ('werkzeug', 'socketio', 'engineio', 'urllib3', 'uvicorn.access', 'aiohttp.access'):
        logger = logging.getLogger(name)
        _console.previous_levels[logger] = logger.level
        logger.setLevel(logging.ERROR)


def get_logger(module_type: str = '', name: str = '') -> logging.Logger:
    """获取命名日志器"""
    parts = [_FW_NAME]
    if module_type:
        parts.append(module_type)
    if name:
        parts.append(name)
    return logging.getLogger('.'.join(parts))


# 错误回调
_error_callbacks: list[Callable[[dict[str, Any]], Any]] = []


def on_error(callback):
    """注册全局错误回调。异步订阅者需配合 report_error_async 使用。"""
    _error_callbacks.append(callback)

    def unsubscribe():
        with contextlib.suppress(ValueError):
            _error_callbacks.remove(callback)

    return unsubscribe


def _error_data(module_type, name, error, context, exc_info) -> dict[str, Any]:
    if exc_info[0] is None and isinstance(error, Exception):
        exc_info = (type(error), error, error.__traceback__)
    public_error = public_text(error)
    public_traceback = public_text(''.join(traceback.format_exception(*exc_info)))
    get_logger(module_type, name).error(public_error)
    data: dict[str, Any] = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'module_type': module_type,
        'module_name': name,
        'content': public_error,
        'traceback': public_traceback,
    }
    if context:
        data['context'] = context
    return data


def report_error(module_type: str, name: str, error: Exception | str, context: dict | None = None) -> None:
    """同步兼容入口，只通知同步订阅者。异步代码请使用 await report_error_async(...)。"""
    data = _error_data(module_type, name, error, context, sys.exc_info())
    log = get_logger(module_type, name)
    for cb in tuple(_error_callbacks):
        try:
            if inspect.iscoroutinefunction(cb) or inspect.iscoroutinefunction(type(cb).__call__):
                log.warning('异步错误回调需要使用 report_error_async')
                continue
            result = cb(data)
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                log.warning('异步错误回调需要使用 report_error_async')
        except (Exception, asyncio.CancelledError) as exc:
            log.warning('错误回调异常: %s', exc)


async def report_error_async(module_type: str, name: str, error: Exception | str, context: dict | None = None) -> None:
    """在调用方捕获异常信息，在线程中读取源码并格式化回溯，再按顺序通知订阅者。"""
    callbacks = tuple(_error_callbacks)
    data = await asyncio.to_thread(_error_data, module_type, name, error, context, sys.exc_info())
    log = get_logger(module_type, name)
    for cb in callbacks:
        try:
            await invoke_callback(cb, data)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise
            log.warning('错误回调的子任务已取消')
        except Exception as exc:
            log.warning('错误回调异常: %s', exc)
