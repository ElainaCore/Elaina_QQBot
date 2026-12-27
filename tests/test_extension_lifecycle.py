"""扩展生命周期和 ZIP 更新均在独立的临时工作区运行。"""

import asyncio
import json
import sys
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import yaml
from aiohttp.test_utils import make_mocked_request

from core.foundation.hooks import HookManager
from core.plugins.manager import PluginManager
from core.protocols.onebot.event import parse_event
from core.runtime.extensions.manager import ModuleManager
from web.tools import plugin_mgr
from web.tools._plugin_mgr import archives, config_files, context, uninstall

_MODULE = """
    __module_meta__ = {'name': '同一个显示名'}

    async def setup(ctx):
        @ctx.hook('observe')
        async def observe(seen):
            seen.append('old')
        return 'old'
"""

_PLUGIN = """
    from core.plugins import current_plugin
    ctx = current_plugin()

    @ctx.hook('observe')
    async def observe(seen):
        seen.append('plugin')
"""


class ExtensionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.hooks = HookManager()
        self.pm = PluginManager(str(self.root / 'plugins'), self.hooks)
        self.mm = ModuleManager(str(self.root / 'modules'), self.hooks)
        self.addAsyncCleanup(self.mm.shutdown)
        self.addAsyncCleanup(self.pm.shutdown)
        self.addCleanup(context.set_context, context._app, context._base_dir)
        context.set_context(SimpleNamespace(module_manager=self.mm, plugin_manager=self.pm), temp.name)

    def write(self, name, source, *, kind='modules', filename='main.py'):
        path = self.root / kind / name / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding='utf8')
        return path

    async def upload(self, name, source, *, module=True):
        path = self.root / f'{name}.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr(f'{name}/', '')
            archive.writestr(f'{name}/main.py', textwrap.dedent(source))
        return await archives._install_archive(str(path), path.name, module=module)

    async def observe(self):
        seen: list[str] = []
        await self.hooks.emit('observe', seen)
        return seen

    async def test_switch_failure_preserves_previous_state(self):
        self.write('persist', _MODULE)
        await self.mm.discover()
        save = 'core.runtime.extensions.manager.write_json'
        with patch(save, side_effect=OSError('disk full')), self.assertLogs(level='WARNING'):
            self.assertFalse(await self.mm.enable('persist'))
        self.assertFalse(self.mm.is_enabled('persist'))
        self.assertEqual(await self.observe(), [])
        self.assertTrue(await self.mm.enable('persist'))
        with patch(save, side_effect=OSError('disk full')), self.assertLogs(level='WARNING'):
            self.assertFalse(await self.mm.disable('persist'))
        self.assertTrue(self.mm.is_enabled('persist'))
        self.assertTrue(self.mm.is_module_enabled_persist('persist'))
        self.assertEqual(await self.observe(), ['old'])

    async def test_invalid_extension_path_is_rejected(self):
        self.write('outside', _MODULE, kind='other')
        self.assertIsNone(await self.mm.discover_module('../other/outside'))
        with self.assertRaises(ValueError):
            await self.pm.load('../other/outside')

    async def test_same_display_name_and_parallel_persistence(self):
        for name in ('mod_alpha', 'mod_beta'):
            self.write(name, _MODULE.replace('old', name))
        await self.mm.discover()
        self.assertEqual(await asyncio.gather(self.mm.enable('mod_alpha'), self.mm.enable('mod_beta')), [True, True])
        enabled = json.loads((self.root / 'modules/modules_enabled.json').read_text())
        self.assertEqual(enabled, {'mod_alpha': True, 'mod_beta': True})
        await self.mm.discover()
        self.assertCountEqual(await self.observe(), ['mod_alpha', 'mod_beta'])
        await self.mm.disable('mod_alpha')
        self.assertEqual(await self.observe(), ['mod_beta'])
        self.assertNotIn('modules.mod_alpha', sys.modules)

    async def test_slow_setup_is_independent_and_shutdown_stops_it(self):
        self.write('blocked', _MODULE)
        self.write('quick', _MODULE)
        await self.mm.discover()
        started = asyncio.Event()
        closed = AsyncMock()

        async def setup(ctx):
            ctx.register_hook('observe', AsyncMock())
            started.set()
            await asyncio.Event().wait()

        slow = SimpleNamespace(setup=setup, teardown=closed)
        real_import = self.mm._import_module

        def module(name, path):
            return slow if name == 'blocked' else real_import(name, path)

        with patch.object(self.mm, '_import_module', module):
            enabling = asyncio.create_task(self.mm.enable('blocked'))
            await asyncio.wait_for(started.wait(), 2)
            self.assertFalse(self.hooks.has('observe'))
            self.assertTrue(await asyncio.wait_for(self.mm.enable('quick'), 2))
            self.mm.begin_shutdown()
            self.assertFalse(await enabling)
            self.assertFalse(await self.mm.enable('blocked'))
            self.assertFalse(self.mm.is_module_enabled_persist('blocked'))
            self.assertEqual(await self.observe(), ['old'])
            await self.mm.shutdown()
            closed.assert_awaited_once()
            self.assertFalse(self.hooks.has('observe'))

    async def test_submodules_are_reimported_and_disable_waits_for_reload(self):
        self.write('nested', 'from .helper import value\nasync def setup(ctx):\n    return value')
        self.write('nested', 'value = 1', filename='helper.py')
        await self.mm.discover()
        self.assertTrue(await self.mm.enable('nested'))
        self.write('nested', 'value = 2', filename='helper.py')
        self.assertTrue(await self.mm.reload('nested'))
        self.assertEqual(self.mm.get('nested'), 2)
        self.assertEqual(await asyncio.gather(self.mm.reload('nested'), self.mm.disable('nested')), [True, True])
        self.assertNotIn('modules.nested.helper', sys.modules)
        self.assertFalse(self.mm.is_enabled('nested'))
        self.assertFalse(await self.mm.reload('nested', only_if_enabled=True))

    async def test_module_archive_discovery_commit_and_rollback(self):
        self.assertEqual(await self.upload('mod_zip', _MODULE), ('mod_zip', False))
        self.assertFalse(self.mm.is_enabled('mod_zip'))
        self.assertTrue(await self.mm.enable('mod_zip'))
        cfg = self.write('mod_zip', 'limit: 2', filename='config.yaml')
        data = self.write('mod_zip', 'untouched', filename='data/state.txt')
        self.assertEqual(await self.upload('mod_zip', _MODULE.replace('old', 'new')), ('mod_zip', True))
        self.assertEqual(await self.observe(), ['new'])
        with self.assertLogs(level='ERROR'), self.assertRaises(RuntimeError):
            await self.upload('mod_zip', _MODULE.replace("return 'old'", "raise RuntimeError('broken setup')"))
        self.assertEqual(await self.observe(), ['new'])
        self.assertTrue(self.mm.is_module_enabled_persist('mod_zip'))
        self.assertEqual(cfg.read_text(), 'limit: 2')
        self.assertEqual(data.read_text(), 'untouched')
        self.assertIn("return 'new'", (cfg.parent / 'main.py').read_text())
        self.assertEqual(list(cfg.parent.parent.glob('.*')), [])

    async def test_interrupted_module_update_restores_previous_files(self):
        path = self.write('mod_cancel', _MODULE)
        await self.mm.discover()
        await self.mm.enable('mod_cancel')
        started = asyncio.Event()
        real_prepare = self.mm._prepare

        async def pause(info):
            await real_prepare(info)
            started.set()
            await asyncio.Event().wait()

        with patch.object(self.mm, '_prepare', pause):
            upload = asyncio.create_task(self.upload('mod_cancel', _MODULE.replace('old', 'bad')))
            await asyncio.wait_for(started.wait(), 2)
            self.mm.begin_shutdown()
            with self.assertRaises(RuntimeError):
                await upload
        await self.mm.shutdown()
        self.assertIn("return 'old'", path.read_text())
        self.assertFalse(self.hooks.has('observe'))
        self.assertTrue(self.mm.is_module_enabled_persist('mod_cancel'))

    async def test_plugin_zip_rollback_and_syntax_check(self):
        path = self.write('plug_zip', _PLUGIN, kind='plugins')
        await self.pm.load_all()
        with self.assertRaises(ValueError):
            await self.upload('plug_zip', 'async def bad(', module=False)
        with self.assertRaises(RuntimeError):
            await self.upload('plug_zip', _PLUGIN + "\n    raise ValueError('broken import')", module=False)
        self.assertEqual(await self.observe(), ['plugin'])
        self.assertEqual(path.read_text(), textwrap.dedent(_PLUGIN))
        await self.upload('plug_zip', _PLUGIN.replace("'plugin'", "'changed'"), module=False)
        self.assertEqual(await self.observe(), ['changed'])

    async def test_interrupted_plugin_update_rolls_back_before_shutdown(self):
        path = self.write('plug_cancel', _PLUGIN, kind='plugins')
        await self.pm.load_all()
        ready = asyncio.Event()

        async def started():
            ready.set()

        self.hooks.register('test.setup_started', started)
        candidate = """
            import asyncio
            from core.plugins import current_plugin, on_load

            @on_load
            async def setup():
                await current_plugin().emit('test.setup_started')
                await asyncio.Event().wait()
        """
        async with asyncio.timeout(3):
            update = asyncio.create_task(self.upload('plug_cancel', candidate, module=False))
            await ready.wait()
            self.assertEqual(await self.observe(), ['plugin'])
            await self.pm.shutdown()
            with self.assertRaisesRegex(RuntimeError, '关闭'):
                await update
        self.assertEqual(path.read_text(), textwrap.dedent(_PLUGIN))
        self.assertFalse(self.pm.plugins)
        self.assertEqual(await self.observe(), [])
        self.assertNotIn('plugins.plug_cancel', sys.modules)

    async def test_plugin_subfile_switch_and_hot_reload(self):
        self.write('plug_switch', 'from . import sub', kind='plugins')
        path = self.write('plug_switch', _PLUGIN, kind='plugins', filename='sub.py')
        await self.pm.load_all()
        self.assertEqual(await self.observe(), ['plugin'])
        await self.pm.disable_plugin('plug_switch/sub')
        self.assertEqual(await self.observe(), [])
        await self.pm.enable_plugin('plug_switch/sub')
        path.write_text(textwrap.dedent(_PLUGIN.replace("'plugin'", "'updated'")), encoding='utf8')
        await self.pm._watch_once()
        self.assertEqual(await self.observe(), ['updated'])
        await self.pm.disable_plugin('plug_switch/main.py')
        self.assertTrue(self.pm.is_disabled('plug_switch'))
        persisted = json.loads((self.root / 'plugins/plugins_disabled.json').read_text())
        self.assertEqual(persisted, ['plug_switch'])

    async def test_plugin_file_binding_applies_to_handlers_and_hooks(self):
        self.write('plug_bound', 'from . import sub', kind='plugins')
        self.write(
            'plug_bound',
            """
            from core.plugins import current_plugin, handler
            seen = []
            @current_plugin().hook('after_event')
            async def after(event):
                seen.append(('hook', event.self_id))
            @handler('.*')
            async def command(event, match):
                seen.append(('handler', event.self_id))
        """,
            kind='plugins',
            filename='sub.py',
        )
        await self.pm.load_all()
        await self.pm.set_plugin_bots({'plug_bound': ['5'], 'plug_bound/sub': ['6']})
        for bot in (5, 6):
            event = parse_event({'self_id': bot, 'post_type': 'message', 'message': 'hello'})
            await self.pm.dispatch(event)
            await self.hooks.emit('after_event', event)
        self.assertEqual(self.pm.plugins['plug_bound'].module.sub.seen, [('handler', '6'), ('hook', '6')])

    async def test_module_config_failed_reload_is_reported(self):
        manager = SimpleNamespace(is_enabled=lambda name: True, reload=AsyncMock(return_value=False))
        path = self.write('cfg_demo', 'test: 1', filename='data/config.yaml')
        response = await config_files._save_config(str(path), 'test: 2', 'yaml', manager, 'cfg_demo')
        self.assertEqual(response.status, 409)
        self.assertTrue(json.loads(response.body)['saved'])
        self.assertFalse(json.loads(response.body)['success'])
        self.assertEqual(path.read_text(), 'test: 2')

    async def test_root_config_discovery_and_quoted_strings(self):
        self.write('cfg_root', _MODULE)
        path = self.write('cfg_root', 'account: "2"  # QQ\n', filename='config.yaml')
        self.write('cfg_root', '[]', filename='config/extra.json')
        self.write('cfg_root', '[]', filename='data/list.json')
        scanned = plugin_mgr._scan_modules()
        self.assertEqual([item['name'] for item in scanned[0]['config_files']], ['config.yaml', 'extra.json', 'list.json'])
        content = 'account: "00123"\nmode: "on"\nsecret: "x:y"\n'
        response = await config_files._save_config(str(path), content, 'yaml', self.mm, 'cfg_root')
        self.assertEqual(response.status, 200)
        self.assertIn('# QQ', path.read_text())
        self.assertEqual(yaml.safe_load(path.read_text()), yaml.safe_load(content))

    async def test_uninstall_stops_if_disable_failed(self):
        path = self.write('keep_module', _MODULE)
        await self.mm.discover()
        self.assertTrue(await self.mm.enable('keep_module'))
        with patch('core.runtime.extensions.manager.write_json', side_effect=OSError('disk full')), self.assertLogs(level='WARNING'):
            result = await uninstall._uninstall('keep_module', 'module', str(path.parent), False, {})
        self.assertEqual(result.status, 409)
        self.assertTrue(path.exists())
        self.assertTrue(self.mm.is_enabled('keep_module'))

    async def test_failed_plugin_enable_restores_disabled_flag(self):
        self.write('bad_entry', "raise RuntimeError('bad entry')", kind='plugins')
        await self.pm.disable_plugin('bad_entry')
        body = {'name': 'bad_entry', 'file': 'main.py', 'action': 'enable'}
        with patch.object(plugin_mgr, 'json_body', return_value=body), self.assertLogs(level='ERROR'):
            result = await plugin_mgr.handle_toggle_plugin(make_mocked_request('POST', '/api/plugin/toggle'))
        self.assertEqual(result.status, 500)
        self.assertTrue(self.pm.is_disabled('bad_entry'))
        self.assertNotIn('bad_entry', self.pm.plugins)
