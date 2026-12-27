"""插件机器人绑定的加载、保存与应用。"""

import asyncio
import os

import yaml

from core.foundation.logging import PLUGIN, get_logger
from core.foundation.tasks import finish_before_cancel
from core.services.files import write_text

log = get_logger(PLUGIN, '管理器')


class _PluginBotsMixin:
    _base_dir: str
    _config_lock: asyncio.Lock
    _plugin_bots: dict[str, list[str]]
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
            bots = list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))
            if bots:
                result[name] = bots
        return result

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

    def _apply_bot_bindings(self):
        for item in (
            *self._all_handlers,
            *self._all_interceptors,
            *self._all_handler_filters,
            *self._all_api_interceptors,
        ):
            item['_allowed_bots'] = _resolve_allowed_bots(
                self._plugin_bots,
                item.get('_plugin', ''),
                item.get('_file', ''),
            )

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
        self._plugin_bots = updated
        self._apply_bot_bindings()


def _resolve_allowed_bots(mapping, plugin_name, file_name):
    if file_name:
        values = mapping.get(f'{plugin_name}/{file_name}')
        if values is not None:
            return frozenset(values) if values else None
    values = mapping.get(plugin_name)
    return frozenset(values) if values else None
