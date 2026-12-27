"""插件 / 模块 / 配置文件 管理 (OneBot 适配)"""

import asyncio
import contextlib
import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

from aiohttp import web

from core.foundation.archives import is_within
from core.foundation.atomic import atomic_write_text
from core.foundation.python_source import read_dict_assignment, valid_extension_path
from core.foundation.tasks import finish_in_thread
from core.plugins.identity import ENTRY_FILE, plugin_key, plugin_switch_key
from core.services.files import run_sync
from web.protocol import api_response, json_body
from web.tools import _common
from web.tools._plugin_mgr import context as _context
from web.tools._plugin_mgr.archives import handle_module_upload as handle_module_upload
from web.tools._plugin_mgr.archives import handle_upload_plugin as handle_upload_plugin
from web.tools._plugin_mgr.config_files import handle_read_config as handle_read_config
from web.tools._plugin_mgr.config_files import handle_save_config as handle_save_config
from web.tools._plugin_mgr.context import (
    detect_config_format,
    get_mm,
    get_pm,
    modules_dir,
    plugins_dir,
    validate_path,
)
from web.tools._plugin_mgr.uninstall import handle_uninstall as handle_uninstall

log = logging.getLogger('ElainaQQ.web.plugin_mgr')

_CONFIG_EXTS = ('.yaml', '.yml', '.json')
validate_config_path = _context.validate_config_path

_PLUGIN_TEMPLATE = '''"""新插件"""

from core.plugins import handler


@handler(r'^指令$', name='示例指令', desc='示例指令描述')
async def handle_command(event, match):
    await event.reply("Hello, World!")
'''


def set_context(app_instance, base_dir: str):
    _context.set_context(app_instance, base_dir)


def find_entry(plugin_dir):
    entry = os.path.join(plugin_dir, ENTRY_FILE)
    return entry if os.path.isfile(entry) else None


def list_config_files(data_dir, *, names=None):
    files: list[dict] = []
    if not os.path.isdir(data_dir):
        return files
    for fname in sorted(names if names is not None else os.listdir(data_dir)):
        fpath = os.path.join(data_dir, fname)
        if os.path.isfile(fpath) and os.path.splitext(fname)[1].lower() in _CONFIG_EXTS and is_within(data_dir, fpath):
            files.append(
                {
                    'name': fname,
                    'path': fpath.replace('\\', '/'),
                    'size': os.path.getsize(fpath),
                    'format': detect_config_format(os.path.splitext(fname)[1].lower()),
                }
            )
    return files


def _extension_configs(directory):
    files = list_config_files(directory, names=('config.yaml',))
    for child in ('config', 'data'):
        path = os.path.join(directory, child)
        if is_within(directory, path):
            files.extend(list_config_files(path))
    return files


def _existing_path(path, root):
    valid, target = validate_path(path, root)
    return target if valid and os.path.isdir(target) else None


def _read_source(path, root):
    normalized = os.path.normpath(path)
    valid, target = validate_path(normalized, root)
    if not valid or not os.path.isfile(target):
        return web.json_response({'success': False, 'message': '无效路径'}, status=403)
    content = Path(target).read_text(encoding='utf-8')
    return api_response({'success': True, 'content': content, 'path': normalized.replace('\\', '/'), 'filename': os.path.basename(normalized)})


def _save_source(path: str, content: str) -> None:
    if os.path.exists(path):
        shutil.copy2(path, path + '.backup')
    atomic_write_text(Path(path), content)


def _create_entry(root, target, *, folder=False):
    if not is_within(root, target):
        return '无效目录' if folder else '无效文件名', 403
    if os.path.exists(target):
        return '文件夹已存在' if folder else '文件已存在', 409
    if folder:
        os.makedirs(target, exist_ok=True)
    else:
        atomic_write_text(Path(target), _PLUGIN_TEMPLATE)
    return None


def _plugin_lock(path):
    name = os.path.relpath(path, plugins_dir()).split(os.sep)[0]
    return _context.extension_lock(os.path.join(plugins_dir(), name))


def _visible_folders(root: str) -> list[dict[str, str]]:
    if not os.path.isdir(root):
        return []
    return [
        {'name': item, 'path': item}
        for item in sorted(os.listdir(root))
        if os.path.isdir(os.path.join(root, item)) and not item.startswith(('.', '__', '_'))
    ]


# ════════════════ 插件扫描 ════════════════


def _read_file_meta(py_path):
    meta = read_dict_assignment(py_path, '__plugin_meta__')
    allowed = {'name', 'version', 'author', 'description'}
    return {key: str(value) for key, value in meta.items() if key in allowed and value}


