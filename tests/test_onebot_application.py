"""在临时配置和本机随机端口上运行应用，不使用真实 QQ 或登录凭据。"""

import asyncio
import logging
import signal
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
import yaml
from aiohttp.test_utils import unused_port

from core.foundation import logging as framework_logging
from core.foundation.config import cfg
from core.plugins import get_app
from core.protocols.onebot.context import get_adapter
from core.runtime.application import Application
from core.services.config_watcher import ConfigWatcherService
from core.transport.http import HttpServer


class ApplicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        port = unused_port()
        self.url = f'http://127.0.0.1:{port}'
        settings = {
            'server': {'host': '127.0.0.1', 'port': port},
            'web': {'admin_password': 'test-only'},
            'embedded_qq': {'enabled': False},
            'qlinux': {'enabled': False},
            'logging': {'retention_days': 0},
        }
        connections = [{'type': kind, 'enable': True, 'name': kind, 'path': '/OneBotv11', 'port': port} for kind in ('ws_reverse', 'http_server')]
        (root / 'config').mkdir()
        (root / 'config/settings.yaml').write_text(yaml.safe_dump(settings), encoding='utf8')
        (root / 'config/connections.yaml').write_text(yaml.safe_dump({'connections': connections}), encoding='utf8')
        plugin = root / 'plugins' / 'loopback_test'
        plugin.mkdir(parents=True)
        (plugin / 'main.py').write_text(
            """
from core.plugins import current_plugin, handler

events = []
@handler('^ping$')
async def ping(event, match):
    await event.reply('pong')

@current_plugin().hook('after_event')
async def after(event):
    events.append(event.self_id)
""",
            encoding='utf8',
        )
        self.app = Application()
        self.app._base_dir = tmp.name
        self.enterContext(patch.object(cfg, '_data', {}))
        self.enterContext(patch.object(cfg, '_config_dir', ''))
        self.enterContext(patch('core.runtime.application.setup_logger'))
        self.before_errors = list(framework_logging._error_callbacks)
        self.before_handlers = list(logging.getLogger('ElainaQQ').handlers)
        self.addAsyncCleanup(self.app.shutdown)

    def assert_unbound(self):
        self.assertIsNone(get_app())
        self.assertIsNone(get_adapter())
        self.assertFalse(self.app.hook_manager.has('after_event'))
        self.assertEqual(self.before_errors, framework_logging._error_callbacks)
        self.assertEqual(self.before_handlers, logging.getLogger('ElainaQQ').handlers)
        self.assertEqual(self.app.log_service.stats['queued'], 0)

    async def test_loopback_reply_during_concurrent_shutdown(self):
        previous_handler = signal.getsignal(signal.SIGINT)
        ready = asyncio.Event()
        install = self.app._install_signal_handlers

        def installed():
            install()
            ready.set()

        self.enterContext(patch.object(self.app, '_install_signal_handlers', side_effect=installed))
        run = asyncio.create_task(self.app.start())
        async with asyncio.timeout(10):
            await ready.wait()
            plugin = self.app.plugin_manager.plugins['loopback_test'].module
            headers = {'X-Self-Id': '42'}
            event = {'post_type': 'message', 'user_id': 7, 'message_id': 11, 'message': 'ping'}
            async with aiohttp.ClientSession(self.url) as client:
                async with client.get('/health') as health:
                    self.assertEqual(await health.json(), {'status': 'ok'})
                async with client.get('/api/auth/check') as resp:
                    self.assertEqual(resp.status, 401)
                async with client.ws_connect('/OneBotv11', headers=headers) as ws:
                    async with client.post('/OneBotv11', json=event, headers=headers) as resp:
                        self.assertEqual(resp.status, 204)
                    action = await ws.receive_json()
                    self.assertEqual(action['action'], 'send_private_msg')
                    self.assertEqual(action['params']['user_id'], 7)
                    self.assertEqual(action['params']['message'][0]['data']['text'], 'pong')
                    await ws.send_json(event)
                    while not self.app.event_pipeline.stats['duplicates']:
                        await asyncio.sleep(0.01)
                    shutdown = asyncio.create_task(self.app.shutdown())
                    await asyncio.sleep(0)
                    await ws.send_json({'echo': action['echo'], 'status': 'ok', 'retcode': 0, 'data': {'message_id': 12}})
                    await ws.receive()
                    await shutdown
            self.assertFalse(await run)
        self.assertEqual(plugin.events, ['42'])
        with closing(sqlite3.connect(Path(self.app._base_dir) / 'data/log/42/message.db')) as db:
            rows = db.execute('SELECT content FROM log ORDER BY id').fetchall()
        self.assertEqual(rows, [('ping',), ('pong',)])
        self.assertEqual(self.app.event_pipeline.stats['accepted'], 1)
        self.assertFalse(self.app.adapter.api_responses)
        self.assertIs(signal.getsignal(signal.SIGINT), previous_handler)
        self.assert_unbound()

    async def test_startup_failure_unwinds_started_services(self):
        with patch.object(HttpServer, 'start', AsyncMock(side_effect=RuntimeError('bind failure'))), self.assertRaisesRegex(RuntimeError, 'bind failure'):
            await self.app.start()
        await self.app.shutdown()
        self.assertFalse(self.app.plugin_manager.plugins)
        self.assertIsNone(self.app.plugin_manager._watcher_task)
        self.assert_unbound()

    async def test_cleanup_after_panel_subscribed_but_port_bind_failed(self):
        async def bind_failure():
            self.assertGreater(len(framework_logging._error_callbacks), len(self.before_errors))
            raise RuntimeError('failed after setup')

        with patch('core.transport.http.web.TCPSite.start', side_effect=bind_failure), self.assertRaisesRegex(RuntimeError, 'failed after setup'):
            await self.app.start()
        self.assert_unbound()

    async def test_shutdown_stops_pending_startup(self):
        entered = asyncio.Event()

        async def wait_for_bind():
            entered.set()
            await asyncio.Event().wait()

        with patch.object(HttpServer, 'start', side_effect=wait_for_bind):
            run = asyncio.create_task(self.app.start())
            async with asyncio.timeout(5):
                await entered.wait()
                await self.app.shutdown()
                self.assertFalse(await run)
        startup = self.app._startup_task
        assert startup is not None
        self.assertTrue(startup.cancelled())
        self.assertFalse(self.app.plugin_manager.plugins)
        self.assert_unbound()

    async def test_config_change_before_first_poll(self):
        cfg._config_dir = str(Path(self.app._base_dir) / 'config')
        watcher = ConfigWatcherService()
        self.addAsyncCleanup(watcher.shutdown)
        watcher.start()
        task = watcher._task
        watcher.start()
        self.assertIs(watcher._task, task)
        (Path(cfg._config_dir) / 'settings.yaml').write_text('web: {}', encoding='utf8')
        self.assertEqual(watcher._detect_changes(cfg._config_dir), ['settings'])

    async def test_cancel_one_shutdown_waiter(self):
        entered, resume = asyncio.Event(), asyncio.Event()

        async def close():
            entered.set()
            await resume.wait()

        with patch.object(self.app, '_close_components', side_effect=close) as mocked:
            waiter = asyncio.create_task(self.app.shutdown())
            await entered.wait()
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            resume.set()
            await self.app.shutdown()
            mocked.assert_awaited_once()
