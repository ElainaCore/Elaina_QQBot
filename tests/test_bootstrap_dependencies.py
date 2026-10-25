"""启动器默认仅安装框架依赖，扩展依赖必须显式选择。"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BootstrapDependencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fixture = Path(self.temp.name)
        for path in ('requirements.txt', 'plugins/demo/requirements.txt', 'modules/demo/requirements.txt'):
            target = self.fixture / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('Pillow\n' if path != 'requirements.txt' else 'aiohttp\n')

    @unittest.skipUnless(shutil.which('powershell') or shutil.which('pwsh'), 'PowerShell unavailable')
    def test_windows_defaults_and_explicit_extension_install(self):
        source = (ROOT / 'start.bat').read_text(encoding='utf-8')
        function = source[source.index('function Get-RequirementFiles {'):source.index('function Get-RequirementsFingerprint {')]
        script = self.fixture / 'check.ps1'
        script.write_text("$RootDir = $env:DEPENDENCY_FIXTURE\n" + function + '\nGet-RequirementFiles | ForEach-Object { $_.FullName }\n', encoding='utf-8-sig')
        for enabled, count in [('0', 1), ('1', 3)]:
            result = subprocess.run([shutil.which('powershell') or shutil.which('pwsh'), '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script)],
                                    env={**os.environ, 'DEPENDENCY_FIXTURE': str(self.fixture), 'ELAINAQQ_INSTALL_EXTENSION_DEPS': enabled},
                                    capture_output=True, text=True, check=True)
            self.assertEqual(len(result.stdout.strip().splitlines()), count)

    @unittest.skipUnless(shutil.which('bash'), 'Bash unavailable')
    def test_linux_defaults_and_explicit_extension_install(self):
        source = (ROOT / 'start.sh').read_text(encoding='utf-8')
        function = source[source.index('collect_requirement_files() {'):source.index('requirements_fingerprint() {')]
        command = 'ROOT_DIR="$DEPENDENCY_FIXTURE"\n' + function + '\ncollect_requirement_files\nprintf "%s\\n" "${REQ_FILES[@]}"\n'
        for enabled, count in [('0', 1), ('1', 3)]:
            result = subprocess.run(['bash', '-c', command],
                                    env={**os.environ, 'DEPENDENCY_FIXTURE': str(self.fixture), 'ELAINAQQ_INSTALL_EXTENSION_DEPS': enabled},
                                    capture_output=True, text=True, check=True)
            self.assertEqual(len(result.stdout.strip().splitlines()), count)


if __name__ == '__main__':
    unittest.main()
