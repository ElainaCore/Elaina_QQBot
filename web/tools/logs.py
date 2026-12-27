"""日志查询 — 最近日志 / 分页 / 登录日志 (异步架构)"""

import asyncio
import contextlib
import json

from aiohttp import web

import web.auth as auth
from core.protocols.onebot.event_labels import event_label
from web.protocol import api_response, json_body, ok
from web.tools import _common

_RECENT_LIMIT = 200
_LOG_SQL = f'SELECT * FROM log ORDER BY id DESC LIMIT {_RECENT_LIMIT}'


def set_context(app_instance):
    _common.set_app(app_instance)


async def _query_recent(log_type: str, bot_qq: str = '') -> list:
    rows = await _common.query_log(log_type, _LOG_SQL, bot_qq=bot_qq)
    rows.reverse()  # 升序: 旧 → 新
    return rows


def _raw_response(row: dict):
    """返回已持久化的原始结构化数据。"""
    raw_data = row.get('raw_data', '')
    if raw_data not in ('', None):
        if isinstance(raw_data, str):
            with contextlib.suppress(TypeError, ValueError):
                return json.loads(raw_data)
        return raw_data
    return dict(row)


def _transform_generic_rows(rows: list) -> list:
    result = []
    for row in rows:
        item = dict(row)
        item['raw_response'] = _raw_response(item)
        result.append(item)
    return result


def _json_object(value) -> dict:
    if isinstance(value, dict):
        return value
    if value:
        with contextlib.suppress(TypeError, ValueError):
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
    return {}


def _transform_message_rows(rows: list, bot_qq: str = '') -> list:
    """将 DB 行转换为前端 Logs.vue 期望的字段格式"""
    result = []
    for r in rows:
        extra = r.get('extra', '')
        extra_data = _json_object(extra) if extra not in ('', 'send', 'recalled') else {}
        direction = 'send' if extra == 'send' or extra_data.get('direction') == 'send' else 'receive'
        bot_id = str(r.get('source', '') or bot_qq)
        user_id = str(r.get('user_id', '') or '')
        group_id = str(r.get('group_id', '') or '')
        message_type = str(r.get('message_type', '') or ('group' if group_id else 'private'))
        location = f'群 {group_id}' if group_id else f'QQ {user_id}' if user_id else ''
        nickname = str(extra_data.get('nickname') or '')
        sender_qq = user_id or (bot_id if direction == 'send' else '')
        result.append(
            {
                'timestamp': r.get('timestamp', ''),
                'content': r.get('content', ''),
                'user_id': user_id,
                'group_id': group_id,
                'message_id': r.get('message_id', ''),
                'message_type': message_type,
                'bot_qq': bot_id,
                'source': bot_id,
                'direction': direction,
                'direction_label': '发送' if direction == 'send' else '接收',
                'nickname': nickname,
                'sender': nickname or sender_qq,
                'sender_name': nickname,
                'sender_qq': sender_qq,
                'location': location,
                'raw_message': r.get('raw_data', ''),
                'raw_response': _raw_response(r),
            }
        )
    return result


def _transform_lifecycle_rows(rows: list, bot_qq: str = '') -> list:
    """将事件(通知)DB 行转换为前端「事件」面板期望的字段格式"""
    result = []
    for r in rows:
        event_type = r.get('message_type', '')
        raw_data = r.get('raw_data', '')
        raw_response = _raw_response(r)
        raw_payload = raw_response if isinstance(raw_response, dict) else {}
        sub_type = str(raw_payload.get('sub_type') or '')
        user_id = str(r.get('user_id', '') or raw_payload.get('user_id') or '')
        group_id = str(r.get('group_id', '') or raw_payload.get('group_id') or '')
        event_bot = str(r.get('source', '') or raw_payload.get('self_id') or bot_qq)
        result.append({
            'timestamp': r.get('timestamp', ''),
            'type': event_type,
            'event_type': event_type,
            'type_label': event_label(event_type, sub_type),
            'user_id': user_id,
            'group_id': group_id,
            'bot_qq': event_bot,
            'source': event_bot,
            'location': f'群 {group_id}' if group_id else f'QQ {user_id}' if user_id else '',
            'content': r.get('content', ''),
            'raw_message': raw_data,
            'raw_response': raw_response,
        })
    return result


