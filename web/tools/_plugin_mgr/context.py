"""插件管理处理器共享的运行时上下文。"""

import asyncio
import os
from pathlib import Path
from weakref import WeakValueDictionary

from aiohttp import web

from core.foundation.archives import is_within
from core.foundation.python_source import valid_extension_path
from core.plugins.identity import ENTRY_FILE

_app = None
_base_dir = ''
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def extension_lock(directory):
    """同一个扩展的面板写操作串行，空闲后释放锁。"""
    key = os.path.normcase(os.path.abspath(directory))
    return _locks.setdefault(key, asyncio.Lock())


def set_context(app_instance, base_dir: str) -> None:
    global _app, _base_dir
    _app = app_instance
    _base_dir = base_dir


def get_pm():
    return getattr(_app, 'plugin_manager', None) if _app else None


def get_mm():
    return getattr(_app, 'module_manager', None) if _app else None


def plugins_dir() -> str:
    return os.path.join(_base_dir, 'plugins')


def plugin_source_parts(directory: str, filename: str) -> tuple[str, str]:
    """嵌套目录下的子模块使用所属插件的入口和写锁。"""
    name, _, subdir = directory.replace('\\', '/').partition('/')
    return name, os.path.join(subdir, filename)


def plugin_source_target(root: str, directory: str, filename: str) -> Path:
    """新插件必须先有入口。已有入口的插件可以继续添加独立的子模块。"""
    if not valid_extension_path(root, directory):
        raise PermissionError('无效插件目录')
    folder = Path(root) / directory
    entry = folder / ENTRY_FILE
    requested = folder / filename
    if not is_within(str(folder), str(requested)) or not is_within(str(folder), str(entry)):
        raise PermissionError('无效插件文件名')
    return requested if entry.is_file() else entry


def modules_dir() -> str:
    return os.path.join(_base_dir, 'modules')


def validate_path(rel_or_abs, root):
    root_abs = os.path.abspath(root)
    candidate = rel_or_abs
    if not os.path.isabs(candidate):
        candidate = (
            os.path.join(root, candidate)
            if not candidate.startswith(os.path.basename(root))
            else os.path.join(_base_dir, candidate)
        )
    absolute_path = os.path.abspath(candidate)
    if not is_within(root_abs, absolute_path):
        return False, ''
    return True, absolute_path


def validate_config_path(rel_or_abs):
    for root in (plugins_dir(), modules_dir()):
        valid, absolute_path = validate_path(rel_or_abs, root)
        if valid:
            return absolute_path, None
    return '', web.json_response({'success': False, 'message': '无效路径'}, status=403)


def detect_config_format(extension):
    if extension in ('.yaml', '.yml'):
        return 'yaml'
    if extension == '.json':
        return 'json'
    return 'raw'
