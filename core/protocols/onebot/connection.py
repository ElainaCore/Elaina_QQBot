"""OneBot 正向、反向和 HTTP 连接管理器。"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Iterable
from enum import StrEnum
from typing import Any

import aiohttp
from aiohttp import web

from core.foundation.config import cfg
from core.protocols.onebot.contract import FIELD_ALIASES, Channel, first_field

logger = logging.getLogger('ElainaQQ.onebot.connection')


class ConnType(StrEnum):
    """OneBot 连接类型"""

    WS_REVERSE = 'ws_reverse'
    WS_FORWARD = 'ws_forward'
    HTTP_SERVER = 'http_server'
    HTTP_CLIENT = 'http_client'


CONN_TYPES = tuple(ConnType)
MAX_ONEBOT_EVENT_SIZE = 32 * 1024 * 1024
_FORWARD_HANDSHAKE_TIMEOUT = 15.0
# 同一轮内所有可读账号都会执行一次。限制单连接连续读帧数，让回包和定时器及时运行。
_WS_READ_BATCH = 4


def _connection_error(error: Exception) -> str:
    """日志和面板只展示诊断类别及状态码，避免保留 URL、查询参数或响应正文。"""
    if isinstance(error, TimeoutError):
        return '连接超时'
    if isinstance(error, aiohttp.ClientResponseError):
        return f'HTTP {error.status} ({type(error).__name__})'
    if isinstance(error, OSError) and error.errno is not None:
        return f'{type(error).__name__} (errno {error.errno})'
    return type(error).__name__


async def iter_ws_events(ws, adapter) -> AsyncIterator[dict]:
    """按收帧顺序处理回包和上报，积压的小帧也要给其他会话调度机会。"""
    count = 0
    async for msg in ws:
        if msg.type == aiohttp.WSMsgType.TEXT:
            data = await adapter.decode_ws_event_async(msg.data, ws)
            # 持久连接可能很久没有下一帧，回包转交后立即释放原始文本。
            del msg
            if data is not None:
                yield data
            del data
        elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
            break
        # aiohttp 读取缓冲中的帧、事件入队都可能直接返回，没有实际挂起。
        count += 1
        if count == _WS_READ_BATCH:
            count = 0
            await asyncio.sleep(0)


async def close_websockets(sockets: Iterable[Any], *, timeout: float = 2.0) -> None:
    """并发关闭连接，单条连接等待对端握手的时间有上限。"""
    async def close_one(ws):
        try:
            async with asyncio.timeout(timeout):
                await ws.close(code=1001, message='服务关闭'.encode())
        except TimeoutError:
            logger.warning('OneBot WebSocket 关闭超时')
        except Exception as exc:
            logger.debug('OneBot WebSocket 关闭异常: %s', exc)

    async with asyncio.TaskGroup() as group:
        for ws in tuple(sockets):
            group.create_task(close_one(ws))


def default_connections():
    """默认不启用外部 OneBot 连接。"""
    return []


def normalize(conn: dict) -> dict:
    """补全连接配置的缺省字段"""
    c = dict(conn or {})
    c.setdefault('type', ConnType.WS_REVERSE)
    c.setdefault('name', c['type'])
    c['enable'] = bool(c.get('enable', False))
    c.setdefault('host', cfg.get('settings', 'server.host', '127.0.0.1'))
    c.setdefault('port', cfg.get('settings', 'server.port', 5201))
    c.setdefault('path', '/OneBotv11')
    c.setdefault('url', '')
    c.setdefault('token', '')
    c.setdefault('secret', '')
    c.setdefault('self_id', c.get('bot_id') or c.get('uin') or '')
    c.setdefault('reconnect_interval', 5000)
    return c


class ConnectionManager:
    """维护 OneBot 连接 (正向 WS 客户端 + HTTP 客户端 + 反向服务器鉴权 + 自定义端口监听)"""

    def __init__(self, app):
        self._app = app
        self._adapter = app.adapter
        self._tasks = {}  # 连接名称映射到正向连接任务
        self._status = {}  # 连接名称映射到运行状态
        self._forward_sockets: dict[str, object] = {}  # 连接名称映射到实际的正向 WebSocket
        self._reverse_endpoints: dict[str, tuple[object, tuple[int, str]]] = {}
        self._closing_sockets: set[asyncio.Task[None]] = set()
        self._configs = []
        self._stopping = asyncio.Event()
        self._reloading = False
        self._sites = {}  # 监听地址映射到运行器和站点
        self._client_session: aiohttp.ClientSession | None = None
        self._connecting = asyncio.Semaphore(32)
        self._lifecycle_lock = asyncio.Lock()

    # ── 配置 ──
    def load_configs(self):
        conns = cfg.get('connections', 'connections', None)
        if not conns or not isinstance(conns, list):
            conns = default_connections()
        self._configs = [normalize(c) for c in conns if isinstance(c, dict)]
        return self._configs

    @property
    def configs(self):
        return self._configs

    def _main_addr(self):
        return (cfg.get('settings', 'server.host', '127.0.0.1'), int(cfg.get('settings', 'server.port', 5201)))

    # ── 启动 / 停止 ──
    async def start(self):
        async with self._lifecycle_lock:
            self._stopping.clear()
            self.load_configs()
            self._apply_server_auth()
            self._register_http_clients()
            await self._start_listeners()
            await self._start_forward_clients()

    def begin_shutdown(self) -> None:
        """停止接受新连接和断线重连，原有连接仍可完成已接收事件的回复。"""
        self._stopping.set()

    async def stop(self):
        self.begin_shutdown()
        async with self._lifecycle_lock:
            await self._cancel_forward_clients()
            await self._close_reverse_ws()
            await self._stop_listeners()
            self._clear_http_bot_state()
            self._adapter.clear_http_clients()
            if self._client_session is not None and not self._client_session.closed:
                await self._client_session.close()
            self._client_session = None

    def _reverse_websockets(self) -> dict:
        """同一账号换线后，按实际连接对象区分正向与反向连接。"""
        forward = {id(ws) for ws in self._forward_sockets.values()}
        return {sid: ws for sid, ws in self._adapter.websockets.items() if id(ws) not in forward}

    def _register_websocket(self, self_id: str, ws, endpoint: tuple[int, str] | None = None) -> None:
        previous = self._reverse_endpoints.pop(self_id, None)
        self._adapter.register_bot(self_id, ws)
        if endpoint is not None:
            self._reverse_endpoints[self_id] = (ws, endpoint)
        if previous is not None and previous[0] is not ws:
            # 空闲旧连接可能一直没有下一帧，主动回收且不阻塞新连接读取动作回包。
            task = asyncio.create_task(close_websockets((previous[0],)))
            self._closing_sockets.add(task)
            task.add_done_callback(self._closing_sockets.discard)

    def register_reverse(self, self_id: str, ws, port: int, path: str) -> None:
        self._register_websocket(self_id, ws, (port, self._normalize_path(path)))

    def unregister_websocket(self, self_id: str, ws) -> bool:
        """只撤销原连接的归属，换线结束后恢复仍在线的同账号正向连接。"""
        previous = self._reverse_endpoints.get(self_id)
        if previous is not None and previous[0] is ws:
            self._reverse_endpoints.pop(self_id)
        removed = self._adapter.unregister_bot(self_id, ws)
        if removed and not self._stopping.is_set() and not self._reloading:
            for name, standby in self._forward_sockets.items():
                if self._status.get(name, {}).get('self_id') == self_id and standby is not ws and not getattr(standby, 'closed', False):
                    self._adapter.register_bot(self_id, standby)
                    break
        return removed

    async def _close_reverse_ws(self):
        """主动关闭已接入的反向 WS, 避免监听端口清理时等待空闲超时"""
        reverse = self._reverse_websockets()
        try:
            await asyncio.gather(close_websockets(reverse.values()), *self._closing_sockets)
        finally:
            # 热重载必须立即清除账号状态，不能依赖连接处理协程稍后执行 finally。
            for sid, ws in reverse.items():
                self.unregister_websocket(sid, ws)

    async def reload(self):
        """配置变更后重新应用 (重启正向客户端 / 自定义监听 + 刷新鉴权/HTTP 客户端)"""
        async with self._lifecycle_lock:
            if self._stopping.is_set():
                return
            self._reloading = True
            try:
                await self._cancel_forward_clients()
                await self._close_reverse_ws()
                await self._stop_listeners()
                self._clear_http_bot_state()
                if self._stopping.is_set():
                    return
                self._status.clear()
                self.load_configs()
                self._apply_server_auth()
                self._register_http_clients()
                await self._start_listeners()
                await self._start_forward_clients()
            finally:
                self._reloading = False

    def _clear_http_bot_state(self) -> None:
        """清除无长连接可触发断开回调的 HTTP 上报账号状态。"""
        for self_id, record in list(self._adapter.bots.items()):
            if record.get('type') == 'http':
                self._adapter.unregister_bot(self_id)

    @staticmethod
    def _normalize_path(path: str) -> str:
        normalized = '/' + str(path or '/').strip('/')
        return normalized if normalized != '//' else '/'

    def server_connection_enabled(self, connection_type: ConnType, port: int | None, path: str, *, main_only: bool = False) -> bool:
        """判断外部 OneBot 服务端入口是否已在网络接入中启用。"""
        if self._stopping.is_set() or self._reloading or port is None:
            return False
        requested_path = self._normalize_path(path)
        main_host, main_port = self._main_addr()
        for connection in self._configs:
            if not connection.get('enable') or connection.get('type') != connection_type:
                continue
            configured_port = int(connection.get('port') or main_port)
            if main_only and (str(connection.get('host') or main_host), configured_port) != (main_host, main_port):
                continue
            configured_path = self._normalize_path(connection.get('path') or '/')
            if configured_port == int(port) and configured_path == requested_path:
                return True
        return False

    # ── 反向服务器鉴权 (按连接区分: 每条反向 WS/HTTP 上报各自的 token/secret) ──
    def _apply_server_auth(self):
        main_host, main_port = self._main_addr()
        ws_tokens: dict[tuple[int, str], str] = {}
        http_secrets: dict[tuple[int, str], str] = {}
        for c in self._configs:
            if not c.get('enable'):
                continue
            port = int(c.get('port') or main_port)
            path = self._normalize_path(c.get('path') or '/')
            if c['type'] == ConnType.WS_REVERSE:
                self._merge_server_credential(ws_tokens, (port, path), c.get('token', '') or '', 'token')
            elif c['type'] == ConnType.HTTP_SERVER:
                self._merge_server_credential(http_secrets, (port, path), c.get('secret', '') or '', 'secret')
        self._adapter.reverse_ws_tokens = ws_tokens
        self._adapter.reverse_http_secrets = http_secrets

    @staticmethod
    def _merge_server_credential(target: dict, endpoint: tuple, credential: str, kind: str) -> None:
        """重复端点优先保留非空凭据，冲突时拒绝被后续配置静默降级。"""
        credential = str(credential or '')
        if endpoint not in target or not target[endpoint]:
            target[endpoint] = credential
            return
        if credential and target[endpoint] != credential:
            logger.error('OneBot 端点 %s 存在冲突的 %s，保留首个非空凭据', endpoint, kind)

    # ── HTTP 客户端 ──
    def _register_http_clients(self):
        self._adapter.clear_http_clients()
        for c in self._configs:
            if c.get('enable') and c['type'] == ConnType.HTTP_CLIENT and c.get('url'):
                self._adapter.register_http_client(
                    c['name'], c['url'], c.get('token', ''), c.get('self_id', '')
                )

    # ── 自定义端口监听 (反向 WS / HTTP 上报) ──
    async def _start_listeners(self):
        """为监听地址与主服务不同的反向 WS / HTTP 上报连接启动独立监听端口"""
        http_server = getattr(self._app, '_http_server', None)
        if not http_server:
            return
        main_host, main_port = self._main_addr()
        # 按监听地址分组，同一端口可以挂载多条路径。
        groups: dict[tuple[str, int], list[dict]] = {}
        for c in self._configs:
            if not c.get('enable') or c['type'] not in (ConnType.WS_REVERSE, ConnType.HTTP_SERVER):
                continue
            host = str(c.get('host') or main_host)
            port = int(c.get('port') or main_port)
            if (host, port) == (main_host, main_port):
                # 主服务端口已内置 OneBot 路由，无需重复监听。
                self._set_status(c['name'], connected=False, error='', self_id=None)
                continue
            groups.setdefault((host, port), []).append(c)

        for (host, port), conns in groups.items():
            if self._stopping.is_set():
                return
            try:
                app = web.Application()
                seen = set()
                for c in conns:
                    base = self._normalize_path(c.get('path') or '/')
                    key = (c['type'], base)
                    if key in seen:
                        continue
                    seen.add(key)
                    paths = (base, base + '/') if base != '/' else ('/',)
                    for path in paths:
                        if c['type'] == ConnType.WS_REVERSE:
                            app.router.add_get(path, http_server._handle_onebot_ws)
                        else:
                            app.router.add_post(path, http_server._handle_onebot_http)
                runner = web.AppRunner(app, shutdown_timeout=3)
                try:
                    await runner.setup()
                    site = web.TCPSite(runner, host, port)
                    await site.start()
                except BaseException:
                    with contextlib.suppress(Exception):
                        await runner.cleanup()
                    raise
                self._sites[(host, port)] = (runner, site)
                for c in conns:
                    self._set_status(c['name'], connected=False, error='', self_id=None)
                logger.info(f'OneBot 自定义监听启动: {host}:{port} ({", ".join(c["name"] for c in conns)})')
            except Exception as e:
                logger.warning(f'自定义监听启动失败 [{host}:{port}]: {e}')
                for c in conns:
                    self._set_status(c['name'], connected=False, error=f'监听失败: {e}', self_id=None)

    async def _stop_listeners(self):
        async def stop_one(runner, site):
            with contextlib.suppress(Exception):
                await site.stop()
            with contextlib.suppress(Exception):
                await runner.cleanup()

        async with asyncio.TaskGroup() as group:
            for runner, site in self._sites.values():
                group.create_task(stop_one(runner, site))
        self._sites.clear()

    # ── 正向 WS 客户端 ──
    async def _start_forward_clients(self):
        if self._stopping.is_set():
            return
        for c in self._configs:
            if c.get('enable') and c['type'] == ConnType.WS_FORWARD and c.get('url'):
                name = c['name']
                if name in self._tasks:
                    logger.warning('跳过重复的正向 WS 连接名称: %s', name)
                    continue
                self._tasks[name] = asyncio.create_task(self._forward_loop(c))

    async def _cancel_forward_clients(self):
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        try:
            # 收集子任务的取消结果，调用者自身的取消仍向外传播。
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._tasks.clear()

    async def _forward_loop(self, conn: dict):
        name = conn['name']
        url = conn['url']
        token = conn.get('token', '')
        interval = max(1.0, float(conn.get('reconnect_interval') or 5000) / 1000.0)
        headers = {}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        temp_id = f'forward:{name}'

        while not self._stopping.is_set():
            conn['_self_id'] = None
            probe_task = None
            active_ws = None
            try:
                self._set_status(name, connected=False, error='连接中…')
                # 只在握手期间占用并发名额，超时覆盖 TCP 已连接但未收到升级响应的情况。
                async with contextlib.AsyncExitStack() as stack:
                    async with self._connecting, asyncio.timeout(_FORWARD_HANDSHAKE_TIMEOUT):
                        # 等候握手名额时框架可能已进入停机流程。
                        if self._stopping.is_set():
                            self._set_status(name, connected=False, error='已停止')
                            return
                        session = await self._get_client_session()
                        ws = await stack.enter_async_context(session.ws_connect(
                            url, headers=headers, heartbeat=30, max_msg_size=MAX_ONEBOT_EVENT_SIZE,
                            timeout=aiohttp.ClientWSTimeout(ws_close=2),
                        ))
                    if self._stopping.is_set():
                        self._set_status(name, connected=False, error='已停止')
                        return
                    active_ws = ws
                    self._rekey_forward(conn, temp_id, ws)
                    logger.info('正向 WS 已连接: %s', name)
                    # 主动探测真实账号，即使事件从其他通道上报也能正确归属。
                    probe_task = asyncio.create_task(self._probe_self_id(conn, ws))
                    await self._consume(ws, conn)
            except asyncio.CancelledError:
                self._set_status(name, connected=False, error='已停止')
                raise
            except Exception as e:
                reason = _connection_error(e)
                logger.warning('正向 WS 连接异常 [%s]: %s', name, reason)
                self._set_status(name, connected=False, error=reason)
            else:
                self._set_status(name, connected=False, error='连接已断开')
            finally:
                # 先释放路由，避免等待探测任务时被重载取消而遗留旧连接。
                self._cleanup_forward(conn, active_ws)
                if probe_task:
                    probe_task.cancel()
                    await asyncio.gather(probe_task, return_exceptions=True)
            # 停机信号立即结束重连等待，配置重载则直接取消任务。
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(interval):
                    await self._stopping.wait()

    async def _get_client_session(self) -> aiohttp.ClientSession:
        """复用正向 WebSocket 客户端会话，降低断线重连时的建连开销。"""
        if self._client_session is None or self._client_session.closed:
            # 此会话只服务正向任务，每个启用的连接名最多持有一条 WS。
            # 普通 HTTP 池配额会被长连接永久占用，令后续账号始终无法上线。
            self._client_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10),
                connector=aiohttp.TCPConnector(limit=0, ttl_dns_cache=300),
                headers={'User-Agent': 'ElainaQQ/1.0'},
            )
        return self._client_session

    async def _probe_self_id(self, conn, ws):
        """连接后查询登录信息，并将临时标识替换为真实账号。"""
        adapter = self._adapter
        echo = f'probe:{conn["name"]}:{uuid.uuid4().hex[:8]}'
        try:
            resp = await adapter.call_ws_action(ws, 'get_login_info', {}, timeout=10, echo=echo)
        except (OSError, aiohttp.ClientError, RuntimeError, TypeError, ValueError) as exc:
            logger.debug('未取得正向 WS 登录信息 [%s]: %s', conn['name'], _connection_error(exc))
            return
        data = resp.get('data')
        if not isinstance(data, dict) or resp.get('status') == 'failed' or resp.get('retcode', 0) not in (0, '0'):
            return
        user_id = data.get('user_id')
        if isinstance(user_id, bool) or not isinstance(user_id, (str, int)):
            return
        uid = str(user_id).strip()
        current = str(conn.get('_self_id') or '')
        if uid and uid != '0' and not uid.startswith('forward:') and current.startswith('forward:') and adapter.get_bot_ws(current) is ws:
            self._rekey_forward(conn, uid, ws)

    async def _consume(self, ws, conn):
        adapter = self._adapter
        async for data in iter_ws_events(ws, adapter):
            await self._ingest_forward(ws, conn, data)
            del data

    async def _ingest_forward(self, ws, conn, data):
        current = str(conn.get('_self_id') or '')
        if current and self._adapter.get_bot_ws(current) is not ws:
            return
        supplied = first_field(data, 'self_id', *FIELD_ALIASES['self_id'])
        if supplied is not None and (isinstance(supplied, bool) or not isinstance(supplied, (str, int))):
            return
        sid = str(supplied or '').strip()
        if not sid or sid == '0':
            sid = current
        if not sid or sid.startswith('forward:'):
            return
        if current and not current.startswith('forward:') and sid != current:
            logger.warning('正向 WS 账号与已有连接不符，已忽略事件: %s', conn['name'])
            return
        if sid != current:
            self._rekey_forward(conn, sid, ws)
        data['self_id'] = sid
        await self._app.ingest_event(data, sid, source=Channel.ONEBOT, websocket=True)

    def _rekey_forward(self, conn, real_id, ws):
        old = conn.get('_self_id')
        if old and old != real_id:
            self._adapter.unregister_bot(old, ws, cancel_responses=False)
        self._register_websocket(real_id, ws)
        self._forward_sockets[conn['name']] = ws
        conn['_self_id'] = real_id
        self._set_status(conn['name'], connected=True, self_id=real_id)

    def _cleanup_forward(self, conn, ws=None):
        name = conn['name']
        if self._forward_sockets.get(name) is not ws:
            return
        self._forward_sockets.pop(name, None)
        sid = conn.get('_self_id')
        if sid:
            self.unregister_websocket(sid, ws)
        conn['_self_id'] = None

    # ── 状态 ──
    def _set_status(self, name, connected, error='', self_id=None):
        self._status[name] = {'connected': bool(connected), 'error': error or '', 'self_id': self_id}

    def status(self):
        """返回各连接的运行状态"""
        result = []
        _, main_port = self._main_addr()
        accounts: dict[tuple[int, str], list[str]] = {}
        # 兼容直接向旧版适配器登记、没有端点信息的单入口连接。
        single_reverse = sum(1 for c in self._configs if c.get('enable') and c['type'] == ConnType.WS_REVERSE) == 1
        unbound = []
        for sid, ws in self._reverse_websockets().items():
            route = self._reverse_endpoints.get(sid)
            if route is not None and route[0] is ws:
                accounts.setdefault(route[1], []).append(sid)
            elif single_reverse:
                unbound.append(sid)
        for c in self._configs:
            name = c['name']
            ctype = c['type']
            entry = {'name': name, 'type': ctype, 'enable': c.get('enable', False), 'connected': False, 'self_id': None, 'error': ''}
            enabled = c.get('enable', False) and not self._stopping.is_set()
            if ctype == ConnType.WS_FORWARD:
                st = self._status.get(name, {})
                ws = self._forward_sockets.get(name)
                entry['connected'] = enabled and st.get('connected', False) and ws is not None and self._adapter.websockets.get(st.get('self_id')) is ws
                entry['self_id'] = st.get('self_id') if entry['connected'] else None
                entry['error'] = st.get('error', '')
            elif ctype == ConnType.WS_REVERSE:
                endpoint = (int(c.get('port') or main_port), self._normalize_path(c.get('path') or '/'))
                ids = accounts.get(endpoint, []) + unbound if enabled else []
                entry['connected'] = bool(ids)
                entry['self_id'] = ids[0] if ids else None
                entry['self_ids'] = ids
                entry['error'] = self._status.get(name, {}).get('error', '')
            elif ctype == ConnType.HTTP_CLIENT:
                entry['connected'] = enabled and name in self._adapter.http_clients
            elif ctype == ConnType.HTTP_SERVER:
                entry['error'] = self._status.get(name, {}).get('error', '')
                entry['connected'] = enabled and not entry['error']
            result.append(entry)
        return result
