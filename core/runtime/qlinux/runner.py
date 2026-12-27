"""QLinux 渠道 — Lagrange 多 bot runner 进程管理器。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import os
import platform
import re
import stat
import tarfile
import tempfile
import time
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import aiohttp

from core.foundation.archives import safe_extract_tar, safe_extractall
from core.foundation.json_utils import JSON_THREAD_THRESHOLD, estimate_json_bytes, loads_async
from core.foundation.tasks import finish_in_thread, invoke_callback
from core.protocols.onebot.contract import normalize_int, normalize_role
from core.protocols.onebot.event import normalize_event
from core.protocols.onebot.identity import (
    message_id as build_message_id,
)
from core.protocols.onebot.message import normalize_message
from core.runtime.qlinux.signing import SignGateway, SignService
from core.services.files import ensure_dir, threaded_resource

log = logging.getLogger('ElainaQQ.qlinux')

# ==================== 默认配置 ====================

RUNNER_VERSION = 'v1.1.0'
# GitHub Release 归档及其单个自包含可执行文件的 SHA-256。
_RUNNER_HASHES = {
    'windows': (
        'f6b387e45a0b6cdaeb3b31f62aa31cbef1b7ac3ca7eb03937050046f38c9fc86',
        '1022a35348aa9a2355fe30f8400107ac78196776e2cb2885ec22719a7c9e07fe',
    ),
    'linux': (
        '7a198f12888e468ef14404c112c5385209c4117607d61625e654befe5e3e3465',
        'f228bb120fd6816f4843ef2b119aa7c23f09583f8b51546b725209ff3ccefb3a',
    ),
}
# 发布仓库 (与框架更新同一镜像体系拉取)
RUNNER_REPO = 'ElainaCore/lagrange-runner'

# 镜像缓存为空时的兑底链 (与插件市场同源)
_FALLBACK_MIRRORS = [
    '',
    'https://ghproxy.cc/',
    'https://gh-proxy.com/',
    'https://gh.llkk.cc/',
    'https://gh.idayer.com/',
]

_MAX_RUNNER_ARCHIVE_SIZE = 256 * 1024 * 1024
# stdout 分块读取，StreamReader 只需为少量预读留空间。完整帧另行限长。
_RUNNER_READ_BUFFER = 256 * 1024
_MAX_RUNNER_FRAME_SIZE = 128 * 1024 * 1024


def _runner_asset() -> str:
    """根据当前系统返回 Releases 产物文件名。"""
    system = platform.system().lower()  # windows / linux / darwin
    if platform.machine().lower() not in {'amd64', 'x86_64', 'x64'}:
        raise RuntimeError(f'QLinux runner {RUNNER_VERSION} 仅发布了 Windows/Linux x64，当前架构为 {platform.machine()}')
    if system == 'windows':
        return f'lagrange-runner-{RUNNER_VERSION}-win-x64.zip'
    if system == 'linux':
        return f'lagrange-runner-{RUNNER_VERSION}-linux-x64.tar.gz'
    raise RuntimeError(f'QLinux 渠道不支持当前平台: {system}')


def _runner_base_url() -> str:
    return f'https://github.com/{RUNNER_REPO}/releases/download/{RUNNER_VERSION}/{_runner_asset()}'


# 兼容旧引用
_default_runner_url = _runner_base_url


def _runner_exe_name() -> str:
    """压缩包内统一叫 lagrange-runner (无扩展名 = Linux ELF; .exe = Windows)。"""
    return 'lagrange-runner.exe' if platform.system().lower() == 'windows' else 'lagrange-runner'


# ==================== Runner 下载器 ====================


class RunnerUnavailableError(RuntimeError):
    """本地协议端缺失或不可用，需由用户选择安装。"""


class RunnerDownloader:
    """从 GitHub Releases 下载 runner (镜像回退), 解压到 bin 目录。"""

    def __init__(self, bin_dir: Path, progress_cb: Callable[[int, int], Awaitable[None] | None] | None = None):
        self._bin_dir = bin_dir
        self._progress_cb = progress_cb
        self._lock = asyncio.Lock()
        self._verified: tuple[int, ...] | None = None

    @property
    def exe_path(self) -> Path:
        return self._bin_dir / _runner_exe_name()

    @property
    def version_path(self) -> Path:
        """返回成功解压后写入的 runner 版本标记路径。"""
        return self._bin_dir / '.runner-version'

    @staticmethod
    def _verify(path: Path, index: int) -> None:
        expected = _RUNNER_HASHES[platform.system().lower()][index]
        with path.open('rb') as src:
            digest = hashlib.file_digest(src, 'sha256').hexdigest()
        if digest != expected:
            raise ValueError('QLinux runner SHA-256 校验失败')

    def has_runner(self) -> bool:
        try:
            _runner_asset()
            if self.version_path.read_text(encoding='utf-8').strip() != RUNNER_VERSION:
                return False
            if not self.exe_path.is_file() or self.exe_path.is_symlink():
                return False
            info = self.exe_path.stat()
            key = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if key != self._verified:
                self._verify(self.exe_path, 1)
                self._verified = key
            return True
        except (OSError, UnicodeError, ValueError):
            return False

    def local_status(self) -> dict:
        """只读取本地安装状态。查询状态不会创建目录或访问网络。"""
        try:
            installed = self.has_runner()
        except RuntimeError as exc:
            return {'state': 'unsupported', 'installed': False, 'message': str(exc)}
        if installed:
            return {'state': 'ready', 'installed': True, 'message': '协议端已安装'}
        if not self.exe_path.is_file():
            return {'state': 'missing', 'installed': False, 'message': '请先在接入中心的 QLinux 协议端页面下载协议端'}
        try:
            version = self.version_path.read_text(encoding='utf-8').strip()
        except (OSError, UnicodeError):
            version = ''
        if version and version != RUNNER_VERSION:
            return {'state': 'outdated', 'installed': False, 'message': f'本地协议端版本不匹配，请手动下载 {RUNNER_VERSION}'}
        return {'state': 'invalid', 'installed': False, 'message': '本地协议端未通过校验，请手动重新下载'}

    def require_installed(self) -> Path:
        """启动流程只能使用本地校验通过的版本。"""
        status = self.local_status()
        if not status['installed']:
            raise RunnerUnavailableError(status['message'])
        self._make_executable()
        return self.exe_path

    async def ensure_runner(self) -> Path:
        """仅供用户主动安装时调用。普通启动使用 require_installed。"""
        async with self._lock:
            if not await asyncio.to_thread(self.has_runner):
                await self._download_and_extract()
            return await asyncio.to_thread(self.require_installed)

    async def _download_and_extract(self) -> None:
        url = _runner_base_url()
        await ensure_dir(self._bin_dir)
        last_err = None
        for prefix in _FALLBACK_MIRRORS:
            try:
                async with threaded_resource(tempfile.TemporaryDirectory, dir=self._bin_dir, prefix='.upgrade-') as tmp:
                    staging = Path(tmp)
                    archive = staging / _runner_asset()
                    await self._download(prefix + url, archive)
                    await finish_in_thread(self._install, archive, staging)
                    self._verified = None
                log.info('QLinux runner %s 已安装', RUNNER_VERSION)
                return
            except (TimeoutError, aiohttp.ClientError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
                log.warning('QLinux runner 下载或校验失败 (%s): %s', prefix or 'GitHub', type(exc).__name__)
                last_err = exc
        raise RuntimeError(f'QLinux runner 所有下载源均失败，最后错误为 {type(last_err).__name__}') from last_err

    def _install(self, archive: Path, staging: Path) -> None:
        # 下载、校验和解压全部通过后才替换，不提前删除可用版本。
        self._prepare(archive, staging)
        marker = staging / '.runner-version'
        marker.write_text(RUNNER_VERSION, encoding='utf-8')
        (staging / _runner_exe_name()).replace(self.exe_path)
        marker.replace(self.version_path)

    def _prepare(self, archive: Path, staging: Path) -> None:
        self._verify(archive, 0)
        if archive.suffix == '.zip':
            with zipfile.ZipFile(archive) as zf:
                safe_extractall(zf, str(staging), max_size=_MAX_RUNNER_ARCHIVE_SIZE)
        else:
            with tarfile.open(archive) as tf:
                safe_extract_tar(tf, str(staging), max_size=_MAX_RUNNER_ARCHIVE_SIZE)
        exe = staging / _runner_exe_name()
        self._verify(exe, 1)
        if os.name != 'nt':
            exe.chmod(exe.stat().st_mode | stat.S_IXUSR)

    async def _download(self, url: str, dest: Path) -> None:
        timeout = aiohttp.ClientTimeout(total=300, sock_connect=12, sock_read=60)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session, session.get(url) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get('Content-Length') or 0)
            if total > _MAX_RUNNER_ARCHIVE_SIZE:
                raise ValueError('QLinux runner 压缩包超过大小限制')
            done = 0
            if self._progress_cb:
                await invoke_callback(self._progress_cb, 0, total)
            async with threaded_resource(dest.open, 'wb') as f:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    if done + len(chunk) > _MAX_RUNNER_ARCHIVE_SIZE:
                        raise ValueError('QLinux runner 压缩包超过大小限制')
                    await finish_in_thread(f.write, chunk)
                    done += len(chunk)
                    if self._progress_cb:
                        await invoke_callback(self._progress_cb, done, total)

    def _make_executable(self) -> None:
        if os.name != 'nt' and not os.access(self.exe_path, os.X_OK):
            self.exe_path.chmod(self.exe_path.stat().st_mode | stat.S_IEXEC)


# ==================== Runner 子进程 (JSON-RPC over stdio) ====================


async def _runner_frames(stdout: asyncio.StreamReader) -> AsyncIterator[bytes | bytearray]:
    """按换行分帧。跨块超限时丢弃到下一换行，保留同一块中的其它完整帧。"""
    buffer = bytearray()
    skipping = False
    dropped = 0
    while chunk := await stdout.read(64 * 1024):
        start = 0
        while start < len(chunk):
            end = chunk.find(b'\n', start)
            complete = end >= 0
            if not complete:
                end = len(chunk)
            if skipping or len(buffer) + end - start > _MAX_RUNNER_FRAME_SIZE:
                dropped += len(buffer) + end - start
                buffer.clear()
                skipping = not complete
            elif complete:
                if buffer:
                    buffer.extend(chunk[start:end])
                    # json.loads 可直接读取 bytearray，避免大帧再复制一次。
                    yield buffer
                    buffer = bytearray()
                elif end > start:
                    yield chunk[start:end]
            else:
                buffer.extend(chunk[start:])
            start = end + 1
    if buffer and not buffer.isspace():
        log.warning('QLinux runner stdout 在 EOF 前收到未完整帧 (%d bytes)', len(buffer))
    if dropped:
        log.warning('QLinux runner 丢弃超限 stdout 数据: %d bytes', dropped)


def _encode_rpc(request: dict) -> bytes:
    return (json.dumps(request, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')


async def _discard_stdout(stream: asyncio.StreamReader) -> None:
    """读取任务已取消时继续排空管道，避免子进程退出后 wait 仍等待管道关闭。"""
    while await stream.read(64 * 1024):
        pass


class RunnerRPC:
    """单例 runner 子进程: 承载全部 bot 实例。"""

    def __init__(self, exe_path: Path, data_root: Path, sign_server: str,
                 event_handler: Callable[[dict], Awaitable[None] | None],
                 on_exit: Callable[[RunnerRPC], object] | None = None):
        self._exe_path = exe_path
        self._data_root = data_root
        self._sign_server = sign_server
        self._gateway: SignGateway | None = None
        self._event_handler = event_handler  # 事件回调 (由 RunnerManager 提供)
        self._on_exit = on_exit
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._exit_callbacks: set[asyncio.Future] = set()
        self._id_counter = 0
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._sign_failure: tuple[float, str] | None = None
        self._alive = False
        self._stopping = False
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    @property
    def sign_server(self) -> str:
        return self._sign_server

    def sign_traffic(self) -> dict:
        return self._gateway.status() if self._gateway else {}

    @property
    def alive(self) -> bool:
        return self._alive and self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        # 创建进程后还要等待 ping，其他调用者也必须等到就绪检查完成。
        async with self._lock:
            if self.alive:
                return
            self._stopping = False
            env = dict(os.environ)
            env.pop('ELAINAQQ_SIGN_SERVER', None)
            env['RUNNER_DATA_ROOT'] = str(self._data_root)
            env.setdefault('DOTNET_TieredPGO', '1')
            # 本机回环请求不经系统代理。保留其他请求原有的代理排除项。
            no_proxy = env.get('no_proxy') or env.get('NO_PROXY') or ''
            env['NO_PROXY'] = env['no_proxy'] = ','.join(filter(None, (no_proxy, '127.0.0.1')))
            log.info('启动 QLinux runner %s: %s', RUNNER_VERSION, self._exe_path)
            self._gateway = SignGateway(SignService.parse(self._sign_server))
            try:
                env['SIGN_SERVER_URL'] = await self._gateway.start()
                self._proc = await asyncio.create_subprocess_exec(
                    str(self._exe_path),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    limit=_RUNNER_READ_BUFFER,
                )
                self._alive = True
                self._sign_failure = None
                if self._proc.stderr:
                    self._stderr_task = asyncio.create_task(self._read_stderr(self._proc.stderr), name='qlinux-runner-stderr')
                self._reader_task = asyncio.create_task(self._read_loop(), name='qlinux-runner-reader')
                if await asyncio.wait_for(self.call('ping'), timeout=15) != 'pong':
                    raise RuntimeError('QLinux runner 未返回预期的 pong')
            except BaseException:
                await self.stop()
                raise

    @property
    def recent_sign_error(self) -> str:
        if self._sign_failure and time.monotonic() - self._sign_failure[0] < 300:
            return self._sign_failure[1]
        return ''

    async def _read_stderr(self, stream: asyncio.StreamReader) -> None:
        # 外部服务错误正文和 .NET 异常可能包含敏感参数。只解析固定前缀和状态码。
        prefix = b''
        while chunk := await stream.read(8192):
            parts = chunk.split(b'\n')
            for line in parts[:-1]:
                prefix += line[:512]
                if prefix.startswith(b'[sign] '):
                    match = re.search(rb' -> HTTP (\d{3})\b', prefix)
                    reason = 'HTTP ' + match[1].decode('ascii') if match else '请求异常'
                    message = f'近 5 分钟内有签名请求失败（{reason}）'
                    if self.recent_sign_error != message:
                        log.warning('%s', message)
                    self._sign_failure = (time.monotonic(), message)
                elif prefix.startswith(b'[keystore]'):
                    log.warning('QLinux 本地凭据无效，协议端正在重新初始化')
                prefix = b''
            prefix = (prefix + parts[-1])[:512]

    async def stop(self) -> None:
        self._stopping = True
        self._alive = False
        try:
            await self._stop_process()
        finally:
            if self._gateway:
                await self._gateway.stop()
                self._gateway = None

    async def _stop_process(self) -> None:
        reader_task = self._reader_task
        self._reader_task = None
        if reader_task:
            reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)
        # 所有挂起请求立即失败
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError('runner 已停止'))
        self._pending.clear()
        proc = self._proc
        drain = asyncio.create_task(_discard_stdout(proc.stdout)) if proc and proc.stdout else None
        try:
            if proc and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except (TimeoutError, asyncio.CancelledError) as error:
                    if proc.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                        await proc.wait()
                    if isinstance(error, asyncio.CancelledError):
                        raise
            if drain:
                await drain
        finally:
            readers = [task for task in (drain, self._stderr_task) if task is not None]
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            self._stderr_task = None
            self._proc = None

    async def call(self, method: str, params: dict | None = None, timeout: float = 60) -> Any:
        """发起 RPC 请求并等待响应。"""
        if not self.alive:
            raise RuntimeError('runner 未运行')
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError('runner 标准输入不可用')
        self._id_counter += 1
        rid = f'q{self._id_counter}'
        writer = proc.stdin
        fut = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout):
                # 仅串行化编码和写入。管道背压时避免所有并发调用都先写入大块数据。
                async with self._write_lock:
                    if self._proc is not proc or not self.alive:
                        raise RuntimeError('runner 已停止')
                    request = {'id': rid, 'method': method, 'params': params or {}}
                    if estimate_json_bytes(request, limit=JSON_THREAD_THRESHOLD) > JSON_THREAD_THRESHOLD:
                        payload = await asyncio.to_thread(_encode_rpc, request)
                        if self._proc is not proc or not self.alive:
                            raise RuntimeError('runner 已停止')
                    else:
                        payload = _encode_rpc(request)
                    self._pending[rid] = fut
                    writer.write(payload)
                    del payload
                    await writer.drain()
                return await fut
        finally:
            self._pending.pop(rid, None)
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled():
                # 写入失败与进程退出可能同时发生。
                fut.exception()

    def _exit_callback_done(self, future: asyncio.Future) -> None:
        self._exit_callbacks.discard(future)
        if not future.cancelled() and (error := future.exception()) is not None:
            log.error('QLinux runner 退出恢复回调失败', exc_info=error)

    async def _dispatch_frame(self, raw: bytes | bytearray) -> None:
        try:
            data = await loads_async(raw)
        except (ValueError, RecursionError):
            log.warning('QLinux runner 输出非 JSON，已忽略该行')
            return
        if not isinstance(data, dict):
            return
        if 'event' in data:
            try:
                await invoke_callback(self._event_handler, data)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
                log.warning('QLinux 事件回调的子任务已取消，继续读取后续消息')
            except Exception:
                log.exception('QLinux 事件处理异常')
        elif 'id' in data:
            fut = self._pending.pop(str(data['id']), None)
            if fut and not fut.done():
                if 'error' in data:
                    fut.set_exception(RuntimeError(data['error']))
                else:
                    fut.set_result(data.get('result'))

    async def _read_loop(self) -> None:
        if self._proc is None or self._proc.stdout is None:
            raise RuntimeError('runner 标准输出不可用')
        frames = 0
        try:
            async for raw in _runner_frames(self._proc.stdout):
                if frames == 64:
                    # 管道已有积压时，read() 和事件入队都可能立即返回。
                    await asyncio.sleep(0)
                    frames = 0
                frames += 1
                await self._dispatch_frame(raw)
                # 等待下一帧可能耗时很长，不保留上个响应的缓冲区和 Future。
                del raw
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception('QLinux runner 读取循环异常')
        finally:
            self._alive = False
            code = self._proc.returncode if self._proc else None
            if not self._stopping:
                log.warning('QLinux runner stdout 读取循环结束 (process_code=%s)', code)
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError('runner 进程意外退出'))
            self._pending.clear()
            if not self._stopping and self._on_exit:
                try:
                    callback_result = self._on_exit(self)
                    if inspect.isawaitable(callback_result):
                        future = asyncio.ensure_future(callback_result)
                        self._exit_callbacks.add(future)
                        future.add_done_callback(self._exit_callback_done)
                except Exception:  # noqa: BLE001
                    log.exception('QLinux runner 退出恢复回调失败')


# ==================== 事件 → OneBot v11 映射 ====================


def _msg_time() -> int:
    return int(time.time())


def _entities_to_ob(data: dict) -> list[dict]:
    """runner 消息实体 (entities) → OneBot v11 消息段。"""
    out: list[dict] = []
    entities = data.get('entities', [])
    if not isinstance(entities, list):
        return out
    for seg in entities:
        if not isinstance(seg, dict):
            continue
        t = seg.get('type')
        if t == 'text':
            out.append({'type': 'text', 'data': {'text': seg.get('text', '')}})
        elif t == 'mention':
            qq = str(seg.get('uin', ''))
            out.append({'type': 'at', 'data': {'qq': 'all' if qq == '0' else qq}})
        elif t == 'image':
            out.append({'type': 'image', 'data': {
                'file': seg.get('url') or seg.get('file_id', ''),
                'url': seg.get('url', ''),
                'file_size': seg.get('size', 0),
            }})
        elif t == 'record':
            out.append({'type': 'record', 'data': {'file': seg.get('url') or seg.get('file_id', '')}})
        elif t == 'json':
            out.append({'type': 'json', 'data': {'data': seg.get('data', '')}})
        elif t == 'reply':
            out.append({'type': 'reply', 'data': {'id': str(seg.get('seq', ''))}})
        else:
            # 新版 Lagrange 实体（file/video/markdown/forward 等）不应在
            segment_data = (
                dict(seg['data'])
                if isinstance(seg.get('data'), dict)
                else {key: value for key, value in seg.items() if key != 'type'}
            )
            out.append({'type': str(t or 'unknown'), 'data': segment_data})
    return out


def _normalize_onebot_payload(payload: dict, fallback_uin: str, bot_id: str) -> dict:
    """保持 runner 转发事件与原生事件一致。"""
    normalized = normalize_event(payload, str(fallback_uin or bot_id))
    return normalized or payload


def runner_event_to_onebot(event: dict) -> dict | None:
    """runner 事件 → OneBot v11 事件 payload (进入 app.ingest_event 的形状)。"""
    etype = str(event.get('event') or '').lower()
    bot_id = str(event.get('bot_id', ''))

    # 新版 runner 可以直接转发已经规范化的 OneBot 事件；保留这条
    if etype in {'onebot', 'onebot.event'}:
        payload = event.get('payload') or event.get('data')
        if not isinstance(payload, dict):
            return None
        return _normalize_onebot_payload(
            payload, str(event.get('uin') or bot_id), bot_id)

    # runner 可以直接发送 notice/request/meta_event，也可以使用
    direct_data = event.get('data')
    direct_payload = event.get('payload')
    candidate = direct_payload if isinstance(direct_payload, dict) else direct_data
    if isinstance(candidate, dict) and candidate.get('post_type'):
        return _normalize_onebot_payload(
            candidate, str(event.get('uin') or bot_id), bot_id)

    if etype == 'message' or etype.startswith('message.') or etype.endswith('.message'):
        d = event.get('data', {})
        if not isinstance(d, dict):
            return None
        # 允许 runner 直接携带 OneBot message 数组，避免消息实体扩展
        if isinstance(d.get('message'), list) and d.get('post_type'):
            return _normalize_onebot_payload(
                d, str(event.get('uin') or bot_id), bot_id)
        uin = str(event.get('uin') or d.get('self_uin') or bot_id)
        contact = d.get('contact')
        if not isinstance(contact, dict):
            contact = {}
        group_id = normalize_int(contact.get('group_uin'))
        is_group = group_id > 0
        sequence_value = next((d.get(key) for key in (
            'sequence', 'message_seq', 'messageSeq', 'msg_seq', 'msgSeq',
            'real_seq', 'realSeq', 'seq',
        ) if d.get(key) not in (None, '', 0, '0')), 0)
        sequence = normalize_int(sequence_value)
        sender_uin = normalize_int(contact.get('uin'))
        peer_uin = group_id if is_group else sender_uin
        nt_seq = normalize_int(d.get('nt_msg_seq'))
        # 无真实序号时不能用 0 合成相同的 ID，否则连续的不同消息会被去重。
        message_id = normalize_int(d.get('message_id') or d.get('messageId'))
        if not message_id and (sequence or (not is_group and nt_seq > 0)):
            message_id = build_message_id(
                sequence,
                group_id=group_id if is_group else None,
                peer_id=peer_uin,
                self_id=normalize_int(uin),
                nt_msg_seq=nt_seq,
            )
        role = normalize_role(contact.get('permission')) if is_group else 'member'
        segments = normalize_message(_entities_to_ob(d))
        payload = {
            'time': normalize_int(d.get('time')) or _msg_time(),
            'self_id': uin,
            'post_type': 'message',
            'message_type': 'group' if is_group else 'private',
            'sub_type': 'normal',
            'message_id': message_id,
            'message_seq': sequence,
            'real_seq': sequence,
            'user_id': sender_uin,
            'group_name': contact.get('group_name', '') if is_group else '',
            'message': segments,
            'raw_message': ''.join(
                s['data'].get('text', '') if s['type'] == 'text' else f"[{s['type']}]"
                for s in segments),
            'font': 0,
            'sender': {
                'user_id': sender_uin,
                'nickname': contact.get('nickname', ''),
                'card': contact.get('card', '') if is_group else '',
                'role': role,
                'permission': role,
                'title': contact.get('special_title', '') if is_group else '',
                'level': normalize_int(contact.get('group_level')) if is_group else 0,
            },
        }
        if is_group:
            payload['group_id'] = group_id
        return payload

    # 兼容大类及带子类型的事件，例如 notice.notify.poke。
    kind, _, suffix = etype.partition('.')
    if kind in {'notice', 'request', 'meta', 'meta_event'}:
        post_type = 'meta_event' if kind == 'meta' else kind
        field = f'{post_type}_type'
        detail, _, subtype = suffix.partition('.')
        data = dict(direct_data) if isinstance(direct_data, dict) else {}
        data['post_type'] = post_type
        data[field] = data.get(field) or detail or {'notice': 'notify', 'request': 'unknown', 'meta_event': 'lifecycle'}[post_type]
        if subtype:
            data.setdefault('sub_type', subtype)
        return _normalize_onebot_payload(data, str(event.get('uin') or bot_id), bot_id)

    if etype == 'bot.online':
        return {
            'time': _msg_time(), 'self_id': str(event.get('uin') or bot_id),
            'post_type': 'meta_event', 'meta_event_type': 'lifecycle',
            'sub_type': 'connect',
        }
    if etype == 'bot.offline':
        return {
            'time': _msg_time(), 'self_id': str(event.get('uin') or bot_id),
            'post_type': 'notice', 'notice_type': 'bot_offline',
            'reason': event.get('reason', ''), 'tips': event.get('tips'),
        }
    # qr.code / qr.state / login.* / keystore.refreshed 是登录流程事件,
    return None
