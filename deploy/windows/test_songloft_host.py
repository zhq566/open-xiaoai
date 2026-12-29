"""Windows launch and supervision tests. Use only temporary scripts and simulated services."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from pydantic import ValidationError
import manage as m
import service
import songloft_host as host
from center import monitor, options, supervisor


class LocalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.script = self.root / 'start.bat'
        self.script.write_bytes(b'@exit /b 99\r\n')
        self.script.with_name(host.EXE).touch()
        self.url = 'http://127.0.0.1:58091'
        self.enterContext(patch.dict(os.environ, SONGLOFT_URL=self.url, SONGLOFT_TOKEN='', DEEPSEEK_API_KEY=''))
        self.cfg = json.loads((m.HERE / 'settings.example.json').read_text('utf8'))
        self.cfg.update(songloft_script=str(self.script), songloft_autostart=True, songloft_recover=True)
        self.enterContext(patch.multiple(m, HERE=self.root, RUN=self.root, DEPLOY=self.root))
        options.paths()[2].write_text(json.dumps(self.cfg), 'utf8')
        self.proc = Mock(pid=1234, info={'name': host.EXE})
        self.proc.exe.return_value = str(self.script.with_name(host.EXE))
        self.proc.create_time.return_value = 123.5
        self.launch = self.enterContext(patch.object(host, 'launch'))
        self.launch.return_value.poll.return_value = None
        self.enterContext(patch.object(host.time, 'sleep'))
        self.worker = supervisor.Supervisor()

    def ensure(self, **kwargs):
        return host.ensure(self.cfg, self.root, self.root, notify=Mock(), **kwargs)

    def run_worker(self, action):
        self.assertTrue(self.worker.lock.acquire(False))
        self.worker._run(action)
        self.assertFalse(self.worker.busy)

    def test_local_only(self):
        self.assertEqual(host.local_port('https://[::1]/music'), 443)
        for url in ('https://example.org', 'http://localhost:0', 'http://me@localhost', 'file:///abc'):
            with self.assertRaises(host.StartupError):
                host.local_port(url)
        for path in ('start.bat', str(self.root / 'other.bat'), '', 7):
            with self.assertRaises(host.StartupError):
                host.trusted_script(dict(songloft_script=path))
        self.script.with_name(host.EXE).unlink()
        with self.assertRaises(host.StartupError):
            self.ensure()
        self.launch.assert_not_called()

    def test_foreign_listener_even_if_another_interface_matches(self):
        sockets = [SimpleNamespace(status='LISTEN', laddr=SimpleNamespace(port=58091), pid=p) for p in (5, 1234)]
        with patch.object(host.psutil, 'net_connections', return_value=sockets), \
                patch.object(host.psutil, 'process_iter', return_value=[self.proc]):
            with self.assertRaises(host.StartupError):
                self.ensure()
            sockets.pop(0)
            self.assertEqual(host.inspect(self.script, 58091), (self.proc, True))
            self.proc.exe.return_value = str(self.root / 'other' / host.EXE)
            with self.assertRaises(host.StartupError):
                self.ensure()
        self.launch.assert_not_called()

    def test_wait_for_existing_listener_and_version(self):
        with patch.object(host, 'inspect', side_effect=[(self.proc, False), (self.proc, True), (self.proc, True)]), \
                patch.object(host, 'version_ready', side_effect=[False, True]):
            self.assertIs(self.ensure(), self.proc)
        self.launch.assert_not_called()

    def test_launch_once_or_wait_for_previous_shell(self):
        for waiting in (False, True):
            with patch.object(host, 'inspect', side_effect=[(None, False), (self.proc, True)]), \
                    patch.object(host, 'launching', return_value=waiting), patch.object(host, 'version_ready', return_value=True):
                self.ensure()
        self.launch.assert_called_once_with(self.script, self.root / 'songloft-launch.json')

    def test_no_launch_on_voice_recovery_or_disabled(self):
        with patch.object(host, 'inspect', return_value=(None, False)):
            with self.assertRaises(host.StartupError):
                self.ensure(allow_launch=False)
            self.cfg['songloft_autostart'] = False
            self.ensure()
        self.launch.assert_not_called()

    def test_script_failure_and_timeout(self):
        self.launch.return_value.poll.return_value = 1
        with patch.object(host, 'inspect', return_value=(None, False)):
            with self.assertRaisesRegex(host.StartupError, '异常退出'):
                self.ensure()
        with patch.object(host, 'inspect', return_value=(self.proc, True)), \
                patch.object(host, 'version_ready', return_value=False), \
                patch.object(host.time, 'monotonic', side_effect=[0, 0, 3]):
            with self.assertRaisesRegex(host.StartupError, '超时'):
                self.ensure(timeout=2)
        self.proc.terminate.assert_not_called()
        self.proc.kill.assert_not_called()

    def test_login_and_restart_order(self):
        sequence = []
        def ready(url):
            sequence.append('version')
            return True
        def run(action, *, prerequisite):
            self.assertFalse(prerequisite)
            sequence.append(action)
        with patch.object(host, 'inspect', return_value=(self.proc, True)), \
                patch.object(host, 'version_ready', side_effect=ready), patch.object(m, 'process', return_value=None), \
                patch.object(m, 'stop') as stop, patch.object(m, 'run_action', side_effect=run):
            for action in ('login', 'restart', 'bridge-start', 'songloft-start', 'stop'):
                self.run_worker(action)
                self.assertFalse(self.worker.failed)
            stop.assert_not_called()
        self.assertEqual(sequence, ['version', 'start', 'version', 'restart', 'version', 'bridge-start', 'version', 'stop'])
        self.launch.assert_not_called()

    def test_failed_preflight_preserves_running_services(self):
        with patch.object(host, 'ensure', side_effect=host.StartupError('曲库未就绪')), \
                patch.object(m, 'stop') as stop, patch.object(m, 'start') as start:
            for action in ('login', 'restart', 'bridge-restart'):
                self.run_worker(action)
                self.assertTrue(self.worker.failed)
                self.assertEqual(self.worker.message, '曲库未就绪')
            with self.assertRaises(host.StartupError):
                m.run_action('restart')
            stop.assert_not_called()
            start.assert_not_called()

    def test_independent_song_recovery(self):
        (m.RUN / 'manual-stop').touch()
        self.worker.submit = Mock()
        def tick():
            self.worker.due = 0
            self.worker.tick()
        with patch.object(host, 'inspect', return_value=(None, False)) as inspect, \
                patch.object(host, 'version_ready', return_value=True) as ready:
            tick()
            self.worker.submit.assert_not_called()
            inspect.return_value = (self.proc, True)
            tick()
            ready.return_value = False
            tick()
            self.worker.submit.assert_not_called()
            inspect.return_value = (None, False)
            for _ in range(5):
                tick()
            self.assertEqual(self.worker.submit.call_count, 3)
            self.worker.submit.assert_called_with('songloft-recover')
            inspect.return_value = (self.proc, True)
            ready.return_value = True
            tick()
            self.assertEqual(self.worker.song_attempts, 3)
            self.worker.song_since -= 301
            tick()
            self.assertEqual(self.worker.song_attempts, 0)
            with patch.object(m, 'settings', return_value=self.cfg | {'songloft_recover': False}):
                tick()
            inspect.return_value = (None, False)
            tick()
            self.assertEqual(self.worker.submit.call_count, 3)

    def test_process_metrics_separate_from_voice(self):
        self.proc.cpu_percent.return_value = 50
        self.proc.memory_info.return_value.rss = 100 * 1048576
        with patch.object(host, 'inspect', return_value=(self.proc, True)), \
                patch.object(host, 'version_ready', return_value=True):
            data = monitor.Monitor().snapshot()
        self.assertEqual(len(data['rows']), 3)
        self.assertTrue(data['song'])
        self.assertEqual(data['song_process']['mb'], 100)
        self.assertGreater(data['song_process']['seconds'], 0)
        self.proc.cmdline.assert_not_called()

    def test_readonly_path_and_legacy_save(self):
        body = dict(model=self.cfg['model'], url=self.url, songloft=True, netease_metadata=True,
                    netease_live_search=False)
        with self.assertRaises(ValidationError):
            options.Change(**body, songloft_script='other.bat')
        saved = options.save(options.Change(**body))
        self.assertTrue(saved['songloft_autostart'] and saved['songloft_recover'])
        saved = options.save(options.Change(**body, songloft_autostart=False))
        self.assertFalse(saved['songloft_recover'] or saved['pending'])
        self.assertEqual(saved['songloft_script'], str(self.script))
        self.run_worker('songloft-start')
        self.assertTrue(self.worker.failed)
        self.launch.assert_not_called()

    def test_bridge_fields_and_default_restoration(self):
        body = options.current(self.cfg).model_dump() | dict(url=self.url, keywords=['你好小七', '你好小七'],
               exit_words=['再见', 'BYE'], wake_threshold=.15, vad_threshold=.25, wake_timeout=31)
        saved = options.save(options.Change(**body))
        self.assertTrue(saved['pending'])
        config = {'wakeup': dict(options.WORD_DEFAULTS), 'vad': {}}
        service.apply_voice_settings(config, m.settings())
        self.assertEqual(config['wakeup']['keyword_thresholds'], {'你好小七': .15})
        self.assertEqual(config['wakeup']['exit_words'], ['再见', 'bye'])
        self.assertEqual(config['wakeup']['timeout'], 31)
        self.assertEqual(config['vad']['threshold'], .25)
        config = {'wakeup': dict(options.WORD_DEFAULTS), 'vad': {}}
        service.apply_voice_settings(config, dict(keywords=[], exit_words=[], wake_threshold=None))
        self.assertEqual(config['wakeup'], options.WORD_DEFAULTS)
        for change in (dict(wake_threshold=0), dict(exit_words=['#bad'])):
            with self.assertRaises(ValidationError):
                options.Change(**(body | change))


@unittest.skipUnless(os.name == 'nt', 'Windows cmd.exe')
class ShellTests(unittest.TestCase):
    def test_real_sandbox_shell_working_directory_and_record(self):
        with tempfile.TemporaryDirectory(prefix='mock song ') as folder:
            root = Path(folder)
            script = root / 'start.bat'
            script.write_bytes(b'@echo off\r\nif defined SONGLOFT_TOKEN exit /b 2\r\necho yes>test.flag\r\n')
            record = root / 'launch.json'
            with patch.dict(os.environ, SONGLOFT_TOKEN='fake'):
                with host.launch(script, record) as child:
                    self.assertEqual(child.wait(timeout=5), 0)
            self.assertTrue((root / 'test.flag').exists())
            self.assertFalse(host.launching(record))


if __name__ == '__main__':
    unittest.main()
