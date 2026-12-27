"""OneBot 事件与已发送消息的展示、去重和持久化。"""

from __future__ import annotations

import datetime
import json
import re
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from core.foundation.logging import SYSTEM, get_logger
from core.protocols.onebot.contract import event_conversation
from core.protocols.onebot.event import MessageEvent, MetaEvent, NoticeEvent, RequestEvent
from core.protocols.onebot.event_labels import event_label
from core.protocols.onebot.message import resolve_send_message_type
from core.protocols.onebot.protocol import action_succeeded
from core.services.logs import LogService

log = get_logger(SYSTEM, '事件日志')

_MESSAGE_LABELS = {
    'image': '图片',
    'face': '表情',
    'record': '语音',
    'video': '视频',
    'reply': '回复',
    'json': 'JSON',
    'xml': 'XML',
    'node': '合并转发',
}
_SEND_ACTIONS = {'send_msg', 'send_group_msg', 'send_private_msg'}


def _markdown_text(segment: dict) -> str:
    value = segment.get('data') or segment
    for _ in range(5):
        if isinstance(value, dict):
            value = value.get('content') or value.get('text') or value.get('markdown') or value.get('data')
        elif isinstance(value, str) and value.lstrip().startswith('{'):
            try:
                decoded = json.loads(value)
            except (ValueError, RecursionError):
                break
            if not isinstance(decoded, dict) or not any(key in decoded for key in ('content', 'text', 'markdown')):
                break
            value = decoded
        else:
            break
    return value if isinstance(value, str) else ''


def markdown_preview(segment: dict) -> str:
    """会话列表和日志只展示首行摘要，正文由面板从原始消息段渲染。"""
    first = _markdown_text(segment).strip().splitlines()[:1]
    title = re.sub(r'^#{1,6}\s+', '', first[0]).strip() if first else ''
    title = title.replace('**', '').replace('__', '').strip(' `>')
    return '[Markdown] ' + title[:90] if title else '[Markdown]'


def format_message_content(message: Any) -> str:
    """将 OneBot 字符串或消息段转换为适合日志展示的文本。"""
    if isinstance(message, str):
        return message.strip() or '[空消息]'
    segments: list | tuple
    if isinstance(message, dict):
        segments = (message,)
    elif isinstance(message, (list, tuple)):
        segments = message
    else:
        content = str(message or '').strip()
        return content or '[空消息]'

    parts: list[str] = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        segment_type = str(segment.get('type') or '')
        data = segment.get('data')
        if not isinstance(data, dict):
            data = {}
        if segment_type == 'text':
            parts.append(str(data.get('text') or '').strip())
        elif segment_type == 'at':
            parts.append(f'@{data.get("qq", "")}')
        elif segment_type == 'markdown':
            parts.append(markdown_preview(segment))
        elif segment_type in _MESSAGE_LABELS:
            parts.append(f'[{_MESSAGE_LABELS[segment_type]}]')
        elif segment_type:
            parts.append(f'[{segment_type}]')
    return ''.join(parts) or '[空消息]'


def _sent_markdown_payload(message: Any) -> str:
    """发送回执不含正文。仅保留渲染 Markdown 混排需要的字段，避免记录附件内容。"""
    segments = message if isinstance(message, (list, tuple)) else [message]
    if not any(isinstance(item, dict) and item.get('type') == 'markdown' for item in segments):
        return ''
    fields = {
        'text': ('text',),
        'at': ('qq', 'name', 'target', 'user_id'),
        'reply': ('id',),
    }
    display = []
    for item in segments:
        if not isinstance(item, dict):
            continue
        kind = str(item.get('type') or '')
        data = item.get('data')
        if not isinstance(data, dict):
            data = {}
        values = {key: data[key] for key in fields.get(kind, ()) if isinstance(data.get(key), (str, int))}
        if kind == 'markdown':
            values = {'content': _markdown_text(item)}
        display.append({'type': kind, 'data': values})
    return json.dumps({'message': display}, ensure_ascii=False)


