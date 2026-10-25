"""本地扩展卸载，与远程插件市场无关。"""

import asyncio
import os
import shutil

from aiohttp import web

from core.foundation.archives import is_within
from web.protocol import json_body
from web.tools._plugin_mgr.context import get_mm, get_pm, modules_dir, plugins_dir


def _remove_source(directory, keep_data):
    if not keep_data:
        shutil.rmtree(directory)
        return
    for item in os.scandir(directory):
        if item.name in {'config', 'data'}:
            continue
        if item.is_dir(follow_symlinks=False):
            shutil.rmtree(item.path)
        else:
            os.remove(item.path)


async def handle_uninstall(request: web.Request):
    body = await json_body(request)
    name = body.get('name', '')
    kind = body.get('type', 'plugin')
    if (not isinstance(name, str) or not name or name.startswith('.')
            or any(char in name for char in '/\\:\x00') or not isinstance(kind, str) or kind not in {'plugin', 'module'}):
        return web.json_response({'success': False, 'message': '无效扩展名称或类型'}, status=400)
    if kind == 'plugin' and name == 'system':
        return web.json_response({'success': False, 'message': '系统插件不可卸载'}, status=403)
    root = modules_dir() if kind == 'module' else plugins_dir()
    target = os.path.join(root, name)
    single = False
    if kind == 'plugin' and not os.path.isdir(target):
        target = os.path.join(root, 'alone', name + '.py')
        single = True
    if not is_within(root, target) or os.path.islink(target):
        return web.json_response({'success': False, 'message': '无效扩展路径'}, status=403)
    if not os.path.exists(target):
        return web.json_response({'success': False, 'message': '扩展不存在'}, status=404)
    try:
        if kind == 'module':
            manager = get_mm()
            if manager:
                await manager.disable(name)
        else:
            manager = get_pm()
            if manager:
                await manager.unload('alone' if single else name)
        if single:
            await asyncio.to_thread(os.remove, target)
        else:
            await asyncio.to_thread(_remove_source, target, body.get('keep_data', True) is not False)
        return web.json_response({'success': True, 'message': f'已卸载 {name}（保留配置与数据）' if body.get('keep_data', True) is not False else f'已卸载 {name}'})
    except Exception as error:
        return web.json_response({'success': False, 'message': f'卸载失败: {error}'}, status=500)
