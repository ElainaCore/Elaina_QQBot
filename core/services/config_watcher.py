"""配置文件监视服务 (异步架构)"""

import asyncio
import os

from core.foundation.config import FileVersion, cfg
from core.foundation.logging import SYSTEM, get_logger
from core.foundation.tasks import invoke_callback

log = get_logger(SYSTEM, '配置监视')


class ConfigWatcherService:
    """异步检查配置文件变更并热加载"""

    def __init__(self, interval: float = 5.0, on_reload=None):
        self._interval = interval
        self._on_reload = on_reload
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._mtimes: dict[str, FileVersion] = {}

    def start(self):
        if self._running and self._task and not self._task.done():
            return
        for name in ('settings', 'connections'):
            self.mark_current(name)
        self._running = True
        self._task = asyncio.create_task(self._watch_loop(), name='config-watcher')

    def stop(self):
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()

    async def shutdown(self):
        """停止并等待监视任务退出。"""
        self.stop()
        task, self._task = self._task, None
        if task:
            await asyncio.gather(task, return_exceptions=True)

    def mark_current(self, name: str, version: FileVersion | None = None) -> None:
        """只标记已读取的版本，应用过程中出现的新编辑留给下一轮扫描。"""
        if version is None:
            version = cfg.loaded_version(name)
        if version is not None:
            self._mtimes[name] = version
        else:
            self._mtimes.pop(name, None)

    def forget(self, name: str) -> None:
        self._mtimes[name] = (-1, -1)

    async def _watch_loop(self):
        config_dir = cfg._config_dir
        if not config_dir:
            return
        while self._running:
            try:
                await asyncio.sleep(self._interval)
                versions = await asyncio.to_thread(self._scan, config_dir)
                for name, fingerprint in versions.items():
                    # 工作线程只返回磁盘快照，避免与面板保存同时写入监视器状态。
                    if self._mtimes.get(name, cfg.loaded_version(name)) == fingerprint:
                        continue
                    try:
                        loaded = await cfg.reload_async(name)
                        if not loaded:
                            self.forget(name)
                            log.warning('配置热加载失败，继续使用旧配置: %s.yaml', name)
                            continue
                        loaded_version = cfg.loaded_version(name)
                        result = await invoke_callback(self._on_reload, name) if self._on_reload else None
                        self.mark_current(name, loaded_version)
                        restart_fields = list((result or {}).get('restart_required', ()))
                        if restart_fields:
                            log.warning('配置已读取，但以下字段需重启生效: %s', ', '.join(restart_fields))
                        else:
                            log.info('配置热加载已应用: %s.yaml', name)
                    except asyncio.CancelledError:
                        task = asyncio.current_task()
                        if task is None or task.cancelling():
                            raise
                        self.forget(name)
                        log.warning('配置应用的子任务已取消，将在下次扫描重试 [%s]', name)
                    except Exception as error:
                        self.forget(name)
                        log.warning('配置热加载应用失败，将在下次扫描重试 [%s]: %s', name, error)
            except asyncio.CancelledError:
                break
            except Exception as error:
                log.warning('配置监视失败: %s', error)

    @staticmethod
    def _scan(config_dir: str) -> dict[str, FileVersion]:
        versions: dict[str, FileVersion] = {}
        try:
            filenames = os.listdir(config_dir)
        except OSError as error:
            log.warning('扫描配置文件失败: %s', error)
            return versions
        for fname in filenames:
            if not fname.endswith('.yaml') or fname.endswith('.example.yaml'):
                continue
            name = fname[:-5]
            path = os.path.join(config_dir, fname)
            try:
                stat = os.stat(path)
            except FileNotFoundError:
                continue
            except OSError as error:
                log.warning('获取配置文件状态失败 [%s]: %s', name, error)
                continue
            versions[name] = (stat.st_mtime_ns, stat.st_size)
        return versions
