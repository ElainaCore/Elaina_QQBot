"""QQ 版本管理 Web API"""

import asyncio
import time
from pathlib import Path

from aiohttp import web

from core.foundation.config import cfg
from core.runtime.qq.distribution import QQ_VERSIONS, QQDownloadError, get_qq_manager
from web.protocol import json_body

_app = None
_jobs: dict[str, dict] = {}
_stopping = False


def _qq_error_response(exc: Exception):
    if isinstance(exc, QQDownloadError):
        return web.json_response(
            {
                'success': False,
                'error': 'QQ 安装包下载失败，请稍后重试',
            },
            status=502,
        )
    if isinstance(exc, ValueError):
        return web.json_response({'success': False, 'error': str(exc)}, status=400)
    if isinstance(exc, FileNotFoundError):
        return web.json_response({'success': False, 'error': '未找到 QQ 安装文件'}, status=400)
    if isinstance(exc, RuntimeError):
        return web.json_response({'success': False, 'error': str(exc)}, status=409)
    return web.json_response({'success': False, 'error': 'QQ 客户端操作失败，请稍后重试'}, status=500)


def set_context(app_instance):
    global _app, _stopping
    _app = app_instance
    _stopping = app_instance is None


async def shutdown():
    global _stopping
    _stopping = True
    tasks = [job['task'] for job in _jobs.values() if job.get('task')]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _jobs.clear()


async def _manager():
    embedded = getattr(_app, 'embedded_qq', None)
    manager = getattr(embedded, 'qq_manager', None)
    if manager is not None:
        return manager
    base_dir = getattr(_app, '_base_dir', None)
    # Web 安装与内置 QQ 启动共享运行时目录。
    return await asyncio.to_thread(get_qq_manager, Path(base_dir) / 'data' / 'qq' if base_dir else None)


def _same_path(left, right) -> bool:
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return str(left) == str(right)


def _installed_path(manager, version_key, install_path):
    executable = manager.installed_executable(version_key)
    return executable, bool(install_path and executable and _same_path(install_path, executable))


def _install_status(manager) -> dict:
    status = manager.get_install_status()
    status['install_strategy'] = 'embedded_package'
    info = status['platform_info']
    if info['system'] == 'linux':
        preference = status['headless']['preference']
        if preference == 'node' and not info['node']:
            status['runtime_warning'] = '已指定系统 Node.js，未找到 node。请安装 Node.js 22 或 24 并检查框架的 PATH。'
        elif preference == 'electron' and not info['display'] and not info['xvfb']:
            status['runtime_warning'] = 'Electron 兼容模式需要桌面或 Xvfb，可将 embedded_qq.linux_runtime 设为 auto 优先使用 QQ 自带的 Node.js。'
    return status


async def _stop_embedded_qq(version_key=None):
    manager = getattr(_app, 'embedded_qq', None) or getattr(_app, 'embedded_manager', None)
    if manager and version_key and hasattr(manager, 'stop_version'):
        await manager.stop_version(version_key)
    elif manager and hasattr(manager, 'stop_all'):
        await manager.stop_all()


async def handle_list_versions(request: web.Request):
    """列出所有可用的 QQ 版本"""
    manager = await _manager()
    versions = await asyncio.to_thread(manager.list_available_versions)
    return web.json_response({'success': True, 'versions': versions})


async def handle_get_status(request: web.Request):
    """获取 QQ 安装状态"""
    manager = await _manager()
    status = await asyncio.to_thread(_install_status, manager)
    return web.json_response(
        {
            'success': True,
            'status': status,
            'progress': _job_snapshot(_jobs.get(str(status.get('current_platform') or ''))),
            'jobs': {key: snapshot for key, job in _jobs.items() if (snapshot := _job_snapshot(job)) is not None},
        }
    )


def _job_snapshot(job):
    if not job:
        return None
    return {key: value for key, value in job.items() if key != 'task'}


def _set_job(job, **values):
    job.update(values)
    job['updated_at'] = time.time()


