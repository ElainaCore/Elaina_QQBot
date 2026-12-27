"""离线检验消息缓存、协议端分帧和请求的生命周期。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.protocols.onebot.adapter import OneBotAdapter
from core.protocols.onebot.api import OneBotAPI
from core.protocols.onebot.cache import MessageCache
from core.protocols.onebot.connection import ConnectionManager
from core.runtime.qlinux import runner
from core.runtime.qlinux.actions import admin_action
from core.runtime.qlinux.manager import QLinuxManager


class WebSocketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter = OneBotAdapter()
        self.ws = SimpleNamespace(send_str=AsyncMock())

    async def test_ws_timeout_covers_write_and_cleans_both_indexes(self):
        async def blocked(_payload):
            await asyncio.Event().wait()

        self.ws.send_str.side_effect = blocked
        async with asyncio.timeout(2):
            with self.assertRaises(TimeoutError):
                await self.adapter.call_ws_action(self.ws, 'test', {}, timeout=0.02)
        self.ws.send_str.assert_awaited_once()
        self.assertFalse(self.adapter.api_responses)
        self.assertFalse(self.adapter._api_response_owners)

    async def test_stop_interrupts_forward_reconnect_delay(self):
        manager = ConnectionManager(SimpleNamespace(adapter=self.adapter))
        conn = {'name': 'test', 'url': 'unused', 'reconnect_interval': 60000}
        failed = asyncio.Event()

        async def disconnect():
            failed.set()
            raise OSError('模拟断线')

        with patch.object(manager, '_get_client_session', side_effect=disconnect) as connect, self.assertLogs('ElainaQQ.onebot.connection', level='WARNING'):
            async with asyncio.timeout(2):
                task = asyncio.create_task(manager._forward_loop(conn))
                await failed.wait()
                await manager.stop()
                await task
        connect.assert_awaited_once()

    async def test_disconnect_and_caller_cancellation_are_distinguished(self):
        entered = asyncio.Event()
        self.ws.send_str.side_effect = lambda payload: entered.set()
        api = OneBotAPI(self.adapter)
        async with asyncio.timeout(2):
            for disconnected in (True, False):
                entered.clear()
                self.adapter.register_bot('123', self.ws)
                task = asyncio.create_task(api.call_api('get_login_info', self_id='123'))
                await entered.wait()
                if disconnected:
                    self.adapter.unregister_bot('123', self.ws)
                    result = await task
                    assert result is not None
                    self.assertEqual(result['retcode'], 1500)
                else:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertFalse(self.adapter.api_responses)
                self.assertFalse(self.adapter._api_response_owners)

    async def test_forward_probe_only_promotes_successful_login(self):
        manager = ConnectionManager(SimpleNamespace(adapter=self.adapter))
        conn = {'name': 'a', '_self_id': 'forward:a'}
        self.adapter.register_bot('forward:a', self.ws)
        responses: list[dict[str, object]] = [
            {'data': []},
            {'data': {'user_id': [1]}},
            {'status': 'failed', 'data': {'user_id': 4}},
            {'data': {'user_id': 123}},
        ]
        replies = iter(responses)

        async def respond(payload):
            body = json.dumps(dict(next(replies), echo=json.loads(payload)['echo']))
            self.assertIsNone(self.adapter.decode_ws_event(body, self.ws))

        self.ws.send_str.side_effect = respond
        async with asyncio.timeout(2):
            for expected in ('forward:a', 'forward:a', 'forward:a', '123'):
                await manager._probe_self_id(conn, self.ws)
                self.assertEqual(conn['_self_id'], expected)
                self.assertIs(self.adapter.get_bot_ws(expected), self.ws)
                self.assertFalse(self.adapter.api_responses)

    def test_malformed_frames_do_not_prevent_the_next_event(self):
        for bad in ('[]', '{', '[' * 2000 + ']' * 2000, '{"echo":"expired"}'):
            self.assertIsNone(self.adapter.decode_ws_event(bad, self.ws))
            self.assertEqual(self.adapter.decode_http_event(bad.encode(), {'X-Self-ID': '123'}), (None, 400))
        event = {'postType': 'message', 'selfId': '123'}
        self.assertEqual(self.adapter.decode_ws_event(json.dumps(event), self.ws), event)


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rpc = runner.RunnerRPC(Path('unused'), Path('unused'), '', Mock())
        self.rpc._alive = True
        self.writer = Mock(drain=AsyncMock())
        self.rpc._proc = Mock(returncode=None, stdin=self.writer)

    async def test_concurrent_starts_wait_for_the_same_readiness_probe(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def ping(_method):
            entered.set()
            await release.wait()
            return 'pong'

        self.rpc._alive = False
        self.rpc._sign_server = 'https://example.test/service'
        proc = Mock(returncode=None, stderr=None)
        gateway = Mock(start=AsyncMock(return_value='http://127.0.0.1/'), stop=AsyncMock())
        with (
            patch.object(runner, 'SignGateway', return_value=gateway),
            patch.object(asyncio, 'create_subprocess_exec', return_value=proc) as spawn,
            patch.object(self.rpc, '_read_loop', new_callable=AsyncMock),
            patch.object(self.rpc, 'call', side_effect=ping) as check,
        ):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                tasks.create_task(self.rpc.start())
                await entered.wait()
                second = tasks.create_task(self.rpc.start())
                await asyncio.sleep(0)
                self.assertFalse(second.done())
                release.set()
            gateway.start.assert_awaited_once()
            spawn.assert_awaited_once()
            check.assert_awaited_once_with('ping')

    async def test_serialization_and_write_failure_leave_no_pending_calls(self):
        with self.assertRaises(TypeError):
            await self.rpc.call('test', {'bad': object()})
        self.assertFalse(self.rpc._pending)
        self.writer.write.assert_not_called()
        self.writer.drain.side_effect = BrokenPipeError()
        with self.assertRaises(BrokenPipeError):
            await self.rpc.call('test')
        self.assertFalse(self.rpc._pending)

    async def test_timeout_includes_write_and_cancellation_cleans_up(self):
        entered = asyncio.Event()

        async def blocked():
            entered.set()
            await asyncio.Event().wait()

        self.writer.drain.side_effect = blocked
        async with asyncio.timeout(2):
            with self.assertRaises(TimeoutError):
                await self.rpc.call('test', timeout=0.02)
            self.assertTrue(entered.is_set())
            self.assertFalse(self.rpc._pending)
            entered.clear()
            task = asyncio.create_task(self.rpc.call('test'))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.rpc._pending)

    async def test_frames_are_limited_individually_and_resynchronize_at_newline(self):
        chunks = [b'1234\n12345\n123', b'456789', b'{}\nabc\n12', b'34\n', b'']
        reader = Mock(spec=asyncio.StreamReader, read=AsyncMock(side_effect=chunks))
        with patch.object(runner, '_MAX_RUNNER_FRAME_SIZE', 4), self.assertLogs(level='WARNING'):
            frames = [frame async for frame in runner._runner_frames(reader)]
        self.assertEqual(frames, [b'1234', b'abc', b'1234'])

    async def test_eof_callback_accepts_future_and_releases_reference(self):
        future = asyncio.get_running_loop().create_future()
        self.rpc._on_exit = Mock(return_value=future)
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"id":"q1","result":42}\n')
        reader.feed_eof()
        self.rpc._proc = Mock(returncode=0, stdout=reader)
        response = asyncio.get_running_loop().create_future()
        self.rpc._pending['q1'] = response
        with self.assertLogs(level='WARNING'):
            await self.rpc._read_loop()
        self.assertEqual(await response, 42)
        self.assertIn(future, self.rpc._exit_callbacks)
        future.set_result(None)
        await asyncio.sleep(0)
        self.assertFalse(self.rpc._exit_callbacks)

    def test_runner_aliases_and_missing_sequence(self):
        payload = runner.runner_event_to_onebot(
            {
                'event': 'message',
                'uin': 123,
                'data': {'contact': {'group_uin': '0', 'uin': 4}, 'entities': [None, {'type': 'text', 'text': 12}]},
            }
        )
        assert payload is not None
        self.assertEqual((payload['message_type'], payload['raw_message'], payload['message_id']), ('private', '12', 0))
        for name, kind, subtype in [('notice.notify.poke', 'notify', 'poke'), ('request.group.invite', 'group', 'invite')]:
            item = runner.runner_event_to_onebot({'event': name, 'uin': 123, 'data': {'user_id': 4}})
            assert item is not None
            self.assertEqual(item[f'{item["post_type"]}_type'], kind)
            self.assertEqual(item['sub_type'], subtype)
        self.assertEqual(admin_action('friend_poke', {'user_id': 4, 'duration': None}), ('bot.friend.poke', {'user_uin': 4}))


class MessageCacheTests(unittest.IsolatedAsyncioTestCase):
    def test_signed_ids_sequence_collision_and_eviction(self):
        cache = MessageCache(limit=2)
        cache.put({'message_id': -11, 'real_seq': 5, 'group_id': 1}, 'bot')
        cache.put({'message_id': 11, 'real_seq': 5, 'group_id': 2}, 'bot')
        self.assertEqual((cache.get(-11, 'bot') or {}).get('group_id'), 1)
        self.assertEqual((cache.get(11, 'bot') or {}).get('group_id'), 2)
        self.assertIsNone(cache.get(11, 'other'))
        self.assertIsNone(cache.by_sequence(5, 'bot'))
        cache.put({'message_id': 11, 'real_seq': 6, 'group_id': 2}, 'bot')
        self.assertEqual((cache.by_sequence(5, 'bot') or {}).get('group_id'), 1)
        cache.put({'message_id': 17, 'real_seq': 7}, 'bot')
        self.assertIsNone(cache.by_sequence(5, 'bot'))
        self.assertIsNone(cache.get(-11, 'bot'))
        self.assertEqual(len(cache), 2)

    async def test_recall_notice_does_not_overwrite_cached_message(self):
        with tempfile.TemporaryDirectory() as temp:
            app = SimpleNamespace(_base_dir=temp, ingest_event=AsyncMock(return_value=True))
            manager = QLinuxManager(app)
            manager._accounts['local'] = {'uin': '123'}
            base = {'self_id': '123', 'message_id': -21, 'group_id': 12, 'user_id': 9}
            await manager._ingest(dict(base, post_type='message', message_type='group', message='hello', real_seq=15))
            await manager._ingest(dict(base, post_type='notice', notice_type='group_recall'))
            with patch.object(manager, 'ensure_started', new_callable=AsyncMock) as start:
                result = await manager.handle_action('local', 'get_msg', {'message_id': -21})
            start.assert_not_awaited()
            assert result is not None
            self.assertEqual(result['data']['raw_message'], 'hello')
            self.assertEqual(manager._message_sequence('local', {'message_id': -21}), 15)
            self.assertEqual(manager._message_sequence('local', {'message_seq': 99, 'message_id': -21}), 99)

    async def test_two_sent_messages_with_same_sequence_recall_correct_group(self):
        with tempfile.TemporaryDirectory() as temp:
            manager = QLinuxManager(SimpleNamespace(_base_dir=temp))
            manager._accounts['local'] = {'uin': '123'}
            manager._rpc = Mock(spec=runner.RunnerRPC, alive=True)
            params = {'message': [{'type': 'text', 'data': {'text': 'hi'}}]}
            with patch.object(manager, 'ensure_started', new_callable=AsyncMock), patch.object(manager, '_call_runner', return_value={'sequence': 12}) as call:
                sent = await manager.handle_action('local', 'send_group_msg', dict(params, group_id=8))
                await manager.handle_action('local', 'send_group_msg', dict(params, group_id=9))
                assert sent is not None
                await manager.handle_action('local', 'delete_msg', {'message_id': sent['data']['message_id']})
                call.assert_awaited_with('msg.recall', {'bot_id': 'local', 'group_uin': 8, 'sequence': 12})
