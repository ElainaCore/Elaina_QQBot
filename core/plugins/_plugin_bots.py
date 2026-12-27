"""插件机器人绑定的加载、保存与应用。"""

import asyncio
import os
from itertools import chain

import yaml

from core.foundation.logging import PLUGIN, get_logger
from core.foundation.tasks import finish_before_cancel
from core.plugins.identity import plugin_key
from core.protocols.onebot.context import set_api_interceptors
from core.services.files import write_text

log = get_logger(PLUGIN, '管理器')


class _PluginBotsMixin:
    _base_dir: str
    _config_lock: asyncio.Lock
    _plugin_bots: dict[str, list[str]]
    _bot_bindings: dict[str, frozenset[str]]
    _all_handlers: list[dict]
    _all_interceptors: list[dict]
    _all_handler_filters: list[dict]
    _all_api_interceptors: list[dict]

    @staticmethod
    def _normalize_plugin_bots(data):
        result = {}
        for key, values in data.items():
            name = str(key).strip()
            if not name or not isinstance(values, list):
                continue
            canonical = plugin_key(name)
            # 同一文件存在带后缀的旧键时，优先使用无后缀的键，包括清空绑定。
            if not canonical or (name != canonical and canonical in result):
                continue
            result[canonical] = list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
        return {key: bots for key, bots in result.items() if bots}

    def _load_plugin_bots(self) -> dict[str, list[str]]:
        path = os.path.join(self._base_dir, 'data', 'plugin_bots.yaml')
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, encoding='utf-8') as file:
                data = yaml.safe_load(file) or {}
            if not isinstance(data, dict):
                raise ValueError('根节点必须是对象')
            return self._normalize_plugin_bots(data)
        except Exception as exc:
            log.warning(f'加载插件机器人绑定失败: {exc}')
            return {}

    def _set_bot_bindings(self, mapping):
        # 面板保留原有账号顺序，分发和钩子共享每个绑定的只读集合。
        self._plugin_bots = mapping
        self._bot_bindings = {key: frozenset(values) for key, values in mapping.items()}

    def _allowed_bots(self, plugin_name, file_name):
        if file_name:
            values = self._bot_bindings.get(f'{plugin_name}/{file_name}')
            if values is not None:
                return values or None
        return self._bot_bindings.get(plugin_name) or None

    def _apply_bot_bindings(self):
        for item in chain(self._all_handlers, self._all_interceptors, self._all_handler_filters, self._all_api_interceptors):
            item['_allowed_bots'] = self._allowed_bots(item.get('_plugin', ''), item.get('_file', ''))
        # 分发中的事件要读取最新绑定，已开始的出站调用则继续使用原来的中间件和绑定。
        set_api_interceptors(item.copy() for item in self._all_api_interceptors)

    def get_plugin_bots(self):
        return {key: list(values) for key, values in self._plugin_bots.items()}

    async def set_plugin_bots(self, data):
        updated = self._normalize_plugin_bots(data)
        async with self._config_lock:
            content = await asyncio.to_thread(lambda: yaml.safe_dump(updated, allow_unicode=True, sort_keys=False))
            await finish_before_cancel(asyncio.create_task(self._commit_plugin_bots(updated, content)))

    async def _commit_plugin_bots(self, updated, content):
        path = os.path.join(self._base_dir, 'data', 'plugin_bots.yaml')
        await write_text(path, content)
        self._set_bot_bindings(updated)
        self._apply_bot_bindings()
