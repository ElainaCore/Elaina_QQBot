"""OneBot 消息身份与序号规范化。"""

from __future__ import annotations

import hashlib
from typing import Any

from core.protocols.onebot.contract import FIELD_ALIASES, copy_canonical_fields, normalize_int

_SEQUENCE_FIELDS = (
    'real_seq', *FIELD_ALIASES['real_seq'],
    'message_seq', *FIELD_ALIASES['message_seq'], 'msg_seq', 'sequence',
)
_SEQUENCE_KEYS = frozenset(_SEQUENCE_FIELDS)


def hash_message_id(sequence: int, session_id: int, event_name: str) -> int:
    """生成稳定的 OneBot int32 消息 ID。"""
    key = f"{int(sequence)}:{int(session_id)}:{event_name}".encode()
    value = int.from_bytes(
        hashlib.sha1(key, usedforsecurity=False).digest()[:4],
        "big",
        signed=True,
    )
    return value or 1


def message_id(
    sequence: int,
    *,
    group_id: int | None = None,
    peer_id: int = 0,
    self_id: int = 0,
    nt_msg_seq: int = 0,
) -> int:
    """按会话类型生成跨渠道一致的消息 ID。"""
    sequence = int(sequence or 0)
    if group_id not in (None, 0, ""):
        return hash_message_id(sequence, int(group_id), "group_message")
    peer_id = int(peer_id or 0)
    sent = peer_id == int(self_id or 0)
    if int(nt_msg_seq or 0) > 0:
        return hash_message_id(
            int(nt_msg_seq),
            peer_id,
            "private_message_sent" if sent else "private_message_nt",
        )
    return hash_message_id(
        sequence,
        peer_id,
        "private_message_sent" if sent else "private_message",
    )


def explicit_message_sequence(data: dict[str, Any]) -> int:
    """缓存和动作只读取协议序号，不能拿框架生成的消息 ID 代替。"""
    for key in _SEQUENCE_FIELDS:
        if key in data and (value := normalize_int(data[key])):
            return value
    return 0


def normalize_identity_fields(data: dict[str, Any]) -> None:
    """在入口展开别名后、移除原始字段前确定 ID 和序号。"""
    message_id = normalize_int(data.get('message_id'))
    message_seq = normalize_int(data.get('message_seq')) or normalize_int(data.get('msg_seq'))
    sequence = explicit_message_sequence(data)
    # 有序号字段时，0 表示无可用序号。仅旧事件完全缺少该字段时沿用消息 ID。
    if not sequence and _SEQUENCE_KEYS.isdisjoint(data):
        sequence = message_id
    data['message_id'] = message_id or sequence
    data['real_id'] = normalize_int(data.get('real_id')) or data['message_id']
    data['message_seq'] = message_seq or sequence
    data['real_seq'] = sequence


def normalize_message_identity(payload: dict[str, Any], fallback_self_id: str = "") -> dict[str, Any]:
    """补齐 message_id、message_seq、real_id 与 real_seq。"""
    data = copy_canonical_fields(payload)
    if fallback_self_id and data.get("self_id") in (None, "", 0, "0"):
        data["self_id"] = str(fallback_self_id)

    normalize_identity_fields(data)
    return data
