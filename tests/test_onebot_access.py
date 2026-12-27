"""验证多连接路由、身份切换和内置客户端隔离。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from multidict import CIMultiDict

from core.protocols.onebot.adapter import OneBotAdapter
from core.protocols.onebot.contract import Channel
from core.runtime.application import Application
from core.runtime.embedded.manager import EmbeddedQQManager
from core.runtime.embedded.models import EmbeddedBot


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter = OneBotAdapter()

    async def test_same_uin_detaches_only_its_owner(self):
        adapter = self.adapter
        first, other = object(), object()
        action1, action2 = AsyncMock(return_value={'status': 'ok'}), AsyncMock(return_value={'status': 'ok'})
        for action, owner in [(action1, first), (action2, other)]:
            adapter.register_local_bot('123', action, owner=owner)
            adapter.register_identity_alias('local', '123', owner=owner)
        await adapter.call_local_action('get_login_info', self_id='local')
        action1.assert_awaited_once()
        action2.assert_not_awaited()
        adapter.unregister_local_bot('123', owner=first)
        adapter.unregister_identity_alias('local', owner=first)
        await adapter.call_local_action('get_login_info', self_id='local')
        action2.assert_awaited_once()
        self.assertIsNone(await adapter.call_local_action('get_login_info', self_id='unrelated'))
        adapter.register_local_bot('456', action1, owner=first)
        self.assertEqual(adapter.select_self_id(), '')
        self.assertEqual(adapter.select_self_id('local'), '123')

    async def test_echo_wrong_socket_and_late_disconnect(self):
        adapter = self.adapter
        old, current = object(), object()
        adapter.register_bot('123', old)
        pending = asyncio.get_running_loop().create_future()
        adapter.register_api_response('first', pending, old)
        adapter.register_bot('123', current)
        self.assertTrue(pending.cancelled())
        self.assertFalse(adapter.unregister_bot('123', old))
        self.assertIs(adapter.get_bot_ws('123'), current)
        future = asyncio.get_running_loop().create_future()
        adapter.register_api_response('next', future, current)
        self.assertFalse(adapter.resolve_api_response('next', {'wrong': True}, old))
        self.assertFalse(future.done())
        self.assertTrue(adapter.resolve_api_response('next', {'ok': True}, current))
        self.assertEqual(await future, {'ok': True})

    def test_http_identity_mismatch_and_header_casing(self):
        headers = CIMultiDict({'X-SeLf-Id': '123'})
        self.assertEqual(self.adapter.decode_http_event(b'{"post_type":"notice","self_id":999}', headers)[1], 400)
        event, code = self.adapter.decode_http_event(b'{"post_type":"notice"}', headers)
        assert event is not None
        self.assertEqual((code, event['self_id']), (204, '123'))

    async def test_login_state_change_updates_ownership(self):
        app = Application()
        app._adapter = self.adapter
        self.addAsyncCleanup(app.shutdown)
        bridge = Mock(pid=42, status=SimpleNamespace(uin='100', logged_in=False))
        Application._register_hook_local_bot(app, bridge)
        self.assertFalse(self.adapter.connected_self_ids())
        bridge.status.logged_in = True
        Application._register_hook_local_bot(app, bridge)
        self.assertEqual(self.adapter.connected_self_ids(), ['100'])
        bridge.status.uin = '101'
        Application._register_hook_local_bot(app, bridge)
        self.assertEqual(self.adapter.connected_self_ids(), ['101'])
        await Application._unregister_hook_local_bot(app, bridge)
        self.assertFalse(self.adapter.connected_self_ids())


class EmbeddedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.app = SimpleNamespace(_base_dir=self.base, adapter=OneBotAdapter(), ingest_event=AsyncMock(return_value=True))
        self.enterContext(patch('core.runtime.embedded.manager.cfg.get', side_effect=lambda section, key, default: default))
        self.manager = EmbeddedQQManager(self.app)

    async def test_paths_and_bad_account_metadata(self):
        for name in ['../alice', 'client', '_downloads', 'versions.json', '...', 'runtime', '_CON', 'NUL.ini']:
            with self.assertRaises(ValueError):
                self.manager._data_dir_path(name)
        records = [{'bot_id': 'alice', 'last_seen': 'bad'}, {'bot_id': '_alice'}, {'bot_id': 'bob'}]
        self.manager._accounts_file.write_text(json.dumps(records), encoding='utf-8')
        with self.assertLogs('ElainaQQ.embedded_qq', level='WARNING') as captured:
            self.manager._load_accounts()
        self.assertIn('_alice', captured.output[0])
        self.assertEqual(set(self.manager.bots), {'alice', 'bob'})
        self.assertEqual(self.manager.bots['alice'].last_seen, 0)
        client = self.base / 'custom' / 'qq'
        client.parent.mkdir()
        client.touch()
        self.assertEqual(self.manager._find_qq_path(EmbeddedBot('chosen', qq_path='custom/qq')), client.resolve())

    async def test_old_process_exit_cannot_stop_new_bridge(self):
        stream = asyncio.StreamReader()
        process = Mock(spec=asyncio.subprocess.Process, stdout=stream, wait=AsyncMock(), returncode=1)
        bot = EmbeddedBot('test', process=process, status='online')
        stop_bridge = self.enterContext(patch.object(self.manager, '_stop_bridge', new_callable=AsyncMock))
        task = asyncio.create_task(self.manager._read_output(bot))
        await asyncio.sleep(0)
        bot.process = Mock(returncode=None)
        stream.feed_eof()
        await task
        stop_bridge.assert_not_awaited()
        self.assertEqual(bot.status, 'online')

    async def test_runtime_events_switch_uin_and_reject_other_accounts(self):
        self.manager.bots['test'] = EmbeddedBot('test')
        for uin in ('100', '101'):
            await self.manager.handle_event({'bot_id': 'test', 'runtime': {'status': 'online', 'loginUin': uin}})
        self.assertEqual(self.app.adapter.connected_self_ids(), ['101'])
        self.assertFalse(await self.manager.handle_event({'bot_id': 'test', 'event': {'self_id': '100'}}))
        self.assertTrue(await self.manager.handle_event({'bot_id': 'test', 'event': {'self_id': '101'}}))
        self.assertEqual(self.app.ingest_event.await_args.kwargs['source'], Channel.EMBEDDED)
        await self.manager.handle_event({'bot_id': 'test', 'runtime': {'status': 'offline'}})
        self.assertFalse(self.app.adapter.connected_self_ids())
