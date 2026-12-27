"""Lagrange runner 外部签名服务的配置与兼容性诊断。"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from aiohttp import web
from yarl import URL

# runner v1.1.0 的 Linux BotAppInfo 与本机桌面 QQ 安装版本相互独立。
PROTOCOL_BUILD = '46494'
_SIGN_PATH = f'/api/sign/{PROTOCOL_BUILD}'


class SignConfigError(ValueError):
    """消息可向面板展示，不包含配置原文。"""


@dataclass(frozen=True)
class SignStatus:
    healthy: bool | None = None
    error: str = ''
    version: str = ''

    def public(self) -> dict:
        return {**asdict(self), 'expected_build': PROTOCOL_BUILD}


@dataclass(frozen=True)
class SignService:
    server: str = field(repr=False)
    health_url: str = field(repr=False)

    @property
    def endpoint(self) -> str:
        if urlsplit(self.server).path.endswith(_SIGN_PATH):
            return self.server
        return self.server + _SIGN_PATH

    @staticmethod
    def health_path(value: str) -> str:
        path = str(value or '').strip()
        if ('?' in path or '#' in path or '://' in path or path.startswith('//') or '\\' in path
                or any(not char.isprintable() for char in path)):
            raise SignConfigError('签名健康检查仅支持同站路径')
        return path

    @classmethod
    def parse(cls, value: str, health_path: str = 'health') -> SignService:
        raw = str(value or '').strip()
        if not raw:
            raise SignConfigError('尚未配置签名服务，请先填写已获授权的服务地址')
        try:
            url = urlsplit(raw)
            port = url.port
        except ValueError:
            raise SignConfigError('签名服务地址或端口无效') from None
        if (url.scheme not in {'http', 'https'} or not url.hostname or url.username is not None
                or url.password is not None or url.fragment or '\\' in raw or '%' in url.netloc
                or any(c.isspace() or not c.isprintable() for c in raw)):
            raise SignConfigError('签名服务应为 HTTP(S) 地址，不能包含用户信息、空格或片段')
        if port == 0:
            raise SignConfigError('签名服务端口无效')
        if url.hostname.rstrip('.') == 'esign.linsur.cn':
            raise SignConfigError('原签名服务已停用，请更换已获授权的服务地址')
        path = url.path.rstrip('/')
        base, sep, version = path.partition('/api/sign/')
        if sep and version != PROTOCOL_BUILD:
            raise SignConfigError(f'签名服务版本与 Linux 协议不匹配，当前 runner 需要 {PROTOCOL_BUILD}')
        if path.endswith('/api/sign'):
            base = path[:-len('/api/sign')]
            path = base
        # 路径必须放在查询参数之前，保留上游授权参数的编码。
        if url.query and not sep:
            path = base + _SIGN_PATH
        server = urlunsplit((url.scheme, url.netloc, path, url.query, ''))
        health_path = cls.health_path(health_path)
        if not health_path:
            return cls(server, '')
        health = health_path if health_path.startswith('/') else f'{base}/{health_path}'
        return cls(server, urlunsplit((url.scheme, url.netloc, health, '', '')))

    async def probe(self) -> SignStatus:
        if not self.health_url:
            return SignStatus()
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session,
                session.get(self.health_url, allow_redirects=False) as response,
            ):
                if response.status in {404, 405}:
                    return SignStatus(None, '服务未提供健康检查接口')
                if not 200 <= response.status < 300:
                    return SignStatus(False, f'健康检查 HTTP {response.status}')
                body = bytearray()
                async for part in response.content.iter_chunked(4096):
                    body.extend(part)
                    if len(body) > 16384:
                        return SignStatus(False, '健康检查响应过大')
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
            return SignStatus(False, f'健康检查请求失败 ({type(exc).__name__})')
        return parse_health(bytes(body))


def parse_health(body: bytes) -> SignStatus:
    if body.strip().lower() in {b'ok', b'healthy', b'pong'}:
        return SignStatus(True)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return SignStatus(None, '健康检查未返回有效状态')
    if not isinstance(payload, dict):
        return SignStatus(None, '无法识别健康检查响应')
    status = str(payload.get('status') or '').lower()
    if payload.get('healthy') is False or payload.get('ok') is False or status in {'error', 'failed', 'unhealthy', 'down'}:
        return SignStatus(False, '签名服务报告异常')
    if str(payload.get('platform') or 'linux').lower() != 'linux':
        return SignStatus(False, '签名服务平台与 Linux 协议不匹配')
    version = str(payload.get('version') or '')
    if not re.fullmatch(r'v?[0-9][0-9.-]{0,47}', version):
        version = ''
    if version.startswith('3.2.') and '-' in version and version.rsplit('-', 1)[1] != PROTOCOL_BUILD:
        return SignStatus(False, '签名服务与 runner 协议版本不匹配', version[:48])
    if status in {'ok', 'healthy', 'up', 'success'} or payload.get('healthy') is True or payload.get('ok') is True:
        return SignStatus(True, version=version[:48])
    return SignStatus(None, '健康检查未声明就绪状态')


def _valid_response(body: bytes) -> bool:
    """只校验 runner 接口的数据格式。签名的有效性由协议服务端判定。"""
    try:
        result = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return False
    value = result.get('value') if isinstance(result, dict) else None
    if not isinstance(value, dict) or not value.get('sign'):
        return False
    for key in ('sign', 'token', 'extra'):
        part = value.get(key)
        if part is not None and (
            not isinstance(part, str) or len(part) % 2 or re.fullmatch('[0-9a-fA-F]*', part) is None
        ):
            return False
    return True


class SignGateway:
    """一个 runner 对应一个本机入口和一个已配置的上游，不生成签名或重放请求。"""

    def __init__(self, service: SignService):
        self._service = service
        self._runner: web.AppRunner | None = None
        self._session: aiohttp.ClientSession | None = None
        self._accepted = self._failed = 0
        self._last_error = ''
        self._last_failure = 0.0
        self._last_activity = 0

    async def start(self) -> str:
        prefix = '/' + secrets.token_urlsafe(32)
        app = web.Application(client_max_size=8 * 1024 * 1024)
        app.router.add_post(prefix + _SIGN_PATH, self._post)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        self._runner = runner
        try:
            await runner.setup()
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=8, connect=3),
                cookie_jar=aiohttp.DummyCookieJar(),
                connector=aiohttp.TCPConnector(limit=16),
            )
            await web.TCPSite(runner, '127.0.0.1', 0).start()
            return f'http://127.0.0.1:{runner.addresses[0][1]}{prefix}'
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        try:
            if self._runner:
                await self._runner.cleanup()
        finally:
            self._runner = None
            if self._session:
                await self._session.close()
                self._session = None

    def status(self) -> dict:
        return {
            'responses_valid': self._accepted,
            'requests_failed': self._failed,
            'last_request_at': self._last_activity,
            'last_request_error': self._last_error if time.monotonic() - self._last_failure < 300 else '',
        }

    def _failure(self, code: int, reason: str) -> web.Response:
        self._failed += 1
        self._last_failure = time.monotonic()
        self._last_activity = int(time.time())
        self._last_error = reason
        # 切勿将上游返回的正文、URL 或 HTTP 头写入 runner 日志。
        return web.Response(status=code, text='upstream unavailable')

    async def _post(self, request: web.Request) -> web.Response:
        if request.content_type != 'application/json':
            raise web.HTTPUnsupportedMediaType()
        body = await request.read()
        if not body or self._session is None:
            raise web.HTTPBadRequest()
        try:
            async with self._session.post(
                URL(self._service.endpoint, encoded=True), data=body,
                headers={'Content-Type': 'application/json; charset=utf-8'}, allow_redirects=False,
            ) as response:
                if response.status != 200:
                    code = response.status if 400 <= response.status < 600 else 502
                    return self._failure(code, f'签名请求返回 HTTP {response.status}')
                result = bytearray()
                async for part in response.content.iter_chunked(4096):
                    result.extend(part)
                    if len(result) > 65536:
                        return self._failure(502, '签名服务响应超过限制')
        except TimeoutError:
            return self._failure(504, '签名请求超时')
        except (aiohttp.ClientError, OSError, ValueError):
            return self._failure(502, '无法连接签名服务')
        if not _valid_response(bytes(result)):
            return self._failure(502, '签名服务返回了无效的响应格式')
        self._accepted += 1
        self._last_activity = int(time.time())
        return web.Response(body=bytes(result), content_type='application/json')
