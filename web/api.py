"""Web 面板 API 路由"""

import asyncio
import hmac
import logging

from aiohttp import web

import web.auth as auth
import web.ws as panel_ws
from web.protocol import error, json_body, ok
from web.tools import (
    bots,
    config_handler,
    database,
    logs,
    messages,
    onebot_conn,
    plugin_mgr,
    processes,
    qlinux,
    qq_versions,
    system,
    update,
)

log = logging.getLogger('ElainaQQ.web.api')

_app = None
_base_dir = ''


def get_routes() -> list:
    """返回所有 API 路由"""
    _ = auth.require_auth
    return [
        # ── 鉴权 ──
        web.post('/api/auth/login', handle_login),
        web.post('/api/auth/logout', _(handle_auth_logout)),
        web.get('/api/auth/check', _(handle_auth_check)),
        web.get('/api/auth/password-status', _(handle_password_status)),
        web.post('/api/auth/change-password', _(handle_change_password)),
        # ── 机器人 ──
        web.get('/api/bots', _(bots.handle_get_bots)),
        web.post('/api/bots/toggle', _(bots.handle_toggle_bot)),
        web.post('/api/embedded/bots', _(bots.handle_create_embedded_bot)),
        web.post('/api/embedded/version', _(bots.handle_set_embedded_version)),
        web.post('/api/embedded/quick-login', _(bots.handle_set_embedded_quick_login)),
        web.post('/api/embedded/start', _(bots.handle_start_embedded_bot)),
        web.post('/api/embedded/stop', _(bots.handle_stop_embedded_bot)),
        web.post('/api/embedded/delete', _(bots.handle_delete_embedded_bot)),
        web.post('/api/embedded/qr/refresh', _(bots.handle_refresh_embedded_qr)),
        web.get('/api/embedded/status', _(bots.handle_get_embedded_status)),
        web.get('/api/processes', _(processes.handle_get_processes)),
        web.post('/api/processes/{pid}/load', _(processes.handle_load_process)),
        web.post('/api/processes/{pid}/inject', _(processes.handle_inject_process)),
        web.post('/api/processes/{pid}/unload', _(processes.handle_unload_process)),
        web.post('/api/processes/{pid}/refresh', _(processes.handle_refresh_process)),
        # 兼容旧版 WebUI；attach 是用户触发的“QQ 注入”，不会启动或重启 QQ。
        web.post('/api/processes/{pid}/attach', _(processes.handle_attach_process)),
        web.post('/api/processes/{pid}/detach', _(processes.handle_detach_process)),
        web.get('/api/processes/hook-status', _(processes.handle_hook_status)),
        web.post('/api/embedded/events', handle_embedded_event),
        web.get('/api/embedded/control/poll', handle_embedded_control_poll),
        web.post('/api/embedded/control/result', handle_embedded_control_result),
        # ── QLinux (Lagrange) 渠道 ──
        web.get('/api/qlinux/accounts', _(qlinux.handle_qlinux_accounts)),
        web.post('/api/qlinux/create', _(qlinux.handle_qlinux_create)),
        web.post('/api/qlinux/login/qr', _(qlinux.handle_qlinux_login_qr)),
        web.post('/api/qlinux/login/password', _(qlinux.handle_qlinux_login_password)),
        web.get('/api/qlinux/qr', _(qlinux.handle_qlinux_qr)),
        web.post('/api/qlinux/submit', _(qlinux.handle_qlinux_submit)),
        web.post('/api/qlinux/stop', _(qlinux.handle_qlinux_stop)),
        web.post('/api/qlinux/delete', _(qlinux.handle_qlinux_delete)),
        # ── QQ 版本管理 ──
        web.get('/api/qq/versions', _(qq_versions.handle_list_versions)),
        web.get('/api/qq/status', _(qq_versions.handle_get_status)),
        web.get('/api/qq/progress', _(qq_versions.handle_get_progress)),
        web.post('/api/qq/download', _(qq_versions.handle_download_qq)),
        web.post('/api/qq/install', _(qq_versions.handle_install_qq)),
        web.post('/api/qq/uninstall', _(qq_versions.handle_uninstall_qq)),
        web.post('/api/qq/cleanup', _(qq_versions.handle_cleanup_qq)),
        web.get('/api/qq/detect', _(qq_versions.handle_detect_qq)),
        # ── 系统信息 ──
        web.get('/api/system/info', _(system.handle_system_info)),
        web.get('/api/system/dependencies', _(system.handle_dependencies)),
        # ── 日志 (具体路径必须在 {log_type} 之前) ──
        web.get('/api/logs/recent', _(logs.handle_recent_logs)),
        web.get('/api/logs/login', _(logs.handle_get_login_logs)),
        web.post('/api/logs/unban', _(logs.handle_unban_ip)),
        web.post('/api/logs/delete-ip', _(logs.handle_delete_ip)),
        web.get('/api/logs/{log_type}', _(logs.handle_get_logs)),
        # ── 插件文件管理 ──
        web.get('/api/plugins/scan', _(plugin_mgr.handle_scan_plugins)),
        web.get('/api/plugins/scan-dirs', _(plugin_mgr.handle_scan_plugin_dirs)),
        web.post('/api/plugins/toggle', _(plugin_mgr.handle_toggle_plugin)),
        web.post('/api/plugins/read', _(plugin_mgr.handle_read_plugin)),
        web.post('/api/plugins/save', _(plugin_mgr.handle_save_plugin)),
        web.post('/api/plugins/create', _(plugin_mgr.handle_create_plugin)),
        web.post('/api/plugins/create-folder', _(plugin_mgr.handle_create_folder)),
        web.get('/api/plugins/folders', _(plugin_mgr.handle_get_folders)),
        web.post('/api/plugins/upload', _(plugin_mgr.handle_upload_plugin)),
        web.post('/api/plugins/reload', _(plugin_mgr.handle_reload_plugin)),
        web.post('/api/plugins/uninstall', _(plugin_mgr.handle_uninstall)),
        web.post('/api/plugins/config-files', _(plugin_mgr.handle_plugin_config_files)),
        web.get('/api/plugins/bots', _(plugin_mgr.handle_get_plugin_bots)),
        web.post('/api/plugins/bots', _(plugin_mgr.handle_set_plugin_bots)),
        # ── 模块管理 ──
        web.get('/api/modules/scan', _(plugin_mgr.handle_scan_modules)),
        web.post('/api/modules/toggle', _(plugin_mgr.handle_module_toggle)),
        web.post('/api/modules/upload', _(plugin_mgr.handle_module_upload)),
        # ── 通用配置读写 (模块 + 插件) ──
        web.post('/api/config-file/read', _(plugin_mgr.handle_read_config)),
        web.post('/api/config-file/save', _(plugin_mgr.handle_save_config)),
        # ── 配置 ──
        web.get('/api/config', _(config_handler.handle_get_config)),
        web.post('/api/config/save', _(config_handler.handle_save_config)),
        web.post('/api/config/visual', _(config_handler.handle_save_visual_config)),
        # ── OneBot 网络连接 ──
        web.get('/api/onebot/connections', _(onebot_conn.handle_get_connections)),
        web.post('/api/onebot/connections', _(onebot_conn.handle_save_connections)),
        # ── 消息 ──
        web.post('/api/message/chats', _(messages.handle_get_chats)),
        web.post('/api/message/history', _(messages.handle_get_chat_history)),
        web.post('/api/message/send', _(messages.handle_send_message)),
        web.post('/api/message/nickname', _(messages.handle_get_nickname)),
        web.post('/api/message/nicknames', _(messages.handle_get_nicknames_batch)),
        web.post('/api/message/recall', _(messages.handle_recall_message)),
        web.get('/api/message/remarks', _(messages.handle_get_remarks)),
        web.post('/api/message/remarks', _(messages.handle_set_remark)),
        web.post('/api/message/remarks/delete', _(messages.handle_delete_remark)),
        web.post('/api/message/group-roles', _(messages.handle_get_group_roles)),
        # ── 更新 ──
        web.get('/api/update/changelog', _(update.handle_get_changelog)),
        web.get('/api/update/version', _(update.handle_get_current_version)),
        web.get('/api/update/check', _(update.handle_check_update)),
        web.post('/api/update/start', _(update.handle_start_update)),
        web.get('/api/update/progress', _(update.handle_get_update_progress)),
        web.get('/api/update/mirrors', _(update.handle_get_mirrors)),
        web.get('/api/update/test-mirrors', _(update.handle_test_mirrors)),
        web.post('/api/update/mirror', _(update.handle_set_custom_mirror)),
        web.post('/api/update/upload', _(update.handle_upload_update)),
        web.get('/api/update/environment', _(update.handle_detect_environment)),
        # ── 重启 ──
        web.post('/api/bot/restart', _(system.handle_restart)),
        # ── 自定义页面 (插件侧边栏页面 + 插件自定义路由) ──
        web.get('/api/web-pages', _(handle_get_web_pages)),
        web.get('/api/web-pages/{key}', _(handle_get_web_page_html)),
        web.route('*', '/api/ext/{tail:.*}', handle_ext_route),
        # ── 数据库浏览 ──
        web.get('/api/database/list', _(database.handle_list_databases)),
        web.post('/api/database/tables', _(database.handle_list_tables)),
        web.post('/api/database/query', _(database.handle_query_table)),
        web.post('/api/database/sql', _(database.handle_execute_sql)),
        web.post('/api/database/delete', _(database.handle_delete_rows)),
        # ── WebSocket 与 SSE 长连接 ──
        web.get('/ws/panel', panel_ws.handle_ws),
        web.get('/api/sse/panel', panel_ws.handle_sse),
    ]


