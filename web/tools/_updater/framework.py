"""框架更新流程。"""

import asyncio
import contextlib
import fnmatch
import json
import os
import re
import subprocess
import threading
import tomllib
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

import aiohttp as _aiohttp

from core.foundation.json_utils import loads_async
from core.foundation.tasks import finish_in_thread
from web.tools._updater.install import install_archive
from web.tools._updater.mirror import detect_environment, get_fast_mirrors
from web.tools._updater.shared import (
    DEFAULT_SKIP,
    DEFAULT_WHITELIST,
    GITHUB_API_MIRRORS,
    GITHUB_DIRECT_MIRROR,
    GITHUB_SHA_URL,
    _build_mirror_url,
    _load_mirror_cache,
    log,
)

_SEMVER_RE = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)$')
_MAX_API_RESPONSE_SIZE = 4 * 1024 * 1024


def _version_key(value: str) -> tuple[int, int, int] | None:
    match = _SEMVER_RE.fullmatch(str(value or '').strip())
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def _display_version(value: str) -> str:
    return f'v{value}' if _version_key(value) and not str(value).startswith('v') else str(value)


def _prepare_download(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'')


def _append_download(path: Path, content: bytes) -> None:
    with path.open('ab') as file:
        file.write(content)


class FrameworkUpdater:
    def __init__(self, base_dir: str, request_restart: Callable[[], bool] | None = None):
        self.base_dir = Path(base_dir).resolve()
        self._request_restart = request_restart
        self._task: asyncio.Task[None] | None = None
        self._upload: Path | None = None
        self._stopping = threading.Event()
        self._install_lock = threading.Lock()
        self.version_file = self.base_dir / 'data' / 'version.json'
        self.settings_file = self.base_dir / 'data' / 'update_settings.json'
        (self.base_dir / 'data').mkdir(exist_ok=True)

        self.skip_files = self._load_skip_files()
        self.whitelist = self._load_setting('update_whitelist', None) or list(DEFAULT_WHITELIST)
        self.current_version = self._load_version()
        self.custom_mirror = self._load_setting('custom_mirror', '')
        self.progress = {
            'stage': 'idle',
            'message': '',
            'progress': 0,
            'is_updating': False,
            'config_diff': None,
        }

    # ==================== 配置读写 ====================

    def _load_skip_files(self):
        try:
            cfg = self._load_setting('skip_files', None)
            if cfg:
                return cfg
        except Exception:
            pass
        return list(DEFAULT_SKIP)

    def _read_version_record(self) -> dict:
        try:
            info = json.loads(self.version_file.read_text(encoding='utf-8'))
        except (OSError, ValueError, RecursionError):
            return {}
        return info if isinstance(info, dict) else {}

    def _load_version(self) -> str:
        git_version = self._read_git_version()
        info = self._read_version_record()
        # ZIP 安装保留 .git。只有 HEAD 后续改变时，才以新的提交为准。
        if not git_version or info.get('base_revision') == git_version:
            version = info.get('version')
            if isinstance(version, str) and version.strip() not in ('', 'unknown'):
                return version.strip()
        return git_version or self._read_project_version() or 'unknown'

    def _read_project_version(self):
        """Git 元数据缺失时读取仓库中的语义版本。"""
        try:
            with (self.base_dir / 'pyproject.toml').open('rb') as file:
                project = tomllib.load(file).get('project')
            version = project.get('version') if isinstance(project, dict) else None
            return version.strip() if isinstance(version, str) else ''
        except (OSError, ValueError):
            return ''

    def _read_git_version(self):
        """读取源码仓库当前提交；发布压缩包环境没有 Git 时安静回退。"""
        if not (self.base_dir / '.git').exists():
            return ''
        try:
            result = subprocess.run(
                ['git', '-C', str(self.base_dir), 'rev-parse', '--short=8', 'HEAD'],
                capture_output=True,
                check=False,
                encoding='utf-8',
                errors='ignore',
                timeout=3,
            )
            version = result.stdout.strip()
            return version if result.returncode == 0 and re.fullmatch(r'[0-9a-fA-F]{8}', version) else ''
        except (OSError, subprocess.SubprocessError):
            return ''

    def _read_git_update_time(self):
        if not (self.base_dir / '.git').exists():
            return ''
        try:
            result = subprocess.run(
                [
                    'git',
                    '-C',
                    str(self.base_dir),
                    'log',
                    '-1',
                    '--date=format:%Y-%m-%d %H:%M:%S',
                    '--format=%cd',
                ],
                capture_output=True,
                check=False,
                encoding='utf-8',
                errors='ignore',
                timeout=3,
            )
            return result.stdout.strip() if result.returncode == 0 else ''
        except (OSError, subprocess.SubprocessError):
            return ''

    def start_job(self, operation: Callable[[], Awaitable[dict]], *, upload: Path | None = None) -> bool:
        """上传和在线更新共用一个入口，先占用任务位置再启动异步操作。"""
        if self._stopping.is_set() or (self._task is not None and not self._task.done()):
            return False

        async def run():
            try:
                result = await operation()
                if not result.get('success') and self.progress.get('is_updating'):
                    self._report('failed', result.get('message') or '更新未完成')
            except asyncio.CancelledError:
                if self.progress.get('is_updating'):
                    self._report('failed', '框架正在关闭，更新已取消')
                raise
            except Exception as exc:
                self._report('failed', f'更新出错: {exc}')
            finally:
                await self._cleanup_upload()

        self._report('preparing', '准备更新')
        self._upload = upload
        self._task = asyncio.create_task(run(), name='framework-update')
        return True

    async def _cleanup_upload(self):
        upload, self._upload = self._upload, None
        if upload is not None:
            with contextlib.suppress(OSError):
                await finish_in_thread(upload.unlink)

    async def shutdown(self) -> None:
        self._stopping.set()
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # 刚创建就被取消的协程可能尚未进入 try/finally。
        await self._cleanup_upload()
        if self.progress['is_updating']:
            self._report('failed', '框架正在关闭，更新已取消')
        self._task = None

    def _check_running(self) -> None:
        if self._stopping.is_set():
            raise RuntimeError('框架正在关闭，更新已取消')

    def _load_setting(self, key, default):
        try:
            with open(self.settings_file, encoding='utf-8') as f:
                return json.load(f).get(key, default)
        except Exception:
            return default

    def _save_setting(self, key, value):
        try:
            data = {}
            if self.settings_file.exists():
                with open(self.settings_file, encoding='utf-8') as f:
                    data = json.load(f)
            data[key] = value
            with open(self.settings_file, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def get_version_info(self):
        info = self._read_version_record()
        info.pop('base_revision', None)
        stored_version = info.get('version')
        info['version'] = self.current_version
        if not info.get('update_time') or stored_version != self.current_version:
            info['update_time'] = self._read_git_update_time() or 'unknown'
        info['custom_mirror'] = self.custom_mirror
        return info

    # ==================== 进度 ====================

    def _report(self, stage, message, progress=0, config_diff=None):
        self.progress = {
            'stage': stage,
            'message': message,
            'progress': progress,
            'is_updating': stage not in ('idle', 'completed', 'failed'),
            'config_diff': config_diff,
        }
        log.info(f'[更新] {stage}: {message} ({progress}%)')

    def get_progress(self):
        return self.progress.copy()

    # ==================== 镜像管理 ====================

    def set_custom_mirror(self, mirror):
        self.custom_mirror = mirror or ''
        self._save_setting('custom_mirror', self.custom_mirror)

    def _download_candidates(self, original_url):
        """按用户选择、测速排名和直连顺序生成去重后的下载地址。"""
        mirrors = []
        if self.custom_mirror:
            mirrors.append(self.custom_mirror)
        else:
            cached = _load_mirror_cache()
            mirrors.extend(
                item.get('mirror', '') if isinstance(item, dict) else item
                for item in cached[:5]
            )
        urls = []
        for mirror in mirrors:
            if mirror == GITHUB_DIRECT_MIRROR:
                continue
            url = _build_mirror_url(original_url, mirror)
            if url not in urls:
                urls.append(url)
        # 直连始终作为最后回退；移除缓存中的空镜像项，避免直连提前出现。
        urls = [url for url in urls if url != original_url]
        urls.append(original_url)
        return urls

    # ==================== 检查更新 ====================

    async def _fetch_api(self, path=''):
        """尝试通过多个 API 代理访问 GitHub API"""
        headers = {
            'User-Agent': 'Mozilla/5.0 ElainaQQ/1.0',
            'Accept': 'application/vnd.github+json',
        }
        timeout = _aiohttp.ClientTimeout(total=15)
        urls = [base + path for base in GITHUB_API_MIRRORS]
        async with _aiohttp.ClientSession() as session:
            for u in urls:
                try:
                    log.debug(f'API 请求: {u}')
                    async with session.get(
                        u,
                        headers=headers,
                        timeout=timeout,
                        allow_redirects=True,
                    ) as resp:
                        if resp.status == 200:
                            ct = resp.headers.get('content-type', '')
                            declared = int(resp.headers.get('content-length', 0) or 0)
                            if declared > _MAX_API_RESPONSE_SIZE:
                                raise ValueError('GitHub API 响应超过大小限制')
                            chunks = []
                            size = 0
                            async for chunk in resp.content.iter_chunked(256 * 1024):
                                size += len(chunk)
                                if size > _MAX_API_RESPONSE_SIZE:
                                    raise ValueError('GitHub API 响应超过大小限制')
                                chunks.append(chunk)
                            body = b''.join(chunks)
                            if b'[' in body[:2] or b'{' in body[:2]:
                                return await loads_async(body)
                            log.debug(f'API 返回非 JSON: {ct}, url={u}')
                        else:
                            log.debug(f'API 状态码 {resp.status}: {u}')
                except Exception as e:
                    log.debug(f'API 请求失败: {u} -> {e}')
                    continue
        return None

    async def check_for_updates(self):
        try:
            commits = await self._fetch_api('/commits?per_page=10')
            if commits and isinstance(commits, list):
                latest = str(commits[0].get('sha') or '')[:8]
                if re.fullmatch(r'[0-9a-fA-F]{8}', latest):
                    current = self.current_version[:8] if re.fullmatch(r'[0-9a-fA-F]{7,40}', self.current_version) else self.current_version
                    has_update = current != latest or self.current_version == 'unknown'
                    return {
                        'has_update': has_update,
                        'latest_version': latest,
                        'current_version': self.current_version,
                        'changelog': commits[:10],
                        'error': None,
                    }
            release = await self._fetch_api('/releases/latest')
            if isinstance(release, dict) and release.get('tag_name'):
                latest = _display_version(str(release['tag_name']))
                current_key = _version_key(self.current_version)
                latest_key = _version_key(latest)
                has_update = current_key is None or (latest_key is not None and current_key < latest_key)
                return {
                    'has_update': has_update,
                    'latest_version': latest,
                    'current_version': self.current_version,
                    'changelog': release.get('body') or '',
                    'release_url': release.get('html_url', ''),
                    'error': None,
                }

            return {'has_update': False, 'error': '无法获取更新信息'}
        except Exception as e:
            return {'has_update': False, 'error': str(e)}

    async def fetch_changelog(self):
        """获取更新日志 (commits)"""
        return await self._fetch_api('/commits?per_page=20')

    # ==================== 下载 ====================

    async def download_update(self, version):
        zip_file = None
        try:
            version = str(version or '').strip()
            if not (_version_key(version) or re.fullmatch(r'[0-9a-fA-F]{7,40}', version)):
                self._report('failed', '无效的更新版本', 0)
                return None
            self._report('downloading', '正在选择最快镜像...', 5)
            original = GITHUB_SHA_URL.format(version=version)
            if not self.custom_mirror:
                try:
                    await get_fast_mirrors()
                except Exception as error:  # noqa: BLE001 - 测速失败不应阻断直连下载
                    log.warning('镜像测速失败，将直接尝试下载地址: %s', error)
            candidates = await asyncio.to_thread(self._download_candidates, original)
            timeout = _aiohttp.ClientTimeout(total=180)
            headers = {'User-Agent': 'ElainaQQ/1.0'}
            max_size = 512 * 1024 * 1024
            last_error = None
            zip_file = self.base_dir / 'data' / 'temp_update' / f'download_{uuid.uuid4().hex}.zip'

            async with _aiohttp.ClientSession() as session:
                for index, url in enumerate(candidates):
                    try:
                        await finish_in_thread(_prepare_download, zip_file)
                        label = 'GitHub 直连' if url == original else '镜像'
                        self._report('downloading', f'正在通过{label}下载...', 8)
                        async with session.get(
                            url,
                            headers=headers,
                            timeout=timeout,
                            allow_redirects=True,
                        ) as resp:
                            resp.raise_for_status()
                            total = int(resp.headers.get('content-length', 0) or 0)
                            if total > max_size:
                                raise ValueError('更新包超过 512 MB 限制')
                            downloaded = 0
                            async for chunk in resp.content.iter_chunked(1024 * 1024):
                                downloaded += len(chunk)
                                if downloaded > max_size:
                                    raise ValueError('更新包超过 512 MB 限制')
                                await finish_in_thread(_append_download, zip_file, chunk)
                                if total > 0:
                                    pct = 10 + downloaded * 30 // total
                                    self._report(
                                        'downloading',
                                        f'下载中... {downloaded * 100 // total}%',
                                        pct,
                                    )
                        if not await finish_in_thread(zipfile.is_zipfile, zip_file):
                            raise ValueError('下载内容不是有效的 ZIP 更新包')
                        self._report('downloading', '下载完成', 40)
                        return str(zip_file)
                    except Exception as error:  # noqa: BLE001 - 逐地址回退
                        last_error = error
                        with contextlib.suppress(OSError):
                            await finish_in_thread(zip_file.unlink)
                        if index + 1 < len(candidates):
                            log.warning('更新下载失败，切换下一个地址: %s -> %s', url, error)

            raise last_error or RuntimeError('没有可用的下载地址')
        except asyncio.CancelledError:
            if zip_file:
                with contextlib.suppress(OSError):
                    await finish_in_thread(zip_file.unlink)
            raise
        except Exception as e:
            if zip_file:
                with contextlib.suppress(OSError):
                    await finish_in_thread(zip_file.unlink)
            self._report('failed', f'下载失败: {e}', 0)
            return None

    # ==================== 备份 ====================

    def backup_current_version(self):
        backup_file = None
        try:
            backup_dir = self.base_dir / 'data' / 'backup'
            backup_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
            label = re.sub(r'[^\w.-]', '_', str(self.current_version))[:64]
            backup_file = backup_dir / f'backup_{label}_{ts}.zip'

            # 读取日志目录名 (默认 'log')
            _s: dict = {}
            try:
                import yaml

                with open(self.base_dir / 'config' / 'settings.yaml', encoding='utf-8') as f:
                    _s = yaml.safe_load(f) or {}
                log_dir_name = (_s.get('logging') or {}).get('dir', 'log')
            except Exception:
                log_dir_name = 'log'
            log_prefix = f'data/{log_dir_name}'
            log_prefix_win = f'data\\{log_dir_name}'

            # 内置 QQ 的客户端/账号运行数据体积较大且可由 QQ 自身重新生成，
            embedded_data_prefix = ''
            try:
                embedded_raw = str((_s.get('embedded_qq') or {}).get('data_dir', 'data/qq') or '').strip()
                if embedded_raw:
                    embedded_path = Path(embedded_raw).expanduser()
                    if not embedded_path.is_absolute():
                        embedded_path = self.base_dir / embedded_path
                    embedded_path = embedded_path.resolve()
                    base_path = self.base_dir.resolve()
                    try:
                        embedded_data_prefix = embedded_path.relative_to(base_path).as_posix().strip('/')
                    except ValueError:
                        # 绝对路径位于项目目录外，当前备份遍历不到它。
                        embedded_data_prefix = ''
            except Exception:
                embedded_data_prefix = 'data/qq'

            skip_prefixes = [
                'plugins',
                'modules',
                # 本地环境、调试归档和可重新生成的构建目录不属于框架备份内容。
                '.venv',
                'venv',
                '.opensquilla',
                '.fetch',
                '.bootstrap',
                'archive_pc_grab',
                'memory',
                'build',
                'dist',
                'htmlcov',
                '.mypy_cache',
                '.ruff_cache',
                '.pytest_cache',
                '.coverage',
                'data/backup',
                'data/temp_update',
                'data/media',
                'data/qlinux/bin',
                'data/qlinux/e2e-qr.png',
                'data\\backup',
                'data\\temp_update',
                'data\\media',
                'data\\qlinux\\bin',
                'data\\qlinux\\e2e-qr.png',
                log_prefix,
                log_prefix_win,
            ]
            if embedded_data_prefix:
                skip_prefixes.append(embedded_data_prefix)
            prefixes = {item.replace('\\', '/').strip('/') for item in skip_prefixes if item}
            skip_contains = {'.git', '__pycache__', 'node_modules'}
            skip_patterns = (
                '*.log',
                '*.tmp',
                '*.temp',
                '*.bak',
                '*.pyc',
                '*.pyo',
                '*.dmp',
                '*.pcap',
                '*.db-shm',
                '*.db-wal',
                '.update-*',
                '.venv.backup-*',
                '.venv.failed-*',
                'tmp_*',
            )

            def is_skipped(path):
                normalized = str(path).replace('\\', '/').removeprefix('./').strip('/')
                basename = os.path.basename(normalized)
                return any(
                    normalized == prefix or normalized.startswith(prefix + '/')
                    for prefix in prefixes
                ) or not skip_contains.isdisjoint(normalized.split('/')) or any(
                    fnmatch.fnmatch(normalized, pattern) or fnmatch.fnmatch(basename, pattern)
                    for pattern in skip_patterns
                )

            # 日志目录中仅备份的文件 (每个 bot_qq 子目录下的)
            log_keep_names = frozenset({'data.db', 'dau.db'})

            with zipfile.ZipFile(backup_file, 'w', zipfile.ZIP_DEFLATED) as zf:
                for root, dirs, files in os.walk(self.base_dir):
                    self._check_running()
                    rel = os.path.relpath(root, self.base_dir)
                    if is_skipped(rel):
                        dirs[:] = []
                        continue
                    dirs[:] = [
                        d
                        for d in dirs
                        if not os.path.islink(os.path.join(root, d))
                        and not is_skipped(os.path.relpath(os.path.join(root, d), self.base_dir))
                    ]
                    for fname in files:
                        fp = os.path.join(root, fname)
                        if not os.path.islink(fp) and not is_skipped(os.path.relpath(fp, self.base_dir)):
                            zf.write(fp, os.path.relpath(fp, self.base_dir))

                # 单独收集日志目录中的 data.db / dau.db
                log_abs = self.base_dir / 'data' / log_dir_name
                if log_abs.is_dir() and log_abs.resolve() == log_abs and log_abs.is_relative_to(self.base_dir):
                    for qq_dir in log_abs.iterdir():
                        self._check_running()
                        if not qq_dir.is_dir() or qq_dir.resolve() != qq_dir:
                            continue
                        for db_name in log_keep_names:
                            db_file = qq_dir / db_name
                            if db_file.is_file() and not db_file.is_symlink():
                                zf.write(
                                    str(db_file),
                                    os.path.relpath(str(db_file), self.base_dir),
                                )

            return str(backup_file)
        except Exception as e:
            if backup_file is not None:
                with contextlib.suppress(OSError):
                    backup_file.unlink()
            log.error(f'备份失败: {e}')
            return None

    # ==================== 覆盖文件 ==

    def _should_skip(self, path):
        path = os.path.normcase(path).replace('\\', '/')
        if path.split('/', 1)[0].lower() in {'.git', '.venv', 'venv'} or path.lower() == 'data/version.json':
            return True
        # 白名单优先: plugins/system/ 等路径不跳过
        for w in self.whitelist:
            w = os.path.normcase(w).replace('\\', '/')
            if path == w.rstrip('/') or path.startswith(w.rstrip('/') + '/'):
                return False
        for p in self.skip_files:
            p = os.path.normcase(p).replace('\\', '/')
            if path == p.rstrip('/') or path.startswith(p.rstrip('/') + '/') or fnmatch.fnmatch(path, p):
                return True
        return False

    def apply_update(self, zip_file, version, skip_backup=False):
        if not self._install_lock.acquire(blocking=False):
            return {'success': False, 'message': '已有更新正在安装'}
        try:
            self._check_running()
            if not skip_backup:
                self._report('backing_up', '正在备份...', 45)
                if not self.backup_current_version():
                    raise RuntimeError('框架备份失败')
            self._report('updating', '正在检查并安装更新...', 60)
            updated, skipped = install_archive(
                self.base_dir, zip_file, str(version), self._should_skip, self._check_running, base_revision=self._read_git_version()
            )
            self.current_version = str(version)
            message = f'更新成功！更新 {updated} 个文件，跳过 {skipped} 个'
            self._report('completed', message, 100)
            return {'success': True, 'message': message, 'updated': updated, 'skipped': skipped, 'config_diff': None}
        except Exception as exc:
            message = f'更新失败: {exc}'
            self._report('failed', message, 0)
            return {'success': False, 'message': message, 'updated': 0, 'skipped': 0, 'config_diff': None}
        finally:
            self._install_lock.release()

    # ==================== 更新流程 ====================

    async def update_to_version(self, version, skip_backup=False, auto_restart=False):
        # 更新前环境检查
        env = await asyncio.to_thread(detect_environment, self.base_dir)
        if not env['writable']:
            self._report('failed', '项目目录不可写, 无法更新', 0)
            return {'success': False, 'message': '项目目录不可写, 无法更新'}

        self._report('preparing', f'准备更新到 {version}...', 0)
        zip_file = await self.download_update(version)
        if not zip_file:
            return {'success': False, 'message': '下载失败'}
        try:
            result = await finish_in_thread(self.apply_update, zip_file, version, skip_backup)
        finally:
            with contextlib.suppress(OSError):
                await finish_in_thread(os.remove, zip_file)
        if result['success']:
            result['environment'] = env
            if auto_restart and not self._stopping.is_set():
                self._trigger_restart()
        return result

    async def update_to_latest(self, skip_backup=False, auto_restart=False):
        self._report('checking', '正在检查更新...', 0)
        check = await self.check_for_updates()
        if check.get('error'):
            message = f'检查失败: {check["error"]}'
            self._report('failed', message)
            return {'success': False, 'message': message}
        if not check['has_update']:
            self._report('idle', '已是最新版本')
            return {'success': False, 'message': '已是最新版本'}
        return await self.update_to_version(check['latest_version'], skip_backup=skip_backup, auto_restart=auto_restart)

    async def force_update(self, skip_backup=False, auto_restart=False):
        try:
            self._report('checking', '获取最新版本...', 0)
            commits = await self._fetch_api('/commits?per_page=1')
            if not commits or not isinstance(commits, list):
                self._report('failed', '无法获取版本信息', 0)
                return {'success': False, 'message': '无法获取版本信息'}
            latest = commits[0].get('sha', '')[:8]
            return await self.update_to_version(latest, skip_backup=skip_backup, auto_restart=auto_restart)
        except Exception as e:
            self._report('failed', f'获取版本失败: {e}', 0)
            return {'success': False, 'message': str(e)}

    def _trigger_restart(self):
        """通过应用装配层提供的回调请求重启。"""
        try:
            if self._request_restart and self._request_restart():
                log.info('更新完成, 触发重启...')
                return
        except Exception:
            pass
        log.warning('无法自动重启, 请手动重启')

    def update_from_upload(self, zip_file_path, version_name=None, skip_backup=False, auto_restart=False):
        """从上传的压缩包更新"""
        try:
            self._report('preparing', '准备从上传的压缩包更新...', 0)
            if not os.path.exists(zip_file_path):
                self._report('failed', '上传的文件不存在', 0)
                return {'success': False, 'message': '上传的文件不存在'}
            if not zipfile.is_zipfile(zip_file_path):
                self._report('failed', '无效的压缩包格式', 0)
                return {'success': False, 'message': '无效的压缩包格式'}

            version = version_name or f'upload_{datetime.now().strftime("%Y%m%d_%H%M%S")}'
            self._report('updating', '正在应用更新...', 40)
            result = self.apply_update(zip_file_path, version, skip_backup=skip_backup)
            if result['success'] and auto_restart and not self._stopping.is_set():
                self._trigger_restart()
            return result
        except Exception as e:
            self._report('failed', f'更新失败: {e}', 0)
            return {'success': False, 'message': str(e)}
