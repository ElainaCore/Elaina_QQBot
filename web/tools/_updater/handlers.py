"""框架更新 — 版本检查/更新日志/在线更新/上传更新"""

import asyncio
import contextlib
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import BodyPartReader, web

from core.foundation.tasks import finish_in_thread
from web.protocol import json_body
from web.tools._common import create_temporary

log = logging.getLogger('ElainaQQ.web.updater')

_base_dir = ''
_updater = None


def _create_upload_path(directory: str) -> str:
    os.makedirs(directory, exist_ok=True)
    descriptor, path = tempfile.mkstemp(prefix='upload_', suffix='.zip', dir=directory)
    os.close(descriptor)
    return path


def _append_upload(path: str, content: bytes) -> None:
    with open(path, 'ab') as file:
        file.write(content)


def _remove_upload(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def set_context(app_instance, base_dir: str, *, updater=None):
    global _base_dir, _updater
    _base_dir = base_dir
    from web.tools._updater.framework import FrameworkUpdater

    if updater is None and app_instance is not None:
        updater = FrameworkUpdater(base_dir, request_restart=app_instance.request_restart)
    _updater = updater


async def shutdown():
    from web.tools._updater.mirror import stop_mirror_test

    if _updater is not None:
        await _updater.shutdown()
    await stop_mirror_test()


def _get_updater():
    if not _updater:
        raise RuntimeError('更新器未初始化')
    return _updater


# ==================== 环境检测 ====================


async def handle_detect_environment(request: web.Request):
    from web.tools._updater.mirror import detect_environment

    return web.json_response({'success': True, 'data': await asyncio.to_thread(detect_environment, _base_dir)})


# ==================== 更新日志 ====================


async def handle_get_changelog(request: web.Request):
    try:
        updater = _get_updater()
        commits = await updater.fetch_changelog()
        if commits is None:
            return web.json_response(
                {
                    'success': False,
                    'message': 'GitHub API 请求失败，请检查网络或稍后重试',
                    'data': [],
                }
            )

        result = []
        for c in commits if isinstance(commits, list) else []:
            info = c.get('commit')
            if not info:
                continue
            author = info.get('author', {})
            date_str = author.get('date', '')
            try:
                fmt = datetime.fromisoformat(date_str.replace('Z', '+00:00')).astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')
            except Exception:
                fmt = '未知时间'
            result.append(
                {
                    'sha': c.get('sha', '')[:8],
                    'message': info.get('message', '').strip(),
                    'author': author.get('name', '未知'),
                    'date': fmt,
                    'url': c.get('html_url', ''),
                    'full_sha': c.get('sha', ''),
                }
            )
        return web.json_response(
            {
                'success': True,
                'data': result,
                'total': len(result),
            }
        )
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=500)


# ==================== 版本信息 ====================


async def handle_get_current_version(request: web.Request):
    try:
        info = await asyncio.to_thread(_get_updater().get_version_info)
        return web.json_response({'success': True, 'data': info})
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=500)


# ==================== 检查更新 ====================


async def handle_check_update(request: web.Request):
    try:
        data = await _get_updater().check_for_updates()
        return web.json_response({'success': True, 'data': data})
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=500)


# ==================== 进度 ====================


async def handle_get_update_progress(request: web.Request):
    try:
        return web.json_response({'success': True, 'data': _get_updater().get_progress()})
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=500)


# ==================== 开始更新 ====================


async def handle_start_update(request: web.Request):
    body = await json_body(request)
    updater = _get_updater()
    skip_backup = body.get('skip_backup') is True
    auto_restart = body.get('auto_restart') is True

    async def _do_update():
        if 'mirror' in body:
            await finish_in_thread(updater.set_custom_mirror, body.get('mirror') or '')
        if body.get('force'):
            return await updater.force_update(skip_backup=skip_backup, auto_restart=auto_restart)
        if body.get('version'):
            return await updater.update_to_version(body['version'], skip_backup=skip_backup, auto_restart=auto_restart)
        return await updater.update_to_latest(skip_backup=skip_backup, auto_restart=auto_restart)

    if not updater.start_job(_do_update):
        return web.json_response({'success': False, 'message': '已有更新任务或框架正在关闭'}, status=409)
    return web.json_response({'success': True, 'message': '更新已开始'})


# ==================== 镜像管理 ====================


async def handle_get_mirrors(request: web.Request):
    """获取镜像列表 (含缓存的测速结果)"""
    try:
        from web.tools._updater.shared import (
            GITHUB_DIRECT_MIRROR,
            GITHUB_FILE_MIRRORS,
            _load_mirror_cache,
        )

        updater = _get_updater()
        cached = await asyncio.to_thread(_load_mirror_cache)
        return web.json_response(
            {
                'success': True,
                'data': {
                    'mirrors': list(GITHUB_FILE_MIRRORS),
                    'github_direct_mirror': GITHUB_DIRECT_MIRROR,
                    'fast_mirrors': cached,
                    'custom_mirror': updater.custom_mirror,
                },
            }
        )
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=500)