def set_context(app_instance, base_dir: str):
    """注入运行时上下文到所有工具模块 (app_instance 即 Application)"""
    global _app, _base_dir
    _app = app_instance
    _base_dir = base_dir

    system.set_context(app_instance)
    bots.set_context(app_instance)
    logs.set_context(app_instance)
    plugin_mgr.set_context(app_instance, base_dir)
    config_handler.set_context(app_instance, base_dir)
    database.set_context(app_instance, base_dir)
    messages.set_context(app_instance, base_dir)
    onebot_conn.set_context(app_instance)
    processes.set_context(app_instance)
    qq_versions.set_context(app_instance)
    update.set_context(app_instance, base_dir)


# ======================== 内联路由处理 ========================


def _local_embedded_manager(request: web.Request, bot_id: str):
    manager = getattr(_app, 'embedded_qq', None)
    bot = getattr(manager, 'bots', {}).get(str(bot_id or '').strip()) if manager else None
    supplied = request.headers.get('X-Elaina-Bridge-Token', '')
    if not bot or not supplied or not hmac.compare_digest(supplied, bot.bridge_token):
        return None
    return manager


async def handle_embedded_event(request: web.Request):
    try:
        payload = await json_body(request)
    except Exception:
        return error('请求格式错误', status=400)
    manager = _local_embedded_manager(request, str(payload.get('bot_id') or ''))
    if not manager:
        return error('桥接令牌无效', status=403)
    if not await manager.handle_event(payload):
        return error('内置 QQ 未初始化', status=503)
    return ok()


