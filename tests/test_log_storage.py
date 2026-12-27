"""真实 SQLite 分库、撤回隔离、分页和写入取消。"""

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web

from core.protocols.onebot.event import parse_event
from core.services.event_log import EventLogRecorder
from core.services.logs import LogService
from web.tools import _common, messages


class RemarkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'data' / 'group_remarks.json'
        self.enterContext(
            patch.multiple(messages, _base_dir=tmp.name, _remarks_cache=None, _remarks_revision=0, _remarks_lock=asyncio.Lock(), _chat_cache={})
        )

    async def test_simultaneous_edits_preserve_unrelated_groups(self):
        self.assertEqual(await messages._load_remarks(), {})
        records = {str(i): {'name': f'群{i}'} for i in range(12)}
        await asyncio.gather(*(messages._change_remark(key, value) for key, value in records.items()))
        self.assertEqual(await messages._load_remarks(), records)
        await asyncio.gather(messages._change_remark('2', None), messages._change_remark('3', {'name': '新备注'}))
        del records['2']
        records['3'] = {'name': '新备注'}
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), records)
        self.assertEqual(await messages._load_remarks(), records)

    async def test_malformed_remarks_do_not_get_overwritten(self):
        self.path.parent.mkdir()
        self.path.write_text('{"unfinished":')
        self.assertEqual(await messages._load_remarks(), {})
        with self.assertRaises(web.HTTPConflict) as conflict:
            await messages._change_remark('4', {'name': '新备注'})
        self.assertIn('已保留原文件', conflict.exception.reason)
        self.assertEqual(self.path.read_text(), '{"unfinished":')

    async def test_failed_remark_write_preserves_previous_state(self):
        await messages._change_remark('9', {'name': '原备注'})
        with patch('core.services.files.os.replace', side_effect=PermissionError), self.assertRaises(PermissionError):
            await messages._change_remark('9', None)
        self.assertEqual(await messages._load_remarks(), {'9': {'name': '原备注'}})
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


class LogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LogService(tmp.name, max_batch_size=3, retention_days=0)
        self.addAsyncCleanup(self.store.shutdown)
        self.recorder = EventLogRecorder(self.store)
        self.addCleanup(_common.set_app, _common.get_app())
        _common.set_app(SimpleNamespace(log_service=self.store))

    async def test_recall_is_scoped_to_conversation(self):
        result = {'status': 'ok', 'retcode': 0, 'data': {'message_id': 92}}
        for gid in (90, 91):
            await self.recorder.log_sent_message('42', 'send_group_msg', {'group_id': gid, 'message': 'hi'}, result)
            await self.recorder.log_event(
                parse_event(
                    {
                        'post_type': 'message_sent',
                        'self_id': 42,
                        'group_id': gid,
                        'user_id': 42,
                        'message_type': 'group',
                        'message_id': 92,
                        'message': 'hi',
                    }
                )
            )
        self.assertEqual(self.store.stats['queued'], 2)
        self.assertEqual(await self.store.mark_recalled('42', '92'), 0)
        await self.recorder.log_event(
            parse_event(
                {
                    'post_type': 'notice',
                    'self_id': 42,
                    'group_id': 90,
                    'notice_type': 'group_recall',
                    'message_id': 92,
                    'user_id': 42,
                }
            )
        )
        rows = await self.store.query('message', 'SELECT group_id, extra FROM log ORDER BY id', bot_qq='42')
        self.assertEqual(rows, [{'group_id': '90', 'extra': 'recalled'}, {'group_id': '91', 'extra': 'send'}])

    async def test_no_id_does_not_suppress_new_messages(self):
        for text in ('one', 'two'):
            await self.recorder.log_event(parse_event({'post_type': 'message', 'self_id': 42, 'user_id': 7, 'message': text}))
        rows = await self.store.query('message', 'SELECT content FROM log ORDER BY id', bot_qq='42')
        self.assertEqual([r['content'] for r in rows], ['one', 'two'])

    async def test_chat_summaries_and_equal_time_cursor(self):
        rows = []
        for i, (group, user, time) in enumerate([('9', '42', '14'), ('9', '42', '14'), ('9', '42', '10'), ('', '9', '14'), ('', '9', '10')]):
            rows.append(
                {
                    'group_id': group,
                    'user_id': user,
                    'content': str(i),
                    'timestamp': f'2026-10-01 {time}:00:00',
                    'extra': 'send',
                    'raw_data': '{"group_name":"demo"}',
                }
            )
        await self.store.add_many('message', rows, bot_qq='42')
        groups = await messages._db_chat_stats('group', '42')
        friends = await messages._db_chat_stats('user', '42')
        self.assertEqual((groups['9']['msg_count'], groups['9']['last_content'], groups['9']['group_name']), (3, '1', 'demo'))
        self.assertEqual((friends['9']['msg_count'], friends['9']['last_content']), (2, '3'))
        latest, more = await messages._query_db_history('group', '9', '42', 1, None)
        self.assertTrue(more)
        before = latest[0]['timestamp'], latest[0]['db_id']
        previous, more = await messages._query_db_history('group', '9', '42', 2, before)
        self.assertFalse(more)
        self.assertEqual([r['content'] for r in previous + latest], ['2', '0', '1'])

    async def test_cancel_during_commit_keeps_lock_and_does_not_duplicate(self):
        await self.store.add('lifecycle', {'content': 'one'})
        entered = threading.Event()
        release = threading.Event()
        write = self.store._write_entries

        def blocked(*args):
            entered.set()
            if not release.wait(3):
                raise TimeoutError
            write(*args)

        with patch.object(self.store, '_write_entries', blocked):
            flush = asyncio.create_task(self.store.flush())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                flush.cancel()
                await asyncio.sleep(0)
                self.assertEqual(self.store.stats['queued'], 1)
                await self.store.add('lifecycle', {'content': 'two'})
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await flush
        rows = await self.store.query('lifecycle', 'SELECT content FROM log ORDER BY id')
        self.assertEqual([r['content'] for r in rows], ['one', 'two'])
        self.assertEqual(self.store.stats['queued'], 0)

    async def test_failed_commit_remains_queued_in_order(self):
        await self.store.add_many('lifecycle', [{'content': i} for i in range(6)])
        with patch.object(self.store, '_write_entries', side_effect=OSError('write failed')), self.assertRaises(OSError):
            await self.store.flush()
        self.assertEqual(self.store.stats['queued'], 6)
        rows = await self.store.query('lifecycle', 'SELECT content FROM log ORDER BY id')
        self.assertEqual([r['content'] for r in rows], list('012345'))
