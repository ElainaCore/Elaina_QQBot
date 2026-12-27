"""QLinux 渠道管理器 — 账号持久化 + runner 托管 + OneBot 动作绑定。"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import os
import re
import shutil
import time
from functools import cached_property
from pathlib import Path

from core.foundation.atomic import atomic_write_text
from core.foundation.config import cfg
from core.foundation.tasks import finish_before_cancel, finish_in_thread
from core.protocols.onebot.cache import MessageCache
from core.protocols.onebot.contract import Channel, normalize_int
from core.protocols.onebot.event import normalize_event
from core.protocols.onebot.identity import (
    message_id as build_message_id,
)
from core.protocols.onebot.protocol import action_failed, action_ok
from core.runtime.embedded.packet import build_inline_keyboard_click_packet
from core.runtime.qlinux.actions import admin_action
from core.runtime.qlinux.message_codec import to_segments
from core.runtime.qlinux.runner import (
    RunnerDownloader,
    RunnerRPC,
    RunnerUnavailableError,
    runner_event_to_onebot,
)
from core.runtime.qlinux.signing import SignConfigError, SignService, SignStatus
from core.services.files import write_json

log = logging.getLogger('ElainaQQ.qlinux')
_RESUMABLE = {'online', 'connecting', 'reconnecting', 'resume_pending'}
_RESUME_DELAY = 10
_RESUME_COOLDOWN = 300


class QLinuxManager:
    """QLinux 渠道总管理器 (由 Application 持有, 生命周期同框架)。"""

    def __init__(self, app):
        self._app = app
        self._base_dir = Path(getattr(app, '_base_dir', '.'))
        self._data_dir = self._base_dir / 'data' / 'qlinux'
        self._bin_dir = self._data_dir / 'bin'
        self._accounts_path = self._data_dir / 'accounts.json'
        self._accounts: dict[str, dict] = {}  # bot_id -> account meta
        self._save_task: asyncio.Task[None] | None = None
        self._save_pending = False
        self._rpc: RunnerRPC | None = None
        self._download_task: asyncio.Task[None] | None = None
        self._download_progress = (0, 0)
        self._download_error = ''
        self._starting = False
        # 并发的登录和恢复请求共享同一次启动。
        self._start_task: asyncio.Task | None = None
        # 同一账号的登录操作不可重入。
        self._login_active: set[str] = set()
        self._resume_tasks: dict[str, asyncio.Task] = {}
        self._resume_attempts: dict[str, float] = {}
        self._runner_bots: set[str] = set()
        self._bot_lock = asyncio.Lock()
        self._qr_cache: dict[str, dict] = {}
        self._message_cache = MessageCache()
        self._shutting_down = False
        # 恢复锁保证并发请求只重建一次 runner。
        self._runner_recovery_lock = asyncio.Lock()
        # 版本标记变化时替换仍在运行的旧进程，避免更新后继续使用旧协议。
        self._runner_lifecycle_lock = asyncio.Lock()
        self._watchdog_task: asyncio.Task | None = None
        # 签名健康检查与本地进程探活相互独立。
        self._sign_health_task: asyncio.Task | None = None
        self._sign_status = SignStatus()
        self._probed_service: SignService | None = None
        self._last_interruption: dict | None = None
        self._load_accounts()

    # ---------- 配置 ----------

    @staticmethod
    def _sign_service() -> SignService:
        return SignService.parse(
            os.environ.get('ELAINAQQ_SIGN_SERVER') or cfg.get('settings', 'qlinux.sign_server', ''),
            cfg.get('settings', 'qlinux.sign_health_path', 'health'),
        )

    def needs_restore(self) -> bool:
        return any(acc.get('status') in _RESUMABLE for acc in self._accounts.values())

    async def restore(self) -> None:
        if self.needs_restore():
            try:
                await self.ensure_started()
            except RunnerUnavailableError as exc:
                log.info('QLinux 保留待恢复账号，%s', exc)
            except SignConfigError as exc:
                log.warning('QLinux 暂停恢复账号，%s', exc)

    @property
    def running(self) -> bool:
        return bool(self._rpc and self._rpc.alive)

    def sign_healthy(self) -> bool | None:
        return self._sign_status.healthy

    def sign_status(self) -> dict:
        try:
            service = self._sign_service()
            result = self._sign_status if service == self._probed_service else SignStatus()
        except SignConfigError as exc:
            service = None
            result = SignStatus(None, str(exc))
        status = result.public()
        status['configured'] = service is not None
        status['last_interruption'] = dict(self._last_interruption) if self._last_interruption else None
        status['environment_override'] = bool(os.environ.get('ELAINAQQ_SIGN_SERVER'))
        status['restart_pending'] = self.running and (not service or self._rpc_or_raise().sign_server != service.server)
        status.update(responses_valid=0, requests_failed=0, last_request_at=0, last_request_error='')
        if self._rpc and not status['restart_pending']:
            status.update(self._rpc.sign_traffic())
            if not status['last_request_error']:
                status['last_request_error'] = self._rpc.recent_sign_error
        return status

    async def probe_sign(self) -> dict:
        try:
            service = self._sign_service()
            result = await service.probe()
        except SignConfigError:
            return self.sign_status()
        if result != self._sign_status:
            if result.healthy is False:
                log.warning('QLinux 签名服务异常: %s', result.error)
            elif result.healthy:
                log.info('QLinux 签名健康检查通过')
        self._probed_service, self._sign_status = service, result
        return self.sign_status()

    async def reload_sign_service(self) -> None:
        """切换上游后关闭旧入口。清空配置时保留会话，停止签名流量。"""
        if self._shutting_down or not (self._rpc or self._start_task or self.needs_restore()):
            return
        starting = self._start_task
        if starting and not starting.done():
            await asyncio.gather(asyncio.shield(starting), return_exceptions=True)
        async with self._runner_lifecycle_lock:
            try:
                service = self._sign_service()
            except SignConfigError:
                service = None
            if self._rpc:
                if service and self._rpc.sign_server == service.server:
                    return
                await self._stop_runner_for_restart(self._rpc)
        if service and self.needs_restore():
            await self.restore()

    async def _sign_health_loop(self) -> None:
        while not self._shutting_down:
            await self.probe_sign()
            await asyncio.sleep(30)

    def enabled(self) -> bool:
        # 默认开启 (与 Application 装配逻辑一致), 显式 enabled: false 才禁用
        return bool(cfg.get('settings', 'qlinux.enabled', True))

    def _rpc_or_raise(self) -> RunnerRPC:
        """返回已启动的 runner。"""
        if self._rpc is None:
            raise RuntimeError('QLinux runner 未启动')
        return self._rpc

    @staticmethod
    def _is_runner_process_error(exc: BaseException) -> bool:
        """判断异常是否表示 runner 通道失效。"""
        if isinstance(exc, (BrokenPipeError, ConnectionError)):
            return True
        text = str(exc or "").strip().lower()
        return any(token in text for token in (
            'runner 未运行',
            'runner 标准输入不可用',
            'runner 进程意外退出',
            'runner 已停止',
            'runner standard input',
            'runner process exited',
        ))

    @staticmethod
    def _is_qr_expired(state: object = '', error: object = '') -> bool:
        """识别 Lagrange 的二维码过期状态，避免把它误报成账号登录失败。"""
        state_text = str(state or '').strip().lower()
        error_text = str(error or '').strip().lower()
        compact = ''.join(f'{state_text} {error_text}'.split())
        return (
            state_text in {'codeexpired', 'expired', 'qrcodeexpired'}
            or 'codeexpired' in compact
            or 'qrcodeexpired' in compact
            or ('二维码状态' in error_text and ('过期' in error_text or 'expired' in error_text))
        )

    def _finish_qr(self, bot_id: str, state: object, error: object = '') -> bool:
        """处理最终扫码状态。runner 可能随后按任意顺序发送两个失败事件。"""
        acc = self._accounts[bot_id]
        reason = str(state).lower()
        if self._is_qr_expired(state, error) or reason == '17':
            message = '二维码已过期，请重新获取二维码'
        elif reason in {'54', 'canceled', 'cancelled', 'canceledbyuser'}:
            message = '已在手机上取消登录'
        elif reason in {'144', 'invalid'}:
            message = '二维码无效，请重新获取二维码'
        else:
            return False
        acc.update(status='offline', last_state=state or 'CodeExpired', last_error=message)
        self._unbind_account(bot_id)
        self._login_active.discard(bot_id)
        self._qr_cache.pop(bot_id, None)
        self._save_accounts()
        return True

    def _record_interruption(self, rpc: RunnerRPC) -> None:
        traffic = rpc.sign_traffic()
        self._last_interruption = {
            'time': int(time.time()),
            'request_error': traffic.get('last_request_error') or rpc.recent_sign_error,
        }

    async def _recover_runner(self, failed_rpc: RunnerRPC) -> None:
        """重建失效 runner，并恢复已持久化的 bot 实例。"""
        async with self._runner_recovery_lock:
            if self._shutting_down:
                return
            # 其他并发请求可能已经完成了恢复。
            if self._rpc is not failed_rpc:
                return
            self._record_interruption(failed_rpc)
            # 保留可恢复账号的状态，供 ensure_started 触发快速重登；
            # 仅清理其他账号，避免恢复流程自己把恢复条件抹掉。
            resumable = {
                bot_id
                for bot_id, acc in self._accounts.items()
                if acc.get('status') in {'online', 'connecting', 'reconnecting', 'resume_pending'}
            }
            self._mark_accounts_offline('QLinux runner 通道已断开', keep=resumable)
            if self._rpc is failed_rpc:
                self._rpc = None
            with contextlib.suppress(Exception):
                await failed_rpc.stop()
            await self.ensure_started()

    async def _call_runner(
        self,
        method: str,
        params: dict | None = None,
        *,
        timeout: float = 60,
        retry_on_restart: bool | None = None,
    ):
        """进程级故障后只自动重试只读请求，避免重复发送和重复执行管理操作。"""
        if retry_on_restart is None:
            retry_on_restart = method in {'ping', 'bot.info', 'bot.list'} or method.endswith(('.list', '.info', '.get')) or method.startswith('msg.history.')
        await self.ensure_started()
        rpc = self._rpc_or_raise()
        try:
            return await rpc.call(method, params, timeout=timeout)
        except (RuntimeError, BrokenPipeError, ConnectionError) as exc:
            if not self._is_runner_process_error(exc):
                raise
            log.warning('QLinux runner 请求失败，准备恢复: %s', method)
            await self._recover_runner(rpc)
            if not retry_on_restart:
                raise RuntimeError(f'runner 中断，{method} 执行结果未知，未自动重试') from exc
            return await self._rpc_or_raise().call(method, params, timeout=timeout)

    # ---------- 账号持久化 ----------

    def _account_path(self, bot_id: str) -> Path:
        if not re.fullmatch(r'[\w-]{1,80}', bot_id) or re.fullmatch(r'(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])', bot_id):
            raise ValueError('QLinux 账号 ID 无效')
        base = self._data_dir / 'bots'
        path = base / bot_id
        if path.is_symlink() or path.resolve().parent != base.resolve():
            raise ValueError('QLinux 账号目录无效')
        return path

    def _load_accounts(self) -> None:
        if not self._accounts_path.is_file():
            return
        try:
            raw = json.loads(self._accounts_path.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001
            log.exception('QLinux 账号文件损坏, 已忽略')
            return
        if not isinstance(raw, list):
            log.warning('QLinux 账号文件格式异常 (期望列表), 已忽略')
            return
        changed = False
        # 逐条校验：单条损坏不应导致其后的所有账号都无法加载。
        for acc in raw:
            if not isinstance(acc, dict) or not str(acc.get('bot_id') or '').strip():
                log.warning('跳过无效的 QLinux 账号记录')
                continue
            try:
                account_dir = self._account_path(str(acc['bot_id']))
                if any(self._account_path(key) == account_dir for key in self._accounts):
                    raise ValueError('重复的账号目录')
            except (ValueError, OSError):
                log.warning('跳过目录无效的 QLinux 账号')
                continue
            if acc.get('status') in {'waiting_scan', 'confirming', 'password_login', 'sms', 'captcha', 'new_device'}:
                acc['status'] = 'offline'
                changed = True
            if 'protocol' in acc:
                acc.pop('protocol')
                changed = True
            self._accounts[str(acc['bot_id'])] = acc
        if changed:
            # 仅在应用启动的构造线程中执行，尚未对外发布实例。
            atomic_write_text(self._accounts_path, json.dumps(list(self._accounts.values()), ensure_ascii=False, indent=2))

    def _save_accounts(self) -> asyncio.Task[None]:
        """事件回调只标记变更，始终由一个任务按顺序保存最新快照。"""
        self._save_pending = True
        if self._save_task is None or self._save_task.done():
            self._save_task = asyncio.create_task(self._flush_accounts(), name='qlinux-save-accounts')
            self._save_task.add_done_callback(self._report_save_failure)
        return self._save_task

    @staticmethod
    def _report_save_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error('保存 QLinux 账号配置失败: %s', error)

    async def _flush_accounts(self) -> None:
        while self._save_pending:
            self._save_pending = False
            snapshot = copy.deepcopy(list(self._accounts.values()))
            try:
                await write_json(self._accounts_path, snapshot)
            except Exception:
                if not self._save_pending:
                    raise
                log.warning('保存 QLinux 账号配置失败，继续写入最新快照')

    # ---------- runner 托管 ----------

    @cached_property
    def _downloader(self) -> RunnerDownloader:
        return RunnerDownloader(self._bin_dir, self._record_download)

    def _record_download(self, downloaded: int, total: int) -> None:
        self._download_progress = (downloaded, total)

    @property
    def downloading(self) -> bool:
        return self._download_task is not None and not self._download_task.done()

    async def runner_status(self) -> dict:
        """账号轮询只检查本地文件或返回当前下载进度。"""
        if self.downloading:
            done, total = self._download_progress
            return {'state': 'downloading', 'installed': False, 'downloaded': done, 'total': total, 'message': '正在下载并校验协议端'}
        status = await asyncio.to_thread(self._downloader.local_status)
        if self._download_error and not status['installed']:
            status['error'] = self._download_error
        return status

    async def request_runner_download(self) -> dict:
        """仅接收用户发起的安装请求。重复点击复用同一次下载，不启动进程。"""
        async with self._runner_lifecycle_lock:
            status = await self.runner_status()
            if self._shutting_down:
                raise RunnerUnavailableError('QLinux 正在停止')
            if status['state'] == 'unsupported':
                raise RunnerUnavailableError(status['message'])
            if status['installed'] or self.downloading:
                return status
            if self.running or (self._start_task is not None and not self._start_task.done()):
                raise RunnerUnavailableError('协议端正在运行，请先停止协议端再安装')
            self._download_progress = (0, 0)
            self._download_error = ''
            self._download_task = asyncio.create_task(self._install_runner(), name='qlinux-runner-download')
            return await self.runner_status()

    async def _install_runner(self) -> None:
        try:
            await self._downloader.ensure_runner()
        except Exception as exc:
            self._download_error = '协议端下载或校验失败，请检查网络及目录写入权限后重试'
            log.warning('QLinux 协议端手动安装失败: %s', type(exc).__name__)

    async def ensure_started(self) -> None:
        """启动本地已安装的协议端。启动、恢复或登录均不触发下载。"""
        async with self._runner_lifecycle_lock:
            if self._shutting_down:
                raise RuntimeError('QLinux 正在停止')
            if self.downloading:
                raise RunnerUnavailableError('协议端正在下载，请等待安装完成')
            start_task = self._start_task
            if start_task is None or start_task.done():
                service = self._sign_service()
                exe = await asyncio.to_thread(self._downloader.require_installed)
                if self._shutting_down:
                    raise RuntimeError('QLinux 正在停止')
                if self._rpc:
                    if not self._rpc.alive:
                        # 请求可能早于 EOF 回调到达。先关闭旧进程的回环入口再创建新进程。
                        self._record_interruption(self._rpc)
                    elif self._rpc.sign_server == service.server:
                        return
                    log.info('QLinux runner 不可用或配置变化，正在重启')
                    await self._stop_runner_for_restart(self._rpc)
                loop = asyncio.get_running_loop()
                start_task = loop.create_task(self._start_runner(exe), name='qlinux-runner-start')
                self._start_task = start_task

        # 不要在生命周期锁内等待启动任务。runner 读取循环在启动阶段
        # 失败时可能触发恢复回调，而恢复回调也需要取得这把锁。
        try:
            await asyncio.shield(start_task)
        finally:
            if self._start_task is start_task and start_task.done():
                self._start_task = None

    async def _stop_runner_for_restart(self, rpc: RunnerRPC) -> None:
        """停止待升级 runner，但保留账号票据供新进程恢复。"""
        health = self._sign_health_task
        self._sign_health_task = None
        if health and not health.done() and health is not asyncio.current_task():
            health.cancel()
            await asyncio.gather(health, return_exceptions=True)
        watchdog = self._watchdog_task
        self._watchdog_task = None
        if watchdog and not watchdog.done() and watchdog is not asyncio.current_task():
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        resume_bot_ids = {
            bot_id for bot_id, account in self._accounts.items()
            if account.get('status') in {'online', 'connecting', 'reconnecting'}
        }
        for bot_id in resume_bot_ids:
            account = self._accounts.get(bot_id)
            if account:
                account['status'] = 'resume_pending'
        if resume_bot_ids:
            self._save_accounts()
        self._mark_accounts_offline('协议端已重启，请重新登录', keep=resume_bot_ids)
        if self._rpc is rpc:
            self._rpc = None
        with contextlib.suppress(Exception):
            await rpc.stop()

    async def _start_runner(self, exe: Path) -> None:
        """执行一次 runner 启动；由 ensure_started 统一复用和等待。"""
        self._starting = True
        try:
            self._runner_bots.clear()
            self._qr_cache.clear()
            self._rpc = RunnerRPC(
                exe,
                self._data_dir / 'bots',
                self._sign_service().server,
                self._on_runner_event,
                self._on_runner_exit,
            )
            await self._rpc.start()
            self._watchdog_task = asyncio.create_task(
                self._runner_watchdog(self._rpc), name='qlinux-runner-watchdog'
            )
            if self._sign_health_task is None or self._sign_health_task.done():
                self._sign_health_task = asyncio.create_task(
                    self._sign_health_loop(), name='qlinux-sign-health'
                )
            log.info('QLinux runner 就绪')
            # 只有先前在线的账号需要重新创建并恢复登录。
            for bot_id in list(self._accounts):
                acc = self._accounts.get(bot_id)
                if not acc or acc.get('status') not in _RESUMABLE:
                    continue
                try:
                    # 当前仍处于 _start_runner() 内，不能调用会再次等待
                    # ensure_started() 的统一封装，否则 runner 恢复时会自等待。
                    await self._rpc.call('bot.create', {'bot_id': bot_id}, timeout=30)
                    if self._accounts.get(bot_id) is not acc or acc.get('status') not in _RESUMABLE:
                        await self._rpc.call('bot.stop', {'bot_id': bot_id}, timeout=10)
                        continue
                    self._runner_bots.add(bot_id)
                    acc['status'] = 'reconnecting'
                    acc.pop('last_error', None)
                    acc.pop('last_state', None)
                    self._save_accounts()
                    self._login_active.add(bot_id)
                    await self._rpc.call('bot.login.resume', {'bot_id': bot_id}, timeout=10)
                except Exception:
                    self._login_active.discard(bot_id)
                    self._unbind_account(bot_id)
                    if acc.get('status') == 'stopped':
                        continue
                    acc['status'] = 'offline'
                    acc['last_error'] = '恢复登录失败，请重新登录'
                    self._save_accounts()
                    log.exception('QLinux 账号恢复失败: %s', bot_id)
        finally:
            self._starting = False

    async def shutdown(self) -> None:
        self._shutting_down = True
        try:
            await self._shutdown_runner()
        finally:
            if self._save_task is not None:
                await finish_before_cancel(self._save_task)

    async def _shutdown_runner(self) -> None:
        if self._download_task is not None:
            self._download_task.cancel()
            await asyncio.gather(self._download_task, return_exceptions=True)
            self._download_task = None
        retries = list(self._resume_tasks.values())
        for task in retries:
            task.cancel()
        if retries:
            await asyncio.gather(*retries, return_exceptions=True)
        self._resume_tasks.clear()
        start_task = self._start_task
        if start_task and not start_task.done():
            start_task.cancel()
            await asyncio.gather(start_task, return_exceptions=True)
        self._start_task = None
        rpc = self._rpc
        # 正常注销前记录需要在下次启动时恢复的账号。
        resume_bot_ids = {
            bot_id
            for bot_id, account in self._accounts.items()
            if account.get('status') in {'online', 'connecting', 'reconnecting'}
        }
        watchdog = self._watchdog_task
        self._watchdog_task = None
        if watchdog and not watchdog.done():
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        health = self._sign_health_task
        self._sign_health_task = None
        if health and not health.done():
            health.cancel()
            await asyncio.gather(health, return_exceptions=True)
        for bot_id in self._accounts:
            self._unbind_account(bot_id)
        if rpc is None:
            return
        if rpc.alive:
            stop_tasks = [
                asyncio.create_task(
                    rpc.call('bot.stop', {'bot_id': bot_id}, timeout=6),
                    name=f'qlinux-stop-{bot_id}',
                )
                for bot_id in list(self._runner_bots)
            ]
            if stop_tasks:
                await asyncio.gather(*stop_tasks, return_exceptions=True)
        for bot_id in resume_bot_ids:
            account = self._accounts.get(bot_id)
            if account:
                account['status'] = 'resume_pending'
        if resume_bot_ids:
            self._save_accounts()
        self._login_active.clear()
        try:
            await rpc.stop()
        finally:
            self._runner_bots.clear()
            if self._rpc is rpc:
                self._rpc = None

    async def _runner_watchdog(self, rpc: RunnerRPC) -> None:
        """定期探测空闲 runner 并触发统一恢复流程。"""
        consecutive_failures = 0
        try:
            while not self._shutting_down and self._rpc is rpc:
                # 探活只用于兜底。单次超时可能是签名/网络请求阻塞，不能因此
                # 立即杀掉整个 runner 和所有账号会话。
                await asyncio.sleep(60)
                if self._shutting_down or self._rpc is not rpc:
                    return
                try:
                    await rpc.call('ping', timeout=20)
                    consecutive_failures = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # 本地 ping 不调用签名服务。签名不可用时延长观察期，但仍回收挂起进程。
                    consecutive_failures += 1
                    limit = 5 if self.sign_healthy() is False else 3
                    log.warning('QLinux runner 探活失败 (%d/%d): %s', consecutive_failures, limit, exc)
                    if consecutive_failures < limit:
                        continue
                    log.error('QLinux runner 连续探活失败，准备恢复')
                    await self._recover_runner(rpc)
                    return
        except asyncio.CancelledError:
            return

    async def _on_runner_exit(self, rpc: RunnerRPC) -> None:
        """runner stdout EOF/读取异常后立即恢复；看门狗仅作兜底。"""
        if self._shutting_down or self._rpc is not rpc or self._starting:
            return
        try:
            await self._recover_runner(rpc)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('QLinux runner 退出后自动恢复失败')

    def _unbind_account(self, bot_id: str) -> None:
        """撤销账号的本地 OneBot 动作与身份别名。"""
        acc = self._accounts.get(bot_id)
        if not acc:
            return
        uin = str(acc.get('uin') or '').strip()
        adapter = getattr(self._app, 'adapter', None)
        if adapter is not None:
            # 不依赖注册集合，进程崩溃或重载后仍要清理旧绑定。
            if uin:
                adapter.unregister_local_bot(uin, owner=(Channel.LAGRANGE, bot_id))
            adapter.unregister_identity_alias(bot_id, owner=(Channel.LAGRANGE, bot_id))

    def _mark_accounts_offline(self, reason: str = '', *, keep: set[str] | None = None) -> None:
        """runner 通道丢失后立即清理所有旧在线状态。

        ``keep`` 中的账号保留原状态：runner 自动恢复后需要据此触发重登，
        若一并改成 offline，_start_runner 的恢复分支将不再命中，账号会永久掉线。
        """
        keep = keep or set()
        self._qr_cache.clear()
        changed = False
        for bot_id, acc in self._accounts.items():
            self._cancel_resume(bot_id)
            if bot_id not in keep and acc.get('status') in {'online', 'connecting', 'reconnecting', 'password_login', 'waiting_scan', 'confirming', 'sms', 'captcha', 'new_device'}:
                acc['status'] = 'offline'
                if reason:
                    acc['last_error'] = reason
                changed = True
            self._unbind_account(bot_id)
            self._login_active.discard(bot_id)
        if changed:
            self._save_accounts()

    def _cancel_resume(self, bot_id: str) -> None:
        task = self._resume_tasks.pop(bot_id, None)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule_resume(self, bot_id: str, acc: dict) -> None:
        """仅对已在线账号的明确网络断开做一次延迟恢复。"""
        rpc = self._rpc
        if not rpc or not rpc.alive or not cfg.get('settings', 'qlinux.resume_on_disconnect', True):
            return
        last = self._resume_attempts.get(bot_id)
        if last is not None and time.monotonic() - last < _RESUME_COOLDOWN:
            return
        acc.update(status='reconnecting', last_error='网络连接断开，稍后尝试恢复会话')
        self._resume_tasks[bot_id] = asyncio.create_task(self._resume_once(bot_id, acc, rpc))

    async def _resume_once(self, bot_id: str, acc: dict, rpc: RunnerRPC) -> None:
        try:
            await asyncio.sleep(_RESUME_DELAY)
            async with self._bot_lock:
                if (self._shutting_down or self._rpc is not rpc or not rpc.alive
                        or self._accounts.get(bot_id) is not acc or acc['status'] != 'reconnecting'
                        or bot_id in self._login_active):
                    return
                self._resume_attempts[bot_id] = time.monotonic()
                self._login_active.add(bot_id)
                acc.pop('last_error', None)
                self._save_accounts()
                await rpc.call('bot.login.resume', {'bot_id': bot_id}, timeout=10)
        except (RuntimeError, OSError, TimeoutError):
            if self._accounts.get(bot_id) is acc and acc['status'] == 'reconnecting':
                self._login_active.discard(bot_id)
                acc.update(status='offline', last_error='恢复会话失败，请重新登录')
                self._save_accounts()
        finally:
            if self._resume_tasks.get(bot_id) is asyncio.current_task():
                del self._resume_tasks[bot_id]

    # ---------- runner 事件入口 ----------

    async def _on_runner_event(self, event: dict) -> None:
        """runner 事件统一入口: 登录流程事件走状态机, 消息事件进 OneBot 管线。"""
        etype = str(event.get('event') or '').lower()
        bot_id = str(event.get('bot_id', ''))
        acc = self._accounts.get(bot_id)
        if not acc or acc.get('status') == 'stopped' or self._shutting_down:
            return
        log.debug('QLinux runner 事件: bot=%s type=%s', bot_id, etype)
        active = bot_id in self._login_active
        if etype in {'qr.code', 'qr.state'}:
            if not active or acc.get('status') not in {'waiting_scan', 'confirming', 'reconnecting'}:
                return
            if etype == 'qr.code':
                if acc.get('status') != 'confirming':
                    self.cache_qr(bot_id, event.get('png_base64', ''), event.get('url', ''))
                    acc.update(status='waiting_scan', last_state='WaitingForScan')
                    self._save_accounts()
                return
            state = event.get('state')
            if self._finish_qr(bot_id, state):
                return
            status = {'WaitingForConfirm': 'confirming', '53': 'confirming',
                      'Confirmed': 'connecting', '0': 'connecting'}.get(str(state))
            if status and status != acc.get('status'):
                self._qr_cache.pop(bot_id, None)
                acc.update(status=status, last_state=state)
                self._save_accounts()
            return

        if etype in {'login.captcha', 'login.sms', 'login.new_device'}:
            if active:
                # 不把验证码、手机号或验证链接写入账号文件。
                acc['status'] = etype.split('.', 1)[1]
                self._qr_cache.pop(bot_id, None)
                self._save_accounts()
            return

        if etype in {'login.result', 'login.completed'}:
            # 完成事件可能先到。迟到的认证结果不能把在线状态改回连接中。
            if not active and (acc.get('status') != 'login_failed' or event.get('success')):
                return
            self._qr_cache.pop(bot_id, None)
            if not event.get('success'):
                state, error = event.get('state'), event.get('error')
                qr_attempt = (
                    acc.get('status') in {'waiting_scan', 'confirming'}
                    or acc.get('last_state') in {'WaitingForScan', 'WaitingForConfirm', '53', 53}
                    or self._is_qr_expired(state, error)
                )
                if qr_attempt and self._finish_qr(bot_id, state, error):
                    return
                self._login_active.discard(bot_id)
                if etype == 'login.result':
                    acc['last_state'] = state
                    message = {
                        '235': 'QQ 拒绝登录，Linux 协议版本过低',
                        '237': 'QQ 拒绝登录，请先用官方 QQ 完成设备安全验证',
                    }.get(str(state)) or error or acc.get('last_error') or '登录鉴权失败'
                else:
                    message = acc.get('last_error') or error or '登录后注册在线失败'
                # 异常文本可能含带密钥的 URL，禁止写入持久化账号状态。
                if re.search(r'https?://|token=|password=|key=', str(message), re.I):
                    message = '协议端登录失败，请检查签名服务和网络状态'
                acc.update(status='login_failed', last_error=str(message)[:256])
                self._unbind_account(bot_id)
                self._save_accounts()
                return
            if etype == 'login.result':
                acc.update(status='connecting', last_state=event.get('state'))
                acc.pop('last_error', None)
                self._save_accounts()
                return

        if etype in {'bot.online', 'login.completed'}:
            self._cancel_resume(bot_id)
            self._login_active.discard(bot_id)
            self._qr_cache.pop(bot_id, None)
            self._update_account_uin(bot_id, event)
            acc.update(status='online', last_online=int(time.time()))
            acc.pop('last_error', None)
            acc.pop('last_state', None)
            self._save_accounts()
            self._register_account(bot_id)
            return
        if etype == 'bot.offline':
            was_online = acc.get('status') == 'online'
            if bot_id in self._resume_tasks and event.get('reason') == 'Disconnected':
                return
            self._cancel_resume(bot_id)
            self._login_active.discard(bot_id)
            self._qr_cache.pop(bot_id, None)
            self._unbind_account(bot_id)
            reason = str(event.get('reason') or '')
            category = reason if reason in {'Disconnected', 'Kicked', 'Logout'} else 'Unknown'
            log.warning('QLinux 账号离线，原因 %s', category)
            acc.update(status='offline', last_offline=int(time.time()), offline_reason=category)
            if category == 'Kicked':
                acc['last_error'] = '被服务器踢下线，' + str(event.get('tips') or '未提供原因')[:160]
            elif category == 'Disconnected':
                acc['last_error'] = '网络连接断开'
                if was_online:
                    self._schedule_resume(bot_id, acc)
            elif category == 'Logout':
                acc['last_error'] = '账号已登出'
            else:
                acc['last_error'] = '协议端报告离线，原因未知'
            self._save_accounts()
            return

        # OneBot 事件转换 → 框架事件总线
        payload = runner_event_to_onebot(event)
        if payload:
            bound_uin = str(acc.get('uin') or '') if acc else ''
            if bound_uin and str(payload.get('self_id') or '') in ('', bot_id):
                payload['self_id'] = bound_uin
            # 只等待有界队列接收。插件由分发器执行，读取循环继续处理 RPC 响应。
            await self._ingest(payload)

    async def _ingest(self, payload: dict) -> None:
        try:
            if payload.get('post_type') in ('message', 'message_sent'):
                payload = normalize_event(payload, str(payload.get('self_id') or '')) or dict(payload)
                # 只有消息可更新短期缓存，撤回等通知也携带 message_id。
                sequence = normalize_int(payload.get('real_seq') or payload.get('message_seq'))
                payload.setdefault('sequence', sequence)
                payload.setdefault('nt_msg_seq', 0)
                payload.setdefault('peer', payload.get('group_id') or payload.get('user_id'))
                payload.setdefault('is_group', payload.get('message_type') == 'group')
                self._message_cache.put(payload, str(payload.get('self_id') or ''))
            accepted = await self._app.ingest_event(
                payload,
                default_self_id=str(payload.get('self_id', '')),
                source=Channel.LAGRANGE,
            )
            if not accepted:
                log.warning('QLinux 事件未进入框架队列: post_type=%s self_id=%s',
                            payload.get('post_type'), payload.get('self_id'))
        except Exception:  # noqa: BLE001
            log.exception('QLinux 事件注入失败')

    @staticmethod
    def _event_uin(event: object) -> str:
        """从不同 runner 版本的生命周期事件中提取真实 QQ UIN。"""
        if not isinstance(event, dict):
            return ''
        candidates = [
            event.get('uin'), event.get('self_id'), event.get('selfId'),
            event.get('self_uin'), event.get('selfUin'),
        ]
        data = event.get('data')
        if isinstance(data, dict):
            candidates.extend([
                data.get('uin'), data.get('self_id'), data.get('selfId'),
                data.get('self_uin'), data.get('selfUin'),
            ])
        for value in candidates:
            text = str(value or '').strip()
            if text and text != '0':
                return text
        return ''

    def _update_account_uin(self, bot_id: str, event: dict) -> str:
        """记录生命周期事件携带的 UIN，并返回当前有效 UIN。"""
        acc = self._accounts.get(bot_id)
        current = str((acc or {}).get('uin') or '').strip()
        uin = self._event_uin(event) or current
        if acc and uin and uin != current:
            self._unbind_account(bot_id)
            acc['uin'] = uin
            self._save_accounts()
        return uin

    def _register_account(self, bot_id: str) -> bool:
        """同步注册 QLinux 的 OneBot 本地动作路由。"""
        acc = self._accounts.get(bot_id)
        uin = str(acc.get('uin', '')).strip() if acc else ''
        if not uin:
            return False
        adapter = getattr(self._app, 'adapter', None)
        if adapter is None:
            return False

        owner = (Channel.LAGRANGE, bot_id)
        if adapter.has_local_route(uin, owner):
            return True

        async def _handler(action: str, params: dict, _bot_id=bot_id):
            return await self.handle_action(_bot_id, action, params)

        adapter.register_local_bot(uin, _handler, channel=Channel.LAGRANGE, owner=owner)
        adapter.register_identity_alias(bot_id, uin, owner=owner)
        log.info('QLinux 账号已绑定本地动作')
        return True

    async def _bind_account(self, bot_id: str) -> None:
        """兼容旧调用方的异步绑定入口。"""
        self._register_account(bot_id)

    # ---------- 公开 API (web 面板与动作层调用) ----------

    async def create_account(self, bot_id: str) -> dict:
        """新建 Linux 协议账号实例 (只建 runner 侧 bot, 不触发登录)。"""
        def check_directory(existing: tuple[str, ...]) -> None:
            target = self._account_path(bot_id)
            if any(self._account_path(key) == target for key in existing):
                raise ValueError('账号 ID 已存在')

        async with self._bot_lock:
            await asyncio.to_thread(check_directory, tuple(self._accounts))
            await self.ensure_started()
            await self._create_bot_on_runner(bot_id)
            acc = {'bot_id': bot_id, 'uin': '', 'status': 'created',
                   'created_at': int(time.time()), 'last_online': 0}
            self._accounts[bot_id] = acc
            await finish_before_cancel(self._save_accounts())
            return acc

    async def login_qr(self, bot_id: str) -> dict:
        return await self._login(bot_id, 'qr', {})

    async def login_password(self, bot_id: str, uin: int, password: str) -> dict:
        return await self._login(bot_id, 'password', {'uin': uin, 'password': password})

    async def _login(self, bot_id: str, method: str, params: dict) -> dict:
        if bot_id not in self._accounts:
            await self.create_account(bot_id)
        async with self._bot_lock:
            await self.ensure_started()
            acc = self._accounts[bot_id]
            if bot_id in self._login_active or bot_id in self._resume_tasks or acc.get('status') == 'online':
                return {'started': False, 'already_running': True}
            # v1.1.0 的 bot.stop 会从 runner 的实例表移除账号。
            if bot_id not in self._runner_bots:
                await self._create_bot_on_runner(bot_id)
            self._unbind_account(bot_id)
            self._qr_cache.pop(bot_id, None)
            acc.pop('last_state', None)
            acc.pop('last_error', None)
            if 'uin' in params:
                acc['uin'] = str(params['uin'])
            acc['status'] = 'waiting_scan' if method == 'qr' else 'password_login'
            self._save_accounts()
            self._login_active.add(bot_id)
            try:
                return await self._call_runner(f'bot.login.{method}', {'bot_id': bot_id, **params}, timeout=15)
            except (Exception, asyncio.CancelledError):
                self._login_active.discard(bot_id)
                acc.update(status='login_failed', last_error='登录请求失败，请检查协议端和签名服务状态')
                self._save_accounts()
                raise

    async def submit_captcha(self, bot_id: str, ticket: str, randstr: str = '') -> dict:
        return await self._call_runner(
            'bot.submit.captcha',
            {'bot_id': bot_id, 'ticket': ticket, 'randstr': randstr},
        )

    async def submit_sms(self, bot_id: str, code: str) -> dict:
        return await self._call_runner('bot.submit.sms', {'bot_id': bot_id, 'code': code})

    async def stop_account(self, bot_id: str) -> dict:
        async with self._bot_lock:
            return await self._stop_account(bot_id)

    async def _stop_account(self, bot_id: str) -> dict:
        acc = self._accounts.get(bot_id)
        if not acc:
            raise ValueError('账号不存在')
        self._cancel_resume(bot_id)
        self._resume_attempts.pop(bot_id, None)
        self._login_active.discard(bot_id)
        self._qr_cache.pop(bot_id, None)
        acc['status'] = 'stopped'
        self._unbind_account(bot_id)
        await finish_before_cancel(self._save_accounts())
        if self.running and bot_id in self._runner_bots:
            await self._rpc_or_raise().call('bot.stop', {'bot_id': bot_id}, timeout=10)
        self._runner_bots.discard(bot_id)
        return {'stopped': True}

    async def delete_account(self, bot_id: str) -> dict:
        """只清理已登记且已下线的账号目录。"""
        async with self._bot_lock:
            bot_dir = await asyncio.to_thread(self._account_path, bot_id)
            await self._stop_account(bot_id)
            if await asyncio.to_thread(bot_dir.is_dir):
                await finish_in_thread(shutil.rmtree, bot_dir)
            self._accounts.pop(bot_id)
            await finish_before_cancel(self._save_accounts())
            return {'deleted': True}

    def list_accounts(self) -> list[dict]:
        accounts = [dict(a) for a in self._accounts.values()]
        if not self.running:
            for account in accounts:
                if account.get('status') in _RESUMABLE:
                    account['status'] = 'resume_pending'
        return accounts

    def get_qr_image(self, bot_id: str) -> dict | None:
        """最近一次二维码 (base64 PNG); 由 runner 事件缓存。"""
        return self._qr_cache.get(bot_id)

    def cache_qr(self, bot_id: str, png_b64: str, url: str) -> None:
        self._qr_cache[bot_id] = {'png_base64': png_b64, 'url': url, 'ts': int(time.time())}

    # ---------- OneBot 动作映射 (插件 call_api 走到这里) ----------

    async def handle_action(self, bot_id: str, action: str, params: dict) -> dict | None:
        try:
            if action == 'get_msg':
                # 缓存读取不需要启动协议端。
                scope = str(self._accounts.get(bot_id, {}).get('uin') or bot_id)
                cached = self._message_cache.get(normalize_int(params.get('message_id')), scope)
                return action_ok(cached) if cached else action_failed('消息不存在', 1404)
            # runner 可能在两次动作之间退出；先走统一启动/恢复路径，
            # 避免 `_rpc` 暂时为空时绕过自动重启。
            await self.ensure_started()
            self._rpc_or_raise()
            if action in {'send_group_msg', 'send_private_msg'}:
                segs = params.get('message', [])
                target_key = 'group_uin' if action == 'send_group_msg' else 'friend_uin'
                param_key = 'group_id' if action == 'send_group_msg' else 'user_id'
                result = await self._call_runner('msg.send.segments', {
                    'bot_id': bot_id, target_key: int(params.get(param_key, 0)),
                    'segments': await self._ob_to_segments(segs)})
                response = result if isinstance(result, dict) else {}
                sequence = normalize_int(response.get('sequence') or response.get('seq'))
                target_id = normalize_int(params.get(param_key))
                scope = str(self._accounts.get(bot_id, {}).get('uin') or bot_id)
                is_group = action == 'send_group_msg'
                message_id = normalize_int(response.get('message_id'))
                if sequence and not message_id:
                    message_id = build_message_id(
                        sequence,
                        group_id=target_id if is_group else None,
                        peer_id=target_id,
                        self_id=normalize_int(scope),
                    )
                if message_id:
                    sent = normalize_event({
                        'post_type': 'message_sent', 'self_id': scope,
                        'message_type': 'group' if is_group else 'private',
                        'group_id': target_id if is_group else None,
                        'target_id': target_id, 'user_id': normalize_int(scope),
                        'message': segs, 'message_id': message_id, 'message_seq': sequence,
                    })
                    if sent:
                        self._message_cache.put(sent, scope)
                return action_ok({'message_id': message_id, 'seq': sequence})
            if action == 'send_packet':
                cmd = str(params.get('cmd') or '').strip()
                data = params.get('data')
                if not cmd or data in (None, ''):
                    return action_failed('send_packet 缺少 cmd 或 data', 1400)
                packet_params = {
                    'bot_id': bot_id,
                    'cmd': cmd,
                    'data': str(data),
                }
                try:
                    result = await self._call_runner('packet.send', packet_params)
                except RuntimeError as exc:
                    # runner 能正常响应但没有 packet.send 时，不能按通道
                    # 故障重启；重启同一二进制只会让在线账号短暂掉线。
                    if 'unknown method: packet.send' not in str(exc).lower():
                        raise
                    return action_failed('当前 QLinux runner 不支持原始发包，请升级 runner', 1405)
                return action_ok(result or {})
            if action == 'click_inline_keyboard_button':
                sequence = self._message_sequence(bot_id, params)
                if sequence <= 0:
                    return action_failed('点击按钮缺少有效的消息序号', 1400)
                packet = build_inline_keyboard_click_packet(
                    params.get('group_id'),
                    params.get('bot_appid'),
                    params.get('button_id'),
                    params.get('callback_data'),
                    sequence,
                )
                packet_params = {
                    'bot_id': bot_id,
                    'cmd': packet.cmd,
                    'data': packet.data.hex(),
                }
                try:
                    result = await self._call_runner('packet.send', packet_params)
                except RuntimeError as exc:
                    if 'unknown method: packet.send' not in str(exc).lower():
                        raise
                    return action_failed('当前 QLinux runner 不支持按钮发包，请升级 runner', 1405)
                if isinstance(result, dict) and result.get('status') == 'failed':
                    return result
                return action_ok(result or {})
            if action == 'send_msg':
                message_type = str(params.get('message_type') or '')
                if message_type == 'group' or (not message_type and params.get('group_id')):
                    return await self.handle_action(bot_id, 'send_group_msg', params)
                return await self.handle_action(bot_id, 'send_private_msg', params)
            if action in {'send_group_forward_msg', 'send_private_forward_msg', 'send_forward_msg'}:
                is_group = action == 'send_group_forward_msg' or (
                    action == 'send_forward_msg' and bool(params.get('group_id'))
                )
                rpc_params = {
                    'bot_id': bot_id,
                    'messages': params.get('messages') or [],
                }
                if is_group:
                    rpc_params['group_uin'] = int(params.get('group_id', 0))
                else:
                    rpc_params['friend_uin'] = int(params.get('user_id', 0))
                result = await self._call_runner('msg.send.forward', rpc_params)
                sequence = int((result or {}).get('sequence', 0) or 0)
                target_id = int((params.get('group_id') if is_group else params.get('user_id')) or 0)
                uin = int(self._accounts.get(bot_id, {}).get('uin', 0) or 0)
                message_id = build_message_id(
                    sequence,
                    group_id=target_id if is_group else None,
                    peer_id=target_id,
                    self_id=uin,
                )
                return action_ok({'message_id': message_id, 'seq': sequence})
            if action == 'get_login_info':
                result = await self._call_runner('bot.info', {'bot_id': bot_id})
                acc = self._accounts.get(bot_id, {})
                result = dict(result or {})
                result.setdefault('user_id', int(acc.get('uin', 0) or 0))
                result.setdefault('nickname', acc.get('nickname', ''))
                return action_ok(result)
            if action == 'get_status':
                acc = self._accounts.get(bot_id, {})
                online = acc.get('status') == 'online'
                return action_ok({'online': online, 'good': online, 'stat': {'packet_received': 0}})
            if action in {'get_cookies', 'get_credentials'}:
                result = await self._call_runner('bot.cookies', {
                    'bot_id': bot_id, 'domain': params.get('domain', 'qun.qq.com')})
                return action_ok(result or {})
            if action in {'get_client_key', 'get_credentials_key'}:
                result = await self._call_runner('bot.client.key', {'bot_id': bot_id})
                return action_ok(result or {})
            if action in {'set_online_status', 'set_diy_online_status'}:
                rpc = {'bot_id': bot_id, 'status': int(params.get('status', 0) or 0)}
                if action == 'set_diy_online_status':
                    rpc['face_id'] = int(params.get('face_id', 0) or 0)
                    rpc['text'] = str(params.get('wording') or params.get('text') or '')
                result = await self._call_runner('bot.status.set', rpc)
                return action_ok(result or {})
            if action == 'get_group_list':
                result = await self._call_runner('bot.group.list', {
                    'bot_id': bot_id, 'no_cache': bool(params.get('no_cache', False))})
                return action_ok(result or [])
            if action == 'get_group_info':
                result = await self._call_runner('bot.group.info', {
                    'bot_id': bot_id, 'group_uin': int(params.get('group_id', 0)),
                    'no_cache': bool(params.get('no_cache', False))})
                return action_ok(result)
            if action == 'get_group_member_list':
                result = await self._call_runner('bot.group.member.list', {
                    'bot_id': bot_id, 'group_uin': int(params.get('group_id', 0)),
                    'no_cache': bool(params.get('no_cache', False))})
                return action_ok(result or [])
            if action == 'get_group_member_info':
                result = await self._call_runner('bot.group.member.info', {
                    'bot_id': bot_id,
                    'group_uin': int(params.get('group_id', 0)),
                    'member_uin': int(params.get('user_id', 0)),
                    'no_cache': bool(params.get('no_cache', False)),
                })
                return action_ok(result)
            if action == 'get_friend_list':
                result = await self._call_runner('bot.friend.list', {
                    'bot_id': bot_id, 'no_cache': bool(params.get('no_cache', False))})
                return action_ok(result or [])
            if action == 'get_stranger_info':
                result = await self._call_runner('bot.stranger.info', {
                    'bot_id': bot_id, 'user_uin': int(params.get('user_id', 0))})
                return action_ok(result)
            if action in {'get_group_msg_history', 'get_group_message_history'}:
                result = await self._call_runner('msg.history.group', {
                    'bot_id': bot_id,
                    'group_uin': int(params.get('group_id', 0) or 0),
                    'message_seq': int(params.get('message_seq', 0) or 0),
                    'count': max(1, int(params.get('count', 20) or 20)),
                })
                return action_ok(result or [])
            if action in {'get_friend_msg_history', 'get_private_msg_history'}:
                result = await self._call_runner('msg.history.private', {
                    'bot_id': bot_id,
                    'user_uin': int(params.get('user_id', 0) or 0),
                    'message_seq': int(params.get('message_seq', 0) or 0),
                    'count': max(1, int(params.get('count', 20) or 20)),
                })
                return action_ok(result or [])
            if action in {'get_friend_request_list', 'get_friend_system_msg', 'get_doubt_friends_add_request'}:
                result = await self._call_runner('bot.friend.request.list', {'bot_id': bot_id})
                return action_ok(result or [])
            if action in {'set_group_sign', 'send_group_sign', 'group_clock_in'}:
                result = await self._call_runner('bot.group.clockin', {
                    'bot_id': bot_id, 'group_uin': int(params.get('group_id', 0) or 0)})
                return action_ok(result or {})
            if action in {'get_group_at_all_remain', 'get_group_at_all_remaining'}:
                result = await self._call_runner('bot.group.atall', {
                    'bot_id': bot_id, 'group_uin': int(params.get('group_id', 0) or 0)})
                return action_ok(result or {})
            if action in {'set_group_remark', 'set_group_description'}:
                result = await self._call_runner('bot.group.remark', {
                    'bot_id': bot_id, 'group_uin': int(params.get('group_id', 0)),
                    'remark': str(params.get('remark') or params.get('description') or ''),
                })
                return action_ok(result or {})
            if action in {'set_group_todo', 'complete_group_todo', 'cancel_group_todo'}:
                group_uin = int(params.get('group_id', 0) or 0)
                if action == 'set_group_todo':
                    method = 'bot.group.todo.set'
                    rpc = {'bot_id': bot_id, 'group_uin': group_uin,
                           'sequence': self._message_sequence(bot_id, params)}
                elif action == 'complete_group_todo':
                    method, rpc = 'bot.group.todo.finish', {'bot_id': bot_id, 'group_uin': group_uin}
                else:
                    method, rpc = 'bot.group.todo.remove', {'bot_id': bot_id, 'group_uin': group_uin}
                result = await self._call_runner(method, rpc)
                return action_ok(result or {})
            if action in {'get_group_todo', 'get_group_todo_list'}:
                result = await self._call_runner('bot.group.todo.get', {
                    'bot_id': bot_id, 'group_uin': int(params.get('group_id', 0) or 0)})
                return action_ok(result or {})
            if action in {'set_msg_emoji_like', 'set_group_reaction'}:
                result = await self._call_runner('bot.group.reaction', {
                    'bot_id': bot_id, 'group_uin': int(params.get('group_id', 0) or 0),
                    'sequence': self._message_sequence(bot_id, params),
                    'code': str(params.get('emoji_id') or params.get('code') or ''),
                    'enable': bool(params.get('set', params.get('enable', True))),
                })
                return action_ok(result or {})
            if action in {'set_friend_pin', 'set_group_pin'}:
                method = 'bot.friend.pin' if action == 'set_friend_pin' else 'bot.group.pin'
                key = 'friend_uin' if action == 'set_friend_pin' else 'group_uin'
                value = int(params.get('user_id' if action == 'set_friend_pin' else 'group_id', 0) or 0)
                result = await self._call_runner(method, {
                    'bot_id': bot_id, key: value, 'enable': bool(params.get('enable', True))})
                return action_ok(result or {})
            if action in {
                'set_group_kick', 'set_group_ban', 'set_group_whole_ban',
                'set_group_card', 'set_group_special_title', 'set_group_name',
                'set_group_leave', 'group_poke', 'friend_poke', 'send_poke',
            }:
                if action == 'send_poke':
                    action = 'group_poke' if params.get('group_id') else 'friend_poke'
                method, rpc_params = self._qlinux_admin_action(action, params)
                rpc_params['bot_id'] = bot_id
                result = await self._call_runner(method, rpc_params)
                return action_ok(result or {})
            if action == 'delete_msg':
                scope = str(self._accounts.get(bot_id, {}).get('uin') or bot_id)
                sequence = self._message_sequence(bot_id, params)
                original_id = normalize_int(params.get('message_id') or params.get('messageId'))
                cached = self._message_cache.get(original_id, scope) if original_id else self._message_cache.by_sequence(sequence, scope)
                if sequence <= 0:
                    return action_failed('缺少有效的消息序号', 1400)
                recall_group = params.get('group_id') or (cached or {}).get('group_id')
                result = await self._call_runner('msg.recall', {
                    'bot_id': bot_id, 'group_uin': recall_group, 'sequence': sequence})
                return action_ok(result or {'message_id': sequence})
            # 将未在此处特化的 OneBot 动作交给 runner 通用分发。
            # 新版 QLinux runner 可能已支持扩展接口，不能在适配层提前拒绝。
            try:
                result = await self._call_runner('action', {
                    'bot_id': bot_id,
                    'action': action,
                    'params': params,
                })
            except Exception as exc:
                log.debug('QLinux runner 未实现动作 %s: %s', action, exc)
                return action_failed(f'QLinux 暂不支持动作: {action}', 1400)
            if isinstance(result, dict) and result.get('status') == 'failed':
                return result
            return action_ok(result if result is not None else {})
        except Exception as exc:  # noqa: BLE001
            log.warning('QLinux 动作失败: %s (%s)', action, exc)
            return action_failed(str(exc), 1500)

    @staticmethod
    def _qlinux_admin_action(action: str, params: dict) -> tuple[str, dict]:
        return admin_action(action, params)

    def _message_sequence(self, bot_id: str, params: dict) -> int:
        """解析消息 ID 对应的原始序号。"""
        for key in ('msg_seq', 'msgSeq', 'message_seq', 'messageSeq', 'real_seq', 'realSeq', 'sequence', 'seq'):
            explicit = normalize_int(params.get(key))
            if explicit:
                return explicit
        values = [params.get('message_id'), params.get('messageId')]
        requested_id = 0
        for requested in values:
            try:
                candidate = int(str(requested).strip())
            except (TypeError, ValueError):
                token = str(requested).rsplit(':', 1)[-1].strip()
                try:
                    candidate = int(token)
                except (TypeError, ValueError):
                    continue
            if candidate:
                requested_id = candidate
                break
        scope = str(self._accounts.get(bot_id, {}).get('uin') or bot_id)
        cached = self._message_cache.get(requested_id, scope) or {}
        value = next((cached.get(key) for key in (
            'real_seq', 'realSeq', 'message_seq', 'messageSeq',
            'msg_seq', 'msgSeq', 'sequence',
        ) if cached.get(key) not in (None, '', 0, '0')), 0 if cached else requested_id)
        try:
            return int(str(value).strip() or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    async def _ob_to_segments(message) -> list[dict]:
        return await to_segments(message)

    # ---------- runner 侧 bot 创建 ----------

    async def _create_bot_on_runner(self, bot_id: str) -> None:
        await self._call_runner('bot.create', {'bot_id': bot_id}, timeout=30)
        self._runner_bots.add(bot_id)
