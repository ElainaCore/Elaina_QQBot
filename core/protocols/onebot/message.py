"""所有传输方式共用的 OneBot 消息和动作规范化。"""

import json
import re
from typing import Any

from core.protocols.onebot.contract import normalize_message_kind

# 无效的 CQ 前缀应保留作文本，不能跨过下一个左括号吞掉有效消息段。
_CQ_PATTERN = re.compile(r'\[CQ:([^,\[\]=\s]+)((?:,[^,\[\]=\s]+=[^,\[\]]*)*)\]')
_ACTION_SUFFIX = re.compile(r'_(?:async|rate_limited)$', re.IGNORECASE)
_SEND_ACTIONS = frozenset({'send_msg', 'send_group_msg', 'send_private_msg'})
_FORWARD_ACTIONS = frozenset({'send_forward_msg', 'send_group_forward_msg', 'send_private_forward_msg'})


def _cq_decode(value: str) -> str:
    return value.replace('&#44;', ',').replace('&#91;', '[').replace('&#93;', ']').replace('&amp;', '&')


def _cq_encode(value: Any) -> str:
    if isinstance(value, (dict, list, bool)):
        value = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return str(value).replace('&', '&amp;').replace('[', '&#91;').replace(']', '&#93;').replace(',', '&#44;')


def _cq_encode_text(value: Any) -> str:
    return str(value).replace('&', '&amp;').replace('[', '&#91;').replace(']', '&#93;')


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'on'}
    return bool(value)


def _segment_type(value: str) -> str:
    name = value.strip().lower()
    return 'record' if name in {'voice', 'audio'} else name


def parse_cq_message(value: str) -> list[dict]:
    """将 CQ 字符串解析为 OneBot 消息段，并保留周围文本。"""
    segments: list[dict] = []
    offset = 0
    for match in _CQ_PATTERN.finditer(value):
        if match.start() > offset:
            segments.append({'type': 'text', 'data': {'text': _cq_decode(value[offset : match.start()])}})
        data = {}
        for item in match.group(2).lstrip(',').split(','):
            if not item:
                continue
            key, separator, raw = item.partition('=')
            data[key] = _cq_decode(raw if separator else '')
        segments.append({'type': _segment_type(match.group(1)), 'data': data})
        offset = match.end()
    if offset < len(value):
        segments.append({'type': 'text', 'data': {'text': _cq_decode(value[offset:])}})
    return segments or [{'type': 'text', 'data': {'text': value}}]


def normalize_message(message: Any, *, auto_escape: bool = False) -> list[dict]:
    """返回四种渠道共用的标准 OneBot 数组消息。"""
    if isinstance(message, str):
        return [{'type': 'text', 'data': {'text': message}}] if auto_escape else parse_cq_message(message)
    if isinstance(message, dict):
        message = [message]
    if not isinstance(message, (list, tuple)):
        return []

    normalized = []
    for segment in message:
        if not isinstance(segment, dict):
            if segment is not None:
                normalized.append({'type': 'text', 'data': {'text': str(segment)}})
            continue
        segment_type = _segment_type(str(segment.get('type') or ''))
        if not segment_type:
            continue
        data = segment.get('data')
        if isinstance(data, dict):
            normalized_data = dict(data)
        elif data is None:
            normalized_data = {}
        else:
            # 兼容直接把 json/xml 字符串放在 data 字段的简写。
            normalized_data = {'data': data}
        if segment_type == 'text' and 'text' in normalized_data:
            normalized_data['text'] = str(normalized_data['text'])
        normalized.append({'type': segment_type, 'data': normalized_data})
    return normalized


def message_to_cq(message: Any) -> str:
    return segments_to_cq(normalize_message(message))


def segments_to_cq(segments: list[dict]) -> str:
    """编码已规范化的消息段，避免再次构造消息数组。"""
    parts = []
    for segment in segments:
        segment_type = segment['type']
        data = segment['data']
        if segment_type == 'text':
            parts.append(_cq_encode_text(data.get('text') or ''))
            continue
        fields = ','.join(f'{key}={_cq_encode(value)}' for key, value in data.items() if value is not None)
        parts.append(f'[CQ:{segment_type}{"," if fields else ""}{fields}]')
    return ''.join(parts)


def resolve_send_message_type(action: str, params: dict) -> str:
    """专用动作优先，其次按显式类型和目标判断。临时私聊也可能带 group_id。"""
    if action in {'send_group_msg', 'send_group_forward_msg'}:
        return 'group'
    if action in {'send_private_msg', 'send_private_forward_msg'}:
        return 'private'
    requested = params.get('message_type')
    if requested not in (None, ''):
        return str(normalize_message_kind(requested, default=''))
    return 'group' if params.get('group_id') not in (None, '', 0, '0') else 'private'


def normalize_action_request(action: str, params: dict | None) -> tuple[str, dict]:
    """在选择本机、WebSocket 或 HTTP 传输前规范化 API 调用。"""
    normalized_action = _ACTION_SUFFIX.sub('', str(action or '').strip())
    normalized_params = dict(params or {})
    if normalized_action in _SEND_ACTIONS and 'message' in normalized_params:
        normalized_params['message'] = normalize_message(
            normalized_params['message'],
            auto_escape=_as_bool(normalized_params.get('auto_escape')),
        )
    if normalized_action in _SEND_ACTIONS or normalized_action in _FORWARD_ACTIONS:
        message_type = resolve_send_message_type(normalized_action, normalized_params)
        if not message_type:
            raise ValueError('message_type 必须是 group 或 private')
        target = 'group_id' if message_type == 'group' else 'user_id'
        if normalized_params.get(target) in (None, '', 0, '0'):
            raise ValueError(f'{normalized_action} 缺少 {target}')
        normalized_params['message_type'] = message_type
    return normalized_action, normalized_params
