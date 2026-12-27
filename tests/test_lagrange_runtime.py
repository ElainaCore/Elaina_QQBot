"""Lagrange 的健康检查、进程生命周期和账号恢复，不向 QQ 发起登录。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from core.protocols.onebot.adapter import OneBotAdapter
from core.runtime.qlinux import runner
from core.runtime.qlinux.manager import QLinuxManager
from core.runtime.qlinux.signing import PROTOCOL_BUILD, SignService, parse_health


class SigningTests(unittest.IsolatedAsyncioTestCase):
    def test_urls_and_versions(self):
        base = 'https://example.test/service'
        endpoint = f'{base}/api/sign/{PROTOCOL_BUILD}'
        self.assertEqual(SignService.parse(base + '/').server, base)
        self.assertEqual(SignService.parse(base + '/api/sign/').server, base)
        self.assertEqual(SignService.parse(endpoint).health_url, base + '/health')
        self.assertEqual(SignService.parse(base + '?key=test').server, endpoint + '?key=test')
        self.assertEqual(SignService.parse(endpoint + '?key=test').health_url, base + '/health')
        self.assertEqual(SignService.parse(base, '').health_url, '')
        for url in ('file:///tmp', 'https://user@example.test', base + '/api/sign/001', 'https://a:99999'):
            with self.assertRaises(ValueError):
                SignService.parse(url)
        self.assertFalse(parse_health(b'{"status":"ok","version":"3.2.36-55723"}').healthy)
        self.assertFalse(parse_health(b'{"status":"ok","platform":"Windows"}').healthy)
        self.assertIsNone(parse_health(b'<html>ok</html>').healthy)

    async def test_health_checks_exclude_credentials(self):
        seen = []

        async def handle(request):
            seen.append(request.path_qs)
            if request.path == '/health':
                return web.json_response({'status': 'ok', 'version': f'3.2.26-{PROTOCOL_BUILD}'})
            return web.Response(status=int(request.match_info['name']), text='private error')

        app = web.Application()
        app.router.add_get('/{name}', handle)
        async with TestServer(app) as server:
            url = str(server.make_url('/?token=private'))
            self.assertTrue((await SignService.parse(url).probe()).healthy)
            self.assertIsNone((await SignService.parse(url, '404').probe()).healthy)
            for status in ('403', '503'):
                response = await SignService.parse(url, status).probe()
                self.assertFalse(response.healthy)
                self.assertIn(status, response.error)
                self.assertNotIn('private', str(response.public()))
        self.assertEqual(seen, ['/health', '/404', '/403', '/503'])

    async def test_stderr_does_not_leak_response_body(self):
        rpc = runner.RunnerRPC(Path('runner'), Path('.'), '', lambda _: None)
        stream = asyncio.StreamReader()
        stream.feed_data(b'[sign] command -> HTTP 503: token=private\nmore-private\n')
        stream.feed_eof()
        with self.assertLogs('ElainaQQ', level='WARNING') as captured:
            await rpc._read_stderr(stream)
        self.assertIn('503', rpc.recent_sign_error)
        self.assertNotIn('private', str(captured.output))
        with patch.object(runner.time, 'monotonic', return_value=10**16):
            self.assertEqual(rpc.recent_sign_error, '')


class LagrangeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.adapter = OneBotAdapter()
        self.manager = QLinuxManager(SimpleNamespace(_base_dir=self.root, adapter=self.adapter, ingest_event=AsyncMock()))
        self.ensure_started = self.enterContext(patch.object(self.manager, 'ensure_started', new_callable=AsyncMock))
        self.rpc = Mock(spec=runner.RunnerRPC, alive=True, call=AsyncMock(return_value={'started': True}), recent_sign_error='', sign_server='')
        self.manager._rpc = self.rpc

    async def test_stopped_account_is_recreated_and_stale_events_ignored(self):
        mgr = self.manager
        await mgr.create_account('local')
        await mgr.login_qr('local')
        mgr._on_runner_event({'event': 'qr.code', 'bot_id': 'local', 'png_base64': 'temp'})
        self.assertTrue(mgr.get_qr_image('local'))
        self.assertTrue((await mgr.login_qr('local'))['already_running'])
        await mgr.stop_account('local')
        mgr._on_runner_event({'event': 'bot.online', 'bot_id': 'local', 'uin': '100'})
        self.assertIsNone(mgr.get_qr_image('local'))
        self.assertEqual(mgr.list_accounts()[0]['status'], 'stopped')
        self.assertFalse(self.adapter.connected_self_ids())
        await mgr.login_qr('local')
        self.assertEqual([c.args[0] for c in self.rpc.call.await_args_list],
                         ['bot.create', 'bot.login.qr', 'bot.stop', 'bot.create', 'bot.login.qr'])
        mgr._on_runner_event({'event': 'login.completed', 'bot_id': 'local', 'success': True, 'uin': '100'})
        self.assertEqual(self.adapter.select_self_id('local'), '100')
        await mgr.delete_account('local')
        self.assertFalse(self.adapter.connected_self_ids())

    async def test_failed_login_can_restart_and_qr_does_not_survive(self):
        mgr = self.manager
        await mgr.login_qr('local')
        mgr.cache_qr('local', 'temp', '')
        mgr._on_runner_event({'event': 'login.result', 'bot_id': 'local', 'success': False, 'state': 235})
        self.assertIn('版本过低', mgr.list_accounts()[0]['last_error'])
        self.assertIsNone(mgr.get_qr_image('local'))
        self.assertTrue((await mgr.login_qr('local'))['started'])
        mgr._on_runner_event({'event': 'qr.state', 'bot_id': 'local', 'state': 'CodeExpired'})
        self.assertEqual(mgr.list_accounts()[0]['status'], 'offline')

    async def test_read_only_and_invalid_operations_do_not_start_runner(self):
        await self.manager.restore()
        self.manager.list_accounts()
        self.manager.sign_status()
        with self.assertRaises(ValueError):
            await self.manager.create_account('../accounts')
        with self.assertRaises(ValueError):
            await self.manager.delete_account('unknown')
        self.ensure_started.assert_not_awaited()

    async def test_runner_failure_never_replays_send(self):
        self.rpc.call.side_effect = BrokenPipeError()
        with (
            patch.object(self.manager, '_recover_runner', new_callable=AsyncMock) as recover,
            self.assertLogs('ElainaQQ.qlinux', level='WARNING') as captured,
            self.assertRaisesRegex(RuntimeError, '未自动重试'),
        ):
            await self.manager._call_runner('msg.send.segments')
        self.assertIn('msg.send.segments', captured.output[0])
        self.rpc.call.assert_awaited_once()
        recover.assert_awaited_once()

    async def test_corrupted_archive_does_not_replace_installed_runner(self):
        with patch.object(runner.platform, 'machine', return_value='amd64'), \
                patch.object(runner.platform, 'system', return_value='Windows'), \
                patch.object(runner, '_FALLBACK_MIRRORS', ['']):
            downloader = runner.RunnerDownloader(self.root)
            downloader.exe_path.write_bytes(b'old binary')
            downloader.version_path.write_text(runner.RUNNER_VERSION, encoding='utf-8')
            self.assertFalse(downloader.has_runner())

            async def download(url, dest):
                dest.write_bytes(b'corrupt archive')

            with (
                patch.object(downloader, '_download', side_effect=download),
                self.assertLogs('ElainaQQ.qlinux', level='WARNING') as captured,
                self.assertRaises(RuntimeError),
            ):
                await downloader.ensure_runner()
            self.assertIn('下载或校验失败', captured.output[0])
            self.assertEqual(downloader.exe_path.read_bytes(), b'old binary')

    def test_arm_is_not_given_x64_binary(self):
        with patch.object(runner.platform, 'machine', return_value='aarch64'), self.assertRaisesRegex(RuntimeError, 'x64'):
            runner._runner_asset()
