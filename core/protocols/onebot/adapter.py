"""OneBot v11 适配器与网络连接管理。"""

import asyncio
import hmac
import json
import logging
import sys
import uuid
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

from core.foundation.json_utils import JSON_THREAD_THRESHOLD, estimate_json_bytes, loads_async
from core.protocols.onebot.contract import FIELD_ALIASES, Channel, first_field
from core.protocols.onebot.event import OneBotEvent, parse_event
from core.protocols.onebot.protocol import action_failed, normalize_action_response

logger = logging.getLogger('ElainaQQ.onebot.adapter')

_HTTP_RESPONSE_LIMIT = 32 * 1024 * 1024
_BLOCKED_ACTION = action_failed('WS 上报缓冲耗尽，动作结果未确认', 1500)


async def _encode_action_json(data: dict) -> str:
    """大图片和合并转发在线程中编码，普通消息免去线程切换。"""
    if estimate_json_bytes(data, limit=JSON_THREAD_THRESHOLD) > JSON_THREAD_THRESHOLD:
        return await asyncio.to_thread(json.dumps, data, ensure_ascii=False)
    return json.dumps(data, ensure_ascii=False)


async def _write_ws_action(send, request: dict, response: asyncio.Future) -> None:
    # 编码期间换线时，不能再把旧请求写给已经离线的连接。
    if response.done():
        return
    payload = await _encode_action_json(request)
    if not response.done():
        await send(payload)