async def handle_embedded_control_poll(request: web.Request):
    bot_id = str(request.query.get('bot_id') or '').strip()
    if not bot_id:
        return error('缺少 bot_id', status=400)
    manager = _local_embedded_manager(request, bot_id)
    if not manager:
        return error('桥接令牌无效', status=403)
    command = await manager.next_control_command(bot_id)
    if command is None:
        return web.Response(status=204)
    return web.json_response(command)


async def handle_embedded_control_result(request: web.Request):
    try:
        payload = await json_body(request)
    except Exception:
        return error('请求格式错误', status=400)
    bot_id = str(payload.get('bot_id') or '').strip()
    manager = _local_embedded_manager(request, bot_id)
    if not manager:
        return error('桥接令牌无效', status=403)
    if not bot_id or not manager.resolve_control_command(bot_id, payload):
        return error('命令不存在或已过期', status=404)
    return ok()


async def handle_login(request: web.Request):
    ip = auth.get_real_ip(request)
    auth.cleanup_expired_ip_bans()
    if auth.is_ip_banned(ip):
        return error('IP 已被封禁', status=403)

    body = await json_body(request)

    password = str(body.get('password', ''))
    if len(password) > 1024:
        return error('密码长度不能超过 1024 个字符', status=400)
    from core.foundation.config import cfg

    admin_pwd = str(cfg.get('settings', 'web.admin_password', '') or '')
    if not admin_pwd:
        return error('未配置管理员密码', status=500)

    if not await asyncio.to_thread(auth.verify_password, password, admin_pwd):
        auth.record_ip_access(ip, 'fail')
        remaining = auth.get_remaining_attempts(ip)
        if remaining <= 0:
            return error('IP 已被封禁，12小时后解除', status=403)
        return error(f'密码错误，还剩 {remaining} 次机会', status=401, remaining=remaining)

    if auth.needs_rehash(admin_pwd):
        hashed = await asyncio.to_thread(auth.hash_password, password)
        cfg.set_value('settings', 'web.admin_password', hashed)

    auth.record_ip_access(ip, 'success')
    token = auth.create_session(request)
    is_weak = password in _WEAK_PASSWORDS
    response = ok(is_weak=is_weak)
    auth.set_session_cookie(response, request, token)
    return response


