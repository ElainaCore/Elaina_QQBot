"""基础上下文 — 模块/插件通用"""

import asyncio
import os
from pathlib import Path

import yaml

from core.foundation.atomic import atomic_write_text
from core.foundation.hooks import get_hook_manager
from core.foundation.logging import get_logger
from core.foundation.tasks import finish_in_thread


class BaseContext:
    """基础上下文，提供日志、配置、数据目录等通用能力"""

    __slots__ = ('name', '_root_dir', 'data_dir', 'log', '_hooks', '_pending_hooks', '_closed', '_config_lock')

    def __init__(self, name: str, root_dir: str, module_type: str, hook_manager=None, *, staged=False):
        self.name = name
        self._root_dir = root_dir
        self.data_dir = os.path.join(root_dir, 'data')
        self.log = get_logger(module_type, name)
        self._hooks = hook_manager or get_hook_manager()
        self._pending_hooks: list | None = [] if staged else None
        self._closed = False
        self._config_lock = asyncio.Lock()

    def hook(self, hook_name, *, priority=100, timeout=None):
        def decorator(func):
            self.register_hook(hook_name, func, priority=priority, timeout=timeout)
            return func

        return decorator

    def register_hook(self, hook_name, callback, *, priority=100, timeout=None):
        if self._closed:
            raise RuntimeError('不能为已卸载的扩展注册钩子')
        hook = self._hooks.prepare(hook_name, callback, owner=self.name, priority=priority, timeout=timeout, scope=self)
        if self._pending_hooks is not None:
            self._pending_hooks.append(hook)
        else:
            self._hooks.publish(hook)

    def _bind_hook(self, callback):
        return callback

    def _publish_hooks(self):
        for hook in self._pending_hooks or ():
            self._hooks.publish(hook)
        self._pending_hooks = None

    def _close_hooks(self):
        self._closed = True
        self._pending_hooks = None
        self._hooks.unregister_scope(self)

    async def emit(self, hook_name, *args, **kwargs):
        await self._hooks.emit(hook_name, *args, **kwargs)

    async def pipeline(self, hook_name, data):
        return await self._hooks.pipeline(hook_name, data)

    async def prepare(self) -> None:
        """在扩展初始化前创建数据目录，取消时等待写操作结束再回滚。"""
        await finish_in_thread(os.makedirs, self.data_dir, exist_ok=True)

    def get_data_path(self, filename: str = '') -> str:
        """仅拼接路径，数据目录已在 prepare 中创建。"""
        return os.path.join(self.data_dir, filename) if filename else self.data_dir

    async def ensure_config_async(self, defaults: dict, comments: dict | None = None) -> dict:
        """异步读取或初始化配置，同一个扩展的并发调用共享创建结果。"""
        async with self._config_lock:
            return await finish_in_thread(self.ensure_config, defaults, comments)

    def ensure_config(self, defaults: dict, comments: dict | None = None) -> dict:
        """同步兼容接口。异步回调请使用 await ensure_config_async(defaults)。"""
        config_path = os.path.join(self._root_dir, 'config.yaml')
        if os.path.isfile(config_path):
            try:
                with open(config_path, encoding='utf-8') as f:
                    data = yaml.safe_load(f) or {}
                # 合并默认值
                merged = dict(defaults)
                merged.update(data)
                return merged
            except Exception as e:
                self.log.warning(f'读取配置失败，保留原文件: {e}')
                return dict(defaults)
        # 写入默认配置
        try:
            content = yaml.safe_dump(defaults, allow_unicode=True, default_flow_style=False, sort_keys=False)
            atomic_write_text(Path(config_path), content)
        except Exception as e:
            self.log.warning('写入默认配置失败: %s', e)
        return dict(defaults)
