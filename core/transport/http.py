"""HTTP 服务器 — 基于 aiohttp"""

import asyncio
import contextlib
import ipaddress
import time
from collections.abc import Callable

from aiohttp import web

from core.foundation.config import cfg
from core.foundation.logging import SYSTEM, get_logger
from core.foundation.tasks import invoke_callback
from core.protocols.onebot.connection import MAX_ONEBOT_EVENT_SIZE, ConnType, close_websockets, iter_ws_events
from core.protocols.onebot.contract import FIELD_ALIASES, Channel, first_field

log = get_logger(SYSTEM, 'HTTP')

_MAX_REQUEST_SIZE = 132 * 1024 * 1024


def _local_port(request: web.Request):
    """获取该请求实际进入的本地监听端口 (用于按连接区分鉴权)"""
    try:
        sock = request.transport.get_extra_info('sockname') if request.transport else None
        if sock and len(sock) >= 2:
            return int(sock[1])
    except Exception:
        pass
    return request.url.port


def _is_loopback_peer(remote: str | None) -> bool:
    """只根据 TCP 对端地址判断本机连接，不信任可伪造的转发请求头。"""
    try:
        address = ipaddress.ip_address(str(remote or '').split('%', 1)[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return address.is_loopback
    except ValueError:
        return False


class HttpServer:
    """aiohttp HTTP 服务器"""

    def __init__(self, app_instance):
        self._app_instance = app_instance
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._request_total = 0
        self._request_active = 0
        self._request_last_time = time.monotonic()
        self._request_last_total = 0
        self._shutdown_callbacks: list[Callable[[], object]] = []

    @property
    def app(self) -> web.Application:
        if self._app is None:
            raise RuntimeError('HTTP 应用尚未初始化')
        return self._app

    def init_app(self):
        """初始化 aiohttp 应用"""
        self._app = web.Application(
            middlewares=[self._metrics_middleware, self._onebot_fallback],
            client_max_size=_MAX_REQUEST_SIZE,
        )

        # OneBot HTTP 事件回调
        self._app.router.add_post('/', self._handle_onebot_http)
        self._app.router.add_post('/onebot/v11/', self._handle_onebot_http)
        self._app.router.add_post('/onebot/v11/http', self._handle_onebot_http)
        self._app.router.add_post('/OneBotv11', self._handle_onebot_http)

        # OneBot 长连接
        self._app.router.add_get('/onebot/v11/', self._handle_onebot_ws)
        self._app.router.add_get('/onebot/v11/ws', self._handle_onebot_ws)
        self._app.router.add_get('/OneBotv11', self._handle_onebot_ws)

        # 健康检查
        self._app.router.add_get('/health', self._handle_health)

    @web.middleware
    async def _onebot_fallback(self, request: web.Request, handler):
        """主端口的自定义路径跟随热重载；已有 Web、插件和健康检查路由优先。"""
        if request.method in ('GET', 'POST') and isinstance(request.match_info.http_exception, (web.HTTPNotFound, web.HTTPMethodNotAllowed)):
            manager = getattr(self._app_instance, 'connection_manager', None)
            kind = ConnType.WS_REVERSE if request.method == 'GET' else ConnType.HTTP_SERVER
            if manager and manager.server_connection_enabled(kind, _local_port(request), request.path, main_only=True):
                if kind == ConnType.WS_REVERSE:
                    return await self._handle_onebot_ws(request)
                return await self._handle_onebot_http(request)
        return await handler(request)

    @web.middleware
    async def _metrics_middleware(self, request: web.Request, handler):
        self._request_active += 1
        try:
            return await handler(request)
        finally:
            self._request_active = max(0, self._request_active - 1)
            self._request_total += 1

    def request_metrics(self) -> dict:
        now = time.monotonic()
        elapsed = max(now - self._request_last_time, 0.1)
        rate = max(self._request_total - self._request_last_total, 0) / elapsed
        self._request_last_time = now
        self._request_last_total = self._request_total
        return {
            'total': self._request_total,
            'active': self._request_active,
            'rate': round(rate, 2),
        }

    def add_shutdown_callback(self, callback: Callable[[], object]) -> None:
        """注册关闭回调。异步回调在本循环执行，同步回调在线程中执行。"""
        if callback not in self._shutdown_callbacks:
            self._shutdown_callbacks.append(callback)

    async def _run_shutdown_callbacks(self) -> None:
        callbacks, self._shutdown_callbacks = self._shutdown_callbacks, []
        for callback in reversed(callbacks):
            try:
                await invoke_callback(callback)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
                log.warning('HTTP 扩展关闭回调已取消，继续关闭其他组件')
            except Exception as error:
                log.warning('HTTP 扩展关闭失败: %s', error)

    async def start(self, bind_timeout: float = 15, retry_interval: float = 0.5):
        """启动 HTTP 服务器，端口短暂占用时在限定时间内重试。"""
        if self._app is None:
            raise RuntimeError('HTTP 应用尚未初始化')
        host = cfg.get('settings', 'server.host', '127.0.0.1')
        port = cfg.get('settings', 'server.port', 5201)

        self._runner = web.AppRunner(self._app, shutdown_timeout=3)
        await self._runner.setup()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0, bind_timeout)
        first_failure = True
        while True:
            try:
                site = web.TCPSite(self._runner, host, port, reuse_address=True)
                await site.start()
                self._site = site
                break
            except OSError as error:
                if loop.time() >= deadline:
                    await self._runner.cleanup()
                    self._runner = None
                    raise RuntimeError(f'HTTP 端口绑定失败: {host}:{port}') from error
                if first_failure:
                    log.warning('端口 %s:%s 暂不可用，等待旧进程释放', host, port)
                    first_failure = False
                await asyncio.sleep(max(0.05, retry_interval))

        log.info(f'HTTP 服务器启动: {host}:{port}')
        log.info(f'OneBot 地址: ws://{host}:{port}/OneBotv11')
        log.info(f'Web 管理面板: http://{host}:{port}/web/')

    async def stop(self, timeout: float = 5):
        """停止接收新连接，并发关闭 OneBot 和面板长连接，再回收 aiohttp 服务。"""
        if self._site:
            with contextlib.suppress(Exception):
                await self._site.stop()
        adapter = getattr(self._app_instance, 'adapter', None)
        sockets = tuple(getattr(adapter, 'websockets', {}).values())
        await asyncio.gather(close_websockets(sockets, timeout=1.0), self._run_shutdown_callbacks())
        if self._runner:
            try:
                async with asyncio.timeout(timeout):
                    await self._runner.cleanup()
            except TimeoutError:
                log.warning('HTTP 关闭超时, 强制结束')
            except Exception as error:
                log.warning('HTTP 关闭失败: %s', error)
        self._site = None
        self._runner = None

    async def _handle_onebot_http(self, request: web.Request):
        """处理 OneBot HTTP 回调"""
        adapter = self._app_instance.adapter
        if not adapter:
            return web.Response(status=503)

        port, path = _local_port(request), request.path
        connection_manager = self._app_instance.connection_manager
        if not connection_manager or not connection_manager.server_connection_enabled(ConnType.HTTP_SERVER, port, path):
            return web.Response(status=503, text='OneBot HTTP 网络接入未启用')

        endpoints = adapter.reverse_http_secrets
        if not adapter.expected_http_secret(port, path) and not _is_loopback_peer(request.remote):
            return web.Response(status=401, text='非本机 OneBot HTTP 接入必须配置签名密钥')

        if request.content_length and request.content_length > MAX_ONEBOT_EVENT_SIZE:
            return web.Response(status=413, text='OneBot 事件过大')
        # 分块上传和压缩请求不能仅依赖 Content-Length。
        body = bytearray()
        async for chunk in request.content.iter_chunked(256 * 1024):
            if len(body) + len(chunk) > MAX_ONEBOT_EVENT_SIZE:
                return web.Response(status=413, text='OneBot 事件过大')
            body.extend(chunk)
        if not body:
            return web.Response(status=400)
        if endpoints is not adapter.reverse_http_secrets or not connection_manager.server_connection_enabled(ConnType.HTTP_SERVER, port, path):
            return web.Response(status=503)

        payload, status = await adapter.decode_http_event_async(body, request.headers, port=port, path=path)
        if payload is None:
            return web.Response(status=status)
        if not await self._app_instance.ingest_event(payload, source=Channel.ONEBOT):
            return web.Response(status=503, text='事件接入队列不可用')
        return web.Response(status=204)

    async def _handle_onebot_ws(self, request: web.Request):
        """处理 OneBot WebSocket 连接"""
        from core.protocols.onebot.api import set_main_loop

        set_main_loop(asyncio.get_running_loop())

        adapter = self._app_instance.adapter
        if not adapter:
            return web.Response(status=503)

        port, path = _local_port(request), request.path
        connection_manager = self._app_instance.connection_manager
        if not connection_manager or not connection_manager.server_connection_enabled(ConnType.WS_REVERSE, port, path):
            return web.Response(status=503, text='OneBot WebSocket 网络接入未启用')

        endpoints = adapter.reverse_ws_tokens
        if not adapter.expected_ws_token(port, path) and not _is_loopback_peer(request.remote):
            return web.Response(status=401, text='非本机 OneBot WebSocket 接入必须配置访问令牌')

        valid, self_id, error = adapter.validate_websocket_headers(request.headers, port=port, path=path)
        if not valid:
            return web.Response(status=401, text=error or 'Unauthorized')

        ws = web.WebSocketResponse(max_msg_size=MAX_ONEBOT_EVENT_SIZE)
        await ws.prepare(request)
        if endpoints is not adapter.reverse_ws_tokens or not connection_manager.server_connection_enabled(ConnType.WS_REVERSE, port, path):
            await close_websockets((ws,))
            return ws

        connection_manager.register_reverse(self_id, ws, port, path)
        embedded_id = str(request.query.get('embedded_id') or '').strip()
        embedded = getattr(self._app_instance, 'embedded_qq', None)
        try:
            if embedded and embedded_id:
                await embedded.on_onebot_connected(embedded_id, self_id)
            log.info(f'OneBot 连接: {request.remote} | 机器人 {self_id}')
            async for data in iter_ws_events(ws, adapter):
                if adapter.get_bot_ws(self_id) is not ws:
                    break
                await self._ingest_reverse(data, self_id)
                del data
        finally:
            removed = connection_manager.unregister_websocket(self_id, ws)
            if removed and embedded and embedded_id:
                await embedded.on_onebot_disconnected(embedded_id, self_id)
            log.info(f'OneBot 断开: 机器人 {self_id}')

        return ws

    async def _ingest_reverse(self, data: dict, self_id: str) -> None:
        reported = first_field(data, 'self_id', *FIELD_ALIASES['self_id'])
        if reported is not None and (isinstance(reported, bool) or not isinstance(reported, (str, int))):
            return
        if str(reported or '').strip() not in ('', '0', self_id):
            log.warning('反向 WS 账号与握手不符，已忽略事件: %s', self_id)
            return
        data['self_id'] = self_id
        await self._app_instance.ingest_event(data, self_id, source=Channel.ONEBOT, websocket=True)

    async def _handle_health(self, request: web.Request):
        return web.json_response({'status': 'ok'})
