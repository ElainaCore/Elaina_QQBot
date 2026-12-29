"""YAML 配置管理器，提供快照读取、原子保存和热加载。"""

import asyncio
import copy
import inspect
import logging
import math
import os
import secrets
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from core.foundation.atomic import atomic_write_text
from core.foundation.tasks import finish_in_thread, invoke_callback

log = logging.getLogger('ElainaQQ.config')

FileVersion = tuple[int, int]


def _validate_config(name: str, data: dict) -> None:
    """在替换文件或热更新组件前检查启动和重载需要的字段，允许自定义配置项。"""
    if name == 'connections':
        connections = data.get('connections', [])
        if connections is None:
            return
        if not isinstance(connections, list) or any(not isinstance(item, dict) for item in connections):
            raise ValueError('connections 必须是连接对象数组')
        return
    if name != 'settings':
        return
    for section in ('server', 'web', 'owner', 'embedded_qq', 'qlinux', 'logging', 'events'):
        if section in data and data[section] is not None and not isinstance(data[section], dict):
            raise ValueError(f'{section} 必须是对象')
    for section, field in (('owner', 'ids'), ('embedded_qq', 'accounts')):
        value = (data.get(section) or {}).get(field)
        if value is not None and not isinstance(value, list):
            raise ValueError(f'{section}.{field} 必须是数组')
    for section, field in (('server', 'port'), ('embedded_qq', 'bridge_port_start')):
        value = (data.get(section) or {}).get(field)
        if isinstance(value, str) and value.strip().isdecimal():
            value = int(value)
        if value is not None and (type(value) is not int or not 1 <= value <= 65535):
            raise ValueError(f'{section}.{field} 必须是 1-65535 之间的整数')
    runtime = (data.get('embedded_qq') or {}).get('linux_runtime', 'auto')
    if runtime not in ('auto', 'builtin', 'node', 'electron'):
        raise ValueError('embedded_qq.linux_runtime 仅支持 auto、builtin、node 或 electron')
    recent_contact_enabled = (data.get('web') or {}).get('get_recent_contact_enabled')
    if recent_contact_enabled is not None and not isinstance(recent_contact_enabled, bool):
        raise ValueError('web.get_recent_contact_enabled 必须是布尔值')
    for section, field in (
        ('events', 'max_concurrency'), ('events', 'max_pending'), ('events', 'max_pending_per_session'),
        ('events', 'max_pending_bytes'), ('logging', 'max_queue_bytes'),
        ('events', 'ws_max_buffered'), ('events', 'ws_buffer_bytes'),
        ('events', 'ws_spool_bytes'), ('events', 'ws_reply_reserve_bytes'),
    ):
        value = (data.get(section) or {}).get(field, 1)
        if isinstance(value, str) and value.strip().isdecimal():
            value = int(value)
        if field == 'max_pending_per_session' and type(value) is int and value == 0:
            continue
        if type(value) is not int or value < 1:
            expected = '非负整数' if field == 'max_pending_per_session' else '正整数'
            raise ValueError(f'{section}.{field} 必须为{expected}')
    logging_config = data.get('logging') or {}
    if 'dir' in logging_config and not isinstance(logging_config['dir'], str):
        raise ValueError('logging.dir 必须是字符串')
    for field in ('max_batch_size', 'max_queue_entries', 'retention_days'):
        value = logging_config.get(field, 0)
        if isinstance(value, str) and value.strip().isdecimal():
            value = int(value)
        if type(value) is not int:
            raise ValueError(f'logging.{field} 必须是整数')
    interval = logging_config.get('insert_interval', 2)
    if isinstance(interval, str):
        interval = float(interval)
    if isinstance(interval, bool) or not isinstance(interval, (float, int)) or not math.isfinite(interval) or interval < 0:
        raise ValueError('logging.insert_interval 必须是非负有限数值')


