"""Exercise the remote shell steps in a temporary local directory, never on a speaker."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import echo_reference as echo


SH = shutil.which('sh')
if not SH and shutil.which('git'):
    shell = Path(shutil.which('git')).resolve().parents[1] / 'usr/bin/sh.exe'
    if shell.is_file():
        SH = str(shell)


@unittest.skipUnless(SH, 'requires a local POSIX shell')
class UpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.client = self.root / 'client'
        self.backup = self.root / 'client.before-echo'
        self.old = b'old test binary'
        self.new = b'new test binary\x00\xff\r\n'
        self.client.write_bytes(self.old)
        self.client.chmod(0o755)
        (self.root / 'server.txt').write_text('test')
        (self.root / 'init.sh').write_text('test')

    def remote(self, script, data=b'', model='OH2P'):
        # Fail closed if the production path changes. No SSH or network access.
        self.assertIn('cd /data/open-xiaoai', script)
        script = script.replace('cd /data/open-xiaoai', 'cd .').replace('/data/init.sh', './init.sh')
        if os.name == 'nt':
            # Git Bash doesn't see Unix execute bits on Windows test files.
            script = script.replace('[ -x client ]', '[ -r client ]')
            script = 'PATH=/usr/bin:$PATH\n' + script
        script = script.replace(echo.OLD, hashlib.sha256(self.old).hexdigest())
        script = script.replace(echo.NEW, hashlib.sha256(self.new).hexdigest())
        stub = 'micocfg_model() { echo ' + model + '; }; pidof() { return 1; }; sync() { :; };\n'
        return subprocess.run([SH, '-c', stub + script], cwd=self.root, input=data, capture_output=True)

    def test_install_and_rollback(self):
        self.assertIn(b'installed=', self.remote(echo.CHECK).stdout)
        result = self.remote(echo.INSTALL, self.new)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.client.read_bytes(), self.new)
        self.assertEqual(self.backup.read_bytes(), self.old)
        result = self.remote(echo.RESTORE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.client.read_bytes(), self.old)

    def test_refuse_wrong_device_partial_upload_or_unknown_backup(self):
        self.assertEqual(self.remote(echo.INSTALL, self.new, 'LX06').returncode, 2)
        self.assertEqual(self.remote(echo.INSTALL, self.new[:3]).returncode, 6)
        self.assertFalse(self.backup.exists())
        self.backup.write_bytes(b'unrelated')
        self.assertEqual(self.remote(echo.INSTALL, self.new).returncode, 7)
        self.assertEqual(self.backup.read_bytes(), b'unrelated')
        self.assertEqual(self.client.read_bytes(), self.old)
        self.assertFalse(list(self.root.glob('client.new.*')))

    def test_unknown_client_is_not_replaced(self):
        self.client.write_bytes(b'custom version')
        self.assertEqual(self.remote(echo.INSTALL, self.new).returncode, 5)
        self.assertEqual(self.client.read_bytes(), b'custom version')

    def test_observation_needs_no_ssh(self):
        with patch.object(echo, 'latest', return_value=(None, None)), patch('builtins.input', return_value=''), \
                patch.object(echo, 'ssh') as ssh:
            echo.main()
        ssh.assert_not_called()
