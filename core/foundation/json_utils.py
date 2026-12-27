"""大块 JSON 在线程中解析，小消息避免线程切换。"""

import asyncio
import json
import sys
from collections.abc import Iterable
from typing import Any

# 对已解码的文本按字符数判断，避免为了测量大小再编码一遍。
JSON_THREAD_THRESHOLD = 128 * 1024


def estimate_json_bytes(value: Any, *, limit: int | None = None, max_items: int | None = None) -> int:
    """估算驻留大小，超过预算即可返回，无需编码或复制消息正文。

    容器按身份去重，标量按引用次数保守计费。仅用于内存预算，不代表传输
    字节数。缓存可同时提供 limit 和 max_items，结构过于复杂时直接跳过缓存。
    """
    seen: set[int] = set()
    pending: list[Iterable[Any]] = [(value,)]
    size = 0
    while pending:
        container = pending.pop()
        if isinstance(container, dict):
            # JSON 的键是字符串，无需逐一判断嵌套类型或记录身份。
            size += sum(map(sys.getsizeof, container))
            if limit is not None and size > limit:
                return size
            container = container.values()
        for item in container:
            if isinstance(item, (dict, list, tuple)):
                identity = id(item)
                if identity in seen:
                    continue
                seen.add(identity)
                if max_items is not None and limit is not None:
                    max_items -= len(item) * (2 if isinstance(item, dict) else 1)
                    if max_items < 0:
                        return limit + 1
                pending.append(item)
            size += sys.getsizeof(item, 0)
            if limit is not None and size > limit:
                return size
    return size


async def loads_async(data: str | bytes | bytearray, **kwargs: Any) -> Any:
    """与 json.loads 保持相同的返回值和异常语义。"""
    if len(data) < JSON_THREAD_THRESHOLD:
        return json.loads(data, **kwargs)
    return await asyncio.to_thread(json.loads, data, **kwargs)
