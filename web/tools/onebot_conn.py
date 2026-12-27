"""OneBot 网络连接配置 — 读取/保存 connections.yaml, 查询连接状态"""

import logging

from aiohttp import web

from core.foundation.config import cfg
from core.protocols.onebot.connection import CONN_TYPES, default_connections, normalize
from web.protocol import error, json_body, ok

log = logging.getLogger('ElainaQQ.web.onebot_conn')

_app = None


def set_context(app_instance):
    global _app
    _app = app_instance


def _current_connections():
    conns = cfg.get('connections', 'connections', None)
    if not conns or not isinstance(conns, list):
        conns = default_connections()
    return [normalize(c) for c in conns if isinstance(c, dict)]


def _sanitize(conn: dict) -> dict:
    """仅保留合法字段写入配置"""
    c = normalize(conn)
    if c['type'] not in CONN_TYPES:
        raise ValueError('未知的 OneBot 连接类型')
    out: dict = {
        'type': str(c['type']),
        'name': str(c['name'] or c['type']),
        'enable': bool(c['enable']),
    }
    if out['type'] in ('ws_reverse', 'http_server'):
        out['host'] = str(c.get('host') or '127.0.0.1')
        out['port'] = int(c['port'])
        if not 1 <= out['port'] <= 65535:
            raise ValueError('端口必须在 1-65535 之间')
        out['path'] = str(c.get('path') or '/')
    if out['type'] in ('ws_forward', 'http_client'):
        out['url'] = str(c.get('url') or '')
    out['token'] = str(c.get('token') or '')
    if out['type'] == 'http_server':
        out['secret'] = str(c.get('secret') or '')
    if out['type'] == 'http_client' and c.get('self_id'):
        out['self_id'] = str(c['self_id']).strip()
    if out['type'] == 'ws_forward':
        out['reconnect_interval'] = int(c.get('reconnect_interval') or 5000)
    return out


async def handle_get_connections(request: web.Request):
    """获取连接配置 + 运行状态"""
    conns = _current_connections()
    status = []
    if _app and _app.connection_manager:
        try:
            status = _app.connection_manager.status()
        except Exception as e:
            log.warning(f'获取连接状态失败: {e}')
    return ok(
        connections=conns,
        status=status,
        server={
            'host': cfg.get('settings', 'server.host', '127.0.0.1'),
            'port': cfg.get('settings', 'server.port', 5201),
        },
    )


async def handle_save_connections(request: web.Request):
    """保存连接配置并热重载"""
    body = await json_body(request)

    conns = body.get('connections')
    if not isinstance(conns, list):
        return error('connections 必须为数组')

    cleaned = []
    names = set()
    server_endpoints = set()
    for index, c in enumerate(conns, start=1):
        if not isinstance(c, dict):
            return error(f'第 {index} 条连接必须是对象')
        try:
            item = _sanitize(c)
        except (TypeError, ValueError, OverflowError) as exc:
            return error(f'第 {index} 条连接配置无效: {exc}')
        if item['type'] in ('ws_forward', 'http_client') and not item['url']:
            return error(f'连接 [{item["name"]}] 缺少 URL')
        name = item['name']
        if name in names:
            return error(f'连接名称重复: {name}')
        names.add(name)
        if item['type'] in ('ws_reverse', 'http_server'):
            endpoint = (item['type'], item['port'], '/' + item['path'].strip('/'))
            if endpoint in server_endpoints:
                return error(f'服务器接入端点重复: {item["port"]}{item["path"]}')
            server_endpoints.add(endpoint)
        cleaned.append(item)

    await cfg.set_value_async('connections', 'connections', cleaned)

    if _app:
        try:
            await _app.apply_config('connections')
        except Exception as e:
            log.warning(f'重载连接失败: {e}')
            return error(f'已保存但重载失败: {e}', status=500)

    status = _app.connection_manager.status() if (_app and _app.connection_manager) else []
    return ok(message='连接配置已保存', connections=cleaned, status=status)
