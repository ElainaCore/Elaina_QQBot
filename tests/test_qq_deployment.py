"""QQ 安装和下载测试。只使用临时目录、合成安装包和本机 HTTP 服务。"""

import asyncio
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from core.runtime.qq.archive import extract_deb
from core.runtime.qq.catalog import QQ_VERSIONS
from core.runtime.qq.distribution import QQManager
from core.runtime.qq.launcher import QQLauncher

KEY = 'linux_x64_deb'


def make_deb(version, extra=None):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode='w:xz') as tar:
        files = {
            './opt/QQ/qq': b'client',
            './opt/QQ/resources/app/package.json': json.dumps({'version': version}).encode(),
        }
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            entry.mode = 0o755
            tar.addfile(entry, io.BytesIO(content))
        if extra is not None:
            tar.addfile(extra)
    data = payload.getvalue()
    header = b'data.tar.xz/'.ljust(48) + str(len(data)).encode().ljust(10) + b'\x60\n'
    return b'!<arch>\n' + header + data


class QQDeploymentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.manager = QQManager(Path(temp.name) / '部署 测试')
        self.host = dict(system='linux', arch='x64', rpm_extract=False)
        self.enterContext(patch.object(self.manager, 'platform_info', return_value=self.host))
        self.package = self.manager._version_path(KEY)
        def local_executable(paths):
            return QQManager._existing([p for p in paths if p.is_relative_to(self.manager.base_dir)])

        self.enterContext(patch.object(self.manager, '_existing', side_effect=local_executable))

    def pin(self, data, **overrides):
        info = dict(QQ_VERSIONS[KEY], size=len(data), sha256=hashlib.sha256(data).hexdigest())
        info.update(overrides)
        self.enterContext(patch.dict(QQ_VERSIONS, {KEY: info}))

    def test_platform_and_build_selection(self):
        self.assertEqual(self.manager.detect_platform(), KEY)
        self.host.update(distro_id='fedora', rpm=True, arch='arm64')
        self.assertEqual(self.manager.detect_platform(), 'linux_arm64_deb')
        self.host['rpm_extract'] = True
        self.assertEqual(self.manager.detect_platform(), 'linux_arm64_rpm')
        self.assertTrue(self.manager.is_compatible('linux_arm64_rpm_compat'))
        self.assertFalse(self.manager.is_compatible(KEY))
        self.host.update(system='windows', arch='x64')
        self.assertFalse(self.manager.is_compatible('windows_x64_latest'))
        self.assertIn(QQ_VERSIONS['windows_x64']['version'], QQLauncher.windows_supported_versions())
        self.host['arch'] = 'unsupported'
        self.assertIsNone(self.manager.detect_platform())
        self.assertFalse(self.manager.get_install_status()['installed'])

    def test_catalog_has_integrity_metadata(self):
        for key, info in QQ_VERSIONS.items():
            if info.get('channel') != 'legacy':
                self.assertRegex(info['sha256'], r'^[0-9a-f]{64}$', key)
                self.assertGreater(info['size'], 0)
                self.assertTrue(info['url'].startswith('https://'))

    async def test_private_install_cache_and_uninstall(self):
        data = make_deb(QQ_VERSIONS[KEY]['version'])
        self.pin(data)
        self.package.write_bytes(data)
        with patch('subprocess.run', side_effect=AssertionError('unexpected system installer')):
            exe = await self.manager.install_qq(KEY, auto_download=False)
            assert exe is not None
            self.assertTrue(exe.is_relative_to(self.manager.install_dir))
            self.assertEqual(exe.read_bytes(), b'client')
            self.assertTrue(self.manager.get_install_status()['managed_install'])
            self.assertEqual(exe, await self.manager.install_qq(KEY))
            result = await self.manager.uninstall_qq(KEY)
        self.assertTrue(result['removed'])
        self.assertFalse(exe.exists())
        self.assertTrue(self.package.exists())
        await self.manager.cleanup_qq(KEY)
        self.assertFalse(self.package.exists())

    async def test_offline_tampering_and_incompatible_platform(self):
        self.pin(b'good')
        self.package.write_bytes(b'evil')
        with self.assertRaisesRegex(RuntimeError, 'SHA-256'):
            await self.manager.install_qq(KEY, auto_download=False)
        with self.assertRaises(ValueError):
            await self.manager.install_qq('windows_x64', auto_download=False)

    async def test_failed_upgrade_preserves_previous_build(self):
        data = make_deb('wrong')
        self.pin(data)
        self.package.write_bytes(data)
        previous = self.manager.install_dir / KEY / 'qq'
        previous.parent.mkdir()
        previous.write_bytes(b'previous')
        with self.assertRaisesRegex(RuntimeError, '构建号'):
            await self.manager.install_qq(KEY, auto_download=False)
        self.assertEqual(previous.read_bytes(), b'previous')

    def test_reject_unsafe_archive_entries(self):
        link = tarfile.TarInfo('opt/QQ/link')
        link.type = tarfile.SYMTYPE
        link.linkname = '/outside'
        for i, member in enumerate((link, tarfile.TarInfo('../outside'), tarfile.TarInfo('/outside'))):
            with self.subTest(member=member.name):
                self.package.write_bytes(make_deb('test', member))
                with self.assertRaises(RuntimeError):
                    extract_deb(self.package, self.manager.base_dir / str(i))

    async def test_resume_fallback_and_concurrent_requests(self):
        data = b'123456789'
        requests = []

        async def handler(request):
            requests.append((request.path, request.headers.get('Range')))
            if request.path == '/old':
                return web.Response(status=403)
            return web.Response(status=206, body=data[3:], headers={'Content-Range': 'bytes 3-8/9'})

        app = web.Application()
        app.router.add_get('/{name}', handler)
        async with TestServer(app) as server:
            self.pin(data, url=str(server.make_url('/old')), fallback_urls=[str(server.make_url('/new'))])
            self.package.write_bytes(b'xxxxxxxxx')
            self.package.with_suffix('.deb.part').write_bytes(data[:3])
            progress = []
            results = await asyncio.gather(
                self.manager.download_qq(KEY, lambda pos, total: progress.append((pos, total))),
                self.manager.download_qq(KEY),
            )
        self.assertEqual(results, [self.package, self.package])
        self.assertEqual(requests, [('/old', 'bytes=3-'), ('/new', 'bytes=3-')])
        self.assertEqual(progress[-1], (9, 9))
        self.assertEqual(self.package.read_bytes(), data)

    async def test_invalid_range_restarts_from_zero(self):
        requests = []

        async def handler(request):
            requests.append(request.headers.get('Range'))
            if len(requests) == 1:
                return web.Response(status=206, body=b'1234', headers={'Content-Range': 'bytes 0-3/4'})
            return web.Response(body=b'1234')

        app = web.Application()
        app.router.add_get('/file', handler)
        async with TestServer(app) as server:
            self.pin(b'1234', url=str(server.make_url('/file')), fallback_urls=[])
            self.package.with_suffix('.deb.part').write_bytes(b'12')
            await self.manager.download_qq(KEY)
        self.assertEqual(requests, ['bytes=2-', None])
        self.assertEqual(self.package.read_bytes(), b'1234')

    async def test_valid_capped_responses_do_not_exhaust_retry_limit(self):
        data = b'0123456789'

        async def handler(request):
            start = int(request.headers.get('Range', 'bytes=0-')[6:-1])
            return web.Response(status=206, body=data[start:start + 2],
                                headers={'Content-Range': f'bytes {start}-{start + 1}/10'})

        app = web.Application()
        app.router.add_get('/file', handler)
        async with TestServer(app) as server:
            self.pin(data, url=str(server.make_url('/file')), fallback_urls=[])
            await self.manager.download_qq(KEY)
        self.assertEqual(self.package.read_bytes(), data)
