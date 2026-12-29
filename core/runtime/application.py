"""应用程序顶层编排，组合所有子系统。"""

import asyncio
import contextlib
import copy
import gc
import os
import signal
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil

from core.foundation.branding import PRODUCT_NAME
from core.foundation.config import cfg
from core.foundation.logging import SYSTEM, get_logger
from core.foundation.logging import setup as setup_logger
from core.foundation.logging import shutdown as shutdown_logger
from core.foundation.tasks import finish_in_thread
from core.plugins._runtime import bind_application
from core.plugins.manager import PluginManager
from core.protocols.onebot.adapter import OneBotAdapter
from core.protocols.onebot.api import OneBotAPI, routed_self_id, set_adapter, set_api_interceptors, set_main_loop
from core.protocols.onebot.connection import ConnectionManager
from core.protocols.onebot.contract import Channel
from core.protocols.onebot.event import OneBotEvent
from core.runtime.embedded.hook_bridge import HookBridge
from core.runtime.embedded.injector import NativeQQInjector
from core.runtime.embedded.manager import EmbeddedQQManager
from core.runtime.event_dispatcher import EventDispatcher
from core.runtime.event_pipeline import EventPipeline
from core.runtime.extensions.hook import HookManager, bind_hook_manager
from core.runtime.extensions.manager import ModuleManager
from core.services.config_watcher import ConfigWatcherService
from core.services.event_log import EventLogRecorder
from core.services.logs import LogService
from core.transport.http import HttpServer

if TYPE_CHECKING:
    from core.runtime.qlinux.manager import QLinuxManager

log = get_logger(SYSTEM, '启动器')

_app = None


def get_app():
    return _app


def _create_qlinux(app):
    from core.runtime.qlinux.manager import QLinuxManager

    return QLinuxManager(app)


def _load_web_panel():
    from web.setup import setup_web_async
    from web.ws import get_broadcast

    return setup_web_async, get_broadcast


def _tune_gc() -> None:
    """为长期运行且支持热重载的进程设置保守 GC 参数。"""
    gc.collect()
    with contextlib.suppress(AttributeError):
        gc.unfreeze()
    gc.set_threshold(700, 10, 10)


