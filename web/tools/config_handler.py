"""配置文件管理 — settings.yaml 读写 (OneBot)"""

import json
import logging
import math
import os

import yaml
from aiohttp import web

from core.services.files import read_text, run_sync
from web.protocol import error, json_body, ok

log = logging.getLogger('ElainaQQ.web.config')
_base_dir = ''
_app = None


def set_context(app_instance, base_dir: str):
    global _app, _base_dir
    _app = app_instance
    _base_dir = base_dir


def _config_dir():
    return os.path.join(_base_dir, 'config')


def _public_settings(parsed: dict) -> dict:
    """返回不含密码摘要和 API 密钥的表单配置快照。"""
    # YAML 日期等扩展标量仅在表单中转换为字符串，源码仍保持原样。
    try:
        result = json.loads(json.dumps(parsed, ensure_ascii=False, default=str, allow_nan=False)) if isinstance(parsed, dict) else {}
    except (ValueError, TypeError, RecursionError):
        return {}
    web_settings = result.get('web')
    if isinstance(web_settings, dict):
        web_settings.pop('admin_password', None)
        web_settings.setdefault('get_recent_contact_enabled', True)
    if isinstance(result.get('qlinux'), dict):
        result['qlinux'].pop('sign_server', None)
    # 可视化面板的布尔开关用 !!value 渲染；键缺失会显示为关，
    embedded = result.setdefault('embedded_qq', {})
    if not isinstance(embedded, dict):
        result['embedded_qq'] = embedded = {}
    embedded.setdefault('self_message_enabled', True)
    embedded.setdefault('windows_hook_launch', False)
    return result


def _set_path(target: dict, path: str, value):
    parts = [part for part in str(path).split('.') if part]
    if len(parts) != 2 or parts[0] not in {'server', 'web', 'owner', 'embedded_qq', 'qlinux', 'logging', 'events', 'pip'}:
        raise ValueError(f'不允许修改配置项: {path}')
    section, key = parts
    target.setdefault(section, {})
    if not isinstance(target[section], dict):
        target[section] = {}
    allowed = {
        'server': {'host', 'port'},
        'web': {'trust_forwarded_headers', 'trusted_proxies', 'framework_name', 'favicon_url', 'get_recent_contact_enabled'},
        'owner': {'ids'},
        'qlinux': {'enabled', 'sign_server', 'sign_health_path', 'resume_on_disconnect'},
        'embedded_qq': {'enabled', 'bridge_port_start', 'command', 'qq_path', 'linux_runtime', 'windows_hook_launch', 'packet_backend', 'packet_verbose', 'packet_o3_hook', 'data_dir', 'headless', 'single_process', 'rss_target_mb', 'swap_reclaim', 'self_message_enabled'},
        'events': {
            'max_concurrency', 'max_pending', 'max_pending_per_session', 'max_pending_bytes',
            'ws_max_buffered', 'ws_buffer_bytes', 'ws_spool_bytes', 'ws_reply_reserve_bytes',
        },
        'logging': {'dir', 'insert_interval', 'max_batch_size', 'max_queue_entries', 'max_queue_bytes', 'retention_days', 'wal_mode'},
        'pip': {'auto_install', 'mirror'},
    }
    if key not in allowed[section]:
        raise ValueError(f'不允许修改配置项: {path}')

    boolean_fields = {
        ('web', 'trust_forwarded_headers'),
        ('web', 'get_recent_contact_enabled'),
        ('embedded_qq', 'enabled'),
        ('qlinux', 'enabled'),
        ('qlinux', 'resume_on_disconnect'),
        ('embedded_qq', 'packet_verbose'),
        ('embedded_qq', 'packet_o3_hook'),
        ('embedded_qq', 'headless'),
        ('embedded_qq', 'single_process'),
        ('embedded_qq', 'swap_reclaim'),
        ('embedded_qq', 'self_message_enabled'),
        ('embedded_qq', 'windows_hook_launch'),
        ('logging', 'wal_mode'),
        ('pip', 'auto_install'),
    }
    integer_fields = {
        ('server', 'port'),
        ('embedded_qq', 'bridge_port_start'),
        ('embedded_qq', 'rss_target_mb'),
        ('logging', 'max_batch_size'),
        ('logging', 'max_queue_entries'),
        ('logging', 'max_queue_bytes'),
        ('events', 'max_pending_bytes'),
        ('events', 'max_concurrency'),
        ('events', 'max_pending'),
        ('events', 'max_pending_per_session'),
        ('events', 'ws_max_buffered'),
        ('events', 'ws_buffer_bytes'),
        ('events', 'ws_spool_bytes'),
        ('events', 'ws_reply_reserve_bytes'),
        ('logging', 'retention_days'),
    }
    number_fields = {
        ('logging', 'insert_interval'),
    }
    string_fields = {
        ('server', 'host'),
        ('web', 'framework_name'),
        ('web', 'favicon_url'),
        ('embedded_qq', 'command'),
        ('qlinux', 'sign_server'),
        ('qlinux', 'sign_health_path'),
        ('embedded_qq', 'qq_path'),
        ('embedded_qq', 'linux_runtime'),
        ('embedded_qq', 'packet_backend'),
        ('embedded_qq', 'data_dir'),
        ('logging', 'dir'),
        ('pip', 'mirror'),
    }
    if (section, key) in boolean_fields:
        if not isinstance(value, bool):
            raise ValueError(f'{path} 必须是布尔值')
    elif (section, key) in integer_fields:
        if isinstance(value, bool):
            raise ValueError(f'{path} 必须是整数')
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f'{path} 必须是整数')
        value = int(value)
    elif (section, key) in number_fields:
        if isinstance(value, bool):
            raise ValueError(f'{path} 必须是数字')
        value = float(value)
        if not math.isfinite(value):
            raise ValueError(f'{path} 必须是有限数值')
    elif (section, key) == ('web', 'trusted_proxies'):
        if not isinstance(value, (str, list)):
            raise ValueError(f'{path} 必须是逗号分隔字符串或数组')
        if isinstance(value, list):
            if len(value) > 32 or any(not isinstance(item, str) or len(item) > 128 for item in value):
                raise ValueError(f'{path} 数量或长度超限')
            value = [item.strip() for item in value if item.strip()]
        else:
            value = value.strip()
    elif (section, key) in string_fields and not isinstance(value, str):
        raise ValueError(f'{path} 必须是字符串')

    if section == 'server' and key == 'port' and not 1 <= value <= 65535:
        raise ValueError('服务端口必须在 1-65535 之间')
    if section == 'embedded_qq' and key == 'bridge_port_start' and not 1 <= value <= 65535:
        raise ValueError('账号服务端口必须在 1-65535 之间')
    positive_integer_fields = {
        ('events', 'ws_max_buffered'),
        ('events', 'ws_buffer_bytes'),
        ('events', 'ws_spool_bytes'),
        ('events', 'ws_reply_reserve_bytes'),
        ('logging', 'max_batch_size'),
        ('logging', 'max_queue_entries'),
        ('logging', 'max_queue_bytes'),
        ('events', 'max_pending_bytes'),
        ('events', 'max_concurrency'),
        ('events', 'max_pending'),
        ('logging', 'retention_days'),
    }
    if (section, key) in {('embedded_qq', 'rss_target_mb'), ('events', 'max_pending_per_session')} and value < 0:
        raise ValueError(f'{path} 不能小于 0')
    if (section, key) in positive_integer_fields and value < 1:
        raise ValueError(f'{path} 必须大于 0')
    if (section, key) in number_fields and value < 0:
        raise ValueError(f'{path} 不能小于 0')
    if section == 'owner' and key == 'ids':
        if not isinstance(value, list):
            raise ValueError('主人 QQ 列表必须是数组')
        value = [str(item).strip() for item in value if str(item).strip()]
    if section == 'web' and key == 'favicon_url':
        value = str(value).strip()
    if section == 'qlinux' and key in {'sign_server', 'sign_health_path'}:
        from core.runtime.qlinux.signing import SignService

        value = value.strip()
        if key == 'sign_health_path':
            SignService.health_path(value)
        elif value:
            SignService.parse(value, target[section].get('sign_health_path', 'health'))
    target[section][key] = value


