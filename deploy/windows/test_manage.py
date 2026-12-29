"""Offline tests for the native launcher. No host process is started or stopped."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

import manage as m


class ManagerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cfg = json.loads((m.HERE / 'settings.example.json').read_text(encoding='utf-8'))
        self.cfg['hermes_exe'] = 'hermes.exe'
        self.enterContext(patch.multiple(m, HERE=root, RUN=root, PROFILE=root / 'hermes'))
        self.enterContext(patch.dict(m.os.environ, DEEPSEEK_API_KEY='test-model-secret',
                                     SONGLOFT_TOKEN='test-library-secret', API_SERVER_KEY='old-secret'))

    def test_generated_config_and_secrets(self):
        m.configure(self.cfg)
        profile = yaml.safe_load((m.PROFILE / 'config.yaml').read_text('utf-8'))
        gateway = yaml.safe_load((m.RUN / 'gateway.yaml').read_text('utf-8'))
        llm = gateway['LLM']['HermesAgentLLM']
        self.assertNotIn('api_key', llm)
        self.assertNotIn('voice_devices', gateway)
        self.assertEqual(llm['music_url'], m.MUSIC)
        self.assertEqual(list(profile['mcp_servers']), ['xiaoqi_music'])
        self.assertIn('xiaoqi_music', profile['platform_toolsets']['api_server'])
        server = profile['mcp_servers']['xiaoqi_music']
        self.assertEqual(server['env'], {'MUSIC_URL': m.MUSIC})
        self.assertEqual(Path(server['command']), m.RUN / 'gateway/Scripts/python.exe')
        self.assertTrue(Path(server['cwd'], 'xiaoqi_music', 'server.py').is_file())
        for name in m.PORTS:
            argv, env = m.command(name, self.cfg, 'test-api-secret')
            self.assertNotIn('secret', ' '.join(argv))
            self.assertEqual(env.get('API_SERVER_KEY'), 'test-api-secret' if name == 'hermes' else None)
            self.assertEqual(env.get('XIAOQI_HERMES_API_KEY'), 'test-api-secret' if name == 'gateway' else None)
            self.assertEqual('SONGLOFT_TOKEN' in env, name == 'bridge')
            self.assertEqual('DEEPSEEK_API_KEY' in env, name == 'hermes')
        for path in m.RUN.rglob('*'):
            if path.is_file():
                self.assertNotIn('secret', path.read_text('utf-8'))

    def test_music_off(self):
        self.cfg['songloft'] = False
        m.configure(self.cfg)
        self.assertEqual(m.required_ports('bridge', self.cfg), (4399,))
        config = yaml.safe_load((m.PROFILE / 'config.yaml').read_text('utf-8'))
        self.assertFalse(config['mcp_servers'])
        self.assertIn('no_mcp', config['platform_toolsets']['api_server'])
        self.assertNotIn(m.MUSIC, (m.RUN / 'gateway.yaml').read_text('utf-8'))

    def test_reused_pid_or_changed_arguments_do_not_match(self):
        argv = ['hermes.exe', 'gateway', 'run']
        (m.RUN / 'hermes.pid').write_text(json.dumps([42, 100, argv[0], argv]))
        with patch.object(m.psutil, 'Process') as factory:
            proc = factory.return_value
            proc.exe.return_value = argv[0]
            proc.cmdline.return_value = argv
            proc.create_time.return_value = 101
            self.assertIsNone(m.process('hermes'))
            proc.create_time.return_value = 100
            self.assertIs(m.process('hermes'), proc)
            proc.cmdline.return_value = ['hermes.exe', 'other']
            m.stop(['hermes'])
            proc.terminate.assert_not_called()
            proc.children.assert_not_called()

    def test_stop_targets_only_this_profile_and_tree(self):
        m.PROFILE.mkdir()
        proc = Mock(pid=42)
        marker = m.PROFILE / '.gateway-planned-stop.json'
        for pid, home in [(50, m.PROFILE), (42, m.RUN), (42, m.PROFILE)]:
            record = dict(pid=pid, hermes_home=str(home), start_time=123)
            (m.PROFILE / 'gateway.pid').write_text(json.dumps(record))
            self.assertEqual(m.request_hermes_stop([proc]), pid == 42 and home == m.PROFILE)
        self.assertEqual(json.loads(marker.read_text())['target_pid'], 42)
        self.assertEqual(json.loads(marker.read_text())['target_start_time'], 123)

    def test_auth_requires_denial_then_correct_alias(self):
        with patch.object(m, 'HTTPConnection') as connection:
            response = Mock(status=200)
            response.read.return_value = b'{"data":[{"id":"xiaoqi-home"}]}'
            enter = connection.return_value.getresponse.return_value.__enter__
            enter.side_effect = [Mock(status=401), response, response]
            m.verify_hermes('temporary')
            calls = connection.return_value.request.call_args_list
            self.assertFalse(calls[0].kwargs['headers'])
            self.assertEqual(calls[1].kwargs['headers']['Authorization'], 'Bearer temporary')
            with self.assertRaises(RuntimeError):
                m.verify_hermes('temporary')


if __name__ == '__main__':
    unittest.main()
