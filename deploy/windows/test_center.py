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

    def test_music_options_validate_and_clear(self):
        self.assertEqual(self.body['title_corrections']['怕伤女孩'], '帕莎女孩')
        self.assertFalse(self.body['music_model_help'])
        for changes in (dict(music_attenuation=-1), dict(music_attenuation=25),
                        dict(title_corrections={'云朵': '晴空', '晴空': '远方'}),
                        dict(title_corrections={'密码': '123456'}), dict(title_corrections={'云朵': 'http://test'})):
            with self.assertRaises(ValidationError):
                options.Change(**(self.body | changes))
        saved = options.save(options.Change(**(self.body | dict(title_corrections={}, music_attenuation=12))))
        self.assertTrue(saved['pending'])
        self.assertEqual(saved['title_corrections'], {})
        self.assertEqual(saved['music_attenuation'], 12)

    def test_speaker_cast_is_opt_in_and_scoped(self):
        self.assertFalse(self.body['netease_speaker_cast'])
        body = self.body | dict(songloft=True, netease_live_search=True, netease_speaker_cast=True)
        self.assertTrue(options.save(options.Change(**body))['netease_speaker_cast'])
        for disabled in (dict(songloft=False), dict(netease_live_search=False), dict(voice_mode='official')):
            self.assertFalse(options.save(options.Change(**(body | disabled)))['netease_speaker_cast'])
        with self.assertRaises(options.Problem):
            options.save(options.Change(**(body | dict(url='https://other.example.org', token='new'))))

    def test_speaker_check_reads_only_saved_devices(self):
        speaker = dict(type='speaker', available=True, name='private-name')
        with patch.object(options, 'request', return_value={'devices': [speaker]}) as get:
            self.assertNotIn('private', options.check('speaker'))
            get.assert_called_once_with(self.body['url'] + '/api/v1/media-players', 'sample-library')
            for rows in ([], [None], [speaker, speaker], [dict(speaker, available=False)], [dict(speaker, type='group')]):
                get.return_value = {'devices': rows}
                with self.assertRaises(options.Problem):
                    options.check('speaker')

    def test_stop_only_calls_fixed_music_control_and_hides_queue(self):
        with (patch.object(m, 'process', return_value=Mock()), patch.object(m, 'owns_ports', return_value=True),
              patch.object(monitor.requests, 'Session') as session):
            post = session.return_value.__enter__.return_value.post
            post.return_value.status_code = 200
            post.return_value.json.return_value = {'handled': True, 'status': {'track': 'private'}}
            self.assertNotIn('private', str(monitor.stop_music()))
            post.assert_called_once_with(m.MUSIC + '/music/control', json={'action': 'stop'},
                                         timeout=(1, 8), allow_redirects=False)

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

    def test_wake_defaults_are_editable_but_not_empty(self):
        self.assertEqual(options.public()['keywords'], options.WORD_DEFAULTS['keywords'])
        for words in ([], ['   '], ['好'], ['你好小七'] * 17):
            with self.assertRaises(ValidationError):
                options.Change(**(self.body | dict(keywords=words)))
        last = options.WORD_DEFAULTS['keywords'][:1]
        options.save(options.Change(**(self.body | dict(keywords=last))))
        self.assertEqual(options.public()['keywords'], last)
        self.assertEqual(m.settings()['keywords'], last)
        self.assertTrue(options.public()['pending'])

    def test_compatible_endpoint_key_is_bound_and_separate(self):
        base = 'https://proxy.example.org/llm/v1'
        body = self.body | dict(model_provider='openai_compatible', model_base_url=base + '/', model='org/model:7b')
        with self.assertRaises(options.Problem):
            options.save(options.Change(**body))
        saved = options.save(options.Change(**body, key='test-custom-only'))
        self.assertTrue(saved['has_key'] and saved['pending'])
        self.assertEqual(saved['model_base_url'], base)
        self.assertNotIn('test-custom-only', str(saved))
        self.assertNotIn('test-custom-only', options.paths()[2].read_text('utf8'))
        options.save(options.Change(**body))
        with patch.object(options, 'request', return_value={'data': [{'id': body['model']}]}) as request:
            self.assertIn('包含', options.check('model'))
            request.assert_called_once_with(base + '/models', 'test-custom-only', timeout=8)
        with self.assertRaises(options.Problem):
            options.save(options.Change(**(body | dict(model_base_url=base + '/other'))))
        with patch.dict(os.environ, OPENAI_API_KEY='system-key'):
            self.assertFalse(m.model_key(m.settings() | dict(model_base_url=base + '/other')))
        options.save(options.Change(**self.body))
        self.assertEqual(options.values()[2], 'sample-model')

    def test_compatible_local_keyless_and_invalid_address(self):
        body = self.body | dict(model_provider='openai_compatible', model='local:7b')
        for base in ('', 'http://other.example.com/v1', 'http://localhost:0', 'https://me:key@host/v1',
                     'https://host/v1/chat/completions', 'https://host/v1?key=secret', 'https://host/v1#frag'):
            with self.assertRaises(ValidationError):
                options.Change(**(body | dict(model_base_url=base)))
        saved = options.save(options.Change(**(body | dict(model_base_url='http://localhost:11434/v1'))))
        self.assertFalse(saved['has_key'])
        with patch.object(options, 'request', return_value={'data': []}) as request:
            self.assertIn('未找到', options.check('model'))
            request.assert_called_once_with('http://localhost:11434/v1/models', '', timeout=8)

    def test_check_unsaved_model_only_uses_form_without_writing(self):
        before = {p: p.read_bytes() for p in options.paths() if p.exists()}
        base = 'https://models.example.org/v1'
        form = options.ModelCheck(model_provider='openai_compatible', model_base_url=base + '/',
                                  model='org/test:7b', key=' draft-only ')
        with patch.object(options, 'request', return_value={'data': [{'id': form.model}]}) as get:
            result = options.check_model(form)
            get.assert_called_once_with(base + '/models', 'draft-only', timeout=8)
        self.assertIn('尚未保存', result)
        self.assertIn('包含', result)
        self.assertNotIn('draft-only', result + repr(form))
        self.assertEqual(before, {p: p.read_bytes() for p in options.paths() if p.exists()})
        self.assertFalse((m.RUN / 'pending-restart').exists())

    def test_model_check_reuses_only_active_provider_and_exact_base(self):
        base = 'https://models.example.org/v1'
        fields = dict(model_provider='openai_compatible', model_base_url=base, model='test')
        options.save(options.Change(**(self.body | fields), key='bound-only'))
        with patch.object(options, 'request', return_value={'data': []}) as get:
            result = options.check_model(options.ModelCheck(**(fields | dict(model_base_url=base + '/'))))
            self.assertIn('已保存', result)
            self.assertIn('未找到', result)
            get.assert_called_once_with(base + '/models', 'bound-only', timeout=8)
            get.reset_mock()
            for other in (dict(model_base_url=base + '/other'), dict(model_provider='deepseek')):
                with self.assertRaisesRegex(options.Problem, '请填写'):
                    options.check_model(options.ModelCheck(**(fields | other)))
            get.assert_not_called()
            options.check_model(options.ModelCheck(**(fields | dict(model_base_url='http://localhost:11434/v1'))))
            get.assert_called_once_with('http://localhost:11434/v1/models', '', timeout=8)
            get.reset_mock()
            options.check_model(options.ModelCheck(model_provider='deepseek', model_base_url=base,
                                                   model='test', key='explicit-only'))
            get.assert_called_once_with('https://api.deepseek.com/models', 'explicit-only', timeout=8)
        options.save(options.Change(**self.body))
        with patch.object(options, 'request') as get, self.assertRaises(options.Problem):
            options.check_model(options.ModelCheck(**fields))
        get.assert_not_called()

    def test_model_check_invalid_input_never_contacts_service(self):
        fields = dict(model_provider='openai_compatible', model_base_url='https://models.example.org/v1', model='test')
        with patch.object(options, 'request') as get:
            for other in (dict(model_base_url='http://models.example.org'), dict(model=''), dict(token='other'),
                          dict(voice_token='other'), dict(model_base_url='https://models.example.org/models')):
                with self.assertRaises(ValidationError):
                    options.check_model(options.ModelCheck(**(fields | other)))
            for key in ('', 'invalid key', 'x' * 4097):
                with self.assertRaises(options.Problem):
                    options.check_model(options.ModelCheck(**fields, key=key))
            get.assert_not_called()

    def test_model_check_safe_http_errors(self):
        form = options.ModelCheck(model_provider='deepseek', model='test', key='draft-only')
        with patch.object(options.requests, 'Session') as factory:
            session = factory.return_value.__enter__.return_value
            response = session.get.return_value.__enter__.return_value
            for status, message in ((401, '认证失败'), (403, '认证失败'), (404, '/models'), (405, '/models'),
                                    (302, 'HTTP 302'), (500, 'HTTP 500'), (200, '未收到兼容')):
                response.status_code = status
                response.json.return_value = {'error': 'draft-only'}
                with self.assertRaisesRegex(options.Problem, message) as raised:
                    options.check_model(form)
                self.assertNotIn('draft-only', str(raised.exception))
                self.assertFalse(session.trust_env)
                self.assertFalse(session.get.call_args.kwargs['allow_redirects'])
            session.get.side_effect = options.requests.Timeout('draft-only')
            with self.assertRaisesRegex(options.Problem, '无法连接') as raised:
                options.check_model(form)
            self.assertNotIn('draft-only', str(raised.exception))

    def test_interactive_script_selection(self):
        from center import script_picker as picker
        import songloft_host as host
        script = m.RUN.resolve() / 'start.bat'
        script.touch()
        script.with_name(host.EXE).touch()
        with patch.object(picker, '_choice', None), patch.object(picker, '_browse', return_value=str(script)) as browse:
            with self.assertRaises(options.Problem):
                options.save(options.Change(**self.body, script_choice='not-issued'))
            if sys.platform != 'win32':
                self.skipTest('Windows script paths')
            choice = picker.pick()
            self.assertFalse(m.settings()['songloft_script'])
            change = options.Change(**self.body, script_choice=choice['script_choice'])
            saved = options.save(change)
            self.assertEqual(Path(saved['songloft_script']), script)
            self.assertFalse(saved['pending'])
            self.assertNotIn('script_choice', m.settings())
            browse.return_value = None
            self.assertTrue(picker.pick()['cancelled'])
            self.assertEqual(Path(m.settings()['songloft_script']), script)
            with patch.object(picker.time, 'monotonic', return_value=picker._choice[1] + 1):
                with self.assertRaises(options.Problem):
                    options.save(change)
            script.write_bytes(b'changed')
            with self.assertRaises(options.Problem):
                options.save(change)

    def test_voice_mode_token_and_device_isolation(self):
        import voice_route as route
        ws = 'wss://example.org/xiaozhi/v1/'
        body = self.body | dict(voice_mode='custom', voice_ws=ws, voice_ota='https://example.org/ota/')
        result = options.save(options.Change(**body, voice_token='test-voice-only', key='test-model-only'))
        self.assertTrue(result['pending'] and result['has_voice_token'])
        self.assertNotIn('test-voice-only', str(result))
        self.assertNotIn('test-voice-only', options.paths()[2].read_text('utf8'))
        self.assertEqual(m.model_key(m.settings()), 'test-model-only')
        custom = route.network(m.settings(), m.HERE, m.RUN)
        self.assertEqual(custom['WEBSOCKET_ACCESS_TOKEN'], 'test-voice-only')
        self.assertEqual(custom['WEBSOCKET_URL'], ws)
        self.assertEqual(custom['DEVICE_ID'], route.device_id(m.settings(), m.RUN))
        options.save(options.Change(**(self.body | dict(voice_mode='official', voice_ws=ws))))
        official = route.network(m.settings(), m.HERE, m.RUN)
        self.assertEqual(official['WEBSOCKET_URL'], route.OFFICIAL)
        self.assertEqual(official['OTA_URL'], route.OFFICIAL_OTA)
        self.assertFalse(official['WEBSOCKET_ACCESS_TOKEN'])
        options.save(options.Change(**self.body))
        local = route.network(m.settings(), m.HERE, m.RUN)
        self.assertFalse(local['WEBSOCKET_ACCESS_TOKEN'] or local['OTA_URL'])
        self.assertEqual(len({x['DEVICE_ID'] for x in (local, custom, official)}), 3)
        options.save(options.Change(**body))
        self.assertEqual(route.credential(m.settings(), m.HERE), 'test-voice-only')
        body['voice_ws'] = 'ws://192.168.0.2:8000/xiaozhi/v1/'
        self.assertFalse(options.save(options.Change(**body))['has_voice_token'])
        self.assertFalse(route.credential(m.settings(), m.HERE))
        self.assertNotEqual(custom['DEVICE_ID'], route.device_id(m.settings(), m.RUN))
        options.save(options.Change(**body, voice_token='replace-me'))
        self.assertFalse(options.save(options.Change(**body, clear_voice_token=True))['has_voice_token'])

    def test_voice_input_validation(self):
        body = self.body | dict(voice_mode='custom', voice_ws='wss://example.org/v1/')
        for ws in ('', 'ws://public.example.org/v1/', 'ws://8.8.8.8/', 'wss://user:key@host/',
                   'wss://example.org/?key=test', 'https://example.org/v1', 'file:///x'):
            with self.assertRaises(ValidationError):
                options.Change(**(body | dict(voice_ws=ws)))
        for fields in (dict(voice_mode='unknown'), dict(voice_device='bad'), dict(voice_ota='ws://host')):
            with self.assertRaises(ValidationError):
                options.Change(**(body | fields))
        with self.assertRaises(options.Problem):
            options.save(options.Change(**self.body, voice_token='must-not-leak'))

    def test_external_voice_lifecycle(self):
        cfg = self.cfg | dict(voice_mode='official', auto_recover=True)
        worker = supervisor.Supervisor()
        worker.submit = Mock()
        with patch.object(m, 'settings', return_value=cfg), patch.object(m, 'process', return_value=None) as process, \
                patch.object(m, 'run_action') as run, patch.object(m, 'stop') as stop:
            worker.lock.acquire()
            worker._run('login')
            run.assert_called_once_with('start', prerequisite=False)
            stop.assert_not_called()
            rows = monitor.Monitor().snapshot()['rows']
            self.assertEqual([r['state'] for r in rows], ['unused', 'unused', 'stopped'])
            self.assertEqual([r['name'] for r in rows if r['required']], ['bridge'])
            process.side_effect = lambda n: True if n == 'bridge' else None
            worker.due = 0
            worker.tick()
            worker.submit.assert_not_called()
            process.side_effect = None
            worker.due = 0
            worker.tick()
            worker.submit.assert_called_once_with('recover')
            (m.RUN / 'pending-restart').touch()
            worker.due = 0
            worker.tick()
            worker.submit.assert_called_once()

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