class Config:
    """写入与重载串行执行，读者始终能看到最近一次完整发布的配置。"""

    def __init__(self):
        self._config_dir = ''
        self._data: dict[str, dict] = {}
        self._versions: dict[Path, FileVersion] = {}
        self._lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._callbacks: dict[str, list] = {}

    def init(self, config_dir: str):
        """初始化配置目录，加载所有 yaml 文件。"""
        with self._write_lock:
            os.makedirs(config_dir, exist_ok=True)
            with self._lock:
                self._config_dir = config_dir
                self._data.clear()
                self._versions.clear()
            self._ensure_defaults()
            if 'settings' not in self._load_all():
                raise ValueError('无法加载 settings.yaml，请修正配置后重新启动')

    async def init_async(self, config_dir: str) -> None:
        await finish_in_thread(self.init, config_dir)

    def _path(self, name: str) -> Path:
        return Path(self._config_dir) / f'{name}.yaml'

    def _ensure_defaults(self):
        """首次启动直接写入带随机管理密码的完整配置。"""
        for name in ('settings', 'connections'):
            target = self._path(name)
            if target.is_file():
                continue
            example = target.with_suffix('.example.yaml')
            if not example.is_file():
                example = Path(__file__).resolve().parents[2] / 'config' / example.name
            if not example.is_file():
                continue
            content = example.read_text(encoding='utf-8')
            marker = 'admin_password: ""'
            generate_password = name == 'settings' and marker in content
            if generate_password:
                content = content.replace(marker, f'admin_password: "{secrets.token_urlsafe(18)}"', 1)
            atomic_write_text(target, content)
            if generate_password:
                log.warning('首次管理密码已生成，请查看 config/settings.yaml')

    def _load_all(self):
        if not os.path.isdir(self._config_dir):
            return []
        return [
            fname[:-5]
            for fname in os.listdir(self._config_dir)
            if fname.endswith('.yaml') and not fname.endswith('.example.yaml') and self._load_file(fname[:-5])
        ]

    @staticmethod
    def _parse(content: str) -> dict:
        data = yaml.safe_load(content)
        if not isinstance(data, dict):
            raise ValueError('YAML 根节点必须是对象')
        return data

    def _publish(self, name: str, data: dict, stat: os.stat_result):
        with self._lock:
            self._data[name] = data
            self._versions[self._path(name)] = (stat.st_mtime_ns, stat.st_size)

    def loaded_version(self, name: str) -> FileVersion | None:
        """返回对应内存快照的文件版本，供监视器识别应用期间的再次修改。"""
        with self._lock:
            return self._versions.get(self._path(name))

    def _load_file(self, name: str):
        try:
            with self._write_lock, self._path(name).open(encoding='utf-8') as file:
                stat = os.fstat(file.fileno())
                data = self._parse(file.read())
                _validate_config(name, data)
                self._publish(name, data, stat)
            return True
        except FileNotFoundError:
            return False
        except Exception as error:
            log.error('加载配置失败 [%s]: %s', name, error)
            return False

    def _reload_files(self, name: str | None) -> list[str]:
        if name:
            return [name] if self._load_file(name) else []
        return self._load_all()

    def reload(self, name: str | None = None):
        """解析成功后才替换内存快照并通知订阅者。"""
        loaded_names = self._reload_files(name)
        for loaded_name in loaded_names:
            self._fire_callbacks(loaded_name)
        return bool(loaded_names)

    async def reload_async(self, name: str | None = None) -> bool:
        loaded_names = await finish_in_thread(self._reload_files, name)
        for loaded_name in loaded_names:
            await self._fire_callbacks_async(loaded_name)
        return bool(loaded_names)

    def get(self, file: str, key: str, default: Any = None) -> Any:
        """获取配置值，支持点号路径，不向调用方暴露可变对象。"""
        with self._lock:
            data: Any = self._data.get(file)
        if not key:
            return copy.deepcopy(data) if data else default
        for part in key.split('.'):
            if not isinstance(data, dict) or (data := data.get(part)) is None:
                return default
        return copy.deepcopy(data) if isinstance(data, (dict, list, set)) else data

    @staticmethod
    def _set_key(key: str, value: Any) -> Callable[[dict], None]:
        def change(target: dict) -> None:
            *parents, leaf = key.split('.')
            for part in parents:
                if not isinstance(target.get(part), dict):
                    target[part] = {}
                target = target[part]
            target[leaf] = value

        return change

    def set_value(self, file: str, key: str, value: Any):
        """更新一个配置项，保留尚未热加载的其他文件修改。"""
        self.update_file(file, self._set_key(key, value), create=True)

    async def set_value_async(self, file: str, key: str, value: Any) -> None:
        await self.update_file_async(file, self._set_key(key, value), create=True)

    def _save_file(self, name: str, data: dict, content: str, backup: str | None = None) -> None:
        """调用方持有写锁。写入失败时向上抛错，保留旧快照且不触发回调。"""
        _validate_config(name, data)
        path = self._path(name)
        if backup is not None:
            atomic_write_text(path.with_suffix('.yaml.bak'), backup)
        stat = atomic_write_text(path, content)
        self._publish(name, data, stat)

    def update_file(self, name: str, change: Callable[[dict], None], *, backup: bool = False, create: bool = False) -> dict:
        data = self._update_file(name, change, backup=backup, create=create)
        self._fire_callbacks(name)
        return data

    async def update_file_async(self, name: str, change: Callable[[dict], None], *, backup: bool = False, create: bool = False) -> dict:
        """同步修改函数在写入线程内运行。订阅者在释放写锁后依次执行。"""
        data = await finish_in_thread(self._update_file, name, change, backup=backup, create=create)
        await self._fire_callbacks_async(name)
        return data

    def _update_file(self, name: str, change: Callable[[dict], object], *, backup: bool, create: bool) -> dict:
        """在同一写锁内读取最新文件、修改副本并保存，避免并发局部更新相互覆盖。"""
        with self._write_lock:
            try:
                original = self._path(name).read_text(encoding='utf-8')
            except FileNotFoundError:
                if not create:
                    raise
                original = None
            data = self._parse(original) if original is not None else self.get_raw(name)
            result = change(data)
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError('配置修改函数必须同步修改传入的副本')
            snapshot = copy.deepcopy(data)
            content = yaml.safe_dump(snapshot, allow_unicode=True, sort_keys=False)
            self._save_file(name, snapshot, content, original if backup else None)
        return data

    def set_text(self, name: str, content: str, *, backup: bool = False) -> dict:
        data = self._set_text(name, content, backup=backup)
        self._fire_callbacks(name)
        return data

    async def set_text_async(self, name: str, content: str, *, backup: bool = False) -> dict:
        data = await finish_in_thread(self._set_text, name, content, backup=backup)
        await self._fire_callbacks_async(name)
        return data

    def _set_text(self, name: str, content: str, *, backup: bool) -> dict:
        """保存完整 YAML，保留源码编辑器中的注释和排版。"""
        data = self._parse(content)
        with self._write_lock:
            path = self._path(name)
            original = path.read_text(encoding='utf-8') if backup and path.is_file() else None
            self._save_file(name, data, content, original)
        return copy.deepcopy(data)

    def on_change(self, file: str, callback):
        """异步订阅者需配合异步保存和重载接口使用。"""
        with self._lock:
            self._callbacks.setdefault(file, []).append(callback)

    def _subscribers(self, file: str) -> tuple:
        with self._lock:
            return tuple(self._callbacks.get(file, ()))

    def _fire_callbacks(self, file: str):
        for cb in self._subscribers(file):
            try:
                result = cb()
                if inspect.isawaitable(result):
                    if inspect.iscoroutine(result):
                        result.close()
                    raise TypeError('异步配置回调需要使用 *_async 保存或重载')
            except Exception as error:
                log.warning('配置回调异常 [%s]: %s', file, error)

    async def _fire_callbacks_async(self, file: str) -> None:
        for cb in self._subscribers(file):
            try:
                await invoke_callback(cb)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
                log.warning('配置回调的子任务已取消 [%s]', file)
            except Exception as error:
                log.warning('配置回调异常 [%s]: %s', file, error)

    def get_raw(self, file: str) -> dict:
        """获得可独立修改的完整配置快照。"""
        return self.get(file, '', {})

    def set_raw(self, file: str, data: dict):
        """设置文件完整配置。"""
        self.set_text(file, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

    async def set_raw_async(self, file: str, data: dict) -> None:
        def save() -> None:
            self._set_text(file, yaml.safe_dump(data, allow_unicode=True, sort_keys=False), backup=False)

        await finish_in_thread(save)
        await self._fire_callbacks_async(file)


cfg = Config()