def _scan_py_files(dir_path, prefix='', read_meta=False):
    files = []
    for fname in sorted(os.listdir(dir_path)):
        if fname.startswith('_') or not fname.endswith('.py'):
            continue
        fpath = os.path.join(dir_path, fname)
        if not os.path.isfile(fpath):
            continue
        stat = os.stat(fpath)
        info = {
            'name': f'{prefix}{fname}' if prefix else fname,
            'path': fpath.replace('\\', '/'),
            'enabled': True,
            'size': stat.st_size,
            'last_modified': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
        }
        if read_meta:
            meta = _read_file_meta(fpath)
            if meta:
                info['meta'] = meta
        files.append(info)
    return files


def _plugin_snapshot():
    pm = get_pm()
    plugin_info_map = pm.get_web_plugin_info() if pm else {}
    disabled_set = pm.get_disabled_plugins() if pm else set()
    bots_map = pm.get_plugin_bots() if pm and hasattr(pm, 'get_plugin_bots') else {}
    return plugin_info_map, disabled_set, bots_map


def _scan_plugin_dirs(snapshot=None):
    pdir = plugins_dir()
    dirs: list[dict] = []
    if not os.path.isdir(pdir):
        return dirs
    plugin_info_map, disabled_set, bots_map = snapshot or _plugin_snapshot()

    for dir_name in sorted(os.listdir(pdir)):
        dir_path = os.path.join(pdir, dir_name)
        if not valid_extension_path(pdir, dir_name) or not os.path.isdir(dir_path):
            continue
        is_system = dir_name == 'system'
        pinfo = plugin_info_map.get(dir_name, {})
        if not find_entry(dir_path):
            continue
        files = _scan_py_files(dir_path, read_meta=False)
        if not files:
            continue

        # 持久化禁用状态: 目录级 或 入口文件级 (入口文件禁用 = 整体禁用)
        persist_disabled = dir_name in disabled_set

        # 标记文件级别的 enabled
        for f in files:
            key = plugin_key(f'{dir_name}/{f["name"]}')
            if persist_disabled or key in disabled_set:
                f['enabled'] = False
            f['allowed_bots'] = bots_map.get(key, [])

        loaded = dir_name in plugin_info_map
        dirs.append(
            {
                'directory': dir_name,
                'is_system': is_system,
                'enabled': loaded and not persist_disabled,
                'files': files,
                'allowed_bots': bots_map.get(dir_name, []),
                'commands': pinfo.get('commands', []),
                'description': pinfo.get('description', ''),
                'meta': pinfo.get('meta', {}),
            }
        )
    dirs.sort(key=lambda d: (not d['enabled'], d['directory']))
    return dirs


async def handle_scan_plugins(request: web.Request):
    plugins = await asyncio.to_thread(_scan_plugin_dirs, _plugin_snapshot())
    return web.json_response({'success': True, 'plugins': plugins})


async def handle_scan_plugin_dirs(request: web.Request):
    directories = await asyncio.to_thread(_scan_plugin_dirs, _plugin_snapshot())
    return web.json_response({'success': True, 'dirs': directories})


# ════════════════ 插件启停 / 重载 ════════════════


async def handle_toggle_plugin(request: web.Request):
    body = await json_body(request)
    name = body.get('name', '')
    file = body.get('file', '')
    action = body.get('action', '')
    if not isinstance(file, str) or action not in ('enable', 'disable') or not await run_sync(valid_extension_path, plugins_dir(), name):
        return web.json_response({'success': False, 'message': '参数不完整'}, status=400)
    plugin_dir = await run_sync(_existing_path, name, plugins_dir())
    if not plugin_dir:
        return web.json_response({'success': False, 'message': f'插件目录不存在: {name}'}, status=404)
    pm = get_pm()
    if not pm:
        return web.json_response({'success': False, 'message': '插件管理器未初始化'}, status=503)

    key = plugin_switch_key(f'{name}/{file}')
    try:
        async with _context.extension_lock(plugin_dir):
            was_disabled = pm.is_disabled(key)
            await (pm.enable_plugin if action == 'enable' else pm.disable_plugin)(key)
            if key == name:
                if action == 'enable' and name not in pm.plugins:
                    try:
                        await pm.reload(name)
                    except (Exception, asyncio.CancelledError):
                        if was_disabled:
                            await pm.disable_plugin(key)
                        raise
                elif action == 'disable' and name in pm.plugins:
                    await pm.unload(name)
        label = '已启用' if action == 'enable' else '已禁用'
        return web.json_response({'success': True, 'message': f'{key} {label}', 'plugin_name': name})
    except Exception as e:
        log.error(f'插件 {action} [{key}] 失败: {e}')
        return web.json_response({'success': False, 'message': f'操作异常: {e}'}, status=500)


