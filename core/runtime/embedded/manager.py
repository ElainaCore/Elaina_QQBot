"""内置 QQ 生命周期与账号隔离。"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hmac
import itertools
import json
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import psutil
from aiohttp import web

from core.foundation.branding import public_text
from core.foundation.config import cfg
from core.foundation.json_utils import loads_async
from core.foundation.tasks import finish_in_thread, invoke_callback
from core.protocols.onebot.api import get_supported_actions
from core.protocols.onebot.contract import Channel
from core.protocols.onebot.protocol import action_failed, action_ok, normalize_action_response
from core.runtime.embedded.device import device_name, stable_device_guid
from core.runtime.embedded.models import EmbeddedBot
from core.runtime.embedded.output_filter import (
    crash_dump_end,
    crash_dump_start,
    is_qq_noise,
    qq_output_level,
)
from core.runtime.embedded.packet import (
    PacketRequest,
    build_ai_characters_packet,
    build_ai_voice_packet,
    build_group_ptt_url_packet,
    build_group_sign_packet,
    build_group_special_title_packet,
    build_group_todo_packet,
    build_mini_app_packet,
    build_poke_packet,
    build_rkey_packet,
    build_unidirectional_friend_packet,
    normalize_packet_action_response,
    normalize_packet_request,
    normalize_packet_response,
    packet_response_bytes,
    parse_ai_characters_response,
    parse_ai_voice_index,
    parse_group_ptt_url_response,
    parse_mini_app_response,
    parse_oidb_response,
    parse_rkey_response,
    parse_unidirectional_friend_response,
)
from core.runtime.embedded.process_control import (
    ProcessMemoryMonitor,
    process_memory_usage,
    process_tree_pids,
    reclaim_process_pages,
    terminate_process_tree,
)
from core.runtime.qq.catalog import QQ_VERSIONS
from core.runtime.qq.distribution import QQManager, get_qq_manager
from core.runtime.qq.launcher import QQLauncher, linux_runtime
from core.services.files import write_json

log = logging.getLogger('ElainaQQ.embedded_qq')
_NODE_START_TIMEOUT = 15
_NODE_RUNTIMES = ('builtin', 'node')


class _LaunchCleanupError(Exception):
    """上次启动的进程可能仍在使用账号目录，禁止继续回退。"""


class EmbeddedQQManager:
    """每个账号启动独立 QQ 进程，同时共享一份 QQ 安装。"""

    def __init__(self, app):
        self.app = app
        self.bots: dict[str, EmbeddedBot] = {}
        self._lock = asyncio.Lock()
        self._xvfb_lock = asyncio.Lock()
        self._xvfb_process: asyncio.subprocess.Process | None = None
        self._xvfb_display = ''
        self._stopping: set[str] = set()
        self._memory_monitor = ProcessMemoryMonitor()
        self._snapshot_lock = asyncio.Lock()
        self._control_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._priority_control_queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._priority_control_pollers: set[str] = set()
        self._control_futures: dict[str, tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        self._red_packet_bot_aliases: dict[str, str] = {}
        self._hook_red_packets: dict[str, dict[str, Any]] = {}
        # 插件级红包监听器：name -> callback(self_id, packet)。
        # 使用名称注册，便于插件热卸载时幂等移除，避免重复回调。
        self._red_packet_listeners: dict[str, Any] = {}
        self._grab_agent_sessions: dict[int, Any] = {}
        self._grab_agent_lock = asyncio.Lock()
        self._bridge_runners: dict[str, web.AppRunner] = {}
        self._accounts_save_lock = asyncio.Lock()
        self._deleted_accounts_save_lock = asyncio.Lock()
        self._base_dir = Path(app._base_dir)
        self._accounts_file = self._base_dir / 'data' / 'embedded_qq' / 'accounts.json'
        self._deleted_accounts_file = self._accounts_file.with_name('deleted_accounts.json')
        self._accounts_file.parent.mkdir(parents=True, exist_ok=True)
        self._qq_manager = get_qq_manager(self._base_dir / 'data' / 'qq')
        self._deleted_bot_ids = self._load_deleted_accounts()
        self._load_accounts()

    @property
    def enabled(self) -> bool:
        return bool(cfg.get('settings', 'embedded_qq.enabled', True))

    @property
    def hookqq_mode(self) -> bool:
        """Windows 下是否启用框架托管的内置 HookQQ 启动模式。"""
        return os.name == 'nt' and bool(cfg.get('settings', 'embedded_qq.windows_hook_launch', False))

    @property
    def autostart(self) -> bool:
        """是否在框架启动后恢复内置 QQ。"""
        return not (os.name == 'nt' and not self.hookqq_mode)

    @property
    def headless(self) -> bool:
        if sys.platform.startswith('linux'):
            return True
        if os.name == 'nt' and bool(cfg.get('settings', 'embedded_qq.windows_hook_launch', False)):
            # Windows Hook 启动模式需要可见窗口（扫码登录 + 用户操作 QQ），
            return False
        return bool(cfg.get('settings', 'embedded_qq.headless', True))

    @property
    def single_process(self) -> bool:
        # Electron 单进程模式可减少进程数，但会破坏部分 QQNT 版本的登录或注入，因此仅按需启用。
        return cfg.get('settings', 'embedded_qq.single_process', False) is True

    @property
    def rss_target_mb(self) -> int:
        try:
            value = int(cfg.get('settings', 'embedded_qq.rss_target_mb', 400) or 0)
        except (TypeError, ValueError):
            value = 400
        return max(0, value)

    @property
    def swap_reclaim(self) -> bool:
        return bool(cfg.get('settings', 'embedded_qq.swap_reclaim', True))

    @property
    def linux_cgroup_helper(self) -> Path:
        raw = str(
            cfg.get(
                'settings',
                'embedded_qq.cgroup_helper',
                '/usr/local/sbin/elainaqq-cgroup',
            )
            or ''
        )
        return Path(raw)

    @property
    def qq_manager(self) -> QQManager:
        return self._qq_manager

    @staticmethod
    def _valid_id(bot_id: str) -> bool:
        return bool(
            re.fullmatch(r'[A-Za-z0-9._-]{1,80}', bot_id)
            and bot_id.strip('._')
            and bot_id.strip('._').lower() not in {'downloads', 'client', 'runtime', 'versions.json'}
            and not re.match(r'(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)', bot_id.strip('._'))
        )

    def _data_dir(self, bot_id: str) -> Path:
        result = self._data_dir_path(bot_id)
        result.mkdir(parents=True, exist_ok=True)
        return result

    def _data_dir_path(self, bot_id: str) -> Path:
        if not self._valid_id(bot_id):
            raise ValueError('内置 QQ 账号 ID 无效或与运行时目录冲突')
        raw = str(cfg.get('settings', 'embedded_qq.data_dir', 'data/qq') or 'data/qq')
        base = (self._base_dir / raw).resolve()
        target = base / bot_id.strip('._')
        if target.is_symlink() or target.resolve() != target:
            raise ValueError('内置 QQ 账号目录不能是链接')
        return target

    @staticmethod
    def _timestamp(value: object, default: float) -> float:
        if not isinstance(value, (int, float, str)):
            return default
        try:
            timestamp = float(value)
        except (ValueError, TypeError, OverflowError):
            return default
        return timestamp if math.isfinite(timestamp) else default

    def _load_accounts(self) -> None:
        records: list[dict[str, Any]] = []
        if self._accounts_file.is_file():
            try:
                raw = json.loads(self._accounts_file.read_text(encoding='utf-8'))
                if isinstance(raw, list):
                    records.extend(item for item in raw if isinstance(item, dict))
            except Exception as exc:
                log.warning('读取 QQ 账号配置失败: %s', exc)
        configured = cfg.get('settings', 'embedded_qq.accounts', []) or []
        if isinstance(configured, list):
            records.extend(item for item in configured if isinstance(item, dict))
        directories: set[Path] = set()
        for item in records:
            bot_id = str(item.get('bot_id') or item.get('uin') or '').strip()
            if not bot_id or bot_id in self.bots or bot_id in self._deleted_bot_ids or not self._valid_id(bot_id):
                continue
            try:
                directory = self._data_dir_path(bot_id)
            except (OSError, ValueError):
                log.warning('跳过目录无效的内置 QQ 账号 %s', bot_id)
                continue
            if directory in directories:
                log.warning('跳过目录重复的内置 QQ 账号 %s', bot_id)
                continue
            directories.add(directory)
            self.bots[bot_id] = EmbeddedBot(
                bot_id=bot_id,
                bridge_port=self._parse_bridge_port(item.get('bridge_port')),
                bridge_token=str(item.get('bridge_token') or secrets.token_urlsafe(32)),
                qq_version_key=str(item.get('qq_version_key') or item.get('version_key') or ''),
                qq_path=str(item.get('qq_path') or ''),
                uin=str(item.get('uin') or ''),
                nickname=str(item.get('nickname') or ''),
                force_quick_login=bool(item.get('force_quick_login', False)),
                enabled=bool(item.get('enabled', True)),
                created_at=self._timestamp(item.get('created_at'), time.time()),
                last_seen=self._timestamp(item.get('last_seen'), 0),
            )
        for bot in self.bots.values():
            self._assign_bridge_port(bot)

    @property
    def bridge_port_start(self) -> int:
        """返回内置 QQ 本机桥接端口的起始值。"""
        try:
            value = int(cfg.get('settings', 'embedded_qq.bridge_port_start', 30010))
        except (TypeError, ValueError):
            value = 30010
        return min(65535, max(1024, value))

    @staticmethod
    def _parse_bridge_port(value: Any) -> int:
        try:
            port = int(value or 0)
        except (TypeError, ValueError):
            return 0
        return port if 1 <= port <= 65535 else 0

    def _assign_bridge_port(self, bot: EmbeddedBot) -> int:
        """为账号稳定分配从配置起始值递增的桥接端口。"""
        start = self.bridge_port_start
        reserved = {item.bridge_port for item in self.bots.values() if item is not bot and start <= item.bridge_port <= 65535}
        main_port = self._parse_bridge_port(cfg.get('settings', 'server.port', 5201))
        if main_port:
            reserved.add(main_port)
        if start <= bot.bridge_port <= 65535 and bot.bridge_port not in reserved:
            return bot.bridge_port
        for port in range(start, 65536):
            if port not in reserved:
                bot.bridge_port = port
                return port
        raise RuntimeError('内置 QQ 服务端口已耗尽')

    def _load_deleted_accounts(self) -> set[str]:
        if not self._deleted_accounts_file.is_file():
            return set()
        try:
            raw = json.loads(self._deleted_accounts_file.read_text(encoding='utf-8'))
            return {str(item) for item in raw if self._valid_id(str(item))} if isinstance(raw, list) else set()
        except Exception as exc:
            log.warning('读取已删除 QQ 账号列表失败: %s', exc)
            return set()

    async def _save_deleted_accounts(self) -> None:
        async with self._deleted_accounts_save_lock:
            try:
                await write_json(self._deleted_accounts_file, sorted(self._deleted_bot_ids))
            except Exception as exc:
                log.error('保存已删除 QQ 账号列表失败: %s', exc)

    async def _save_accounts(self) -> None:
        async with self._accounts_save_lock:
            try:
                await write_json(self._accounts_file, [bot.persisted() for bot in self.bots.values()])
            except Exception as exc:
                log.error('保存 QQ 账号配置失败: %s', exc)

    def _normalize_version_key(self, version_key: str = '') -> str:
        key = str(version_key or self._qq_manager.detect_platform() or '').strip()
        if not key:
            raise ValueError('当前系统没有可用的 QQ 客户端版本')
        if key not in self._qq_manager.compatible_version_keys():
            raise ValueError('所选 QQ 版本与当前系统不兼容')
        return key

    async def create_bot(
        self,
        bot_id: str,
        nickname: str = '',
        uin: str = '',
        qq_version_key: str = '',
        force_quick_login: bool = False,
        qq_path: str = '',
    ) -> EmbeddedBot:
        async with self._lock:
            return await self._create_bot_locked(bot_id, nickname, uin, qq_version_key, force_quick_login, qq_path)

    async def _create_bot_locked(
        self,
        bot_id: str,
        nickname: str = '',
        uin: str = '',
        qq_version_key: str = '',
        force_quick_login: bool = False,
        qq_path: str = '',
    ) -> EmbeddedBot:
        bot_id = str(bot_id or uin).strip()
        if not self._valid_id(bot_id):
            raise ValueError('bot_id 只能包含字母、数字、点、下划线和短横线，长度 1-80')

        def check_directory(existing: tuple[str, ...]) -> None:
            target = self._data_dir_path(bot_id)
            if any(key != bot_id and self._data_dir_path(key) == target for key in existing):
                raise ValueError('该标识与已有账号共用数据目录，请换一个标识')

        await asyncio.to_thread(check_directory, tuple(self.bots))
        if bot_id in self._deleted_bot_ids:
            self._deleted_bot_ids.discard(bot_id)
            await self._save_deleted_accounts()
        bot = self.bots.get(bot_id)
        if bot is None:
            bot = EmbeddedBot(
                bot_id=bot_id,
                bridge_port=0,
                qq_version_key=await asyncio.to_thread(self._normalize_version_key, qq_version_key),
                qq_path=str(qq_path or ''),
                uin=str(uin or ''),
                nickname=str(nickname or ''),
                force_quick_login=bool(force_quick_login),
            )
            self.bots[bot_id] = bot
            self._assign_bridge_port(bot)
        else:
            bot.nickname = str(nickname or bot.nickname)
            bot.uin = str(uin or bot.uin)
            if qq_version_key:
                if bot.process and bot.process.returncode is None:
                    raise ValueError('请先停止机器人再切换 QQ 版本')
                bot.qq_version_key = await asyncio.to_thread(self._normalize_version_key, qq_version_key)
            bot.force_quick_login = bool(force_quick_login)
            if qq_path:
                bot.qq_path = str(qq_path)
        if not bot.qq_version_key:
            bot.qq_version_key = await asyncio.to_thread(self._normalize_version_key)
        await self._save_accounts()
        return bot

    async def set_bot_version(self, bot_id: str, version_key: str) -> EmbeddedBot:
        async with self._lock:
            bot = self.bots.get(bot_id)
            if not bot:
                raise ValueError('账号不存在')
            if bot.process and bot.process.returncode is None:
                raise ValueError('请先停止机器人再切换 QQ 版本')
            candidate = copy.copy(bot)
            candidate.qq_version_key = await asyncio.to_thread(self._normalize_version_key, version_key)
            candidate.qq_path = ''
            executable = await asyncio.to_thread(self._find_qq_path, candidate)
            bot.qq_version_key, bot.qq_path = candidate.qq_version_key, ''
            bot.status = 'offline' if executable else 'not_installed'
            bot.error = ''
            await self._save_accounts()
            return bot

    async def set_force_quick_login(self, bot_id: str, enabled: bool) -> EmbeddedBot:
        async with self._lock:
            bot = self.bots.get(bot_id)
            if not bot:
                raise ValueError('账号不存在')
            if bot.process and bot.process.returncode is None:
                raise ValueError('请先停止机器人再切换强制快速登录')
            bot.force_quick_login = bool(enabled)
            await self._save_accounts()
            return bot

    def _bridge_entry(self) -> Path:
        candidate = self._base_dir / 'core' / 'runtime' / 'embedded' / 'bridge' / 'qq_runtime.mjs'
        if candidate.is_file():
            return candidate.resolve()
        raise FileNotFoundError('未找到内置 QQ 运行时入口: core/runtime/embedded/bridge/qq_runtime.mjs')

    def _qq_path(self, bot: EmbeddedBot) -> Path:
        candidate = self._find_qq_path(bot)
        if not candidate:
            info = QQ_VERSIONS.get(bot.qq_version_key, {})
            version = str(info.get('version') or bot.qq_version_key)
            raise FileNotFoundError(f'未安装机器人所选 QQ {version}，请先在 Web 面板安装')
        return candidate

    def _find_qq_path(self, bot: EmbeddedBot | None = None) -> Path | None:
        key = bot.qq_version_key if bot else ''
        configured = bot.qq_path if bot else ''
        if key and not configured and key not in self._qq_manager.compatible_version_keys():
            return None
        if not configured and (not key or key == self._qq_manager.detect_platform()):
            configured = cfg.get('settings', 'embedded_qq.qq_path', '') or os.environ.get('QQ_PATH', '')
        if configured:
            candidate = self._base_dir / Path(str(configured)).expanduser()
            if candidate.is_dir():
                names = ('QQ.exe',) if sys.platform == 'win32' else ('qq', 'QQ', 'linuxqq')
                candidate = next((candidate / name for name in names if (candidate / name).is_file()), candidate)
            if candidate.is_file() and candidate.name.lower() in {'qq', 'qq.exe', 'linuxqq'}:
                return candidate.resolve()
            if bot and bot.qq_path:
                return None
        return self._qq_manager.get_qq_executable(key or None)

    def qq_ready(self, bot: EmbeddedBot | None = None) -> bool:
        return bool(cfg.get('settings', 'embedded_qq.command', '') or self._find_qq_path(bot))

    async def _ensure_xvfb(self) -> str:
        if not sys.platform.startswith('linux'):
            return ''
        async with self._xvfb_lock:
            if self._xvfb_process and self._xvfb_process.returncode is None:
                return self._xvfb_display

            # 桌面部署应复用用户现有的显示会话，不应因为没有 Xvfb 而拒绝启动。
            display = os.environ.get('DISPLAY', '')
            if display:
                self._xvfb_display = display
                return display
            if os.environ.get('WAYLAND_DISPLAY'):
                return ''

            executable = await asyncio.to_thread(shutil.which, 'Xvfb')
            if not executable:
                raise RuntimeError('Electron 兼容模式缺少显示服务，请安装 xvfb 或 xorg-x11-server-Xvfb')

            def free_display() -> int | None:
                return next(
                    (number for number in range(90, 200) if not Path(f'/tmp/.X{number}-lock').exists() and not Path(f'/tmp/.X11-unix/X{number}').exists()), None
                )

            display_number = await asyncio.to_thread(free_display)
            if display_number is None:
                raise RuntimeError('没有可用的 Xvfb display')

            display = f':{display_number}'
            process = await asyncio.create_subprocess_exec(
                executable,
                display,
                '-screen',
                '0',
                '1080x760x16',
                '+extension',
                'GLX',
                '+render',
                '-nolisten',
                'tcp',
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            socket_path = Path(f'/tmp/.X11-unix/X{display_number}')
            try:
                for _ in range(50):
                    if await asyncio.to_thread(socket_path.exists):
                        self._xvfb_process = process
                        self._xvfb_display = display
                        return display
                    if process.returncode is not None:
                        break
                    await asyncio.sleep(0.1)
                raise RuntimeError(f'Xvfb 启动失败: {display}')
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                with contextlib.suppress(Exception):
                    await process.wait()
                raise

    async def _stop_xvfb(self) -> None:
        async with self._xvfb_lock:
            process = self._xvfb_process
            self._xvfb_process = None
            self._xvfb_display = ''
            if not process or process.returncode is not None:
                return
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                with contextlib.suppress(Exception):
                    await process.wait()

    def _command(self, bot: EmbeddedBot, data_dir: Path, runtime: str) -> tuple[list[str], dict[str, str]]:
        configured = cfg.get('settings', 'embedded_qq.command', '')
        if configured:
            command = (
                [str(item) for item in configured]
                if isinstance(configured, list)
                else shlex.split(str(configured), posix=os.name != 'nt')
            )
            if not command:
                raise ValueError('内置 QQ 启动命令为空')
            if os.name == 'nt':
                command = [arg.strip('"') for arg in command]
                qq_path = self._command_qq_path(command) or self._qq_path(bot)
                launcher = QQLauncher(qq_path, self._bridge_entry())
                return command, {'QQ_PATH': str(qq_path), 'QQ_VERSION': launcher.validate_windows_version()}
            return command, {'DISPLAY': self._xvfb_display} if self._xvfb_display else {}
        qq_path = self._qq_path(bot)
        launcher = QQLauncher(qq_path, self._bridge_entry())
        if runtime != 'node':
            # Electron 需要写入加载器，始终保留干净的安装源。
            launcher = launcher.writable_runtime(self._qq_manager.base_dir / 'runtime', force_copy=True)
        command = launcher.command(
            data_dir,
            headless=self.headless,
            single_process=self.single_process,
            quick_login=bot.uin if bot.force_quick_login else '',
            linux_display=self._xvfb_display,
            linux_runtime=runtime,
        )
        if sys.platform.startswith('linux'):
            command = self._linux_cgroup_command(bot, command)
        return command, dict(launcher.launch_env)

    @staticmethod
    def _command_qq_path(command: list[str]) -> Path | None:
        for item in command:
            candidate = Path(str(item))
            if candidate.name.lower() in {'qq', 'qq.exe', 'linuxqq'} and candidate.is_file():
                return candidate.resolve()
        return None

    def _packet_backend_env(self) -> dict[str, str]:
        mode = str(
            os.environ.get('ELAINAQQ_PACKET_BACKEND')
            or cfg.get('settings', 'embedded_qq.packet_backend', 'auto')
            or 'auto'
        )
        bypass = cfg.get('settings', 'embedded_qq.packet_bypass', {}) or {}
        if not isinstance(bypass, dict):
            bypass = {}
        bypass = {
            key: bool(bypass.get(key, False))
            for key in ('hook', 'window', 'module', 'process', 'container', 'js')
        }
        return {
            'ELAINAQQ_PACKET_BACKEND': mode,
            'ELAINAQQ_PACKET_VERBOSE': (
                os.environ.get('ELAINAQQ_PACKET_VERBOSE')
                or ('1' if cfg.get('settings', 'embedded_qq.packet_verbose', False) else '0')
            ),
            'ELAINAQQ_PACKET_O3_HOOK': (
                os.environ.get('ELAINAQQ_PACKET_O3_HOOK')
                or ('1' if cfg.get('settings', 'embedded_qq.packet_o3_hook', False) else '0')
            ),
            'ELAINAQQ_PACKET_BYPASS': (
                os.environ.get('ELAINAQQ_PACKET_BYPASS')
                or json.dumps(bypass, ensure_ascii=True, separators=(',', ':'))
            ),
        }

    def _env(
        self,
        bot: EmbeddedBot,
        data_dir: Path,
        command: list[str] | None = None,
        launch_env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        # _start_bridge 已在主循环选定并绑定端口，工作线程只读取快照。
        manager_url = f'http://127.0.0.1:{bot.bridge_port}'
        env = os.environ.copy()
        env.pop('ELAINAQQ_SIGN_SERVER', None)
        env.pop('SIGN_SERVER_URL', None)
        configured_command = cfg.get('settings', 'embedded_qq.command', '')
        bridge_entry = str(self._bridge_entry())

        env.update(
            {
                'ELAINAQQ_EMBEDDED': '1',
                'ELAINAQQ_BOT_ID': bot.bot_id,
                'ELAINAQQ_MANAGER_URL': manager_url,
                'ELAINAQQ_MANAGER_TOKEN': bot.bridge_token,
                'ELAINAQQ_BASE_DIR': str(self._base_dir),
                'ELAINAQQ_DATA_DIR': str(data_dir),
                'ELAINAQQ_BOT_UIN': bot.uin,
                'ELAINAQQ_ONEBOT_ACTIONS': json.dumps(get_supported_actions(), ensure_ascii=True),
                'HOME': str(data_dir),
                'ELAINAQQ_HEADLESS': '1' if self.headless else '0',
                'ELAINAQQ_DEVICE_GUID': stable_device_guid(bot.bot_id),
                'ELAINAQQ_DEVICE_NAME': device_name(bot.bot_id),
                'ELAINAQQ_WINDOWS_HOOK_LAUNCH': (
                    '1' if os.name == 'nt'
                    and bool(cfg.get('settings', 'embedded_qq.windows_hook_launch', False))
                    else '0'
                ),
                'ELAINAQQ_ATTACH_MODE': (
                    '1' if os.name == 'nt'
                    and bool(cfg.get('settings', 'embedded_qq.windows_hook_launch', False))
                    else '0'
                ),
            }
        )
        env.update(self._packet_backend_env())
        if os.name == 'nt':
            # Windows QQ 会从进程环境读取这些用户目录。
            app_data = data_dir / 'appdata'
            local_data = data_dir / 'localappdata'
            profile = data_dir / 'profile'
            # QQ 初始化前需要创建用户目录。
            profile.mkdir(parents=True, exist_ok=True)
            (profile / 'AppData' / 'Roaming').mkdir(parents=True, exist_ok=True)
            (profile / 'AppData' / 'Local').mkdir(parents=True, exist_ok=True)
            app_data.mkdir(parents=True, exist_ok=True)
            local_data.mkdir(parents=True, exist_ok=True)
            env.update(
                {
                    'APPDATA': str(app_data),
                    'LOCALAPPDATA': str(local_data),
                    'USERPROFILE': str(data_dir / 'profile'),
                }
            )
        if sys.platform.startswith('linux'):
            env.pop('NODE_OPTIONS', None)
            env.pop('NODE_PATH', None)
            if not configured_command:
                for key in (
                    'ELECTRON_RUN_AS_NODE', 'ELAINAQQ_WORKER_TEST', 'ELAINAQQ_PROCESS_TYPE',
                    'ELAINAQQ_WRAPPER_PATH', 'ELAINAQQ_HEADLESS_RUNTIME',
                ):
                    env.pop(key, None)
            if launch_env and launch_env.get('ELAINAQQ_HEADLESS_RUNTIME') in _NODE_RUNTIMES:
                env.pop('DISPLAY', None)
                env.pop('WAYLAND_DISPLAY', None)
                env.pop('QQ_VERSION', None)
            env['MALLOC_ARENA_MAX'] = '2'
            env['MALLOC_TRIM_THRESHOLD_'] = '131072'
            # 每账号独立 XDG 运行时目录，避免多实例争用同一套运行时锁。
            runtime_dir = data_dir / 'xdg-runtime'
            runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            env['XDG_RUNTIME_DIR'] = str(runtime_dir)
            env['XDG_CONFIG_HOME'] = str(data_dir / '.config')
            env['XDG_CACHE_HOME'] = str(data_dir / '.cache')
            env['XDG_DATA_HOME'] = str(data_dir / '.local' / 'share')
        env['ELAINAQQ_BRIDGE_ENTRY'] = bridge_entry
        if launch_env:
            env.update(launch_env)

        command_qq = self._command_qq_path(command or [])
        validated_qq = launch_env.get('QQ_PATH') if launch_env else ''
        configured_qq = cfg.get('settings', 'embedded_qq.qq_path', '') or os.environ.get('QQ_PATH', '')
        if validated_qq:
            env['QQ_PATH'] = str(Path(validated_qq).resolve())
        elif command_qq:
            env['QQ_PATH'] = str(command_qq)
        elif configured_qq:
            env['QQ_PATH'] = str(Path(str(configured_qq)).resolve())
        elif not configured_command:
            env['QQ_PATH'] = str(self._qq_path(bot))
        elif command:
            for item in command:
                executable = Path(item)
                if executable.is_file() and executable.name.lower() in {'qq', 'qq.exe', 'linuxqq'}:
                    env['QQ_PATH'] = str(executable.resolve())
                    break
        return env

    async def _start_bridge(self, bot: EmbeddedBot) -> None:
        """为单个内置 QQ 启动仅限本机访问的控制桥接服务。"""
        if bot.bot_id in self._bridge_runners:
            return
        def authorize(request: web.Request) -> None:
            supplied = request.headers.get('X-Elaina-Bridge-Token', '')
            if not supplied or not hmac.compare_digest(supplied.encode(), bot.bridge_token.encode()):
                raise web.HTTPUnauthorized(text='桥接令牌无效')

        async def read_payload(request: web.Request) -> dict[str, Any]:
            authorize(request)
            try:
                payload = await loads_async(await request.read())
            except (ValueError, UnicodeDecodeError) as exc:
                raise web.HTTPBadRequest(text='请求正文必须是 JSON 对象') from exc
            if not isinstance(payload, dict):
                raise web.HTTPBadRequest(text='JSON 根节点必须是对象')
            incoming_bot_id = str(payload.get('bot_id') or '')
            if incoming_bot_id and incoming_bot_id != bot.bot_id:
                raise web.HTTPForbidden(text='账号连接无效')
            payload['bot_id'] = bot.bot_id
            return payload

        async def handle_event(request: web.Request) -> web.Response:
            handled = await self.handle_event(await read_payload(request))
            if not handled:
                raise web.HTTPServiceUnavailable(text='内置 QQ 未初始化')
            return web.json_response({'success': True})

        async def handle_action(request: web.Request) -> web.Response:
            payload = await read_payload(request)
            bot_id = str(payload.get('bot_id') or '')
            action = str(payload.get('action') or '')
            params = payload.get('params') or {}
            if not bot_id or bot_id not in self.bots:
                raise web.HTTPForbidden(text='账号不存在')
            peer = request.remote or ''
            if not peer.startswith('127.') and peer != '::1':
                raise web.HTTPForbidden(text='仅限本机调用')
            try:
                result = await self.action(bot_id, action, params)
            except Exception as error:
                result = {'status': 'failed', 'retcode': 1500, 'data': None, 'message': str(error), 'wording': '', 'echo': ''}
            return web.json_response(result)

        async def handle_red_packet(request: web.Request) -> web.Response:
            handled = await self.handle_red_packet(await read_payload(request))
            if not handled:
                raise web.HTTPServiceUnavailable(text='内置 QQ 红包接口未初始化')
            return web.json_response({'success': True})

        async def poll_control(request: web.Request) -> web.Response:
            authorize(request)
            requested = str(request.query.get('bot_id') or '')
            if requested and requested != bot.bot_id:
                raise web.HTTPForbidden(text='账号连接无效')
            command = await self.next_control_command(bot.bot_id)
            if command is None:
                return web.Response(status=204)
            return web.json_response(command)

        async def poll_priority_control(request: web.Request) -> web.Response:
            authorize(request)
            requested = str(request.query.get('bot_id') or '')
            if requested and requested != bot.bot_id:
                raise web.HTTPForbidden(text='账号连接无效')
            command = await self.next_control_command(bot.bot_id, priority=True)
            if command is None:
                return web.Response(status=204)
            return web.json_response(command)

        async def resolve_control(request: web.Request) -> web.Response:
            payload = await read_payload(request)
            if not self.resolve_control_command(bot.bot_id, payload):
                raise web.HTTPNotFound(text='命令不存在或已过期')
            return web.json_response({'success': True})

        bridge_app = web.Application(client_max_size=4 * 1024 * 1024)
        bridge_app.add_routes(
            [
                web.post('/api/embedded/events', handle_event),
                web.post('/api/embedded/red-packets', handle_red_packet),
                web.post('/api/embedded/action', handle_action),
                web.get('/api/embedded/control/poll', poll_control),
                web.get('/api/embedded/control/priority-poll', poll_priority_control),
                web.post('/api/embedded/control/result', resolve_control),
            ]
        )
        # 先分配端口再建 runner：_assign_bridge_port 可能失败，提前执行可避免
        # 已经 setup 的 runner 因异常逃逸而泄漏。
        start = self.bridge_port_start
        assigned = self._assign_bridge_port(bot)
        if assigned is None:
            raise RuntimeError('无法为内置 QQ 分配服务端口')
        runner = web.AppRunner(bridge_app, access_log=None)
        await runner.setup()

        reserved = {item.bridge_port for item in self.bots.values() if item is not bot and start <= item.bridge_port <= 65535}
        main_port = self._parse_bridge_port(cfg.get('settings', 'server.port', 5201))
        if main_port:
            reserved.add(main_port)
        candidates = itertools.chain(
            (assigned,),
            range(start, assigned),
            range(assigned + 1, 65536),
        )
        last_error: OSError | None = None
        for port in candidates:
            if port in reserved:
                continue
            site = web.TCPSite(runner, '127.0.0.1', port)
            try:
                await site.start()
            except OSError as exc:
                last_error = exc
                with contextlib.suppress(Exception):
                    await site.stop()
                continue
            bot.bridge_port = port
            self._bridge_runners[bot.bot_id] = runner
            await self._save_accounts()
            log.debug('内置 QQ 服务已启动 [%s]', bot.bot_id)
            return

        await runner.cleanup()
        raise RuntimeError('无法绑定内置 QQ 服务端口，请检查配置') from last_error

    async def _stop_bridge(self, bot_id: str) -> None:
        runner = self._bridge_runners.pop(bot_id, None)
        if runner is not None:
            with contextlib.suppress(Exception):
                await runner.cleanup()

    def _linux_cgroup_command(
        self,
        bot: EmbeddedBot,
        command: list[str],
    ) -> list[str]:
        if not sys.platform.startswith('linux') or self.rss_target_mb <= 0:
            return command
        helper = self.linux_cgroup_helper
        if not helper.is_file() or not shutil.which('sudo'):
            return command
        target = self.rss_target_mb * 1024 * 1024
        script = (
            'helper=$1; bot=$2; target=$3; shift 3; '
            'if ! sudo -n "$helper" enter "$bot" "$$" "$target"; then '
            'echo "[ElainaQQ] cgroup 初始化失败，继续启动 QQ" >&2; fi; '
            'exec "$@"'
        )
        return [
            '/bin/sh',
            '-c',
            script,
            'elainaqq',
            str(helper),
            bot.bot_id,
            str(target),
            *command,
        ]

    def _reclaim_linux_cgroup(
        self,
        bot_id: str,
        target: int,
        amount: int,
    ) -> bool:
        if not sys.platform.startswith('linux') or not self.swap_reclaim:
            return False
        helper = self.linux_cgroup_helper
        if not helper.is_file() or not shutil.which('sudo'):
            return False
        try:
            result = subprocess.run(
                [
                    'sudo',
                    '-n',
                    str(helper),
                    'reclaim',
                    bot_id,
                    str(target),
                    str(amount),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode:
                log.debug(
                    'Linux QQ cgroup 回收跳过 [%s]: %s',
                    bot_id,
                    (result.stderr or result.stdout).strip(),
                )
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    async def start_enabled(self) -> None:
        if not self.enabled or not self.autostart:
            return
        for bot_id, bot in list(self.bots.items()):
            if bot.enabled:
                await self.start(bot_id)

    def _prepare_launch(self, bot: EmbeddedBot, data_dir: Path, runtime: str) -> tuple[list[str], dict[str, str], Path, str]:
        """目录准备、版本检查和命令解析均在同一工作线程完成。"""
        command, launch_env = self._command(bot, data_dir, runtime)
        command_qq = self._command_qq_path(command)
        cwd = command_qq.parent if command_qq else data_dir
        if command_qq and sys.platform.startswith('linux'):
            cwd = self._bridge_entry().parent
        env = self._env(bot, data_dir, command, launch_env)
        mode = launch_env.get('ELAINAQQ_HEADLESS_RUNTIME', '') or 'qq-runtime'
        if self._xvfb_process and launch_env.get('DISPLAY') == self._xvfb_display:
            mode = 'xvfb'
        return command, env, cwd, mode

    @staticmethod
    async def _wait_node_ready(process: asyncio.subprocess.Process) -> None:
        """登录服务初始化完成前由启动器独占 stdout，随后交给常规输出任务。"""
        assert process.stdout is not None
        detail = ''
        try:
            async with asyncio.timeout(_NODE_START_TIMEOUT):
                while True:
                    try:
                        raw = await process.stdout.readline()
                    except ValueError:
                        continue  # 跳过超过 StreamReader 上限的原生日志
                    if not raw:
                        code = await process.wait()
                        raise RuntimeError(f'Node 初始化时退出，退出码 {code}' + (f'（{detail}）' if detail else ''))
                    if raw.strip() == b'ELAINAQQ_NODE_READY':
                        return
                    line = raw.decode('utf-8', 'replace').strip()
                    if line and not is_qq_noise(line):
                        log.debug('[QQ Node] %s', line)
                        # Electron 可能先打印无关的系统库警告，优先保留桥接的失败原因。
                        if '启动失败' in line or '加载失败' in line or (not detail and qq_output_level(line) >= logging.WARNING):
                            detail = line[-320:]
        except TimeoutError as exc:
            raise RuntimeError(f'Node 初始化超时（{_NODE_START_TIMEOUT} 秒）') from exc

    @staticmethod
    async def _discard_launch(process: asyncio.subprocess.Process) -> None:
        """回收本次启动的独立进程组，包括继承了输出管道的 Electron 子进程。"""
        try:
            killpg = getattr(os, 'killpg', None)
            with contextlib.suppress(ProcessLookupError):
                if killpg is not None:
                    killpg(process.pid, getattr(signal, 'SIGKILL', 9))
                elif process.returncode is None:
                    process.kill()
            if process.returncode is None or (process.stdout and not process.stdout.at_eof()):
                async with asyncio.timeout(5):
                    await process.communicate()
        except (OSError, RuntimeError) as exc:
            raise _LaunchCleanupError(f'未能回收 QQ 启动进程组 {process.pid}，已停止回退') from exc

    async def _spawn_qq(self, bot: EmbeddedBot, data_dir: Path, runtime: str) -> asyncio.subprocess.Process:
        command, env, cwd, mode = await finish_in_thread(self._prepare_launch, copy.copy(bot), data_dir, runtime)
        kwargs: dict[str, Any] = {
            'env': env,
            'cwd': str(cwd),
            'stdout': asyncio.subprocess.PIPE,
            'stderr': asyncio.subprocess.STDOUT,
            'limit': 1024 * 1024,
        }
        if os.name == 'nt':
            flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
            if self.headless:
                flags |= getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            kwargs['creationflags'] = flags
        else:
            kwargs['start_new_session'] = True
        process = await asyncio.create_subprocess_exec(*command, **kwargs)
        if mode in _NODE_RUNTIMES:
            try:
                await self._wait_node_ready(process)
            except BaseException:
                await self._discard_launch(process)
                raise
        bot.launch_mode = mode
        return process

    async def _launch_qq(self, bot: EmbeddedBot, data_dir: Path) -> asyncio.subprocess.Process:
        if not sys.platform.startswith('linux'):
            return await self._spawn_qq(bot, data_dir, 'electron')
        mode = linux_runtime()
        if mode == 'custom':
            if await asyncio.to_thread(shutil.which, 'Xvfb'):
                await self._ensure_xvfb()
            return await self._spawn_qq(bot, data_dir, mode)
        attempts = (*_NODE_RUNTIMES, 'electron') if mode == 'auto' else (mode,)
        labels = {'builtin': 'QQ 自带 Node.js', 'node': '系统 Node.js', 'electron': 'Electron 兼容模式'}
        errors = []
        for index, runtime in enumerate(attempts):
            try:
                if runtime == 'electron':
                    await self._ensure_xvfb()
                return await self._spawn_qq(bot, data_dir, runtime)
            except (OSError, RuntimeError) as exc:
                if mode != 'auto':
                    raise
                # 隔离副本写入失败时，copytree 可能逐文件汇总上百条错误。
                detail = public_text(exc)
                if len(detail) > 480:
                    detail = detail[:480] + '…'
                errors.append(f'{labels[runtime]} 启动失败（{detail}）')
                if index + 1 < len(attempts):
                    log.warning('内置 QQ [%s] %s，尝试%s', bot.bot_id, errors[-1], labels[attempts[index + 1]])
        raise RuntimeError('。'.join(errors))

    async def _stop_unused_xvfb(self) -> None:
        if not any(bot.launch_mode == 'xvfb' and bot.process and bot.process.returncode is None for bot in self.bots.values()):
            await self._stop_xvfb()

    async def start(self, bot_id: str) -> EmbeddedBot:
        async with self._lock:
            bot = self.bots.get(bot_id)
            if bot is None:
                bot = await self._create_bot_locked(bot_id)
            if not self.enabled:
                bot.status, bot.error = 'error', '内置 QQ 已禁用'
                return bot
            if os.name == 'nt' and not self.hookqq_mode:
                bot.status = 'error'
                bot.error = '当前为普通注入 QQ 模式；请使用“QQ 注入”，或开启内置 HookQQ 模式'
                await self._save_accounts()
                return bot
            if bot.process and bot.process.returncode is None:
                return bot
            if not await asyncio.to_thread(self.qq_ready, copy.copy(bot)):
                bot.enabled = True
                bot.status = 'not_installed'
                bot.error = '请在接入中心的“内置 QQ”页安装所选版本'
                if bot.qq_version_key and bot.qq_version_key not in await asyncio.to_thread(self._qq_manager.compatible_version_keys):
                    bot.error = '已有账号选择的 QQ 版本不适用于当前系统，请重新选择并安装本机版本'
                elif bot.qq_path:
                    bot.error = '找不到账号指定的 QQ 路径，请检查路径或重新选择版本'
                bot.qr_code = bot.qr_url = ''
                await self._save_accounts()
                return bot
            bot.enabled = True
            bot.status, bot.error = 'logging_in', ''
            bot.launch_mode = ''
            bot.qr_code = bot.qr_url = ''
            try:
                data_dir = await finish_in_thread(self._data_dir, bot.bot_id)
                await self._start_bridge(bot)
                process = await self._launch_qq(bot, data_dir)
                bot.process = process
                bot.output_task = asyncio.create_task(self._read_output(bot), name=f'qq-output-{bot.bot_id}')
                if sys.platform.startswith('linux'):
                    bot.reclaim_task = asyncio.create_task(
                        self._reclaim_process_memory(bot, process),
                        name=f'qq-reclaim-{bot.bot_id}',
                    )
                await self._save_accounts()
                log.debug(
                    '内置 QQ 已启动: %s (PID=%s, mode=%s, bridge=127.0.0.1:%s)',
                    bot.bot_id,
                    process.pid,
                    bot.launch_mode,
                    bot.bridge_port,
                )
            except asyncio.CancelledError:
                if not bot.process or bot.process.returncode is not None:
                    await self._stop_bridge(bot.bot_id)
                    await self._stop_unused_xvfb()
                    bot.status = 'offline'
                raise
            except Exception as exc:
                await self._stop_bridge(bot.bot_id)
                await self._stop_unused_xvfb()
                bot.status, bot.error = 'error', public_text(exc)
                await self._save_accounts()
                log.error('内置 QQ 启动失败 [%s]: %s', bot.bot_id, public_text(exc), exc_info=True)
            return bot

    _process_tree_pids = staticmethod(process_tree_pids)
    _terminate_process_tree = staticmethod(terminate_process_tree)

    def _drop_grab_agent_session(self, pid: int) -> None:
        """关闭并移除某个 PID 的抢包会话，避免 PID 复用后误用失效句柄。"""
        session = self._grab_agent_sessions.pop(pid, None)
        if session is None:
            return
        with contextlib.suppress(Exception):
            session.close()

    async def stop(self, bot_id: str, disable: bool = True) -> bool:
        # 与 start 共用生命周期锁：否则 stop 可能在 start 等待子进程创建的
        # 间隙执行，读到 process=None 就返回，随后 start 恢复并拉起一个
        # 无人跟踪、无法再停止的 QQ 进程。
        async with self._lock:
            return await self._stop_locked(bot_id, disable)

    async def _stop_locked(self, bot_id: str, disable: bool = True) -> bool:
        bot = self.bots.get(bot_id)
        if not bot:
            return True
        if bot.reclaim_task and bot.reclaim_task is not asyncio.current_task():
            bot.reclaim_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bot.reclaim_task
        bot.reclaim_task = None
        process = bot.process
        if process:
            self._stopping.add(bot_id)
            try:
                data_dir = await asyncio.to_thread(self._data_dir_path, bot.bot_id)
                captured_pids = await asyncio.to_thread(self._process_tree_pids, process.pid, data_dir)
                await self._terminate_process_tree(
                    process, data_dir, captured_pids,
                    parent_first=bot.launch_mode in {'builtin', 'display', 'wayland', 'xvfb'},
                )
                bot.process = None
                if bot.output_task and bot.output_task is not asyncio.current_task():
                    with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                        await asyncio.wait_for(bot.output_task, 3)
                bot.output_task = None
            finally:
                self._stopping.discard(bot_id)
            # 进程已结束：关闭其抢包会话，避免句柄泄漏与 PID 复用误用。
            if process.pid:
                self._drop_grab_agent_session(process.pid)
        self._unregister_bot_aliases(bot)
        self._cancel_control_commands(bot_id)
        await self._stop_bridge(bot_id)
        bot.status = 'offline'
        if disable:
            bot.enabled = False
        await self._save_accounts()
        await self._stop_unused_xvfb()
        return True

    async def delete_bot(self, bot_id: str, cleanup_data: bool = False) -> bool:
        """删除一个内置 QQ 账号占位，并可选清理其独立登录目录。"""
        async with self._lock:
            bot = self.bots.get(bot_id)
            if not bot:
                return False
            await self._stop_locked(bot_id, disable=False)
            data_dir = await asyncio.to_thread(self._data_dir_path, bot.bot_id)
            self.bots.pop(bot_id, None)
            self._deleted_bot_ids.add(bot_id)
            await self._save_deleted_accounts()
            await self._save_accounts()
            if cleanup_data and await asyncio.to_thread(data_dir.exists):
                base_raw = str(cfg.get('settings', 'embedded_qq.data_dir', 'data/qq') or 'data/qq')
                base_dir = Path(base_raw)
                if not base_dir.is_absolute():
                    base_dir = self._base_dir / base_dir
                base_dir = await asyncio.to_thread(base_dir.resolve)
                if data_dir.parent != base_dir:
                    raise ValueError('账号数据目录不在内置 QQ 数据根目录内')
                await finish_in_thread(shutil.rmtree, data_dir)
            return True

    async def stop_all(self) -> None:
        await asyncio.gather(*(self.stop(bot_id, disable=False) for bot_id in list(self.bots)), return_exceptions=True)
        await self._stop_xvfb()

    async def stop_version(self, version_key: str) -> None:
        default = await asyncio.to_thread(self._qq_manager.detect_platform)
        targets = [bot.bot_id for bot in self.bots.values() if (bot.qq_version_key or default) == version_key]
        await asyncio.gather(*(self.stop(bot_id, disable=False) for bot_id in targets), return_exceptions=True)

    def _control_queue(
        self,
        bot_id: str,
        *,
        priority: bool = False,
    ) -> asyncio.Queue[dict[str, Any]]:
        queues = self._priority_control_queues if priority else self._control_queues
        queue = queues.get(bot_id)
        if queue is None:
            queue = asyncio.Queue(maxsize=64 if priority else 32)
            queues[bot_id] = queue
        return queue

    async def next_control_command(
        self,
        bot_id: str,
        timeout: float = 25.0,
        *,
        priority: bool = False,
    ) -> dict[str, Any] | None:
        bot = self.bots.get(bot_id)
        if not bot or not bot.process or bot.process.returncode is not None:
            return None
        if priority:
            self._priority_control_pollers.add(bot_id)
            try:
                return await asyncio.wait_for(
                    self._control_queue(bot_id, priority=True).get(),
                    timeout,
                )
            except TimeoutError:
                return None
            finally:
                # 本轮优先轮询结束（无论取到命令还是超时）后必须移除标记，
                # 否则常规轮询会永远不再兜底消费优先队列，红包等命令将一直滞留。
                self._priority_control_pollers.discard(bot_id)

        regular_queue = self._control_queue(bot_id)
        priority_queue = self._control_queue(bot_id, priority=True)
        regular_get = asyncio.create_task(regular_queue.get())
        priority_get = (
            asyncio.create_task(priority_queue.get())
            if bot_id not in self._priority_control_pollers
            else None
        )
        try:
            waiters = (regular_get,) if priority_get is None else (priority_get, regular_get)
            done, _pending = await asyncio.wait(
                waiters,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                return None
            if priority_get is not None and priority_get in done:
                command = priority_get.result()
                if regular_get in done:
                    # 常规队列满时不能静默丢弃：其调用方仍在等 future，
                    # 会白等 30s 超时。改为立即回填失败结果。
                    regular_command = regular_get.result()
                    try:
                        regular_queue.put_nowait(regular_command)
                    except asyncio.QueueFull:
                        self._fail_control_command(
                            regular_command, 'QQ 运行时控制队列已满', 1500
                        )
                return command
            return regular_get.result()
        finally:
            for task in (regular_get, priority_get):
                if task is None:
                    continue
                if not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (regular_get, priority_get) if task is not None),
                return_exceptions=True,
            )

    def _fail_control_command(self, command: dict[str, Any], message: str, retcode: int) -> None:
        """立即以失败结果结算某条控制命令，避免其调用方空等超时。"""
        request_id = str(command.get('request_id') or '')
        pending = self._control_futures.get(request_id)
        if not pending:
            return
        _pending_bot_id, future = pending
        if not future.done():
            future.set_result(action_failed(message, retcode))

    def resolve_control_command(self, bot_id: str, payload: dict[str, Any]) -> bool:
        request_id = str(payload.get('request_id') or '')
        pending = self._control_futures.get(request_id)
        if not pending:
            return False
        pending_bot_id, future = pending
        if pending_bot_id != bot_id or future.done():
            return False
        result = payload.get('result')
        future.set_result(result if isinstance(result, dict) else {})
        return True

    def _cancel_control_commands(self, bot_id: str, message: str = '机器人已停止') -> None:
        for _request_id, (pending_bot_id, future) in list(self._control_futures.items()):
            if pending_bot_id == bot_id and not future.done():
                future.set_result(
                    action_failed(message, 1500)
                )
        for queues in (self._control_queues, self._priority_control_queues):
            queue = queues.pop(bot_id, None)
            if queue:
                while not queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
        self._priority_control_pollers.discard(bot_id)
        self._red_packet_bot_aliases = {
            self_id: target
            for self_id, target in self._red_packet_bot_aliases.items()
            if target != bot_id
        }

    async def _control_call(
        self,
        bot_id: str,
        command: dict[str, Any],
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        bot = self.bots.get(bot_id)
        if not bot or not bot.process or bot.process.returncode is not None:
            return action_failed('机器人未运行', 1404)
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._control_futures[request_id] = (bot_id, future)
        # 红包查询/领取始终走独立队列；普通轮询本身兼容兜底消费，避免启动竞态。
        priority = command.get('type') in {'query_red_packet', 'grab_red_packet', 'set_poll_groups'}
        queue = self._control_queue(bot_id, priority=priority)
        try:
            item = {'request_id': request_id, **command}
            if priority:
                try:
                    queue.put_nowait(item)
                except asyncio.QueueFull:
                    return action_failed('红包优先控制队列已满', 1500)
            else:
                try:
                    await asyncio.wait_for(queue.put(item), timeout=2)
                except TimeoutError:
                    # 入队超时（非机器人响应超时），明确区分以便排查。
                    return action_failed('QQ 运行时控制队列繁忙，请稍后重试', 1500)
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            return action_failed('ElainaQQ QQ 运行时响应超时', 1500)
        finally:
            self._control_futures.pop(request_id, None)

    async def action(self, bot_id: str, action: str, params: dict | None = None) -> dict:
        params = params or {}
        if action == 'send_packet':
            try:
                packet = normalize_packet_request(params)
            except ValueError as error:
                return action_failed(str(error), 1400)
            response = await self._send_packet(bot_id, packet)
            return normalize_packet_action_response(response, wait_response=packet.wait_response)
        if action == 'set_group_special_title':
            return await self._set_group_special_title(bot_id, params)
        if action in {'send_poke', 'friend_poke', 'group_poke'}:
            try:
                packet = build_poke_packet(params)
            except ValueError as error:
                return action_failed(str(error), 1400)
            return await self._oidb_void_action(bot_id, action, packet)
        if action in {'grab_red_packet', 'qq_grab_red_packet'}:
            bill_no = str(params.get('bill_no') or '')
            context = params.get('context') if isinstance(params.get('context'), dict) else None
            if context:
                bill_no = str(context.get('bill_no') or bill_no)
                # 外部重放：上下文含 pc_body 等完整参数，走 bridge 原生 grabRedBag
                self._hook_red_packets[bill_no] = {
                    'grab_source': 'bridge',
                    'bill_no': bill_no,
                    'red_packet_type': int(context.get('red_packet_type') or 0),
                    'wishing': str(context.get('wishing') or ''),
                    'group_id': str(context.get('group_id') or ''),
                    'group_name': str(context.get('group_name') or ''),
                    'sender_id': str(context.get('sender_id') or ''),
                    'sender_name': str(context.get('sender_name') or ''),
                    'time': 0,
                    'chat_type': int(context.get('chat_type') or 2),
                    'peer_uid': str(context.get('peer_uid') or ''),
                    'self_nick': str(context.get('self_nick') or ''),
                    'url': str(context.get('pc_body') or ''),
                    'key': str(context.get('string_index') or bill_no),
                    'msg_seq': int(context.get('msg_seq') or 0),
                    'raw_wallet': '',
                }
            return await self.grab_red_packet(
                str(params.get('self_id') or bot_id or ''),
                bill_no,
                send_password_after=bool(params.get('send_password_after')),
            )
        if action == 'query_red_packet':
            return await self.query_red_packet(
                str(params.get('self_id') or bot_id or ''),
                str(params.get('bill_no') or ''),
            )
        if action == 'set_poll_groups':
            return await self._control_call(bot_id, {'type': action, **params})
        if action in {'nc_get_rkey', 'get_rkey', 'get_rkey_server'}:
            return await self._get_rkeys(bot_id, action)
        if action in {'set_group_todo', 'complete_group_todo', 'cancel_group_todo'}:
            return await self._group_todo_action(bot_id, action, params)
        if action in {'set_group_sign', 'send_group_sign'}:
            bot = self.bots.get(bot_id)
            try:
                packet = build_group_sign_packet(bot.uin if bot else '', params.get('group_id'))
            except ValueError as error:
                return action_failed(str(error), 1400)
            return await self._oidb_void_action(bot_id, action, packet)
        if action == 'get_unidirectional_friend_list':
            bot = self.bots.get(bot_id)
            try:
                packet = build_unidirectional_friend_packet(bot.uin if bot else '')
                data = await self._packet_bytes(bot_id, action, packet)
                return action_ok(parse_unidirectional_friend_response(data))
            except ValueError as error:
                return action_failed(str(error), 1500)
        if action == 'get_ai_characters':
            try:
                packet = build_ai_characters_packet(params.get('group_id'), params.get('chat_type', 1))
                data = await self._packet_bytes(bot_id, action, packet)
                return action_ok(parse_ai_characters_response(data))
            except (TypeError, ValueError) as error:
                return action_failed(str(error), 1400)
        if action in {'get_ai_record', 'send_group_ai_record'}:
            return await self._ai_voice_action(bot_id, action, params)
        if action == 'get_mini_app_ark':
            try:
                packet = build_mini_app_packet(params)
                data = await self._packet_bytes(bot_id, action, packet)
                raw = str(params.get('rawArkData') or '').casefold() == 'true'
                return action_ok(parse_mini_app_response(data, raw=raw))
            except (TypeError, ValueError, json.JSONDecodeError) as error:
                return action_failed(str(error), 1400)
        return await self._control_call(
            bot_id,
            {'type': 'action', 'action': action, 'params': params},
        )

    async def _send_packet(self, bot_id: str, packet: PacketRequest) -> dict[str, Any]:
        # Windows 注入模式：无 Node 子进程，hook 桥直连 QQ 内部发包函数。
        bridge = self._hook_bridge_for(bot_id)
        if bridge is not None:
            try:
                reply = await bridge.request(packet.cmd, packet.data, reply_timeout=40.0)
            except (ConnectionError, TimeoutError) as exc:
                return action_failed(str(exc), 1500)
            return {'status': 'ok', 'retcode': 0, 'data': reply.hex()}
        return await self._control_call(
            bot_id,
            {'type': 'packet', 'packet': packet.bridge_payload()},
        )

    def _hook_bridge_for(self, bot_id: str):
        """按 uin/bot_id 查找存活接管桥（Windows 注入模式）。"""
        target = str(bot_id or '').strip()
        if not target:
            return None
        for bridge in self.app._hook_bridges.values():
            if str(bridge.status.uin or '') == target and bridge.status.control_open:
                return bridge
        return None

    async def _packet_bytes(self, bot_id: str, action: str, packet: PacketRequest) -> bytes:
        response = normalize_packet_response(await self._send_packet(bot_id, packet))
        if response['status'] == 'failed':
            raise ValueError(response.get('message') or response.get('wording') or f'{action} 调用失败')
        return packet_response_bytes(response.get('data'))

    async def _oidb_void_action(self, bot_id: str, action: str, packet: PacketRequest) -> dict[str, Any]:
        try:
            parse_oidb_response(await self._packet_bytes(bot_id, action, packet))
            return action_ok()
        except ValueError as error:
            return action_failed(str(error), 1500)

    async def _get_rkeys(self, bot_id: str, action: str) -> dict[str, Any]:
        try:
            values = parse_rkey_response(await self._packet_bytes(bot_id, action, build_rkey_packet()))
        except ValueError as error:
            return action_failed(str(error), 1500)
        if action == 'nc_get_rkey':
            return action_ok(values)
        if action == 'get_rkey':
            return action_ok([
                {
                    'type': 'private' if item['type'] == 10 else 'group',
                    'rkey': item['rkey'],
                    'created_at': item['time'],
                    'ttl': item['ttl'],
                }
                for item in values
            ])
        private = next((item for item in values if item['type'] == 10), None)
        group = next((item for item in values if item['type'] == 20), None)
        ttl_values = [item['ttl'] for item in (private, group) if item and item['ttl']]
        return action_ok({
            'private_rkey': private['rkey'] if private else None,
            'group_rkey': group['rkey'] if group else None,
            'expired_time': int(time.time()) + min(ttl_values) if ttl_values else None,
            'name': 'ElainaQQ',
        })

    async def _group_todo_action(self, bot_id: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
        sequence = str(params.get('message_seq') or '').strip()
        if not sequence and params.get('message_id') is not None:
            response = normalize_action_response(
                await self._control_call(bot_id, {
                    'type': 'action',
                    'action': 'get_msg',
                    'params': {'message_id': params.get('message_id')},
                }),
                action=action,
            )
            if response['status'] == 'failed':
                return response
            message = response.get('data')
            if not isinstance(message, dict):
                return action_failed('消息详情无效，无法读取消息序号', 1400)
            sequence = str(message.get('real_seq') or message.get('message_seq') or '').strip()
        try:
            packet = build_group_todo_packet(params.get('group_id'), sequence, action)
        except ValueError as error:
            return action_failed(str(error), 1400)
        return await self._oidb_void_action(bot_id, action, packet)

    async def _ai_voice_action(self, bot_id: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
        index = None
        session_id = uuid.uuid4().int & 0xFFFFFFFF
        try:
            for _attempt in range(30):
                packet = build_ai_voice_packet(
                    params.get('group_id'), params.get('character'), params.get('text'),
                    session_id=session_id,
                )
                index = parse_ai_voice_index(await self._packet_bytes(bot_id, action, packet))
                if index:
                    break
            if not index:
                raise ValueError('AI 语音生成未返回语音数据')
            if action == 'send_group_ai_record':
                return action_ok({'message_id': 0})
            packet = build_group_ptt_url_packet(params.get('group_id'), index)
            return action_ok(parse_group_ptt_url_response(await self._packet_bytes(bot_id, action, packet)))
        except (TypeError, ValueError) as error:
            return action_failed(str(error), 1500)

    async def _set_group_special_title(self, bot_id: str, params: dict[str, Any]) -> dict[str, Any]:
        group_id = str(params.get('group_id') or '').strip()
        user_id = str(params.get('user_id') or '').strip()
        if not group_id.isdecimal() or not user_id:
            return action_failed('群号或成员 QQ 无效', 1400)
        resolved = normalize_action_response(
            await self._control_call(bot_id, {'type': 'resolve_uid', 'user_id': user_id}),
            action='set_group_special_title',
        )
        if resolved['status'] == 'failed':
            return resolved
        uid = str(resolved.get('data') or '').strip()
        try:
            packet = build_group_special_title_packet(group_id, uid, params.get('special_title', ''))
        except ValueError as error:
            return action_failed(str(error), 1400)
        return await self._oidb_void_action(bot_id, 'set_group_special_title', packet)

    async def handle_red_packet(self, payload: dict[str, Any]) -> bool:
        """接收内置桥红包并送入统一 OneBot 事件管线。"""
        bot_id = str(payload.get('bot_id') or '').strip()
        bot = self.bots.get(bot_id)
        packet = payload.get('red_packet')
        if not isinstance(packet, dict):
            return False
        if bot is not None:
            bot.last_seen = time.time()
        self_id = str(payload.get('self_id') or (bot.uin if bot else '') or bot_id)
        if not self_id:
            return False
        self._red_packet_bot_aliases[self_id] = bot_id
        self._cache_red_packet(packet, grab_source='bridge')
        log.info(
            '[%s] 检测到红包: bill_no=%s type=%s group=%s sender=%s',
            self_id,
            packet.get('bill_no'),
            packet.get('red_packet_type'),
            packet.get('group_id') or packet.get('peer_uin'),
            packet.get('sender_name') or packet.get('sender_id'),
        )
        await self._notify_red_packet_listeners(self_id, packet)
        return await self.app.ingest_event(
            self._red_packet_event(self_id, packet),
            self_id,
            source=Channel.EMBEDDED,
        )

    def _red_packet_bot_id(self, self_id: str) -> str:
        self_id = str(self_id or '').strip()
        if self_id in self.bots:
            return self_id
        cached = self._red_packet_bot_aliases.get(self_id)
        if cached in self.bots:
            return cached
        for bot_id, bot in self.bots.items():
            if str(bot.uin or '') == self_id:
                self._red_packet_bot_aliases[self_id] = bot_id
                return bot_id
        return ''

    async def dispatch_hook_red_packet(self, self_id: str, packet: dict[str, Any]) -> None:
        """Windows 注入模式：把 hook 桥解析出的红包送入统一事件管线。"""
        self_id = str(self_id or '').strip()
        if not self_id or not isinstance(packet, dict) or not packet.get('bill_no'):
            return
        self._red_packet_bot_aliases[self_id] = self_id
        self._cache_red_packet(packet, grab_source='agent')
        await self._notify_red_packet_listeners(self_id, packet)
        await self.app.ingest_event(
            self._red_packet_event(self_id, packet),
            self_id,
            source=Channel.INJECTED,
        )

    def register_red_packet_listener(self, name: str, callback: Any) -> None:
        """注册红包监听器，供插件在加载时订阅原生红包事件。

        ``callback`` 接收 ``(self_id, packet)``，可为同步函数或异步函数。
        同名注册会覆盖旧回调，保证插件热重载不会产生重复领取。
        """
        key = str(name or '').strip()
        if not key:
            raise ValueError('红包监听器名称不能为空')
        if not callable(callback):
            raise TypeError('红包监听器必须是可调用对象')
        self._red_packet_listeners[key] = callback
        log.debug('已注册红包监听器: %s', key)

    def unregister_red_packet_listener(self, name: str) -> None:
        """注销红包监听器；重复注销按幂等操作处理。"""
        key = str(name or '').strip()
        if key:
            self._red_packet_listeners.pop(key, None)
            log.debug('已注销红包监听器: %s', key)

    async def _notify_red_packet_listeners(self, self_id: str, packet: dict[str, Any]) -> None:
        """通知插件监听器；单个插件失败不影响统一 OneBot 事件分发。"""
        for name, callback in tuple(self._red_packet_listeners.items()):
            try:
                await invoke_callback(callback, self_id, dict(packet))
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
                log.warning('监听器的子任务已取消: %s', name)
            except Exception:  # noqa: BLE001 - 插件隔离
                log.exception('红包监听器执行失败: %s', name)

    def _cache_red_packet(self, packet: dict[str, Any], *, grab_source: str) -> None:
        bill_no = str(packet.get('bill_no') or '').strip()
        if not bill_no:
            return
        cached = dict(packet)
        cached.setdefault('grab_source', grab_source)
        self._hook_red_packets[bill_no] = cached
        while len(self._hook_red_packets) > 500:
            self._hook_red_packets.pop(next(iter(self._hook_red_packets)))

    def remember_red_packet_event(self, event: Any) -> None:
        """从统一事件对象保存红包领取所需上下文。"""
        extra = getattr(event, 'extra', {})
        packet = extra.get('red_packet') if isinstance(extra, dict) else None
        if not isinstance(packet, dict):
            return
        source = 'agent' if str(getattr(event, 'source', '') or '') == str(Channel.INJECTED) else 'bridge'
        self._cache_red_packet(packet, grab_source=source)

    @staticmethod
    def _red_packet_event(self_id: str, packet: dict[str, Any]) -> dict[str, Any]:
        """构造渠道无关的标准 OneBot 红包通知事件。"""
        packet = dict(packet)
        group_id = packet.get('group_id') or None
        user_id = packet.get('sender_id') or packet.get('peer_uid') or 0
        try:
            event_time = int(packet.get('time') or time.time())
        except (TypeError, ValueError):
            event_time = int(time.time())
        return {
            'post_type': 'notice',
            'notice_type': 'red_packet',
            'sub_type': 'receive',
            'self_id': str(self_id),
            'time': event_time,
            'group_id': group_id,
            'user_id': user_id,
            '_extra': {'red_packet': packet},
        }

    async def grab_red_packet(
        self, self_id: str, bill_no: str, *, send_password_after: bool = False,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """通过指定内置 QQ 账号直接调用原生 grabRedBag。"""
        bot_id = self._red_packet_bot_id(self_id)
        bill_no = str(bill_no or '').strip()
        # 红包来源决定领取通道：
        cached = self._hook_red_packets.get(bill_no) if bill_no else None
        source = str(cached.get('grab_source') or '') if isinstance(cached, dict) else ''
        if source == 'agent':
            return await self._grab_via_agent(self_id, bill_no)
        if not bot_id:
            return await self._grab_via_agent(self_id, bill_no)
        if not bill_no:
            return {
                'ok': False, 'amount': 0, 'err_code': -6,
                'err_msg': '缺少红包 bill_no',
            }
        response = await self._control_call(
            bot_id,
            {
                'type': 'grab_red_packet',
                'bill_no': bill_no,
                'send_password_after': bool(send_password_after),
                **({'context': context} if context else {}),
            },
            timeout=15,
        )
        if response.get('status') == 'failed':
            return {
                'ok': False,
                'amount': 0,
                'err_code': int(response.get('retcode') or -7),
                'err_msg': str(response.get('message') or '红包领取接口失败'),
            }
        result = response.get('data')
        if isinstance(result, dict):
            return result
        return {
            'ok': False, 'amount': 0, 'err_code': -8,
            'err_msg': '红包领取接口返回格式错误',
        }

    def _find_hook_qq_pid(self) -> int | None:
        """找 hook-runtime QQ 主进程；找不到再退回任意 QQ 主进程。"""
        try:
            import psutil
        except ImportError:
            return None
        fallback = None
        for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
            try:
                if (proc.info['name'] or '').lower() != 'qq.exe':
                    continue
                parent = proc.parent()
                if parent is not None and (parent.name() or '').lower() == 'qq.exe':
                    continue
                cmdline = ' '.join(proc.info['cmdline'] or [])
                if 'hook-runtime' in cmdline:
                    return proc.info['pid']
                if fallback is None:
                    fallback = proc.info['pid']
            except (psutil.Error, OSError):
                continue
        return fallback




    @staticmethod
    def _wallet_grab_params(raw_hex: str) -> dict[str, str]:
        """从 WalletElem hex 提取 grabRedBag 参数候选。"""
        try:
            raw = bytes.fromhex(raw_hex or '')
        except ValueError:
            return {}
        from core.runtime.embedded.hook_msgpush import _wallet_get, _wallet_str

        item = _wallet_get(raw, 1)
        if not isinstance(item, bytes):
            return {}
        detail = _wallet_get(item, 3)
        url = _wallet_str(detail if isinstance(detail, bytes) else b'', 14)
        key = _wallet_str(item, 10)
        reserve = _wallet_str(item, 18)  # f18: 32位hex 票据（pbReserve 候选）
        params: dict[str, str] = {}
        if url:
            params['pcBody'] = url
        if key:
            params['index'] = key
        if reserve:
            params['pbReserve'] = reserve
        return params


    async def _grab_via_agent(self, self_id: str, bill_no: str) -> dict[str, Any]:
        """Windows 注入模式：通过 qq-grab-agent 在 QQ 进程内领取。"""
        if sys.platform != 'win32':
            return {
                'ok': False, 'amount': 0, 'err_code': -5,
                'err_msg': '当前平台无注入模式，无法领取',
            }
        if not bill_no:
            return {'ok': False, 'amount': 0, 'err_code': -6, 'err_msg': '缺少红包 bill_no'}
        packet = self._hook_red_packets.get(bill_no)
        if packet is None:
            return {
                'ok': False, 'amount': 0, 'err_code': -2,
                'err_msg': '红包上下文不存在或已过期（重启后需重新收到红包消息）',
            }
        # 注入模式目标 QQ：优先接管桥所在的 QQ，否则任意 hook-runtime QQ 主进程。
        bridge = self._hook_bridge_for(self_id)
        target_pid = bridge.pid if bridge is not None else self._find_hook_qq_pid()
        if target_pid is None:
            return {
                'ok': False, 'amount': 0, 'err_code': -3,
                'err_msg': '未找到可注入的 QQ 主进程（QQ 未运行）',
            }
        from core.runtime.embedded.grab_agent import GrabAgentError, GrabAgentInjector

        agent_dirs = [
            # v8：HookAssemble 改为逐参数原始 dump（str+24B hex），校准参数映射
            self._base_dir / 'core' / 'native' / 'qq-grab-agent' / 'v8',
            # v3 目录存放当前验证过的 v6.x agent（双管道 + 正确 grab 链路）；
            self._base_dir / 'core' / 'native' / 'qq-grab-agent' / 'v3',
            self._base_dir / 'core' / 'native' / 'qq-grab-agent',
        ]
        async with self._grab_agent_lock:
            session = self._grab_agent_sessions.get(target_pid)
            if session is None:
                injector = None
                for d in agent_dirs:
                    candidate = GrabAgentInjector(d)
                    if candidate.available:
                        injector = candidate
                        break
                if injector is None:
                    return {
                        'ok': False, 'amount': 0, 'err_code': -9,
                        'err_msg': 'agent DLL 缺失，请先编译 qq-grab-agent',
                    }
                try:
                    await asyncio.to_thread(injector.inject, target_pid)
                    session = await asyncio.to_thread(injector.connect, 30.0)
                except GrabAgentError as exc:
                    return {
                        'ok': False, 'amount': 0, 'err_code': -10,
                        'err_msg': f'agent 注入失败: {exc}',
                    }
                if session is None:
                    return {'ok': False, 'amount': 0, 'err_code': -12, 'err_msg': '会话不可用'}
                self._grab_agent_sessions[target_pid] = session
        try:
            status = session.request({'op': 'status'}, timeout_seconds=10.0)
        except (GrabAgentError, OSError) as exc:
            # 进程退出/PID 复用会让旧会话失效；丢弃后下次请求会重新注入。
            self._drop_grab_agent_session(target_pid)
            return {
                'ok': False, 'amount': 0, 'err_code': -12,
                'err_msg': f'agent 会话已失效: {exc}',
            }
        if not status.get('inst'):
            return {
                'ok': False, 'amount': 0, 'err_code': -11,
                'err_msg': '尚未捕获 KernelMsgService 实例（等待消息事件触发，或手动点一次红包校准）',
            }
        wallet_params = self._wallet_grab_params(str(packet.get('raw_wallet') or ''))
        # LiteLoader QQNT-Grab-RedBag 语义：
        group_id = str(packet.get('group_id') or '')
        raw_chat_type = packet.get('chat_type')
        chat_type = int(raw_chat_type if raw_chat_type is not None else 2)
        payload = {
            'op': 'grab',
            'pcBody': wallet_params.get('pcBody', '') or str(packet.get('url') or ''),
            'index': wallet_params.get('index', '') or str(packet.get('key') or ''),
            'pbReserve': '',
            'name': str(packet.get('self_nick') or ''),
            'wishing': str(packet.get('wishing') or ''),
            'peerUid': str(packet.get('peer_uid') or group_id),
            'recvUin': int(group_id) if group_id.isdigit() else 0,
            'recvType': chat_type,
            'msgSeq': int(packet.get('msg_seq') or 0),
        }
        try:
            result = await asyncio.to_thread(session.request, payload, 60.0)
        except GrabAgentError as exc:
            return {'ok': False, 'amount': 0, 'err_code': -12, 'err_msg': str(exc)}
        code = int(result.get('code') or 0)
        data = str(result.get('data') or '')
        log.info('[%s] agent grabRedBag 原始响应: code=%s data=%s', self_id, code, data[:500])
        amount = 0
        try:
            import json as _json
            parsed = _json.loads(data) if data.startswith('{') else {}
            detail = parsed.get('recvdOrder') or parsed.get('grabRedBagRsp') or parsed
            amount = int(str(detail.get('amount') or 0))
        except Exception:
            amount = 0
        ok = code == 0 and amount > 0
        if code == 0 and amount == 0:
            # code=0 但无金额：QQ 回调数据为空，多半参数不匹配（tag/uid 类错误）或已领完
            detail = data[:200] or '回调数据为空（参数不匹配或红包已领完）'
            log.warning('[%s] grabRedBag code=0 但金额为空: %s', self_id, detail)
        return {
            'ok': ok,
            'amount': amount,
            'err_code': code,
            'err_msg': data or ('领取成功' if ok else f'grabRedBag 响应异常 code={code}'),
        }

    async def query_red_packet(self, self_id: str, bill_no: str) -> dict[str, Any]:
        """查询指定内置 QQ 缓存的红包详情，不执行领取。"""
        bot_id = self._red_packet_bot_id(self_id)
        bill_no = str(bill_no or '').strip()
        if not bot_id:
            return {'ok': False, 'err_code': -5, 'err_msg': '内置 QQ 账号不存在'}
        if not bill_no:
            return {'ok': False, 'err_code': -6, 'err_msg': '缺少红包 bill_no'}
        response = await self._control_call(
            bot_id,
            {'type': 'query_red_packet', 'bill_no': bill_no},
            timeout=5,
        )
        if response.get('status') == 'failed':
            return {
                'ok': False,
                'err_code': int(response.get('retcode') or -7),
                'err_msg': str(response.get('message') or '红包详情查询失败'),
            }
        result = response.get('data')
        if isinstance(result, dict):
            return result
        return {'ok': False, 'err_code': -8, 'err_msg': '红包详情返回格式错误'}

    async def refresh_qr(self, bot_id: str) -> dict:
        bot = self.bots.get(bot_id)
        if not bot:
            return {'success': False, 'error': '账号不存在'}
        result = await self._control_call(bot_id, {'type': 'refresh_qr'})
        if result.get('status') == 'failed':
            return {'success': False, 'error': str(result.get('message') or '刷新二维码失败')}
        return result

    def _sync_qr_code(self, bot: EmbeddedBot) -> None:
        if bot.status != 'waiting_qr':
            bot.qr_code = bot.qr_url = ''

    def _unregister_bot_aliases(self, bot: EmbeddedBot, keep: str = '') -> None:
        """清理账号切换过程中遗留的临时 bot_id 或旧 QQ 注册。"""
        keep = str(keep or '')
        aliases = {str(bot.bot_id or ''), str(bot.uin or '')}
        for alias in aliases:
            if alias and alias != keep:
                self.app.adapter.unregister_local_bot(alias, owner=(Channel.EMBEDDED, bot.bot_id))
        self.app.adapter.unregister_identity_alias(bot.bot_id, owner=(Channel.EMBEDDED, bot.bot_id))

    async def on_onebot_connected(self, bot_id: str, self_id: str) -> None:
        bot = self.bots.get(bot_id)
        if not bot:
            return
        self_id = str(self_id or '').strip()
        self._unregister_bot_aliases(bot, self_id)
        bot.uin = str(self_id)
        self.app.adapter.register_identity_alias(bot.bot_id, bot.uin, owner=(Channel.EMBEDDED, bot.bot_id))
        bot.status = 'online'
        bot.enabled = True
        bot.error = ''
        bot.qr_code = bot.qr_url = ''
        bot.last_seen = time.time()
        await self._save_accounts()
        if sys.platform.startswith('linux') and bot.process:
            if not bot.reclaim_task or bot.reclaim_task.done():
                bot.reclaim_task = asyncio.create_task(
                    self._reclaim_process_memory(bot, bot.process, (10, 50)),
                    name=f'qq-reclaim-{bot.bot_id}',
                )

    async def handle_event(self, payload: dict) -> bool:
        """接收 ElainaQQ QQ 运行时回传的状态和 OneBot 事件。"""
        bot_id = str(payload.get('bot_id') or payload.get('self_id') or '').strip()
        if not bot_id:
            return False
        bot = self.bots.get(bot_id)
        if not bot:
            return False
        bot.last_seen = time.time()

        runtime = payload.get('runtime')
        if isinstance(runtime, dict):
            previous_uin = bot.uin
            incoming_uin = str(runtime.get('loginUin') or runtime.get('uin') or bot.uin)
            if previous_uin and incoming_uin and previous_uin != incoming_uin:
                self.app.adapter.unregister_local_bot(previous_uin, owner=(Channel.EMBEDDED, bot.bot_id))
                self.app.adapter.unregister_identity_alias(bot.bot_id, owner=(Channel.EMBEDDED, bot.bot_id))
            if incoming_uin and incoming_uin != bot.bot_id:
                self.app.adapter.unregister_local_bot(bot.bot_id, owner=(Channel.EMBEDDED, bot.bot_id))
            bot.status = str(runtime.get('status') or bot.status)
            if bot.status in {'logging_in', 'waiting_qr', 'authorizing', 'online'}:
                bot.enabled = True
            bot.uin = incoming_uin
            bot.nickname = str(runtime.get('nickname') or bot.nickname)
            if 'qrcodeBase64' in runtime or 'qrcode' in runtime:
                qr_code = str(runtime.get('qrcodeBase64') or runtime.get('qrcode') or '')
                bot.qr_code = qr_code
            if 'qrcodeUrl' in runtime:
                qr_url = str(runtime.get('qrcodeUrl') or '')
                bot.qr_url = qr_url
            bot.error = str(runtime.get('error') or '')
            self._sync_qr_code(bot)
            if bot.uin and bot.status == 'online':
                self.app.adapter.register_identity_alias(bot.bot_id, bot.uin, owner=(Channel.EMBEDDED, bot.bot_id))

                self.app.adapter.register_local_bot(
                    bot.uin,
                    lambda action, params, bot_key=bot.bot_id: self.action(
                        bot_key,
                        action,
                        params,
                    ),
                    channel=Channel.EMBEDDED, owner=(Channel.EMBEDDED, bot.bot_id),
                )
            elif bot.status != 'online':
                self._unregister_bot_aliases(bot)
            await self._save_accounts()

        event = payload.get('event')
        if not isinstance(event, dict):
            return True
        reported = event.get('self_id') or event.get('selfId') or event.get('selfUin')
        if bot.uin and reported and str(reported) not in {bot.uin, bot.bot_id}:
            return False

        # 内置 QQ 与现有进程共用事件管线，保留接入渠道。
        source = Channel.EMBEDDED
        if event.get('_source') == Channel.INJECTED:
            source = Channel.INJECTED
        return await self.app.ingest_event(event, bot.uin or bot_id, source=source)

    async def _reclaim_process_memory(
        self,
        bot: EmbeddedBot,
        process: asyncio.subprocess.Process,
        delays: tuple[int, ...] = (15, 60, 180, 300),
    ) -> None:
        try:
            cycle = 0
            while True:
                delay = delays[min(cycle, len(delays) - 1)]
                await asyncio.sleep(delay)
                if bot.process is not process or process.returncode is not None:
                    return
                before = await asyncio.to_thread(self._process_memory_usage, process.pid)
                target = self.rss_target_mb * 1024 * 1024
                swap = await asyncio.to_thread(psutil.swap_memory)
                required = max(before['rss'] - target, 64 * 1024 * 1024)
                use_swap = bool(
                    self.swap_reclaim
                    and bot.status == 'online'
                    and target > 0
                    and before['rss'] > target + 32 * 1024 * 1024
                    and swap.free > required + 256 * 1024 * 1024
                )
                cgroup_reclaimed = False
                if use_swap:
                    cgroup_reclaimed = await asyncio.to_thread(
                        self._reclaim_linux_cgroup,
                        bot.bot_id,
                        target,
                        max(before['rss'] - target, 32 * 1024 * 1024),
                    )
                reclaimed = await asyncio.to_thread(
                    self._reclaim_process_pages,
                    process.pid,
                    use_swap and not cgroup_reclaimed,
                )
                self._memory_monitor.invalidate(bot.bot_id)
                if use_swap:
                    await asyncio.sleep(3)
                    after = await asyncio.to_thread(self._process_memory_usage, process.pid)
                    log.info(
                        'Linux QQ RSS 已受控 [%s]: %.1f MB -> %.1f MB，Swap %.1f MB',
                        bot.bot_id,
                        before['rss'] / 1024 / 1024,
                        after['rss'] / 1024 / 1024,
                        after['swap'] / 1024 / 1024,
                    )
                else:
                    log.debug(
                        'Linux QQ 已回收闲置文件页 [%s]: %.1f MB',
                        bot.bot_id,
                        reclaimed['file'] / 1024 / 1024,
                    )
                cycle += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug('Linux QQ 文件页回收跳过 [%s]: %s', bot.bot_id, exc)
        finally:
            if bot.reclaim_task is asyncio.current_task():
                bot.reclaim_task = None

    _reclaim_process_pages = staticmethod(reclaim_process_pages)
    _process_memory_usage = staticmethod(process_memory_usage)

    async def on_onebot_disconnected(self, bot_id: str, self_id: str) -> None:
        bot = self.bots.get(bot_id)
        if not bot or (bot.uin and bot.uin != str(self_id)):
            return
        running = bool(bot.process and bot.process.returncode is None)
        bot.status = 'logging_in' if running else 'offline'
        await self._save_accounts()

    def _memory_snapshot(self, bot: EmbeddedBot) -> dict[str, Any]:
        return self._memory_monitor.snapshot(bot.bot_id, bot.process)

    _is_qq_noise = staticmethod(is_qq_noise)
    _qq_output_level = staticmethod(qq_output_level)
    _crash_dump_start = staticmethod(crash_dump_start)
    _crash_dump_end = staticmethod(crash_dump_end)

    async def _read_output(self, bot: EmbeddedBot) -> None:
        process = bot.process
        if not process or not process.stdout:
            return
        suppress_crash_dump = False
        crash_reported = False
        crash_summary: list[str] = []
        error_summary: list[str] = []
        try:
            while True:
                try:
                    raw = await process.stdout.readline()
                except ValueError:
                    # asyncio 已丢弃超过缓冲上限的单行，继续排空管道以免子进程阻塞。
                    log.debug('QQ 输出单行过长，已跳过')
                    continue
                if not raw:
                    break
                line = public_text(raw.decode('utf-8', 'replace').rstrip())
                if not line or bot.bot_id in self._stopping or bot.process is not process:
                    continue
                if '二维码解码URL:' in line:
                    if bot.status in {'starting', 'logging_in', 'waiting_qr'}:
                        bot.qr_url = line.split('二维码解码URL:', 1)[1].strip()
                        bot.status = 'waiting_qr'
                        await self._save_accounts()
                    continue
                elif '二维码已保存到' in line:
                    self._sync_qr_code(bot)
                    await self._save_accounts()
                    continue
                if self._crash_dump_start(line):
                    suppress_crash_dump = True
                    if 'FATAL:' in line or '[BuglyService.cpp][buglySignalHandler]' in line:
                        crash_reported = True
                        if len(crash_summary) < 4:
                            crash_summary.append(line[-240:])
                    continue
                if suppress_crash_dump:
                    if '[BuglyService.cpp][buglySignalHandler]' in line:
                        crash_reported = True
                        if len(crash_summary) < 4:
                            crash_summary.append(line[-240:])
                    if (
                        any(
                            marker in line
                            for marker in (
                                'Signal name:',
                                'Message of signal code:',
                                'Error number of signal:',
                            )
                        )
                        and len(crash_summary) < 4
                    ):
                        crash_summary.append(line[-160:])
                    if self._crash_dump_end(line):
                        suppress_crash_dump = False
                    continue
                if not self._is_qq_noise(line):
                    level = self._qq_output_level(line)
                    log.log(level, '[QQ %s] %s', bot.bot_id, line)
                    if level >= logging.WARNING:
                        error_summary.append(line[-240:])
                        del error_summary[:-4]
        finally:
            with contextlib.suppress(Exception):
                await process.wait()
            if bot.process is process:
                was_stopping = bot.bot_id in self._stopping
                bot.process = None
                bot.qr_code = bot.qr_url = ''
                self._unregister_bot_aliases(bot)
                self._cancel_control_commands(bot.bot_id, 'QQ 进程已退出')
                if bot.status != 'error':
                    bot.status = 'offline'
                if not was_stopping and bot.enabled and process.returncode not in (None, 0):
                    detail = ' | '.join(crash_summary if crash_reported else error_summary)
                    bot.status = 'error'
                    bot.error = f'QQ 进程退出，退出码 {process.returncode}'
                    if detail:
                        bot.error += f'（{detail}）'
                    log.warning('[%s] %s', bot.bot_id, bot.error)
                await self._stop_bridge(bot.bot_id)
                await self._save_accounts()
                if not was_stopping and bot.launch_mode == 'xvfb':
                    async with self._lock:
                        await self._stop_unused_xvfb()

    def list_bots(self) -> list[dict[str, Any]]:
        return self._describe_bots(self._bot_snapshots())

    async def list_bots_async(self) -> list[dict[str, Any]]:
        """连接和账号在主循环上取快照，版本探测与进程统计在工作线程完成。"""
        async with self._snapshot_lock:
            return await finish_in_thread(self._describe_bots, self._bot_snapshots())

    def _bot_snapshots(self) -> list[tuple[EmbeddedBot, bool, bool]]:
        snapshots = []
        for bot in self.bots.values():
            self._sync_qr_code(bot)
            running = bool(bot.process and bot.process.returncode is None)
            connected = bool(bot.uin and bot.status == 'online' and (
                self.app.adapter.has_local_route(bot.uin, (Channel.EMBEDDED, bot.bot_id))
                or self.app.adapter.get_bot_ws(bot.uin) is not None
            ))
            snapshots.append((copy.copy(bot), running, connected))
        return snapshots

    def _describe_bots(self, snapshots: list[tuple[EmbeddedBot, bool, bool]]) -> list[dict[str, Any]]:
        result = []
        for bot, running, connected in snapshots:
            version_key = bot.qq_version_key or self._qq_manager.detect_platform()
            version_info = QQ_VERSIONS.get(version_key, {}) if version_key else {}
            memory = self._memory_snapshot(bot)
            executable = self._find_qq_path(bot)
            enabled = bool(bot.enabled or running or bot.status in ('logging_in', 'waiting_qr', 'authorizing', 'online'))
            result.append(
                {
                    'bot_qq': bot.uin or bot.bot_id,
                    'name': bot.nickname or bot.uin or bot.bot_id,
                    'qq': bot.uin or bot.bot_id,
                    'bot_id': bot.bot_id,
                    'bridge_port': bot.bridge_port,
                    'connected': connected,
                    'status': bot.status,
                    'enabled': enabled,
                    'qrcode': bot.qr_code,
                    'qrcode_url': bot.qr_url,
                    'error': public_text(bot.error),
                    'pid': bot.process.pid if running and bot.process is not None else None,
                    'runtime_mode': bot.launch_mode,
                    'qq_version_key': bot.qq_version_key,
                    'channel': Channel.EMBEDDED,
                    'self_id': bot.uin or bot.bot_id,
                    'qq_version': (self._qq_manager.client_version(executable, version_info.get('platform', '')) if executable else '') or version_info.get('version', ''),
                    'qq_version_label': version_info.get('label', ''),
                    'qq_path': str(executable or ''),
                    'force_quick_login': bot.force_quick_login,
                    'qq_installed': bool(executable),
                    'connection_type': '内置 HookQQ' if self.hookqq_mode else '内置 QQ',
                    'avatar': f'https://q1.qlogo.cn/g?b=qq&nk={bot.uin}&s=100' if bot.uin else '',
                    **memory,
                }
            )
        return result