async def _run_job(job: dict, manager, operation: str, version_key: str, auto_download: bool = True):
    try:
        if operation == 'download':

            async def on_download(downloaded, total):
                percent = round(downloaded * 100 / total, 1) if total else 0
                _set_job(
                    job, stage='downloading', percent=percent, downloaded=downloaded, total=total, indeterminate=not bool(total), message='正在下载 QQ 安装包'
                )

            path = await manager.download_qq(version_key, on_download)
            size = (await asyncio.to_thread(path.stat)).st_size if path else None
            _set_job(
                job,
                state='completed',
                stage='completed',
                percent=100,
                downloaded=size if path else job.get('downloaded', 0),
                total=size if path else job.get('total', 0),
                indeterminate=False,
                message='QQ 安装包下载完成',
                path=str(path) if path else None,
                success=bool(path),
            )
            return

        async def on_download(downloaded, total):
            percent = 5 + (downloaded * 80 / total if total else 0)
            _set_job(
                job,
                stage='downloading',
                percent=round(percent, 1),
                downloaded=downloaded,
                total=total,
                indeterminate=not bool(total),
                message='正在下载 QQ 安装包',
            )

        async def on_stage(stage, percent, message):
            _set_job(job, stage=stage, percent=percent, indeterminate=False, message=message)

        install_path = await manager.install_qq(version_key, auto_download, on_download, on_stage)
        executable, same_executable = await asyncio.to_thread(_installed_path, manager, version_key, install_path)
        if install_path and executable and same_executable:
            _set_job(
                job,
                state='completed',
                stage='completed',
                percent=100,
                indeterminate=False,
                message='桌面 QQ 已解包，可从安装目录打开' if QQ_VERSIONS[version_key].get('desktop_only') else 'QQ 安装完成，可以启动登录',
                install_path=str(install_path),
                executable=str(executable),
                success=True,
            )
        elif install_path:
            record = dict((manager.installed_versions or {}).get(version_key) or {})
            detail = str(record.get('error') or '').strip()
            manual_command = str(record.get('manual_command') or '').strip()
            message = '安装包已准备，但未能自动安装 QQ'
            if detail:
                message = f'{message}: {detail}'
            if manual_command:
                message = f'{message}；可手动执行: {manual_command}'
            _set_job(
                job,
                state='manual',
                stage='manual_install_required',
                percent=100,
                indeterminate=False,
                message=message,
                install_path=str(install_path),
                executable=str(executable) if executable else None,
                manual_command=manual_command,
                error=detail,
                success=False,
            )
        else:
            _set_job(job, state='failed', stage='failed', percent=0, indeterminate=False, message='QQ 安装失败', success=False)
    except asyncio.CancelledError:
        _set_job(job, state='failed', stage='failed', success=False, message='安装任务已取消', indeterminate=False)
        raise
    except Exception as exc:
        message = 'QQ 安装包下载失败，请稍后重试' if isinstance(exc, QQDownloadError) else 'QQ 安装失败，请稍后重试'
        detail = '; '.join(exc.failures[-2:]) if isinstance(exc, QQDownloadError) else str(exc)
        _set_job(
            job,
            state='failed',
            stage='failed',
            percent=0,
            indeterminate=False,
            message=message,
            error=message,
            detail=detail,
            success=False,
        )
    finally:
        job['task'] = None


async def _start_job(manager, version_key: str, operation: str, auto_download: bool = True) -> dict:
    if not isinstance(version_key, str) or version_key not in QQ_VERSIONS:
        raise ValueError(f'未知的 QQ 版本: {version_key}')
    if not isinstance(auto_download, bool):
        raise ValueError('auto_download 必须是布尔值')
    if operation == 'install':
        if not await asyncio.to_thread(manager.can_install, version_key):
            raise ValueError('所选 QQ 版本与当前系统或架构不兼容')
        platform_key = await asyncio.to_thread(manager.detect_platform)
    # 在最后一次异步查询之后检查占用，再同步提交任务，避免并发请求重复启动。
    if _stopping:
        raise RuntimeError('框架正在关闭')
    current = _jobs.get(version_key)
    if current and current.get('state') == 'running':
        if current.get('operation') != operation:
            raise RuntimeError('该 QQ 版本已有其他安装任务正在执行')
        return current
    if operation == 'install':
        embedded = getattr(_app, 'embedded_qq', None)
        for bot in getattr(embedded, 'bots', {}).values():
            if (bot.qq_version_key or platform_key) == version_key and bot.process and bot.process.returncode is None:
                raise RuntimeError('请先停止正在使用该版本的内置 QQ 账号')
    job = {
        'version_key': version_key,
        'operation': operation,
        'state': 'running',
        'stage': 'preparing',
        'percent': 0,
        'downloaded': 0,
        'total': 0,
        'indeterminate': False,
        'message': '正在准备任务',
        'success': None,
        'error': '',
        'started_at': time.time(),
        'updated_at': time.time(),
    }
    _jobs[version_key] = job
    job['task'] = asyncio.create_task(_run_job(job, manager, operation, version_key, auto_download), name=f'qq-{operation}-{version_key}')
    return job


