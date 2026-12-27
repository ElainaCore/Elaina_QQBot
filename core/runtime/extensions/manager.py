"""扩展模块的发现、独立启停和资源清理。"""

import asyncio
import importlib.util
import inspect
import json
import os
import sys
from pathlib import Path
from types import ModuleType

from core.foundation.context import BaseContext
from core.foundation.hooks import get_hook_manager
from core.foundation.logging import EXTENSION, get_logger, report_error_async
from core.foundation.python_source import clear_bytecode_cache, read_dict_assignment, valid_extension_path
from core.foundation.tasks import finish_before_cancel, finish_in_thread
from core.services.files import DirectoryUpdate, write_json

log = get_logger(EXTENSION, '管理器')


def _async_lifecycle(module, name):
    callback = getattr(module, name, None)
    if callback is not None and not inspect.iscoroutinefunction(callback):
        raise TypeError(f'模块生命周期函数 {name} 必须使用 async def 定义: {module.__name__}')
    return callback


_LIFECYCLE_TIMEOUT = 30.0


async def _run_lifecycle(callback, *args, timeout=_LIFECYCLE_TIMEOUT):
    if callback is None:
        return None
    async with asyncio.timeout(timeout):
        return await callback(*args)


class ModuleContext(BaseContext):
    """模块上下文"""

    __slots__ = ()

    def __init__(self, name, module_dir, hook_manager, *, staged=False):
        super().__init__(name, module_dir, EXTENSION, hook_manager, staged=staged)

    @property
    def module_dir(self):
        return self._root_dir


class ModuleInfo:
    """已发现模块的信息"""

    __slots__ = (
        'name',
        'display_name',
        'description',
        'module_dir',
        'module',
        'version',
        'author',
        'instance',
        'ctx',
        'error',
        'lock',
        'preparing',
    )

    def __init__(self, name: str, module_dir: str):
        self.name = name
        self.module_dir = module_dir
        self.display_name = name
        self.description = ''
        self.version = '1.0.0'
        self.author = ''
        self.module: ModuleType | None = None
        self.instance: object | None = None
        self.ctx: ModuleContext | None = None
        self.error: str | None = None
        self.lock = asyncio.Lock()
        self.preparing: asyncio.Task | None = None