async def handle_recent_logs(request: web.Request):
    requested = str(request.query.get('bot_qq') or '')
    bot_ids = [requested] if requested else _common.bot_ids()
    if not bot_ids:
        bot_ids = [_common.primary_bot_qq()]
    msg_rows, lc_rows = [], []
    for bot_qq in bot_ids:
        messages, events = await asyncio.gather(_query_recent('message', bot_qq), _query_recent('lifecycle', bot_qq))
        msg_rows.extend(messages)
        lc_rows.extend(events)
    framework, errors = await asyncio.gather(_query_recent('framework'), _query_recent('error'))
    fallback_bot = requested or (bot_ids[0] if len(bot_ids) == 1 else '')
    return await asyncio.to_thread(_recent_response, msg_rows, lc_rows, framework, errors, fallback_bot)


def _recent_response(msg_rows, lc_rows, framework, errors, fallback_bot):
    msg_rows.sort(key=lambda row: row.get('timestamp', ''))
    lc_rows.sort(key=lambda row: row.get('timestamp', ''))
    return api_response(
        {
            'success': True,
            'message': _transform_message_rows(msg_rows, fallback_bot),
            'framework': _transform_generic_rows(framework),
            'error': _transform_generic_rows(errors),
            'lifecycle': _transform_lifecycle_rows(lc_rows, fallback_bot),
        }
    )


async def handle_get_logs(request: web.Request):
    log_type = request.match_info.get('log_type', 'message')
    if log_type not in ('message', 'framework', 'error', 'lifecycle'):
        return web.json_response({'error': '无效的日志类型'}, status=400)

    def _positive_int(raw: object, default: int) -> int:
        try:
            value = int(str(raw))
        except (TypeError, ValueError):
            return default
        return value

    # 分页参数必须夹紧：page_size=-1 会生成 LIMIT -1 (SQLite 视为无上限)，
    # 直接把整张表读进内存。
    page = max(1, _positive_int(request.query.get('page', '1'), 1))
    page_size = _positive_int(request.query.get('size', '50'), 50)
    page_size = min(max(1, page_size), 200)
    offset = (page - 1) * page_size

    requested = str(request.query.get('bot_qq') or '')
    if log_type in ('message', 'lifecycle'):
        bot_ids = [requested] if requested else _common.bot_ids() or [_common.primary_bot_qq()]
        accounts = [_common.resolve_bot_qq(bot_qq) for bot_qq in bot_ids]
        service = _common.log_service()
        rows, total = await service.query_page(log_type, accounts, offset, page_size) if service else ([], 0)
    else:
        rows = await _common.query_log(
            log_type,
            f'SELECT * FROM log ORDER BY id DESC LIMIT {page_size} OFFSET {offset}',
        )
        total_rows = await _common.query_log(log_type, 'SELECT COUNT(*) AS cnt FROM log')
        total = (total_rows[0].get('cnt') or 0) if total_rows else 0
    return await asyncio.to_thread(_logs_response, log_type, rows, requested, total, page, page_size)


def _logs_response(log_type, rows, requested, total, page, page_size):
    if log_type == 'message':
        rows = _transform_message_rows(rows, requested)
    elif log_type == 'lifecycle':
        rows = _transform_lifecycle_rows(rows, requested)
    else:
        rows = _transform_generic_rows(rows)
    return ok(
        logs=rows,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


async def handle_get_login_logs(request: web.Request):
    return await asyncio.to_thread(_login_logs_response, auth.ip_access_data.copy())


def _login_logs_response(snapshot):
    logs = auth.get_login_logs(snapshot)
    total = len(logs)
    banned = sum(1 for e in logs if e.get('is_banned'))
    return api_response(
        {
            'success': True,
            'data': logs,
            'stats': {'total': total, 'banned': banned, 'active': total - banned},
        }
    )


async def handle_unban_ip(request: web.Request):
    try:
        body = await json_body(request)
        ip = body.get('ip', '')
        if not ip:
            return web.json_response({'success': False, 'error': '缺少 IP'}, status=400)
        if auth.unban_ip(ip):
            return web.json_response({'success': True, 'message': f'已解封: {ip}'})
        return web.json_response({'success': False, 'error': 'IP 不存在'}, status=404)
    except Exception as e:
        return web.json_response({'success': False, 'error': str(e)}, status=500)


async def handle_delete_ip(request: web.Request):
    try:
        body = await json_body(request)
        ip = body.get('ip', '')
        if not ip:
            return web.json_response({'success': False, 'error': '缺少 IP'}, status=400)
        if auth.delete_ip_record(ip):
            return web.json_response({'success': True, 'message': f'已删除: {ip}'})
        return web.json_response({'success': False, 'error': 'IP 不存在'}, status=404)
    except Exception as e:
        return web.json_response({'success': False, 'error': str(e)}, status=500)
