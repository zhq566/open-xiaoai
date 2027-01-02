"""No account, platform traffic, music files or real equipment needed."""
import asyncio
import json
import os
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from xiaozhi.services.music import MusicService, start_music
from xiaozhi.services.music.player import MusicSettings, STOP
from xiaozhi.services.music.server import MusicHTTPServer
from xiaozhi.services.music.songloft import NETEASE, SongloftLibrary


def song(sid, title, artist="林雪", plugin=""):
    return {"id": sid, "title": title, "artist": artist, "type": "remote" if plugin else "local",
            "plugin_entry_path": plugin, "duration": 65, "format": "mp3", "url": "https://unused.invalid"}


class FakeSongloft(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data, mime="application/json", **headers):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_POST(self):
        self.server.calls.append((self.command, self.path))
        if self.path == '/sub/api/v1/jsplugin/daily-recommendation/manage/play':
            if self.headers.get('Authorization') != 'Bearer test-only':
                return self.reply(401, b'{}')
            self.server.daily_casts.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            return self.reply(self.server.cast_status, json.dumps(self.server.cast_result).encode())
        if self.path == '/sub/api/v1/jsplugin/daily-recommendation/netease/play':
            if self.headers.get('Authorization') != 'Bearer test-only':
                return self.reply(401, b'{}')
            self.server.casts.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            return self.reply(self.server.cast_status, json.dumps(self.server.cast_result).encode(),
                              Location='/must-not-follow')
        if self.path != "/sub/api/v1/jsplugin/daily-recommendation/netease/search":
            return self.reply(404, b"")
        if self.headers.get("Authorization") != "Bearer test-only":
            return self.reply(401, b"denied")
        self.server.queries.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        if self.server.redirect:
            return self.reply(302, b"", Location="/must-not-follow")
        self.reply(self.server.search_status, json.dumps(self.server.results).encode())

    def do_GET(self):
        url = urlsplit(self.path)
        self.server.calls.append((self.command, self.path))
        if url.path == "/sub/api/v1/health":
            return self.reply(200, b'{"status":"ok"}')
        if url.path == "/sub/api/v1/version":
            return self.reply(200, b'{"version":"2.13.17"}')
        if self.headers.get("Authorization") != "Bearer test-only":
            return self.reply(401, b"denied")
        if url.path == '/sub/api/v1/jsplugin/daily-recommendation/manage':
            return self.reply(200, json.dumps(self.server.daily).encode())
        if url.path == '/sub/api/v1/media-players':
            return self.reply(200, json.dumps({'devices': self.server.devices}).encode())
        if url.path == "/sub/api/v1/playlists":
            return self.reply(200, b'{"total":1,"playlists":[{"name":"private-list"}]}')
        if url.path == "/sub/api/v1/songs":
            query = parse_qs(url.query, keep_blank_values=True)
            cursor = query["after"][0]
            if cursor and self.server.fail_page:
                return self.reply(503, b"upstream secrets must not be logged")
            data = {"songs": self.server.songs[2:] if cursor else self.server.songs[:2],
                    "has_more": not cursor, "next_cursor": "2026-12-01T10:10:00Z,123"}
            return self.reply(200, json.dumps(data).encode())
        if url.path == "/sub/api/v1/songs/1":
            return self.reply(200, json.dumps(self.server.songs[0]).encode())
        if url.path != "/sub/api/v1/songs/1/play":
            return self.reply(404, b"")
        if self.server.redirect:
            return self.reply(302, b"", Location="/must-not-follow")
        if self.headers.get("Range") == "bytes=2-5":
            return self.reply(206, b"2345", "audio/mpeg", **{"Content-Range": "bytes 2-5/10"})
        if self.headers.get("Range"):
            return self.reply(416, b"", **{"Content-Range": "bytes */10"})
        return self.reply(200, b"0123456789", "audio/mpeg")

    do_HEAD = do_GET


def background(server):
    threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


class SongloftTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, SONGLOFT_TOKEN="test-only")
        env.start()
        self.addCleanup(env.stop)
        self.host = ThreadingHTTPServer(("127.0.0.1", 0), FakeSongloft)
        self.host.calls = []
        self.host.fail_page = self.host.redirect = False
        self.host.queries = []
        self.host.search_status = 200
        self.host.casts = []
        self.host.daily_casts = []
        self.host.daily = dict(day='today', netease=dict(authorized=True, date='today', songs=[
            dict(id=17, sourceId=912, title='晴空', artist='林雪', url='private'),
            dict(id=18, title='远方', artist='云山')]))
        self.host.cast_status = 200
        self.host.cast_result = {'accepted': True, 'speaker': 'private-device'}
        self.host.devices = [{'type': 'speaker', 'available': True}]
        self.host.results = {"songs": [
            {"title": "女孩", "artist": "另一个人"},
            {"title": "帕莎女孩", "artist": "好烦", "album": "多云", "url": "private-url", "sourceId": 1},
        ]}
        self.host.songs = [song(1, "晴空"), song(2, "晴空", plugin=NETEASE),
                           song(3, "远方", plugin=NETEASE), song(4, "晴空 (Live)", plugin="dav"),
                           song(5, "未知来源", plugin="other"), song(6, "星河"), song(7, "星河", "云山")]
        root = background(self.host)
        self.addCleanup(self.host.server_close)
        self.addCleanup(self.host.shutdown)
        self.settings = MusicSettings(enabled=True, backend="songloft", songloft_url=root + "/sub/",
                                      library="missing-dir", songloft_dav_plugin="dav",
                                      songloft_netease_metadata=True)
        self.scripts = []

    async def shell(self, script, timeout):
        if "kill -0" in script:
            await asyncio.Event().wait()
        self.scripts.append(script)
        return SimpleNamespace(stdout="pid=20", stderr="", exit_code=0)

    async def asyncSetUp(self):
        self.service = MusicService(self.settings, asyncio.get_running_loop(), self.shell)
        self.lib = self.service.library
        self.bridge = MusicHTTPServer(("127.0.0.1", 0), self.service)
        self.settings.base_url = background(self.bridge)
        self.addCleanup(self.bridge.server_close)
        self.addCleanup(self.bridge.shutdown)
        await asyncio.to_thread(self.lib.scan)

    async def asyncTearDown(self):
        for task in list(self.service.player._tasks):
            task.cancel()

    def test_read_only_smoke(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from tests.songloft_smoke import check

        output = StringIO()
        with redirect_stdout(output):
            check(self.settings)
        report = output.getvalue()
        self.assertIn("PASS cursor advances", report)
        self.assertIn("PASS synced metadata lookup", report)
        for private in ("test-only", "private-list", "林雪", "晴空", "http://"):
            self.assertNotIn(private, report)
        for method, path in self.host.calls:
            self.assertEqual(method, "GET")
            self.assertFalse(path.endswith("/play"))

    def test_catalogue_and_source_priority(self):
        self.assertEqual(len(self.host.calls), 2)
        self.assertEqual(self.service.status()["netease_metadata_tracks"], 2)
        self.assertEqual(self.service.search("林雪的晴空")["source"], "local")
        self.assertEqual(self.service.search("林雪的晴空现场版")["source"], "dav")
        self.assertEqual(self.service.search("林雪的星河")["kind"], "track")
        self.assertEqual(self.service.search("星河")["kind"], "ambiguous")
        self.assertEqual(self.service.search("未知来源")["kind"], "none")
        self.assertEqual(self.service.search("林雪的缺歌")["kind"], "none")
        self.assertEqual(self.service.search("林雪的远方")["source"], "netease")
        self.assertNotIn("2", self.lib.by_id)
        self.assertEqual(len(self.host.calls), 2, "lookup must not call the server")

    def test_remote_opt_in_and_directory_independent_startup(self):
        config = dict(enabled=True, backend="songloft", library="missing-dir", songloft_url=self.settings.songloft_url)
        with patch.object(MusicService, "start"), patch("xiaozhi.services.music.set_music"):
            service = start_music(config, None, None, None, None)
            self.assertIsNotNone(service)
            service.rescan()
            self.assertIn("type=local&", self.host.calls[-1][1])
            self.assertEqual(service.library.online_count, 0)
            self.assertNotIn("4", service.library.by_id)
            with patch.dict(os.environ, SONGLOFT_TOKEN=""):
                self.assertIsNone(start_music(config, None, None, None, None))
        self.settings.songloft_dav_plugin = NETEASE
        with self.assertRaises(ValueError):
            SongloftLibrary(self.settings)

    def test_home_scan_stats_do_not_count_plugin_metadata(self):
        self.host.songs.extend([dict(song(8, '未知'), format=''), dict(song(9, '旧版'), format='wma'),
                                dict(song(10, '视频'), is_video=True), song(11, ''), song(1, '晴空')])
        self.assertEqual(self.service.rescan(), {'tracks': 4})
        status = self.service.status()
        self.assertEqual(status['library_total'], 9)
        self.assertEqual(status['library_filtered'], dict(missing_format=1, unsupported_format=1,
                                                         video=1, invalid=1, duplicate=1))
        self.assertEqual(status['netease_metadata_tracks'], 2)
        self.assertEqual(status['last_scan_at'], self.lib.scanned_at)
        self.assertFalse(status['scanning'])
        self.host.fail_page = True
        self.service.rescan()
        after = self.service.status()
        for key in ('last_scan_at', 'library_total', 'library_filtered', 'library_tracks'):
            self.assertEqual(status[key], after[key])
        self.assertTrue(after['stale'])

    def test_manual_scan_preserves_schedule_and_rejects_overlap(self):
        with patch('xiaozhi.services.music.time') as clock:
            clock.time.return_value = 1000
            clock.sleep.side_effect = InterruptedError
            with self.assertRaises(InterruptedError):
                self.service._scan_loop()
            clock.sleep.assert_called_once_with(600)
        self.assertEqual(self.service.status()['next_scan_at'], 1600)
        with self.service._rescan_lock:
            self.assertTrue(self.service.status()['scanning'])
            self.assertTrue(self.service.rescan()['busy'])
        self.service.rescan()
        self.assertEqual(self.service.status()['next_scan_at'], 1600)

    def test_failed_sync_preserves_last_snapshot(self):
        self.host.fail_page = True
        self.host.songs[0] = song(8, "未完成")
        self.assertNotIn("secrets", self.service.rescan()["error"])
        self.assertTrue(self.service.status()["stale"])
        self.assertEqual(self.lib.find("晴空").tracks[0].id, "1")
        self.assertEqual(self.lib.find("远方").kind, "none")
        self.assertNotIn("8", self.lib.by_id)

    async def test_metadata_and_ambiguity_do_not_play(self):
        for text, kind in (("林雪的远方", "metadata"), ("星河", "ambiguous")):
            spoken = await self.service.player.command("播放" + text)
            tool = await asyncio.to_thread(self.service.play_query, text)
            self.assertEqual(spoken, tool)
            self.assertEqual(spoken["kind"], kind)
            self.assertFalse(spoken["playable"])
        await self.service.player.command("播放林雪的没有这首")
        self.assertEqual(self.scripts, [])
        self.assertFalse(self.service.player.queue)

    def enable_live(self, synced=2):
        self.settings.songloft_netease_metadata = False  # live search must still include synced songs
        self.settings.songloft_netease_live_search = True
        self.service = MusicService(self.settings, asyncio.get_running_loop(), self.shell)
        self.bridge.service = self.service
        self.lib = self.service.library
        self.addCleanup(self.lib._search_pool.shutdown)
        self.assertIn("尚未同步", self.service.search("帕莎女孩")["notice"])
        self.lib.scan()
        self.assertTrue(self.service.status()["netease_live_search"])
        self.assertEqual(self.lib.online_count, synced)
        self.assertFalse(self.host.queries)

    async def test_three_tiers_and_live_metadata_only(self):
        self.enable_live()
        for query, source in (("晴空", "local"), ("晴空现场版", "dav"), ("林雪的远方", "netease")):
            self.assertEqual(self.service.search(query)["source"], source)
        self.assertEqual(self.lib.find("帕莎女孩").kind, "none")
        self.assertFalse(self.host.queries)
        result = (await self.fetch(self.settings.base_url + "/music/search?q=帕莎女孩")).json()
        self.assertEqual(self.host.queries, [{"keyword": "帕莎女孩", "kind": "song"}])
        self.assertEqual(result["tracks"], [{"title": "帕莎女孩", "artist": "好烦", "album": "多云"}])
        self.assertEqual((result["kind"], result["source"], result["playable"]), ("metadata", "netease_live", False))
        self.assertNotIn("private-url", str(result))
        spoken = await self.service.player.command("请播放帕莎女孩")
        tool = await asyncio.to_thread(self.service.play_query, "帕莎女孩")
        self.assertEqual(spoken, tool)
        self.assertIn("帕莎女孩", spoken["say"])
        self.assertFalse(spoken["playable"])
        self.assertTrue(all(q == self.host.queries[0] for q in self.host.queries))
        track = self.lib.resolve("帕莎女孩").tracks[0]
        self.assertNotIn(track.id, self.lib.by_id)
        self.assertNotIn(track, self.lib.find("").tracks)
        with self.assertRaises(ValueError):
            self.lib.open_media(track, False, None)
        self.assertFalse(self.service.player.queue)
        self.assertFalse(self.scripts)
        self.assertFalse(any(path.endswith("/play") for _, path in self.host.calls))

    def enable_cast(self):
        self.settings.voice_recovery = True
        self.settings.songloft_netease_cast = True
        self.settings.title_corrections = {'怕伤女孩': '帕莎女孩'}
        self.host.results['songs'][1].update(id=701, artists=[dict(id=8, name='好烦', url='private')],
                                            albumId=33, vip=True, duration=90.5, cover='private-cover')
        self.enable_live()
        return self.service.player

    async def test_autoplay_builds_a_home_only_mix_without_changing_the_match(self):
        self.host.songs.extend([song(11, '星河 (Live)'), song(12, '星河', plugin='dav'),
                                song(13, '晚风', '云山 / 林雪', 'dav'), song(14, '晚风 (伴奏)'),
                                song(15, '明月', '林学'), song(16, '彩虹', '林雪', 'other')])
        player = self.enable_cast()
        self.assertTrue(player.settings.music_autoplay)
        self.assertEqual(len(self.lib.find('晴空').tracks), 1)
        await player.command('播放家庭曲库中的晴空', session='one')
        self.assertEqual(player.current.title, '晴空')
        self.assertEqual({t.id for t in player.queue}, {'1', '6', '13'})
        self.assertEqual(len(player.queue), 3)
        self.assertFalse(self.host.queries or self.host.casts)
        await player.stop()
        player.settings.music_autoplay = False
        await player.command('播放晴空', session='one')
        self.assertEqual(player.queue, [self.lib.by_id['1']])
        await player.command('播放林雪的歌', session='one')
        self.assertGreater(len(player.queue), 1)

    async def test_autoplay_shuffles_top_tracks_not_storage_order(self):
        self.host.songs += [dict(song(100+i, f'作品{i}'), play_count=i) for i in range(30)]
        self.lib.scan()
        with patch('xiaozhi.services.music.songloft.random.shuffle', side_effect=lambda rows: rows.reverse()):
            mix = self.lib.artist_mix(self.lib.by_id['1'])
        self.assertEqual([t.title for t in mix], [f'作品{i}' for i in range(10, 30)])

    async def test_cast_autoplay_observes_end_and_hands_off_distinct_songs_once(self):
        player = self.enable_cast()
        self.host.devices[0]['id'] = 'speaker-a'
        self.host.results['songs'][1]['duration'] = 12
        speaker = self.native_speaker(player)
        now = 0
        player.clock = lambda: now

        async def tick(seconds):
            nonlocal now
            now += seconds
            speaker.state = '0' if now % 12 == 0 else '1'

        with patch('xiaozhi.services.music.cast_playback.asyncio', sleep=tick):
            await player.command('播放帕莎女孩', session='one')
            self.host.results['songs'] += [
                dict(id=702, title='帕莎女孩 (Live)', artist='好烦'),
                dict(id=703, title='晚风', artist='不同歌手'), None,
                dict(id=704, title='晨光', artist='好烦', duration=12, url='private'),
                dict(id=704, title='重复编号', artist='好烦'),
                dict(id=705, title='暮色', artist='好烦', duration=12),
                dict(title='没有编号', artist='好烦')]
            await asyncio.wait_for(asyncio.gather(*player._tasks), 3)
        self.assertEqual(now, 24)
        self.assertEqual([q['keyword'] for q in self.host.queries], ['帕莎女孩', '好烦'])
        self.assertEqual(self.host.casts[0]['id'], 701)
        self.assertCountEqual([c['id'] for c in self.host.casts[1:]], [704, 705])
        self.assertNotIn('private', str(self.host.casts))
        self.assertFalse(player.queue or player.playing)

    async def test_cast_autoplay_off_daily_and_missing_device_never_schedule(self):
        player = self.enable_cast()
        await player.command('播放帕莎女孩', session='one')
        self.assertFalse(player._tasks)
        self.host.devices[0]['id'] = 'speaker-a'
        await player.command('播放日推', session='one')
        self.assertFalse(player._tasks)
        self.settings.music_autoplay = False
        await player.command('播放帕莎女孩', session='one')
        self.assertFalse(player._tasks)

    async def test_cast_autoplay_does_not_restart_on_early_stop_pause_or_lost_state(self):
        player = self.enable_cast()
        self.host.devices[0]['id'] = 'speaker-a'
        speaker = self.native_speaker(player)
        for state in ('0', '2', 'unknown'):
            now = 0
            player.clock = lambda: now

            async def tick(seconds):
                nonlocal now
                now += seconds
                speaker.state = '1' if now == 4 else state

            with patch('xiaozhi.services.music.cast_playback.asyncio', sleep=tick):
                await player.command('播放帕莎女孩', session='one')
                await asyncio.wait_for(asyncio.gather(*player._tasks), 3)
            self.assertEqual(now, 8)
        self.assertEqual(len(self.host.casts), 3)
        self.assertEqual(len(self.host.queries), 3)

    async def test_cast_autoplay_rechecks_target_stop_and_connection_before_handoff(self):
        player = self.enable_cast()
        speaker = self.native_speaker(player, '0')
        self.host.results['songs'].append(dict(id=702, title='晨光', artist='好烦', duration=30))
        for action in ('replace', 'stop', 'disconnect', 'busy'):
            self.host.devices[0]['id'] = 'speaker-a'
            speaker.state = '0'
            with patch('xiaozhi.services.music.cast_playback.CastPlayback.finished', return_value=True):
                await player.command('播放帕莎女孩', session='one')
                tasks = list(player._tasks)
                if action == 'replace':
                    self.host.devices[0]['id'] = 'speaker-b'
                elif action == 'stop':
                    await player.stop(include_cast=True)
                elif action == 'disconnect':
                    player.speaker_changed()
                else:
                    speaker.state = '1'
                await asyncio.wait_for(asyncio.gather(*tasks), 3)
        self.assertEqual([c['id'] for c in self.host.casts], [701] * 4)

    async def test_disconnect_during_state_read_cannot_control_replacement_speaker(self):
        player = self.enable_cast()
        commands = []

        async def disconnect(script, timeout):
            commands.append(script)
            player.speaker_changed()
            return SimpleNamespace(stdout='1', exit_code=0)

        player.run_shell = disconnect
        await player.command('播放日推', session='A')
        await self.service.on_wake()
        await self.service.on_session_end()
        self.assertEqual(commands, ['/usr/bin/mphelper mute_stat'])
        self.assertFalse(player.recent_cast)

    def native_speaker(self, player, initial='1', *, supports_stop=True):
        speaker = SimpleNamespace(state=initial, calls=[])

        async def run(script, timeout):
            action = script.removeprefix('/usr/bin/mphelper ')
            speaker.calls.append(action)
            if action == 'mute_stat':
                return SimpleNamespace(stdout=speaker.state + '\n', exit_code=0)
            if action == 'stop' and not supports_stop:
                return SimpleNamespace(stdout='', exit_code=1)
            speaker.state = {'play': '1', 'pause': '2', 'stop': '0'}[action]
            return SimpleNamespace(stdout='{"code": 0}', exit_code=0)

        player.run_shell = run
        return speaker

    async def test_native_turn_only_restores_a_confirmed_unchanged_cast(self):
        from xiaozhi.services.native_turn import NativeTurn
        player = self.enable_cast()
        now = [1000.0]
        player.clock = lambda: now[0]
        for initial, text, expected in [('1', '打开客厅灯', True), ('1', '播放音乐', False),
                                        ('1', '停止播放', False), ('2', '几点了', False)]:
            with self.subTest(initial=initial, text=text):
                speaker = self.native_speaker(player, initial)
                result = await player.command('播放日推', session='A')
                self.assertTrue(result['accepted'])
                turn = NativeTurn('A', 6, player.clock)
                device = SimpleNamespace(output_times=lambda: (now[0], now[0] - 2))
                task = player.take_over(turn, lambda: True, device)
                await asyncio.sleep(0)
                self.assertEqual('pause' in speaker.calls, initial == '1')
                self.assertFalse(player.cast_paused)
                now[0] += 1
                turn.final(text)
                now[0] += 4
                await asyncio.wait_for(task, 1)
                self.assertEqual('play' in speaker.calls, expected)
                self.assertFalse(player.cast_paused)
                if turn.blocked:
                    self.assertIsNone(player.recent_cast)

    async def test_native_pause_requires_local_voice_and_cast_opt_in(self):
        player = self.enable_cast()
        speaker = self.native_speaker(player)
        for local, cast, pause in ((False, True, True), (True, False, True), (True, True, False)):
            self.settings.voice_recovery = local
            self.settings.songloft_netease_cast = cast
            self.settings.pause_native_on_wake = pause
            await self.service.on_wake()
            await self.service.on_session_end()
        self.assertFalse(speaker.calls)

    async def test_native_playback_after_restart_pauses_for_one_turn_only(self):
        player = self.enable_cast()
        self.settings.pause_native_on_wake = True
        speaker = self.native_speaker(player)
        self.assertIsNone(player.recent_cast)
        await self.service.on_listen()  # not a fresh keyword wake
        self.assertFalse(speaker.calls)
        await self.service.on_wake()
        self.assertTrue(player.cast_paused)
        self.assertEqual(speaker.state, '2')
        await self.service.on_listen()
        await self.service.on_session_end()
        self.assertEqual(speaker.calls, ['mute_stat', 'pause', 'mute_stat', 'mute_stat', 'play', 'mute_stat'])
        self.assertIsNone(player.recent_cast)
        self.assertEqual(speaker.state, '1')

    async def test_unowned_pause_or_disconnect_never_restarts_native_player(self):
        player = self.enable_cast()
        self.settings.pause_native_on_wake = True
        for state in ('0', '2', 'unknown'):
            speaker = self.native_speaker(player, state)
            await self.service.on_wake()
            await self.service.on_session_end()
            self.assertEqual(speaker.calls, ['mute_stat'])
        speaker = self.native_speaker(player)
        await self.service.on_wake()
        player.speaker_changed()
        await self.service.on_session_end()
        self.assertNotIn('play', speaker.calls)

    async def test_stop_for_temporary_pause_does_not_control_other_sources(self):
        player = self.enable_cast()
        self.settings.pause_native_on_wake = True
        speaker = self.native_speaker(player)
        await self.service.on_wake()
        reply = await player.command('停止播放', session='A')
        self.assertIn('暂停', reply['say'])
        await self.service.on_session_end()
        self.assertEqual(speaker.calls, ['mute_stat', 'pause', 'mute_stat'])
        self.assertIsNone(player.recent_cast)

    async def test_pause_failure_is_reported_to_wake(self):
        player = self.enable_cast()
        self.settings.pause_native_on_wake = True

        async def reject_pause(script, timeout):
            return SimpleNamespace(stdout='1', exit_code=0 if script.endswith('mute_stat') else 1)

        player.run_shell = reject_pause
        self.assertIs(await self.service.on_wake(), False)
        self.assertFalse(player.cast_paused)
        await self.service.on_session_end()
        self.assertIsNone(player.recent_cast)

    async def test_cast_wake_pauses_once_and_restores_only_after_exit(self):
        player = self.enable_cast()
        speaker = self.native_speaker(player)
        for phrase in ('播放日推', '播放帕莎女孩'):
            with self.subTest(phrase=phrase):
                speaker.calls.clear()
                self.assertTrue((await player.command(phrase, session='A'))['accepted'])
                await self.service.on_session_end()  # finishing the request is not a wake
                self.assertFalse(speaker.calls)
                await self.service.on_wake()
                self.assertTrue(player.cast_paused)
                self.assertFalse(player.playing or player.queue)
                player.session_active = lambda: True
                await self.service.on_listen()
                await self.service.on_wake()
                await self.service.on_session_end()
                self.assertEqual(speaker.calls, ['mute_stat', 'pause', 'mute_stat'])
                player.session_active = lambda: False
                await self.service.on_session_end()
                await self.service.on_session_end()
                self.assertEqual(speaker.calls[3:], ['mute_stat', 'play', 'mute_stat'])
                self.assertFalse(player.ducked or player.cast_paused)

    async def test_cast_stop_local_panel_only_and_never_revives_paused_song(self):
        player = self.enable_cast()
        speaker = self.native_speaker(player)
        await player.command('播放日推', session='A')
        await self.service.on_wake()
        url = self.settings.base_url + '/music/control'
        body = dict(action='stop_speaker')
        denied = await asyncio.to_thread(requests.post, url, json=body, headers={'Origin': 'https://example.invalid'})
        self.assertEqual(denied.status_code, 403)
        self.assertFalse((await asyncio.to_thread(self.service.control, 'stop'))['handled'])
        self.assertNotIn('stop', speaker.calls)
        result = await asyncio.to_thread(requests.post, url, json=body)
        self.assertEqual(result.json(), dict(handled=True, outcome='cast_stopped'))
        await self.service.on_session_end()
        self.assertEqual(speaker.state, '0')
        self.assertNotIn('play', speaker.calls)

    async def test_cast_stop_fallback_and_voice_stop_cancel_resume(self):
        player = self.enable_cast()
        speaker = self.native_speaker(player, supports_stop=False)
        await player.command('播放日推', session='A')
        result = await asyncio.to_thread(self.service.control, 'stop_speaker')
        self.assertEqual(result, dict(handled=True, outcome='cast_paused'))
        self.assertEqual(speaker.state, '2')
        for phrase in ('停止播放', '关机'):
            speaker.state = '1'
            await player.command('播放日推', session='A')
            await self.service.on_wake()
            reply = await player.command(phrase, session='A')
            self.assertIn('暂停', reply['say'])
            await self.service.on_session_end()
            self.assertNotIn('play', speaker.calls)

    async def test_cast_unconfirmed_idle_or_already_paused_never_resumes(self):
        player = self.enable_cast()
        speaker = self.native_speaker(player)
        self.host.cast_result = dict(accepted=False)
        await player.command('播放日推', session='A')
        await self.service.on_wake()
        await self.service.on_session_end()
        self.assertFalse(speaker.calls)
        self.host.cast_result = dict(accepted=True)
        for state in ('0', '2', 'unknown'):
            speaker.state = state
            await player.command('播放日推', session='A')
            await self.service.on_wake()
            await self.service.on_session_end()
        self.assertEqual(speaker.calls, ['mute_stat'] * 3)
        result = await asyncio.to_thread(self.service.control, 'stop_speaker')
        self.assertFalse(result['handled'])

    async def test_cast_no_resume_on_change_disconnect_or_expiry(self):
        player = self.enable_cast()
        speaker = self.native_speaker(player)
        for change in ('idle', 'disconnect', 'new_cast', 'expired'):
            with self.subTest(change=change):
                speaker.calls.clear()
                speaker.state = '1'
                await player.command('播放日推', session='A')
                if change == 'expired':
                    player.recent_cast.expires = player.clock() - 1
                await self.service.on_wake()
                if change == 'idle':
                    speaker.state = '0'
                elif change == 'disconnect':
                    player.speaker_changed()
                elif change == 'new_cast':
                    await player.command('播放日推', session='A')
                else:
                    self.assertFalse(speaker.calls)
                await self.service.on_session_end()
                self.assertNotIn('play', speaker.calls)

    async def test_daily_requests_use_recommended_queue_not_song_search(self):
        from xiaozhi.services.music.intent import parse
        p = self.enable_cast()
        for phrase in ('播放今日推荐。', '播放每日推荐', '我想播放网易云的“每日推荐”歌单',
                       '播放网易云音乐每日推荐', '用网易云播放日推', '我想听网易云的每日推荐'):
            with self.subTest(phrase=phrase):
                reply = await p.command(phrase, session='local')
                self.assertTrue(reply['accepted'])
                self.assertEqual(reply['say'], '为你播放网易云每日推荐，第一首是“林雪”的“晴空”。')
                self.assertEqual(self.host.daily_casts.pop(), {'source': 'netease', 'songId': 17})
        self.assertFalse(self.host.casts or self.host.queries or self.scripts or p.pending or p.queue)
        for phrase in ('播放林雪的每日推荐', '播放一首今日推荐', '播放每日推荐这首歌'):
            self.assertEqual(parse(phrase).action, 'play')
        self.assertIsNone(parse('今天有什么推荐'))

    async def test_daily_stops_home_before_announcement_and_cast(self):
        p = self.enable_cast()
        await p.command('播放晴空', session='A')
        self.assertTrue(p.playing and p.stream_ticket)
        home = p.current
        self.scripts.clear()
        events = []

        async def announce(text):
            events.append((list(self.scripts), p.playing, len(self.host.daily_casts)))
            return True

        p.session_active = lambda: True
        p.announce = announce
        reply = await p.command('播放每日推荐', session='A')
        self.assertEqual(events, [([STOP], False, 0)])
        self.assertTrue(reply['accepted'])
        self.assertEqual(reply['say'], '')
        self.assertEqual(self.host.daily_casts, [{'source': 'netease', 'songId': 17}])
        self.assertFalse(p.playing or p.pid or p.stream_ticket)
        self.assertIs(p.current, home)

    async def test_daily_preflight_failure_keeps_home_playing(self):
        p = self.enable_cast()
        await p.command('播放晴空', session='A')
        self.scripts.clear()
        with patch.dict(self.host.daily['netease'], songs=[]):
            self.assertIn('还没准备好', (await p.command('播放日推', session='A'))['say'])
        self.host.devices *= 2
        self.assertIn('不唯一', (await p.command('播放今日推荐', session='A'))['say'])
        self.assertTrue(p.playing and p.stream_ticket)
        self.assertFalse(self.scripts or self.host.daily_casts)

    async def test_daily_requires_confirmed_stop_and_current_turn(self):
        p = self.enable_cast()
        await p.command('播放晴空', session='A')
        await asyncio.sleep(0)  # Let the home watcher enter its wait before replacing the shell.
        p.session_active = lambda: True
        p.announce = AsyncMock(return_value=True)
        p.run_shell = AsyncMock(return_value=SimpleNamespace(exit_code=1))
        reply = await p.command('播放每日推荐', session='A')
        self.assertIn('停止未确认', reply['say'])
        self.assertTrue(p.playing and p.stream_ticket)

        p.run_shell = AsyncMock(side_effect=lambda *_: p.reset_turn() or SimpleNamespace(exit_code=0))
        reply = await p.command('播放每日推荐', session='A')
        self.assertEqual(reply['say'], '')
        self.assertFalse(p.playing or self.host.daily_casts)
        p.announce.assert_not_awaited()

    async def test_daily_requires_voice_permission_fresh_list_and_one_speaker(self):
        p = self.enable_cast()
        self.host.calls.clear()
        self.assertEqual(self.service.simulate('播放每日推荐')['kind'], 'daily')
        self.assertIn('投放', (await p.command('播放每日推荐'))['say'])
        self.lib.speaker_cast = False
        self.assertIn('投放', (await p.command('播放今日推荐', session='A'))['say'])
        self.lib.speaker_cast = True
        self.assertFalse(self.host.calls)
        for overrides in (dict(authorized=False), dict(date='yesterday'), dict(songs=[]),
                          dict(songs=[None]), dict(songs=[dict(id=0, title='晴空', artist='林雪')])):
            with patch.dict(self.host.daily['netease'], overrides):
                reply = await p.command('播放每日推荐', session='A')
                self.assertTrue(reply['handled'] and reply['end'] and reply['say'])
        self.host.devices *= 2
        self.assertIn('不唯一', (await p.command('播放每日推荐', session='A'))['say'])
        self.assertFalse(self.host.daily_casts or self.host.casts or self.host.queries or p.queue)

    async def test_intro_finishes_before_voice_playback_and_no_duplicate_reply(self):
        p = self.enable_cast()
        p.announce = self.service.announce
        p.session_active = lambda: True
        kws = Mock()
        calls = []

        async def speak(*, text, timeout):
            calls.append((text, len(self.host.daily_casts), len(self.host.casts), p.playing))
            await asyncio.sleep(0)
            return True

        with (patch('xiaozhi.ref.get_speaker', return_value=SimpleNamespace(play=speak)),
              patch('xiaozhi.ref.get_kws', return_value=kws)):
            for phrase in ('播放每日推荐', '播放帕莎女孩', '播放晴空'):
                reply = await asyncio.to_thread(self.service.command, phrase, 'A')
                self.assertEqual(reply['say'], '')
                self.assertTrue(reply['end'])
        self.assertEqual(calls, [('为你播放网易云每日推荐，第一首是“林雪”的“晴空”。', 0, 0, False),
                                 ('为你播放“好烦”的“帕莎女孩”。', 1, 0, False),
                                 ('为你播放“林雪”的“晴空”。', 1, 1, False)])
        self.assertTrue(p.playing)
        self.assertEqual(kws.pause.call_count, 3)
        self.assertEqual(kws.resume.call_count, 3)

    async def test_failed_or_interrupted_announcement_never_starts_playback(self):
        p = self.enable_cast()
        p.session_active = lambda: True
        p.announce = AsyncMock(return_value=False)
        for phrase in ('播放每日推荐', '播放帕莎女孩', '播放晴空'):
            self.assertIn('未开始播放', (await p.command(phrase, session='A'))['say'])
        p.announce = AsyncMock(side_effect=lambda text: p.reset_turn() or True)
        await p.command('播放每日推荐', session='A')
        await p.command('播放晴空', session='A')
        self.assertFalse(self.host.casts or self.host.daily_casts or p.queue or self.scripts)

    async def test_cast_only_explicit_local_voice_and_no_media(self):
        p = self.enable_cast()
        self.assertTrue(self.service.status()['netease_speaker_cast'])
        self.assertNotIn('701', str(self.service.search('帕莎女孩')))
        await asyncio.to_thread(self.service.play_query, '帕莎女孩')
        await p.command('播放帕莎女孩')
        await p.command('播放林雪的远方', session='local')
        await p.command('有没有帕莎女孩这首歌', session='local')
        self.assertFalse(self.host.casts)
        reply = await p.command('播放怕伤女孩', session='local')
        self.assertEqual(reply['kind'], 'cast')
        self.assertTrue(reply['accepted'] and reply['end'])
        self.assertNotIn('private', str(reply))
        self.assertEqual(self.host.casts, [dict(target='speaker', id=701, track=dict(
            id=701, title='帕莎女孩', artist='好烦', artists=[dict(id=8, name='好烦')],
            album='多云', albumId=33, vip=True, duration=90.5))])
        self.assertFalse(p.queue or p.playing or self.scripts)
        self.assertFalse(any(path.startswith('/sub/api/v1/songs/') for _, path in self.host.calls))
        with self.assertRaises(ValueError):
            self.lib.open_media(self.lib.resolve('帕莎女孩').tracks[0], False, None)

    async def test_platform_song_request_revokes_pause_even_when_not_found(self):
        player = self.enable_cast()
        self.settings.pause_native_on_wake = True
        speaker = self.native_speaker(player)
        await self.service.on_wake()
        self.assertTrue(player.cast_paused)
        await player.command('用网易云播放一首没有收录的歌', session='local')
        await self.service.on_session_end()
        self.assertNotIn('play', speaker.calls)

    async def test_platform_phrasing_cast_through_local_voice_http(self):
        self.enable_cast()

        async def speak(text, session='one'):
            response = await asyncio.to_thread(requests.post, self.settings.base_url + '/music/command',
                                               json={'text': text, 'voice_session': session}, timeout=5)
            return response.json()

        self.assertFalse((await speak('音乐的帕莎女孩', ''))['handled'])
        self.assertFalse((await speak('音乐的密码是什么'))['handled'])
        ask = await speak('音乐的帕莎女孩。')
        self.assertTrue(ask['followup'])
        self.assertFalse(ask['end'])
        self.assertFalse((await speak('确认播放', 'other'))['handled'])
        await speak('网易云音乐的帕莎女孩')
        self.assertTrue((await speak('取消'))['end'])
        self.assertFalse(self.host.casts or self.host.queries)
        await speak('音乐的帕莎女孩')
        reply = await speak('确认播放')
        self.assertTrue(reply['end'] and reply['accepted'])
        for text in ('播放网易云音乐的帕莎女孩', '用网易云播放帕莎女孩', '播放帕莎女孩'):
            self.assertTrue((await speak(text))['accepted'], text)
        self.assertEqual([c['id'] for c in self.host.casts], [701] * 4)
        self.assertEqual([q['keyword'] for q in self.host.queries], ['帕莎女孩'] * 4)
        preview = self.service.search('帕莎女孩')
        self.assertNotIn('授权播放器', preview['notice'])
        self.assertEqual(len(self.host.casts), 4)

    async def test_history_is_only_for_handled_local_song_turns(self):
        from unittest.mock import Mock
        self.settings.song_history = history = Mock()
        self.enable_cast()
        for phrase in ('今天天气怎么样', '有没有远方这首歌', '暂停'):
            await asyncio.to_thread(self.service.command, phrase, 'one')
        await asyncio.to_thread(self.service.command, '播放怕伤女孩')
        self.service.search('怕伤女孩')
        history.record.assert_not_called()
        await asyncio.to_thread(self.service.command, '播放怕伤女孩。', 'one')
        history.record.assert_called_once()
        _, original, trace, result = history.record.call_args.args
        self.assertEqual(original, '播放怕伤女孩。')
        self.assertEqual(trace['query'], '怕伤女孩')
        self.assertEqual(trace['corrected'], '帕莎女孩')
        self.assertEqual(trace['source'], 'netease_live')
        self.assertTrue(result['accepted'])
        self.assertNotIn('private', str(trace))
        self.assertNotIn('query', result)

    async def test_simulation_is_not_voice_playback_or_model_inference(self):
        from unittest.mock import Mock
        self.settings.song_history = history = Mock()
        player = self.enable_cast()
        player._ask('one', '旧歌', '请确认')
        pending = player.pending
        url = self.settings.base_url + '/music/simulate'
        async def simulate(text, **headers):
            return await asyncio.to_thread(requests.post, url, json={'text': text}, headers=headers, timeout=5)
        with patch.object(self.lib, 'suggest_title') as model:
            self.assertEqual((await simulate('播放晴空', Origin='http://example.invalid')).status_code, 403)
            for phrase in ('停止播放', '天气怎么样', '确认播放'):
                self.assertNotIn('query', (await simulate(phrase)).json())
            self.assertFalse(self.host.queries)
            info = (await simulate('播放网易云音乐的怕伤女孩。')).json()
            self.assertEqual((info['query'], info['corrected'], info['correction']), ('怕伤女孩', '帕莎女孩', 'dictionary'))
            self.assertEqual(info['artist'], '好烦')
            self.assertNotIn('cast_ticket', info)
            self.assertNotIn('private', str(info))
            self.assertIn('家庭曲库', (await simulate('播放晴空')).json()['result'])
            self.assertIn('多个', (await simulate('播放星河')).json()['result'])
            homophone = (await simulate('播放帕沙女孩')).json()
            self.assertEqual(homophone['method'], 'phonetic')
            self.assertIn('无需二次确认', homophone['result'])
            await simulate('播放深夜火车')
            model.assert_not_called()
        history.record.assert_not_called()
        self.assertEqual(player.pending, pending)
        self.assertFalse(self.host.casts or self.scripts or player.queue)

    async def test_voice_version_number_uses_announced_identity_not_fresh_position(self):
        p = self.enable_cast()
        title = '葡萄成熟时'
        songs = [dict(id=800+i, artist='陈奕迅', title=title, album='专辑' + n)
                 for i, n in enumerate('甲乙丙丁戊己')]
        self.host.results['songs'] = songs
        query = '陈奕迅的' + title
        reply = await p.command('播放' + query + '。', session='one')
        self.assertTrue(reply['followup'])
        self.assertEqual(reply['say'].count(title), 1)
        for label in ('第一个《专辑甲》', '第二个《专辑乙》', '第三个《专辑丙》'):
            self.assertIn(label, reply['say'])
        self.assertNotIn('专辑丁', reply['say'])
        self.assertFalse(self.host.casts)
        songs.reverse()
        trace = {}
        reply = await p.command('播放第一个版本。', session='one', trace=trace)
        self.assertTrue(reply['accepted'])
        self.assertEqual(trace['query'], query)
        self.assertEqual([c['id'] for c in self.host.casts], [800])
        self.assertEqual([q['keyword'] for q in self.host.queries], [query, query])
        self.assertFalse(p.awaiting())

    async def test_version_number_rejects_expired_missing_or_changed_choices(self):
        p = self.enable_cast()
        row = dict(id=801, title='远方', artist='林雪')
        self.host.results['songs'] = [row, dict(row, id=802)]
        p.clock = lambda: 1
        reply = await p.command('播放远方', session='one')
        self.assertEqual(reply['say'].count('林雪的远方'), 1)
        self.assertIn('没有专辑信息', reply['say'])
        self.assertIn('第一个或第二个', reply['say'])
        p.clock = lambda: 22
        self.assertIn('重新点歌', (await p.command('播放第一个版本', session='one'))['say'])
        await p.command('播放远方', session='one')
        await p.command('播放第一个版本', session='two')
        await p.command('播放远方', session='one')
        await p.command('取消', session='one')
        await p.command('播放第一个版本', session='one')
        self.assertEqual(len(self.host.queries), 3)
        await p.command('播放远方', session='one')
        self.assertTrue((await p.command('选第三个', session='one'))['followup'])
        row['id'] = 803
        self.assertIn('变化', (await p.command('第1个', session='one'))['say'])
        self.assertFalse(self.host.casts or self.scripts or p.queue)
        for song_row in self.host.results['songs']:
            song_row['album'] = '同一专辑'
        prompt = await p.command('播放远方', session='one')
        self.assertIn('专辑信息相同', prompt['say'])
        self.assertTrue((await p.command('第二个', session='one'))['accepted'])
        self.assertEqual([c['id'] for c in self.host.casts], [802])

    async def test_home_numbered_version_stays_home_and_rechecks_snapshot(self):
        p = self.enable_cast()
        reply = await p.command('播放家庭曲库里的星河', session='one')
        self.assertIn('林雪', reply['say'])
        self.assertIn('云山', reply['say'])
        self.host.songs[-1]['artist'] = '别人'
        self.lib.scan()
        self.assertIn('变化', (await p.command('播放第二个', session='one'))['say'])
        self.assertFalse(self.scripts)
        await p.command('播放家庭曲库里的星河', session='one')
        await p.command('就放第一个吧。', session='one')
        self.assertEqual(p.current.id, '6')
        self.assertFalse(self.host.queries or self.host.casts)

    async def test_synced_voice_cast_requires_fresh_matching_plugin_record(self):
        player = self.enable_cast()
        live = dict(id=801, title='远方', artist='林雪')
        self.host.results['songs'] = [live]
        self.assertEqual(self.service.search('远方')['source'], 'netease')
        await asyncio.to_thread(self.service.play_query, '远方')
        await player.command('播放远方')
        self.assertFalse(self.host.queries or self.host.casts)
        for row in (dict(live, artist='别人'), dict(live, title='远方 (Live)'), dict(live, id=None)):
            self.host.results['songs'] = [row]
            reply = await player.command('播放远方', session='one')
            self.assertNotIn('授权播放器', reply['say'])
            self.assertFalse(self.host.casts)
        self.host.results['songs'] = [live, dict(live, id=802)]
        self.assertTrue((await player.command('播放远方', session='one'))['followup'])
        player.reset_turn()
        self.host.results['songs'] = [live]
        self.assertTrue((await player.command('播放林雪的远方', session='one'))['accepted'])
        self.assertEqual(self.host.queries[-1]['keyword'], '远方 林雪')
        self.assertEqual([c['id'] for c in self.host.casts], [801])
        self.assertTrue((await player.command('播放远芳', session='one'))['accepted'])
        self.assertEqual([c['id'] for c in self.host.casts], [801, 801])
        # The synced list has only one singer. Live results may still be ambiguous.
        self.host.results['songs'].append(dict(live, id=803, artist='云山'))
        self.assertTrue((await player.command('播放远芳', session='one'))['followup'])
        live['id'] = 802
        self.assertIn('变化', (await player.command('确认播放', session='one'))['say'])
        self.assertFalse(player.queue or self.scripts)
        self.assertEqual(len(self.host.casts), 2)

    async def test_panel_cast_is_local_single_use_and_revalidated(self):
        self.enable_cast()
        root = self.settings.base_url + '/music/'

        async def preview(query='帕莎女孩', **headers):
            return (await self.fetch(root + 'search?panel=1&q=' + query, **headers)).json()

        async def submit(ticket, **headers):
            return await asyncio.to_thread(requests.post, root + 'cast', json={'ticket': ticket},
                                           headers=headers, timeout=5)

        self.assertNotIn('cast_ticket', self.service.search('帕莎女孩'))
        self.assertNotIn('cast_ticket', await preview('晴空'))
        self.assertNotIn('cast_ticket', await preview(Origin='http://example.invalid'))
        first = await preview()
        self.assertNotIn('private', str(first))
        self.assertFalse(self.host.casts)
        with patch('xiaozhi.services.music.time.monotonic', return_value=0):
            expired = self.service.search('远方', panel=True)['cast_ticket']
        self.assertFalse((await submit(expired)).json()['accepted'])
        ticket = (await preview())['cast_ticket']
        self.assertEqual((await submit(ticket, Origin='http://example.invalid')).status_code, 403)
        self.host.results['songs'][1]['id'] = 702
        self.assertIn('变化', (await submit(ticket)).json()['say'])
        self.assertFalse(self.host.casts)
        ticket = (await preview())['cast_ticket']
        self.assertTrue((await submit(ticket)).json()['accepted'])
        self.assertFalse((await submit(ticket)).json()['accepted'])
        self.host.results['songs'] = [dict(title='远方', artist='林雪', id=803)]
        ticket = (await preview('远方'))['cast_ticket']
        self.assertTrue((await submit(ticket)).json()['accepted'])
        self.assertEqual([c['id'] for c in self.host.casts], [702, 803])

    async def test_bare_play_confirms_the_candidate_instead_of_shuffling(self):
        p = self.enable_cast()
        self.host.results['songs'][1]['title'] = '帕莎女孩 (Live)'
        await p.command('播放好烦的帕沙女孩', session='one')
        await p.command('播放', session='other')
        self.assertFalse(p.queue or self.scripts or self.host.casts)
        await p.command('播放好烦的帕沙女孩', session='one')
        reply = await p.command('播放。', session='one')
        self.assertTrue(reply['accepted'])
        self.assertEqual([c['id'] for c in self.host.casts], [701])
        self.assertFalse(p.queue or self.scripts)

    async def test_stale_speaker_snapshot_refreshes_before_one_play_request(self):
        p = self.enable_cast()
        device = dict(type='speaker', id='one', available=False)
        self.host.devices = [device]
        with patch('xiaozhi.services.music.speaker_status.time.sleep',
                   side_effect=lambda _: device.update(available=True)) as wait:
            reply = await p.command('播放帕莎女孩', session='one')
        wait.assert_called_once()
        self.assertTrue(reply['accepted'])
        self.assertEqual(len(self.host.casts), 1)
        self.assertEqual(reply['say'], '为你播放“好烦”的“帕莎女孩”。')

    async def test_refresh_cannot_switch_devices_or_assume_online(self):
        p = self.enable_cast()
        device = dict(type='speaker', id='one', available=False)
        for refreshed in ([device], [dict(device, id='two', available=True)],
                          [dict(device, available=True), dict(type='group')], []):
            self.host.devices = [device]
            with patch('xiaozhi.services.music.speaker_status.time.sleep',
                       side_effect=lambda _: setattr(self.host, 'devices', refreshed)) as wait:
                reply = await p.command('播放帕莎女孩', session='one')
            self.assertFalse(reply['accepted'])
            self.assertTrue(1 <= wait.call_count <= 5)
        self.assertFalse(self.host.casts)

    async def test_cast_rejects_missing_offline_group_or_multiple_devices(self):
        p = self.enable_cast()
        device = self.host.devices[0]
        for devices in ([], [{'type': 'client', 'available': True}], [device, device],
                        [dict(device, available=False)], [dict(device, type='group')], [device, None]):
            self.host.devices = devices
            result = await p.command('播放帕莎女孩', session='one')
            self.assertFalse(result['accepted'])
        self.assertFalse(self.host.casts)

    async def test_cast_does_not_guess_missing_id_or_interrupt_home_queue(self):
        p = self.enable_cast()
        row = self.host.results['songs'][1]
        for bad in (None, 0, True, 'live:1', 'https://invalid', -2):
            row['id'] = bad
            self.assertFalse((await p.command('播放帕莎女孩', session='one'))['accepted'])
        row['id'] = 700
        self.host.results['songs'].append(dict(row, id=701))
        self.assertTrue((await p.command('播放帕莎女孩', session='one'))['followup'])
        self.host.results['songs'].pop()
        p.reset_turn()
        await p.command('播放晴空', session='one')
        self.assertTrue(p.playing)
        self.assertFalse((await p.command('播放帕莎女孩', session='one'))['accepted'])
        self.assertTrue(p.playing)
        self.assertFalse(self.host.casts)

    async def test_unique_full_homophone_casts_once_without_confirmation(self):
        p = self.enable_cast()
        for phrase in ('播放怕莎女孩。', '播放郝凡的帕沙女孩', '播放帕沙女孩'):
            with self.subTest(phrase=phrase):
                reply = await p.command(phrase, session='one')
                self.assertTrue(reply['accepted'])
                self.assertEqual(reply['say'], '为你播放“好烦”的“帕莎女孩”。')
                self.assertFalse(p.awaiting())
        self.assertEqual([c['id'] for c in self.host.casts], [701] * 3)
        self.assertEqual(len(self.host.queries), 3)

    async def test_synced_homophone_preserves_spoken_artist_and_rechecks_live_id(self):
        self.host.songs[2] = song(3, '帕莎女孩', '好烦', NETEASE)
        p = self.enable_cast()
        self.assertEqual(self.lib.find('怕莎女孩').source, 'netease')
        self.host.results['songs'].append(dict(id=702, title='帕莎女孩', artist='别人'))
        self.assertTrue((await p.command('播放怕莎女孩', session='one'))['followup'])
        self.assertFalse(self.host.casts)
        p.reset_turn()
        reply = await p.command('播放郝凡的帕沙女孩', session='two')
        self.assertTrue(reply['accepted'])
        self.assertEqual([c['id'] for c in self.host.casts], [701])
        self.assertEqual([q['keyword'] for q in self.host.queries], ['帕莎女孩 好烦'] * 2)

    async def test_homophone_does_not_guess_artist_recording_or_syllable_breaks(self):
        p = self.enable_cast()
        row = self.host.results['songs'][1]
        for other in (dict(row, id=702), dict(id=703, title='帕莎女孩', artist='别人')):
            self.host.results['songs'] = [row, other]
            reply = await p.command('播放怕莎女孩', session='one')
            self.assertIn('多个', reply['say'])
            p.reset_turn()
        # Both keys concatenate to 'xian', but the spoken syllables differ.
        self.host.results['songs'] = [dict(id=704, title='先', artist='别人')]
        self.assertTrue((await p.command('播放西安', session='one'))['followup'])
        self.assertFalse(self.host.casts)

    async def test_cast_confirmation_rechecks_id_and_session(self):
        p = self.enable_cast()
        self.host.results['songs'][1]['title'] = '帕莎女孩 (Live)'
        phrase = '播放好烦的帕沙女孩'
        question = await p.command(phrase, session='one')
        self.assertTrue(question['followup'])
        self.assertEqual(question['say'], '是否播放“好烦”的“帕莎女孩 (Live)”？')
        await p.command('确认播放', session='two')
        await p.command(phrase, session='one')
        self.host.results['songs'][1]['id'] = 702
        self.assertIn('变化', (await p.command('确认播放', session='one'))['say'])
        self.assertFalse(self.host.casts)
        await p.command(phrase, session='one')
        self.assertTrue((await p.command('确认。', session='one'))['accepted'])
        self.assertEqual(self.host.casts[0]['id'], 702)

    async def test_cast_failure_no_redirect_retry_or_private_details(self):
        p = self.enable_cast()
        for code, accepted in ((401, False), (403, False), (302, True), (500, True), (200, 'false'), (200, False)):
            self.host.cast_status = code
            self.host.cast_result = {'accepted': accepted, 'error': 'private'}
            reply = await p.command('播放帕莎女孩', session='one')
            self.assertNotIn('private', str(reply))
            self.assertFalse(reply['accepted'])
        self.assertEqual(len(self.host.casts), 6)
        self.assertFalse(any('must-not-follow' in path for _, path in self.host.calls))
        with patch.object(self.lib.client, 'send_to_speaker', side_effect=requests.Timeout('private')) as send:
            reply = await p.command('播放帕莎女孩', session='one')
            self.assertNotIn('private', str(reply))
            send.assert_called_once()

    async def test_live_search_requires_confirmed_miss_and_music_intent(self):
        self.host.songs.extend([song(8, "远方", "另一位", NETEASE), dict(song(9, "不支持"), format="wma")])
        self.enable_live(synced=3)
        for query, kind in (("", "all"), ("林雪", "artist"), ("不支持", "unsupported"),
                            ("星河", "ambiguous"), ("远方", "ambiguous")):
            self.assertEqual(self.service.search(query)["kind"], kind)
        for text in ("换个灯光", "放假了吗", "来点甜品", "播放新闻", "曲库有多少首歌", "有没有帕莎女孩这首歌"):
            await self.service.player.command(text)
        for query in ("https://example.invalid/test", "D:\\private\\song", "a@b.example", "长" * 101):
            self.assertIn("notice", self.service.search(query))
        self.host.fail_page = True
        self.service.rescan()
        self.assertIn("同步失败", self.service.search("帕莎女孩")["notice"])
        self.assertFalse(self.host.queries)
        self.assertFalse(self.scripts)

    async def test_live_ranking_versions_participants_and_empty_results(self):
        self.enable_live()
        self.host.results = {"songs": [{"title": "帕莎女孩 (Live)", "artist": "好烦"}]}
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "none")
        self.assertEqual(self.service.search("好烦的帕莎女孩现场版")["source"], "netease_live")
        self.host.results = {"songs": [{"title": "帕莎女孩", "artists": [{"name": "好烦"}, {"name": "小青"}]},
                                       {"title": "帕莎女孩", "artist": "小红"}]}
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "ambiguous")
        self.assertEqual(self.service.search("小青的帕沙女孩")["score"], 0.97)
        self.assertEqual(self.service.search("林雪的帕莎女孩")["kind"], "none")
        self.host.results = {"songs": []}
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "none")

    async def test_live_failures_are_not_misses(self):
        self.enable_live()
        self.host.results = {"error": "private-upstream-details"}
        for status in (401, 403, 503, 200):
            self.host.search_status = status
            reply = await self.service.player.command("播放帕莎女孩")
            self.assertTrue(reply["handled"])
            self.assertFalse(reply["playable"])
            self.assertEqual(reply["kind"], "unavailable")
            self.assertNotIn("private", str(reply))
            if status in (401, 403):
                self.assertIn("授权", reply["say"])
        self.host.results = {"songs": [None]}
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "unavailable")
        self.host.redirect = True
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "unavailable")
        self.assertFalse(any("must-not-follow" in path for _, path in self.host.calls))
        with patch.object(self.lib.client, "search_songs", side_effect=requests.Timeout("private")):
            result = self.service.search("测试超时")
            self.assertEqual(result["kind"], "unavailable")
            self.assertNotIn("private", str(result))
        self.assertFalse(self.scripts)

    async def test_simultaneous_voice_and_tool_share_one_search_without_blocking_loop(self):
        self.enable_live()
        started, release, joined = threading.Event(), threading.Event(), threading.Event()
        original = self.lib.client.search_songs

        def delayed(keyword):
            started.set()
            if not release.wait(3):
                raise requests.Timeout()
            return original(keyword)

        with patch.object(self.lib.client, "search_songs", side_effect=delayed):
            voice = asyncio.create_task(self.service.player.command("我想听帕莎女孩"))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                pending = self.lib._pending["帕莎女孩"]
                wait = pending.result

                def signal_wait(*args, **kwargs):
                    joined.set()
                    return wait(*args, **kwargs)

                with patch.object(pending, "result", side_effect=signal_wait):
                    tool = asyncio.create_task(asyncio.to_thread(self.service.search, "帕莎女孩"))
                    self.assertTrue(await asyncio.to_thread(joined.wait, 1))
                    self.assertEqual(self.service.search("晴空")["source"], "local")
            finally:
                release.set()
            self.assertEqual((await voice)["source"], "netease_live")
            self.assertEqual((await tool)["source"], "netease_live")
        self.assertEqual(len(self.host.queries), 1)

    async def start(self):
        await self.service.player.command("播放林雪的晴空")
        script = self.scripts[-1]
        self.assertNotIn("test-only", script)
        return re.search(r"http://[^\s']+", script).group()

    async def fetch(self, url, method="GET", **headers):
        def request():
            with requests.Session() as session:
                session.trust_env = False
                return session.request(method, url, headers=headers, timeout=3)
        return await asyncio.to_thread(request)

    async def test_ogg_and_aac_playback_types(self):
        for ext in ('ogg', 'aac'):
            with self.subTest(ext=ext):
                self.host.songs[0]['format'] = ext.upper()
                await asyncio.to_thread(self.lib.scan)
                url = await self.start()
                self.assertIn('1.' + ext + '?', url)
                response = await self.fetch(url, Range='bytes=2-5')
                self.assertEqual((response.status_code, response.content), (206, b'2345'))
                self.assertEqual(response.headers['Content-Type'], 'audio/' + ext)
                await self.service.player.stop()

    async def test_ticket_head_range_and_cancellation(self):
        url = await self.start()
        self.assertEqual((await self.fetch(url.split("?")[0])).status_code, 404)
        self.assertEqual((await self.fetch(url.replace("1.mp3", "3.mp3"))).status_code, 404)
        self.assertEqual((await self.fetch(url, "HEAD")).headers["Content-Length"], "10")
        self.assertEqual((await self.fetch(url)).content, b"0123456789")
        part = await self.fetch(url, Range="bytes=2-5")
        self.assertEqual((part.status_code, part.content), (206, b"2345"))
        self.assertEqual(part.headers["Content-Range"], "bytes 2-5/10")
        self.assertEqual((await self.fetch(url, Range="bytes=10-")).status_code, 416)
        await self.service.player.stop()
        self.assertEqual((await self.fetch(url)).status_code, 404)

    async def test_expired_ticket_is_not_forwarded(self):
        url = await self.start()
        self.service.player.clock = lambda: 10**15
        self.assertEqual((await self.fetch(url)).status_code, 404)
        self.assertEqual(len(self.host.calls), 2)

    async def test_unique_live_tag_is_a_home_hit_without_network(self):
        self.host.songs += [song(8, '改变自己 (Live)', '王力宏'), song(9, '改变自己', '王力宏', NETEASE)]
        self.enable_live(synced=3)
        with patch('xiaozhi.services.audio.health.HEALTH.emit') as emit:
            result = self.service.search('王力宏的改变自己')
            self.assertEqual((result['kind'], result['source'], result['method']), ('track', 'local', 'version'))
            self.assertEqual((result['base_title'], result['version']), ('改变自己', 'live'))
            self.assertEqual(result['title'], '改变自己 (Live)')
            self.assertEqual([step['stage'] for step in result['stages']], ['home'])
            emit.assert_called_once_with('music_lookup', stages=result['stages'])
            self.assertNotIn('改变自己', str(emit.call_args))
            with patch.object(self.service.player, 'play_found', return_value={'handled': True}) as play:
                await self.service.player.command('请播放王力宏的改变自己')
                self.assertEqual(play.await_args.args[0].tracks[0].id, '8')
        self.assertEqual(self.lib.find('王力宏的改变自己现场版').method, 'exact')
        self.assertEqual(self.lib.find('王力红的改变自己').method, 'phonetic_version')
        self.assertFalse(self.host.queries)
        self.assertFalse(self.scripts)

    def test_prefer_plain_then_studio_and_honor_explicit_versions(self):
        self.host.songs.extend([song(8, '山海 (Live)'), song(9, '山海（录音室版）')])
        self.lib.scan()
        self.assertEqual(self.lib.find('林雪的山海').tracks[0].id, '9')
        self.host.songs.append(song(10, '山海'))
        self.lib.scan()
        self.assertEqual(self.lib.find('林雪的山海').tracks[0].id, '10')
        self.assertEqual(self.lib.find('林雪的山海演唱会版').tracks[0].id, '8')
        self.assertEqual(self.lib.find('林雪的星河现场版').kind, 'none')
        self.assertEqual(self.lib.find('林雪的星河现场版').stages[0]['reason'], 'version')

    def test_distinct_albums_and_special_versions_do_not_auto_play(self):
        self.host.songs.extend([dict(song(8, '山海 (Live)'), album='甲'), dict(song(9, '山海 (Live)'), album='乙')])
        for n, tag in enumerate(['伴奏', '翻唱', 'DJ', '串烧', '纯音乐', 'Remix', 'Cover', '翻唱 Live'], 10):
            self.host.songs.append(dict(song(n, f'特别曲目{n} ({tag})'), file_path=f'林雪 - 特别曲目{n}.mp3'))
        self.lib.scan()
        self.assertEqual(self.lib.find('林雪的山海').kind, 'ambiguous')
        for n in range(10, 18):
            self.assertEqual(self.lib.find(f'林雪的特别曲目{n}').kind, 'none')
        self.assertEqual(self.lib.find('另一位的山海').stages[0]['reason'], 'artist')

    def test_file_alias_requires_artist_and_never_changes_media_identity(self):
        self.host.songs[0].update(file_path=r'D:\private\01. 林雪 - 云端.flac', format='flac')
        self.host.songs.append(dict(song(8, '别名'), file_path=r'D:\private\其他人 - 错歌.mp3'))
        self.lib.scan()
        found = self.lib.find('林雪的云端')
        self.assertEqual((found.method, found.tracks[0].id), ('filename', '1'))
        self.assertEqual(found.tracks[0].title, '晴空')
        self.assertEqual(self.lib.find('云端').kind, 'none')
        self.assertEqual(self.lib.find('林雪的错歌').kind, 'none')
        self.assertNotIn('private', str(self.service.search('林雪的云端')))
        self.assertNotIn('private', str(found.tracks))
        self.assertEqual(self.lib._track_from_row(self.host.songs[0]), found.tracks[0])

    async def test_layer_trace_and_online_fallback_only_return_metadata(self):
        self.enable_live()
        self.host.results = {'songs': [{'title': '山海 (Live)', 'artist': '林雪'}, {'title': '山海', 'artist': '其他'}]}
        result = self.service.search('林雪的山海')
        self.assertEqual([step['stage'] for step in result['stages']], ['home', 'netease', 'netease_live'])
        self.assertEqual(result['stages'][-1]['returned'], 2)
        self.assertEqual((result['kind'], result['method'], result['playable']), ('metadata', 'version', False))
        self.assertFalse(self.service.player.queue)
        self.assertNotIn('live:0', self.lib.by_id)
        self.host.results = {'songs': []}
        self.assertEqual(self.service.search('另一首')['stages'][-1]['reason'], 'empty')
        self.host.search_status = 401
        self.assertEqual(self.service.search('失败测试')['stages'][-1]['outcome'], 'denied')
        self.assertEqual(len(self.service.search('林雪的远方')['stages']), 2)

    async def test_dictionary_local_first_and_online_metadata_only(self):
        self.settings.voice_recovery = True
        self.settings.title_corrections = {'怕伤女孩': '帕莎女孩', '派摄女孩': '帕莎女孩', '晴空': '星河'}
        self.enable_live()
        p = self.service.player
        self.assertEqual(self.service.search('晴空')['source'], 'local')
        for text in ('播放怕伤女孩', '播放派摄女孩'):
            reply = await p.command(text, session='A')
            self.assertEqual(reply['kind'], 'metadata')
            self.assertTrue(reply['end'])
            self.assertFalse(reply['playable'])
        self.assertEqual([item['keyword'] for item in self.host.queries], ['帕莎女孩'] * 2)
        self.assertFalse(self.scripts)
        self.assertFalse(p.queue)

    async def test_home_qualifier_and_repeated_request_start_only_one_track(self):
        self.host.songs.append(dict(song(11, '木兰志', ''), format='flac'))
        player = self.enable_cast()
        for phrase in ('播放家庭曲库中的木兰志。', '从本地曲库里播放木兰志', '播放曲库里面的木兰志',
                       '播放家庭曲库中的木兰志。播放家庭曲库中的木兰志。', '播放木兰志播放木兰志'):
            preview = self.service.simulate(phrase)
            self.assertEqual((preview['query'], preview['title'], preview['source']), ('木兰志', '木兰志', 'local'))
            self.assertEqual([s['stage'] for s in preview['stages']], ['home'])
        with patch.object(player, 'play', new_callable=AsyncMock) as play:
            result = await player.command('播放家庭曲库中的木兰志，播放木兰志。', session='one')
            self.assertIn('木兰志', result['say'])
            play.assert_awaited_once_with([self.lib.by_id['11']], single_request=True)
        self.assertFalse(self.host.queries or self.host.casts)

    async def test_home_miss_never_sends_to_online_or_model_even_on_followup(self):
        self.settings.rewrite_song = Mock()
        player = self.enable_cast()
        for title in ('远方', '怕伤女孩', '深夜火车', '林雪的星河现场版'):
            preview = self.service.simulate('播放家庭曲库中的' + title)
            self.assertEqual([s['stage'] for s in preview['stages']], ['home'])
            reply = await player.command('播放曲库里的' + title, session='one')
            self.assertIn('家庭曲库', reply['say'])
            await player.command('歌名是帕莎女孩', session='one')
        await player.command('播放家庭曲库里的深夜火车', session='one')
        await player.command('播放帕莎女孩', session='one')
        self.settings.rewrite_song.assert_not_called()
        self.assertFalse(self.host.queries or self.host.casts or self.scripts)

    async def test_short_or_partly_repeated_title_requires_confirmation(self):
        self.host.songs.append(song(11, '木兰志', ''))
        player = self.enable_cast()
        for phrase in ('播放木兰', '播放木兰志播放木兰。', '播放木兰，播放家庭曲库中的木兰志'):
            preview = self.service.simulate(phrase)
            self.assertIn('确认', preview['result'])
            self.assertEqual(preview['title'], '木兰志')
            reply = await player.command(phrase, session='one')
            self.assertEqual(reply['say'], '是否播放“木兰志”？')
            self.assertFalse(player.playing)
            await player.command('取消', session='one')
        self.assertEqual(self.service.simulate('播放木兰')['correction'], 'prefix')
        await player.command('播放木兰', session='one')
        reply = await player.command('播放家庭曲库中的木兰志', session='one')
        self.assertTrue(reply['followup'])
        self.assertFalse(self.host.queries or self.host.casts or self.scripts)
        await player.command('确认播放', session='one')
        self.assertEqual(player.current.id, '11')

    async def test_prefix_guardrails_and_conflicting_repetitions(self):
        self.host.songs.extend([song(11, '木兰志'), song(12, '木兰诗'), song(13, '晴空下'), song(14, '远方人')])
        player = self.enable_cast()
        self.assertEqual(self.service.simulate('播放晴空')['title'], '晴空')
        self.assertEqual(self.service.simulate('播放远方')['source'], 'netease')
        reply = await player.command('播放木兰志播放星河', session='one')
        self.assertIn('两个', reply['say'])
        self.assertFalse(self.host.queries or self.host.casts or self.scripts)
        self.assertFalse(self.service.simulate('播放家庭曲库里的木兰')['correction'])
        self.host.songs = [row for row in self.host.songs if row['title'] != '木兰诗']
        self.lib.scan()
        self.assertEqual(self.service.simulate('播放木兰')['corrected'], '木兰志')
        self.service.simulate('用网易云播放木兰')
        self.assertEqual([item['keyword'] for item in self.host.queries], ['木兰'])
        await player.command('播放木兰', session='one')
        self.lib.stale = True
        self.assertIn('变化', (await player.command('确认', session='one'))['say'])
        self.assertFalse(self.host.casts or self.scripts)

    async def test_clipped_repeat_cannot_choose_a_missing_song_or_an_artist(self):
        player = self.enable_cast()
        for text in ('播放晴空下播放晴空', '播放林雪播放林雪山'):
            self.assertIn('没听清', self.service.simulate(text)['result'])
            reply = await player.command(text, session='one')
            self.assertIn('没听清', reply['say'])
        self.assertFalse(self.host.queries or self.host.casts or self.scripts or player.pending)

    async def test_near_suggestion_requires_confirmation_and_recheck(self):
        self.settings.voice_recovery = True
        self.host.songs.append(song(10, '帕莎女孩'))
        self.lib.scan()
        p = self.service.player
        for request in ('播放怕伤女孩', '播放派摄女孩', '播放林雪的帕沙女海'):
            result = await p.command(request, session='one')
            self.assertTrue(result.get('followup'), request)
            self.assertFalse(p.playing)
        self.assertFalse((await p.command('确认播放', session='two'))['handled'])
        await p.command('播放怕伤女孩', session='one')
        self.lib.stale = True
        self.assertIn('变化', (await p.command('确认播放', session='one'))['say'])
        self.lib.stale = False
        self.assertFalse(self.scripts)
        await p.command('播放怕伤女孩', session='one')
        await p.command('确认播放', session='one')
        self.assertTrue(p.playing)
        self.assertEqual(p.current.id, '10')
        await p.command('天猫精灵，关机。', ('天猫精灵',), session='one')
        self.assertFalse(p.playing)
        self.assertIn('killall xqmusic', self.scripts[-1])
        self.assertFalse((await p.command('电脑关机'))['handled'])

    async def test_followup_expires_and_ignores_unrelated_text(self):
        self.settings.voice_recovery = True
        self.enable_live()
        p = self.service.player
        p.clock = lambda: 1
        r = await p.command('播放不存在的歌名', session='A')
        self.assertTrue(r['followup'])
        p.clock = lambda: 22
        self.assertFalse((await p.command('晴空', session='A'))['handled'])
        await p.command('播放不存在的歌名', session='A')
        self.assertFalse((await p.command('今天天气怎么样', session='A'))['handled'])
        self.assertEqual(len(self.host.queries), 2)
        await p.command('播放星河', session='A')
        result = await p.command('歌手是林雪', session='A')
        self.assertTrue(result['followup'])
        self.assertEqual(result['say'], '是否播放“林雪”的“星河”？')
        await p.command('取消', session='A')
        self.assertFalse(p.awaiting())
        self.assertFalse(self.scripts)

    async def test_lyrics_use_original_clue_and_confirm_exact_home_track(self):
        text = '你好小七，有首歌是这么唱的，纸风筝追着蓝色的月亮。'
        rewrite = Mock(return_value=dict(keyword='晴空 林雪', title='晴空', artist='林雪'))
        self.settings.rewrite_song = rewrite
        player = self.enable_cast()
        self.assertIn('歌词', self.service.simulate(text)['result'])
        await player.command(text)
        rewrite.assert_not_called()
        result = await player.command(text, session='one')
        rewrite.assert_called_once_with(text)
        self.assertEqual(result['say'], '是否播放“林雪”的“晴空”？')
        self.assertFalse(self.host.queries or self.host.casts or self.scripts)
        await player.command('确认播放', session='one')
        self.assertEqual(player.current.title, '晴空')
        self.assertEqual(rewrite.call_count, 1)

    async def test_lyric_search_never_sends_the_line_to_the_music_plugin(self):
        text = '歌词好像是纸风筝追着蓝色的月亮，叫什么歌？'
        rewrite = Mock(return_value=dict(keyword='女孩 另一个人', title='女孩', artist='另一个人'))
        self.settings.rewrite_song = rewrite
        player = self.enable_cast()
        self.host.results['songs'][0]['id'] = 31
        question = await player.command(text, session='A')
        self.assertEqual(question['say'], '是否播放“另一个人”的“女孩”？')
        self.assertEqual([q['keyword'] for q in self.host.queries], ['女孩 另一个人'])
        await player.command('取消', session='A')
        self.assertFalse(player.awaiting() or self.host.casts or self.scripts)

    async def test_lyrics_require_opt_in_and_explicit_followup(self):
        text = '歌词是纸风筝追着月亮'
        player = self.enable_cast()
        self.assertIn('结构化搜索改写', (await player.command(text, session='A'))['say'])
        rewrite = Mock(return_value=None)
        self.settings.rewrite_song = self.lib.rewrite_song = rewrite
        for request in ('播放家庭曲库里的' + text, '歌词是月亮', '我记不得歌名了'):
            await player.command(request, session='A')
        self.assertTrue(player.awaiting())
        await player.command('纸风筝追着月亮', session='A')
        rewrite.assert_not_called()
        result = await player.command(text, session='A')
        self.assertTrue(result['followup'])
        self.assertIn('歌词', result['say'])
        rewrite.return_value = dict(keyword='纸风筝追着月亮 林雪', title='纸风筝追着月亮', artist='林雪')
        self.assertTrue((await player.command(text, session='A'))['end'])
        self.assertFalse(player.awaiting() or self.host.queries or self.host.casts or self.scripts)

    async def test_rewrite_artist_miss_needs_exact_identity_after_retry(self):
        from unittest.mock import Mock
        text = '播放王力哄的改变自己'
        def suggest(original):
            self.host.results['songs'] = [dict(title='改变自己', artist='王力宏', id=81)]
            return dict(keyword='改变自己 王力宏', title='改变自己', artist='王力宏')
        self.settings.rewrite_song = Mock(side_effect=suggest)
        player = self.enable_cast()
        self.host.results['songs'] = [dict(title='改变自己', artist='其他歌手', id=12)]
        result = await player.command(text, session='A')
        self.settings.rewrite_song.assert_called_once_with(text)
        self.assertEqual(result['say'], '是否播放“王力宏”的“改变自己”？')
        self.assertTrue(result['followup'])
        self.assertFalse(self.host.casts)
        await player.command('取消', session='A')
        self.assertFalse(player.awaiting())

    async def test_rewrite_superseded_turn_does_not_search_or_confirm(self):
        started, release = threading.Event(), threading.Event()
        def rewrite(text):
            started.set()
            release.wait(3)
            return dict(keyword='Hello Adele', title='Hello', artist='Adele')
        self.settings.rewrite_song = rewrite
        player = self.enable_cast()
        job = asyncio.create_task(player.command('播放阿黛尔的哈喽', session='A'))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            await player.command('今天是什么天气', session='A')
        finally:
            release.set()
        self.assertEqual((await job)['say'], '')
        self.assertEqual([q['keyword'] for q in self.host.queries], ['阿黛尔的哈喽'])
        self.assertFalse(player.awaiting() or self.host.casts or self.scripts)

    async def test_structured_rewrite_transliteration_and_cast_confirmation(self):
        from unittest.mock import Mock
        text = '请播放阿黛尔的哈喽'
        rewrite = Mock(return_value=dict(keyword='Hello Adele', title='Hello', artist='Adele'))
        self.settings.rewrite_song = rewrite
        player = self.enable_cast()
        self.host.results['songs'] = [dict(title='Hello', artist='Adele', id=883)]
        trace = {}
        result = await player.command(text, session='A', trace=trace)
        rewrite.assert_called_once_with(text)
        self.assertTrue(result['followup'])
        self.assertIn('Adele', result['say'])
        self.assertEqual(trace['correction'], 'rewrite')
        self.assertEqual(trace['corrected'], 'Hello Adele')
        self.assertEqual([q['keyword'] for q in self.host.queries], ['阿黛尔的哈喽', 'Hello Adele'])
        self.assertFalse(self.host.casts)
        self.host.results['songs'][0]['id'] = 884
        await player.command('确认播放', session='A')
        self.assertFalse(self.host.casts)
        await player.command(text, session='A')
        self.assertTrue((await player.command('确认播放', session='A'))['accepted'])
        self.assertEqual(rewrite.call_count, 2)
        self.assertEqual([c['id'] for c in self.host.casts], [884])
        self.assertFalse(self.scripts)

    async def test_structured_soundtrack_home_only_needs_confirmation(self):
        from unittest.mock import Mock
        text = '播放电影星空之旅的主题曲'
        rewrite = Mock(return_value=dict(keyword='晴空 林雪', title='晴空', artist='林雪'))
        self.settings.voice_recovery = True
        self.settings.rewrite_song = self.lib.rewrite_song = rewrite
        player = self.service.player
        self.assertFalse((await player.command('播放电影星空之旅', session='A'))['handled'])
        self.assertFalse((await player.command('播放电影是什么主题曲', session='A'))['handled'])
        self.service.simulate(text)
        rewrite.assert_not_called()
        result = await player.command(text, session='A')
        rewrite.assert_called_once_with(text)
        self.assertEqual(result['say'], '是否播放“林雪”的“晴空”？')
        self.assertTrue(result['followup'])
        self.assertFalse(self.scripts or self.host.queries)
        await player.command('取消', session='A')
        self.assertFalse(player.awaiting())
        self.assertFalse(self.scripts)

    async def test_structured_rewrite_rechecks_artist_version_and_ambiguity(self):
        from unittest.mock import Mock
        rewrite = Mock(return_value=dict(keyword='青花瓷 周杰伦', title='青花瓷', artist='周杰伦'))
        self.settings.rewrite_song = rewrite
        player = self.enable_cast()
        for rows in ([dict(title='青花瓷 (Live)', artist='周杰伦', id=10)],
                     [dict(title='青花瓷', artist='其他人', id=11)],
                     [dict(title='青花瓷', artist='周杰伦', id=i) for i in (12, 13)], []):
            self.host.results['songs'] = rows
            await player.command('播放青花池', session='A')
            self.assertFalse(player.pending and player.pending[3])
            await player.command('取消', session='A')
        self.assertEqual(rewrite.call_count, 4)
        self.host.results['songs'] = [dict(title='青花瓷', artist='周杰伦', id=12)]
        await player.command('播放林雪的青花瓷', session='A')
        self.assertFalse(player.pending and player.pending[3])
        self.assertFalse(self.host.casts or self.scripts)

    async def test_structured_rewrite_skips_nonvoice_conflicts_and_failures(self):
        from unittest.mock import Mock
        rewrite = Mock(return_value=None)
        self.settings.rewrite_song = rewrite
        player = self.enable_cast()
        await player.command('播放陌生歌名')
        self.service.search('陌生歌名')
        self.service.simulate('播放陌生歌名')
        for text in ('播放星河', '播放不存在的伴奏', '播放未知歌手的歌曲', '播放蓝色梦境现场版'):
            await player.command(text, session='A')
            player.reset_turn()
        self.host.search_status = 503
        await player.command('播放陌生歌名', session='A')
        rewrite.assert_not_called()
        self.assertFalse(self.host.casts or self.scripts)

    async def test_model_homophone_is_searched_then_confirmed_never_cast_blindly(self):
        player = self.enable_cast()
        self.host.results['songs'] = []
        def suggest(title):
            self.host.results['songs'] = [dict(title='七里香', artist='测试', id=706)]
            return '七里香'
        with patch.object(self.lib, 'suggest_title', side_effect=suggest):
            result = await player.command('播放七里乡', session='one')
            self.assertTrue(result['followup'])
            self.assertEqual([q['keyword'] for q in self.host.queries], ['七里乡', '七里香'])
            self.assertFalse(self.host.casts)
            self.assertTrue((await player.command('确认播放', session='one'))['accepted'])
        self.assertEqual([c['id'] for c in self.host.casts], [706])

    async def test_model_guesses_must_be_near_and_rechecked(self):
        self.settings.voice_recovery = True
        self.enable_live()
        p = self.service.player
        with patch.object(self.lib, 'suggest_title', return_value='帕莎女孩') as spell:
            result = await p.command('播放怕伤女孩', session='A')
            self.assertEqual(result['kind'], 'metadata')
            spell.assert_called_once_with('怕伤女孩')
            self.assertEqual([item['keyword'] for item in self.host.queries], ['怕伤女孩', '帕莎女孩'])
            spell.return_value = '晴空'
            self.assertTrue((await p.command('播放深夜火车', session='A'))['followup'])
            self.assertNotIn('晴空', str(self.host.queries))
            self.assertFalse(self.scripts)
            spell.reset_mock()
            await p.command('播放钢琴伴奏', session='A')
            await p.command('播放怕伤女孩')
            self.service.search('怕伤女孩')
            spell.assert_not_called()

    def test_unsupported_home_recording_is_not_a_miss(self):
        self.host.songs[0]["format"] = "wma"
        self.lib.scan()
        found = self.service.search("晴空")
        self.assertEqual(found["kind"], "unsupported")
        self.assertFalse(found["playable"])
        self.assertNotIn("1", self.lib.by_id)

    async def test_redirect_and_changed_source_fail_closed(self):
        url = await self.start()
        self.host.redirect = True
        self.assertEqual((await self.fetch(url)).status_code, 502)
        self.assertFalse(any("must-not-follow" in path for _, path in self.host.calls))
        self.host.redirect = False
        self.host.songs[0] = song(1, "晴空", plugin=NETEASE)
        self.assertEqual((await self.fetch(url)).status_code, 502)
        self.assertFalse(self.host.calls[-1][1].endswith("/play"))