async def handle_reload_plugin(request: web.Request):
    body = await json_body(request)
    name = body.get('name', '')
    if not name:
        return web.json_response({'success': False, 'message': '缺少插件名'}, status=400)
    plugin_dir = await run_sync(_existing_path, name, plugins_dir())
    if not plugin_dir:
        return web.json_response({'success': False, 'message': '无效插件名'}, status=403)
    pm = get_pm()
    if not pm:
        return web.json_response({'success': False, 'message': '插件管理器未初始化'}, status=503)
    try:
        async with _context.extension_lock(plugin_dir):
            result = await pm.reload(name)
        if result:
            info = pm.plugins.get(name)
            count = len(info.handlers) if info else 0
            return web.json_response({'success': True, 'message': f'重载完成: {count} 个处理器', 'handler_count': count})
        return web.json_response({'success': False, 'message': '重载失败'})
    except Exception as e:
        return web.json_response({'success': False, 'message': f'重载异常: {e}'}, status=500)


# ════════════════ 插件读写 / 创建 / 上传 ════════════════


async def handle_read_plugin(request: web.Request):
    body = await json_body(request)
    plugin_path = body.get('path', '')
    if not plugin_path:
        return web.json_response({'success': False, 'message': '缺少路径'}, status=400)
    return await run_sync(_read_source, plugin_path, plugins_dir())


async def handle_save_plugin(request: web.Request):
    body = await json_body(request)
    plugin_path = body.get('path', '')
    content = body.get('content')
    if not plugin_path or not isinstance(content, str):
        return web.json_response({'success': False, 'message': '缺少参数'}, status=400)
    if not plugin_path.lower().endswith('.py') or len(content.encode('utf-8')) > 2 * 1024 * 1024:
        return web.json_response({'success': False, 'message': '仅允许保存不超过 2 MB 的 Python 源码'}, status=400)
    valid, abs_path = await run_sync(validate_path, plugin_path, plugins_dir())
    if not valid:
        return web.json_response({'success': False, 'message': '无效路径'}, status=403)
    async with _plugin_lock(abs_path):
        if not await run_sync(is_within, plugins_dir(), abs_path):
            return web.json_response({'success': False, 'message': '无效路径'}, status=403)
        await finish_in_thread(_save_source, abs_path, content)
    return web.json_response({'success': True, 'message': '插件已保存'})


async def handle_create_plugin(request: web.Request):
    body = await json_body(request)
    directory = body.get('directory', '')
    filename = body.get('filename', '')
    if not isinstance(directory, str) or not directory or not isinstance(filename, str) or not filename:
        return web.json_response({'success': False, 'message': '缺少参数'}, status=400)
    if not filename.endswith('.py'):
        filename += '.py'
    directory, filename = _context.plugin_source_parts(directory, filename)
    pdir = plugins_dir()
    async with _context.extension_lock(os.path.join(pdir, directory)):
        try:
            target = await run_sync(_context.plugin_source_target, pdir, directory, filename)
        except PermissionError as error:
            return web.json_response({'success': False, 'message': str(error)}, status=403)
        failure = await finish_in_thread(_create_entry, pdir, str(target))
    if failure:
        return web.json_response({'success': False, 'message': failure[0]}, status=failure[1])
    return web.json_response({
        'success': True, 'message': f'已创建 {target.relative_to(pdir).as_posix()}',
        'plugin_name': directory, 'filename': target.name, 'path': target.as_posix(),
    })


async def handle_create_folder(request: web.Request):
    body = await json_body(request)
    folder_name = body.get('folder_name', '')
    parent_dir = body.get('parent_dir', '')
    if not folder_name:
        return web.json_response({'success': False, 'message': '缺少文件夹名'}, status=400)
    pdir = plugins_dir()
    target = os.path.join(pdir, parent_dir, folder_name) if parent_dir else os.path.join(pdir, folder_name)
    if not await run_sync(is_within, pdir, target):
        return web.json_response({'success': False, 'message': '无效目录'}, status=403)
    async with _plugin_lock(target):
        failure = await finish_in_thread(_create_entry, pdir, target, folder=True)
    if failure:
        return web.json_response({'success': False, 'message': failure[0]}, status=failure[1])
    return web.json_response({'success': True, 'message': '文件夹已创建'})


async def handle_get_folders(request: web.Request):
    pdir = plugins_dir()
    folders = await run_sync(_visible_folders, pdir)
    return web.json_response({'success': True, 'folders': folders})


# ════════════════ 插件机器人绑定 ════════════════


