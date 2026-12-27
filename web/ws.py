"""WebSocket 管理 — 实时推送日志/系统状态"""

import asyncio
import contextlib
import json
import logging
import sys
import threading
from collections import deque
from contextvars import Context
from datetime import datetime

from aiohttp import WSMsgType, web

import web.auth as auth
from core.foundation.json_utils import JSON_THREAD_THRESHOLD, estimate_json_bytes, loads_async

log = logging.getLogger('ElainaQQ.web.ws')

_MAX_PENDING_BROADCASTS = 1024
_MAX_PENDING_BYTES = 16 * 1024 * 1024
_CLIENT_BACKLOG_BYTES = 8 * 1024 * 1024
_WRITE_TIMEOUT = 2
_FAIR_BATCH = 32


class _ClientQueue(asyncio.Queue[str | None]):
    """每个面板各有积压预算，过载时只保留最近状态。"""

    def __init__(self):
        super().__init__(maxsize=256)
        self._bytes = 0

    def put_nowait(self, item):
        size = sys.getsizeof(item)
        if size > _CLIENT_BACKLOG_BYTES:
            return
        while not self.empty() and (self.full() or self._bytes + size > _CLIENT_BACKLOG_BYTES):
            self.get_nowait()
            self.task_done()
        super().put_nowait(item)
        self._bytes += size

    def get_nowait(self):
        item = super().get_nowait()
        self._bytes -= sys.getsizeof(item)
        return item

    def clear(self):
        while not self.empty():
            self.get_nowait()
            self.task_done()


# ==================== 长连接广播器 ====================


