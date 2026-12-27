"""插件和模块共用的异步广播与管道。"""

import asyncio
import inspect
import time
from collections.abc import Callable
from dataclasses import dataclass

from core.foundation.logging import FRAMEWORK, get_logger

log = get_logger(FRAMEWORK, 'Hook')


@dataclass(slots=True)
class _Hook:
    name: str
    callback: Callable
    owner: str
    priority: int
    timeout: float
    scope: object | None
    invoke: Callable
    active: bool = True


class HookManager:
    """同优先级按注册顺序执行。按上下文实例卸载，显示名仅用于诊断。"""

    def __init__(self, default_timeout=30):
        self._hooks: dict[str, list[_Hook]] = {}
        self._sorted: dict[str, tuple[_Hook, ...]] = {}
        self._default_timeout = float(default_timeout)

    def prepare(self, hook_name, callback, *, owner='unknown', priority=100, timeout=None, scope=None):
        """先校验并绑定上下文，加载成功后再发布。"""
        if not isinstance(hook_name, str) or not hook_name:
            raise ValueError('钩子名称必须是非空字符串')
        if not inspect.iscoroutinefunction(callback):
            raise TypeError(f'钩子必须使用 async def 定义: {callback!r}')
        budget = self._default_timeout if timeout is None else float(timeout)
        invoke = scope._bind_hook(callback) if scope is not None else callback
        return _Hook(hook_name, callback, owner, int(priority), budget, scope, invoke)

    def publish(self, hook):
        self._hooks.setdefault(hook.name, []).append(hook)
        self._sorted.pop(hook.name, None)

    def register(self, hook_name, callback, *, owner='unknown', priority=100, timeout=None):
        self.publish(self.prepare(hook_name, callback, owner=owner, priority=priority, timeout=timeout))

    def unregister(self, hook_name, callback):
        self._remove(lambda h: h.name == hook_name and h.callback is callback)

    def unregister_owner(self, owner):
        self._remove(lambda h: h.owner == owner)

    def unregister_scope(self, scope):
        self._remove(lambda h: h.scope is scope)

    def _remove(self, matches):
        for name, entries in tuple(self._hooks.items()):
            kept = []
            for entry in entries:
                if matches(entry):
                    # 已有广播可能正在等待上一个回调。
                    entry.active = False
                else:
                    kept.append(entry)
            if len(kept) == len(entries):
                continue
            self._sorted.pop(name, None)
            if kept:
                self._hooks[name] = kept
            else:
                del self._hooks[name]

    def _get_sorted(self, name):
        if name not in self._hooks:
            return ()
        if name not in self._sorted:
            self._sorted[name] = tuple(sorted(self._hooks[name], key=lambda h: h.priority))
        return self._sorted[name]

    async def _invoke(self, hook, args, kwargs, default=None):
        started = time.monotonic()
        try:
            if hook.timeout <= 0:
                return await hook.invoke(*args, **kwargs)
            async with asyncio.timeout(hook.timeout):
                return await hook.invoke(*args, **kwargs)
        except TimeoutError:
            log.warning("[%s] 钩子 '%s' 超时(%.1fs)", hook.owner, hook.name, hook.timeout)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise
            log.warning("[%s] 钩子 '%s' 的子任务已取消", hook.owner, hook.name)
        except Exception as error:
            log.warning("[%s] 钩子 '%s' 执行失败: %s", hook.owner, hook.name, error)
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= 1:
                log.warning("[%s] 钩子 '%s' 执行 %.3f 秒", hook.owner, hook.name, elapsed)
        return default

    async def emit(self, hook_name, *args, **kwargs):
        for hook in self._get_sorted(hook_name):
            if hook.active:
                await self._invoke(hook, args, kwargs)

    async def pipeline(self, hook_name, data):
        for hook in self._get_sorted(hook_name):
            if data is None:
                break
            if hook.active:
                data = await self._invoke(hook, (data,), {}, default=data)
        return data

    def has(self, hook_name):
        return bool(self._hooks.get(hook_name))

    def list_hooks(self):
        return {name: [{'owner': h.owner, 'priority': h.priority, 'timeout': h.timeout} for h in self._get_sorted(name)] for name in self._hooks}

    def clear(self):
        self._remove(lambda _: True)


_instance = None


def bind_hook_manager(manager):
    global _instance
    _instance = manager


def get_hook_manager():
    global _instance
    if _instance is None:
        _instance = HookManager()
    return _instance