async def handle_get_plugin_bots(request: web.Request):
    pm = get_pm()
    if not pm:
        return web.json_response({'success': False, 'message': '插件管理器未初始化'}, status=503)
    bindings = pm.get_plugin_bots()
    connected = _common.connected_ids()
    # 面板按原始标识勾选，已配置的别名和离线账号也需要能取消绑定。
    configured = {bot for bots in bindings.values() for bot in bots}
    return web.json_response(
        {
            'success': True,
            'plugin_bots': bindings,
            'bots': [*connected, *sorted(configured.difference(connected))],
            'mode': 'all',
        }
    )


async def handle_set_plugin_bots(request: web.Request):
    pm = get_pm()
    if not pm:
        return web.json_response({'success': False, 'message': '插件管理器未初始化'}, status=503)
    body = await json_body(request)
    data = body.get('plugin_bots')
    if not isinstance(data, dict):
        return web.json_response({'success': False, 'message': 'plugin_bots 必须为对象'}, status=400)
    await pm.set_plugin_bots(data)
    return web.json_response({'success': True, 'message': '插件机器人绑定已保存'})


async def handle_plugin_config_files(request: web.Request):
    body = await json_body(request)
    plugin_name = body.get('name', '')
    if not plugin_name:
        return web.json_response({'success': False, 'message': '缺少插件名'}, status=400)
    plugin_dir = await run_sync(_existing_path, plugin_name, plugins_dir())
    if not plugin_dir:
        return web.json_response({'success': False, 'message': '无效插件名'}, status=403)
    files = await run_sync(_extension_configs, plugin_dir)
    return web.json_response({'success': True, 'config_files': files})


# ════════════════ 模块管理 ════════════════


def _scan_modules(runtime=None):
    mdir = modules_dir()
    result: list[dict] = []
    if not os.path.isdir(mdir):
        return result
    if runtime is None:
        mm = get_mm()
        runtime = {m['name']: m for m in mm.list_modules()} if mm else {}
    persist_map: dict[str, bool] = {}
    enabled_file = os.path.join(mdir, 'modules_enabled.json')
    if os.path.isfile(enabled_file):
        with contextlib.suppress(Exception), open(enabled_file, encoding='utf-8') as f:
            loaded = json.load(f)
            if isinstance(loaded, dict):
                persist_map = loaded

    for name in sorted(os.listdir(mdir)):
        mod_dir = os.path.join(mdir, name)
        if not valid_extension_path(mdir, name) or not os.path.isdir(mod_dir):
            continue
        entry = os.path.join(mod_dir, 'main.py')
        if not os.path.isfile(entry):
            continue
        meta = read_dict_assignment(entry, '__module_meta__')
        rt = runtime.get(name, {})
        result.append(
            {
                'name': name,
                'display_name': meta.get('name') or rt.get('display_name') or name,
                'description': meta.get('description') or rt.get('description', ''),
                'version': meta.get('version') or rt.get('version', '1.0.0'),
                'author': meta.get('author') or rt.get('author', ''),
                'enabled': rt.get('enabled', False),
                'persist_enabled': rt.get('persist_enabled', persist_map.get(name, False)),
                'error': rt.get('error'),
                'last_modified': datetime.fromtimestamp(os.path.getmtime(entry)).strftime('%Y-%m-%d %H:%M:%S'),
                'config_files': _extension_configs(mod_dir),
            }
        )
    return result


async def handle_scan_modules(request: web.Request):
    mm = get_mm()
    runtime = {m['name']: m for m in mm.list_modules()} if mm else {}
    modules = await asyncio.to_thread(_scan_modules, runtime)
    return web.json_response({'success': True, 'modules': modules})


async def handle_module_toggle(request: web.Request):
    body = await json_body(request)
    name = body.get('name', '')
    action = body.get('action', '')
    if action not in ('enable', 'disable') or not await run_sync(valid_extension_path, modules_dir(), name):
        return web.json_response({'success': False, 'message': '参数错误'}, status=400)
    mm = get_mm()
    if not mm or mm.closing:
        return web.json_response({'success': False, 'message': '模块管理器未就绪或正在关闭'}, status=503)
    try:
        async with _context.extension_lock(os.path.join(modules_dir(), name)):
            if mm is not get_mm() or mm.closing:
                return web.json_response({'success': False, 'message': '框架正在关闭'}, status=503)
            if action == 'enable':
                if not await mm.discover_module(name):
                    return web.json_response({'success': False, 'message': '未找到模块入口'}, status=404)
                ok = await mm.enable(name)
            else:
                ok = await mm.disable(name)
        if ok:
            verb = '开启' if action == 'enable' else '关闭'
            return web.json_response({'success': True, 'message': f'模块 {name} 已{verb}'})
        return web.json_response({'success': False, 'message': '操作失败'})
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=500)
