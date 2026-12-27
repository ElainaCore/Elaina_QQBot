"""通过内置运行时启动 QQ NT。"""

from __future__ import annotations

import contextlib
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

log = logging.getLogger('ElainaQQ.qq_launcher')

_QQ_APPID_TABLE = (
    Path(__file__).parents[1] / 'embedded' / 'bridge' / 'qq_appid.json'
)

# 应用 ID / QUA 表按平台分前缀: 9.9.* 为 Windows, 3.2.* 为 Linux, 6.9.* 为 macOS。
_PLATFORM_PREFIXES = {'win32': '9.9', 'linux': '3.2', 'darwin': '6.9'}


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
        app_dir = self.app_dir()
        package_path = app_dir / 'package.json'
        loader_name = 'elainaqq-loader.cjs'
        loader_path = app_dir / loader_name
        package_text = package_path.read_text(encoding='utf-8-sig')
        package = json.loads(package_text)
        backup = package_path.with_name('package.json.elainaqq-original')
        original_main = package.get('main', '')
        if original_main == f'./{loader_name}' and not backup.is_file():
            raise RuntimeError('QQ 原始入口备份缺失，请重新安装客户端')
        if original_main == f'./{loader_name}' and backup.is_file():
            with contextlib.suppress(OSError, ValueError):
                original_main = json.loads(backup.read_text(encoding='utf-8')).get(
                    'main',
                    original_main,
                )
        loader_text = (
            "const path = require('path');\n"
            "const { pathToFileURL } = require('url');\n"
            'const entry = process.env.ELAINAQQ_BRIDGE_ENTRY;\n'
            f'const originalMain = {json.dumps(str(original_main), ensure_ascii=False)};\n'
            "const skipOriginalMain = process.env.ELAINAQQ_SKIP_QQ_UI === '1';\n"
            'const originalDlopen = process.dlopen;\n'
            'let bridgeStarted = false;\n'
            'function startBridge(filename) {\n'
            '  if (bridgeStarted || !entry) return;\n'
            "  // 只有 QQ 主进程（无 --type= 参数）才启动 bridge\n"
            "  if (process.argv.some((arg) => {\n"
            "    const a = String(arg);\n"
            "    return a.startsWith('--type=') || a.startsWith('--pcqq-platform-channel-handle') || a.startsWith('--loadapp');\n"
            "  })) return;\n"
            '  bridgeStarted = true;\n'
            '  if (filename) process.env.ELAINAQQ_WRAPPER_PATH = filename;\n'
            '  process.dlopen = originalDlopen;\n'
            '  import(pathToFileURL(entry).href).catch((error) => {\n'
            "    console.error('[ElainaQQ] 运行时加载失败:', error);\n"
            '    // bridge 失败不能拖垮 QQ UI（Windows Hook 模式共用进程）\n'
            '  });\n'
            '}\n'
            'const electronMod = require("electron");\n'
            'const { app, session, ipcMain } = electronMod;\n'
            'const grabPreloadPath = process.env.ELAINAQQ_GRAB_PRELOAD || "";\n'
            'const grabNickName = process.env.ELAINAQQ_GRAB_NICKNAME || "";\n'
            'if (grabPreloadPath && !process.argv.some((a) => String(a).startsWith("--type="))) {\n'
            '  let grabConfigured = false;\n'
            '  const applyPreload = (s) => {\n'
            '    try {\n'
            '      const list = (s.getPreloads && s.getPreloads()) || [];\n'
            '      if (!list.includes(grabPreloadPath)) s.setPreloads(list.concat([grabPreloadPath]));\n'
            '    } catch (e2) {}\n'
            '  };\n'
            '  const configureGrab = () => {\n'
            '    if (grabConfigured) return;\n'
            '    grabConfigured = true;\n'
            '    try {\n'
            '      if (session.defaultSession) applyPreload(session.defaultSession);\n'
            '      app.on("session-created", (s) => applyPreload(s));\n'
            '      app.on("web-contents-created", (_ev, wc) => { try { if (wc.session) applyPreload(wc.session); } catch (e3) {} });\n'
            '      console.log("[ElainaQQ] grab preload installed:", grabPreloadPath);\n'
            '    } catch (error) { console.error("[ElainaQQ] setPreload failed:", error); }\n'
            '  };\n'
            '  if (app.isReady()) configureGrab(); else app.whenReady().then(configureGrab);\n'
            '  ipcMain.handle("elainaqq:whoami", (event) => ({ wcId: event.sender.id, nickName: grabNickName }));\n'
            '  ipcMain.on("elainaqq:grab-log", (_event, text) => console.log("[ElainaQQ][grab]", text));\n'
            '  const fs = require("fs");\n'
            '  const grabLogPath = process.env.ELAINAQQ_GRAB_LOG || "";\n'
            '  ipcMain.on("elainaqq:grab-file", (_event, text) => { try { if (grabLogPath) fs.appendFileSync(grabLogPath, String(text) + "\\n"); } catch (error) {} });\n'
            '  const watchPath = grabLogPath.replace(/grab_result\\.jsonl$/, "grab_task.json");\n'
            '  let lastTaskMtime = 0;\n'
            '  const broadcastTask = (raw) => { try { const task = JSON.parse(raw); const ec = require("electron").webContents.getAllWebContents(); ec.forEach((wc) => { try { wc.send("elainaqq:grab-go", task); } catch (e4) {} }); } catch (e5) {} };\n'
            '  let watching = false;\n'
            '  const startWatch = () => { if (watching || !grabLogPath) return; watching = true; try { fs.watchFile(watchPath, { interval: 400 }, (curr, prev) => { try { if (curr.mtimeMs !== lastTaskMtime) { lastTaskMtime = curr.mtimeMs; broadcastTask(fs.readFileSync(watchPath, "utf-8")); } } catch (e6) {} }); console.log("[ElainaQQ] grab task watcher on:", watchPath); } catch (e7) {} };\n'
            '  startWatch();\n'
            '}\n'
            'process.dlopen = function(module, filename, flags) {\n'
            '  const result = flags === undefined\n'
            '    ? originalDlopen(module, filename)\n'
            '    : originalDlopen(module, filename, flags);\n'
            "  if (!bridgeStarted && typeof filename === 'string' && filename.includes('wrapper.node')) {\n"
            '    globalThis.__ELAINAQQ_WRAPPER__ = module.exports;\n'
            '    startBridge(filename);\n'
            '  }\n'
            '  return result;\n'
            '};\n'
            'try {\n'
            '  if (!skipOriginalMain && originalMain) require(path.resolve(__dirname, originalMain));\n'
            "  if (!bridgeStarted) startBridge('');\n"
            '} catch (error) {\n'
            "  console.error('[ElainaQQ] QQ 主入口加载失败:', error);\n"
            '  // 失败不设 exitCode，避免 QQ 整体退出\n'
            '}\n'
        )
        if not loader_path.is_file() or loader_path.read_text(encoding='utf-8-sig') != loader_text:
            loader_path.write_text(loader_text, encoding='utf-8')
        grab_preload_src = Path(__file__).parents[1] / 'qq' / 'grab_preload.cjs'
        if grab_preload_src.is_file():
            grab_preload_dst = app_dir / 'elainaqq-grab-preload.cjs'
            if not grab_preload_dst.is_file() or grab_preload_dst.read_text(encoding='utf-8') != grab_preload_src.read_text(encoding='utf-8'):
                shutil.copyfile(grab_preload_src, grab_preload_dst)
        expected_main = f'./{loader_name}'
        if package.get('main') != expected_main:
            if original_main and original_main != expected_main:
                backup_package = dict(package)
                backup_package['main'] = original_main
                backup.write_text(
                    json.dumps(backup_package, ensure_ascii=False, indent=2),
                    encoding='utf-8',
                )
            package['main'] = expected_main
            temporary = package_path.with_suffix('.elainaqq.tmp')
            temporary.write_text(json.dumps(package, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(temporary, package_path)
            log.info('已安装 QQ 内置加载器: %s', package_path)
        return loader_path

    def _framework_root(self) -> Path:
        """框架仓库根目录（core/runtime/qq/launcher.py 向上三级）。"""
        return Path(__file__).resolve().parents[3]

    def _linux_command(
        self,
        data_dir: Path,
        quick_login: str = '',
        display: str = '',
    ) -> list[str]:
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
                raise RuntimeError('Linux 无头运行需要 Xvfb，请先安装 xorg-x11-server-Xvfb 或 xvfb')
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
        version = self._read_json(self.app_dir() / 'package.json').get('version')
        if version:
            self.launch_env['QQ_VERSION'] = str(version)
        self.launch_env['QQ_PATH'] = str(self.executable)
        if quick_login:
            command.extend(('-q', quick_login))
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
            except Exception:
                shutil.rmtree(target_dir, ignore_errors=True)
                raise
            marker.write_text(json.dumps(source_state, ensure_ascii=False, indent=2), encoding='utf-8')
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
    ) -> list[str]:
        del single_process
        self.launch_env = {}
        if sys.platform.startswith('linux'):
            return self._linux_command(data_dir, quick_login, linux_display)
        if sys.platform == 'win32':
            version = self.validate_windows_version()
            self.launch_env = {'QQ_VERSION': version, 'QQ_PATH': str(self.executable)}
            self.install_loader()
            grab_preload = self.app_dir() / 'elainaqq-grab-preload.cjs'
            if grab_preload.is_file() and os.environ.get('ELAINAQQ_GRAB_DISABLE') != '1':
                self.launch_env['ELAINAQQ_GRAB_PRELOAD'] = str(grab_preload)
                self.launch_env['ELAINAQQ_GRAB_NICKNAME'] = os.environ.get('ELAINAQQ_GRAB_NICKNAME', '')
                # QQ 可安装在任意盘符/深度（如 D:\QQNT\QQ.exe）；grab 日志与抢包任务
                grab_log = self._framework_root() / 'data' / 'log' / 'grab_result.jsonl'
                grab_log.parent.mkdir(parents=True, exist_ok=True)
                self.launch_env['ELAINAQQ_GRAB_LOG'] = str(grab_log)
            args = [str(self.executable), '--user-data-dir', str(data_dir / 'chromium')]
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
