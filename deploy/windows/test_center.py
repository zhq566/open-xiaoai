"""Local-only center tests. No live service, real startup directory or private config writes."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml
from pydantic import ValidationError
import manage as m
from center import monitor, options, supervisor


class CenterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        shutil.copy(m.HERE / 'settings.example.json', root)
        self.enterContext(patch.multiple(m, RUN=root, HERE=root, DEPLOY=root, PROFILE=root / 'profile'))
        self.enterContext(patch.dict(os.environ, DEEPSEEK_API_KEY='', SONGLOFT_URL='', SONGLOFT_TOKEN=''))
        ai, song, _ = options.paths()
        song.parent.mkdir()
        song.write_text('EXTRA=keep\nSONGLOFT_URL=http://localhost:58091\nSONGLOFT_TOKEN=sample-library\n')
        ai.write_text('DEEPSEEK_API_KEY=sample-model\n')
        self.cfg = m.settings()
        self.body = dict(**options.current(self.cfg).model_dump(), url='http://localhost:58091')

    def test_blank_credentials_preserve_values_and_hidden_settings(self):
        self.cfg['hermes_exe'] = 'preserved.exe'
        options.paths()[2].write_text(json.dumps(self.cfg))
        result = options.save(options.Change(**self.body, key='', token=''))
        self.assertNotIn('sample-', str(result))
        self.assertFalse(result['pending'])
        self.assertEqual(options.values()[1:], ('sample-library', 'sample-model'))
        self.assertEqual(m.settings()['hermes_exe'], 'preserved.exe')

    def test_rotate_and_preserve_other_entries(self):
        self.body.update(url='https://example.org/sub', token='new-library', key='new-model',
                         netease_live_search=True, netease_metadata=False, keywords=[' HI  SIRI ', '你好小七'])
        result = options.save(options.Change(**self.body))
        self.assertTrue(result['pending'] and result['netease_metadata'])
        self.assertIn('EXTRA=keep', options.paths()[1].read_text())
        self.assertEqual(result['keywords'], ['hi siri', '你好小七'])
        self.assertNotIn('new-library', str(result))
        self.assertEqual(options.values()[1:], ('new-library', 'new-model'))

    def test_url_change_cannot_reuse_existing_token(self):
        for value in ('http://localhost:9999', 'http://user@example.org', 'file:///x', 'http://localhost/?a=1'):
            self.body.update(url=value)
            with self.assertRaises(options.Problem):
                options.save(options.Change(**self.body))
        self.assertEqual(options.values()[0], 'http://localhost:58091')

    def test_invalid_options(self):
        for update in (dict(hermes_exe='other'), dict(speaker_lan=True), dict(vad_threshold=3),
                       dict(keywords=['x\n#1']), dict(model='a/b'), dict(asr_threads=0), dict(output='invalid')):
            with self.assertRaises(ValidationError):
                options.Change(**(self.body | update))

    def test_write_failure_rolls_back(self):
        before = [path.read_bytes() for path in options.paths()]
        original = Path.replace
        def fail(path, dest):
            if dest == options.paths()[0]:
                raise OSError('simulated')
            return original(path, dest)
        with patch.object(Path, 'replace', fail), self.assertRaises(OSError):
            options.save(options.Change(**(self.body | dict(token='replace', key='replace', model='test'))))
        self.assertEqual(before, [path.read_bytes() for path in options.paths()])

    def test_diagnostics_only_show_event_types(self):
        (m.RUN / 'bridge.log').write_text('11:01:03 ERROR secret\n歌曲 secret\nready token=secret', encoding='utf8')
        events = monitor.diagnostics('bridge')
        self.assertEqual(len(events), 2)
        self.assertNotIn('secret', str(events))

    def test_recovery_is_bounded_and_respects_manual_stop(self):
        worker = supervisor.Supervisor()
        worker.submit = Mock()
        with patch.object(m, 'settings', return_value={'auto_recover': True}), patch.object(m, 'process') as process:
            process.return_value = True
            worker.tick()
            self.assertTrue(worker.armed)
            process.return_value = None
            for _ in range(5):
                worker.due = 0
                worker.tick()
            self.assertEqual(worker.submit.call_count, 3)
            m.run_action('stop')
            worker.due = 0
            worker.tick()
            self.assertFalse(worker.armed)
            self.assertEqual(worker.submit.call_count, 3)

    def test_shortcut_in_sandbox(self):
        if sys.platform != 'win32':
            self.skipTest('Windows shortcut')
        with patch.object(supervisor, 'shortcut', return_value=m.RUN / 'test.lnk'):
            self.assertTrue(supervisor.startup(True))
            self.assertFalse(supervisor.startup(False))

    def test_port_conflict_before_start(self):
        with patch.object(m.socket, 'socket') as socket, patch.object(m.subprocess, 'Popen') as launch:
            socket.return_value.__enter__.return_value.bind.side_effect = OSError
            with self.assertRaisesRegex(RuntimeError, '8642'):
                m.start(self.cfg)
            launch.assert_not_called()

    def test_bridge_requires_dependencies(self):
        with self.assertRaisesRegex(RuntimeError, 'voice services'):
            m.run_action('bridge-start')

    def test_voice_settings(self):
        with patch.object(m, 'DEPLOY', Path(__file__).resolve().parent.parent):
            m.configure(self.cfg | {'output': 'edge', 'asr_threads': 4})
        data = yaml.safe_load((m.RUN / 'gateway.yaml').read_text('utf8'))
        self.assertEqual(data['ASR']['SherpaASR']['num_threads'], 4)
        self.assertEqual(data['selected_module']['TTS'], 'EdgeStreamTTS')


if __name__ == '__main__':
    unittest.main()
