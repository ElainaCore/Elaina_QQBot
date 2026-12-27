"""仪表盘分时统计和面板 Markdown 消息的持久化。"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from core.services.event_log import EventLogRecorder
from core.services.logs import LogService
from web.tools import _common, messages


class PanelActivityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LogService(tmp.name)
        self.addAsyncCleanup(self.store.shutdown)
        self.addCleanup(_common.set_app, _common.get_app())
        adapter = SimpleNamespace(
            connected_self_ids=lambda: ['10001', 'alias'],
            resolve_self_id=lambda value: '10001' if value == 'alias' else value,
        )
        embedded = SimpleNamespace(list_bots=lambda: [{'uin': '10002'}, {'uin': '10001'}])
        _common.set_app(SimpleNamespace(log_service=self.store, adapter=adapter, embedded_qq=embedded))

    async def test_rolling_activity_counts_each_account_once(self):
        now = datetime(2026, 12, 27)
        for offset, extra in (
            (0, 'send'),
            (-1, '{"direction":"send"}'),
            (-7400, '{"direction":"receive"}'),
            (-86399, ''),
            (-86400, 'send'),
            (10, ''),
            (-200, '{invalid'),
        ):
            row = {'timestamp': (now + timedelta(seconds=offset)).isoformat(' '), 'extra': extra}
            await self.store.add('message', row, bot_qq='10001')
        await self.store.add('message', {'timestamp': now.isoformat(' '), 'extra': 'send'}, bot_qq='10002')
        with patch.object(messages, 'datetime') as clock:
            clock.now.return_value = now
            result = json.loads((await messages.handle_message_activity(None)).text)
        self.assertEqual(len(result['hours']), 25)
        online, offline = result['accounts']
        self.assertEqual(online['sent'][-1], 2)
        self.assertEqual(sum(online['sent']), 2)
        self.assertEqual(online['received'][0], 1)
        self.assertEqual(sum(online['received']), 3)
        self.assertEqual(sum(offline['sent']), 1)

    async def test_mixed_markdown_survives_sent_history_without_attachment_data(self):
        events = []
        recorder = EventLogRecorder(self.store, lambda name, event: events.append(event))
        text = '## **更新**\r- 一\r- 二'
        params = {
            'group_id': '12345',
            'message': [
                {'type': 'text', 'data': {'text': '前文'}},
                {'type': 'markdown', 'data': {'data': {'content': text}}},
                {'type': 'image', 'data': {'file': 'base64://sample'}},
            ],
        }
        response = {'status': 'ok', 'retcode': 0, 'data': {'message_id': '201'}}
        await recorder.log_sent_message('10001', 'send_group_msg', params, response)
        rows = await self.store.query('message', 'SELECT * FROM log', bot_qq='10001')
        prepared, *_ = messages._prepare_history(rows, '10001')
        sent = messages._render_history(prepared, '10001', {})[0]
        self.assertTrue(sent['is_self'])
        self.assertEqual(sent['content'], '前文[Markdown] 更新[图片]')
        self.assertEqual(sent['message_segments'][1]['data']['content'], text)
        self.assertEqual(sent['raw_message'], events[0]['raw_message'])
        self.assertNotIn('base64://', sent['raw_message'])