class Application:
    """ElainaQQ 应用入口。"""

    def __init__(self, *, adapter: OneBotAdapter | None = None, event_dispatcher: EventDispatcher | None = None):
        """可传入自有适配器和调度器嵌入现有事件循环，资源由应用统一关闭。"""
        self._base_dir = str(Path(__file__).resolve().parents[2])
        self._hook_manager = HookManager()
        self._module_manager: ModuleManager | None = None
        self._plugin_manager: PluginManager | None = None
        self._log_service: LogService | None = None
        self._http_server: HttpServer | None = None
        self._config_watcher: ConfigWatcherService | None = None
        self._adapter = adapter if adapter is not None else OneBotAdapter(self.log_sent_message)
        self._connection_manager: ConnectionManager | None = None
        self._stop_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._restart_requested = False
        self._web_log_cb: Callable[[str, dict], None] | None = None
        self._embedded_qq: EmbeddedQQManager | None = None
        self._embedded_qq_start_task: asyncio.Task[None] | None = None
        self._qlinux_manager: QLinuxManager | None = None
        self._qlinux_start_task: asyncio.Task[None] | None = None
        self._process_injector = NativeQQInjector(self._base_dir)
        self._hook_bridges: dict[int, HookBridge] = {}
        self._hook_bot_ids: dict[HookBridge, str] = {}
        self._hook_lifecycle_lock = asyncio.Lock()
        self._process_injector.register_before_unload(self._before_bridge_unload)
        self._event_pipeline = EventPipeline(self._adapter, event_dispatcher) if event_dispatcher is not None else None
        self._event_log_recorder: EventLogRecorder | None = None
        self._event_api = OneBotAPI(self._adapter)
        self._startup_task: asyncio.Task[None] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._signal_handlers: dict[signal.Signals, tuple[Any, bool]] = {}
        self._static_settings: dict[str, object] = {}

    @property
    def adapter(self):
        return self._adapter

    @property
    def connection_manager(self):
        return self._connection_manager

    @property
    def embedded_qq(self):
        return self._embedded_qq

    @property
    def qlinux(self):
        """QLinux (Lagrange 协议端) 渠道管理器; 未启用时为 None。"""
        return self._qlinux_manager

    @property
    def event_pipeline(self):
        """四渠道共享的事件管线（用于诊断和队列指标）。"""
        return self._event_pipeline

    @property
    def process_injector(self):
        return self._process_injector

    # -- QQ 进程连接 -------------------------------------------------------

    async def prune_hook_bridges(self) -> None:
        """清理 QQ 已退出但管道尚未来得及上报断开的临时接入。"""
        for pid, bridge in list(self._hook_bridges.items()):
            if not (bridge.status.control_open and bridge.status.recv_open) or not await asyncio.to_thread(psutil.pid_exists, pid):
                async with self._hook_lifecycle_lock:
                    if self._hook_bridges.get(pid) is bridge:
                        with contextlib.suppress(Exception):
                            await self._detach_hook_bridge(pid)

    async def attach_hook_bridge(self, pid: int) -> dict:
        """连接一个已登录的 QQ 主进程并开始事件转发。"""
        async with self._hook_lifecycle_lock:
            return await self._attach_hook_bridge(pid)

    async def _before_bridge_unload(self, pid: int) -> None:
        await self.detach_hook_bridge(pid)

    async def _attach_hook_bridge(self, pid: int) -> dict:
        existing = self._hook_bridges.get(pid)
        if existing and existing.status.control_open and existing.status.recv_open:
            self._register_hook_local_bot(existing)
            return {'pid': pid, 'attached': True, 'already': True, **existing.as_status()}
        if existing:
            await self._unregister_hook_local_bot(existing)
            await existing.close()
            self._hook_bridges.pop(pid, None)
        bridge: HookBridge

        async def ingest_hook_event(payload: dict) -> bool:
            # Hook 缺少 self_id 时使用握手账号。
            return await self.ingest_event(
                payload,
                str(bridge.status.uin or ''),
                source=Channel.INJECTED,
            )

        async def on_hook_disconnect() -> None:
            # QQ 退出后清理注入账号。
            current = self._hook_bridges.get(pid)
            if current is bridge:
                self._hook_bridges.pop(pid, None)
                await self._unregister_hook_local_bot(bridge)
                log.info('QQ(pid=%s) 已退出，注入账号接入已清理', pid)

        bridge = HookBridge(pid, on_event=ingest_hook_event,
                            on_disconnect=on_hook_disconnect)

        def sync_login() -> None:
            if self._hook_bridges.get(pid) is bridge:
                self._register_hook_local_bot(bridge)

        bridge.on_login_state = sync_login
        bridge.forward_self_messages = self._self_messages_enabled()
        if not await bridge.connect():
            await bridge.close()
            return {'pid': pid, 'attached': False,
                    'error': '控制/接收管道连接失败或 HELLO 超时'}
        self._hook_bridges[pid] = bridge
        self._register_hook_local_bot(bridge)
        log.info('QQ(pid=%s) 连接已建立 (uin=%s logged_in=%s)',
                 pid, bridge.status.uin or '?', bridge.status.logged_in)
        return {'pid': pid, 'attached': True, **bridge.as_status()}

    async def detach_hook_bridge(self, pid: int) -> dict:
        async with self._hook_lifecycle_lock:
            return await self._detach_hook_bridge(pid)

    async def _detach_hook_bridge(self, pid: int) -> dict:
        bridge = self._hook_bridges.pop(pid, None)
        if bridge is None:
            return {'pid': pid, 'attached': False, 'error': '未连接该进程'}
        await self._unregister_hook_local_bot(bridge)
        await bridge.close()
        log.info('QQ(pid=%s) 连接已断开', pid)
        return {'pid': pid, 'attached': False}

    def _self_messages_enabled(self) -> bool:
        from core.foundation.config import cfg
        return bool(cfg.get('settings', 'embedded_qq.self_message_enabled', True))

    def _apply_hook_bridge_settings(self) -> None:
        """把 self_message_enabled 热应用到所有存活连接（无需重启）。"""
        enabled = self._self_messages_enabled()
        for bridge in self._hook_bridges.values():
            bridge.forward_self_messages = enabled

    def _register_hook_local_bot(self, bridge: HookBridge) -> None:
        """连接成功后把该 QQ 注册为本地动作账号。"""
        uin = str(bridge.status.uin or '').strip()
        adapter = self._adapter
        previous = self._hook_bot_ids.get(bridge)
        if previous and (previous != uin or not bridge.status.logged_in):
            adapter.unregister_local_bot(previous, owner=bridge)
            self._hook_bot_ids.pop(bridge, None)
        if not uin or uin == '0' or not bridge.status.logged_in or adapter.has_local_route(uin, bridge):
            return

        async def _handler(action: str, params: dict, _bridge=bridge):
            result = await _bridge.handle_action(action, params)
            if result is not None or self._embedded_qq is None:
                return result
            # 注入账号的红包动作转交内置管理器。
            self_id = str(_bridge.status.uin or '')
            if action == 'query_red_packet':
                return await self._embedded_qq.query_red_packet(
                    self_id,
                    str(params.get('bill_no') or ''),
                )
            if action in {'grab_red_packet', 'qq_grab_red_packet'}:
                return await self._embedded_qq.grab_red_packet(
                    self_id,
                    str(params.get('bill_no') or ''),
                    send_password_after=bool(params.get('send_password_after')),
                    context=params.get('context') if isinstance(params.get('context'), dict) else None,
                )
            return None

        adapter.register_local_bot(uin, _handler, channel=Channel.INJECTED, owner=bridge)
        self._hook_bot_ids[bridge] = uin
        log.info('本地动作已绑定到 QQ 连接: uin=%s (pid=%s)', uin, bridge.pid)

    async def _unregister_hook_local_bot(self, bridge: HookBridge) -> None:
        uin = self._hook_bot_ids.pop(bridge, None)
        if uin:
            self._adapter.unregister_local_bot(uin, owner=bridge)

    def hook_bridge(self, pid: int) -> HookBridge | None:
        return self._hook_bridges.get(pid)

    def hook_bridges(self) -> list[dict]:
        return [bridge.as_status() for bridge in self._hook_bridges.values()]

    async def reload_connections(self):
        """重新应用 OneBot 连接配置 (网络配置页面保存后调用)"""
        if self._connection_manager:
            await self._connection_manager.reload()

    @property
    def hook_manager(self):
        return self._hook_manager

    @property
    def module_manager(self):
        return self._module_manager

    @property
    def plugin_manager(self):
        return self._plugin_manager

    @property
    def log_service(self):
        return self._log_service

    def _path(self, *parts):
        return os.path.join(self._base_dir, *parts)

    @property
    def closing(self) -> bool:
        return self._shutdown_task is not None

    async def start(self):
        global _app
        if self._startup_task is not None or self._shutdown_task is not None:
            raise RuntimeError('应用实例已启动或已关闭')
        _app = self
        bind_application(self)
        bind_hook_manager(self._hook_manager)
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        if self._restart_requested:
            self._stop_event.set()

        try:
            self._startup_task = asyncio.create_task(self._startup(), name='application-startup')
            try:
                await self._startup_task
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if not self.closing or task is None or task.cancelling():
                    raise
            if not self.closing:
                self._install_signal_handlers()
                await self._stop_event.wait()
        finally:
            # 启动失败（如端口冲突）也要回收已经创建的组件。
            await self.shutdown()
        return self._restart_requested

    async def _startup(self):
        # 1) 配置
        await cfg.init_async(self._path('config'))
        self._static_settings = self._static_setting_values()
        fw_name = cfg.get('settings', 'web.framework_name', PRODUCT_NAME)
        await finish_in_thread(setup_logger, framework_name=fw_name)
        log.info(f'{"=" * 5} {fw_name} 启动中 {"=" * 5}')
        # 2) OneBot 适配器 (每条连接自带 token/secret, 无需全局配置)
        set_adapter(self._adapter)
        set_main_loop(asyncio.get_running_loop())

        # 先创建内置 QQ 管理器，使插件加载钩子可以直接注册原生能力回调。
        # 构造期间会校验本地目录、读取版本和账号文件，完成后才发布实例。
        self._embedded_qq = await finish_in_thread(EmbeddedQQManager, self)

        # QLinux (Lagrange 协议端) 渠道 — 默认启用, 配置显式关闭才禁用
        try:
            _qlinux_cfg = cfg.get('settings', 'qlinux', {}) or {}
            if bool(_qlinux_cfg.get('enabled', True)):
                self._qlinux_manager = await finish_in_thread(_create_qlinux, self)
                log.info('QLinux 渠道已启用')
        except Exception:
            log.exception('QLinux 渠道初始化失败')

        # 3) HTTP 服务器
        self._http_server = HttpServer(self)
        self._http_server.init_app()

        # 4) 模块管理器
        self._module_manager = ModuleManager(self._path('modules'), self._hook_manager)
        await self._module_manager.discover()
        await self._module_manager.start_enabled()

        # 5) 插件管理器
        self._plugin_manager = PluginManager(self._path('plugins'), self._hook_manager)
        self._plugin_manager.set_bot_identity_matcher(self._adapter.allows_self_id)
        owner_ids = cfg.get('settings', 'owner.ids', []) or []
        owner_ids = [str(uid).strip() for uid in owner_ids if str(uid).strip()]
        self._plugin_manager.set_owner_ids(owner_ids)
        await self._plugin_manager.load_all()
        self._plugin_manager.start_watcher()

        # 6) 日志服务
        log_base = self._path('data', cfg.get('settings', 'logging.dir', 'log'))
        log_cfg = cfg.get('settings', 'logging') or {}
        self._log_service = LogService(
            base_dir=log_base,
            wal_mode=log_cfg.get('wal_mode', True) if isinstance(log_cfg, dict) else True,
            insert_interval=log_cfg.get('insert_interval', 2) if isinstance(log_cfg, dict) else 2,
            retention_days=log_cfg.get('retention_days', 30) if isinstance(log_cfg, dict) else 30,
            max_queue_entries=log_cfg.get('max_queue_entries', 100_000) if isinstance(log_cfg, dict) else 100_000,
            max_queue_bytes=log_cfg.get('max_queue_bytes', 128 * 1024 * 1024) if isinstance(log_cfg, dict) else 128 * 1024 * 1024,
            max_batch_size=log_cfg.get('max_batch_size', 500) if isinstance(log_cfg, dict) else 500,
        )
        await self._log_service.start()
        self._event_log_recorder = EventLogRecorder(
            self._log_service,
            lambda log_type, entry: self.push_web_log(log_type, entry),
        )
        if self._event_pipeline is None:
            self._event_pipeline = EventPipeline(self._adapter, EventDispatcher(self._process_event))
        self._event_pipeline.apply_config(cfg.get('settings', 'events') or {})

        # 7) Web 面板由应用编排层装配，HTTP 传输层只维护网络生命周期。
        await self._mount_web_panel()

        # 8) 启动 HTTP 服务
        await self._http_server.start()

        # 8.5) OneBot 连接管理器 (正向 WS 客户端 / HTTP 客户端 / 反向鉴权)
        self._connection_manager = ConnectionManager(self)
        await self._connection_manager.start()

        # 8.6) 内置 QQ 运行时。关闭时由 shutdown 统一回收。
        if self._embedded_qq.enabled and self._embedded_qq.autostart:
            log.info('内置 QQ 运行时已启用')
            self._embedded_qq_start_task = asyncio.create_task(self._embedded_qq.start_enabled(), name='embedded-qq-autostart')
            self._embedded_qq_start_task.add_done_callback(self._report_start_failure)
        elif self._embedded_qq.enabled:
            log.info('Windows 普通注入 QQ 模式：跳过内置 QQ 自动启动与版本检查')

        # 8.7) QLinux 只使用本地已安装的协议端恢复账号，缺失时等用户手动安装。
        if self._qlinux_manager and self._qlinux_manager.needs_restore():
            # 保存任务引用，shutdown 时等待/取消，避免 runner 子进程变孤儿。
            self._qlinux_start_task = asyncio.create_task(
                self._qlinux_manager.restore(), name='qlinux-autostart'
            )

            self._qlinux_start_task.add_done_callback(self._report_start_failure)

        # 9) 配置监视
        self._config_watcher = ConfigWatcherService(interval=5.0, on_reload=self.apply_config)
        self._config_watcher.start()

        _tune_gc()

        log.info(f'启动完成: {len(self._plugin_manager.plugins)} 个插件, {self._plugin_manager.handler_count} 个处理器')

    def request_restart(self) -> bool:
        """请求主循环完成清理后重新拉起进程。"""
        self._restart_requested = True
        if not self._stop_event:
            return False
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._stop_event.set)
        else:
            self._stop_event.set()
        return True

    def _install_signal_handlers(self):
        loop = asyncio.get_running_loop()

        def _handle(signame):
            log.info(f'收到 {signame} 信号')
            if self._stop_event and not self._stop_event.is_set():
                self._stop_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.getsignal(sig)
            try:
                loop.add_signal_handler(sig, _handle, sig.name)
                self._signal_handlers[sig] = (previous, True)
            except (NotImplementedError, RuntimeError):
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(sig, lambda s, f: loop.call_soon_threadsafe(_handle, signal.Signals(s).name))
                    self._signal_handlers[sig] = (previous, False)

    def _restore_signal_handlers(self):
        for sig, (previous, managed) in self._signal_handlers.items():
            with contextlib.suppress(ValueError, OSError, RuntimeError):
                if managed and self._loop is not None:
                    self._loop.remove_signal_handler(sig)
                signal.signal(sig, previous)
        self._signal_handlers.clear()

    async def _mount_web_panel(self) -> None:
        if not self._http_server:
            raise RuntimeError('HTTP 服务尚未初始化')
        try:
            setup_web_async, get_broadcast = await finish_in_thread(_load_web_panel)
            await setup_web_async(self._http_server.app, self, self._base_dir)
            self._http_server.add_shutdown_callback(get_broadcast().shutdown)
        except Exception as error:
            log.error('Web 面板挂载失败: %s', error)

    async def shutdown(self):
        """并发调用共享一次关闭流程，取消等待者不会中断清理。"""
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown_once(), name='application-shutdown')
        await asyncio.shield(self._shutdown_task)

    async def _shutdown_once(self):
        global _app
        log.info('正在关闭...')
        if self._stop_event:
            self._stop_event.set()
        try:
            if self._startup_task is not None and not self._startup_task.done():
                self._startup_task.cancel()
                await asyncio.gather(self._startup_task, return_exceptions=True)
            await self._close_components()
        finally:
            self._restore_signal_handlers()
            self._hook_manager.clear()
            if _app is self:
                bind_application(None)
                bind_hook_manager(None)
                set_adapter(None)
                set_main_loop(None)
                set_api_interceptors(())
                _app = None
            self._loop = None
            log.info('已关闭')
            if self._startup_task is not None:
                await shutdown_logger()

    async def _close_components(self):
        if self._module_manager:
            self._module_manager.begin_shutdown()
        if self._plugin_manager:
            self._plugin_manager.begin_shutdown()
        if self._connection_manager:
            self._connection_manager.begin_shutdown()
        if self._config_watcher:
            self._config_watcher.stop()

        # 先拒收新事件，保留现有出站连接，确保已接收的事件可以完成回复。
        if self._event_pipeline:
            await self._shutdown_step('统一事件管线', self._event_pipeline.shutdown(), timeout=15)
        if self._http_server:
            await self._shutdown_step('HTTP 服务', self._http_server.stop(), timeout=5)
        if self._config_watcher:
            await self._shutdown_step('配置监视', self._config_watcher.shutdown(), timeout=3)
        if self._plugin_manager:
            await self._shutdown_step('插件管理器', self._plugin_manager.shutdown(), timeout=10)
        if self._module_manager:
            await self._shutdown_step('模块管理器', self._module_manager.shutdown(), timeout=10)
        if self._connection_manager:
            await self._shutdown_step('OneBot 连接', self._connection_manager.stop(), timeout=8)
        for task in (self._embedded_qq_start_task, self._qlinux_start_task):
            if task and not task.done():
                task.cancel()
                await self._shutdown_step(task.get_name(), asyncio.gather(task, return_exceptions=True), timeout=5)
        if self._embedded_qq:
            await self._shutdown_step('内置 QQ 进程', self._embedded_qq.stop_all(), timeout=20)
        if self._qlinux_manager:
            await self._shutdown_step('QLinux 协议端', self._qlinux_manager.shutdown(), timeout=10)
        if self._process_injector:
            # 先断开全部 QQ 连接，再回收底层资源
            for pid in list(self._hook_bridges):
                with contextlib.suppress(Exception):
                    await self.detach_hook_bridge(pid)
            await self._shutdown_step('QQ 连接组件', self._process_injector.close(), timeout=15)
        await self._shutdown_step('OneBot 网络会话', self._adapter.close(), timeout=5)
        if self._log_service:
            await self._shutdown_step('日志服务', self._log_service.shutdown(), timeout=10)

    @staticmethod
    async def _shutdown_step(name: str, operation, timeout: float) -> None:
        """限时关闭单个子系统，避免一个组件阻塞整体重启。"""
        try:
            async with asyncio.timeout(timeout):
                await operation
        except TimeoutError:
            log.warning('%s 关闭超时（%.0f 秒），继续回收其他资源', name, timeout)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise
            log.warning('%s 关闭操作已取消，继续回收其他资源', name)
        except Exception as error:
            log.warning('%s 关闭失败: %s', name, error)

    @staticmethod
    def _report_start_failure(task):
        if task.cancelled():
            return
        error = task.exception()
        if error:
            log.error('自动启动任务 %s 失败: %s', task.get_name(), error, exc_info=error)

    async def _process_event(self, event: OneBotEvent) -> None:
        """同一条事件的前置管道、插件链和后置广播共享入口账号。"""
        self_id = event.self_id
        event._api = self._event_api
        hooks = self._hook_manager
        with routed_self_id(self_id):
            try:
                if hooks.has('on_raw_event'):
                    await hooks.emit('on_raw_event', event)
                prepared = await hooks.pipeline('before_event', event) if hooks.has('before_event') else event
                if prepared is None:
                    return
                if not isinstance(prepared, OneBotEvent) or prepared.self_id != self_id:
                    raise ValueError('before_event 必须返回同一账号的 OneBot 事件或 None')
                event = prepared
                event._api = self._event_api
                if self._embedded_qq and event.post_type == 'notice' and event.notice_type == 'red_packet':
                    self._embedded_qq.remember_red_packet_event(event)
                if self._event_log_recorder:
                    try:
                        # 普通日志仅入队，保证快照先于插件对事件的修改。
                        await self._event_log_recorder.log_event(event)
                    except Exception as error:
                        log.warning('事件日志记录失败: %s', error)
                if self._plugin_manager is not None:
                    await self._plugin_manager.dispatch(event)
            finally:
                event.self_id = self_id
                if hooks.has('after_event'):
                    await hooks.emit('after_event', event)

    async def ingest_event(
        self,
        payload: dict,
        default_self_id: str = '',
        source: str = Channel.ONEBOT,
        *,
        websocket: bool = False,
    ) -> bool:
        """所有四种渠道共用的唯一 OneBot 事件入口。"""
        if self.closing or self._event_pipeline is None:
            return False
        return await self._event_pipeline.ingest(
            payload,
            default_self_id,
            source=str(source or Channel.ONEBOT),
            websocket=websocket,
        )

    async def log_sent_message(
        self,
        self_id: str,
        action: str,
        params: dict,
        response: dict,
    ) -> bool:
        """兼容适配器回调，并转交事件日志服务。"""
        if not self._event_log_recorder:
            return False
        return await self._event_log_recorder.log_sent_message(self_id, action, params, response)

    def push_web_log(self, log_type: str, entry: dict):
        if self._web_log_cb:
            self._web_log_cb(log_type, entry)

    @staticmethod
    def _static_setting_values() -> dict[str, object]:
        def snapshot(key: str, default):
            return copy.deepcopy(cfg.get('settings', key, default))

        return {
            'server.host': snapshot('server.host', '127.0.0.1'),
            'server.port': snapshot('server.port', 5201),
            'web.framework_name': snapshot('web.framework_name', PRODUCT_NAME),
            'web.favicon_url': snapshot('web.favicon_url', ''),
            'web.get_recent_contact_enabled': snapshot('web.get_recent_contact_enabled', True),
            'logging.dir': snapshot('logging.dir', 'log'),
            'logging.wal_mode': snapshot('logging.wal_mode', True),
            'embedded_qq.enabled': snapshot('embedded_qq.enabled', True),
            'qlinux.enabled': snapshot('qlinux.enabled', True),
            'embedded_qq.bridge_port_start': snapshot('embedded_qq.bridge_port_start', 30010),
            'embedded_qq.command': snapshot('embedded_qq.command', ''),
            'embedded_qq.qq_path': snapshot('embedded_qq.qq_path', ''),
            'embedded_qq.windows_hook_launch': snapshot('embedded_qq.windows_hook_launch', False),
            'embedded_qq.packet_backend': snapshot('embedded_qq.packet_backend', 'auto'),
            'embedded_qq.packet_verbose': snapshot('embedded_qq.packet_verbose', False),
            'embedded_qq.packet_o3_hook': snapshot('embedded_qq.packet_o3_hook', False),
            'embedded_qq.packet_bypass': snapshot('embedded_qq.packet_bypass', {}),
            'embedded_qq.data_dir': snapshot('embedded_qq.data_dir', 'data/qq'),
            'embedded_qq.headless': snapshot('embedded_qq.headless', True),
            'embedded_qq.single_process': snapshot('embedded_qq.single_process', False),
            'embedded_qq.accounts': tuple(snapshot('embedded_qq.accounts', []) or ()),
        }

    async def apply_config(self, name: str) -> dict[str, list[str]]:
        """把已重新读取的配置应用到可热更新组件。"""
        version = cfg.loaded_version(name)
        if name == 'connections':
            await self.reload_connections()
            if self._config_watcher:
                self._config_watcher.mark_current(name, version)
            return {'restart_required': []}
        if name != 'settings':
            return {'restart_required': []}

        if self._plugin_manager:
            owner_ids = cfg.get('settings', 'owner.ids', []) or []
            self._plugin_manager.set_owner_ids([str(uid).strip() for uid in owner_ids if str(uid).strip()])
        if self._event_pipeline is not None:
            self._event_pipeline.apply_config(cfg.get('settings', 'events') or {})
        if self._log_service:
            log_cfg = cfg.get('settings', 'logging') or {}
            if isinstance(log_cfg, dict):
                self._log_service.update_config(
                    insert_interval=log_cfg.get('insert_interval', 2),
                    retention_days=log_cfg.get('retention_days', 30),
                    max_queue_entries=log_cfg.get('max_queue_entries', 100_000),
                    max_queue_bytes=log_cfg.get('max_queue_bytes', 128 * 1024 * 1024),
                    max_batch_size=log_cfg.get('max_batch_size', 500),
                )
        if self._qlinux_manager:
            await self._qlinux_manager.reload_sign_service()
        current = self._static_setting_values()
        restart_required = [key for key, initial in self._static_settings.items() if current.get(key) != initial]
        self._apply_hook_bridge_settings()
        if self._config_watcher:
            self._config_watcher.mark_current(name, version)
        return {'restart_required': restart_required}
