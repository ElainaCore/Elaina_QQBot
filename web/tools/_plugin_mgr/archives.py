"""带容量限制的插件与模块压缩包上传。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import cast

from aiohttp import BodyPartReader, web

from core.foundation.archives import is_within, safe_extractall
from core.foundation.tasks import finish_in_thread
from core.plugins.identity import ENTRY_FILE
from web.tools._common import create_temporary
from web.tools._plugin_mgr import context

MAX_SOURCE_UPLOAD = 2 * 1024 * 1024
MAX_ARCHIVE_UPLOAD = 128 * 1024 * 1024
_SINGLE_FILE_DIRECTORY = 'alone'


class UploadTooLargeError(ValueError):
    """上传内容超出容量限制。"""


def _temporary_path(suffix: str) -> str:
    descriptor, path = tempfile.mkstemp(prefix='elaina-upload-', suffix=suffix)
    os.close(descriptor)
    return path


def _append_bytes(path: str, content: bytes) -> None:
    with open(path, 'ab') as file:
        file.write(content)


async def _save_part(field: BodyPartReader, suffix: str, limit: int) -> tuple[str, int]:
    path = await create_temporary(_temporary_path, _remove_path, suffix)
    size = 0
    try:
        while chunk := await field.read_chunk(size=1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise UploadTooLargeError(f'上传文件超过 {limit // 1024 // 1024} MB 限制')
            await finish_in_thread(_append_bytes, path, chunk)
        return path, size
    except (Exception, asyncio.CancelledError):
        await finish_in_thread(_remove_path, path)
        raise


def _safe_component(value: str, fallback: str) -> str:
    cleaned = re.sub(r'[^\w\u4e00-\u9fa5.-]', '_', value).strip('._')
    return cleaned or fallback


def _remove_path(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def _check_source(path: Path, filename: str) -> None:
    try:
        compile(path.read_bytes(), filename, 'exec', dont_inherit=True)
    except SyntaxError as error:
        raise ValueError(f'{filename} 第 {error.lineno} 行语法错误: {error.msg}') from error


def _publish_source(upload_path: str, root: str, directory: str, filename: str) -> Path:
    target = context.plugin_source_target(root, directory, filename)
    target.parent.mkdir(parents=True, exist_ok=True)
    destination = target
    index = 1
    while os.path.lexists(destination):
        destination = target.with_name(f'{target.stem}_{index}.py')
        index += 1
    os.replace(upload_path, destination)
    return destination


async def _install_source(upload_path: str, root: str, directory: str, filename: str) -> Path:
    await asyncio.to_thread(_check_source, Path(upload_path), filename)
    stem = _safe_component(Path(filename).stem, 'plugin')
    # 省略目录始终创建独立插件。旧面板显式传入 alone 时保留已有插件的子模块用法。
    standalone = not directory or (
        directory == _SINGLE_FILE_DIRECTORY and not await asyncio.to_thread((Path(root) / directory / ENTRY_FILE).is_file)
    )
    name, relative = context.plugin_source_parts(stem if standalone else directory, f'{stem}.py')
    index = 1
    while True:
        folder = Path(root) / name
        async with context.extension_lock(folder):
            if standalone and (os.path.normcase(name) == _SINGLE_FILE_DIRECTORY or await asyncio.to_thread(os.path.lexists, folder)):
                name = f'{stem}_{index}'
                index += 1
                continue
            return await finish_in_thread(_publish_source, upload_path, root, name, relative)


def _extract_extension(upload_path: str, root: Path) -> Path:
    """允许入口放在 ZIP 根目录或唯一的外层文件夹。只编译校验，不执行。"""
    if not zipfile.is_zipfile(upload_path):
        raise ValueError('无效的 zip 文件')
    with zipfile.ZipFile(upload_path) as archive:
        safe_extractall(archive, str(root), max_size=512 * 1024 * 1024)
    children = [p for p in root.iterdir() if p.name != '__MACOSX']
    staged = children[0] if len(children) == 1 and children[0].is_dir() else root
    entry = staged / ENTRY_FILE
    if not entry.is_file():
        raise ValueError('压缩包中未找到 main.py')
    _check_source(entry, entry.name)
    return staged


def _temporary_directory(directory: str) -> Path:
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix='.upload-', dir=root))


def _check_target(directory: Path, target: Path) -> None:
    if not is_within(str(directory), str(target)) or target.is_symlink() or (target.exists() and not target.is_dir()):
        raise ValueError('无效的扩展路径')


async def _install_archive(upload_path, filename, *, module):
    manager = context.get_mm() if module else context.get_pm()
    if manager is None:
        raise RuntimeError('扩展管理器尚未就绪')
    base = context.modules_dir() if module else context.plugins_dir()
    root = await create_temporary(_temporary_directory, shutil.rmtree, base)
    directory = root.parent
    try:
        staged = await finish_in_thread(_extract_extension, upload_path, root)
        name = Path(filename).stem.strip()
        if not module:
            name = _safe_component(staged.name if staged != root else name, 'plugin')
        if not re.fullmatch(r'[\w.-]+', name) or name.startswith(('.', '_')):
            raise ValueError('无效的扩展名称')
        target = directory / name
        async with context.extension_lock(target):
            await asyncio.to_thread(_check_target, directory, target)
            if manager is not (context.get_mm() if module else context.get_pm()):
                raise RuntimeError('框架已重启，请重新上传')
            reloaded = await manager.install(name, str(staged))
        return name, reloaded
    finally:
        await finish_in_thread(shutil.rmtree, root, True)


async def handle_upload_plugin(request: web.Request):
    reader = await request.multipart()
    upload_path = filename = None
    directory = ''
    try:
        async for raw_field in reader:
            field = cast(BodyPartReader, raw_field)
            if field.name == 'file':
                if upload_path:
                    raise ValueError('每次只能上传一个文件')
                filename = os.path.basename((field.filename or '').replace('\\', '/'))
                suffix = os.path.splitext(filename)[1].lower()
                if suffix not in ('.py', '.zip'):
                    return web.json_response({'success': False, 'message': '仅支持 .py 或 .zip 文件'}, status=400)
                limit = MAX_SOURCE_UPLOAD if suffix == '.py' else MAX_ARCHIVE_UPLOAD
                upload_path, _ = await _save_part(field, suffix, limit)
            elif field.name == 'directory':
                directory = (await field.text()).strip()

        if not upload_path or not filename:
            return web.json_response({'success': False, 'message': '没有文件'}, status=400)

        plugins_root = context.plugins_dir()
        if filename.lower().endswith('.py'):
            try:
                destination = await _install_source(upload_path, plugins_root, directory, filename)
            except PermissionError as error:
                return web.json_response({'success': False, 'message': str(error)}, status=403)
            upload_path = None
            relative = destination.relative_to(plugins_root)
            return web.json_response(
                {
                    'success': True,
                    'message': f'已上传 {relative.as_posix()}',
                    'plugin_name': relative.parts[0],
                    'filename': destination.name,
                    'path': destination.as_posix(),
                }
            )

        plugin_name, reloaded = await _install_archive(upload_path, filename, module=False)
        return web.json_response(
            {
                'success': True,
                'message': f'插件 {plugin_name} 上传成功' + ('，已重载' if reloaded else ''),
                'reloaded': reloaded,
                'plugin_name': plugin_name,
            }
        )
    except UploadTooLargeError as error:
        return web.json_response({'success': False, 'message': str(error)}, status=413)
    except (ValueError, zipfile.BadZipFile) as error:
        return web.json_response({'success': False, 'message': str(error)}, status=400)
    except Exception as error:
        return web.json_response({'success': False, 'message': str(error)}, status=500)
    finally:
        if upload_path:
            await finish_in_thread(_remove_path, upload_path)


async def handle_module_upload(request: web.Request):
    reader = await request.multipart()
    field = cast(BodyPartReader, await reader.next())
    if not field or field.name != 'file':
        return web.json_response({'success': False, 'message': '缺少文件'}, status=400)
    filename = os.path.basename((field.filename or '').replace('\\', '/'))
    if not filename.lower().endswith('.zip'):
        return web.json_response({'success': False, 'message': '仅支持 zip 格式'}, status=400)

    upload_path = ''
    try:
        upload_path, _ = await _save_part(field, '.zip', MAX_ARCHIVE_UPLOAD)
        module_name, reloaded = await _install_archive(upload_path, filename, module=True)
        return web.json_response(
            {
                'success': True,
                'message': f'模块 {module_name} 上传成功' + ('，已重载' if reloaded else '，可在面板启用'),
                'reloaded': reloaded,
                'module_name': module_name,
            }
        )
    except UploadTooLargeError as error:
        return web.json_response({'success': False, 'message': str(error)}, status=413)
    except (ValueError, zipfile.BadZipFile) as error:
        return web.json_response({'success': False, 'message': str(error)}, status=400)
    except Exception as error:
        return web.json_response({'success': False, 'message': str(error)}, status=500)
    finally:
        if upload_path:
            await finish_in_thread(_remove_path, upload_path)
