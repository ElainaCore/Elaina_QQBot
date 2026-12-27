"""插件和模块共用的静态源码检查。"""

import ast
import contextlib
import importlib.util
import os

from core.foundation.archives import is_within


def valid_extension_path(root, name):
    """扩展名只能指向根目录内的一个子目录。"""
    if not isinstance(name, str) or not name or name.startswith(('_', '.')) or any(c in name for c in '/\\:\x00'):
        return False
    path = os.path.join(root, name)
    if os.path.islink(path) or (hasattr(os.path, 'isjunction') and os.path.isjunction(path)):
        return False
    return is_within(root, path)


def read_dict_assignment(path, key):
    """读取模块顶层的字典常量，不执行扩展代码。"""
    try:
        with open(path, 'rb') as source:
            tree = ast.parse(source.read(), filename=path)
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
            elif isinstance(node, ast.AnnAssign):
                target = node.target
            else:
                continue
            if isinstance(target, ast.Name) and target.id == key and node.value is not None:
                value = ast.literal_eval(node.value)
                return value if isinstance(value, dict) else {}
    except (OSError, SyntaxError, ValueError, TypeError, RecursionError):
        pass
    return {}


def clear_bytecode_cache(directory):
    """避免同一秒内同长度源码修改命中旧的字节码。"""
    importlib.invalidate_caches()
    for root, dirs, files in os.walk(directory):
        dirs[:] = [item for item in dirs if item != '__pycache__' and not item.startswith('.')]
        for filename in files:
            if filename.endswith('.py'):
                with contextlib.suppress(OSError):
                    os.remove(importlib.util.cache_from_source(os.path.join(root, filename)))
