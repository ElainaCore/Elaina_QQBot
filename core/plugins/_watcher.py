"""插件文件监视与代码热重载。"""

import asyncio
import contextlib
import os
from typing import TYPE_CHECKING

from core.foundation.logging import PLUGIN, get_logger, report_error_async
from core.plugins.context import PluginInfo

log = get_logger(PLUGIN, '管理器')


class _WatcherMixin:
    """监视插件文件变更并自动热重载。"""

    _plugins: dict[str, PluginInfo]
    _closing: bool
    _watcher_task: asyncio.Task[None] | None
    _watcher_running: bool

    if TYPE_CHECKING:
        async def load(self, name: str, *, expected: PluginInfo | None = None) -> None: ...

    @staticmethod
    def _scan_plugin_mtimes(pdir: str) -> dict[str, tuple[int, int]]:
        result = {}
        for root, dirs, files in os.walk(pdir):
            dirs[:] = [name for name in dirs if name != '__pycache__' and not name.startswith('.')]
            for filename in files:
                if filename.endswith('.py'):
                    path = os.path.join(root, filename)
                    with contextlib.suppress(OSError):
                        stat = os.stat(path)
                        result[path] = (stat.st_mtime_ns, stat.st_size)
        return result

    def _detect_changed_plugins(
        self, snapshot: tuple[PluginInfo, ...]
    ) -> list[tuple[PluginInfo, dict[str, tuple[int, int]]]]:
        # 后台线程只读快照，插件注册表和指纹均由事件循环更新。
        changed = []
        for plugin in snapshot:
            current = self._scan_plugin_mtimes(plugin.plugin_dir)
            if current != plugin.mtimes:
                changed.append((plugin, current))
        return changed

    async def _watch_once(self):
        snapshot = tuple(p for p in self._plugins.values() if p.enabled)
        if self._closing or not snapshot:
            return
        for plugin, current in await asyncio.to_thread(self._detect_changed_plugins, snapshot):
            if self._closing:
                return
            if self._plugins.get(plugin.name) is not plugin or not plugin.enabled:
                continue
            # 只对同一版本尝试一次。失败保留旧版本，下一次文件变化再重试。
            plugin.mtimes = current
            try:
                await self.load(plugin.name, expected=plugin)
            except Exception as error:
                await report_error_async(PLUGIN, plugin.name, error)

    async def _watcher_loop(self):
        while self._watcher_running:
            try:
                await asyncio.sleep(2)
                await self._watch_once()
            except asyncio.CancelledError:
                break
            except Exception as error:
                log.warning('插件文件监视失败: %s', error)

    def start_watcher(self):
        if self._closing or (self._watcher_task and not self._watcher_task.done()):
            return
        self._watcher_running = True
        self._watcher_task = asyncio.create_task(
            self._watcher_loop(),
            name='plugin-file-watcher',
        )
        log.info('插件文件监视已启动')

    def stop_watcher(self):
        self._watcher_running = False
        if self._watcher_task and not self._watcher_task.done():
            self._watcher_task.cancel()
