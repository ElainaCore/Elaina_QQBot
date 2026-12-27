"""多渠道入口和插件分发。仅使用内存适配器和临时插件。"""

import asyncio
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core.plugins.manager import PluginManager
from core.protocols.onebot.adapter import OneBotAdapter
from core.protocols.onebot.api import OneBotAPI
from core.protocols.onebot.context import current_self_id
from core.protocols.onebot.contract import Channel, event_deduplication_key, event_ordering_key
from core.protocols.onebot.event import OneBotEvent, parse_event
from core.runtime.application import Application
from core.runtime.event_dispatcher import EventDispatcher
from core.runtime.event_pipeline import EventPipeline


def required_event(payload: dict) -> OneBotEvent:
    event = parse_event(payload)
    if event is None:
        raise AssertionError('测试输入应当解析为有效的 OneBot 事件')
    return event


def message(**extra):
    return dict({'post_type': 'message', 'self_id': '42', 'message_id': 11, 'user_id': 7, 'message': 'hi'}, **extra)


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    def test_cq_and_array_have_the_same_canonical_segments(self):
        segments: list[dict] = [{'type': 'text', 'data': {'text': '1&2'}}, {'type': 'audio', 'data': {'file': 'a,b'}}]
        array = required_event(message(message=segments))
        cq = required_event(message(message='1&amp;2[CQ:voice,file=a&#44;b]'))
        self.assertEqual(array.message, cq.message)
        self.assertEqual(array.raw_message, '1&amp;2[CQ:record,file=a&#44;b]')
        self.assertEqual(cq.raw_message, array.raw_message)
        self.assertEqual(cq.content, '1&2')
        array.message[0]['data']['text'] = 'edited'
        self.assertEqual(array.raw_data['message'][0]['data']['text'], '1&2')
        self.assertEqual(segments[0]['data']['text'], '1&2')

    async def test_child_cancellation_does_not_drop_the_queue(self):
        seen = []

        async def process(item):
            if item == 1:
                child = asyncio.get_running_loop().create_future()
                child.cancel()
                await child
            seen.append(item)

        dispatcher = EventDispatcher(process)
        with self.assertLogs('ElainaQQ.event_dispatcher', level='WARNING'):
            for item in range(3):
                self.assertTrue(await dispatcher.submit('same-session', item))
            await dispatcher.shutdown()
        self.assertEqual(seen, [0, 2])
        self.assertEqual(dispatcher.pending_count, 0)

    def test_incoming_outgoing_order_and_identity(self):
        received = required_event(message(target_id=42))
        sent = required_event(message(post_type='message_sent', user_id=42, target_id=7))
        other = required_event(message(post_type='message_sent', user_id=42, target_id=8))
        self.assertEqual(event_ordering_key(received), event_ordering_key(sent))
        self.assertNotEqual(event_ordering_key(other), event_ordering_key(sent))
        self.assertNotEqual(event_deduplication_key(other), event_deduplication_key(sent))
        self.assertNotEqual(event_ordering_key(received), event_ordering_key(required_event(message(user_id=8, target_id=42))))

    def test_fixed_fields_take_precedence_over_extensions(self):
        event = required_event(message(_extra={'self_id': 88, 'post_type': 'notice', 'hint': 'ok'}))
        self.assertEqual((event.self_id, event.post_type, event.hint), ('42', 'message', 'ok'))

    async def test_same_group_is_serial_across_event_types(self):
        timeline = []
        started = asyncio.Event()
        release = asyncio.Event()
        parallel = asyncio.Event()

        async def process(event):
            if event.post_type == 'message':
                started.set()
                await release.wait()
            elif event.group_id != 7:
                parallel.set()
            timeline.append(event.event_type)

        pipeline = EventPipeline(OneBotAdapter(), EventDispatcher(process))
        self.addAsyncCleanup(pipeline.shutdown)
        for source in Channel:
            self.assertTrue(await pipeline.ingest(message(message_type='group', group_id=7), source=source))
        await asyncio.wait_for(started.wait(), 1)
        for group_id in (7, 8):
            self.assertTrue(await pipeline.ingest({'self_id': 42, 'post_type': 'notice', 'notice_type': 'group_recall', 'group_id': group_id}))
        await asyncio.wait_for(parallel.wait(), 1)
        self.assertEqual(timeline, ['notice.group_recall'])
        release.set()
        await pipeline.shutdown()
        self.assertEqual(timeline, ['notice.group_recall', 'message', 'notice.group_recall'])
        self.assertEqual(pipeline.stats['duplicates'], 3)
        self.assertEqual(pipeline.stats['pending'], 0)
        self.assertFalse(await pipeline.ingest(message()))

    async def test_queue_rejection_does_not_poison_dedup(self):
        process = AsyncMock()
        pipeline = EventPipeline(OneBotAdapter(), EventDispatcher(process, max_pending=1))
        self.assertFalse(await pipeline.ingest({}))
        self.assertTrue(await pipeline.ingest(message()))
        with self.assertLogs(level='WARNING'):
            self.assertFalse(await pipeline.ingest(message(message_id=12)))
        await asyncio.sleep(0)
        self.assertTrue(await pipeline.ingest(message(message_id=12)))
        await pipeline.shutdown()
        self.assertEqual(process.await_count, 2)
        self.assertEqual(pipeline.stats['invalid'], 1)
        self.assertEqual(pipeline.stats['overloaded'], 1)

    async def test_duplicates_do_not_extend_ttl(self):
        pipeline = EventPipeline(OneBotAdapter(), EventDispatcher(AsyncMock()), dedup_ttl=5)
        with patch('core.runtime.event_pipeline.time') as clock:
            clock.monotonic.side_effect = [1, 2, 5, 6.1, 6.2]
            for mid in (11, 12, 11, 11, 12):
                await pipeline.ingest(message(message_id=mid))
        await pipeline.shutdown()
        self.assertEqual(pipeline.stats['accepted'], 3)
        self.assertEqual(pipeline.stats['duplicates'], 2)


class PluginFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'plugins'
        self.folder = self.root / 'demo_flow'
        self.folder.mkdir(parents=True)
        self.app = Application()
        self.adapter = OneBotAdapter()
        self.app._adapter = self.adapter
        self.hooks = self.app.hook_manager
        self.manager = PluginManager(str(self.root), self.hooks)
        self.manager.set_bot_identity_matcher(self.adapter.allows_self_id)
        self.app._plugin_manager = self.manager
        self.addAsyncCleanup(self.app.shutdown)

    async def load(self, source):
        (self.folder / 'main.py').write_text(textwrap.dedent(source), encoding='utf8')
        await self.manager.load(self.folder.name)
        return self.manager.plugins[self.folder.name].module

    async def test_hook_order_rewrite_and_no_match(self):
        plugin = await self.load("""
            from core.plugins import current_plugin, handler
            ctx = current_plugin()
            seen = []

            @ctx.hook('on_raw_event')
            async def raw(event):
                seen.append(event.content)

            @ctx.hook('before_event')
            async def alias(event):
                if event.content == 'hi':
                    event.content = 'hello'
                return event

            @handler('^hello$')
            async def handle(event, match):
                seen.append(event.raw_message)
                await event.reply('ok')

            @ctx.hook('after_event')
            async def done(event):
                seen.append((current_plugin().name, event.content))
        """)
        send = AsyncMock(return_value={'status': 'ok', 'retcode': 0, 'data': {}})
        self.adapter.register_local_bot('42', send)
        await self.app._process_event(required_event(message()))
        await self.app._process_event(required_event(message(message='ignored')))
        self.assertEqual(plugin.seen, ['hi', 'hi', ('demo_flow', 'hello'), 'ignored', ('demo_flow', 'ignored')])
        self.assertEqual(send.await_count, 1)
        self.assertIsNone(current_self_id())

    async def test_replacement_and_short_circuit_and_failure(self):
        original = required_event(message())
        replacement = required_event(message(message='other'))
        after = AsyncMock()
        before = AsyncMock(side_effect=[replacement, None, required_event(message(self_id=77)), original])
        dispatch = AsyncMock(side_effect=[False, RuntimeError('dispatch failed')])
        self.hooks.register('before_event', before)
        self.hooks.register('after_event', after)
        with patch.object(self.manager, 'dispatch', dispatch):
            await self.app._process_event(original)
            self.assertIsNotNone(replacement._api)
            await self.app._process_event(original)
            with self.assertRaises(ValueError):
                await self.app._process_event(original)
            with self.assertRaisesRegex(RuntimeError, 'dispatch failed'):
                await self.app._process_event(original)
        self.assertEqual([c.args[0] for c in after.await_args_list], [replacement, original, original, original])
        self.assertEqual(dispatch.await_count, 2)
        self.assertIsNone(current_self_id())

    async def test_hook_only_plugin_binding_disable_and_failed_reload(self):
        source = """
            from core.plugins import current_plugin
            ctx = current_plugin()
            seen = []

            @ctx.hook('after_event')
            async def observe(event):
                seen.append(event.self_id)
        """
        old = await self.load(source)
        self.adapter.register_identity_alias('local', '42')
        await self.manager.set_plugin_bots({'demo_flow': ['local']})
        await self.app._process_event(required_event(message(self_id=77)))
        await self.manager.disable_plugin('demo_flow')
        await self.app._process_event(required_event(message()))
        await self.manager.enable_plugin('demo_flow')
        with self.assertRaises(RuntimeError):
            await self.load(source + "\n            raise ValueError('broken')\n")
        await self.app._process_event(required_event(message()))
        self.assertEqual(old.seen, ['42'])
        new = await self.load(source)
        await self.app._process_event(required_event(message()))
        self.assertEqual(new.seen, ['42'])
        self.assertEqual(old.seen, ['42'])
        await self.manager.unload('demo_flow')
        self.assertFalse(self.hooks.has('after_event'))
        with self.assertRaises(RuntimeError):
            new.ctx.register_hook('after_event', new.observe)

    async def test_dynamic_fallback_runs_once_and_slash_has_priority(self):
        plugin = await self.load("""
            from core.plugins import handler, current_plugin
            seen = []

            def fallback(event):
                seen.append(current_plugin().name)
                return True

            @handler('.*', fallback=fallback)
            async def default(event, match):
                seen.append('fallback')

            @handler('^/hi$')
            async def command(event, match):
                seen.append(match.group())
        """)
        await self.app._process_event(required_event(message()))
        await self.app._process_event(required_event(message(message='other')))
        self.assertEqual(plugin.seen, ['demo_flow', '/hi', 'demo_flow', 'fallback'])

    async def test_api_middleware_uses_one_generation_per_call(self):
        source = """
            import asyncio
            from core.plugins import api_interceptor
            ready, resume = asyncio.Event(), asyncio.Event()
            seen = []

            @api_interceptor(priority=200)
            async def first(request, call_next):
                ready.set()
                await resume.wait()
                return await call_next()

            @api_interceptor(priority=100)
            async def second(request, call_next):
                seen.append('old')
                return await call_next()
        """
        old = await self.load(source)
        transport = AsyncMock(return_value={'status': 'ok', 'retcode': 0, 'data': {}})
        self.adapter.register_local_bot('42', transport)
        api = OneBotAPI(self.adapter)
        async with asyncio.timeout(3):
            running = asyncio.create_task(api.call_api('get_status', {}, self_id='42'))
            await old.ready.wait()
            new = await self.load(source.replace("'old'", "'new'"))
            old.resume.set()
            await running
            new.resume.set()
            await api.call_api('get_status', {}, self_id='42')
        self.assertEqual(old.seen, ['old'])
        self.assertEqual(new.seen, ['new'])
        self.assertEqual(transport.await_count, 2)

    async def test_typed_permissions_cooldown_and_poke(self):
        plugin = await self.load("""
            from core.plugins import handler
            seen = []

            @handler('^notice[.]notify$', event_types='notice.notify', group_only=True, owner_only=True, cooldown=60)
            async def notify(event, match):
                seen.append(event.user_id)
                await event.call_api('get_status')

            @handler('.*', event_types=['notice.notify.poke', 'notice.notify'], private_only=True)
            async def private(event, match):
                seen.append('private')

            @handler('.*', event_types='notice.notify.poke', group_only=True)
            async def poke(event, match):
                seen.append('poke')

            @handler('.*', event_types='request.friend', owner_only=True, private_only=True)
            async def request(event, match):
                seen.append(event.request_type)
        """)
        action = AsyncMock(return_value={'status': 'ok', 'retcode': 0})
        self.adapter.register_local_bot('42', action)
        self.manager.set_owner_ids(['7'])
        for uid, group, sub in ((8, 9, 'poke'), (7, 9, 'poke'), (7, 9, 'honor'), (7, 0, 'poke')):
            await self.app._process_event(
                required_event(
                    {
                        'self_id': 42,
                        'post_type': 'notice',
                        'notice_type': 'notify',
                        'sub_type': sub,
                        'group_id': group,
                        'user_id': uid,
                    }
                )
            )
        for uid in (8, 7):
            await self.app._process_event(required_event({'self_id': 42, 'post_type': 'request', 'request_type': 'friend', 'user_id': uid}))
        self.assertEqual(plugin.seen, ['poke', 7, 'poke', 'private', 'friend'])
        action.assert_awaited_once_with('get_status', {})
