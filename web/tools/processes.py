"""QQ process discovery and explicitly requested native runtime operations."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
from aiohttp import web

from core.runtime.embedded.injector import NativeInjectionError, NativeInjectorUnavailable
from core.runtime.qq.catalog import QQ_VERSIONS
from core.runtime.qq.distribution import QQManager
from web.protocol import error, ok
from web.tools import _common

if TYPE_CHECKING:
    from core.runtime.application import Application

_app: Application | None = None
_QQ_PROCESS_NAMES = frozenset({'qq', 'qq.exe', 'linuxqq'})
_QQ_PIPE_PATTERN = re.compile(r'^mojo\.(\d+)\.control$', re.IGNORECASE)


def set_context(app_instance) -> None:
    global _app
    _app = app_instance


def _runtime_status(bot: dict[str, Any]) -> str:
    status = str(bot.get('status') or '')
    if status == 'online':
        return 'online'
    if status in {'logging_in', 'authorizing', 'waiting_qr'}:
        return 'connecting'
    if status == 'error':
        return 'error'
    if bot.get('pid'):
        return 'loaded'
    return 'available'


def _managed_records(bots) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    records: list[dict[str, Any]] = []
    by_pid: dict[int, dict[str, Any]] = {}
    for bot in bots:
        pid = int(bot.get('pid') or 0) or None
        record = {
            'id': f"managed:{bot['bot_id']}",
            'pid': pid,
            'name': bot.get('name') or bot.get('qq') or bot['bot_id'],
            'process_name': 'QQ.exe' if os.name == 'nt' else 'qq',
            'path': bot.get('qq_path') or '',
            'managed': True,
            'injected': bool(pid),
            'can_load': False,
            'can_unload': bool(pid),
            'can_attach': False,
            'hooked': False,
            'can_inject': False,
            'attach_mode': 'managed',
            'bot_id': bot['bot_id'],
            'uin': bot.get('qq') or '',
            'status': _runtime_status(bot),
            'error': bot.get('error') or '',
            'bridge_port': bot.get('bridge_port'),
            'qq_version': bot.get('qq_version') or '',
            'qq_version_key': bot.get('qq_version_key') or '',
            'qrcode': bot.get('qrcode') or '',
            'qrcode_url': bot.get('qrcode_url') or '',
            'memory_rss_mb': bot.get('memory_rss_mb') or 0,
            'memory_processes': bot.get('memory_processes') or 0,
        }
        records.append(record)
        if pid:
            by_pid[pid] = record
    return records, by_pid


def _is_main_qq_process(process: psutil.Process) -> bool:
    """仅依据公开进程信息识别顶层 QQ 进程。"""
    try:
        if process.name().lower() not in _QQ_PROCESS_NAMES:
            return False
    except (psutil.Error, OSError):
        return False
    try:
        parent = process.parent()
        return parent is None or parent.name().lower() not in _QQ_PROCESS_NAMES
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        # 进程可见且名称为 QQ，无法访问或已退出时仍视为主进程。
        return True


def _loaded_pipe_pids() -> frozenset[int]:
    """读取 SnowLuma 兼容管道名称，不加载 Node 插件。"""
    if os.name != 'nt':
        return frozenset()
    try:
        names = os.listdir('\\\\.\\pipe\\')
    except OSError:
        return frozenset()
    return frozenset(int(match.group(1)) for name in names if (match := _QQ_PIPE_PATTERN.fullmatch(name)))


def _desktop_version(executable: Path) -> tuple[str, str]:
    if executable.name.lower() != 'qq.exe':
        return '', ''
    version = QQManager.client_version(executable, 'windows')
    if not re.fullmatch(r'[0-9.]+-[0-9]+', version):
        return '', ''
    if any(info.get('desktop_only') and info['version'] == version for info in QQ_VERSIONS.values()):
        return version, f'QQ {version} 仅支持桌面运行，当前框架未验证该版本的进程接入'
    return version, ''


def _external_qq_processes(managed_by_pid: dict[int, dict[str, Any]], injector) -> list[dict[str, Any]]:
    """使用 psutil 查找 QQ，不启动原生辅助程序。"""
    external: list[dict[str, Any]] = []
    owned_pids = injector.owned_pids if injector is not None else frozenset()
    loaded_pids = _loaded_pipe_pids() | owned_pids
    availability_error = injector.availability_error() if injector is not None else 'QQ 连接不可用'
    for process in psutil.process_iter(['pid', 'name', 'exe']):
        try:
            name = str(process.info.get('name') or '')
            if name.lower() not in _QQ_PROCESS_NAMES or not _is_main_qq_process(process):
                continue
            pid = int(process.info['pid'])
            if pid in managed_by_pid:
                managed_by_pid[pid]['path'] = str(process.info.get('exe') or '')
                continue
            injected = pid in loaded_pids
            owned = pid in owned_pids
            hook = getattr(_app, 'hook_bridge', None)
            bridge = hook(pid) if callable(hook) else None
            hooked = bool(bridge and bridge.status.control_open and bridge.status.recv_open)
            online = bool(bridge is not None and hooked and bridge.status.logged_in and bridge.status.uin)
            version, unsupported = _desktop_version(Path(process.info.get('exe') or ''))
            process_error = '' if injected else (unsupported or availability_error)
            if injected and not hooked:
                process_error = 'QQ 运行组件已注入，尚未连接到框架'
            external.append(
                {
                    'id': f'external:{pid}',
                    'pid': pid,
                    'name': name,
                    'process_name': name,
                    'path': str(process.info.get('exe') or ''),
                    'managed': False,
                    'injected': injected,
                    'hooked': hooked,
                    'can_load': not injected and not process_error,
                    'can_inject': not injected and not process_error,
                    'can_unload': owned,
                    'can_attach': injected and not hooked,
                    'attach_mode': 'native',
                    'bot_id': '',
                    'uin': bridge.status.uin if bridge else '',
                    'status': 'online' if online else 'logging_in' if hooked else 'loaded' if injected else 'detected',
                    'error': process_error,
                    'bridge_port': None,
                    'qq_version': version,
                    'qq_version_key': '',
                    'qrcode': '',
                    'qrcode_url': '',
                    'memory_rss_mb': round(process.memory_info().rss / 1024 / 1024, 1),
                    'memory_processes': 1,
                }
            )
        except (psutil.Error, OSError, TypeError, ValueError):
            continue
    return external


async def handle_get_processes(request: web.Request) -> web.Response:
    prune = getattr(_app, 'prune_hook_bridges', None)
    if callable(prune):
        await prune()
    manager = getattr(_app, 'embedded_qq', None)
    injector = getattr(_app, 'process_injector', None)
    managed, managed_by_pid = _managed_records(await _common.embedded_bots(manager))
    external = await asyncio.to_thread(_external_qq_processes, managed_by_pid, injector)
    records = [*managed, *external]
    records.sort(key=lambda item: (item.get('pid') is None, item.get('pid') or 0, item['name']))
    return ok(
        processes=records,
        detected_count=len(records),
        managed_count=len(managed),
        loadable_count=sum(1 for item in records if item['can_load']),
        online_count=sum(1 for item in records if item['status'] == 'online'),
        discovery='python-psutil+named-pipes',
        injector_started=bool(injector and injector.started),
    )


def _requested_external_qq(pid_text: str) -> tuple[int, psutil.Process, Path]:
    try:
        pid = int(pid_text)
        if pid <= 0:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError('PID 无效') from exc
    try:
        process = psutil.Process(pid)
        name = process.name().lower()
        executable = Path(process.exe()).resolve()
    except (psutil.Error, OSError) as exc:
        raise ValueError('QQ 进程不存在或无法访问') from exc
    if name not in _QQ_PROCESS_NAMES or executable.name.lower() not in _QQ_PROCESS_NAMES or not _is_main_qq_process(process):
        raise ValueError('目标不是受支持的 QQ 主进程')
    return pid, process, executable


def _injection_error_response(exc: Exception) -> web.Response:
    if isinstance(exc, NativeInjectorUnavailable):
        return error(str(exc), status=503, code=exc.code)
    if isinstance(exc, NativeInjectionError):
        status = 409 if exc.code in {'TARGET_NOT_QQ', 'HANDLE_NOT_OWNED'} else 502
        messages = {
            'TARGET_NOT_QQ': '目标不是受支持的 QQ 主进程',
            'HANDLE_NOT_OWNED': '当前 QQ 连接不属于本框架',
            'TARGET_NOT_X64': '当前 QQ 版本暂不支持',
            'ELEVATION_REQUIRED': '请以管理员身份重启框架后再操作',
            'QUERY_FAILED': '无法读取 QQ 进程信息',
            'OPEN_FAILED': '无法连接 QQ 进程，请检查权限',
            'ALLOC_FAILED': 'QQ 连接失败，请稍后重试',
            'WRITE_FAILED': 'QQ 连接失败，请稍后重试',
            'LOAD_FAILED': 'QQ 连接失败，请稍后重试',
            'LOAD_TIMEOUT': 'QQ 连接超时，请稍后重试',
            'UNLOAD_FAILED': 'QQ 连接移除失败，请稍后重试',
        }
        return error(messages.get(exc.code, 'QQ 连接失败，请稍后重试'),
                     status=status, code=exc.code)
    if isinstance(exc, ValueError):
        return error(str(exc), status=400)
    return error('QQ 连接失败，请稍后重试', status=500)


async def handle_load_process(request: web.Request) -> web.Response:
    """向 QQ 注入原生运行时，不创建 Hook 桥。"""
    try:
        pid, _, executable = _requested_external_qq(request.match_info.get('pid', ''))
        _, unsupported = _desktop_version(executable)
        if unsupported:
            return error(unsupported, status=409, code='DESKTOP_ONLY')
        injector = getattr(_app, 'process_injector', None)
        if injector is None:
            raise NativeInjectorUnavailable('QQ 连接不可用', 'UNAVAILABLE')
        result = await injector.load(pid)
        return ok(message='QQ 运行组件已注入', pid=pid,
                  executable=str(executable), result=result)
    except Exception as exc:
        return _injection_error_response(exc)


async def handle_unload_process(request: web.Request) -> web.Response:
    try:
        pid, _, executable = _requested_external_qq(request.match_info.get('pid', ''))
        injector = getattr(_app, 'process_injector', None)
        if injector is None:
            raise NativeInjectorUnavailable('QQ 连接不可用', 'UNAVAILABLE')
        result = await injector.unload(pid)
        return ok(message='运行组件已移除', pid=pid, executable=str(executable), result=result)
    except Exception as exc:
        return _injection_error_response(exc)


async def handle_refresh_process(request: web.Request) -> web.Response:
    try:
        pid, _, executable = _requested_external_qq(request.match_info.get('pid', ''))
        _, unsupported = _desktop_version(executable)
        if unsupported:
            return error(unsupported, status=409, code='DESKTOP_ONLY')
        injector = getattr(_app, 'process_injector', None)
        if injector is None:
            raise NativeInjectorUnavailable('QQ 连接不可用', 'UNAVAILABLE')
        result = await injector.refresh(pid)
        return ok(message='QQ 运行时已重新加载', pid=pid, executable=str(executable), result=result)
    except Exception as exc:
        return _injection_error_response(exc)


async def handle_inject_process(request: web.Request) -> web.Response:
    """向运行中的 QQ 注入并建立消息桥。"""
    try:
        pid, _, executable = _requested_external_qq(request.match_info.get('pid', ''))
        _, unsupported = _desktop_version(executable)
        if unsupported:
            return error(unsupported, status=409, code='DESKTOP_ONLY')
        app = _app
        injector = getattr(app, 'process_injector', None)
        if app is None or injector is None:
            raise NativeInjectorUnavailable('QQ 连接不可用', 'UNAVAILABLE')
        result = await injector.load(pid)
        if app is not _app:
            return error('框架已关闭或重启', status=503)
        attach = await app.attach_hook_bridge(pid)
        if not attach.get('attached'):
            return error('QQ 连接失败，请稍后重试', status=502, pid=pid,
                         executable=str(executable), result=result)
        return ok(message='QQ 已注入并连接', pid=pid, executable=str(executable),
                  result={**result, 'hook': attach})
    except Exception as exc:
        return _injection_error_response(exc)


async def handle_attach_process(request: web.Request) -> web.Response:
    """兼容旧版的进程注入别名。"""
    return await handle_inject_process(request)


async def handle_detach_process(request: web.Request) -> web.Response:
    """断开 QQ 进程连接。"""
    try:
        pid, _, executable = _requested_external_qq(request.match_info.get('pid', ''))
        app = _app
        if app is None:
            return error('框架已关闭或重启', status=503)
        result = await app.detach_hook_bridge(pid)
        if result.get('error'):
            return error(result['error'], status=404, pid=pid)
        return ok(message='QQ 连接已断开', pid=pid, executable=str(executable), result=result)
    except Exception as exc:
        return _injection_error_response(exc)


async def handle_hook_status(request: web.Request) -> web.Response:
    try:
        return ok(bridges=getattr(_app, 'hook_bridges', lambda: [])())
    except Exception as exc:
        return _injection_error_response(exc)