async def _write_settings(update: dict | str) -> dict:
    from core.foundation.config import cfg

    if isinstance(update, str):
        return await cfg.set_text_async('settings', update, backup=True)

    def apply_patch(parsed: dict) -> None:
        for key, value in update.items():
            _set_path(parsed, key, value)

    return await cfg.update_file_async('settings', apply_patch, backup=True)


async def _save_settings(update: dict | str):
    try:
        parsed = await _write_settings(update)
    except FileNotFoundError:
        return error('settings.yaml 不存在', status=404)
    except (TypeError, ValueError, OverflowError, yaml.YAMLError) as exc:
        return error(str(exc), status=400)
    except OSError:
        return error('配置写入失败，原配置已保留', status=500)

    try:
        applied = await _app.apply_config('settings') if _app else {'restart_required': []}
    except Exception:
        log.exception('settings.yaml 已保存，但热加载失败')
        return error('配置已保存，但热加载失败，请检查框架日志', status=500, saved=True)
    restart_required = applied.get('restart_required', [])
    message = '配置已保存；部分字段需重启生效' if restart_required else '配置已保存并应用'
    return ok(message=message, restart_required=restart_required, values=await run_sync(_public_settings, parsed))


async def handle_get_config(request: web.Request):
    path = os.path.join(_config_dir(), 'settings.yaml')
    try:
        raw = await read_text(path)
    except FileNotFoundError:
        return ok(settings='', values={})
    try:
        # 可视化表单与源码使用同一份文件快照。
        parsed = await run_sync(yaml.safe_load, raw)
        values = await run_sync(_public_settings, parsed)
    except (yaml.YAMLError, RecursionError):
        values = {}
    return ok(settings=raw, values=values)


async def handle_save_visual_config(request: web.Request):
    body = await json_body(request)
    patch = body.get('patch')
    if not isinstance(patch, dict):
        return error('可视化配置必须是对象')
    return await _save_settings(patch)


async def handle_save_config(request: web.Request):
    body = await json_body(request)
    if body.get('file') != 'settings':
        return error('无效的配置文件名')
    content = body.get('content')
    if not isinstance(content, str) or not content.strip():
        return error('配置内容必须是非空字符串')
    return await _save_settings(content)
