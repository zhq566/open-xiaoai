"""No real speech, log files, secrets or running processes are used."""
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import manage as m
from center import diagnostics as d, monitor
from service import TimedOutput


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(m, 'RUN', Path(root)))
        self.proc = Mock()
        self.proc.create_time.return_value = time.time() - 60
        self.enterContext(patch.object(m, 'process', return_value=self.proc))
        self.enterContext(patch('speaker_network.current', return_value=dict(host='192.168.1.10', live={'peer': '192.168.1.11'})))
        self.path = m.RUN / 'bridge.log'
        self.path.write_bytes('💬 我说：历史内容\n'.encode())
        self.view = d.LiveView()
        self.addCleanup(self.view._clear)

    def append(self, text):
        with self.path.open('ab') as f:
            f.write(text.encode())

    def test_recent_songs_opt_in_cap_clear_and_restart(self):
        from song_history import SongHistory
        from center.web import song_history
        history = SongHistory(m.RUN)
        self.assertIsNone(history.begin())
        self.assertFalse(song_history('read')['enabled'])
        self.assertFalse(history.path.exists())
        self.assertTrue(song_history('enable')['enabled'])
        generation = history.begin()
        reply = dict(handled=True, accepted=True, say='private response', device='private')
        for i in range(23):
            history.record(generation, f'播放测试{i}', dict(query=f'测试{i}', title='晴空', method='exact',
                           correction='dictionary', audio='private', device='private'), reply)
        self.assertEqual(len(SongHistory(m.RUN).panel('read')['rows']), 20)
        rows = song_history('read')['rows']
        self.assertEqual([row['query'] for row in rows], [f'测试{i}' for i in range(22, 2, -1)])
        self.assertIn('投放已提交', rows[0]['result'])
        self.assertEqual(rows[0]['correction'], '纠错词典')
        self.assertNotIn('private', str(rows))
        self.assertNotIn(b'private', history.path.read_bytes())
        self.assertEqual(song_history('clear'), {'enabled': True, 'rows': []})
        history.record(generation, '播放过期', dict(query='过期'), reply)
        self.assertFalse(song_history('read')['rows'])
        generation = history.begin()
        history.record(generation, '播放晴空', dict(query='晴空'), reply)
        self.assertEqual(song_history('disable'), {'enabled': False, 'rows': []})
        self.assertIsNone(history.begin())
        song_history('enable')
        history.record(generation, '播放过期', dict(query='过期'), reply)
        self.assertFalse(song_history('read')['rows'])

    def test_sensitive_songs_and_live_lease(self):
        from song_history import SongHistory
        history = SongHistory(m.RUN)
        history.panel('enable')
        for text in ['密码', '验证码', 'token', 'https://private', '123456', 'secret', '换行\\n记录']:
            history.record(history.begin(), '播放' + text, dict(query='歌名'), dict(handled=True))
        self.assertFalse(history.panel('read')['rows'])
        with patch('builtins.print') as emit:
            history.diagnostic('播放晴空', '晴空')
            emit.assert_not_called()
            ticket = self.view.start(60)['ticket']
            history.diagnostic('播放晴空', '晴空')
            self.assertIn('提取的检索词：晴空', d.conversation(emit.call_args.args[0]))
            self.view.read(ticket, stop=True)
            history.diagnostic('播放晴空', '晴空')
            emit.assert_called_once()

    def test_timestamps_and_default_view(self):
        target = io.StringIO()
        out = TimedOutput(target)
        with patch('service.time.strftime', return_value='12:34:56  '):
            out.write('💬 我说：')
            out.write('隐藏文本')
            out.write('\n唤醒提示音调用失败\n')
        self.assertEqual(target.getvalue().count('12:34:56'), 2)
        self.append(target.getvalue())
        events = monitor.diagnostics('bridge')
        self.assertEqual(events[-2:], ['12:34:56  已收到识别文字', '12:34:56  唤醒提示音 · 音箱命令失败'])
        self.assertNotIn('隐藏文本', str(events))
        self.assertNotIn('历史内容', str(events))
        self.assertIn('原日志无时间', events[0])

    def test_health_only_emits_known_labels_and_numbers(self):
        now = int(time.time() * 1000)
        rows = [dict(ts_ms=now-90000, event='disconnected'), dict(ts_ms=now, event='wake_hit', keyword='private'),
                dict(ts_ms=now, event='recording_rpc', ok=False, error='timeout private'),
                dict(ts_ms=now, event='summary', level_samples=100, input_rate_hz=16000, rms=0.05, peak=0.4,
                     kws_mode='active', error='private', max_input_gap_ms='private')]
        (m.RUN / 'bridge-health.jsonl').write_text('\n'.join(map(json.dumps, rows)) + '\n{partial')
        events, audio = d.bridge_events()
        self.assertIn(d.stamp(now / 1000) + '  命中唤醒词', events)
        self.assertIn('录音请求超时', str(events))
        self.assertNotIn('断开', str(events))
        self.assertIn('16000 Hz', audio)
        self.assertNotIn('private', audio + str(events))

    def test_new_text_only_and_no_repeat(self):
        self.append('💬 我说：未完成')
        ticket = self.view.start(60)['ticket']
        self.append('旧句\n21:03:23  🔥 触发唤醒: 天猫精灵\n💬 我说：测试')
        self.assertEqual(self.view.read(ticket)['lines'], ['21:03:23  唤醒词：天猫精灵'])
        self.append('语音\n🤖 小智：收到\n')
        reply = self.view.read(ticket)
        self.assertEqual(len(reply['lines']), 2)
        self.assertIn('测试语音', reply['lines'][0])
        self.assertEqual(self.view.read(ticket)['lines'], [])
        self.assertNotIn('测试语音', str(self.view.lease))

    def test_only_allowed_content(self):
        ticket = self.view.start(60)['ticket']
        for text in ['token=private', 'Bearer private', '验证码 private', 'https://private', 'sk-private',
                     'API KEY private', '123456 private', 'private@domain', 'private' * 60]:
            self.append('💬 我说：' + text + '\n')
        self.append('DEBUG private\n原生小爱 TTS 会话已开始: private\n🔥 收到指令: private\n')
        result = self.view.read(ticket)
        self.assertNotIn('private', str(result))
        self.assertIn('已隐藏', str(result))

    def test_expiry_stop_and_different_tabs(self):
        with self.assertRaises(d.Problem):
            self.view.start(3600)
        old = self.view.start(60)['ticket']
        new = self.view.start(180)['ticket']
        self.view._expire(old)
        self.assertEqual(self.view.read(old, stop=True), dict(remaining=0))
        self.assertGreater(self.view.read(new)['remaining'], 0)
        self.assertEqual(self.view.read(new, stop=True), dict(remaining=0))
        self.assertIsNone(self.view.lease)
        ticket = self.view.start(300)['ticket']
        with patch('time.monotonic', return_value=time.monotonic()+301):
            self.assertEqual(self.view.read(ticket), dict(remaining=0))
        self.assertIsNone(self.view.lease)

    def test_truncation_or_restart_cancels(self):
        ticket = self.view.start(60)['ticket']
        self.path.write_bytes(b'')
        self.assertEqual(self.view.read(ticket), dict(remaining=0))
        ticket = self.view.start(60)['ticket']
        self.proc.create_time.return_value = time.time()
        self.assertEqual(self.view.read(ticket), dict(remaining=0))

    def test_music_announcement_and_daily_cast_have_distinct_safe_labels(self):
        self.assertEqual(d.health_event(dict(event='music_announcement', ok=True, title='private')), '点歌报幕完成')
        self.assertIn('失败', d.health_event(dict(event='music_announcement', ok=False)))
        self.assertIn('每日推荐歌单', d.health_event(dict(event='music_cast_request', daily=True)))
        self.assertNotIn('每日推荐', d.health_event(dict(event='music_cast_request')))

    def test_music_link_timeout_is_distinct_from_manual_stop(self):
        self.assertIn('暂停自动续播', d.health_event(dict(event='music_stop', reason='link_timeout')))
        self.assertEqual(d.health_event(dict(event='music_stop')), '家庭音乐已停止')

    def test_music_trace_allowlist_and_window(self):
        steps = [dict(stage='home', outcome='none', reason='artist', candidates=2, title='private'),
                 dict(stage='netease', outcome='none', method='private'),
                 dict(stage='netease_live', outcome='metadata', returned=24, method='version', candidates=1)]
        event = d.health_event(dict(event='music_lookup', stages=steps))
        self.assertIn('歌手不符', event)
        self.assertIn('返回 24 条', event)
        self.assertIn('版本回退', event)
        self.assertNotIn('private', event)
        self.assertNotIn('private', str(d.music_stages([dict(stage='private', outcome='none')])))
        self.assertIn('后续来源未查询', d.health_event(dict(event='music_lookup', stages=steps[:1])))
        ticket = self.view.start(60)['ticket']
        self.append('🎵 音乐请求: 播放测试歌 -> private\n')
        lines = self.view.read(ticket)['lines']
        self.assertIn('播放测试歌', str(lines))
        self.assertNotIn('private', str(lines))

    def test_music_search_details_do_not_expose_paths(self):
        body = dict(stages=[dict(stage='home', outcome='track', candidates=1, method='version')],
                    method='version', version='live', base_title='山海', file_path='private',
                    tracks=[dict(title='山海 (Live)', artist='测试', file_path='private')])
        with (patch.object(m, 'settings', return_value={'songloft': True}),
              patch.object(m, 'owns_ports', return_value=True),
              patch.object(monitor, 'request', return_value=body)):
            result = monitor.search('测试的山海')
        self.assertIn('版本回退', result['method'])
        self.assertIn('家庭曲库', result['stages'][0])
        self.assertEqual(result['base_title'], '山海')
        self.assertNotIn('private', str(result))

    def test_panel_cast_uses_local_bridge_and_discards_private_fields(self):
        cfg = dict(songloft=True, netease_speaker_cast=True, voice_mode='local', netease_live_search=True)
        ticket = 'a' * 43
        with (patch.object(m, 'settings', return_value=cfg), patch.object(m, 'owns_ports', return_value=True),
              patch.object(monitor, 'request', return_value=dict(cast_ticket=ticket)),
              patch.object(monitor.requests, 'Session') as factory):
            self.assertEqual(monitor.search('测试')['cast_ticket'], ticket)
            post = factory.return_value.__enter__.return_value.post
            post.assert_not_called()
            post.return_value.status_code = 200
            post.return_value.json.return_value = dict(accepted=True, speaker='private')
            self.assertNotIn('private', str(monitor.cast_music(ticket)))
            post.assert_called_once_with(m.MUSIC + '/music/cast', json={'ticket': ticket},
                                         timeout=(1, 16), allow_redirects=False)
            cfg['netease_speaker_cast'] = False
            with self.assertRaises(monitor.Problem):
                monitor.cast_music(ticket)
            post.assert_called_once()

    def test_corrections_and_clip_warning(self):
        self.assertEqual(d.health_event(dict(event='music_correction', method='near', query='隐私')),
                         '歌名纠错 · 近音建议')
        self.assertIn('误听 → 歌名', d.conversation('12:34:56  🎵 歌名纠错: 误听 → 歌名'))
        self.assertNotIn('secret', d.conversation('🎵 歌名纠错: secret → 歌名'))
        self.assertIn('建议降低播放音量', d.audio_status(0, dict(clip_ratio=.4)))

    def test_audio_warning(self):
        self.assertIn('已过期', d.audio_status(time.time()-35, {}))
        self.assertIn('全静音', d.audio_status(time.time(), dict(level_samples=4096, peak=0)))
        self.assertIn('未收到音频', d.audio_status(time.time(), dict(level_samples=0)))
        self.assertIn('未运行', d.audio_status(time.time(), dict(kws_thread_alive=False)))


if __name__ == '__main__':
    unittest.main()
