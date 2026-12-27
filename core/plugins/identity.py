"""插件开关、账号绑定和面板共用的入口与子模块标识。"""

_ENTRY_MODULE = 'main'
ENTRY_FILE = f'{_ENTRY_MODULE}.py'


def plugin_key(name: str) -> str:
    """文件键保留相对路径并去掉 .py，入口和子模块都能独立绑定账号。"""
    folder, _, filename = name.partition('/')
    stem = filename.removesuffix('.py')
    return f'{folder}/{stem}' if stem else folder


def plugin_switch_key(name: str) -> str:
    """旧面板使用“目录/main”表示整个插件的开关。"""
    key = plugin_key(name)
    folder, _, stem = key.partition('/')
    return folder if stem == _ENTRY_MODULE else key


def submodule_from_name(module: str, plugin_name: str) -> str:
    """加载器把 main.py 作为包本身导入，注册回调时恢复其文件标识。"""
    package = f'plugins.{plugin_name}'
    if module == package:
        return _ENTRY_MODULE
    prefix = package + '.'
    if not module.startswith(prefix):
        return ''
    return module[len(prefix) :].replace('.', '/')


def callback_submodule(func, plugin_name: str) -> str:
    return submodule_from_name(str(getattr(func, '__module__', '') or ''), plugin_name)
