"""插件事件的索引构建、匹配与异步分发。"""

import asyncio
import time
from collections import OrderedDict, defaultdict
from typing import Any

from core.foundation.logging import PLUGIN, get_logger, report_error_async
from core.foundation.tasks import invoke_callback
from core.plugins.context import PluginContext, PluginInfo, plugin_event_scope
from core.protocols.onebot.contract import event_conversation, event_dispatch_type

log = get_logger(PLUGIN, '管理器')
_MAX_COOLDOWN_ENTRIES = 8192
_DEFAULT_HANDLER_TIMEOUT = 30.0
_SLOW_HANDLER_SECONDS = 1.0
_CooldownKey = tuple[str, ...]
_Match = tuple[dict, Any, _CooldownKey | None]


def _cooldown_key(handler, event) -> _CooldownKey:
    return (
        handler.get('_plugin', ''),
        handler['name'],
        str(getattr(event, 'self_id', '') or ''),
        *event_conversation(event),
        str(getattr(event, 'user_id', '') or ''),
    )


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

    _plugins: dict[str, PluginInfo]
    _disabled_plugins: set[str]
    _all_handlers: list[dict[str, Any]]
    _all_interceptors: list[dict[str, Any]]
    _all_handler_filters: list[dict[str, Any]]
    _event_handlers: dict[str, tuple[dict[str, Any], ...]]
    _cooldowns: OrderedDict[tuple[str, ...], tuple[float, float]]
    _last_cooldown_cleanup: float

    def _is_owner(self, event) -> bool:
        """由插件管理器实现主人身份判断。"""
        raise NotImplementedError

    def _allows_bot(self, allowed, self_id: str) -> bool:
        if allowed is None:
            return True
        matcher = getattr(self, '_bot_identity_matcher', None)
        return matcher(allowed, self_id) if matcher else self_id in allowed

    def _is_plugin_active(self, ctx: PluginContext, file_name: str) -> bool:
        plugin = self._plugins.get(ctx.name)
        if not plugin or plugin.ctx is not ctx or not plugin.enabled or ctx.name in self._disabled_plugins:
            return False
        return not file_name or f'{ctx.name}/{file_name}' not in self._disabled_plugins

    def _can_invoke(self, item, event) -> bool:
        # 等待前一个回调期间，热重载、子文件开关和账号绑定都可能变化。
        return self._is_plugin_active(item['_context'], item['_file']) and self._allows_bot(item.get('_allowed_bots'), str(event.self_id or ''))

    def _build_dispatch_index(self):
        """按优先级预先建立事件索引，避免逐事件遍历全部处理器。"""
        self._all_handlers = sorted(self._all_handlers, key=lambda h: -h['priority'])
        self._all_interceptors = sorted(self._all_interceptors, key=lambda i: -i['priority'])

        # 先记录有精确订阅的子类型，再按优先级分配处理器。避免每种子类型扫描全表。
        children: dict[str, set[str]] = defaultdict(set)
        for handler in self._all_handlers:
            for kind in handler['event_types'] or ():
                if kind.startswith(('notice.', 'request.')) and kind.count('.') == 2:
                    children[kind.rsplit('.', 1)[0]].add(kind)
        buckets: dict[str, list[dict]] = defaultdict(list)
        for handler in self._all_handlers:
            kinds = handler['event_types']
            if not kinds:
                buckets['message'].append(handler)
                continue
            for kind in kinds:
                buckets[kind].append(handler)
                for child in children.get(kind, ()):
                    if child not in kinds:
                        buckets[child].append(handler)
        self._event_handlers = {kind: tuple(items) for kind, items in buckets.items()}

    def _is_cooling_down(self, handler, event, *, key: _CooldownKey | None = None, pending: set[_CooldownKey] | None = None) -> bool:
        """匹配时只在本次事件内去重，执行前再检查并写入共享冷却。"""
        cooldown = float(handler.get('cooldown') or 0)
        if cooldown <= 0:
            return False
        if key is None:
            key = _cooldown_key(handler, event)
        now = time.monotonic()
        previous = self._cooldowns.get(key)
        if previous is not None and now - previous[0] < cooldown:
            return True
        if pending is not None:
            if key in pending:
                return True
            pending.add(key)
            return False
        if previous is not None:
            # 刷新已有记录不占新名额，不能挤掉其他会话仍有效的冷却。
            self._cooldowns.move_to_end(key)
            self._cooldowns[key] = (now, cooldown)
            return False
        if len(self._cooldowns) >= _MAX_COOLDOWN_ENTRIES and now - self._last_cooldown_cleanup >= 60:
            self._last_cooldown_cleanup = now
            expired = [item_key for item_key, (start, duration) in self._cooldowns.items() if now - start >= duration]
            for item_key in expired:
                del self._cooldowns[item_key]
        while len(self._cooldowns) >= _MAX_COOLDOWN_ENTRIES:
            self._cooldowns.popitem(last=False)
        self._cooldowns[key] = (now, cooldown)
        return False

    async def _is_handler_filtered(self, handler, event, cache) -> bool:
        """运行插件级事件过滤器，并按目标插件缓存本次事件的结果。"""
        target_plugin = handler.get('_plugin', '')
        if target_plugin in cache:
            return cache[target_plugin]
        blocked = False
        for item in self._all_handler_filters:
            if not self._can_invoke(item, event):
                continue
            try:
                with plugin_event_scope(item['_context'], event):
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
            if not self._can_invoke(ic, event):
                continue
            try:
                with plugin_event_scope(ic['_context'], event):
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
        index = self._event_handlers
        candidates = index.get(subtype) or index.get(kind)
        if not candidates:
            return False

        # 拦截器可改写匹配文本。静态兜底直接判断，仅动态条件需要创建协程。
        content = event.content
        self_id = str(event.self_id or '')
        filter_cache: dict[str, bool] = {}
        pending: set[_CooldownKey] = set()
        retry, fallbacks = [], []
        matched: list[_Match] = []
        for h in candidates:
            if index is not self._event_handlers and not self._is_plugin_active(h['_context'], h['_file']):
                continue
            if not self._allows_bot(h.get('_allowed_bots'), self_id):
                continue
            if h['group_only'] and not event.is_group or h['private_only'] and not event.is_private:
                continue
            if h['owner_only'] and not self._is_owner(event):
                continue
            # 为已有 notice.notify 正则保留原文，仅精确订阅者匹配 notice.notify.poke。
            text = content if message or content else (kind if kind in h['event_types'] else subtype)
            fallback = h.get('fallback', False)
            if callable(fallback):
                fallback = await _dynamic_fallback_enabled(h, event, fallback)
            if fallback:
                if not matched:
                    fallbacks.append((h, text))
                continue
            match = h['compiled'].search(text)
            if not match:
                if message and not matched:
                    retry.append(h)
                continue
            accepted = await self._accept_match(h, match, event, filter_cache, pending)
            if accepted:
                matched.append(accepted)
                if h.get('block'):
                    break

        if not matched and retry:
            alt = content[1:] if content.startswith('/') else '/' + content
            matched = await self._match_again(((h, alt) for h in retry), event, filter_cache, pending)
        if not matched and fallbacks:
            matched = await self._match_again(fallbacks, event, filter_cache, pending)
        if not matched:
            return False
        return await self._run_chain(matched, event)

    async def _accept_match(self, handler, match, event, cache, pending) -> _Match | None:
        if self._all_handler_filters and await self._is_handler_filtered(handler, event, cache):
            return None
        if not self._can_invoke(handler, event):
            return None
        # 同一条消息的处理器共享可编辑事件。前面的回调不应改变后续命中的冷却归属。
        key = _cooldown_key(handler, event) if handler.get('cooldown', 0) > 0 else None
        if key is not None and self._is_cooling_down(handler, event, key=key, pending=pending):
            return None
        return handler, match, key

    async def _match_again(self, candidates, event, cache, pending):
        matched = []
        for handler, text in candidates:
            match = handler['compiled'].search(text)
            if match and (accepted := await self._accept_match(handler, match, event, cache, pending)):
                matched.append(accepted)
                if handler.get('block'):
                    break
        return matched

    async def _run_chain(self, matched, event):
        """顺序执行命中的处理器链 (回复顺序与 priority 一致)"""
        invoked = False
        for h, match, key in matched:
            if not self._can_invoke(h, event) or (key is not None and self._is_cooling_down(h, event, key=key)):
                continue
            invoked = True
            await self._run_handler(h, event, match)
        return invoked

    async def _run_handler(self, h, event, match):
        """执行单个处理器 (带超时和异常捕获)"""
        plugin_name = h['name'] or h.get('_plugin', '')
        started = time.monotonic()
        timeout = _DEFAULT_HANDLER_TIMEOUT if h.get('timeout') is None else float(h['timeout'])
        try:
            fn = h['func']
            with plugin_event_scope(h['_context'], event):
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


async def _dynamic_fallback_enabled(handler, event, callback) -> bool:
    """每条事件只计算一次动态兜底开关。"""
    try:
        with plugin_event_scope(handler['_context'], event):
            return bool(await _await_with_budget(invoke_callback(callback, event), handler.get('timeout')))
    except TimeoutError:
        await report_error_async(PLUGIN, handler.get('_plugin', '?'), '兜底条件判定超时')
    except Exception as exc:
        await report_error_async(PLUGIN, handler.get('_plugin', '?'), exc)
    return True
