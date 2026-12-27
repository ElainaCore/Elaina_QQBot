"""插件与模块配置文件处理器。"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
from pathlib import Path

import yaml
from aiohttp import web

from core.foundation.archives import is_within
from core.foundation.atomic import atomic_write_text
from core.foundation.tasks import finish_in_thread
from core.services.files import run_sync
from web.protocol import api_response, json_body
from web.tools._plugin_mgr import context

MAX_CONFIG_SIZE = 2 * 1024 * 1024


def _save_config_file(path: str, content: str) -> None:
    if os.path.isfile(path):
        shutil.copy2(path, path + '.backup')
    atomic_write_text(Path(path), content)


def _yaml_scalar(value):
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if not isinstance(value, str):
        return str(value)
    # 保留前导零以及 true、on 等字符串的类型，并正确转义引号和换行。
    return json.dumps(value, ensure_ascii=False)


def _rebuild_yaml(data, comments, prefix='', indent=0):
    if not isinstance(data, dict):
        return []
    output, padding = [], '  ' * indent
    for key, value in data.items():
        path = f'{prefix}.{key}' if prefix else key
        comment = comments.get(path, '')
        if isinstance(value, dict):
            if comment:
                output.append(f'{padding}# {comment}')
            output.append(f'{padding}{key}:')
            output.extend(_rebuild_yaml(value, comments, path, indent + 1))
        elif isinstance(value, list):
            if comment:
                output.append(f'{padding}# {comment}')
            if not value:
                output.append(f'{padding}{key}: []')
                continue
            output.append(f'{padding}{key}:')
            child_padding = '  ' * (indent + 1)
            for item in value:
                if isinstance(item, dict):
                    for index, (item_key, item_value) in enumerate(item.items()):
                        marker = '- ' if index == 0 else '  '
                        output.append(f'{child_padding}{marker}{item_key}: {_yaml_scalar(item_value)}')
                else:
                    output.append(f'{child_padding}- {_yaml_scalar(item)}')
        else:
            scalar = _yaml_scalar(value)
            output.append(f'{padding}{key}: {scalar}  # {comment}' if comment else f'{padding}{key}: {scalar}')
    return output


def _extract_yaml_comments(raw_text):
    comments: dict[str, str] = {}
    pending = None
    stack: list[tuple[int, str]] = []
    for line in raw_text.splitlines():
        stripped = line.rstrip()
        if not stripped:
            pending = None
            continue
        comment_match = re.match(r'^(\s*)#\s*(.*)', stripped)
        if comment_match:
            pending = comment_match.group(2).strip()
            continue
        key_match = re.match(r'^(\s*)([A-Za-z_][\w]*)\s*:', stripped)
        if not key_match:
            pending = None
            continue
        indentation, key = len(key_match.group(1)), key_match.group(2)
        while stack and stack[-1][0] >= indentation:
            stack.pop()
        inline_match = re.search(r'#\s*(.+)$', stripped)
        inline = inline_match.group(1).strip() if inline_match and ':' in stripped[: inline_match.start()] else ''
        comment = inline or pending or ''
        if comment:
            comments['.'.join([item[1] for item in stack] + [key])] = comment
        stack.append((indentation, key))
        pending = None
    return comments


async def handle_read_config(request: web.Request):
    body = await json_body(request)
    if not body.get('path'):
        return web.json_response({'success': False, 'message': '缺少路径'}, status=400)
    return await run_sync(_read_config, body['path'])


def _read_config(requested):
    path, error = context.validate_config_path(requested)
    if error is not None:
        return error
    if not os.path.isfile(path):
        return web.json_response({'success': False, 'message': '文件不存在'}, status=404)
    if os.path.getsize(path) > MAX_CONFIG_SIZE:
        return web.json_response({'success': False, 'message': '配置文件超过 2 MB 限制'}, status=413)
    fmt = context.detect_config_format(os.path.splitext(path)[1].lower())
    raw = Path(path).read_text(encoding='utf-8')
    parsed, comments = None, {}
    if fmt == 'yaml':
        with contextlib.suppress(Exception):
            parsed = yaml.safe_load(raw)
            comments = _extract_yaml_comments(raw)
    elif fmt == 'json':
        with contextlib.suppress(Exception):
            parsed = json.loads(raw)
    return api_response(
        {
            'success': True,
            'format': fmt,
            'raw': raw,
            'parsed': parsed,
            'comments': comments,
            'filename': os.path.basename(path),
        }
    )


def _config_root(path):
    root = os.path.realpath(context.modules_dir())
    module = is_within(root, path)
    if not module:
        root = os.path.realpath(context.plugins_dir())
    return root, module, os.path.relpath(path, root).split(os.sep)[0]


async def handle_save_config(request: web.Request):
    body = await json_body(request)
    content, fmt = body.get('content'), body.get('format', 'raw')
    if not body.get('path') or not isinstance(content, str):
        return web.json_response({'success': False, 'message': '缺少参数'}, status=400)
    if len(content.encode('utf-8')) > MAX_CONFIG_SIZE:
        return web.json_response({'success': False, 'message': '配置文件超过 2 MB 限制'}, status=413)
    path, error = await run_sync(context.validate_config_path, body['path'])
    if error is not None:
        return error
    if context.detect_config_format(os.path.splitext(path)[1].lower()) != fmt:
        return web.json_response({'success': False, 'message': '文件扩展名与配置格式不匹配'}, status=400)
    root, module, name = await run_sync(_config_root, path)
    manager = context.get_mm() if module else None
    async with context.extension_lock(os.path.join(root, name)):
        if manager and (manager is not context.get_mm() or manager.closing):
            return web.json_response({'success': False, 'message': '框架正在关闭'}, status=503)
        if not await run_sync(is_within, root, path):
            return web.json_response({'success': False, 'message': '无效配置路径'}, status=403)
        return await _save_config(path, content, fmt, manager, name)


def _validate_and_save(path, content, fmt):
    if fmt == 'yaml':
        try:
            parsed = yaml.safe_load(content)
        except Exception as exc:
            return web.json_response({'success': False, 'message': f'YAML 格式错误: {exc}'}, status=400)
        if isinstance(parsed, dict) and os.path.isfile(path):
            with contextlib.suppress(Exception):
                comments = _extract_yaml_comments(Path(path).read_text(encoding='utf-8'))
                if comments:
                    rebuilt = '\n'.join(_rebuild_yaml(parsed, comments)) + '\n'
                    if yaml.safe_load(rebuilt) == parsed:
                        content = rebuilt
    elif fmt == 'json':
        try:
            parsed_json = json.loads(content)
            content = json.dumps(parsed_json, ensure_ascii=False, indent=2)
        except Exception as exc:
            return web.json_response({'success': False, 'message': f'JSON 格式错误: {exc}'}, status=400)
    else:
        return web.json_response({'success': False, 'message': '不支持的配置格式'}, status=400)

    _save_config_file(path, content)
    return None


async def _save_config(path, content, fmt, manager, name):
    error = await finish_in_thread(_validate_and_save, path, content, fmt)
    if error is not None:
        return error

    message = '配置已保存'
    if manager and manager.is_enabled(name):
        if not await manager.reload(name, only_if_enabled=True):
            return web.json_response({'success': False, 'saved': True, 'message': f'配置已保存，但模块 {name} 未能重载，请检查日志'}, status=409)
        message = f'配置已保存，模块 {name} 已重载'
    return web.json_response({'success': True, 'message': message})
