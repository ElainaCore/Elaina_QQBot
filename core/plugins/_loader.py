"""以单一入口异步发现和加载插件。"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import time
import types
from typing import TYPE_CHECKING

from core.foundation.logging import PLUGIN, get_logger, report_error_async
from core.foundation.python_source import clear_bytecode_cache, valid_extension_path
from core.foundation.tasks import finish_before_cancel, finish_in_thread
from core.plugins.context import PluginContext, PluginInfo, plugin_scope
from core.plugins.decorators import (
    PluginRegistrations,
    registration_scope,
)
from core.plugins.identity import ENTRY_FILE, callback_submodule
from core.protocols.onebot.api import api_call_source
from core.services.files import DirectoryUpdate

log = get_logger(PLUGIN, '管理器')


async def _run_hooks(
    funcs,
    plugin_name: str,
    context: PluginContext,
    *,
    phase: str,
    continue_on_error: bool = False,
    timeout: float = 30,
) -> None:
    caller = asyncio.current_task()
    cancelling = caller.cancelling() if caller is not None else 0
    for func in funcs:
        try:
            with plugin_scope(context), api_call_source(plugin_name):
                async with asyncio.timeout(timeout if timeout > 0 else None):
                    if continue_on_error:
                        # 各卸载钩子单独运行，自取消只影响当前钩子。
                        await asyncio.create_task(func(), name=f'plugin-cleanup:{plugin_name}')
                    else:
                        await func()
                if caller is not None and caller.cancelling() > cancelling:
                    raise asyncio.CancelledError
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, asyncio.CancelledError) and (caller is None or caller.cancelling() > cancelling):
                raise
            if continue_on_error:
                await report_error_async(
                    PLUGIN,
                    plugin_name,
                    error if isinstance(error, Exception) else RuntimeError('插件生命周期子任务已取消'),
                    context={'phase': phase, 'hook': func.__qualname__},
                )
                continue
            raise RuntimeError(
                f'插件 [{plugin_name}] 的 {phase} 钩子 [{func.__qualname__}] 执行失败: {error}'
            ) from error


def _read_plugin_meta(module) -> dict[str, str]:
    raw = getattr(module, '__plugin_meta__', None)
    if not isinstance(raw, dict):
        return {}
    allowed = {'name', 'author', 'description', 'version', 'github', 'homepage', 'license'}
    return {key: str(value) for key, value in raw.items() if key in allowed and value}


def _discover_plugins(plugins_dir: str) -> list[str]:
    if not os.path.isdir(plugins_dir):
        os.makedirs(plugins_dir, exist_ok=True)
        return []
    return sorted(
        name
        for name in os.listdir(plugins_dir)
        if valid_extension_path(plugins_dir, name)
        and os.path.isfile(os.path.join(plugins_dir, name, ENTRY_FILE))
    )


class _LoaderMixin:
    """将每个插件作为以 main.py 为入口的独立包加载。"""

    _configuration_loaded: bool
    _dir: str
    _lock: asyncio.Lock
    _config_lock: asyncio.Lock
    _closing: bool
    _preparing: asyncio.Task[None] | None
    _retiring: asyncio.Task[None] | None
    _shutdown_hook_timeout = 3.0
    _plugins: dict[str, PluginInfo]
    _plugin_bots: dict[str, list[str]]
    _disabled_plugins: set[str]

    if TYPE_CHECKING:
        # 由 PluginManager 与机器人绑定混入类提供。
        def _load_plugin_bots(self) -> dict[str, list[str]]: ...
        def _set_bot_bindings(self, mapping: dict[str, list[str]]) -> None: ...
        def _load_disabled_plugins(self) -> set[str]: ...
        def _rebuild_handler_list(self) -> None: ...
        def is_disabled(self, name: str) -> bool: ...
        @staticmethod
        def _scan_plugin_mtimes(pdir: str) -> dict[str, tuple[int, int]]: ...
        @property
        def handler_count(self) -> int: ...

    async def load_all(self) -> None:
        async with self._config_lock:
            if not self._configuration_loaded:
                # 工作线程只读取快照，被取消时不会在后台覆盖较新的配置。
                bindings, self._disabled_plugins = await asyncio.gather(
                    asyncio.to_thread(self._load_plugin_bots),
                    asyncio.to_thread(self._load_disabled_plugins),
                )
                self._set_bot_bindings(bindings)
                self._configuration_loaded = True
        names = await asyncio.to_thread(_discover_plugins, self._dir)
        self._discovered_plugins = set(names)
        loaded = skipped = failed = 0
        for name in names:
            if name in self._disabled_plugins:
                skipped += 1
                log.info('插件 [%s] 已禁用', name)
                continue
            try:
                await self.load(name)
                loaded += 1
            except Exception as error:
                failed += 1
                await report_error_async(PLUGIN, name, error, context={'阶段': '加载'})
        self._rebuild_handler_list()
        log.info(
            '插件加载完成: %d/%d（失败 %d，禁用 %d），共 %d 个处理器',
            loaded,
            len(names),
            failed,
            skipped,
            self.handler_count,
        )

    async def install(self, name: str, staged: str) -> bool:
        """更新已运行插件时保留上一版目录，加载失败后与内存状态一同恢复。"""
        async with self._lock:
            if not await asyncio.to_thread(valid_extension_path, self._dir, name):
                raise ValueError('插件路径无效')
            if self._closing:
                raise RuntimeError('框架正在关闭')
            update = DirectoryUpdate(staged, os.path.join(self._dir, name))
            plugin = self._plugins.get(name)
            running = plugin is not None and plugin.enabled
            previous = None
            try:
                await finish_in_thread(update.install)
                if self._closing:
                    raise RuntimeError('框架正在关闭')
                if running:
                    previous = await self._load_locked(name)
            except (Exception, asyncio.CancelledError):
                await finish_in_thread(update.rollback)
                raise
            self._discovered_plugins.add(name)
            # 新版已经发布。清理旧资源时即使请求取消，也不能再回滚磁盘版本。
            try:
                await finish_in_thread(update.commit)
            finally:
                if previous is not None:
                    await self._run_unload_hooks(previous)
            return running

    async def load(self, name: str, *, expected: PluginInfo | None = None) -> None:
        async with self._lock:
            previous = await self._load_locked(name, expected)
            if previous is not None:
                await self._run_unload_hooks(previous)

    def _check_load_allowed(self, name: str) -> None:
        if self._closing:
            raise RuntimeError('框架正在关闭，不能加载插件')
        if self.is_disabled(name):
            raise RuntimeError(f'插件 [{name}] 已禁用')

    async def _run_setup(self, name: str, context: PluginContext, callbacks) -> None:
        """初始化失败只影响该插件，外层加载任务被取消时仍须回滚。"""
        caller = asyncio.current_task()
        if caller is None:
            raise RuntimeError('插件初始化需要在异步任务中执行')
        cancelling = caller.cancelling()
        self._preparing = asyncio.create_task(
            _run_hooks(list(callbacks), name, context, phase='on_load'),
            name=f'plugin-setup:{name}',
        )
        try:
            await self._preparing
            # 插件可能捕获并消化了外层传入的取消。
            if caller.cancelling() > cancelling:
                raise asyncio.CancelledError
        except asyncio.CancelledError as exc:
            if caller.cancelling() > cancelling:
                raise
            if self._closing:
                raise RuntimeError('框架正在关闭，取消插件初始化') from exc
            raise RuntimeError(f'插件 [{name}] 的初始化任务已取消') from exc
        finally:
            self._preparing = None

    async def _load_locked(self, name, expected=None) -> PluginInfo | None:
        """准备并发布新版本，成功后由调用方在回滚范围外清理旧版。"""
        if not await asyncio.to_thread(valid_extension_path, self._dir, name):
            raise ValueError('插件路径无效')
        plugin_dir = os.path.join(self._dir, name)
        entry_path = os.path.join(plugin_dir, ENTRY_FILE)
        if expected is not None and self._plugins.get(name) is not expected:
            return None
        mtimes = expected.mtimes if expected is not None else await asyncio.to_thread(self._scan_plugin_mtimes, plugin_dir)
        if entry_path not in mtimes:
            raise FileNotFoundError(f'插件入口不存在: {entry_path}')
        self._check_load_allowed(name)
        old_plugin = self._plugins.get(name)
        from core.plugins.web_pages import (
            has_resources_by_owner,
            resource_registration_scope,
            restore_resources_by_owner,
            snapshot_resources_by_owner,
        )

        old_resources = snapshot_resources_by_owner(name)
        plugin_context = PluginContext(name, plugin_dir, self)
        await plugin_context.prepare()
        old_modules = self._pop_modules(name)
        started = time.perf_counter()
        registrations = PluginRegistrations()
        plugin = None
        try:
            with (
                plugin_scope(plugin_context),
                registration_scope(registrations),
                resource_registration_scope() as new_resources,
                api_call_source(name),
            ):
                module = await finish_in_thread(
                    self._import_plugin,
                    name,
                    plugin_dir,
                    entry_path,
                )
                if registrations.count == 0 and not plugin_context._pending_hooks and not has_resources_by_owner(name):
                    raise RuntimeError(
                        f'插件 [{name}] 没有注册任何能力；'
                        '请从公开的 core.plugins API 导入装饰器'
                    )
                self._check_load_allowed(name)
                if registrations.on_load:
                    await self._run_setup(name, plugin_context, registrations.on_load)
            handlers, on_load, on_unload, interceptors, filters, api_interceptors = registrations.snapshot()
            for registry in (handlers, interceptors, filters, api_interceptors):
                for item in registry:
                    # 在卸载旧版本前验证排序和执行参数，避免发布索引时才发现配置错误。
                    item['priority'] = float(item['priority'])
                    if item.get('timeout') is not None:
                        item['timeout'] = float(item['timeout'])
                    if 'cooldown' in item:
                        item['cooldown'] = float(item['cooldown'] or 0)
                    item['_file'] = callback_submodule(item['func'], name)
            plugin = _finalize_plugin(
                name,
                plugin_dir,
                module,
                plugin_context,
                handlers,
                on_load,
                on_unload,
                interceptors,
                filters,
                api_interceptors,
                started,
            )
            plugin.mtimes = mtimes
            self._check_load_allowed(name)
            if old_plugin is not None:
                plugin.enabled = old_plugin.enabled

            # 启动成功后同步切换所有入口，避免旧版在异步释放资源时继续收到请求。
            restore_resources_by_owner(name, new_resources)
            self._plugins[name] = plugin
            self._discovered_plugins.add(name)
            self._rebuild_handler_list()
            plugin_context._publish_hooks()
            if old_plugin is not None:
                old_plugin.ctx._close_hooks()
            log.info(
                '插件 [%s] 已加载（%d 个处理器，%d 个拦截器，%.2f 秒）',
                name,
                len(plugin.handlers),
                len(plugin.interceptors),
                plugin.load_time,
            )
            return old_plugin
        except (Exception, asyncio.CancelledError) as error:
            plugin_context._close_hooks()
            try:
                with resource_registration_scope():
                    await _run_hooks(
                        list(registrations.on_unload),
                        name,
                        plugin_context,
                        phase='rollback',
                        continue_on_error=True,
                        timeout=self._shutdown_hook_timeout if self._closing else 30,
                    )
            finally:
                self._drop_modules(name)
                self._restore_modules(name, old_modules)
                restore_resources_by_owner(name, old_resources)
                if plugin is not None and self._plugins.get(name) is plugin:
                    if old_plugin is None:
                        self._plugins.pop(name, None)
                    else:
                        self._plugins[name] = old_plugin
                    self._rebuild_handler_list()
            if isinstance(error, asyncio.CancelledError) or isinstance(error, RuntimeError) and str(error).startswith(f'插件 [{name}]'):
                raise
            raise RuntimeError(f'插件 [{name}] 加载失败: {error}') from error

    async def reload(self, name: str) -> bool:
        await self.load(name)
        return True

    async def unload(self, name: str) -> bool:
        async with self._lock:
            plugin = self._plugins.pop(name, None)
            if plugin is None:
                return False
            # 卸载钩子可能异步释放连接等资源，先撤销新事件和请求的入口。
            self._rebuild_handler_list()
            await self._unload_plugin(plugin)
            return True

    async def _unload_plugin(self, plugin: PluginInfo) -> None:
        from core.plugins.web_pages import clear_resources_by_owner

        name = plugin.name
        plugin.ctx._close_hooks()
        clear_resources_by_owner(name)
        try:
            await self._run_unload_hooks(plugin)
        finally:
            self._drop_modules(name)

    async def _run_unload_hooks(self, plugin: PluginInfo) -> None:
        from core.plugins.web_pages import resource_registration_scope

        if not plugin.on_unload_funcs:
            return
        with resource_registration_scope():
            cleanup = _run_hooks(
                plugin.on_unload_funcs,
                plugin.name,
                plugin.ctx,
                phase='on_unload',
                continue_on_error=True,
                timeout=self._shutdown_hook_timeout if self._closing else 30,
            )
            if self._closing:
                await cleanup
                return
            # 正常卸载与重载共用管理锁，同一时刻只会有一个等待清理的旧版本。
            self._retiring = asyncio.create_task(cleanup, name=f'plugin-unload:{plugin.name}')
            try:
                await finish_before_cancel(self._retiring)
            finally:
                self._retiring = None

    @staticmethod
    def _drop_modules(name: str) -> None:
        _LoaderMixin._pop_modules(name)

    @staticmethod
    def _pop_modules(name: str) -> dict[str, types.ModuleType]:
        prefix = f'plugins.{name}'
        removed = {}
        for module_name in tuple(sys.modules):
            if module_name == prefix or module_name.startswith(f'{prefix}.'):
                removed[module_name] = sys.modules.pop(module_name)
        package = sys.modules.get('plugins')
        if package is not None:
            package.__dict__.pop(name, None)
        return removed

    @staticmethod
    def _restore_modules(name: str, modules: dict[str, types.ModuleType]) -> None:
        if not modules:
            return
        sys.modules.update(modules)
        package = sys.modules.get('plugins')
        root = modules.get(f'plugins.{name}')
        if package is not None and root is not None:
            setattr(package, name, root)

    @staticmethod
    def _import_plugin(name: str, plugin_dir: str, entry_path: str):
        # 卸载后再启用、首次导入失败后再试也可能遇到同秒同长度的旧字节码。
        clear_bytecode_cache(plugin_dir)
        package_root = os.path.dirname(plugin_dir)
        package = sys.modules.get('plugins')
        if package is None:
            package = types.ModuleType('plugins')
            sys.modules['plugins'] = package
        package.__path__ = [package_root]

        module_name = f'plugins.{name}'
        spec = importlib.util.spec_from_file_location(
            module_name,
            entry_path,
            submodule_search_locations=[plugin_dir],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f'无法创建插件模块: {module_name}')
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        setattr(package, name, module)
        return module


def _finalize_plugin(
    name,
    plugin_dir,
    module,
    context,
    handlers,
    on_load,
    on_unload,
    interceptors,
    handler_filters,
    api_interceptors,
    started,
):
    plugin = PluginInfo(name, plugin_dir, context)
    plugin.module = module
    plugin.handlers = handlers
    plugin.on_load_funcs = on_load
    plugin.on_unload_funcs = on_unload
    plugin.interceptors = interceptors
    plugin.handler_filters = handler_filters
    plugin.api_interceptors = api_interceptors
    plugin.load_time = time.perf_counter() - started
    plugin.meta = _read_plugin_meta(module)
    return plugin
