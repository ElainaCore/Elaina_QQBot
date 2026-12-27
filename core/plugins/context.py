"""插件运行上下文和已加载插件元数据。"""

from __future__ import annotations

import contextvars
import os
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from core.foundation.context import BaseContext
from core.foundation.logging import PLUGIN
from core.plugins.identity import callback_submodule
from core.protocols.onebot.context import api_call_source, current_self_id


class PluginContext(BaseContext):
    """单个插件拥有的路径和服务。"""

    __slots__ = ('_manager',)

    def __init__(self, name: str, plugin_dir: str, manager=None):
        super().__init__(name, os.path.abspath(plugin_dir), PLUGIN, getattr(manager, '_hook_manager', None), staged=manager is not None)
        self._manager = manager

    @property
    def plugin_dir(self) -> str:
        return self._root_dir

    def is_active(self, file_name: str = '') -> bool:
        """判断所属插件版本及子模块是否仍接收新请求。"""
        return not self._closed and (self._manager is None or self._manager._is_plugin_active(self, file_name))

    def _bind_hook(self, callback):
        if self._manager is None:
            return callback
        file_name = callback_submodule(callback, self.name)

        async def invoke(*args, **kwargs):
            data = args[0] if args else kwargs.get('data', kwargs)
            event = data.get('event') if isinstance(data, dict) else data
            # 原始路由和改写后的事件都必须在插件允许的账号内。
            identities = (current_self_id(), getattr(event, 'self_id', None), data.get('self_id') if isinstance(data, dict) else None, kwargs.get('self_id'))
            if not self._manager._allows_hook(self, file_name, identities):
                return data
            with plugin_event_scope(self, event):
                return await callback(*args, **kwargs)

        return invoke

    def get_resource_path(self, filename: str) -> str:
        return os.path.join(self.plugin_dir, filename)

    @property
    def root(self) -> Path:
        return Path(self.plugin_dir)

    @property
    def data(self) -> Path:
        return Path(self.data_dir)


_current_plugin: contextvars.ContextVar[PluginContext | None] = contextvars.ContextVar(
    'current_plugin',
    default=None,
)


def current_plugin() -> PluginContext:
    context = _current_plugin.get()
    if context is None:
        raise RuntimeError('只能在插件执行期间访问插件上下文')
    return context


@contextmanager
def plugin_scope(context: PluginContext):
    token = _current_plugin.set(context)
    try:
        yield context
    finally:
        _current_plugin.reset(token)


@contextmanager
def plugin_event_scope(context: PluginContext, event):
    """回调可调整消息内容，账号标识不能随回调传给下一个插件。"""
    self_id = getattr(event, 'self_id', None)
    with plugin_scope(context), api_call_source(context.name, event):
        try:
            yield
        finally:
            if self_id is not None and getattr(event, 'self_id', None) != self_id:
                event.self_id = self_id


class PluginInfo:
    """已加载插件的运行状态。"""

    __slots__ = (
        'name',
        'plugin_dir',
        'module',
        'handlers',
        'on_load_funcs',
        'on_unload_funcs',
        'interceptors',
        'handler_filters',
        'api_interceptors',
        'enabled',
        'load_time',
        'error',
        'ctx',
        'meta',
        'mtimes',
    )

    def __init__(self, name: str, plugin_dir: str, ctx: PluginContext):
        self.name = name
        self.plugin_dir = plugin_dir
        self.module: ModuleType | None = None
        self.handlers: list[dict] = []
        self.on_load_funcs: list[Callable] = []
        self.on_unload_funcs: list[Callable] = []
        self.interceptors: list[dict] = []
        self.handler_filters: list[dict] = []
        self.api_interceptors: list[dict] = []
        self.enabled = True
        self.load_time = 0.0
        self.error = None
        self.ctx = ctx
        self.meta: dict[str, str] = {}
        self.mtimes: dict[str, tuple[int, int]] = {}
