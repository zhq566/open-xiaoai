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

    def test_music_spelling_opt_in_and_missing_model_flag(self):
        env = lambda name: m.command(name, self.cfg, 'session-only')[1]
        self.assertNotIn('XIAOAI_SPELL_KEY', env('bridge'))
        self.cfg.update(music_model_help=True)
        self.assertEqual(env('bridge')['XIAOAI_SPELL_KEY'], 'test-model-secret')
        self.assertNotIn('XIAOAI_SPELL_KEY', env('gateway'))
        self.assertEqual(env('gateway')['XIAOAI_MODEL_MISSING'], '0')
        with patch.object(m, 'model_key', return_value=''):
            self.assertEqual(env('gateway')['XIAOAI_MODEL_MISSING'], '1')
            self.assertNotIn('XIAOAI_SPELL_KEY', env('bridge'))
        self.cfg.update(voice_mode='official')
        self.assertNotIn('XIAOAI_SPELL_KEY', env('bridge'))

    def test_openai_compatible_profile_and_isolated_key(self):
        url = 'https://proxy.example.org/v1'
        self.cfg.update(model_provider='openai_compatible', model_base_url=url, model='org/example:latest')
        (m.HERE / '.env').write_text(f'XIAOAI_OPENAI_BASE_URL={url}\nXIAOAI_OPENAI_API_KEY=test-compatible\n')
        with patch.dict(m.os.environ, OPENAI_API_KEY='unrelated-key', OPENAI_BASE_URL='https://other.example.org'):
            m.configure(self.cfg)
            profile = (m.PROFILE / 'config.yaml').read_text('utf8')
            self.assertNotIn('test-compatible', profile)
            self.assertEqual(yaml.safe_load(profile)['model'], dict(provider='custom', base_url=url,
                             api_mode='chat_completions', default=self.cfg['model']))
            for name in m.PORTS:
                argv, env = m.command(name, self.cfg, 'voice-only')
                self.assertNotIn('test-compatible', str(argv))
                self.assertNotIn('DEEPSEEK_API_KEY', env)
                self.assertEqual(env.get('OPENAI_API_KEY'), 'test-compatible' if name == 'hermes' else None)
                self.assertEqual(env.get('OPENAI_BASE_URL'), url if name == 'hermes' else None)

    def test_external_start_skips_local_stack_and_uses_server_audio(self):
        for mode in ('official', 'custom'):
            cfg = self.cfg | dict(voice_mode=mode, voice_ws='ws://127.0.0.1:9000/xiaozhi/v1/')
            self.assertEqual(m.services(cfg), ('bridge',))
            self.assertEqual(m.command('bridge', cfg, 'unused')[1]['XIAOZHI_TTS_OUTPUT_MODE'], 'sherpa')
            with patch.object(m, 'process', return_value=None), patch.object(m.socket, 'socket'), \
                    patch.object(m.subprocess, 'Popen') as launch, patch.object(m.psutil, 'Process') as proc, \
                    patch.object(m, 'owns_ports', return_value=True), patch.object(m, 'ready', return_value=True):
                launch.return_value.pid = 404
                launch.return_value.poll.return_value = None
                proc.return_value.create_time.return_value = 1
                proc.return_value.exe.return_value = 'python.exe'
                proc.return_value.cmdline.return_value = ['bridge']
                m.start(cfg)
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[0][-1], 'bridge')
                self.assertFalse(m.PROFILE.exists())
                self.assertFalse((m.RUN / 'gateway.yaml').exists())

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
