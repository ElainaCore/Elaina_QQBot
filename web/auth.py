"""会话管理与鉴权"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from aiohttp import web

from core.foundation.tasks import finish_before_cancel, finish_in_thread

_COOKIE_SECRET = ''
_BAN_DURATION = 43200
_SESSION_CLEANUP_INTERVAL = 300
_IP_CLEANUP_INTERVAL = 3600
_FAIL_WINDOW = 86400
_MAX_SESSIONS = 10
_MAX_FAIL_COUNT = 5
_SESSION_DAYS = 7
_MAX_IP_RECORDS = 10000
_SESSION_COOKIE_PREFIX = 'elaina_session'
SESSION_COOKIE = _SESSION_COOKIE_PREFIX

valid_sessions: dict = {}
ip_access_data: dict = {}
_last_session_cleanup = 0.0
_last_ip_cleanup = 0.0
_data_dir = ''
_ip_file = ''
_session_file = ''
_secret_file = ''
_instance_file = ''
_io_lock = threading.Lock()  # 串行化文件写入, 避免内容交错损坏
_pending_writes: dict[str, dict] = {}
_writer: asyncio.Task | None = None


def init(base_dir: str):
    global _data_dir, _ip_file, _session_file, _secret_file, _instance_file, _COOKIE_SECRET, SESSION_COOKIE
    _data_dir = os.path.join(base_dir, 'data', 'web')
    os.makedirs(_data_dir, exist_ok=True)
    _ip_file = os.path.join(_data_dir, 'ip.json')
    _session_file = os.path.join(_data_dir, 'sessions.json')
    _secret_file = os.path.join(_data_dir, '.cookie_secret')
    _instance_file = os.path.join(_data_dir, 'instance_id')
    _COOKIE_SECRET = _load_or_create_secret()
    SESSION_COOKIE = f'{_SESSION_COOKIE_PREFIX}_{_load_or_create_instance_id()}'
    for path in (_ip_file, _session_file, _instance_file):
        _secure_auth_file(path)
    _load_ip_data()
    _load_session_data()


def _load_or_create_secret() -> str:
    """从文件加载 cookie secret, 不存在则随机生成并持久化"""
    if os.path.exists(_secret_file):
        try:
            with open(_secret_file, encoding='utf-8') as f:
                secret = f.read().strip()
                if len(secret) >= 32:
                    if os.name != 'nt':
                        os.chmod(_secret_file, 0o600)
                    return secret
        except Exception:
            pass
    secret = base64.urlsafe_b64encode(os.urandom(48)).decode()
    try:
        with open(_secret_file, 'w', encoding='utf-8') as f:
            f.write(secret)
        if os.name != 'nt':
            os.chmod(_secret_file, 0o600)
    except Exception:
        pass
    return secret


def _load_or_create_instance_id() -> str:
    """读取或创建稳定的框架实例标识，用于隔离同域名下的多个面板。"""
    try:
        with open(_instance_file, encoding='utf-8') as file:
            instance_id = file.read().strip()
        if instance_id.isascii() and instance_id.isalnum():
            return instance_id
    except OSError:
        pass
    instance_id = uuid.uuid4().hex
    _write_text_sync(_instance_file, instance_id)
    return instance_id


def _secure_auth_file(path: str) -> None:
    if os.name != 'nt':
        try:
            if os.path.exists(path):
                os.chmod(path, 0o600)
        except OSError:
            pass


# ==================== 密码摘要 ====================

_PWD_HASH_PREFIX = 'pbkdf2_sha256:'
_LEGACY_HASH_PREFIX = 'sha256:'
_PBKDF2_ITERATIONS = 310_000


def hash_password(plain: str) -> str:
    """使用 PBKDF2-HMAC-SHA256 生成带盐密码摘要。"""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac('sha256', plain.encode('utf-8'), salt, _PBKDF2_ITERATIONS)
    return ':'.join(
        (
            _PWD_HASH_PREFIX.rstrip(':'),
            str(_PBKDF2_ITERATIONS),
            base64.b64encode(salt).decode(),
            base64.b64encode(digest).decode(),
        )
    )


def verify_password(plain: str, stored: str) -> bool:
    """验证当前摘要、旧版带盐 SHA-256 及待迁移的明文配置。"""
    if stored.startswith(_PWD_HASH_PREFIX):
        try:
            _, iterations, salt_b64, expected_b64 = stored.split(':', 3)
            salt = base64.b64decode(salt_b64)
            expected = base64.b64decode(expected_b64)
            actual = hashlib.pbkdf2_hmac('sha256', plain.encode('utf-8'), salt, int(iterations))
            return hmac.compare_digest(actual, expected)
        except Exception:
            return False
    if stored.startswith(_LEGACY_HASH_PREFIX):
        try:
            salt_b64, expected_hex = stored[len(_LEGACY_HASH_PREFIX) :].split(':', 1)
            salt = base64.b64decode(salt_b64)
            actual_hex = hashlib.sha256(salt + plain.encode('utf-8')).hexdigest()
            return hmac.compare_digest(actual_hex, expected_hex)
        except Exception:
            return False
    return hmac.compare_digest(plain, stored)


def is_hashed(stored: str) -> bool:
    return stored.startswith((_PWD_HASH_PREFIX, _LEGACY_HASH_PREFIX))


def needs_rehash(stored: str) -> bool:
    if not stored.startswith(_PWD_HASH_PREFIX):
        return True
    try:
        return int(stored.split(':', 2)[1]) < _PBKDF2_ITERATIONS
    except (ValueError, IndexError):
        return True


# ==================== JSON 读写 ====================


def _read_json(path, default=None):
    try:
        if os.path.exists(path):
            with open(path, encoding='utf-8') as f:
                return json.load(f)
    except Exception:
        pass
    return default or {}


def _write_text_sync(path, text):
    """在专用线程中原子写入文本，避免并发快照乱序或半写文件。"""
    with _io_lock:
        temporary = f'{path}.{os.getpid()}.tmp'
        try:
            with open(temporary, 'w', encoding='utf-8') as file:
                if os.name != 'nt':
                    os.chmod(temporary, 0o600)
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            _secure_auth_file(path)
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(temporary)


def _write_snapshot(path, data):
    try:
        text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    except Exception:
        return
    _write_text_sync(path, text)


async def _drain_writes():
    global _writer
    try:
        while _pending_writes:
            path = next(iter(_pending_writes))
            await finish_in_thread(_write_snapshot, path, _pending_writes.pop(path))
    finally:
        _writer = None


def _write_json(path, data):
    """每个文件只保留最新的待写快照，单消费者在线程中序列化并原子落盘。"""
    global _writer
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _write_snapshot(path, data)
        return
    _pending_writes[path] = data
    if _writer is None or _writer.done():
        _writer = loop.create_task(_drain_writes(), name='panel-auth-writer')


async def flush_writes():
    """面板关闭前等待最后一次会话及封禁记录持久化。"""
    if _writer is not None:
        await finish_before_cancel(_writer)


# ==================== 网络地址 ====================


def _load_ip_data():
    global ip_access_data
    ip_access_data = _read_json(_ip_file, {})


def _save_ip_data():
    # 记录采用写时复制，后台序列化时不会看到后续修改。
    _write_json(_ip_file, ip_access_data.copy())


def _peer_ip(request: web.Request) -> str:
    if request.transport is None:
        return '127.0.0.1'
    peername = request.transport.get_extra_info('peername')
    return peername[0] if peername else '127.0.0.1'


def _trust_forwarded() -> bool:
    try:
        from core.foundation.config import cfg

        return bool(cfg.get('settings', 'web.trust_forwarded_headers', False))
    except Exception:
        return False


def _trusted_proxy_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    try:
        from core.foundation.config import cfg
        raw = cfg.get('settings', 'web.trusted_proxies', '')
    except Exception:
        raw = ''
    values = raw if isinstance(raw, list) else str(raw or '').replace(';', ',').split(',')
    values = [str(item).strip() for item in values if str(item).strip()]
    if not values:
        values = ['127.0.0.0/8', '::1/128']
    networks = []
    for value in values[:32]:
        try:
            networks.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            continue
    return networks


def _is_trusted_forwarder(request: web.Request) -> bool:
    if not _trust_forwarded():
        return False
    try:
        peer = ipaddress.ip_address(_peer_ip(request))
    except ValueError:
        return False
    return any(peer in network for network in _trusted_proxy_networks())


def get_real_ip(request: web.Request) -> str:
    """获取客户端真实 IP; 转发头可伪造, 默认只信任连接对端, 反代后需开启 web.trust_forwarded_headers"""
    if _is_trusted_forwarder(request):
        forwarded = request.headers.get('X-Forwarded-For')
        if forwarded and forwarded.split(',')[0].strip():
            return forwarded.split(',')[0].strip()
        real_ip = request.headers.get('X-Real-IP')
        if real_ip:
            return real_ip.strip()
    return _peer_ip(request)


def record_ip_access(ip, access_type='success'):
    now_iso = datetime.now().isoformat()
    if ip not in ip_access_data:
        ip_access_data[ip] = {
            'first_access': now_iso,
            'last_access': now_iso,
            'fail_count': 0,
            'fail_times': [],
            'is_banned': False,
            'ban_time': None,
        }
    d = ip_access_data[ip].copy()
    d['last_access'] = now_iso
    if access_type == 'fail':
        d['fail_count'] = d.get('fail_count', 0) + 1
        now = datetime.now()
        d['fail_times'] = [t for t in d.get('fail_times', []) if (now - datetime.fromisoformat(t)).total_seconds() < _FAIL_WINDOW]
        d['fail_times'].append(now_iso)
        if len(d['fail_times']) >= _MAX_FAIL_COUNT:
            d['is_banned'] = True
            d['ban_time'] = now_iso
    elif access_type == 'success':
        d['fail_count'] = 0
        d['fail_times'] = []
        d['is_banned'] = False
        d['ban_time'] = None
    ip_access_data[ip] = d
    _save_ip_data()


def is_ip_banned(ip) -> bool:
    d = ip_access_data.get(ip)
    if not d or not d.get('is_banned'):
        return False
    ban_time = d.get('ban_time')
    if not ban_time:
        return True
    try:
        if (datetime.now() - datetime.fromisoformat(ban_time)).total_seconds() >= _BAN_DURATION:
            ip_access_data[ip] = {**d, 'is_banned': False, 'ban_time': None, 'fail_times': []}
            _save_ip_data()
            return False
        return True
    except Exception:
        return True


def get_remaining_attempts(ip) -> int:
    """返回该 IP 剩余登录尝试次数"""
    d = ip_access_data.get(ip)
    if not d:
        return _MAX_FAIL_COUNT
    now = datetime.now()
    recent = [t for t in d.get('fail_times', []) if (now - datetime.fromisoformat(t)).total_seconds() < _FAIL_WINDOW]
    return max(0, _MAX_FAIL_COUNT - len(recent))


def cleanup_expired_ip_bans():
    global _last_ip_cleanup
    now = time.time()
    if now - _last_ip_cleanup < _IP_CLEANUP_INTERVAL:
        return
    _last_ip_cleanup = now
    now_dt = datetime.now()
    for _ip, d in list(ip_access_data.items()):
        if d.get('is_banned') and d.get('ban_time'):
            try:
                if (now_dt - datetime.fromisoformat(d['ban_time'])).total_seconds() >= _BAN_DURATION:
                    ip_access_data[_ip] = {**d, 'is_banned': False, 'ban_time': None, 'fail_times': []}
            except Exception:
                pass
    # 超限时淘汰最旧的无封禁记录
    if len(ip_access_data) > _MAX_IP_RECORDS:
        unbanned = sorted(
            ((k, v) for k, v in ip_access_data.items() if not v.get('is_banned')),
            key=lambda x: x[1].get('last_access', ''),
        )
        for k, _ in unbanned[: len(ip_access_data) - _MAX_IP_RECORDS]:
            del ip_access_data[k]
    _save_ip_data()


# ==================== 会话令牌 ====================


def _generate_token() -> str:
    return base64.urlsafe_b64encode(uuid.uuid4().bytes + uuid.uuid4().bytes).decode().rstrip('=')


def _sign(value) -> str:
    sig = hmac.new(_COOKIE_SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()
    return f'{value}.{sig}'


def _verify_sig(signed) -> tuple:
    try:
        value, sig = signed.rsplit('.', 1)
        expected = hmac.new(_COOKIE_SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected), value
    except Exception:
        return False, None


# ==================== 会话管理 ====================


def _load_session_data():
    global valid_sessions
    valid_sessions = {}
    raw = _read_json(_session_file, {})
    now = datetime.now()
    for token, info in raw.items():
        try:
            info['created'] = datetime.fromisoformat(info['created'])
            info['expires'] = datetime.fromisoformat(info['expires'])
            if now < info['expires']:
                valid_sessions[token] = info
        except Exception:
            pass


def _save_session_data():
    data = {}
    for t, info in valid_sessions.items():
        data[t] = {
            'created': info['created'].isoformat(),
            'expires': info['expires'].isoformat(),
            'ip': info.get('ip', ''),
        }
    _write_json(_session_file, data)


def _cleanup_sessions():
    global _last_session_cleanup
    now_t = time.time()
    if now_t - _last_session_cleanup < _SESSION_CLEANUP_INTERVAL:
        return
    _last_session_cleanup = now_t
    now = datetime.now()
    expired = [t for t, info in valid_sessions.items() if now >= info['expires']]
    for t in expired:
        del valid_sessions[t]
    if expired:
        _save_session_data()


def create_session(request: web.Request) -> str:
    """创建面板会话。"""
    _cleanup_sessions()
    if len(valid_sessions) >= _MAX_SESSIONS:
        oldest = sorted(valid_sessions, key=lambda t: valid_sessions[t]['created'])
        for t in oldest[: len(valid_sessions) - _MAX_SESSIONS + 1]:
            valid_sessions.pop(t)

    ip = get_real_ip(request)
    now = datetime.now()
    token = _generate_token()
    valid_sessions[token] = {
        'created': now,
        'expires': now + timedelta(days=_SESSION_DAYS),
        'ip': ip,
    }
    _save_session_data()
    return token


def get_request_token(request: web.Request) -> str:
    """仅从 HttpOnly Cookie 读取面板会话凭据。"""
    return request.cookies.get(SESSION_COOKIE, '')


def set_session_cookie(response: web.StreamResponse, request: web.Request, token: str) -> None:
    forwarded_proto = request.headers.get('X-Forwarded-Proto', '').split(',')[0].strip().lower() if _is_trusted_forwarder(request) else ''
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=request.secure or forwarded_proto == 'https',
        samesite='Strict',
        max_age=_SESSION_DAYS * 86400,
        path='/',
    )


def delete_session_cookie(response: web.StreamResponse) -> None:
    """清除当前框架实例的面板会话 Cookie。"""
    response.del_cookie(SESSION_COOKIE, path='/')


def validate_token(request: web.Request) -> bool:
    """验证 HttpOnly Cookie 中的面板会话令牌。"""
    _cleanup_sessions()
    token = get_request_token(request)
    if not token or token not in valid_sessions:
        return False
    info = valid_sessions[token]
    if datetime.now() >= info['expires']:
        valid_sessions.pop(token, None)
        _save_session_data()
        return False
    return True


def revoke_session(request: web.Request) -> None:
    token = get_request_token(request)
    if token:
        valid_sessions.pop(token, None)
        _save_session_data()


def is_same_origin(request: web.Request) -> bool:
    """Cookie 鉴权时拒绝跨站请求。"""
    origin = request.headers.get('Origin')
    if not origin:
        return True
    try:
        return hmac.compare_digest(urlsplit(origin).netloc.lower(), request.host.lower())
    except ValueError:
        return False


# ==================== 中间件 ====================


def require_auth(handler):
    """aiohttp 路由装饰器：要求有效会话并校验 Cookie 写请求来源。"""

    async def wrapped(request):
        denied = authorize_request(request)
        if denied is not None:
            return denied
        return await handler(request)

    wrapped.__name__ = handler.__name__
    wrapped.__qualname__ = handler.__qualname__
    return wrapped


def authorize_request(request: web.Request) -> web.Response | None:
    """复用面板会话与写请求来源校验。"""
    from web.protocol import error

    if not validate_token(request):
        return error('未登录或会话已过期', status=401)
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and not is_same_origin(request):
        return error('跨站请求已拒绝', status=403)
    return None


# ==================== 登录日志查询 ====================


def get_login_logs(snapshot=None) -> list:
    raw = ip_access_data if snapshot is None else snapshot
    logs = []
    for ip, d in raw.items():
        raw_response = {'ip': ip, **d}
        logs.append(
            {
                'ip': ip,
                'first_access': d.get('first_access', ''),
                'last_access': d.get('last_access', ''),
                'fail_count': d.get('fail_count', 0),
                'is_banned': d.get('is_banned', False),
                'ban_time': d.get('ban_time', ''),
                'raw_response': raw_response,
            }
        )
    logs.sort(key=lambda x: x['last_access'] or '', reverse=True)
    return logs


def unban_ip(ip) -> bool:
    if ip in ip_access_data:
        ip_access_data[ip] = {**ip_access_data[ip], 'is_banned': False, 'ban_time': None, 'fail_times': [], 'fail_count': 0}
        _save_ip_data()
        return True
    return False


def delete_ip_record(ip) -> bool:
    if ip in ip_access_data:
        del ip_access_data[ip]
        _save_ip_data()
        return True
    return False
