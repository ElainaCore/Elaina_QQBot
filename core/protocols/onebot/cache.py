"""OneBot 消息短期缓存。"""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from typing import Any

from core.foundation.json_utils import estimate_json_bytes
from core.protocols.onebot.contract import normalize_int
from core.protocols.onebot.identity import explicit_message_sequence


class MessageCache:
    """按条数和估算字节数淘汰最早写入的消息。"""

    def __init__(self, limit: int = 2000, *, max_bytes: int = 32 * 1024 * 1024) -> None:
        self._limit = max(1, int(limit))
        self._max_bytes = max(1, int(max_bytes))
        self._bytes = 0
        self._items: OrderedDict[tuple[str, int], tuple[dict[str, Any], int]] = OrderedDict()
        self._sequences: dict[tuple[str, int], set[int]] = {}

    def _forget(self, key: tuple[str, int]) -> None:
        scope, message_id = key
        old, size = self._items.pop(key)
        self._bytes -= size
        seq_key = scope, explicit_message_sequence(old)
        ids = self._sequences.get(seq_key)
        if ids is not None:
            ids.discard(message_id)
            if not ids:
                del self._sequences[seq_key]

    def put(self, payload: dict[str, Any], scope: str = '') -> None:
        message_id = normalize_int(payload.get('message_id'))
        if not message_id:
            return
        scope = str(scope)
        key = (scope, message_id)
        if key in self._items:
            self._forget(key)
        # 复杂转发的容器遍历和复制也会占用事件循环，超过预算时跳过缓存。
        size = estimate_json_bytes(payload, limit=self._max_bytes, max_items=32768)
        if size > self._max_bytes:
            return
        # 消息段可由插件改写，缓存与读者都不应共享其嵌套容器。
        try:
            snapshot = deepcopy(payload)
        except RecursionError:
            return
        self._items[key] = snapshot, size
        self._bytes += size
        if sequence := explicit_message_sequence(payload):
            self._sequences.setdefault((scope, sequence), set()).add(message_id)
        while len(self._items) > self._limit or self._bytes > self._max_bytes:
            self._forget(next(iter(self._items)))

    def get(self, message_id: int, scope: str = '') -> dict[str, Any] | None:
        target = normalize_int(message_id)
        if not target:
            return None
        cached = self._items.get((str(scope), target))
        if cached is not None:
            return deepcopy(cached[0])
        return self.by_sequence(target, scope)

    def by_sequence(self, sequence: int, scope: str = '') -> dict[str, Any] | None:
        """只在账号下序号唯一时兼容旧调用。不同群的序号可能重复。"""
        scope = str(scope)
        ids = self._sequences.get((scope, sequence))
        if not ids or len(ids) != 1:
            return None
        return deepcopy(self._items[(scope, next(iter(ids)))][0])

    def __len__(self) -> int:
        return len(self._items)
