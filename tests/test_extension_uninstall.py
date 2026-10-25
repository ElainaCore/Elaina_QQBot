import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from web.tools._plugin_mgr import context
from web.tools._plugin_mgr.uninstall import handle_uninstall


class UninstallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.previous = context._app, context._base_dir
        self.pm = SimpleNamespace(unload=AsyncMock())
        self.mm = SimpleNamespace(disable=AsyncMock())
        context.set_context(SimpleNamespace(plugin_manager=self.pm, module_manager=self.mm), str(self.root))
        app = web.Application()
        app.router.add_post('/api/plugins/uninstall', handle_uninstall)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        context.set_context(*self.previous)
        self.temporary.cleanup()

    async def test_preserves_data_and_config_after_unloading(self):
        target = self.root / 'plugins' / 'demo'
        for name in ('config/settings.yaml', 'data/state.json', 'main.py', 'services/worker.py'):
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('test')
        response = await self.client.post('/api/plugins/uninstall', json={'name': 'demo', 'type': 'plugin'})
        self.assertEqual(response.status, 200)
        self.assertTrue((await response.json())['success'])
        self.pm.unload.assert_awaited_once_with('demo')
        self.assertTrue((target / 'data/state.json').exists())
        self.assertTrue((target / 'config/settings.yaml').exists())
        self.assertFalse((target / 'main.py').exists())
        self.assertFalse((target / 'services').exists())

    async def test_module_uses_module_manager(self):
        target = self.root / 'modules/demo'
        target.mkdir(parents=True)
        (target / 'main.py').write_text('test')
        response = await self.client.post('/api/plugins/uninstall', json={'name': 'demo', 'type': 'module'})
        self.assertEqual(response.status, 200)
        self.mm.disable.assert_awaited_once_with('demo')
        self.pm.unload.assert_not_called()

    async def test_system_and_invalid_paths_are_rejected(self):
        for payload in ({'name': '../outside'}, {'name': 'demo/sub'}, {'name': 'C:\\outside'},
                        {'name': 'system'}, {'name': 'demo', 'type': []}):
            response = await self.client.post('/api/plugins/uninstall', json=payload)
            self.assertIn(response.status, (400, 403))
        self.pm.unload.assert_not_called()


if __name__ == '__main__':
    unittest.main()
