"""统一四渠道事件入口。"""

from __future__ import annotations

import time
from collections import OrderedDict

from core.foundation.logging import SYSTEM, get_logger
from core.protocols.onebot.adapter import OneBotAdapter
from core.protocols.onebot.contract import event_deduplication_key, event_ordering_key
from core.runtime.event_dispatcher import EventDispatcher

log = get_logger(SYSTEM, '事件管线')


class EventPipeline:
    """规范化、幂等和排队的单一入口。"""

    def __init__(
        self,
        adapter: OneBotAdapter,
        dispatcher: EventDispatcher,
        *,
        dedup_ttl: float = 5.0,
        dedup_limit: int = 8192,
    ) -> None:
        self._adapter = adapter
        self._dispatcher = dispatcher
        self._dedup_ttl = max(0.0, float(dedup_ttl))
        self._dedup_limit = max(128, int(dedup_limit))
        self._recent: OrderedDict[tuple[str, ...], float] = OrderedDict()
        self._dropped_duplicates = 0
        self._accepted = 0
        self._invalid = 0
        self._overloaded = 0
        self._closing = False
        self._next_warning = 0.0

    @property
    def stats(self) -> dict[str, int]:
        return {
            'accepted': self._accepted,
            'rejected': self._invalid + self._overloaded,
            'invalid': self._invalid,
            'overloaded': self._overloaded,
            'duplicates': self._dropped_duplicates,
            'pending': self._dispatcher.pending_count,
        }

    async def ingest(
        self,
        payload: dict,
        default_self_id: str = '',
        *,
        source: str = '',
    ) -> bool:
        if self._closing:
            return False
        event = self._adapter.parse_event(payload, default_self_id, source)
        if event is None:
            self._invalid += 1
            return False
        key = event_deduplication_key(event) if self._dedup_ttl > 0 else None
        now = time.monotonic()
        if key is not None and self._is_duplicate(key, now):
            self._dropped_duplicates += 1
            return True
        accepted = await self._dispatcher.submit(event_ordering_key(event), event)
        if accepted:
            self._accepted += 1
            if key is not None:
                self._recent[key] = now
                if len(self._recent) > self._dedup_limit:
                    self._recent.popitem(last=False)
        else:
            self._overloaded += 1
            if now >= self._next_warning:
                self._next_warning = now + 10
                log.warning('事件队列已满，累计拒绝 %d 条事件', self._overloaded)
        return accepted

    def _is_duplicate(self, key: tuple[str, ...], now: float) -> bool:
        # 按首次接收时间淘汰。重复上报不能改变顺序或延长有效期。
        while self._recent:
            first_seen = next(iter(self._recent.values()))
            if now - first_seen <= self._dedup_ttl:
                break
            self._recent.popitem(last=False)
        return key in self._recent

    def stop_accepting(self) -> None:
        self._closing = True

    async def shutdown(self) -> None:
        self.stop_accepting()
        self._recent.clear()
        await self._dispatcher.shutdown()


__all__ = ['EventPipeline']
