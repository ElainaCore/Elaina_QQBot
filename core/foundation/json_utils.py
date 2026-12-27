"""大块 JSON 在线程中解析，小消息避免线程切换。"""

import asyncio
import json
from typing import Any

# 对已解码的文本按字符数判断，避免为了测量大小再编码一遍。
JSON_THREAD_THRESHOLD = 128 * 1024


async def loads_async(data: str | bytes | bytearray, **kwargs: Any) -> Any:
    """与 json.loads 保持相同的返回值和异常语义。"""
    if len(data) < JSON_THREAD_THRESHOLD:
        return json.loads(data, **kwargs)
    return await asyncio.to_thread(json.loads, data, **kwargs)
