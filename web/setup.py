"""Web 面板集成入口"""

import asyncio
import gzip
import logging
import os
import re

from aiohttp import web

import web.api as _panel_api
import web.auth as _auth
import web.ws as _ws
from core.foundation.archives import is_within
from core.foundation.branding import public_text
from core.foundation.tasks import finish_in_thread
from web.protocol import api_protocol_middleware, prepare_response_headers
from web.tools._updater.framework import FrameworkUpdater

log = logging.getLogger('ElainaQQ.web')


class _WebPanelLogHandler(logging.Handler):
    """将 Python logging 记录推送到 web 面板 + 持久化到 SQLite"""

    def __init__(self, app_instance):
        super().__init__()
        self._app = app_instance

    def emit(self, record):
        try:
            from datetime import datetime

            # 标记 web_skip 的记录(如消息内容)不进入框架日志面板, 它们另存于消息记录
            if getattr(record, 'web_skip', False):
                return

            msg = public_text(record.getMessage())
            entry = {
                'timestamp': datetime.fromtimestamp(record.created).strftime('%Y-%m-%d %H:%M:%S'),
                'content': msg,
                'source': record.name,
                'level': record.levelname,
            }
            _ws.push_log('framework', entry)
            svc = getattr(self._app, '_log_service', None)
            if svc:
                svc.add_nowait('framework', entry)
        except Exception:
            pass


def _prepare_panel(base_dir: str, request_restart):
    """集中处理磁盘、鉴权文件和更新器的 Git 查询，启动完成后再注册路由。"""
    _auth.init(base_dir)
    media_dir = os.path.join(base_dir, 'data', 'media')
    os.makedirs(media_dir, exist_ok=True)
    configured = os.environ.get('ELAINAQQ_WEB_DIST', '').strip()
    dist_dir = os.path.abspath(os.path.join(base_dir, os.path.expanduser(configured))) if configured else os.path.join(os.path.dirname(__file__), 'dist')
    if os.path.isdir(dist_dir):
        frontend = _make_spa_handler(dist_dir)
        source = '外部前端构建目录' if configured else '内置构建产物'
        log.info(f'Web 面板已挂载 ({source}: {dist_dir})')
    else:
        frontend = _dev_placeholder
        log.warning(f'Web 面板未找到编译产物 (期望: {dist_dir})')
    return _make_media_handler(media_dir), frontend, FrameworkUpdater(base_dir, request_restart=request_restart)


async def setup_web_async(app: web.Application, bot_manager, base_dir: str):
    prepared = await finish_in_thread(_prepare_panel, base_dir, bot_manager.request_restart)
    _mount_panel(app, bot_manager, base_dir, *prepared)


def setup_web(app: web.Application, bot_manager, base_dir: str):
    """兼容启动事件循环前同步装配面板的调用方。"""
    _mount_panel(app, bot_manager, base_dir, *_prepare_panel(base_dir, bot_manager.request_restart))


def _mount_panel(app, bot_manager, base_dir, media, frontend, updater):
    app.middlewares.append(api_protocol_middleware)
    app.on_response_prepare.append(prepare_response_headers)

    # 仅在服务实际启动时订阅，启动失败时也由同一个上下文解绑。
    async def panel_lifetime(_app):
        from core.foundation.logging import on_error

        _panel_api.set_context(bot_manager, base_dir, updater=updater)
        _ws.get_broadcast().bind_loop()
        bot_manager._web_log_cb = _ws.push_log

        def _push_error(error_data):
            _ws.push_log(
                'error',
                {
                    'timestamp': error_data.get('timestamp', ''),
                    'module_type': error_data.get('module_type', ''),
                    'module_name': error_data.get('module_name', ''),
                    'content': public_text(error_data.get('content', '')),
                    'traceback': public_text(error_data.get('traceback', '')),
                },
            )
            svc = getattr(bot_manager, '_log_service', None)
            if svc:
                # 该订阅者也可能在工作线程执行，使用线程安全的日志入队接口。
                svc.add_nowait(
                    'error',
                    {
                        'timestamp': error_data.get('timestamp', ''),
                        'source': f'{error_data.get("module_type", "")}.{error_data.get("module_name", "")}',
                        'level': 'ERROR',
                        'content': public_text(error_data.get('content', '')),
                        'extra': public_text(error_data.get('traceback', '')),
                    },
                )

        unsubscribe = on_error(_push_error)
        handler = _WebPanelLogHandler(bot_manager)
        handler.setLevel(logging.INFO)
        framework_logger = logging.getLogger('ElainaQQ')
        framework_logger.addHandler(handler)

        try:
            yield
        finally:
            framework_logger.removeHandler(handler)
            handler.close()
            unsubscribe()
            bot_manager._web_log_cb = None
            if _panel_api._app is bot_manager:
                try:
                    await _auth.flush_writes()
                finally:
                    _panel_api.set_context(None, '')

    app.cleanup_ctx.append(panel_lifetime)

    async def stop_services(_app):
        if _panel_api._app is bot_manager:
            # 独立运行面板时也要唤醒 SSE 等待者。框架已经关闭连接时此调用为空操作。
            await _ws.get_broadcast().shutdown()
            services = (_panel_api.update, _panel_api.qq_versions, _panel_api.messages)
            results = await asyncio.gather(*(service.shutdown() for service in services), return_exceptions=True)
            for service, result in zip(services, results, strict=True):
                if isinstance(result, BaseException):
                    log.warning('面板后台任务关闭失败 [%s]: %s', service.__name__, result)

    app.on_shutdown.append(stop_services)

    # 面板接口路由
    app.router.add_routes(_panel_api.get_routes())

    # 媒体目录包含聊天内容，只允许已登录的面板读取。
    app.router.add_get('/api/media/{path:.*}', _auth.require_auth(media))
    app.router.add_get('/web', _redirect_to_web)
    app.router.add_get('/web/{path:.*}', frontend)


