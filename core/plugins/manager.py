"""插件管理器 — 加载/卸载/分发/热重载 (v2 异步架构)"""

import asyncio
import contextlib
import json
import os
from collections import OrderedDict
from typing import Any

from core.foundation.hooks import get_hook_manager
from core.foundation.logging import PLUGIN, get_logger
from core.foundation.tasks import finish_before_cancel
from core.plugins._dispatch import _DispatchMixin
from core.plugins._loader import _LoaderMixin
from core.plugins._plugin_bots import _PluginBotsMixin, _resolve_allowed_bots
from core.plugins._watcher import _WatcherMixin
from core.plugins.context import PluginContext, PluginInfo
from core.protocols.onebot.api import set_api_interceptors
from core.services.files import write_json

log = get_logger(PLUGIN, '管理器')


class PluginManager(_LoaderMixin, _WatcherMixin, _DispatchMixin, _PluginBotsMixin):
    """插件管理器 — 通过 Mixin 组合加载/分发/监视能力"""

    def __init__(self, plugins_dir: str, hook_manager=None):
        self._hook_manager = hook_manager or get_hook_manager()
        self._closing = False
        self._dir = os.path.abspath(plugins_dir)
        self._plugins: OrderedDict[str, PluginInfo] = OrderedDict()
        self._discovered_plugins: set[str] = set()
        self._all_handlers: list[dict[str, Any]] = []
        self._all_interceptors: list[dict[str, Any]] = []
        self._all_handler_filters: list[dict[str, Any]] = []
        self._all_api_interceptors: list[dict[str, Any]] = []
        # 分发索引桶 (按事件类型预分组, 避免每条事件遍历全部处理器)
        self._event_handlers: dict[str, tuple[dict[str, Any], ...]] = {}
        self._disabled_plugins: set[str] = set()
        self._cooldowns: dict[tuple[str, ...], tuple[float, float]] = {}  # 处理器与会话标识映射到最近触发时间和冷却秒数
        self._last_cooldown_cleanup = 0.0
        self._lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        self._preparing: asyncio.Task[None] | None = None
        self._watcher_task = None
        self._watcher_running = False
        self._owner_ids: list[str] = []
        self._base_dir = os.path.dirname(self._dir)
        self._plugin_bots = {}
        self._bot_identity_matcher = None
        self._configuration_loaded = False

    def _allows_hook(self, ctx: PluginContext, file_name, identities) -> bool:
        plugin = self._plugins.get(ctx.name)
        if not plugin or plugin.ctx is not ctx or not plugin.enabled or ctx.name in self._disabled_plugins:
            return False
        if file_name and f'{ctx.name}/{file_name}' in self._disabled_plugins:
            return False
        allowed = _resolve_allowed_bots(self._plugin_bots, ctx.name, file_name)
        return allowed is None or all(self._allows_bot(allowed, str(value)) for value in identities if value is not None)

    def set_bot_identity_matcher(self, matcher) -> None:
        """设置事件与插件账号绑定共用的身份判断器。"""
        self._bot_identity_matcher = matcher

    @property
    def plugins(self) -> dict:
        return dict(self._plugins)

    @property
    def handler_count(self) -> int:
        return len(self._all_handlers)

    # ==================== 索引构建 ====================

    def _rebuild_handler_list(self):
        handlers: list[dict] = []
        intercepts: list[dict] = []
        handler_filters: list[dict] = []
        api_intercepts: list[dict] = []
        for plugin in self._plugins.values():
            if not plugin.enabled:
                continue
            for registry, target in (
                (plugin.handlers, handlers),
                (plugin.interceptors, intercepts),
                (plugin.handler_filters, handler_filters),
                (plugin.api_interceptors, api_intercepts),
            ):
                for item in registry:
                    if item.get('_file') and f"{plugin.name}/{item['_file']}" in self._disabled_plugins:
                        continue
                    item['_plugin'] = plugin.name
                    item['_context'] = plugin.ctx
                    target.append(item)
        self._all_handlers = handlers
        self._all_interceptors = intercepts
        self._all_handler_filters = sorted(
            handler_filters,
            key=lambda item: -item['priority'],
        )
        self._all_api_interceptors = sorted(api_intercepts, key=lambda item: -item['priority'])
        self._apply_bot_bindings()
        self._build_dispatch_index()
        set_api_interceptors(self._all_api_interceptors)

    # ==================== 权限 ====================

    def set_owner_ids(self, owner_ids: list):
        self._owner_ids = [str(uid) for uid in owner_ids]

    def _is_owner(self, event) -> bool:
        uid = str(getattr(event, 'user_id', '') or '')
        return uid in self._owner_ids if self._owner_ids else False

    # ==================== 管理接口 ====================

    @staticmethod
    def _plugin_key(name):
        # 旧面板可能把入口保存为“目录/main”，需按整个插件处理。
        folder, _, file = name.partition('/')
        return folder if file in ('', 'main', 'main.py') else f"{folder}/{file.removesuffix('.py')}"

    async def _set_plugin_enabled(self, name, enabled):
        key = self._plugin_key(name)
        async with self._config_lock:
            if self._closing:
                raise RuntimeError('框架正在关闭')
            # 写入开始后，即使面板请求取消，也要在释放锁前发布对应的内存状态。
            return await finish_before_cancel(asyncio.create_task(self._commit_plugin_enabled(key, enabled)))

    async def _commit_plugin_enabled(self, key, enabled):
        updated = self._disabled_plugins.copy()
        if enabled:
            updated.discard(key)
        else:
            updated.add(key)
        changed = updated != self._disabled_plugins
        if changed:
            path = os.path.join(self._dir, 'plugins_disabled.json')
            await write_json(path, sorted(updated))
            self._disabled_plugins = updated
        plugin = self._plugins.get(key)
        if plugin is not None:
            plugin.enabled = enabled
        if changed or plugin is not None:
            self._rebuild_handler_list()
        return changed or plugin is not None

    async def enable_plugin(self, name):
        return await self._set_plugin_enabled(name, True)

    async def disable_plugin(self, name):
        return await self._set_plugin_enabled(name, False)

    def is_disabled(self, name: str) -> bool:
        return self._plugin_key(name) in self._disabled_plugins

    def get_disabled_plugins(self) -> set:
        return set(self._disabled_plugins)

    def get_plugin_list(self):
        return [
            {
                'name': p.name,
                'enabled': p.enabled,
                'disabled_persist': p.name in self._disabled_plugins,
                'handlers': [h['name'] for h in p.handlers],
                'handler_count': len(p.handlers),
                'load_time': round(p.load_time, 3),
                'error': p.error,
            }
            for p in self._plugins.values()
        ]

    def get_command_list(self):
        return [
            {
                'name': h['name'],
                'pattern': h['pattern'],
                'desc': h['desc'],
                'plugin': h.get('_plugin', ''),
                'owner_only': h['owner_only'],
                'priority': h['priority'],
            }
            for h in self._all_handlers
        ]

    def begin_shutdown(self) -> None:
        if not self._closing:
            self._closing = True
            self.stop_watcher()
            if self._preparing is not None and not self._preparing.cancelling():
                self._preparing.cancel()

    async def shutdown(self) -> None:
        """停止文件监视并等待各插件的卸载钩子。"""
        watcher_task = self._watcher_task
        self.begin_shutdown()
        if watcher_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await watcher_task
        self._watcher_task = None
        async with self._lock:
            plugins = list(reversed(self._plugins.values()))
            self._plugins.clear()
            self._rebuild_handler_list()
            try:
                await asyncio.gather(*(self._unload_plugin(plugin) for plugin in plugins))
            finally:
                self._cooldowns.clear()

    def get_web_plugin_info(self) -> dict:
        """构建 {目录名: {commands, description, meta}}"""
        result = {}
        for p in self._plugins.values():
            cmds = [
                {
                    'name': h.get('name', ''),
                    'pattern': h.get('pattern', ''),
                    'desc': h.get('desc', ''),
                    'owner_only': h.get('owner_only', False),
                    'group_only': h.get('group_only', False),
                }
                for h in p.handlers
            ]
            desc = (getattr(p.module, '__doc__', None) or '').strip().partition('\n')[0]
            result[p.name] = {'commands': cmds, 'description': desc, 'meta': p.meta}
        return result

    def list_plugins(self) -> list:
        """列出所有可发现的插件 (含未加载的)"""
        result: list[dict[str, Any]] = []
        for name in sorted(self._discovered_plugins):
            info = self._plugins.get(name)
            result.append(
                {
                    'name': name,
                    'loaded': name in self._plugins,
                    'enabled': info.enabled if info else name not in self._disabled_plugins,
                    'handlers': len(info.handlers) if info else 0,
                }
            )
        return result

    # ==================== 禁用持久化 ====================

    def _load_disabled_plugins(self) -> set[str]:
        path = os.path.join(self._dir, 'plugins_disabled.json')
        if not os.path.isfile(path):
            return set()
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, list):
                    return {self._plugin_key(key) for key in data if isinstance(key, str)}
        except Exception as e:
            log.warning(f'加载禁用插件列表失败: {e}')
        return set()