class WSBroadcast:
    """WebSocket/SSE 广播管理 (封装模块级全局状态)"""

    def __init__(self):
        self._clients: set = set()
        self._sse_queues: set = set()
        self._senders: dict[web.WebSocketResponse, tuple[_ClientQueue, asyncio.Task]] = {}
        self._pending: deque[tuple[str, dict, int]] = deque()
        self._pending_bytes = 0
        self._drain_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending_lock = threading.Lock()

    def bind_loop(self) -> None:
        """在面板启动时记录接收工作线程日志的事件循环。"""
        self._loop = asyncio.get_running_loop()

    @property
    def clients(self):
        return self._clients

    @property
    def sse_queues(self):
        return self._sse_queues

    def has_clients(self) -> bool:
        return bool(self._clients or self._sse_queues)

    async def _send_ws(self, ws, queue: _ClientQueue):
        """同一连接只允许一个发送协程，写入超时只影响当前连接。"""
        try:
            while True:
                payload = await queue.get()
                try:
                    async with asyncio.timeout(_WRITE_TIMEOUT):
                        await ws.send_str(payload)
                finally:
                    queue.task_done()
                    del payload
        except Exception:
            self._clients.discard(ws)
            queue.clear()
            with contextlib.suppress(Exception):
                async with asyncio.timeout(1):
                    await ws.close(code=1001, message=b'Panel write failed')
        finally:
            if ws in self._senders and self._senders[ws][0] is queue:
                self._senders.pop(ws)
            queue.clear()

    def remove_client(self, ws):
        self._clients.discard(ws)
        sender = self._senders.pop(ws, None)
        if sender is not None:
            queue, task = sender
            queue.clear()
            task.cancel()

    async def _publish(self, msg_type: str, data: dict, size: int):
        if not self.has_clients():
            return
        body = {'type': msg_type, 'data': data}
        if size >= JSON_THREAD_THRESHOLD:
            payload = await asyncio.to_thread(json.dumps, body, ensure_ascii=False, default=str)
        else:
            payload = json.dumps(body, ensure_ascii=False, default=str)
        for ws in self._clients:
            if ws not in self._senders:
                queue = _ClientQueue()
                # 发送任务与连接同寿命，不保留触发首次广播的插件上下文。
                task = asyncio.create_task(self._send_ws(ws, queue), name='panel-ws-send', context=Context())
                self._senders[ws] = queue, task
            self._senders[ws][0].put_nowait(payload)
        for q in self._sse_queues:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # 兼容通过 sse_queues 注册的普通 asyncio.Queue。
                q.get_nowait()
                q.task_done()
                q.put_nowait(payload)

    async def broadcast(self, msg_type: str, data: dict):
        """直接调用时保留有时限的发送等待，后台推送不等待各连接写入。"""
        if self.has_clients():
            await self._publish(msg_type, data, estimate_json_bytes(data))
            if self._clients:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(_WRITE_TIMEOUT):
                        await asyncio.gather(*(self._senders[ws][0].join() for ws in self._clients))

    def schedule_broadcast(self, msg_type: str, data: dict):
        """使用有界单消费者队列调度广播，避免突发日志无限创建任务。"""
        if not self.has_clients():
            return
        size = estimate_json_bytes(data, limit=_MAX_PENDING_BYTES)
        if size > _MAX_PENDING_BYTES:
            return
        with self._pending_lock:
            loop = self._loop
            if loop is None:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return
            # 工作线程只在队列由空变为非空时唤醒消费者，避免突发日志占满回调队列。
            wake = not self._pending
            while len(self._pending) >= _MAX_PENDING_BROADCASTS or self._pending_bytes + size > _MAX_PENDING_BYTES:
                self._pending_bytes -= self._pending.popleft()[2]
            self._pending.append((msg_type, data, size))
            self._pending_bytes += size
            if wake:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._start_drain)

    def _start_drain(self):
        if self._pending and (self._drain_task is None or self._drain_task.done()):
            self._drain_task = asyncio.create_task(self._drain_broadcasts(), name='panel-broadcast', context=Context())

    async def _drain_broadcasts(self):
        """按入队顺序投递，连续处理小消息时也给各发送协程和机器人让出调度。"""
        count = 0
        try:
            while True:
                with self._pending_lock:
                    if not self._pending:
                        return
                    msg_type, data, size = self._pending.popleft()
                    self._pending_bytes -= size
                try:
                    await self._publish(msg_type, data, size)
                except Exception as error:
                    log.debug('面板广播失败: %s', error)
                count += 1
                if count % _FAIR_BATCH == 0:
                    await asyncio.sleep(0)
        finally:
            if self._drain_task is asyncio.current_task():
                self._drain_task = None

    def push_log(self, log_type: str, entry: dict):
        """实时推送日志到面板 (不缓存, 仅广播)"""
        if 'timestamp' not in entry:
            entry['timestamp'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        self.schedule_broadcast('new_log', {'log_type': log_type, **entry})

    def push_system_info(self, data: dict):
        """推送系统信息更新"""
        self.schedule_broadcast('system_info', data)

    def clear(self):
        """清理所有连接 (用于测试隔离)"""
        for ws in tuple(self._senders):
            self.remove_client(ws)
        self._clients.clear()
        self._sse_queues.clear()
        with self._pending_lock:
            self._loop = None
            self._pending.clear()
            self._pending_bytes = 0
        if self._drain_task and not self._drain_task.done():
            self._drain_task.cancel()
        self._drain_task = None

    async def shutdown(self):
        """唤醒等待中的 SSE 处理器并等待广播和 WebSocket 关闭。"""
        clients = tuple(self._clients)
        tasks = [task for _, task in self._senders.values()]
        if self._drain_task:
            tasks.append(self._drain_task)
        for queue in self._sse_queues:
            while not queue.empty():
                queue.get_nowait()
                queue.task_done()
            queue.put_nowait(None)
        self.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if clients:
            try:
                async with asyncio.timeout(1):
                    await asyncio.gather(*(ws.close(code=1001, message='服务关闭'.encode()) for ws in clients), return_exceptions=True)
            except TimeoutError:
                log.warning('等待面板 WebSocket 关闭超时')


# 模块级单例
_broadcast = WSBroadcast()


def get_broadcast() -> WSBroadcast:
    """获取广播管理器单例"""
    return _broadcast


def reset_broadcast():
    """重置广播管理器 (用于测试)"""
    global _broadcast
    _broadcast.clear()
    _broadcast = WSBroadcast()
    return _broadcast


# ==================== 模块级兼容函数 ====================


async def broadcast(msg_type: str, data: dict):
    """向所有连接的面板客户端广播消息 (WS + SSE)"""
    await _broadcast.broadcast(msg_type, data)


def push_log(log_type: str, entry: dict):
    """实时推送日志到面板"""
    _broadcast.push_log(log_type, entry)


def push_system_info(data: dict):
    """推送系统信息更新"""
    _broadcast.push_system_info(data)


# ==================== WebSocket 处理器 ====================


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    """面板 WebSocket 端点。"""
    if not auth.validate_token(request) or not auth.is_same_origin(request):
        return web.Response(status=401, text='未授权')  # type: ignore[return-value]  # 升级连接前的鉴权失败

    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    _broadcast.clients.add(ws)
    log.debug(f'面板 WebSocket 已连接（{len(_broadcast.clients)} 个客户端）')

    try:
        # 通知前端已连接, 初始数据由前端通过 API 获取
        await ws.send_json({'type': 'init', 'data': {}})

        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                with contextlib.suppress(json.JSONDecodeError, RecursionError):
                    await _handle_client_msg(ws, await loads_async(msg.data))
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
            del msg
    finally:
        _broadcast.remove_client(ws)
        log.debug(f'面板 WebSocket 已断开（{len(_broadcast.clients)} 个客户端）')

    return ws


async def _handle_client_msg(ws: web.WebSocketResponse, data: dict):
    """处理客户端发来的消息"""
    pass


# ==================== SSE 降级通道 ====================


async def handle_sse(request: web.Request) -> web.StreamResponse:
    """SSE 降级端点。"""
    if not auth.validate_token(request) or not auth.is_same_origin(request):
        return web.Response(status=401, text='未授权')

    resp = web.StreamResponse()
    resp.headers['Content-Type'] = 'text/event-stream'
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['X-Accel-Buffering'] = 'no'  # 禁止 Nginx 缓冲
    await resp.prepare(request)

    queue = _ClientQueue()
    _broadcast.sse_queues.add(queue)
    log.debug(f'SSE 客户端已连接 (WS:{len(_broadcast.clients)} SSE:{len(_broadcast.sse_queues)})')

    try:
        # 发送初始连接确认
        async with asyncio.timeout(_WRITE_TIMEOUT):
            await resp.write(b'data: {"type":"init","data":{}}\n\n')
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=25)
            except TimeoutError:
                async with asyncio.timeout(_WRITE_TIMEOUT):
                    await resp.write(b': keepalive\n\n')
                continue
            try:
                if payload is None:
                    break
                async with asyncio.timeout(_WRITE_TIMEOUT):
                    await resp.write(f'data: {payload}\n\n'.encode())
            finally:
                queue.task_done()
                del payload
    except asyncio.CancelledError:
        # 关闭时必须向上传播取消，不能吞掉，否则协程被取消后仍返回响应。
        raise
    except ConnectionError:
        pass
    except TimeoutError:
        resp.force_close()
        if request.transport is not None:
            request.transport.close()
    finally:
        _broadcast.sse_queues.discard(queue)
        log.debug(f'SSE 客户端已断开 (WS:{len(_broadcast.clients)} SSE:{len(_broadcast.sse_queues)})')

    return resp
