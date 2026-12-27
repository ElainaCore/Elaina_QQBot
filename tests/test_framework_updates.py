"""只在临时项目中试装更新，覆盖部分写入、并发、取消和版本记录。"""

import asyncio
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from core.foundation.tasks import finish_in_thread
from web.tools._updater import handlers, mirror
from web.tools._updater.framework import FrameworkUpdater
from web.tools._updater.mirror import detect_environment


def package(files: dict[str, str]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return stream.getvalue()


class UpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.base = self.root / 'app'
        self.base.mkdir()
        self.updater = FrameworkUpdater(str(self.base))
        self.addAsyncCleanup(self.updater.shutdown)
        self.archive = self.root / 'release.zip'
        self.original = self.base / 'main.py'
        self.original.write_text('state = 1')
        self.version = self.base / 'data' / 'version.json'
        self.version.write_text('{"version": "abcdef1"}')

    async def test_shared_mirror_measurement_filters_failed_results_and_survives_cancellation(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        good = {'mirror': 'first', 'success': True}
        bad = {'mirror': 'second', 'success': False}

        async def measure():
            entered.set()
            await release.wait()
            return [good, bad]

        self.addAsyncCleanup(mirror.stop_mirror_test)
        with (
            patch.object(mirror, 'test_all_mirrors', side_effect=measure) as check,
            patch.object(mirror, '_save_mirror_cache') as save,
        ):
            async with asyncio.timeout(2):
                first = asyncio.create_task(mirror.get_fast_mirrors(force=True))
                await entered.wait()
                second = asyncio.create_task(mirror.get_fast_mirrors(force=True))
                await asyncio.sleep(0)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                release.set()
                self.assertEqual(await second, [good])
            check.assert_awaited_once()
            save.assert_called_once_with([good])
            self.assertIsNone(mirror._mirror_testing)

    def test_backup_ignores_hidden_runtime_directories(self):
        for name in ('.venv', '.git', '.mypy_cache', 'plugins', 'data/log'):
            path = self.base / name
            path.mkdir(parents=True)
            (path / 'ignored.txt').write_text('ignored')
        (self.base / '.write_test').write_text('keep me')
        self.assertTrue(detect_environment(self.base)['writable'])
        self.assertEqual((self.base / '.write_test').read_text(), 'keep me')
        with zipfile.ZipFile(self.updater.backup_current_version()) as backup:
            self.assertIn('main.py', backup.namelist())
            self.assertFalse(any('ignored.txt' in name for name in backup.namelist()))

    def test_failed_preflight_preserves_old_version(self):
        self.archive.write_bytes(package({'release/main.py': 'state = 2', 'release/other.py': 'if :'}))
        result = self.updater.apply_update(self.archive, 'abcdef2', skip_backup=True)
        self.assertFalse(result['success'])
        self.assertEqual(self.original.read_text(), 'state = 1')
        self.assertEqual(json.loads(self.version.read_text())['version'], 'abcdef1')
        self.assertFalse(list(self.base.glob('.update-*')))

    def test_failed_version_commit_restores_files_and_directories(self):
        self.archive.write_bytes(package({'release/main.py': 'state = 2', 'release/new/code.py': 'state = 3'}))
        replace = os.replace

        def reject_version(src, dst):
            if dst == self.version:
                raise PermissionError('test read only')
            replace(src, dst)

        with patch('web.tools._updater.install.os.replace', side_effect=reject_version):
            result = self.updater.apply_update(self.archive, 'abcdef2', skip_backup=True)
        self.assertFalse(result['success'])
        self.assertIn('test read only', result['message'])
        self.assertEqual(self.original.read_text(), 'state = 1')
        self.assertFalse((self.base / 'new').exists())
        self.assertEqual(json.loads(self.version.read_text())['version'], 'abcdef1')
        self.assertFalse(list(self.base.glob('.update-*')))

    def test_single_framework_folder_retains_its_name(self):
        self.archive.write_bytes(package({'core/new.py': 'state = 2'}))
        result = self.updater.apply_update(self.archive, 'v1.2.3', skip_backup=True)
        self.assertTrue(result['success'], result)
        self.assertTrue((self.base / 'core/new.py').exists())
        self.assertFalse((self.base / 'new.py').exists())
        self.assertEqual(json.loads(self.version.read_text())['version'], 'v1.2.3')
        self.assertEqual(FrameworkUpdater(str(self.base)).current_version, 'v1.2.3')

    def test_overlay_version_survives_restart_until_git_head_changes(self):
        self.archive.write_bytes(package({'main.py': 'state = 2'}))
        with patch.object(FrameworkUpdater, '_read_git_version', return_value='abcde123'):
            result = self.updater.apply_update(self.archive, 'v1.2.3', skip_backup=True)
            self.assertTrue(result['success'], result)
            info = FrameworkUpdater(str(self.base)).get_version_info()
            self.assertEqual(info['version'], 'v1.2.3')
            self.assertNotIn('base_revision', info)
        with patch.object(FrameworkUpdater, '_read_git_version', return_value='abcde124'):
            self.assertEqual(FrameworkUpdater(str(self.base)).current_version, 'abcde124')

    def test_release_install_falls_back_to_project_for_bad_version_record(self):
        self.version.write_text('[]')
        (self.base / 'pyproject.toml').write_text('[project]\nversion = "2.0.1"\n')
        self.assertEqual(FrameworkUpdater(str(self.base)).get_version_info()['version'], '2.0.1')

    async def test_shutdown_before_job_starts_clears_progress_and_upload(self):
        self.archive.write_bytes(b'unused')

        async def operation():
            self.fail('任务已取消，不应执行')

        self.assertTrue(self.updater.start_job(operation, upload=self.archive))
        await self.updater.shutdown()
        self.assertFalse(self.updater.get_progress()['is_updating'])
        self.assertFalse(self.archive.exists())

    async def test_version_check_does_not_reset_an_in_progress_install(self):
        self.updater._report('updating', '安装中', 60)
        with patch.object(self.updater, '_fetch_api', return_value=[{'sha': '12345678'}]):
            result = await self.updater.check_for_updates()
        self.assertEqual(result['latest_version'], '12345678')
        self.assertEqual(self.updater.get_progress()['stage'], 'updating')

    async def test_invalid_mirror_content_retries_without_overwriting_existing_archive(self):
        async def bad(_request):
            return web.Response(text='invalid')

        async def good(_request):
            return web.Response(body=package({'main.py': 'state = 2'}))

        app = web.Application()
        app.router.add_get('/invalid', bad)
        app.router.add_get('/release', good)
        old = self.base / 'data/temp_update/abcdef12.zip'
        old.parent.mkdir()
        old.write_bytes(b'keep')
        self.updater.custom_mirror = '__github_direct__'
        async with TestServer(app) as server:
            candidates = [str(server.make_url(url)) for url in ('/invalid', '/release')]
            with patch.object(self.updater, '_download_candidates', return_value=candidates), self.assertLogs('ElainaQQ.web.updater', level='WARNING'):
                result = await self.updater.update_to_version('abcdef12', skip_backup=True)
        self.assertTrue(result['success'], result)
        self.assertEqual(self.original.read_text(), 'state = 2')
        self.assertEqual(old.read_bytes(), b'keep')
        self.assertEqual(list(old.parent.iterdir()), [old])

    async def test_shutdown_cancels_job_and_restores_partial_update(self):
        self.archive.write_bytes(package({'main.py': 'state = 2', 'next.py': 'state = 3'}))
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        replace = os.replace

        def pause_after_first(src, dst):
            replace(src, dst)
            if dst == self.original and 'previous' not in Path(src).parts:
                loop.call_soon_threadsafe(entered.set)
                self.updater._stopping.wait(3)

        async def operation():
            return await finish_in_thread(self.updater.apply_update, self.archive, 'abcdef2', True)

        with patch('web.tools._updater.install.os.replace', side_effect=pause_after_first):
            self.assertTrue(self.updater.start_job(operation))
            await asyncio.wait_for(entered.wait(), timeout=2)
            self.assertFalse(self.updater.start_job(operation))
            await self.updater.shutdown()
        self.assertFalse(self.updater.start_job(operation))
        self.assertEqual(self.original.read_text(), 'state = 1')
        self.assertFalse((self.base / 'next.py').exists())
        self.assertFalse(self.updater.get_progress()['is_updating'])

    async def test_upload_preserves_config_and_cleans_temporary_files(self):
        config = self.base / 'config/settings.yaml'
        config.parent.mkdir()
        config.write_text('keep: true')
        self.enterContext(patch.object(handlers, '_updater', self.updater))
        self.enterContext(patch.object(handlers, '_base_dir', str(self.base)))
        app = web.Application()
        app.router.add_post('/update', handlers.handle_upload_update)
        body = FormData()
        data = package({'release/main.py': 'state = 2', 'release/config/settings.yaml': 'keep: false'})
        body.add_field('file', data, filename='release.zip')
        body.add_field('version_name', 'v1.2.3')
        body.add_field('skip_backup', 'true')
        async with TestClient(TestServer(app)) as client:
            async with client.post('/update', data=body) as response:
                self.assertEqual(response.status, 200, await response.text())
            job = self.updater._task
            assert job is not None
            await asyncio.wait_for(job, 3)
        self.assertEqual(self.original.read_text(), 'state = 2')
        self.assertEqual(config.read_text(), 'keep: true')
        self.assertEqual(self.updater.current_version, 'v1.2.3')
        self.assertFalse(list((self.base / 'data/temp_update').glob('*.zip')))
