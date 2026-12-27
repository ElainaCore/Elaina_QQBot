"""通过内置运行时启动 QQ NT。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import posixpath
import shutil
import stat
import sys
from pathlib import Path

from core.foundation.atomic import atomic_write_text
from core.foundation.config import cfg

log = logging.getLogger('ElainaQQ.qq_launcher')

_QQ_APPID_TABLE = (
    Path(__file__).parents[1] / 'embedded' / 'bridge' / 'qq_appid.json'
)

# 应用 ID / QUA 表按平台分前缀: 9.9.* 为 Windows, 3.2.* 为 Linux, 6.9.* 为 macOS。
_PLATFORM_PREFIXES = {'win32': '9.9', 'linux': '3.2', 'darwin': '6.9'}


def linux_runtime() -> str:
    """自定义命令自行选择运行时，框架只管理默认启动器的回退顺序。"""
    if cfg.get('settings', 'embedded_qq.command', ''):
        return 'custom'
    return str(cfg.get('settings', 'embedded_qq.linux_runtime', 'auto'))


def find_node() -> str | None:
    return shutil.which('node') or shutil.which('nodejs')


class QQLauncher:
    """构建隔离的 QQ 进程命令，同时复用同一份 QQ 安装。"""

    def __init__(self, executable: Path, bridge_entry: Path):
        self.executable = Path(executable).resolve()
        self.bridge_entry = Path(bridge_entry).resolve()
        self.launch_env: dict[str, str] = {}

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            value = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError, ValueError) as exc:
            raise RuntimeError(f'读取 QQ 版本信息失败: {path}: {exc}') from exc
        if not isinstance(value, dict):
            raise RuntimeError(f'QQ 版本信息不是 JSON 对象: {path}')
        return value

    @classmethod
    def windows_supported_versions(cls) -> frozenset[str]:
        table = cls._read_json(_QQ_APPID_TABLE)
        return frozenset(
            str(version)
            for version in table
            if version.startswith(_PLATFORM_PREFIXES['win32'])
        )

    def windows_version(self) -> str:
        """按 QQ 目录规则读取 Windows QQNT 的真实版本。"""
        base = self.executable.parent
        config_candidates = (
            base / 'versions' / 'config.json',
            base / 'resources' / 'app' / 'versions' / 'config.json',
        )
        for config_path in config_candidates:
            if not config_path.is_file():
                continue
            config = self._read_json(config_path)
            version = str(config.get('curVersion') or '').strip()
            if not version:
                raise RuntimeError(f'QQ 版本配置缺少 curVersion: {config_path}')
            return version

        package_candidates = [base / 'resources' / 'app' / 'package.json']
        versions_dir = base / 'versions'
        if versions_dir.is_dir():
            version_dirs = [item for item in versions_dir.iterdir() if item.is_dir()]
            version_dirs.sort(key=lambda item: item.stat().st_mtime_ns, reverse=True)
            package_candidates.extend(item / 'resources' / 'app' / 'package.json' for item in version_dirs)
        legacy_versions_dir = base / 'resources' / 'app' / 'versions'
        if legacy_versions_dir.is_dir():
            legacy_dirs = [item for item in legacy_versions_dir.iterdir() if item.is_dir()]
            legacy_dirs.sort(key=lambda item: item.stat().st_mtime_ns, reverse=True)
            package_candidates.extend(item / 'package.json' for item in legacy_dirs)

        for package_path in package_candidates:
            if not package_path.is_file():
                continue
            package = self._read_json(package_path)
            version = str(package.get('version') or '').strip()
            if version:
                return version
        raise RuntimeError(f'无法从 QQ 安装目录读取 Windows QQ 版本: {self.executable}')

    def validate_windows_version(self) -> str:
        version = self.windows_version()
        if version not in self.windows_supported_versions():
            raise RuntimeError(f'当前 Windows QQ {version} 不在内置兼容表中，请从接入中心安装内置兼容版或使用外部 OneBot')
        return version

    def app_dir(self) -> Path:
        base = self.executable.parent
        candidates: list[Path] = []
        if sys.platform == 'darwin':
            candidates.append(base.parent / 'Resources' / 'app')
        if sys.platform == 'win32':
            version = self.validate_windows_version()
            candidates.extend(
                (
                    base / 'versions' / version / 'resources' / 'app',
                    base / 'resources' / 'app' / 'versions' / version,
                )
            )

        versions_dir = base / 'versions'
        if versions_dir.is_dir():
            version_dirs = [item for item in versions_dir.iterdir() if item.is_dir()]
            version_dirs.sort(key=lambda item: item.stat().st_mtime_ns, reverse=True)
            for version_dir in version_dirs:
                candidates.extend((version_dir / 'resources' / 'app', version_dir))

        candidates.extend(
            (
                base / 'resources' / 'app',
                base / 'resources' / 'app' / 'versions' / 'app',
            )
        )
        for candidate in candidates:
            if candidate.is_dir() and (candidate / 'package.json').is_file():
                return candidate
        raise FileNotFoundError(f'未找到 QQ Electron app 目录: {self.executable}')

    @staticmethod
    def _linux_arch() -> str:
        machine = platform.machine().lower()
        if machine in {'x86_64', 'amd64', 'x64'}:
            return 'amd64'
        if machine in {'aarch64', 'arm64', 'armv8', 'armv8l'} or machine.startswith('arm64'):
            return 'arm64'
        raise RuntimeError(f'内置 QQ 暂不支持 Linux 架构: {machine or "unknown"}')

    def install_loader(self) -> Path:
        """在隔离副本中安装独立 Electron 入口，保留旧副本的原始入口备份。"""
        app_dir = self.app_dir()
        package_path = app_dir / 'package.json'
        backup = app_dir / 'package.json.elainaqq-original'
        loader = app_dir / 'elainaqq-loader.cjs'
        package = self._read_json(package_path)
        entry = f'./{loader.name}'
        installed = package.get('main') == entry
        if installed:
            if not backup.is_file():
                raise RuntimeError('QQ 原始入口备份缺失，请重新安装客户端')
            original = self._read_json(backup)
            if original.get('main') == entry:
                raise RuntimeError('QQ 原始入口备份指向加载器，请重新安装客户端')
        else:
            atomic_write_text(backup, json.dumps(package, ensure_ascii=False, indent=2))

        for source, target in (
            ('electron_loader.cjs', loader),
            ('grab_preload.cjs', app_dir / 'elainaqq-grab-preload.cjs'),
        ):
            text = Path(__file__).with_name(source).read_text(encoding='utf-8')
            if not target.is_file() or target.read_text(encoding='utf-8-sig') != text:
                atomic_write_text(target, text)

        if not installed:
            package['main'] = entry
            atomic_write_text(package_path, json.dumps(package, ensure_ascii=False, indent=2))
            log.info('已安装 QQ 内置加载器: %s', package_path)
        return loader

    def _framework_root(self) -> Path:
        """框架仓库根目录（core/runtime/qq/launcher.py 向上三级）。"""
        return Path(__file__).resolve().parents[3]

    def _linux_command(
        self,
        data_dir: Path,
        quick_login: str = '',
        display: str = '',
        runtime: str = 'auto',
    ) -> list[str]:
        if runtime in {'auto', 'builtin'}:
            # QQ 的 Electron 主进程提供 Node.js 和原生符号，无需显示服务。
            self.install_loader()
            self.launch_env = {'ELAINAQQ_HEADLESS_RUNTIME': 'builtin'}
            command = [str(self.executable), '--ozone-platform=headless', '--disable-gpu']
            if hasattr(os, 'geteuid') and os.geteuid() == 0:
                command.append('--no-sandbox')
            command.append(f'--user-data-dir={data_dir / "chromium"}')
        elif runtime == 'node':
            node = find_node()
            if not node:
                raise RuntimeError('未找到 Node.js，请安装 Node.js 22 或 24 并确保框架可从 PATH 找到 node')
            # 直接从只读安装目录加载原生模块，不复制客户端或写入 Electron 入口。
            self.launch_env = {'ELAINAQQ_HEADLESS_RUNTIME': 'node'}
            command = [os.path.abspath(node), str(self.bridge_entry)]
        elif runtime == 'electron':
            command = self._linux_electron_command(data_dir, display)
        else:
            raise ValueError(f'未知 Linux QQ 运行时: {runtime}')
        app_dir = self.app_dir()
        if runtime != 'electron' and (app_dir / 'wrapper.node').is_file():
            self.launch_env['ELAINAQQ_WRAPPER_PATH'] = str(app_dir / 'wrapper.node')
        version = self._read_json(app_dir / 'package.json').get('version')
        if version:
            self.launch_env['QQ_VERSION'] = str(version)
        self.launch_env['QQ_PATH'] = str(self.executable)
        if quick_login:
            command.extend(('-q', quick_login))
        return command

    def _linux_electron_command(self, data_dir: Path, display: str) -> list[str]:
        display = display or os.environ.get('DISPLAY', '')
        self.install_loader()
        if display:
            self.launch_env = {
                'DISPLAY': display,
                'ELAINAQQ_HEADLESS_RUNTIME': 'display',
            }
            command = [
                str(self.executable),
                '--no-sandbox',
            ]
        elif os.environ.get('WAYLAND_DISPLAY'):
            wayland_display = os.environ['WAYLAND_DISPLAY']
            if not os.path.isabs(wayland_display):
                runtime_dir = os.environ.get('XDG_RUNTIME_DIR', '')
                if runtime_dir:
                    wayland_display = posixpath.join(runtime_dir, wayland_display)
            self.launch_env = {
                'ELAINAQQ_HEADLESS_RUNTIME': 'wayland',
                'WAYLAND_DISPLAY': wayland_display,
            }
            command = [str(self.executable), '--no-sandbox', '--ozone-platform=wayland']
        else:
            xvfb_run = shutil.which('xvfb-run')
            if not xvfb_run:
                raise RuntimeError('Electron 兼容模式缺少显示服务，请安装 xvfb 或 xorg-x11-server-Xvfb')
            self.launch_env = {'ELAINAQQ_HEADLESS_RUNTIME': 'xvfb'}
            command = [
                xvfb_run,
                '-a',
                '-s',
                '-screen 0 1080x760x16 +extension GLX +render',
                str(self.executable),
                '--no-sandbox',
            ]
        command.append(f'--user-data-dir={data_dir / "chromium"}')
        return command

    def writable_runtime(self, runtime_root: Path, force_copy: bool = False) -> QQLauncher:
        app_dir = self.app_dir()
        package_path = app_dir / 'package.json'
        if not force_copy and os.access(app_dir, os.W_OK) and os.access(package_path, os.W_OK):
            return self

        runtime_root = Path(runtime_root).resolve()
        runtime_root.mkdir(parents=True, exist_ok=True)
        # 不复用旧 Hook 副本，也不能让不同安装路径中的同名 QQ 相互覆盖。
        identity = f'{self.executable}:{package_path.stat().st_mtime_ns}:{self.executable.stat().st_mtime_ns}'
        target_dir = runtime_root / hashlib.sha256(identity.encode()).hexdigest()[:20]
        if target_dir.is_symlink() or target_dir.resolve().parent != runtime_root or target_dir.is_relative_to(self.executable.parent):
            raise RuntimeError('QQ 隔离目录不能位于源目录中或指向其他目录')
        target_executable = target_dir / self.executable.name
        marker = target_dir / '.elainaqq-source.json'
        source_state = {
            'executable': str(self.executable),
            'mtime_ns': self.executable.stat().st_mtime_ns,
            'size': self.executable.stat().st_size,
            'package_mtime_ns': package_path.stat().st_mtime_ns,
            'package_size': package_path.stat().st_size,
        }
        current_state = None
        if marker.is_file():
            try:
                current_state = json.loads(marker.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                current_state = None
        if not target_executable.is_file() or current_state != source_state:
            if target_dir.exists():
                raise RuntimeError(f'QQ 隔离目录不完整，请先移走目录再重试: {target_dir}')
            try:
                shutil.copytree(self.executable.parent, target_dir, symlinks=True)
                marker.write_text(json.dumps(source_state, ensure_ascii=False, indent=2), encoding='utf-8')
            except Exception:
                shutil.rmtree(target_dir, ignore_errors=True)
                raise
        launcher = QQLauncher(target_executable, self.bridge_entry)
        app_dir = launcher.app_dir()
        target_root = target_dir.resolve()
        for path in (app_dir, app_dir / 'package.json'):
            resolved = path.resolve()
            try:
                resolved.relative_to(target_root)
            except ValueError as exc:
                raise RuntimeError(f'QQ 运行时链接超出隔离副本: {path}') from exc
            path.chmod(path.stat().st_mode | stat.S_IWUSR)
        return launcher

    def command(
        self,
        data_dir: Path,
        headless: bool = False,
        single_process: bool = False,
        quick_login: str = '',
        linux_display: str = '',
        linux_runtime: str = 'auto',
    ) -> list[str]:
        self.launch_env = {}
        if sys.platform.startswith('linux'):
            return self._linux_command(data_dir, quick_login, linux_display, linux_runtime)
        if sys.platform == 'win32':
            version = self.validate_windows_version()
            self.launch_env = {'QQ_VERSION': version, 'QQ_PATH': str(self.executable)}
            loader = self.install_loader()
            grab_preload = loader.with_name('elainaqq-grab-preload.cjs')
            if grab_preload.is_file() and os.environ.get('ELAINAQQ_GRAB_DISABLE') != '1':
                self.launch_env['ELAINAQQ_GRAB_PRELOAD'] = str(grab_preload)
                self.launch_env['ELAINAQQ_GRAB_NICKNAME'] = os.environ.get('ELAINAQQ_GRAB_NICKNAME', '')
                # QQ 可安装在任意盘符/深度（如 D:\QQNT\QQ.exe）；grab 日志与抢包任务
                grab_log = self._framework_root() / 'data' / 'log' / 'grab_result.jsonl'
                grab_log.parent.mkdir(parents=True, exist_ok=True)
                self.launch_env['ELAINAQQ_GRAB_LOG'] = str(grab_log)
            args = [str(self.executable), '--user-data-dir', str(data_dir / 'chromium')]
            if single_process:
                args.append('--single-process')
        else:
            # macOS 等平台：Electron 入口同样走 user-data-dir 隔离。
            args = [str(self.executable), '--user-data-dir', str(data_dir / 'chromium')]
        if os.environ.get('ELAINAQQ_CDP_PORT'):
            args.append(f'--remote-debugging-port={os.environ["ELAINAQQ_CDP_PORT"]}')
            args.append('--remote-allow-origins=*')
        if headless:
            args.insert(1, '--headless')
        if quick_login:
            args.extend(('-q', quick_login))
        return args