def is_channel_payload(raw: dict) -> bool:
    """日志与面板共用会话分类。QQNT 的 100 为群临时私聊，guildId 可携带来源群号。"""
    if str(raw.get('message_type') or '').lower() in {'guild', 'channel'}:
        return True
    if any(raw.get(key) not in (None, '', 0, '0') for key in ('channel_id', 'channelId')):
        return True
    chat_type = raw.get('_chat_type', raw.get('chatType', raw.get('chat_type')))
    if chat_type not in (None, ''):
        try:
            kind = int(chat_type)
            if kind == 100:
                return False
            if kind not in (1, 2):
                return True
        except (TypeError, ValueError, OverflowError):
            if str(chat_type).lower() in {'guild', 'channel'}:
                return True
    return any(raw.get(key) not in (None, '', 0, '0') for key in ('guild_id', 'guildId'))


def is_channel_message(event: MessageEvent) -> bool:
    """频道消息不进入普通群聊或私聊的消息记录。"""
    return is_channel_payload(event.raw_data) if isinstance(event.raw_data, dict) else False


class EventLogRecorder:
    """集中维护事件日志策略，避免应用编排器承担数据转换职责。"""

    def __init__(
        self,
        storage: LogService,
        web_callback: Callable[[str, dict], None] | None = None,
        *,
        recent_message_limit: int = 4096,
    ) -> None:
        self._storage = storage
        self._web_callback = web_callback
        self._recent_limit = max(1, recent_message_limit)
        self._recent_messages: OrderedDict[tuple[str, ...], None] = OrderedDict()

    def _already_recorded(self, key: tuple[str, ...]) -> bool:
        if key in self._recent_messages:
            self._recent_messages.move_to_end(key)
            return True
        return False

    def _queue_message(self, entry: dict, sent_key: tuple[str, ...] | None, *, sender: str, sender_name: str, sender_qq: str) -> bool:
        # 回执与自发消息可能先后到达。未能入队时，另一条路径仍有机会补记。
        accepted = self._storage.add_nowait('message', entry, bot_qq=entry['source'])
        if not accepted and sent_key:
            return False
        if sent_key and entry['message_id'] not in ('', '0'):
            self._recent_messages[sent_key] = None
            if len(self._recent_messages) > self._recent_limit:
                self._recent_messages.popitem(last=False)
        if self._web_callback:
            self._push_web('message', {
                'timestamp': entry['timestamp'],
                'content': entry['content'],
                'user_id': entry['user_id'],
                'group_id': entry['group_id'],
                'message_id': entry['message_id'],
                'message_type': entry['message_type'],
                'sender': sender,
                'sender_name': sender_name,
                'sender_qq': sender_qq,
                'bot_qq': entry['source'],
                'direction': 'send' if sent_key else 'receive',
                'raw_message': entry['raw_data'],
            })
        return accepted

    def _push_web(self, log_type: str, entry: dict) -> None:
        if self._web_callback:
            self._web_callback(log_type, entry)

    async def log_sent_message(self, self_id: str, action: str, params: dict, response: dict) -> bool:
        """记录成功发送的 OneBot 消息。"""
        if action not in _SEND_ACTIONS or not action_succeeded(response):
            return False

        message_type = resolve_send_message_type(action, params)
        if message_type not in {'group', 'private'}:
            return False

        target_key = 'group_id' if message_type == 'group' else 'user_id'
        target_id = str(params.get(target_key) or '')
        if not target_id or target_id == '0':
            return False

        bot_qq = str(self_id or '')
        result_data = response.get('data')
        if not isinstance(result_data, dict):
            result_data = {}
        message_id = str(result_data.get('message_id') or '')
        if message_id == '0':
            message_id = ''
        sent_key = (bot_qq, message_type, target_id, message_id)
        if self._already_recorded(sent_key):
            return True
        content = format_message_content(params.get('message'))
        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        raw_message = _sent_markdown_payload(params.get('message'))

        group_id = target_id if message_type == 'group' else ''
        user_id = '' if message_type == 'group' else target_id
        location = f'群({target_id})' if message_type == 'group' else f'私聊({target_id})'
        display = content[:100] + '...' if len(content) > 100 else content
        log.info(
            '[%s] 发送%s | %s | %s',
            bot_qq,
            '群聊' if message_type == 'group' else '私聊',
            location,
            display,
            extra={'web_skip': True},
        )

        return self._queue_message(
            {
                'timestamp': timestamp,
                'content': content,
                'source': bot_qq,
                'user_id': user_id,
                'group_id': group_id,
                'message_id': message_id,
                'message_type': message_type,
                'raw_data': raw_message,
                'extra': 'send',
            },
            sent_key,
            sender=bot_qq,
            sender_name='',
            sender_qq=bot_qq,
        )

    async def log_event(self, event: Any) -> None:
        """记录已经完成规范化的 OneBot 事件。"""
        if isinstance(event, MetaEvent) and str(event.meta_event_type).lower() == 'heartbeat':
            return
        if isinstance(event, MessageEvent):
            await self._log_message_event(event)
        elif isinstance(event, (NoticeEvent, RequestEvent, MetaEvent)):
            await self._log_lifecycle_event(event)

    async def _log_message_event(self, event: MessageEvent) -> None:
        if is_channel_message(event):
            return
        is_sent = bool(getattr(event, 'is_sent', False))
        scene, target_id = event_conversation(event)
        message_id = str(event.message_id or '')
        sent_key = (event.self_id, scene, target_id, message_id) if is_sent else None
        if sent_key and self._already_recorded(sent_key):
            return

        msg_type = '群聊' if event.is_group else '私聊'
        sender = event.sender_card or event.sender_nickname or str(event.user_id)
        location = f'群({event.group_id})' if event.is_group else f'私聊({target_id})'
        content = format_message_content(event.message)
        display = content[:100] + '...' if len(content) > 100 else content
        verb = '发送' if is_sent else '接收'
        log.info(f'[{event.self_id}] {verb}{msg_type} | {location} | {sender}: {display}', extra={'web_skip': True})

        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        bot_qq = str(event.self_id or '')
        raw_json = json.dumps(event.raw_data, ensure_ascii=False)
        nickname = ''
        if isinstance(event.sender, dict):
            nickname = event.sender.get('card') or event.sender.get('nickname') or ''
        user_id = target_id if is_sent and event.is_private else str(event.user_id)
        group_id = target_id if event.is_group else ''
        direction = 'send' if is_sent else 'receive'

        self._queue_message(
            {
                'timestamp': timestamp,
                'content': content,
                'source': bot_qq,
                'user_id': user_id,
                'group_id': group_id,
                'message_id': message_id,
                'message_type': event.message_type,
                'raw_data': raw_json,
                'extra': json.dumps({'nickname': nickname, 'direction': direction}, ensure_ascii=False),
            },
            sent_key,
            sender=sender,
            sender_name=sender,
            sender_qq=str(event.user_id or bot_qq),
        )

    async def _log_lifecycle_event(self, event: NoticeEvent | RequestEvent | MetaEvent) -> None:
        if isinstance(event, NoticeEvent):
            event_type = event.notice_type
        elif isinstance(event, RequestEvent):
            event_type = f'request.{event.request_type}'
        else:
            event_type = f'meta_event.{event.meta_event_type}'
        sub_type = str(getattr(event, 'sub_type', '') or event.raw_data.get('sub_type') or '')
        user_id = str(getattr(event, 'user_id', '') or '')
        group_id = str(getattr(event, 'group_id', '') or '')
        type_label = event_label(event_type, sub_type)
        log.debug(f'事件: {type_label} | 群 {group_id} | 用户 {user_id}', extra={'web_skip': True})

        now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        bot_qq = str(event.self_id or '')
        raw_json = json.dumps(event.raw_data, ensure_ascii=False)
        content = f'{type_label} | 群{group_id} | 用户{user_id}'
        self._push_web(
            'lifecycle',
            {
                'timestamp': now,
                'type': event_type,
                'event_type': event_type,
                'type_label': type_label,
                'user_id': user_id,
                'group_id': group_id,
                'bot_qq': bot_qq,
                'content': content,
                'raw_message': raw_json,
            },
        )
        await self._storage.add(
            'lifecycle',
            {
                'timestamp': now,
                'content': content,
                'source': bot_qq,
                'user_id': user_id,
                'group_id': group_id,
                'message_type': event_type,
                'raw_data': raw_json,
            },
            bot_qq=bot_qq,
            durable=False,
        )
        if isinstance(event, NoticeEvent) and event.notice_type in ('group_recall', 'friend_recall'):
            recalled_mid = str(event.raw_data.get('message_id', '') or '')
            if recalled_mid and recalled_mid != '0':
                await self._storage.mark_recalled(
                    bot_qq, recalled_mid, group_id=group_id, user_id=user_id,
                )
