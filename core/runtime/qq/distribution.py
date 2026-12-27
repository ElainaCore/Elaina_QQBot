"""内置 OneBot 运行时的跨平台 QQ 安装包管理。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import aiohttp

from core.foundation.tasks import finish_before_cancel, finish_in_thread, invoke_callback
from core.runtime.qq.archive import extract_deb, extract_windows
from core.runtime.qq.archive import run_cpio_listing as _run_cpio_listing
from core.runtime.qq.archive import validate_archive_listing as _validate_archive_listing
from core.runtime.qq.catalog import QQ_VERSIONS
from core.runtime.qq.install_utils import run_command as _run_command
from core.runtime.qq.launcher import QQLauncher, find_node, linux_runtime
from core.services.files import replace_directory, threaded_resource, write_json

log = logging.getLogger('ElainaQQ.qq_manager')


class QQDownloadError(RuntimeError):
    """QQ 安装包获取失败时抛出。"""

    def __init__(self, version_key: str, failures: list[str]):
        self.version_key = version_key
        self.failures = failures
        super().__init__('QQ 安装包下载失败，请稍后重试')


class QQManager:
    """下载、安装并定位可共享的 QQNT 安装。"""

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir).expanduser().resolve()
        self.download_dir = self.base_dir / 'downloads'
        self.install_dir = self.base_dir / 'client'
        self.config_file = self.base_dir / 'versions.json'
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.install_dir.mkdir(parents=True, exist_ok=True)
        self.installed_versions = self._load_config()
        self._locks: dict[str, asyncio.Lock] = {}
        self._install_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()

    def _load_config(self) -> dict[str, Any]:
        if not self.config_file.is_file():
            return {}
        try:
            records = json.loads(self.config_file.read_text(encoding='utf-8'))
            return {k: v for k, v in records.items() if k in QQ_VERSIONS and isinstance(v, dict)}
        except Exception as exc:
            log.warning('读取 QQ 版本配置失败: %s', exc)
            return {}

    async def _save_config_async(self) -> None:
        async with self._config_lock:
            await write_json(self.config_file, dict(self.installed_versions))

    @staticmethod
    def _host_arch() -> str:
        machine = platform.machine().lower()
        if machine in {'aarch64', 'arm64', 'armv8', 'armv8l'} or machine.startswith('arm64'):
            return 'arm64'
        if machine in {'x86_64', 'amd64', 'x64'}:
            return 'x64'
        return machine or 'unknown'

    def platform_info(self) -> dict[str, Any]:
        system = platform.system().lower()
        if system == 'darwin':
            system = 'macos'
        distro_id = ''
        distro_like = ''
        if system == 'linux':
            try:
                release = {}
                for line in Path('/etc/os-release').read_text(encoding='utf-8').splitlines():
                    if '=' in line:
                        key, value = line.split('=', 1)
                        release[key.lower()] = value.strip().strip('"')
                distro_id = release.get('id', '').lower()
                distro_like = release.get('id_like', '').lower()
            except (OSError, UnicodeError):
                pass
        def command(name: str) -> bool:
            return system == 'linux' and bool(shutil.which(name))

        return {
            'system': system,
            'arch': self._host_arch(),
            'distro_id': distro_id,
            'distro_like': distro_like,
            'dpkg': command('dpkg'),
            'rpm': command('rpm'),
            'rpm_extract': command('bsdtar') or (command('rpm2cpio') and command('cpio')),
            'xvfb': command('Xvfb'),
            'node': system == 'linux' and bool(find_node()),
            'apt_get': command('apt-get'),
            'dnf': command('dnf'),
            'yum': command('yum'),
            'zypper': command('zypper'),
            'sudo': command('sudo'),
            'display': bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')),
        }

    def detect_platform(self, info: dict | None = None) -> str | None:
        info = info or self.platform_info()
        system, arch = info['system'], info['arch']
        if system == 'windows' and arch == 'x64':
            return 'windows_x64'
        if system == 'linux' and arch in {'x64', 'arm64'}:
            # 私有 DEB 解包无需系统包管理器。RPM 系统缺少提取工具时也可使用。
            rpm_distros = {'fedora', 'rhel', 'centos', 'rocky', 'almalinux', 'ol', 'opensuse', 'sles', 'suse', 'mageia'}
            distro_tokens = {info.get('distro_id', ''), *str(info.get('distro_like', '')).split()}
            rpm_host = distro_tokens & rpm_distros or (
                any(info.get(tool) for tool in ('rpm', 'dnf', 'yum', 'zypper')) and not info.get('dpkg')
            )
            package = 'rpm' if rpm_host and info.get('rpm_extract') else 'deb'
            return f'linux_{arch}_{package}'
        if system == 'macos':
            return 'macos'
        return None

    def get_recommended_version(self) -> dict[str, Any] | None:
        key = self.detect_platform()
        if not key or key not in QQ_VERSIONS:
            return None
        return {'key': key, **QQ_VERSIONS[key]}

    def is_compatible(self, version_key: str, host: dict | None = None) -> bool:
        """可用于内置账号。桌面专用包只允许独立安装。"""
        return self.can_install(version_key, host) and not QQ_VERSIONS[version_key].get('desktop_only')

    def can_install(self, version_key: str, host: dict | None = None) -> bool:
        info = QQ_VERSIONS.get(version_key)
        if not info:
            return False
        host = host or self.platform_info()
        if info.get('platform') != host['system']:
            return False
        if info.get('arch') not in {host['arch'], 'universal'}:
            return False
        if host['system'] != 'linux':
            return True
        recommended = QQ_VERSIONS.get(self.detect_platform(host) or '', {})
        return info.get('host_package', info.get('package')) == recommended.get('package')

    def compatible_version_keys(self) -> list[str]:
        host = self.platform_info()
        return [key for key in QQ_VERSIONS if self.is_compatible(key, host)]

    def _version_path(self, version_key: str) -> Path:
        return self.download_dir / QQ_VERSIONS[version_key]['filename']

    @staticmethod
    def _package_digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open('rb') as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def _validate_package(self, version_key: str, path: Path) -> None:
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f'QQ 安装包不存在: {path}')
        info = QQ_VERSIONS[version_key]
        expected_size = int(info.get('size') or 0)
        actual_size = path.stat().st_size
        if expected_size and actual_size != expected_size:
            raise RuntimeError(f'QQ 安装包大小校验失败: 期望 {expected_size} 字节，实际 {actual_size} 字节')
        expected_hash = str(info.get('sha256') or '').lower()
        if expected_hash:
            actual_hash = self._package_digest(path)
            if actual_hash != expected_hash:
                raise RuntimeError(f'QQ 安装包 SHA-256 校验失败: {actual_hash}')

    @staticmethod
    def _cached_size(path: Path) -> int:
        if path.is_symlink():
            raise ValueError('QQ 缓存不能是符号链接')
        return path.stat().st_size if path.is_file() else 0

    def _reuse_package(self, version_key: str, path: Path, partial: Path) -> bool:
        """在下载锁内一次完成缓存探测、校验和分片转正。"""
        for candidate in (path, partial):
            size = self._cached_size(candidate)
            if candidate == partial and size < QQ_VERSIONS[version_key]['size']:
                continue
            try:
                self._validate_package(version_key, candidate)
            except FileNotFoundError:
                continue
            except RuntimeError:
                candidate.unlink(missing_ok=True)
            else:
                if candidate != path:
                    candidate.replace(path)
                return True
        return False

    async def download_qq(self, version_key: str, progress_callback=None) -> Path:
        if version_key not in QQ_VERSIONS:
            raise ValueError(f'未知的 QQ 版本: {version_key}')
        info = QQ_VERSIONS[version_key]
        if not info.get('sha256'):
            raise ValueError('该历史版本仅支持复用现有安装，请选择带校验摘要的版本')
        path = self._version_path(version_key)
        partial = path.with_suffix(path.suffix + '.part')
        size = info['size']
        async with self._locks.setdefault(path.name, asyncio.Lock()):
            if await finish_in_thread(self._reuse_package, version_key, path, partial):
                return path

            failures = []
            timeout = aiohttp.ClientTimeout(total=900, sock_connect=15, sock_read=60)
            headers = {'User-Agent': 'ElainaQQ/1.0', 'Accept-Encoding': 'identity'}
            async with aiohttp.ClientSession(timeout=timeout, headers=headers, trust_env=True) as session:
                for url in (info['url'], *info.get('fallback_urls', ())):
                    for attempt in range(3):
                        start = await asyncio.to_thread(self._cached_size, partial)
                        try:
                            # 有些 CDN 每次只返回一段 206。成功的分段不消耗错误重试次数。
                            offset = start
                            for _ in range(512):
                                if offset >= size:
                                    break
                                offset = await self._fetch_range(session, url, partial, offset, size, progress_callback)
                            if offset < size:
                                raise RuntimeError('安装包分段数量超过限制')
                            await finish_in_thread(self._validate_package, version_key, partial)
                            await finish_in_thread(partial.replace, path)
                            return path
                        except RuntimeError as exc:
                            # 错误的完整分片或 Range 响应不能留给下一轮继续追加。
                            await finish_in_thread(partial.unlink, missing_ok=True)
                            failures.append(f'{url}: {exc}')
                            if not start:
                                break
                        except aiohttp.ClientResponseError as exc:
                            failures.append(f'{url}: HTTP {exc.status}')
                            if exc.status == 416 and start:
                                await finish_in_thread(partial.unlink, missing_ok=True)
                            elif 400 <= exc.status < 500 and exc.status not in {408, 429}:
                                break
                        except (aiohttp.ClientError, TimeoutError) as exc:
                            failures.append(f'{url}: {type(exc).__name__}')
                        if attempt < 2:
                            await asyncio.sleep(0.5 * (attempt + 1))
            raise QQDownloadError(version_key, failures)

    @staticmethod
    async def _fetch_range(session, url: str, path: Path, offset: int, size: int, callback) -> int:
        headers = {'Range': f'bytes={offset}-'} if offset else {}
        async with session.get(url, headers=headers) as response:
            response.raise_for_status()
            if response.status == 206:
                match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''))
                if not match:
                    raise RuntimeError('下载源未返回有效的 Content-Range')
                start, end, total = map(int, match.groups())
                if start != offset or total != size or not start <= end < size:
                    raise RuntimeError('下载源返回的断点范围与安装包不符')
                limit = end + 1
            elif response.status == 200:
                offset, limit = 0, size
            else:
                raise RuntimeError(f'下载源响应异常 HTTP {response.status}')
            if response.content_length is not None and response.content_length != limit - offset:
                raise RuntimeError('下载源返回的安装包长度不符')
            async with threaded_resource(path.open, 'ab' if offset else 'wb') as output:
                async for chunk in response.content.iter_chunked(512 * 1024):
                    offset += len(chunk)
                    if offset > limit:
                        raise RuntimeError('下载的数据超过安装包大小上限')
                    await finish_in_thread(output.write, chunk)
                    if callback:
                        await invoke_callback(callback, offset, size)
            if offset != limit:
                raise aiohttp.ClientPayloadError('安装包分段未下载完整')
            return offset

    async def install_qq(
        self,
        version_key: str,
        auto_download: bool = True,
        progress_callback=None,
        stage_callback=None,
    ) -> Path | None:
        if not await asyncio.to_thread(self.can_install, version_key):
            raise ValueError('所选 QQ 安装包与当前系统或架构不兼容')
        async with self._install_lock:
            return await self._install_locked(version_key, auto_download, progress_callback, stage_callback)

    async def _install_locked(self, version_key, auto_download, progress_callback, stage_callback) -> Path | None:
        async def report(stage: str, percent: float, message: str) -> None:
            if stage_callback:
                await invoke_callback(stage_callback, stage, percent, message)

        if version_key not in QQ_VERSIONS:
            raise ValueError(f'未知的 QQ 版本: {version_key}')
        await report('checking', 1, '正在检查 QQ 安装状态')
        info = QQ_VERSIONS[version_key]
        current = await asyncio.to_thread(self.installed_executable, version_key)
        if current:
            managed = await asyncio.to_thread(self._under_root, current, self.install_dir / version_key)
            installed_version = await asyncio.to_thread(self.client_version, current, info['platform'])
            if installed_version == info['version'] or info['channel'] == 'legacy':
                await self._record(version_key, {
                    'status': 'installed', 'executable': str(current), 'managed_install': managed,
                    'version': installed_version or info['version'],
                })
                await report('completed', 100, 'QQ 已安装')
                return current
        if not info.get('sha256'):
            raise ValueError('历史版本仅支持复用现有安装')
        package = self._version_path(version_key)
        if auto_download:
            await report('downloading', 5, '正在校验或下载 QQ 安装包')
            package = await self.download_qq(version_key, progress_callback)
        else:
            await finish_in_thread(self._validate_package, version_key, package)

        await report('installing', 85, '正在安装 QQ')
        if info['platform'] == 'windows':
            install = self._install_windows(package, self.install_dir / version_key, version_key)
        elif info['platform'] == 'linux':
            install = self._install_linux(package, info, version_key)
        elif info['platform'] == 'macos':
            install = self._install_macos(package, version_key)
        else:
            return None
        # 目录替换与版本记录需要一起完成，避免取消时磁盘状态和版本表不一致。
        result = await finish_before_cancel(asyncio.create_task(install))
        await report('detecting', 95, '正在检测 QQ 可执行文件')
        if result and result != package:
            await report('completed', 100, 'QQ 安装流程已完成')
        return result

    async def _record(self, version_key: str, values: dict[str, Any]) -> None:
        record = {} if values.get('status') == 'installed' else dict(self.installed_versions.get(version_key) or {})
        record.update(values)
        record.setdefault('version', QQ_VERSIONS[version_key]['version'])
        self.installed_versions[version_key] = record
        await self._save_config_async()

    async def _install_windows(self, installer_path: Path, install_path: Path, version_key: str) -> Path | None:
        def install() -> Path:
            if install_path.is_symlink() or install_path.resolve() != self.install_dir.resolve() / version_key:
                raise RuntimeError('私有安装目录不能是链接')
            with tempfile.TemporaryDirectory(prefix='.qq-win-', dir=self.install_dir) as tmp:
                files = extract_windows(installer_path, Path(tmp))
                executable = files / 'QQ.exe'
                version = self.client_version(executable, 'windows')
                if not executable.is_file() or version != QQ_VERSIONS[version_key]['version']:
                    raise RuntimeError(f'Windows QQ 安装包版本不匹配，实际版本 {version or "未知"}')
                if not (files / 'versions' / version / 'resources' / 'app' / 'package.json').is_file():
                    raise RuntimeError('Windows QQ 客户端目录不完整')
                replace_directory(files, install_path, preserve=())
            return install_path / 'QQ.exe'

        try:
            executable = await finish_in_thread(install)
        except Exception as exc:
            await self._record(version_key, {
                'status': 'install_failed', 'installer': str(installer_path), 'error': str(exc),
            })
            raise RuntimeError(f'Windows QQ 私有解包失败，{exc}') from exc
        await self._record(version_key, {
            'status': 'installed', 'installer': str(installer_path), 'executable': str(executable),
            'install_path': str(install_path), 'managed_install': True, 'install_mode': 'private_extract',
        })
        return executable

    async def _install_linux(self, package_path: Path, version_info: dict[str, Any], version_key: str) -> Path | None:
        package_type = version_info.get('package')
        if not package_type:
            raise RuntimeError('Linux QQ 安装包类型未知')

        try:
            executable = await finish_in_thread(self._extract_linux_package, package_path, package_type, version_key)
        except Exception as exc:
            await self._record(version_key, {'status': 'install_failed', 'package': str(package_path), 'error': str(exc)})
            raise RuntimeError(f'Linux QQ 私有解包失败，{exc}') from exc
        await self._record(version_key, {
            'status': 'installed', 'package': str(package_path), 'executable': str(executable),
            'install_path': str(self.install_dir / version_key), 'managed_install': True,
            'install_mode': 'private_extract',
        })
        return executable

    def _extract_linux_package(self, package_path: Path, package_type: str, version_key: str) -> Path:
        install_root = self.install_dir / version_key
        if install_root.is_symlink() or install_root.resolve() != self.install_dir.resolve() / version_key:
            raise RuntimeError('拒绝覆盖链接指向的安装目录')
        if not self._under_root(install_root, self.install_dir) or install_root == self.install_dir.resolve():
            raise RuntimeError('拒绝使用 QQ 管理器目录之外的安装路径')
        temp_root = Path(tempfile.mkdtemp(prefix=f'.{version_key}-', dir=str(self.install_dir)))
        try:
            if package_type == 'deb':
                extract_deb(package_path, temp_root)
            elif package_type == 'rpm':
                self._extract_rpm(package_path, temp_root)
            else:
                raise RuntimeError(f'不支持的 Linux 安装包类型: {package_type}')

            executable = self._find_managed_qq(temp_root)
            if not executable:
                raise RuntimeError('安装包解包成功，但未找到 QQ 可执行文件')
            version = self.client_version(executable, 'linux')
            if version != QQ_VERSIONS[version_key]['version']:
                raise RuntimeError(f'QQ 安装目录不完整或构建号不符，实际版本 {version or "未知"}')
            replace_directory(temp_root, install_root, preserve=())
            executable = self._find_managed_qq(install_root)
            if not executable:
                raise RuntimeError('QQ 可执行文件安装后不可访问')
            return executable
        except Exception:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise

    @staticmethod
    def _extract_rpm(package_path: Path, target: Path) -> None:
        bsdtar = shutil.which('bsdtar')
        if bsdtar:
            listing = _run_command([bsdtar, '-tf', str(package_path)], timeout=300)
            _validate_archive_listing(listing.stdout, 'RPM')
            # 只安装客户端目录，跳过 /usr/lib/.build-id 下指向系统路径的调试链接。
            _run_command([bsdtar, '-xf', str(package_path), '-C', str(target), '--no-same-owner', '--include', 'opt/QQ/*'], timeout=300)
            return
        rpm2cpio = shutil.which('rpm2cpio')
        cpio = shutil.which('cpio')
        if not rpm2cpio or not cpio:
            raise RuntimeError('当前系统没有 bsdtar 或 rpm2cpio/cpio，无法在无 root 模式解包 RPM')
        _validate_archive_listing(_run_cpio_listing(package_path, rpm2cpio, cpio), 'RPM')
        producer = subprocess.Popen([rpm2cpio, str(package_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if producer.stdout is None:
            producer.kill()
            raise RuntimeError('RPM 解包失败：无法读取 rpm2cpio 输出')
        result = subprocess.run(
            [cpio, '-idm', '--no-absolute-filenames', '--no-preserve-owner', './opt/QQ/*', 'opt/QQ/*'],
            cwd=str(target),
            stdin=producer.stdout,
            capture_output=True,
            text=True,
            timeout=300,
        )
        producer.stdout.close()
        producer_stderr = producer.stderr.read().decode(errors='replace').strip() if producer.stderr else ''
        producer_code = producer.wait(timeout=30)
        if producer_code or result.returncode:
            detail = (result.stderr or producer_stderr or result.stdout or '').strip()
            raise RuntimeError(f'RPM 解包失败，退出码 {result.returncode or producer_code}: {detail}')

    def _find_managed_qq(self, root: Path) -> Path | None:
        candidates = [
            root / 'opt' / 'QQ' / 'qq',
            root / 'opt' / 'QQ' / 'QQ',
            root / 'opt' / 'qq' / 'qq',
            root / 'opt' / 'qq' / 'QQ',
            root / 'usr' / 'lib' / 'QQ' / 'qq',
            root / 'usr' / 'lib' / 'QQ' / 'QQ',
            root / 'usr' / 'bin' / 'qq',
            root / 'usr' / 'bin' / 'linuxqq',
        ]
        for path in candidates:
            try:
                if not path.is_file():
                    continue
                resolved = path.resolve()
                if not self._under_root(resolved, root):
                    continue
                if not os.access(resolved, os.X_OK):
                    resolved.chmod(resolved.stat().st_mode | stat.S_IXUSR)
                return resolved
            except OSError:
                continue
        return None

    async def _install_macos(self, dmg_path: Path, version_key: str) -> Path | None:
        await self._record(
            version_key,
            {
                'status': 'manual_install_required',
                'dmg': str(dmg_path),
                'managed_install': False,
            },
        )
        return dmg_path

    @staticmethod
    def _under_root(path: Path, root: Path) -> bool:
        """仅当路径位于管理器拥有的根目录内时返回真。"""
        try:
            path.resolve().relative_to(root.resolve())
            return True
        except (OSError, ValueError):
            return False

    async def uninstall_qq(self, version_key: str | None = None) -> dict[str, Any]:
        """仅移除框架私有副本，不调用系统卸载工具。"""
        key = version_key or await asyncio.to_thread(self.detect_platform)
        if not key or key not in QQ_VERSIONS:
            raise ValueError('当前系统没有可卸载的 QQ 版本')
        async with self._install_lock:
            previous = await asyncio.to_thread(self.installed_executable, key)
            removed = await finish_before_cancel(asyncio.create_task(self._uninstall_locked(key)))
            executable = await asyncio.to_thread(self.installed_executable, key)
            manual = ['当前 QQ 位于系统目录，请在系统应用管理器中卸载'] if previous and not removed else []
            return {
                'version_key': key, 'removed': removed, 'manual': manual,
                'previous_executable': str(previous) if previous else None,
                'executable': str(executable) if executable else None,
            }

    async def _uninstall_locked(self, key: str) -> list[str]:
        def remove() -> list[str]:
            root = self.install_dir / key
            if not root.exists():
                return []
            if root.is_symlink() or root.resolve() != self.install_dir.resolve() / key:
                raise RuntimeError('拒绝删除链接指向的安装目录')
            shutil.rmtree(root)
            return [str(root)]

        removed = await finish_in_thread(remove)
        self.installed_versions.pop(key, None)
        await self._save_config_async()
        return removed

    def _remove_cache(self, package: Path) -> list[str]:
        removed = []
        for path in (package, package.with_suffix(package.suffix + '.part')):
            if path.is_file() and self._under_root(path, self.download_dir):
                path.unlink()
                removed.append(str(path))
        return removed

    async def cleanup_qq(self, version_key: str | None = None) -> dict[str, Any]:
        """清理缓存前先等候正在使用安装包的操作结束。"""
        if version_key and version_key not in QQ_VERSIONS:
            raise ValueError('未知的 QQ 安装包')
        keys = [version_key] if version_key else list(QQ_VERSIONS)
        removed = []
        async with self._install_lock:
            for key in keys:
                package = self._version_path(key)
                async with self._locks.setdefault(package.name, asyncio.Lock()):
                    removed.extend(await finish_in_thread(self._remove_cache, package))
        return {'removed': removed, 'version_key': version_key}

    @staticmethod
    def client_version(executable: Path, system: str) -> str:
        try:
            if system == 'windows':
                return QQLauncher(executable, Path(__file__)).windows_version()
            package = executable.parent / 'resources' / 'app' / 'package.json'
            return str(json.loads(package.read_text(encoding='utf-8-sig')).get('version', ''))
        except (OSError, ValueError, RuntimeError, AttributeError):
            return ''

    @staticmethod
    def _existing(paths: list[Path]) -> Path | None:
        for path in paths:
            if path.is_file():
                return path.resolve()
        return None

    def installed_executable(self, version_key: str) -> Path | None:
        """检测私有桌面版时不得回退到其他账号或系统安装。"""
        if QQ_VERSIONS.get(version_key, {}).get('desktop_only'):
            root = self.install_dir / version_key
            exe = root / 'QQ.exe'
            if exe.is_file() and not exe.is_symlink() and exe.resolve() == self.install_dir.resolve() / version_key / 'QQ.exe':
                return exe
            return None
        return self.get_qq_executable(version_key)

    def get_qq_executable(self, version_key: str | None = None) -> Path | None:
        version_key = version_key or self.detect_platform()
        if not version_key or version_key not in QQ_VERSIONS:
            return None
        if QQ_VERSIONS[version_key].get('desktop_only'):
            return None

        key = version_key
        managed_root = self.install_dir / key
        managed_candidates: list[Path] = []
        if 'windows' in key:
            managed_candidates.extend(
                [
                    managed_root / 'QQ.exe',
                    *sorted(managed_root.glob('versions/*/QQ.exe')),
                ]
            )
        elif 'linux' in key:
            managed_candidates.extend(
                [
                    managed_root / 'qq',
                    managed_root / 'QQ',
                    managed_root / 'opt' / 'QQ' / 'qq',
                    managed_root / 'opt' / 'QQ' / 'QQ',
                    managed_root / 'opt' / 'qq' / 'qq',
                    managed_root / 'usr' / 'lib' / 'QQ' / 'qq',
                ]
            )
        managed = self._existing(managed_candidates)
        if managed:
            return managed
        recorded = self.installed_versions.get(key) or {}
        if recorded.get('executable') and recorded.get('status') == 'installed':
            found = self._existing([Path(str(recorded['executable']))])
            if found:
                return found
        if key.endswith('_compat') or QQ_VERSIONS[key].get('channel') == 'legacy':
            return None
        if 'windows' in key:
            configured = os.environ.get('QQ_PATH', '').strip()
            roots = []
            if configured:
                roots.append(Path(configured).expanduser())
            roots.extend(
                [
                    self.install_dir / key,
                    Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Tencent' / 'QQ',
                    Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Tencent' / 'QQNT',
                    Path(os.environ.get('PROGRAMFILES(X86)', 'C:/Program Files (x86)')) / 'Tencent' / 'QQ',
                    Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))) / 'Programs' / 'Tencent' / 'QQ',
                    Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))) / 'Programs' / 'Tencent' / 'QQNT',
                    Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))) / 'Tencent' / 'QQ',
                    Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))) / 'Tencent' / 'QQNT',
                ]
            )
            # 避开映射盘和光驱。探测网络盘可能阻塞面板的状态刷新。
            if sys.platform == 'win32':
                import ctypes
                drives = ctypes.windll.kernel32.GetLogicalDrives()
                for index, letter in enumerate('ABCDEFGHIJKLMNOPQRSTUVWXYZ'):
                    drive = letter + ':\\'
                    if drives & (1 << index) and ctypes.windll.kernel32.GetDriveTypeW(drive) == 3:
                        roots.extend([Path(drive) / 'QQNT', Path(drive) / 'Tencent' / 'QQNT'])
            candidates = [root if root.suffix.lower() == '.exe' else root / 'QQ.exe' for root in roots]
            found = self._existing(candidates)
            if found:
                return found
            return self._existing([exe for root in roots if root.is_dir() for exe in sorted(root.glob('versions/*/QQ.exe'))])
        if 'linux' in key:
            candidates = []
            if configured := os.environ.get('QQ_PATH', '').strip():
                root = Path(configured).expanduser()
                candidates.append(root / 'qq' if root.is_dir() else root)
            candidates.extend(
                [
                    Path('/opt/QQ/qq'),
                    Path('/opt/QQ/QQ'),
                    Path('/usr/share/qq/qq'),
                    Path('/usr/bin/qq'),
                    Path('/usr/local/bin/qq'),
                    Path('/usr/lib/QQ/qq'),
                    Path.home() / '.local' / 'share' / 'QQ' / 'qq',
                    self.install_dir / key / 'qq',
                    self.install_dir / key / 'QQ',
                    self.install_dir / key / 'opt' / 'QQ' / 'qq',
                    self.install_dir / key / 'opt' / 'QQ' / 'QQ',
                    self.install_dir / key / 'opt' / 'qq' / 'qq',
                    self.install_dir / key / 'usr' / 'lib' / 'QQ' / 'qq',
                ]
            )
            candidates.extend(Path(item) for item in (shutil.which('qq'), shutil.which('linuxqq')) if item)
            return self._existing([item for item in candidates if (item.resolve().parent / 'resources/app/package.json').is_file()])
        if key == 'macos':
            return self._existing(
                [
                    Path('/Applications/QQ.app/Contents/MacOS/QQ'),
                    Path.home() / 'Applications' / 'QQ.app' / 'Contents' / 'MacOS' / 'QQ',
                ]
            )
        return None

    def list_available_versions(self, *, include_legacy: bool = False) -> list[dict[str, Any]]:
        host = self.platform_info()
        platform_key = self.detect_platform(host)
        result = []
        for key, info in QQ_VERSIONS.items():
            # 保留旧版本键供已有安装使用，但默认下载列表只展示当前版本。
            if not include_legacy and info.get('channel') == 'legacy':
                continue
            cache = self._version_path(key)
            try:
                downloaded = not cache.is_symlink() and cache.stat().st_size == info['size']
            except OSError:
                downloaded = False
            compatible = self.is_compatible(key, host)
            installable = self.can_install(key, host)
            executable = self.installed_executable(key) if installable else None
            actual = self.client_version(executable, info['platform']) if executable else ''
            result.append(
                {
                    'key': key,
                    'version': info['version'],
                    'platform': info['platform'],
                    'arch': info.get('arch', 'unknown'),
                    'package': info.get('package'),
                    'label': info.get('label', info['version']),
                    'channel': info.get('channel', 'latest'),
                    'size': f'{info.get("size", 0) // (1024 * 1024)}MB' if info.get('size') else 'unknown',
                    'url': info['url'],
                    'downloaded': downloaded,
                    'installed': bool(executable and actual == info['version']),
                    'installed_version': actual,
                    'desktop_only': bool(info.get('desktop_only')),
                    'installable': installable,
                    'desktop_executable': str(executable) if info.get('desktop_only') and executable else '',
                    'compatible': compatible,
                    'recommended': key == platform_key,
                }
            )
        result.sort(key=lambda item: (not item['compatible'], item['channel'] != 'latest', item['platform'], item['arch']))
        return result

    def get_install_status(self) -> dict[str, Any]:
        host = self.platform_info()
        preference = linux_runtime() if host['system'] == 'linux' else 'electron'
        mode = 'builtin' if preference == 'auto' else preference
        if host['system'] == 'linux' and preference == 'electron':
            mode = 'display' if host.get('display') else 'xvfb'
        platform_key = self.detect_platform(host)
        version = QQ_VERSIONS.get(platform_key) if platform_key else None
        executable = self.get_qq_executable(platform_key) if version else None
        return {
            'current_platform': platform_key,
            'platform_info': host,
            'installed_version': self.client_version(executable, version['platform']) if executable and version else '',
            'official_download_url': 'https://im.qq.com/linuxqq/index.shtml' if host['system'] == 'linux' else 'https://im.qq.com/index/#/' + host['system'],
            'desktop_latest': QQ_VERSIONS.get('windows_x64_latest') if platform_key == 'windows_x64' else version,
            'recommended': self.get_recommended_version(),
            'installed': bool(executable),
            'installed_versions': dict(self.installed_versions),
            'qq_executable': str(executable) if executable else None,
            'install_dir': str(self.install_dir),
            'download_dir': str(self.download_dir),
            'managed_install': bool(executable and self._under_root(executable, self.install_dir)),
            'available_versions': self.list_available_versions(),
            'headless': {
                'supported': host['system'] in {'windows', 'linux'},
                'preference': preference,
                'mode': mode,
                'uses_framework_port': True,
            },
        }


_qq_manager: QQManager | None = None
_qq_manager_lock = threading.Lock()


def get_qq_manager(base_dir: str | Path | None = None) -> QQManager:
    """返回进程级管理器，其根目录始终位于框架数据目录内。"""
    global _qq_manager
    resolved = Path(base_dir or 'data/qq').expanduser().resolve()
    # Web 查询和应用启动可能从不同的工作线程同时初始化，必须共享同一组安装锁。
    with _qq_manager_lock:
        if _qq_manager is None or _qq_manager.base_dir != resolved:
            _qq_manager = QQManager(resolved)
        return _qq_manager
