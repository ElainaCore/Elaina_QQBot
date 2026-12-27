"""插件事件的索引构建、匹配与异步分发。"""

import asyncio
import time
from typing import Any

from core.foundation.logging import PLUGIN, get_logger, report_error_async
from core.foundation.tasks import invoke_callback
from core.plugins.context import plugin_scope
from core.protocols.onebot.api import api_call_source
from core.protocols.onebot.contract import event_conversation, event_dispatch_type

log = get_logger(PLUGIN, '管理器')
_MAX_COOLDOWN_ENTRIES = 8192
_DEFAULT_HANDLER_TIMEOUT = 30.0
_SLOW_HANDLER_SECONDS = 1.0


async def _await_with_budget(awaitable, timeout) -> Any:
    seconds = _DEFAULT_HANDLER_TIMEOUT if timeout is None else float(timeout)
    try:
        if seconds <= 0:
            return await awaitable
        async with asyncio.timeout(seconds):
            return await awaitable
    except asyncio.CancelledError as error:
        task = asyncio.current_task()
        if task is None or task.cancelling():
            raise
        # 单个插件等待的子任务被取消，后续插件仍可处理该事件。
        raise RuntimeError('插件回调的子任务已取消') from error


class _DispatchMixin:
    """异步事件分发"""

    _all_handlers: list[dict[str, Any]]
    _all_interceptors: list[dict[str, Any]]
    _all_handler_filters: list[dict[str, Any]]
    _event_handlers: dict[str, tuple[dict[str, Any], ...]]
    _cooldowns: dict[tuple[str, ...], tuple[float, float]]
    _last_cooldown_cleanup: float

    def _is_owner(self, event) -> bool:
        """由插件管理器实现主人身份判断。"""
        raise NotImplementedError

    def _allows_bot(self, allowed, self_id: str) -> bool:
        if allowed is None:
            return True
        matcher = getattr(self, '_bot_identity_matcher', None)
        return matcher(allowed, self_id) if matcher else self_id in allowed

    def _build_dispatch_index(self):
        """按优先级预先建立事件索引，避免逐事件遍历全部处理器。"""
        self._all_handlers = sorted(self._all_handlers, key=lambda h: -h['priority'])
        self._all_interceptors = sorted(self._all_interceptors, key=lambda i: -i['priority'])

        # 消息默认只匹配接收事件。精确通知子类型兼容已有的大类订阅。
        buckets: dict[str, list[dict]] = {}
        for handler in self._all_handlers:
            for kind in handler['event_types'] or ('message',):
                buckets.setdefault(kind, []).append(handler)
        self._event_handlers = {}
        for kind, handlers in buckets.items():
            if kind.startswith(('notice.', 'request.')) and kind.count('.') == 2:
                parent = kind.rsplit('.', 1)[0]
                handlers = [h for h in self._all_handlers if h['event_types'] and (kind in h['event_types'] or parent in h['event_types'])]
            self._event_handlers[kind] = tuple(handlers)

    def _is_cooling_down(self, handler, event) -> bool:
        """检查并更新按机器人、会话和用户隔离的冷却状态。"""
        cooldown = float(handler.get('cooldown') or 0)
        if cooldown <= 0:
            return False
        key = (
            handler.get('_plugin', ''),
            handler['name'],
            str(getattr(event, 'self_id', '') or ''),
            *event_conversation(event),
            str(getattr(event, 'user_id', '') or ''),
        )
        now = time.monotonic()
        previous = self._cooldowns.get(key)
        if previous is not None and now - previous[0] < cooldown:
            return True
        if len(self._cooldowns) >= _MAX_COOLDOWN_ENTRIES and now - self._last_cooldown_cleanup >= 60:
            self._last_cooldown_cleanup = now
            self._cooldowns = {item_key: value for item_key, value in self._cooldowns.items() if now - value[0] < value[1]}
        while len(self._cooldowns) >= _MAX_COOLDOWN_ENTRIES:
            self._cooldowns.pop(next(iter(self._cooldowns)))
        self._cooldowns[key] = (now, cooldown)
        return False

    async def _is_handler_filtered(self, handler, event, cache) -> bool:
        """运行插件级事件过滤器，并按目标插件缓存本次事件的结果。"""
        target_plugin = handler.get('_plugin', '')
        if target_plugin in cache:
            return cache[target_plugin]
        blocked = False
        for item in self._all_handler_filters:
            allowed = item.get('_allowed_bots')
            if not self._allows_bot(allowed, str(getattr(event, 'self_id', '') or '')):
                continue
            try:
                with plugin_scope(item['_context']):
                    result = await _await_with_budget(
                        item['func'](event, target_plugin),
                        item.get('timeout'),
                    )
                if result is True:
                    blocked = True
                    break
            except TimeoutError:
                await report_error_async(PLUGIN, item.get('_plugin', '?'), '处理器过滤器超时')
            except Exception as exc:
                await report_error_async(PLUGIN, item.get('_plugin', '?'), exc)
        cache[target_plugin] = blocked
        return blocked

    async def dispatch(self, event) -> bool:
        """异步分发事件到匹配的处理器, 返回是否命中"""
        # 拦截器
        for ic in self._all_interceptors:
            allowed = ic.get('_allowed_bots')
            if not self._allows_bot(allowed, str(getattr(event, 'self_id', '') or '')):
                continue
            try:
                with plugin_scope(ic['_context']):
                    r = await _await_with_budget(ic['func'](event), ic.get('timeout'))
                if r is True:
                    return True
            except TimeoutError:
                await report_error_async(PLUGIN, ic.get('_plugin', '?'), '事件拦截器超时')
            except Exception as e:
                await report_error_async(PLUGIN, ic.get('_plugin', '?'), e)

        post_type = event.post_type
        message = post_type in ('message', 'message_sent')
        kind = event_dispatch_type(post_type, getattr(event, f'{post_type}_type', '')) if not message else post_type
        sub_type = getattr(event, 'sub_type', '') if post_type in ('notice', 'request') else ''
        subtype = f'{kind}.{sub_type}' if sub_type else kind
        candidates = self._event_handlers.get(subtype) or self._event_handlers.get(kind)
        if not candidates:
            return False

        # 每个候选只检查一次权限和动态兜底条件。拦截器可改写匹配文本。
        content = event.content
        self_id = str(event.self_id or '')
        filter_cache: dict[str, bool] = {}
        retry, fallbacks = [], []
        matched: list[tuple[dict, Any]] = []
        for h in candidates:
            if not self._allows_bot(h.get('_allowed_bots'), self_id):
                continue
            if h['group_only'] and not event.is_group or h['private_only'] and not event.is_private:
                continue
            if h['owner_only'] and not self._is_owner(event):
                continue
            # 为已有 notice.notify 正则保留原文，仅精确订阅者匹配 notice.notify.poke。
            text = content if message or content else (kind if kind in h['event_types'] else subtype)
            if await _fallback_enabled(h, event):
                if not matched:
                    fallbacks.append((h, text))
                continue
            match = h['compiled'].search(text)
            if not match:
                if message and not matched:
                    retry.append(h)
                continue
            if await self._accept_match(h, event, filter_cache):
                matched.append((h, match))
                if h.get('block'):
                    break

        if not matched and retry:
            alt = content[1:] if content.startswith('/') else '/' + content
            matched = await self._match_again(((h, alt) for h in retry), event, filter_cache)
        if not matched and fallbacks:
            matched = await self._match_again(fallbacks, event, filter_cache)
        if not matched:
            return False
        await self._run_chain(matched, event)
        return True

    async def _accept_match(self, handler, event, cache):
        if self._all_handler_filters and await self._is_handler_filtered(handler, event, cache):
            return False
        return not self._is_cooling_down(handler, event)

    async def _match_again(self, candidates, event, cache):
        matched = []
        for handler, text in candidates:
            match = handler['compiled'].search(text)
            if match and await self._accept_match(handler, event, cache):
                matched.append((handler, match))
                if handler.get('block'):
                    break
        return matched

    async def _run_chain(self, matched, event):
        """顺序执行命中的处理器链 (回复顺序与 priority 一致)"""
        for h, match in matched:
            await self._run_handler(h, event, match)

    async def _run_handler(self, h, event, match):
        """执行单个处理器 (带超时和异常捕获)"""
        plugin_name = h['name'] or h.get('_plugin', '')
        started = time.monotonic()
        timeout = _DEFAULT_HANDLER_TIMEOUT if h.get('timeout') is None else float(h['timeout'])
        try:
            fn = h['func']
            with plugin_scope(h['_context']), api_call_source(h.get('_plugin', ''), event):
                await _await_with_budget(fn(event, match), timeout)
        except TimeoutError:
            await report_error_async(PLUGIN, plugin_name, f'处理器 [{h["name"]}] 超时({timeout:g}s)')
        except Exception as e:
            await report_error_async(
                PLUGIN,
                plugin_name,
                e,
                context={
                    'handler': h['name'],
                    'user_id': str(getattr(event, 'user_id', '')),
                    'group_id': str(getattr(event, 'group_id', '')),
                    'content': (event.content if hasattr(event, 'content') else '')[:200],
                },
            )
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= _SLOW_HANDLER_SECONDS:
                log.warning('插件处理器 [%s/%s] 执行 %.3f 秒', h.get('_plugin', '?'), h['name'], elapsed)


async def _fallback_enabled(handler, event) -> bool:
    """解析静态或按事件动态计算的兜底开关。"""
    value = handler.get('fallback', False)
    if not callable(value):
        return bool(value)

    try:
        with plugin_scope(handler['_context']), api_call_source(handler.get('_plugin', ''), event):
            return bool(await _await_with_budget(invoke_callback(value, event), handler.get('timeout')))
    except TimeoutError:
        await report_error_async(PLUGIN, handler.get('_plugin', '?'), '兜底条件判定超时')
    except Exception as exc:
        await report_error_async(PLUGIN, handler.get('_plugin', '?'), exc)
    return True