async def handle_auth_logout(request: web.Request):
    auth.revoke_session(request)
    response = ok()
    auth.delete_session_cookie(response)
    return response


async def handle_auth_check(request: web.Request):
    return ok()


_WEAK_PASSWORDS = frozenset({'admin', '123456', 'password', 'admin123', '12345678'})


async def handle_change_password(request: web.Request):
    """校验当前密码后更新面板登录密码。"""
    body = await json_body(request)
    old_password = str(body.get('old_password', ''))
    new_password = str(body.get('new_password', ''))
    if len(old_password) > 1024 or len(new_password) > 1024:
        return error('密码长度不能超过 1024 个字符', status=400)
    if len(new_password) < 8:
        return error('新密码至少需要 8 个字符', status=400)
    if new_password == old_password:
        return error('新密码不能与当前密码相同', status=400)

    from core.foundation.config import cfg

    admin_pwd = str(cfg.get('settings', 'web.admin_password', '') or '')
    if not admin_pwd:
        return error('未配置管理员密码', status=500)
    if not await asyncio.to_thread(auth.verify_password, old_password, admin_pwd):
        return error('当前密码不正确', status=401)
    if await asyncio.to_thread(auth.verify_password, new_password, admin_pwd):
        return error('新密码不能与当前密码相同', status=400)

    hashed = await asyncio.to_thread(auth.hash_password, new_password)
    cfg.set_value('settings', 'web.admin_password', hashed)
    return ok(message='登录密码已更新')


async def handle_password_status(request: web.Request):
    from core.foundation.config import cfg

    pwd = str(cfg.get('settings', 'web.admin_password', '') or '')
    is_default = not pwd or (not auth.is_hashed(pwd) and pwd in _WEAK_PASSWORDS)
    is_weak = False
    if pwd and auth.is_hashed(pwd):
        checks = await asyncio.gather(*(asyncio.to_thread(auth.verify_password, weak, pwd) for weak in _WEAK_PASSWORDS))
        is_weak = any(checks)
    return ok(is_default=is_default, is_weak=is_weak)


# ======================== 自定义页面 (插件侧边栏页面) ========================


async def handle_get_web_pages(request: web.Request):
    from core.plugins.web_pages import get_pages

    return ok(pages=get_pages())


async def handle_get_web_page_html(request: web.Request):
    from core.plugins.web_pages import get_page_html

    key = request.match_info['key']
    html = await get_page_html(key)
    if html is None:
        return error('页面不存在', status=404)
    return web.Response(text=html, content_type='text/html', charset='utf-8')


# ======================== 插件自定义路由 ========================


def _authorize_ext_request(request: web.Request) -> web.Response | None:
    """鉴权插件路由，并兼容先更新 API、后更新鉴权模块的部署过程。"""
    authorize = getattr(auth, 'authorize_request', None)
    if callable(authorize):
        return authorize(request)
    if not auth.validate_token(request):
        return error('未登录或会话已过期', status=401)
    return None


async def handle_ext_route(request: web.Request):
    """动态分发插件用 register_route 注册的 /api/ext/ 路由 (查表执行, 支持热重载)。"""
    from core.plugins.web_pages import match_route

    entry = match_route(request.method, request.path)
    if entry is None:
        return error('路由不存在', status=404)
    if entry['auth']:
        denied = _authorize_ext_request(request)
        if denied is not None:
            return denied
    # 插件面板路由也属于该插件的执行上下文。路由中直接发送消息，
    from core.plugins.context import plugin_scope
    from core.protocols.onebot.api import api_call_source

    with plugin_scope(entry['context']), api_call_source(entry.get('owner', '')):
        configured_timeout = entry.get('timeout')
        timeout = 30.0 if configured_timeout is None else float(configured_timeout)
        if timeout <= 0:
            return await entry['handler'](request)
        try:
            async with asyncio.timeout(timeout):
                return await entry['handler'](request)
        except TimeoutError:
            log.warning('插件路由超时: %s %s', request.method, request.path)
            return error('插件路由执行超时', status=504)