class ModuleManager:
    """拓展模块管理器"""

    def __init__(self, modules_dir=None, hook_manager=None):
        if modules_dir:
            self._dir = os.path.abspath(modules_dir)
        else:
            self._dir = str(Path(__file__).absolute().parents[3] / 'modules')
        self._hook_manager = hook_manager or get_hook_manager()
        self._modules: dict[str, ModuleInfo] = {}
        self._persist_lock = asyncio.Lock()
        self._closing = False
        self._enabled_file = os.path.join(self._dir, 'modules_enabled.json')
        self._enabled_map: dict[str, bool] = {}

    @property
    def closing(self) -> bool:
        return self._closing

    async def discover(self):
        """只在线程中做文件扫描，回到事件循环再发布发现结果。"""
        async with self._persist_lock:
            self._enabled_map = await asyncio.to_thread(self._load_enabled_map)
        for info in await asyncio.to_thread(self._discover_sync):
            self._remember(info)
        log.info('发现 %d 个模块', len(self._modules))

    def _discover_sync(self):
        os.makedirs(self._dir, exist_ok=True)
        return [info for name in sorted(os.listdir(self._dir)) if (info := self._inspect(name))]

    def _inspect(self, name):
        if not valid_extension_path(self._dir, name):
            return None
        mod_dir = os.path.join(self._dir, name)
        if not self._find_entry(mod_dir):
            return None
        info = ModuleInfo(name, mod_dir)
        meta = self._read_manifest(mod_dir)
        info.display_name = str(meta.get('name') or name)
        for key in ('description', 'version', 'author'):
            if meta.get(key) is not None:
                setattr(info, key, str(meta[key]))
        return info

    def _remember(self, info):
        current = self._modules.get(info.name)
        if current and (current.instance is not None or current.lock.locked()):
            return current
        self._modules[info.name] = info
        return info

    async def discover_module(self, name):
        """上传或新建后刷新指定目录，不替换运行中或正在启停的模块。"""
        info = await asyncio.to_thread(self._inspect, name)
        return self._remember(info) if info and not self._closing else None

    async def install(self, name, staged):
        """在同一模块锁内切换版本。已启用模块必须完成 setup 才能提交更新。"""
        if not await asyncio.to_thread(valid_extension_path, self._dir, name) or self._closing:
            raise ValueError('模块名无效或框架正在关闭')
        target = os.path.join(self._dir, name)
        info = self._modules.setdefault(name, ModuleInfo(name, target))
        async with info.lock:
            if self._closing or self._modules.get(name) is not info:
                raise RuntimeError('模块状态已变化')
            running = info.instance is not None
            update = DirectoryUpdate(staged, target)
            previous_name = info.display_name
            try:
                if running:
                    await self._close_locked(info)
                await finish_in_thread(update.install)
                candidate = await asyncio.to_thread(self._inspect, name)
                if self._closing or candidate is None:
                    raise RuntimeError('框架正在关闭或模块入口不存在')
                info.display_name = candidate.display_name
                if running and not await self._enable_locked(info):
                    raise RuntimeError(info.error or '模块启动未完成')
            except (Exception, asyncio.CancelledError):
                info.display_name = previous_name
                await finish_in_thread(update.rollback)
                if running and not self._closing and info.instance is None:
                    await self._enable_locked(info)
                elif not running and not await asyncio.to_thread(self._find_entry, target):
                    self._modules.pop(name, None)
                raise
            info.version, info.author, info.description = candidate.version, candidate.author, candidate.description
            info.error = None
            await finish_in_thread(update.commit)
            return running

    def _load_enabled_map(self):
        if not os.path.isfile(self._enabled_file):
            return {}
        try:
            with open(self._enabled_file, encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def is_module_enabled_persist(self, name):
        return self._enabled_map.get(name, False)

    async def set_module_enabled_persist(self, name, enabled):
        async with self._persist_lock:
            if self._closing:
                return False
            if self._enabled_map.get(name) is bool(enabled):
                return True
            updated = {**self._enabled_map, name: bool(enabled)}
            try:
                await write_json(self._enabled_file, updated)
            except OSError as error:
                log.warning('保存模块开关失败: %s', error)
                return False
            self._enabled_map = updated
            return True

    async def start_enabled(self):
        """启动已启用的模块"""
        to_start = [n for n in self._modules if self.is_module_enabled_persist(n)]
        if not to_start:
            return
        for name in to_start:
            try:
                await self.enable(name, _persist=False)
            except Exception as e:
                await report_error_async(EXTENSION, name, e)

    async def enable(self, name, _persist=True):
        info = self._modules.get(name)
        if self._closing or not info:
            return False
        async with info.lock:
            if self._closing or self._modules.get(name) is not info:
                return False
            started = info.instance is None
            if started and not await self._enable_locked(info):
                return False
            if not _persist:
                return True
            return await finish_before_cancel(asyncio.create_task(self._commit_switch(info, True, started)))

    async def _commit_switch(self, info, enabled, started=False):
        """写入开关与对应的清理作为一个操作完成，保证持久化失败时可继续使用原状态。"""
        if not await self.set_module_enabled_persist(info.name, enabled):
            if started:
                await self._close_locked(info)
            return False
        if not enabled and info.instance is not None:
            await self._close_locked(info)
            log.info('模块已禁用: %s', info.display_name)
        return True

    async def _prepare(self, info):
        info.ctx = ModuleContext(info.display_name, info.module_dir, self._hook_manager, staged=True)
        info.module = await finish_in_thread(self._import_module, info.name, info.module_dir)
        await info.ctx.prepare()
        return await _run_lifecycle(_async_lifecycle(info.module, 'setup'), info.ctx)

    async def _enable_locked(self, info: ModuleInfo) -> bool:
        if self._closing:
            return False
        caller = asyncio.current_task()
        if caller is None:
            raise RuntimeError('模块启用需要在异步任务中执行')
        cancelling = caller.cancelling()
        info.preparing = asyncio.create_task(self._prepare(info), name=f'module-setup:{info.name}')
        try:
            result = await info.preparing
            if caller.cancelling() > cancelling:
                raise asyncio.CancelledError
            # 等待 setup 时可能已启动停机流程，必须重新检查再发布。
            if self.closing:
                return False
            if info.ctx is None:
                raise RuntimeError('模块初始化未创建上下文')
            info.ctx._publish_hooks()
            info.instance = result if result is not None else True
            info.error = None
            log.info('模块已启用: %s@%s', info.display_name, info.version)
            return True
        except asyncio.CancelledError:
            if caller.cancelling() > cancelling:
                raise
            if not self.closing:
                info.error = '模块初始化任务已取消'
                await report_error_async(EXTENSION, info.name, info.error)
            return False
        except Exception as error:
            info.error = str(error)
            await report_error_async(EXTENSION, info.name, error)
            return False
        finally:
            info.preparing = None
            if info.instance is None and info.ctx is not None:
                await self._close_locked(info)

    async def _close_locked(self, info: ModuleInfo) -> None:
        if info.ctx is not None:
            info.ctx._close_hooks()
        module = info.module
        info.module = info.instance = info.ctx = None
        caller = asyncio.current_task()
        cancelling = caller.cancelling() if caller is not None else 0
        try:
            if module is not None:
                teardown = _async_lifecycle(module, 'teardown_on_shutdown') if self._closing else None
                teardown = teardown or _async_lifecycle(module, 'teardown')
                if teardown is not None:
                    # 隔离清理函数的自取消，同时保留框架停机等外部取消。
                    cleanup = _run_lifecycle(teardown, timeout=3 if self._closing else _LIFECYCLE_TIMEOUT)
                    await asyncio.create_task(cleanup, name=f'module-teardown:{info.name}')
                    if caller is not None and caller.cancelling() > cancelling:
                        raise asyncio.CancelledError
        except asyncio.CancelledError:
            if caller is None or caller.cancelling() > cancelling:
                raise
            log.warning('模块 [%s] 清理时子任务已取消', info.name)
        except Exception as error:
            await report_error_async(EXTENSION, info.name, error)
        finally:
            prefix = f'modules.{info.name}'
            for key in tuple(sys.modules):
                if key == prefix or key.startswith(prefix + '.'):
                    sys.modules.pop(key, None)

    async def disable(self, name, _persist=True):
        info = self._modules.get(name)
        if self._closing or not info:
            return False
        async with info.lock:
            if self._closing or self._modules.get(name) is not info:
                return False
            if _persist:
                return await finish_before_cancel(asyncio.create_task(self._commit_switch(info, False)))
            if info.instance is not None:
                await self._close_locked(info)
            return True

    async def reload(self, name, *, only_if_enabled=False):
        """完整重载持有同一把锁，避免禁用与重载交叉后重新启用。"""
        info = self._modules.get(name)
        if not info or self._closing:
            return False
        async with info.lock:
            if self._closing or self._modules.get(name) is not info:
                return False
            if info.instance is not None:
                await self._close_locked(info)
            elif only_if_enabled:
                return False
            return await self._enable_locked(info)

    def get(self, name):
        info = self._modules.get(name)
        return info.instance if info and info.instance is not None else None

    def is_enabled(self, name):
        info = self._modules.get(name)
        return info.instance is not None if info else False

    def list_modules(self):
        return [
            {
                'name': i.name,
                'display_name': i.display_name,
                'description': i.description,
                'version': i.version,
                'author': i.author,
                'enabled': i.instance is not None,
                'persist_enabled': self.is_module_enabled_persist(i.name),
                'error': i.error,
            }
            for i in self._modules.values()
        ]

    @staticmethod
    def _find_entry(mod_dir):
        path = os.path.join(mod_dir, 'main.py')
        return path if os.path.isfile(path) else None

    @staticmethod
    def _import_module(name, mod_dir):
        entry = os.path.join(mod_dir, 'main.py')
        if not os.path.isfile(entry):
            raise FileNotFoundError(f'模块入口不存在: {mod_dir}')
        clear_bytecode_cache(mod_dir)
        mod_name = f'modules.{name}'
        spec = importlib.util.spec_from_file_location(mod_name, entry, submodule_search_locations=[mod_dir])
        if spec is None or spec.loader is None:
            raise ImportError(f'无法创建模块: {mod_name}')
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _read_manifest(mod_dir):
        return read_dict_assignment(os.path.join(mod_dir, 'main.py'), '__module_meta__')

    def begin_shutdown(self):
        """取消尚未发布的初始化。运行中的模块保留到事件和插件清理完成。"""
        if self._closing:
            return
        self._closing = True
        for info in self._modules.values():
            if info.preparing is not None:
                info.preparing.cancel()

    async def _shutdown_module(self, info):
        async with info.lock:
            if info.instance is not None:
                await self._close_locked(info)

    async def shutdown(self):
        self.begin_shutdown()
        await asyncio.gather(*(self._shutdown_module(info) for info in self._modules.values()))