_MIME = {
    '.js': 'application/javascript',
    '.css': 'text/css',
    '.html': 'text/html',
    '.json': 'application/json',
    '.svg': 'image/svg+xml',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
    '.avif': 'image/avif',
    '.ico': 'image/x-icon',
    '.woff': 'font/woff',
    '.woff2': 'font/woff2',
}
# 可压缩的文本资源类型
_COMPRESSIBLE = {'.js', '.css', '.html', '.json', '.svg'}
# 压缩结果内存缓存：文件路径 ->（修改时间，压缩字节）
_gz_cache: dict = {}


def _resolve_file(root: str, relative: str) -> str | None:
    path = os.path.realpath(os.path.join(root, relative.replace('/', os.sep)))
    return path if relative and is_within(root, path) and os.path.isfile(path) else None


def _make_media_handler(media_dir: str):
    """创建带目录边界检查的媒体文件处理器。"""
    media_root = os.path.realpath(media_dir)

    async def handler(request: web.Request):
        file_path = await asyncio.to_thread(_resolve_file, media_root, request.match_info.get('path', ''))
        if not file_path:
            raise web.HTTPNotFound(reason='媒体文件不存在')
        headers = {'Cache-Control': 'private, no-store'}
        content_type = _MIME.get(os.path.splitext(file_path)[1].lower())
        if content_type:
            headers['Content-Type'] = content_type
        return web.FileResponse(file_path, headers=headers)

    return handler


def _gzipped(file_path: str) -> bytes:
    """返回文件的 gzip 压缩字节, 按文件 mtime 缓存, 避免重复压缩"""
    mtime = os.path.getmtime(file_path)
    cached = _gz_cache.get(file_path)
    if cached and cached[0] == mtime:
        return cached[1]
    with open(file_path, 'rb') as f:
        raw = f.read()
    data = gzip.compress(raw, 6)
    _gz_cache[file_path] = (mtime, data)
    return data


def _cache_headers(path: str, request: web.Request) -> dict:
    """入口文件总是校验，带构建版本的资源允许长期缓存。"""
    if path != 'index.html' and request.query.get('v'):
        return {'Cache-Control': 'public, max-age=31536000, immutable'}
    return {'Cache-Control': 'no-cache, must-revalidate'}