class OneBotAdapter:
    """OneBot v11 协议适配器"""

    def __init__(self, action_result_handler=None):
        self.bots: dict[str, Any] = {}
        self.websockets: dict[str, Any] = {}
        self.api_responses: dict[str, asyncio.Future] = {}
        self._api_response_owners: dict[str, Any] = {}
        self.http_clients: dict[str, dict[str, str]] = {}  # 名称映射到地址和令牌
        self.local_actions: dict[str, Any] = {}
        self.local_channels: dict[str, str] = {}
        self.identity_aliases: dict[str, str] = {}
        # 每个运行实例只撤销自己的绑定。同账号保留先上线的渠道，断开后提升下一条。
        self._local_routes: dict[str, dict[Any, tuple[Any, str]]] = {}
        self._alias_routes: dict[str, dict[Any, str]] = {}
        # 鉴权按端口和路径隔离，避免不同连接误用令牌或签名密钥。
        self.reverse_ws_tokens: dict[tuple, str] = {}
        self.reverse_http_secrets: dict[tuple, str] = {}
        self._http_session: aiohttp.ClientSession | None = None
        self.action_result_handler = action_result_handler

    def register_local_bot(self, self_id: str, action, *, channel: str = Channel.EMBEDDED, owner=None):
        """注册由框架直接托管的账号动作。"""
        self_id = str(self_id)
        routes = self._local_routes.setdefault(self_id, {})
        routes[owner] = (action, str(channel or Channel.EMBEDDED))
        self._sync_local_route(self_id)

    def has_local_route(self, self_id: str, owner) -> bool:
        return owner in self._local_routes.get(str(self_id), {})

    def _sync_local_route(self, self_id: str) -> None:
        routes = self._local_routes.get(self_id)
        if routes:
            self.local_actions[self_id], self.local_channels[self_id] = next(iter(routes.values()))
            if self_id not in self.websockets:
                self.bots[self_id] = {'self_id': self_id, 'type': 'local', 'channel': self.local_channels[self_id]}
        else:
            self._local_routes.pop(self_id, None)
            self.local_actions.pop(self_id, None)
            self.local_channels.pop(self_id, None)
            if self.bots.get(self_id, {}).get('type') == 'local':
                self.bots.pop(self_id, None)

    def register_identity_alias(self, alias: str, self_id: str, *, owner=None) -> None:
        """登记配置编号到真实 OneBot self_id 的稳定映射。"""
        alias, self_id = str(alias or '').strip(), str(self_id or '').strip()
        if alias and self_id and alias != self_id:
            routes = self._alias_routes.setdefault(alias, {})
            routes[owner] = self_id
            self.identity_aliases[alias] = next(iter(routes.values()))

    def unregister_identity_alias(self, alias: str, *, owner=None) -> None:
        alias = str(alias or '')
        routes = self._alias_routes.get(alias, {})
        routes.pop(owner, None)
        if routes:
            self.identity_aliases[alias] = next(iter(routes.values()))
        else:
            self._alias_routes.pop(alias, None)
            self.identity_aliases.pop(alias, None)

    def resolve_self_id(self, self_id: str | None) -> str | None:
        """将内置 QQ 的临时编号解析为标准 self_id。"""
        if self_id is None:
            return None
        current = str(self_id)
        seen = set()
        while current in self.identity_aliases and current not in seen:
            if current in self.local_actions or current in self.websockets:
                break
            seen.add(current)
            current = self.identity_aliases[current]
        return current

    def allows_self_id(self, allowed: set[str] | frozenset[str] | None, self_id: str) -> bool:
        """使用同一身份规则判断插件账号绑定。"""
        if allowed is None:
            return True
        actual = self.resolve_self_id(self_id)
        return any(self.resolve_self_id(candidate) == actual for candidate in allowed)

    def connected_self_ids(self) -> list[str]:
        """返回可用于 OneBot 动作的统一账号标识。"""
        identities = {
            str(self.resolve_self_id(self_id) or self_id)
            for registry in (self.local_actions, self.websockets)
            for self_id in registry
            if not str(self_id).startswith('forward:')
        }
        for key, record in self.bots.items():
            if str(key).startswith('forward:'):
                continue
            value = record.get('self_id') if isinstance(record, dict) else key
            actual = str(self.resolve_self_id(value) or value or '').strip()
            if actual:
                identities.add(actual)
        identities.update(
            str(self.resolve_self_id(client.get('self_id')) or client.get('self_id'))
            for client in self.http_clients.values()
            if client.get('self_id')
        )
        return sorted(item for item in identities if item)

    def resolve_action_self_id(
        self,
        *values: str | int | None,
        fallback: str | None = None,
        require_connected: bool = False,
    ) -> str:
        """合并同一请求的账号字段。省略时依次使用调用上下文和唯一连接。"""
        selected = ''
        for value in values:
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise ValueError('机器人账号必须是字符串或整数')
            requested = str(value).strip()
            if not requested:
                continue
            actual = self.resolve_self_id(requested)
            if selected and selected != actual:
                raise ValueError('账号参数指向不同机器人')
            selected = actual or ''
        if not selected and fallback:
            selected = self.resolve_self_id(fallback.strip()) or ''
        # 插件中间件可以处理尚未建立传输的显式账号。面板写操作只接受在线账号。
        if selected and not require_connected:
            return selected
        ids = self.connected_self_ids()
        if selected:
            if selected not in ids:
                raise ValueError('指定的机器人未连接')
            return selected
        if not ids:
            raise ValueError('无可用机器人连接')
        if self._route_count(ids) > 1:
            raise ValueError('存在多个机器人，请明确指定 self_id')
        return ids[0]

    def select_self_id(self, preferred: str | None = None) -> str:
        """选择已连接的账号，无法唯一确定时返回空串。"""
        try:
            return self.resolve_action_self_id(preferred, require_connected=True)
        except ValueError:
            return ''

    def bot_accounts(self) -> list[dict[str, Any]]:
        """返回渠道无关的在线机器人目录，供 Web 和插件面板使用。"""
        http_ids = {self._canonical(client.get('self_id')) for client in self.http_clients.values()}
        # 每次查询只遍历一次账号和别名表，保持同一真实账号取首条记录的规则。
        records: dict[str, dict] = {}
        aliases_by_id: dict[str, list[str]] = {}
        for key, item in self.bots.items():
            if not str(key).startswith('forward:'):
                records.setdefault(self._canonical(key), item)
        for alias, target in self.identity_aliases.items():
            actual = self._canonical(target)
            if alias != actual:
                aliases_by_id.setdefault(actual, []).append(alias)
        accounts = []
        for actual in self.connected_self_ids():
            record = records.get(actual, {})
            channel = self.local_channels.get(actual) or str(record.get('channel') or Channel.ONEBOT)
            # 本地动作只是传输实现，不能覆盖实际接入渠道。QLinux 账号虽然
            # 也注册为 local action，但面板必须按 QLinux 处理，否则会被
            # 误归类到内置 QQ，并将配置入口带到内置 QQ 页面。
            if channel == Channel.LAGRANGE:
                connection_type = 'QLinux'
                runtime_mode = 'QLinux'
            else:
                connection_type = ('local' if actual in self.local_actions else
                                   'websocket' if actual in self.websockets else
                                   'http' if actual in http_ids else str(record.get('type') or 'onebot'))
                runtime_mode = channel
            aliases = sorted(aliases_by_id.get(actual, []))
            # 只有框架托管的运行时 (内置 QQ / QQ 注入) 才带 bot_id。
            # Web 面板以 bot_id 是否存在区分「内置 QQ」页签，纯 OneBot 连接
            # 若回填 QQ 号会被误判成内置账号并带出内置专属配置入口。
            bot_id = (aliases[0] if aliases else actual) if channel in {Channel.EMBEDDED, Channel.INJECTED} else ''
            accounts.append({
                'self_id': actual,
                'bot_id': bot_id,
                'bot_qq': actual,
                'qq': actual,
                'aliases': aliases,
                'channel': channel,
                'connection_type': connection_type,
                'runtime_mode': runtime_mode,
                'connected': True,
                'name': str(record.get('name') or actual),
            })
        return accounts

    def _canonical(self, value: Any) -> str:
        return str(self.resolve_self_id(value) or value or '').strip()

    def unregister_local_bot(self, self_id: str, *, owner=None):
        self_id = str(self_id)
        self._local_routes.get(self_id, {}).pop(owner, None)
        self._sync_local_route(self_id)

    async def call_local_action(
        self,
        action: str,
        params: dict | None = None,
        self_id: str | None = None,
    ):
        self_id = self.resolve_self_id(self_id)
        handler = self.local_actions.get(str(self_id)) if self_id else None
        if self_id and handler is None:
            return None
        if handler is None and len(self.local_actions) == 1:
            handler = next(iter(self.local_actions.values()))
        elif handler is None and len(self.local_actions) > 1:
            logger.warning('多条内置 QQ 连接未指定 self_id，拒绝随机选择本地动作')
        if handler is None:
            return None
        response = await handler(action, params or {})
        if response is None:
            return None
        return normalize_action_response(response, action=action)

    def default_self_id(self) -> str | None:
        """仅在所有出站连接属于同一账号时返回默认机器人。"""
        return self.select_self_id() or None

    def has_ambiguous_routes(self) -> bool:
        """判断未指定账号时是否存在无法安全选择的出站连接。"""
        return self._route_count(self.connected_self_ids()) > 1

    def _route_count(self, identities: list[str]) -> int:
        """未绑定账号的 HTTP 客户端各自占用一个候选位置。"""
        return len(identities) + sum(1 for client in self.http_clients.values() if not client.get('self_id'))

    @staticmethod
    def _normalize_endpoint_path(path: Any) -> str:
        """与 ConnectionManager._normalize_path 保持一致的端点路径规范化。

        写入凭据时用的是规范化路径，读取时若用原始 request.path，
        ``/onebot/v11/`` 与 ``/onebot/v11`` 会查不到配置的 token/secret。
        """
        normalized = '/' + str(path or '/').strip('/')
        return normalized if normalized != '//' else '/'

    def expected_ws_token(self, port=None, path=None) -> str:
        """返回指定 (端口, 路径) 反向 WS 入口应校验的 token。"""
        m = self.reverse_ws_tokens
        if port is not None:
            if (port, path) in m:
                return m[(port, path)]
            key = (port, self._normalize_endpoint_path(path))
            if key in m:
                return m[key]
        return ''

    def expected_http_secret(self, port=None, path=None) -> str:
        m = self.reverse_http_secrets
        if port is not None:
            if (port, path) in m:
                return m[(port, path)]
            key = (port, self._normalize_endpoint_path(path))
            if key in m:
                return m[key]
        return ''

    def _check_signature(self, body: bytes | bytearray, signature: str | None, secret: str = '') -> bool:
        if not secret:
            return True
        if not signature:
            return False
        sig = hmac.new(secret.encode('utf-8'), body, 'sha1').hexdigest()
        return hmac.compare_digest(signature.encode(), ('sha1=' + sig).encode())

    def _check_access_token(self, auth_header: str | None, token: str = '') -> bool:
        if not token:
            return True
        if not auth_header:
            return False
        parts = auth_header.split(' ', 1)
        if len(parts) != 2 or parts[0].lower() != 'bearer':
            return False
        return hmac.compare_digest(parts[1].encode(), token.encode())

    def parse_event(self, data: object, default_self_id: str = '', source: str = '') -> OneBotEvent | None:
        """解析事件，并把全部账号别名收敛为标准 self_id。"""
        if not isinstance(data, dict):
            return None
        payload = dict(data)
        supplied_self_id = first_field(payload, 'self_id', *FIELD_ALIASES['self_id'])
        if supplied_self_id in (None, '', 0, '0'):
            supplied_self_id = default_self_id
        canonical_self_id = self.resolve_self_id(str(supplied_self_id)) if supplied_self_id else ''
        if canonical_self_id:
            payload['self_id'] = canonical_self_id
        if source:
            payload['_source'] = str(source)
        return parse_event(payload, canonical_self_id or default_self_id)

    @staticmethod
    def _decode_object(body: str | bytes | bytearray) -> dict | None:
        try:
            data = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    def decode_ws_event(self, body: str, ws) -> dict | None:
        """正反向连接按相同规则处理回包，只把事件交给入口。"""
        return self._route_ws_event(self._decode_object(body), ws)

    async def decode_ws_event_async(self, body: str, ws) -> dict | None:
        """大帧只在线程中解码，等待中的 Future 始终由所属事件循环完成。"""
        if len(body) < JSON_THREAD_THRESHOLD:
            return self.decode_ws_event(body, ws)
        data = await asyncio.to_thread(self._decode_object, body)
        return self._route_ws_event(data, ws)

    def _route_ws_event(self, data: dict | None, ws) -> dict | None:
        if data is None:
            return None
        echo = data.get('echo')
        if echo is not None and self.resolve_api_response(echo, data, ws):
            return None
        return data if 'post_type' in data or 'postType' in data else None

    def decode_http_event(self, body: bytes | bytearray, headers: Mapping[str, str], port=None, path=None) -> tuple[dict | None, int]:
        """校验并解码 HTTP 上报，事件解析统一交给 Application。"""
        data, status = self._decode_http_body(body, *self._http_event_headers(headers, port, path))
        if data is not None:
            self._register_http_bot(data['self_id'])
        return data, status

    async def decode_http_event_async(self, body: bytes | bytearray, headers: Mapping[str, str], port=None, path=None) -> tuple[dict | None, int]:
        """在线程里处理大请求的签名与 JSON，取消或热重载后不再发布旧连接。"""
        if len(body) < JSON_THREAD_THRESHOLD:
            return self.decode_http_event(body, headers, port, path)
        endpoints = self.reverse_http_secrets
        data, status = await asyncio.to_thread(self._decode_http_body, body, *self._http_event_headers(headers, port, path))
        if endpoints is not self.reverse_http_secrets:
            return None, 503
        if data is not None:
            self._register_http_bot(data['self_id'])
        return data, status

    def _http_event_headers(self, headers: Mapping[str, str], port, path):
        self_id = headers.get('x-self-id') or headers.get('X-Self-ID')
        signature = headers.get('x-signature') or headers.get('X-Signature')
        return self_id, signature, self.expected_http_secret(port, path)

    def _decode_http_body(self, body, self_id, signature, secret) -> tuple[dict | None, int]:
        if not self_id:
            return None, 400
        if not self._check_signature(body, signature, secret):
            return None, 401

        json_data = self._decode_object(body)
        if json_data is None:
            return None, 400
        body_self_id = str(first_field(json_data, 'self_id', *FIELD_ALIASES['self_id']) or '')
        if body_self_id and body_self_id != str(self_id):
            return None, 400
        json_data['self_id'] = str(self_id)
        if 'post_type' not in json_data and 'postType' not in json_data:
            return None, 400
        return json_data, 204

    def _register_http_bot(self, self_id: str) -> None:
        if self_id not in self.bots:
            self.bots[self_id] = {
                'self_id': self_id,
                'type': 'http',
                'channel': str(Channel.ONEBOT),
            }
            logger.info(f'Bot {self_id} HTTP 连接')

    def validate_websocket_headers(self, headers: dict, port=None, path=None) -> tuple:
        """验证 WebSocket 连接头 (按 端口+路径 选取该连接配置的 token)"""
        self_id = headers.get('x-self-id') or headers.get('X-Self-ID')
        if not self_id:
            return False, None, '缺少 X-Self-ID'

        auth_header = headers.get('authorization') or headers.get('Authorization')
        if not self._check_access_token(auth_header, self.expected_ws_token(port, path)):
            return False, self_id, '鉴权失败'

        return True, self_id, None

    def register_bot(self, self_id: str, ws=None):
        # aiohttp 的连接对象可能被判定为假值，因此必须显式判断是否为 None。
        self_id = str(self_id)
        is_ws = ws is not None
        previous_ws = self.websockets.get(self_id)
        if previous_ws is not None and previous_ws is not ws:
            self.cancel_api_responses(previous_ws)
        self.bots[self_id] = {
            'self_id': self_id,
            'type': 'websocket' if is_ws else 'http',
            'channel': str(Channel.ONEBOT),
            'ws': ws,
        }
        if is_ws:
            self.websockets[self_id] = ws

    def unregister_bot(self, self_id: str, ws=None, *, cancel_responses: bool = True):
        self_id = str(self_id)
        if ws is not None and self.websockets.get(self_id) is not ws:
            return False
        active_ws = self.websockets.get(self_id)
        if cancel_responses and active_ws is not None:
            self.cancel_api_responses(active_ws)
        self.bots.pop(self_id, None)
        self.websockets.pop(self_id, None)
        if self_id in self._local_routes:
            self._sync_local_route(self_id)
        return True

    async def call_ws_action(self, ws, action: str, params: dict, *, timeout: float = 30, echo: str | None = None) -> dict:
        """写入与等待回包共用超时，断连、写入失败或取消均释放对应请求。"""
        echo = echo or str(uuid.uuid4())
        request = {'action': action, 'params': params, 'echo': echo}
        send = getattr(ws, 'send_str', None) or ws.send_text
        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self.register_api_response(echo, future, ws)
        try:
            async with asyncio.timeout(timeout):
                # 断线会取消回包 Future，也要唤醒正在等写缓冲区的调用。
                # 写入任务结束即释放序列化后的大字符串，无需持有到收到回包。
                writer = asyncio.create_task(_write_ws_action(send, request, future))

                def cancel_write(done):
                    if done.cancelled() or done.result() is _BLOCKED_ACTION:
                        writer.cancel()

                future.add_done_callback(cancel_write)
                try:
                    await writer
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is None or task.cancelling() or not future.done() or future.cancelled() or future.result() is not _BLOCKED_ACTION:
                        raise
                finally:
                    future.remove_done_callback(cancel_write)
                result = await future
                return result.copy() if result is _BLOCKED_ACTION else result
        finally:
            # 换线后同一个 echo 可能已由新请求接管。
            if self.api_responses.get(echo) is future:
                self.discard_api_response(echo)

    def register_api_response(
        self,
        echo: str,
        future: asyncio.Future,
        owner=None,
    ) -> None:
        """登记等待中的 API 响应，并记录所属连接以便断线时回收。"""
        old_future = self.api_responses.get(echo)
        if old_future is not None and not old_future.done():
            old_future.cancel()
        self.api_responses[echo] = future
        if owner is not None:
            self._api_response_owners[echo] = owner
        else:
            self._api_response_owners.pop(echo, None)

    def resolve_api_response(self, echo, payload: dict, owner=None) -> bool:
        """完成指定 API 响应；未知或已经结束的 echo 返回 False。"""
        key = str(echo)
        if key in self._api_response_owners and self._api_response_owners[key] is not owner:
            return False
        future = self.api_responses.pop(key, None)
        self._api_response_owners.pop(key, None)
        if future is None or future.done():
            return False
        future.set_result(payload)
        return True

    def discard_api_response(self, echo, *, cancel: bool = True) -> bool:
        """移除指定待响应对象，并按需取消仍在等待的 Future。"""
        key = str(echo)
        future = self.api_responses.pop(key, None)
        self._api_response_owners.pop(key, None)
        if future is None:
            return False
        if cancel and not future.done():
            future.cancel()
        return True

    def cancel_api_responses(self, owner=None) -> int:
        """取消全部或指定连接所属的待响应对象。"""
        if owner is None:
            echoes = tuple(self.api_responses)
        else:
            echoes = tuple(
                echo
                for echo, response_owner in self._api_response_owners.items()
                if response_owner is owner
            )
        for echo in echoes:
            self.discard_api_response(echo)
        return len(echoes)

    def has_pending_actions(self, ws) -> bool:
        return ws is not None and any(owner is ws for owner in self._api_response_owners.values())

    def fail_blocked_actions(self, ws) -> int:
        """只结束无法继续读回包的这一条连接上的等待，不重发结果未知的动作。"""
        if ws is None:
            return 0
        echoes = [echo for echo, owner in self._api_response_owners.items() if owner is ws]
        for echo in echoes:
            self.resolve_api_response(echo, _BLOCKED_ACTION, ws)
        return len(echoes)

    def get_bot_ws(self, self_id: str | None = None):
        """获取 bot WebSocket 连接"""
        self_id = self.resolve_self_id(self_id)
        if self_id:
            return self.websockets.get(self_id)
        # 仅单账号时允许省略 self_id，多账号绝不随机串线。
        if len(self.websockets) == 1:
            return next(iter(self.websockets.values()))
        return None

    def register_http_client(self, name: str, url: str, token: str = '', self_id: str = ''):
        """注册 HTTP 客户端目标 (框架 -> OneBot HTTP API)"""
        normalized = (url or '').strip().rstrip('/')
        parsed = urlsplit(normalized)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
            logger.warning('忽略无效的 OneBot HTTP 地址: %s', url)
            return
        self.http_clients[name] = {
            'url': normalized,
            'token': token or '',
            'self_id': str(self_id or name or '').strip(),
        }

    def clear_http_clients(self):
        self.http_clients.clear()

    async def _get_http_session(self) -> aiohttp.ClientSession:
        """获取复用的 HTTP 会话，限制连接数以避免高并发耗尽文件描述符。"""
        if self._http_session is None or self._http_session.closed:
            connector = aiohttp.TCPConnector(
                limit=64,
                limit_per_host=32,
                ttl_dns_cache=300,
                # Python 3.12.8 / 3.13.1 起 asyncio 已自行回收关闭的 SSL 传输。
                enable_cleanup_closed=sys.version_info < (3, 12, 8) or sys.version_info[:3] == (3, 13, 0),
            )
            timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=25)
            self._http_session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                headers={'User-Agent': 'ElainaQQ/1.0'},
            )
        return self._http_session

    async def close(self) -> None:
        """关闭网络资源并取消仍在等待的 API 响应。"""
        self.cancel_api_responses()
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
        self._http_session = None

    @staticmethod
    async def _read_http_json(response: aiohttp.ClientResponse) -> dict:
        declared = int(response.headers.get('Content-Length', 0) or 0)
        if declared > _HTTP_RESPONSE_LIMIT:
            raise ValueError('OneBot HTTP 响应超过 32 MB 限制')
        body = bytearray()
        async for chunk in response.content.iter_chunked(256 * 1024):
            body.extend(chunk)
            if len(body) > _HTTP_RESPONSE_LIMIT:
                raise ValueError('OneBot HTTP 响应超过 32 MB 限制')
        if not body:
            return {}
        data = await loads_async(body)
        if not isinstance(data, dict):
            raise ValueError('OneBot HTTP 响应根节点不是对象')
        return data

    def _select_http_client(self, self_id: str | None = None) -> dict | None:
        if not self.http_clients:
            return None
        requested = self.resolve_self_id(self_id) if self_id else ''
        clients = list(self.http_clients.values())
        if requested:
            matches = [client for client in clients if self.resolve_self_id(client.get('self_id')) == requested]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                logger.warning('OneBot HTTP 账号标识重复，拒绝随机选择: self_id=%s', requested)
                return None
            logger.warning('没有匹配 self_id 的 OneBot HTTP 连接: self_id=%s', requested)
            return None
        if len(clients) == 1:
            return clients[0]
        logger.warning('多条 OneBot HTTP 连接未指定 self_id，拒绝随机选择')
        return None

    async def http_call_action(self, action: str, params: dict | None = None, self_id: str | None = None) -> dict | None:
        """通过 HTTP 调用 OneBot 接口。"""
        if not self.http_clients:
            return None
        normalized_action = str(action or '').strip().strip('/')
        if not normalized_action:
            logger.warning('忽略空的 OneBot HTTP 动作')
            return None
        client = self._select_http_client(self_id)
        if client is None:
            return None
        url = f'{client["url"]}/{quote(normalized_action, safe="._-")}'
        headers = {'Content-Type': 'application/json'}
        if client.get('token'):
            headers['Authorization'] = 'Bearer ' + client['token']
        try:
            session = await self._get_http_session()
            async with asyncio.timeout(30), session.post(url, data=await _encode_action_json(params or {}), headers=headers) as response:
                try:
                    data = await self._read_http_json(response)
                except (ValueError, RecursionError):
                    if response.status == 200:
                        raise
                    data = {}
                if response.status != 200:
                    message = data.get('message') or data.get('wording') or f'HTTP {response.status}'
                    logger.warning('OneBot HTTP 接口返回错误: %s - %s', normalized_action, message)
                    return action_failed(message, data.get('retcode') or response.status)
                return data
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError) as error:
            logger.warning('OneBot HTTP 接口调用失败: %s - %s', normalized_action, error)
            return None