async def handle_test_mirrors(request: web.Request):
    """SSE 流式测速所有镜像, 每完成一个立即推送"""
    import json as _json

    import aiohttp

    from web.tools._updater.mirror import _test_one_mirror, clear_mirror_cache
    from web.tools._updater.shared import GITHUB_FILE_MIRRORS

    await finish_in_thread(clear_mirror_cache)
    resp = web.StreamResponse()
    resp.content_type = 'text/event-stream'
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['X-Accel-Buffering'] = 'no'
    await resp.prepare(request)

    all_results = []
    connector = aiohttp.TCPConnector(limit=16, limit_per_host=4, ttl_dns_cache=300)
    tasks = set()
    try:
        async with aiohttp.ClientSession(
            connector=connector,
            headers={'User-Agent': 'ElainaQQ-Mirror-Test'},
        ) as session:
            tasks = {
                asyncio.ensure_future(_test_one_mirror(session, mirror, 3))
                for mirror in [*GITHUB_FILE_MIRRORS, '']
            }
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    try:
                        result = task.result()
                    except Exception as error:  # noqa: BLE001 - 单个镜像失败不影响其他结果
                        result = {'mirror': '', 'latency': 3, 'success': False, 'error': str(error)}
                    all_results.append(result)
                    try:
                        await resp.write(f'data: {_json.dumps(result, ensure_ascii=False)}\n\n'.encode())
                    except (ConnectionResetError, aiohttp.ClientConnectionError):
                        return resp
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # 保存测速结果到磁盘
    from web.tools._updater.shared import _save_mirror_cache

    await asyncio.to_thread(_save_mirror_cache, sorted([r for r in all_results if r['success']], key=lambda r: r['latency']))

    # 发送结束标记
    try:
        await resp.write(b'data: {"done": true}\n\n')
        await resp.write_eof()
    except Exception:
        pass
    return resp


async def handle_set_custom_mirror(request: web.Request):
    try:
        body = await json_body(request)
    except Exception:
        body = {}
    mirror = body.get('mirror', '')
    await finish_in_thread(_get_updater().set_custom_mirror, mirror)
    return web.json_response({'success': True, 'message': f'已设置自定义镜像: {mirror or "(自动选择)"}'})


# ==================== 上传更新 ====================


async def handle_upload_update(request: web.Request):
    """接收上传的 zip 压缩包并应用更新"""
    updater = _get_updater()

    reader = await request.multipart()
    field = await reader.next()
    if not isinstance(field, BodyPartReader) or field.name != 'file':
        return web.json_response({'success': False, 'message': '缺少文件'}, status=400)

    filename = os.path.basename((field.filename or '').replace('\\', '/'))
    if not filename.lower().endswith('.zip'):
        return web.json_response({'success': False, 'message': '仅支持 zip 格式'}, status=400)

    # 保存到临时文件
    upload_dir = os.path.join(_base_dir, 'data', 'temp_update')
    filepath = await create_temporary(_create_upload_path, _remove_upload, upload_dir)
    accepted = False
    try:
        uploaded = 0
        while chunk := await field.read_chunk(size=1024 * 1024):
            uploaded += len(chunk)
            if uploaded > 512 * 1024 * 1024:
                return web.json_response({'success': False, 'message': '更新包超过 512 MB 限制'}, status=413)
            await finish_in_thread(_append_upload, filepath, chunk)

        options: dict[str, str] = {}
        async for option in reader:
            if not isinstance(option, BodyPartReader) or option.name not in ('version_name', 'skip_backup', 'auto_restart'):
                continue
            value = bytearray()
            while chunk := await option.read_chunk(size=8192):
                if len(value) + len(chunk) > 4096:
                    return web.json_response({'success': False, 'message': '更新参数过长'}, status=400)
                value.extend(chunk)
            try:
                options[option.name] = value.decode('utf-8').strip()
            except UnicodeDecodeError:
                return web.json_response({'success': False, 'message': '更新参数需要使用 UTF-8 编码'}, status=400)

        async def _do_upload():
            return await finish_in_thread(
                updater.update_from_upload,
                filepath,
                options.get('version_name'),
                options.get('skip_backup', '').lower() in ('true', '1', 'yes'),
                options.get('auto_restart', '').lower() in ('true', '1', 'yes'),
            )

        accepted = updater.start_job(_do_upload, upload=Path(filepath))
        if not accepted:
            return web.json_response({'success': False, 'message': '已有更新任务或框架正在关闭'}, status=409)
        return web.json_response({'success': True, 'message': '上传成功，开始更新'})
    finally:
        if not accepted:
            await finish_in_thread(_remove_upload, filepath)