def _make_spa_handler(dist_dir: str):
    dist_root = os.path.realpath(dist_dir)
    transformed_cache: dict[str, tuple[int, tuple[tuple[str, int], ...], bytes, bytes]] = {}
    transformed_locks: dict[str, asyncio.Lock] = {}

    def _versioned_index(file_path: str) -> tuple[bytes, tuple[tuple[str, int], ...]]:
        """为固定资源名追加各文件的修改时间，避免浏览器使用旧构建。"""
        with open(file_path, encoding='utf-8') as file:
            text = file.read()
        resource_pattern = re.compile(r'((?:/web/)?(?:assets/[^"\'\s?]+|logo\.png|favicon\.(?:svg|png)))')
        dependencies: list[tuple[str, int]] = []

        def replace(match):
            url = match.group(1)
            relative = url.removeprefix('/web/').removeprefix('web/')
            resource_path = os.path.realpath(os.path.join(dist_root, relative.replace('/', os.sep)))
            if not resource_path.startswith(dist_root + os.sep) or not os.path.isfile(resource_path):
                return url
            mtime_ns = os.stat(resource_path).st_mtime_ns
            dependencies.append((resource_path, mtime_ns))
            return f'{url}?v={mtime_ns}'

        return resource_pattern.sub(replace, text).encode('utf-8'), tuple(dependencies)

    def _versioned_script(file_path: str) -> tuple[bytes, tuple[tuple[str, int], ...]]:
        """给懒加载脚本的相对 import 也追加对应文件的修改时间。"""
        with open(file_path, encoding='utf-8') as file:
            text = file.read()
        base_dir = os.path.dirname(file_path)
        pattern = re.compile(r'(["\'\x60])((?:\./|assets/)[^"\'\x60?]+?\.(?:js|css))(?:\?[^"\'\x60]*)?\1')
        dependencies: list[tuple[str, int]] = []

        def replace(match):
            quote, relative = match.groups()
            target = os.path.realpath(os.path.join(dist_root, relative) if relative.startswith('assets/') else os.path.join(base_dir, relative[2:]))
            if not os.path.isfile(target) or not target.startswith(dist_root + os.sep):
                return match.group(0)
            mtime_ns = os.stat(target).st_mtime_ns
            dependencies.append((target, mtime_ns))
            return f'{quote}{relative}?v={mtime_ns}{quote}'

        text = pattern.sub(replace, text)
        # 前端构建代码在创建样式链接前会检查 URL 后缀，因此先剥离查询参数。
        for quote in ('"', "'", '`'):
            old = f'.endsWith({quote}.css{quote})'
            new = f'.split({quote}?{quote})[0].endsWith({quote}.css{quote})'
            text = text.replace(old, new)
        return text.encode('utf-8'), tuple(dependencies)

    def _dependencies_current(dependencies: tuple[tuple[str, int], ...]) -> bool:
        try:
            return all(os.stat(path).st_mtime_ns == mtime_ns for path, mtime_ns in dependencies)
        except OSError:
            return False

    async def _serve(file_path: str, path: str, request: web.Request):
        ext = os.path.splitext(file_path)[1].lower()
        headers = _cache_headers(path, request)
        ct = _MIME.get(ext)
        if ct:
            headers['Content-Type'] = ct

        accepts_gzip = 'gzip' in request.headers.get('Accept-Encoding', '')
        body_override = None
        compressed_override = None
        if path == 'index.html' or ext == '.js':
            async with transformed_locks.setdefault(file_path, asyncio.Lock()):
                mtime_ns = (await asyncio.to_thread(os.stat, file_path)).st_mtime_ns
                cached = transformed_cache.get(file_path)
                if cached is not None and cached[0] == mtime_ns and await asyncio.to_thread(_dependencies_current, cached[1]):
                    body_override, compressed_override = cached[2], cached[3]
                else:
                    transform = _versioned_index if path == 'index.html' else _versioned_script
                    body, dependencies = await asyncio.to_thread(transform, file_path)
                    compressed = await asyncio.to_thread(gzip.compress, body, 6)
                    transformed_cache[file_path] = (mtime_ns, dependencies, body, compressed)
                    body_override, compressed_override = body, compressed
        if ext in _COMPRESSIBLE and accepts_gzip:
            try:
                body = compressed_override if compressed_override is not None else await asyncio.to_thread(_gzipped, file_path)
                headers['Content-Encoding'] = 'gzip'
                headers['Vary'] = 'Accept-Encoding'
                return web.Response(body=body, headers=headers)
            except Exception:
                pass
        if body_override is not None:
            return web.Response(body=body_override, headers=headers)
        return web.FileResponse(file_path, headers=headers)

    async def handler(request: web.Request):
        path = request.match_info.get('path', '')
        if not path or path == '/':
            path = 'index.html'

        file_path = await asyncio.to_thread(_resolve_file, dist_root, path)
        if file_path:
            return await _serve(file_path, path, request)

        index = await asyncio.to_thread(_resolve_file, dist_root, 'index.html')
        if index:
            return await _serve(index, 'index.html', request)

        return web.Response(text='Not Found', status=404)

    return handler


async def _redirect_to_web(request: web.Request):
    raise web.HTTPFound('/web/')


async def _dev_placeholder(request: web.Request):
    html = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>ElainaQQ</title></head>
<body style="background:#fff;color:#333;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
<div style="text-align:center">
<h1 style="color:#5865f2">ElainaQQ 管理面板</h1>
<p style="color:#666">未找到 <code>web/dist/</code> 目录。</p>
</div></body></html>"""
    return web.Response(text=html, content_type='text/html')