async def handle_get_progress(request: web.Request):
    version_key = request.query.get('version_key')
    if not version_key:
        manager = await _manager()
        version_key = await asyncio.to_thread(manager.detect_platform)
    return web.json_response({'success': True, 'progress': _job_snapshot(_jobs.get(version_key))})


async def handle_download_qq(request: web.Request):
    """下载 QQ 客户端"""
    try:
        body = await json_body(request)
        version_key = body.get('version_key')

        if not version_key:
            return web.json_response({'success': False, 'error': '缺少 version_key 参数'}, status=400)

        manager = await _manager()
        job = await _start_job(manager, version_key, 'download')
        return web.json_response(
            {
                'success': True,
                'accepted': True,
                'job': _job_snapshot(job),
                'status': await asyncio.to_thread(manager.get_install_status),
            },
            status=202,
        )

    except Exception as e:
        return _qq_error_response(e)


async def handle_install_qq(request: web.Request):
    """安装 QQ 客户端"""
    try:
        body = await json_body(request)
        version_key = body.get('version_key')
        auto_download = body.get('auto_download', True)

        if not version_key:
            return web.json_response({'success': False, 'error': '缺少 version_key 参数'}, status=400)

        manager = await _manager()
        job = await _start_job(manager, version_key, 'install', auto_download)
        status = await asyncio.to_thread(manager.get_install_status)
        return web.json_response({'success': True, 'accepted': True, 'job': _job_snapshot(job), 'status': status}, status=202)

    except Exception as e:
        return _qq_error_response(e)


async def handle_uninstall_qq(request: web.Request):
    """卸载框架管理的 QQ，不删除外部检测到的系统 QQ。"""
    try:
        body = await json_body(request)
        manager = await _manager()
        version_key = body.get('version_key') or await asyncio.to_thread(manager.detect_platform)
        if not isinstance(version_key, str) or version_key not in QQ_VERSIONS:
            raise ValueError('请选择有效的 QQ 版本')
        if _jobs.get(version_key, {}).get('state') == 'running':
            raise RuntimeError('请等待当前 QQ 任务完成')
        if not QQ_VERSIONS[version_key].get('desktop_only'):
            await _stop_embedded_qq(version_key)
        result = await manager.uninstall_qq(version_key)
        configured = str(cfg.get('settings', 'embedded_qq.qq_path', '') or '')
        previous_executable = result.get('previous_executable')
        if result.get('removed') and configured and previous_executable and await asyncio.to_thread(_same_path, configured, previous_executable):
            await cfg.set_value_async('settings', 'embedded_qq.qq_path', '')
        status = await asyncio.to_thread(manager.get_install_status)
        if result.get('manual'):
            return web.json_response(
                {
                    'success': False,
                    'result': result,
                    'status': status,
                    'error': '系统安装的 QQ 不会由框架自动删除',
                },
                status=422,
            )
        return web.json_response({'success': True, 'result': result, 'status': status, 'message': 'QQ 已卸载'})
    except Exception as exc:
        return _qq_error_response(exc)


async def handle_cleanup_qq(request: web.Request):
    """清理框架下载的 QQ 安装包和断点续传临时文件。"""
    try:
        body = {} if request.content_length == 0 else await json_body(request)
    except Exception as exc:
        return web.json_response({'success': False, 'error': str(exc), 'message': str(exc)}, status=400)
    try:
        manager = await _manager()
        result = await manager.cleanup_qq(body.get('version_key'))
        return web.json_response(
            {
                'success': True,
                'result': result,
                'status': await asyncio.to_thread(manager.get_install_status),
                'message': f'已清理 {len(result.get("removed", []))} 个 QQ 安装缓存文件',
            }
        )
    except Exception as exc:
        return _qq_error_response(exc)


async def handle_detect_qq(request: web.Request):
    """检测已安装的 QQ"""
    manager = await _manager()
    qq_path = await asyncio.to_thread(manager.get_qq_executable)

    if qq_path:
        return web.json_response({'success': True, 'found': True, 'path': str(qq_path)})
    else:
        return web.json_response({'success': True, 'found': False, 'path': None})
