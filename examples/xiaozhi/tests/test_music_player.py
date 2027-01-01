import asyncio
import json
import os
import re
import tempfile
import unittest
import urllib.request
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import xiaozhi.event as event_module
from xiaozhi.event import Step
from xiaozhi.services.native_turn import NativeTurn
from xiaozhi.services.audio.kws import _KWS
from xiaozhi.services.music import MusicService
from xiaozhi.services.music.player import PLAYBACK_STALE_S, WAIT_S, MusicPlayer, MusicSettings, softvol
from xiaozhi.services.music.server import byte_range, track_span
from xiaozhi.services.protocols.typing import DeviceState

try:
    from tests.test_music_library import library
except ImportError:  # run from inside tests/
    from test_music_library import library


class FakeSpeaker:
    """run_shell on the speaker: music processes that end when told to."""

    def __init__(self):
        self.scripts = []
        self.pid = 100
        self.ended = {}
        self.left = ""  # a song still playing from before a restart

        self.polls = []  # scripted replies before the final end notification
        self.media = '0'
        self.freeze_code = 0

    def end(self, pid):
        self.ended.setdefault(pid, asyncio.Event()).set()

    async def __call__(self, script, timeout=10000):
        self.scripts.append(script)
        if script == '/usr/bin/mphelper mute_stat':
            return SimpleNamespace(stdout=self.media, exit_code=0)
        if 'kill -STOP' in script:
            return SimpleNamespace(stdout='', exit_code=self.freeze_code)
        if "netstat" in script:
            return SimpleNamespace(stdout="192.168.5.10:4399\n", stderr="", exit_code=0)
        if "echo $! > pid" in script:
            self.pid += 1
            return SimpleNamespace(stdout=f"pid={self.pid}\n", stderr="", exit_code=0)
        if script.startswith("pidof"):
            return SimpleNamespace(stdout=self.left, stderr="", exit_code=0 if self.left else 1)
        if "kill -0" in script:
            if self.polls:
                clock, seconds, state = self.polls.pop(0)
                clock.now += seconds
                if state is None:
                    raise TimeoutError
                return SimpleNamespace(stdout=state, stderr="", exit_code=0)
            pid = int(re.search(r"kill -0 (\d+)", script).group(1))
            await self.ended.setdefault(pid, asyncio.Event()).wait()
            return SimpleNamespace(stdout="ended\n", stderr="", exit_code=0)
        return SimpleNamespace(stdout="", stderr="", exit_code=0)

    def started(self):
        return [s for s in self.scripts if "echo $! > pid" in s]

    def volumes(self):
        return [int(v) for s in self.scripts for v in re.findall(r"cset name=xqmusicvol (\d+)", s)]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class PlayerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.speaker = FakeSpeaker()
        self.clock = Clock()
        self.active = False
        self.player = MusicPlayer(library(), self.speaker, MusicSettings(enabled=True),
                                  session_active=lambda: self.active, clock=self.clock)
        patcher = patch("xiaozhi.services.music.player.HEALTH")
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        for task in list(self.player._tasks):
            task.cancel()
        await asyncio.gather(*self.player._tasks, return_exceptions=True)

    async def settle(self):
        for _ in range(20):
            await asyncio.sleep(0)

    async def test_play_a_song_from_the_bridge_at_full_music_volume(self):
        result = await self.player.command("播放梁静茹的勇气")
        self.assertEqual(result, {"handled": True, "say": "好的，梁静茹的勇气。", "end": True})
        script = self.speaker.started()[-1]
        track = self.player.current
        self.assertIn(f"http://192.168.5.10:4400/music/track/{track.id}.mp3", script)
        self.assertIn("cset name=xqmusicvol 255", script)
        self.assertIn("ALSA_CONFIG_PATH=/tmp/xq-music/alsa.conf ./xqmusic -f", script)
        self.assertIn("cp /usr/bin/miplayer xqmusic", script)  # a copy: killall miplayer spares it
        self.assertTrue(self.player.playing)

    async def test_requests_that_are_not_music_pass(self):
        for text in ["今天天气怎么样", "放假了吗", "暂停", "下一首", "这是什么歌", "继续"]:
            self.assertFalse((await self.player.command(text))["handled"], text)
        self.assertEqual(self.speaker.started(), [])

    async def test_shuffle_requires_a_request_not_a_mention(self):
        for text in ("天猫精灵", "不啊", "为什么随机播放", "不要随机播放", "是不是随机播放"):
            await self.player.command(text, names=("天猫精灵",))
        self.assertEqual(self.speaker.started(), [])
        await self.player.command("请随机播放")
        self.assertEqual(len(self.speaker.started()), 1)

    async def test_random_play_says_what_it_picked(self):
        for _ in range(10):  # the pick is random; songs with and without a singer
            result = await self.player.command("随便放一首歌")
            track = self.player.current
            expected = f"好的，先放{track.artist}的{track.title}。" if track.artist else f"好的，先放{track.title}。"
            self.assertEqual(result["say"], expected)

    async def test_questions_about_the_library(self):
        lib = self.player.library
        singers = {t.artist for t in lib.tracks if t.artist}
        result = await self.player.command("曲库里一共有多少首歌")
        self.assertEqual(result, {"handled": True, "end": False,
                                  "say": f"曲库里一共有{len(lib.tracks)}首歌，{len(singers)}位歌手。"})
        self.assertTrue((await self.player.command("有哪些歌手"))["say"].startswith(f"曲库里有{len(singers)}位歌手，歌比较多的有梁静茹"))
        self.assertEqual((await self.player.command("有没有梁静茹的歌"))["say"], "有，梁静茹的歌有3首。")
        self.assertEqual((await self.player.command("有没有偶阵雨这首歌"))["say"], "有，梁静茹的偶阵雨。")
        self.assertEqual((await self.player.command("有没有梁静茹的情歌"))["say"], "有梁静茹的歌，但没有情歌。")
        self.assertEqual((await self.player.command("有没有梁静茹的勇敢"))["say"], "有梁静茹的歌，但没有勇敢。")
        self.assertEqual((await self.player.command("有没有王菲的歌"))["say"], "曲库里没有王菲。")
        self.assertEqual((await self.player.command("刘德华有几首歌"))["say"], "有，刘德华的歌有2首。")
        self.assertFalse((await self.player.command("有没有下雨"))["handled"])
        self.assertEqual(self.speaker.started(), [])  # questions never start music

    async def test_album_of_the_song_playing(self):
        await self.player.command("播放梁静茹的偶阵雨")
        self.player.current.album = "爱久见人心"
        self.assertEqual((await self.player.command("这首歌是哪张专辑的"))["say"],
                         "这首是梁静茹的偶阵雨，出自爱久见人心。")

    async def test_strict_names_must_be_known(self):
        self.assertFalse((await self.player.command("放勇敢"))["handled"])
        self.assertTrue((await self.player.command("放周杰伦"))["handled"])

    async def test_not_found_keeps_listening(self):
        result = await self.player.command("我想听不存在的东西")
        self.assertEqual(result, {"handled": True, "say": "曲库里没找到不存在的东西。", "end": False})
        # "播放狂飙" without a song or singer may be a TV show: the model decides.
        self.assertFalse((await self.player.command("播放狂飙"))["handled"])
        result = await self.player.command("播放梁静茹的情歌")
        self.assertEqual(result["say"], "没找到情歌，先放梁静茹的歌。")

    async def native_wake(self, *, silent=False):
        await self.player.command('播放梁静茹的勇气')
        self.clock.now += 67
        pid = self.player.pid
        self.sound = None
        device = SimpleNamespace(output_times=lambda: (self.clock.now, self.sound))
        turn = NativeTurn('A', 6, self.clock)
        task = self.player.take_over(turn, lambda: True, device)
        await self.settle()
        self.assertFalse(self.player.playing)
        self.assertEqual(self.player.position, 67)
        self.assertTrue(any('kill -STOP' in s and f'p={pid}' in s for s in self.speaker.scripts))
        self.speaker.end(pid)  # a late end from the old watcher cannot advance the queue
        await self.settle()
        self.assertEqual(len(self.speaker.started()), 1)
        self.speaker.ended.pop(pid, None)
        self.clock.now += 1
        if not silent:
            turn.final('现在几点了')
        return turn, task

    async def test_native_short_answer_resumes_same_process_only_after_real_silence(self):
        turn, task = await self.native_wake()
        self.clock.now += 4  # delayed reply, not a reason to resume
        await asyncio.sleep(.2)
        self.assertFalse(self.player.playing)
        self.sound = self.clock.now
        self.clock.now += 1
        await asyncio.sleep(.2)
        self.assertFalse(self.player.playing)
        self.clock.now += 1
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.player.pid, self.speaker.pid)
        self.assertTrue(self.player.playing)
        self.assertEqual(self.player.elapsed(), 67)
        self.assertEqual(len(self.speaker.started()), 1)
        self.assertTrue(any('kill -CONT' in s for s in self.speaker.scripts))

    async def test_silent_native_wake_recovers_after_listen_deadline(self):
        turn, task = await self.native_wake(silent=True)
        self.clock.now += 8
        await asyncio.wait_for(task, 1)
        self.assertTrue(self.player.playing)

    async def test_native_media_or_ambiguous_state_never_restarts(self):
        for state in ('1', '2', 'unknown'):
            with self.subTest(state=state):
                turn, task = await self.native_wake()
                self.speaker.media = state
                self.sound = self.clock.now + 1
                self.clock.now += 4
                await asyncio.wait_for(task, 1)
                self.assertFalse(self.player.playing)
                self.assertIn('killall xqmusic', self.speaker.scripts[-1])
                self.assertFalse(any('kill -CONT' in s for s in self.speaker.scripts))
                self.speaker.scripts.clear()

    async def test_native_resume_revoked_by_stop_or_another_wake(self):
        for action in ('stop', 'new_wake', 'reconnect', 'new_track', 'media'):
            with self.subTest(action=action):
                turn, task = await self.native_wake()
                if action == 'stop':
                    await self.player.stop()
                elif action == 'new_wake':
                    self.player.reset_turn()
                elif action == 'new_track':
                    await self.player.play([self.player.current])
                elif action == 'media':
                    turn.blocked = True
                else:
                    self.player.speaker_changed()
                self.sound = self.clock.now + 1
                self.clock.now += 4
                await asyncio.wait_for(task, 1)
                self.assertEqual(self.player.playing, action == 'new_track')
                self.assertFalse(any('kill -CONT' in s for s in self.speaker.scripts))
                self.speaker.scripts.clear()

    async def test_late_voice_music_request_stays_blocked_until_new_bridge_input(self):
        blocked = True
        turn = NativeTurn('A', 5, self.clock)
        task = self.player.take_over(turn, lambda: True, None, lambda: blocked)
        await task  # no current song, but a previous lookup may still return
        for session in ('previous', ''):
            await self.player.command('播放梁静茹的勇气', session=session)
        self.assertFalse(self.speaker.started())
        blocked = False
        await self.player.command('播放梁静茹的勇气', session='new')
        self.assertTrue(self.player.playing)

    async def test_unconfirmed_native_pause_stops_only_home_player(self):
        self.speaker.freeze_code = 1
        turn, task = await self.native_wake()
        await task
        self.assertIn('killall xqmusic', self.speaker.scripts[-1])
        self.assertFalse(any('mphelper play' in s for s in self.speaker.scripts))

    async def test_stop_and_resume_an_mp3_where_it_was(self):
        await self.player.command("播放梁静茹的勇气")
        self.clock.now += 95
        result = await self.player.command("暂停")
        self.assertEqual(result, {"handled": True, "say": "", "end": True})
        self.assertFalse(self.player.playing)
        self.assertIn("killall xqmusic", self.speaker.scripts[-1])
        self.assertEqual(round(self.player.position), 95)
        await self.player.command("继续播放")
        self.assertIn("?start=95", self.speaker.started()[-1])
        self.assertTrue(self.player.playing)

    async def test_a_bare_stop_stops_music_left_over_from_a_restart(self):
        self.speaker.left = "2752\n"
        self.assertTrue((await self.player.command("暂停"))["handled"])
        self.assertIn("killall xqmusic", self.speaker.scripts[-1])

    async def test_a_bare_play_keeps_the_song_that_is_on(self):
        first_say = (await self.player.command("播放"))["say"]  # nothing yet: anything
        first = self.player.current
        self.assertEqual(first_say, f"好的，先放{first.artist}的{first.title}。" if first.artist
                         else f"好的，先放{first.title}。")
        self.assertEqual(await self.player.command("播放"), {"handled": True, "say": "", "end": True})
        self.assertIs(self.player.current, first)
        self.assertEqual(len(self.speaker.started()), 1)

    async def test_explicit_stop_works_even_when_nothing_plays(self):
        self.assertTrue((await self.player.command("暂停音乐"))["handled"])
        self.assertIn("killall xqmusic", self.speaker.scripts[-1])

    async def test_next_previous_and_what_is_playing(self):
        await self.player.command("放梁静茹的歌")
        first = self.player.current
        await self.player.command("下一首")
        self.assertIsNot(self.player.current, first)
        self.assertEqual(len(self.speaker.started()), 2)
        await self.player.command("上一首")
        self.assertIs(self.player.current, first)
        result = await self.player.command("这是什么歌")
        self.assertEqual(result["say"], f"这是{first.artist}的{first.title}。")

    async def finish_normally(self, seconds=200):
        # A healthy speaker confirms the song is running every WAIT_S seconds.
        polls, tail = divmod(seconds, WAIT_S)
        self.speaker.polls.extend([(self.clock, WAIT_S, "running")] * polls)
        self.speaker.polls.append((self.clock, tail, "ended"))
        await self.settle()

    async def test_stale_end_after_reconnect_needs_manual_resume(self):
        self.speaker.polls = [(self.clock, WAIT_S, "running"), (self.clock, 7 * 3600, "ended")]
        await self.player.command("播放梁静茹的勇气")
        first = self.player.current
        await self.settle()
        self.assertFalse(self.player.playing)
        self.assertIsNone(self.player.pid)
        self.assertIsNone(self.player._base_url)
        self.assertEqual(self.player.position, WAIT_S)
        self.assertIs(self.player.current, first)
        self.assertEqual(len(self.speaker.started()), 1)
        await self.player.command("继续播放")
        self.assertTrue(self.player.playing)
        self.assertIn(f"?start={WAIT_S}", self.speaker.started()[-1])

    async def test_repeated_link_failures_expire_even_without_reconnect(self):
        self.speaker.polls = [(self.clock, PLAYBACK_STALE_S / 3, None)] * 3
        self.player.settings.backend = "songloft"
        await self.player.play(self.player.library.tracks)
        self.assertIsNotNone(self.player.stream_ticket)
        with patch("xiaozhi.services.music.player.asyncio.sleep", new_callable=AsyncMock):
            await asyncio.gather(*self.player._tasks)
        self.assertIsNone(self.player.stream_ticket)
        self.assertFalse(self.player.playing)
        self.assertEqual(self.player.index, 0)
        self.assertEqual(len(self.speaker.started()), 1)

    async def test_short_link_failure_still_allows_normal_advance(self):
        self.speaker.polls = [(self.clock, 10, None), (self.clock, 5, "ended")]
        await self.player.command("放梁静茹的歌")
        with patch("xiaozhi.services.music.player.asyncio.sleep", new_callable=AsyncMock):
            await asyncio.gather(*self.player._tasks)
        self.assertTrue(self.player.playing)
        self.assertEqual(len(self.speaker.started()), 2)

    async def test_the_next_song_follows_when_one_ends(self):
        await self.player.command("放梁静茹的歌")
        first = self.player.current
        await self.finish_normally()
        self.assertEqual(len(self.speaker.started()), 2)
        self.assertIsNot(self.player.current, first)

    async def test_artist_mix_advances_then_stops_without_wrapping(self):
        player = self.player
        player.settings.backend = 'songloft'
        found = player.library.find('勇气')
        first, second = found.tracks[:2]
        found.tracks = [first]
        player.library.artist_mix = Mock(return_value=[second])
        await player.play_found(found)
        self.assertIs(player.current, first)
        await self.finish_normally()
        self.assertTrue(player.playing)
        self.assertIs(player.current, second)
        self.clock.now += 20
        self.speaker.end(player.pid)
        await self.settle()
        self.assertFalse(player.playing)
        self.assertIsNone(player.stream_ticket)
        self.assertEqual(len(self.speaker.started()), 2)

    async def test_disabled_autoplay_ends_single_song_but_keeps_explicit_repeat(self):
        player = self.player
        player.settings.music_autoplay = False
        await player.command('播放梁静茹的勇气')
        self.assertEqual(len(player.queue), 1)
        await self.finish_normally()
        self.assertFalse(player.playing)
        await player.resume()
        await player.command('单曲循环')
        await self.finish_normally()
        self.assertTrue(player.playing)
        self.assertEqual(len(self.speaker.started()), 3)

    async def test_single_request_finishes_unless_repeat_one(self):
        self.player.settings.voice_recovery = True
        # The folder backend builds a longer queue. Songloft gives the player one track.
        await self.player.play([self.player.library.tracks[0]])
        self.assertEqual(len(self.player.queue), 1)
        await self.finish_normally()
        self.assertFalse(self.player.playing)
        self.assertEqual(len(self.speaker.started()), 1)
        await self.player.command('继续播放')
        await self.player.command('单曲循环')
        await self.finish_normally()
        self.assertTrue(self.player.playing)
        self.assertEqual(len(self.speaker.started()), 3)

    async def test_repeat_one_plays_the_same_song_again(self):
        await self.player.command("放梁静茹的歌")
        await self.player.command("单曲循环")
        first = self.player.current
        await self.finish_normally()
        self.assertIs(self.player.current, first)
        self.assertEqual(len(self.speaker.started()), 2)

    async def test_songs_that_fail_at_once_are_skipped_then_given_up(self):
        await self.player.command("放梁静茹的歌")
        for _ in range(3):
            self.speaker.end(self.player.pid)
            await self.settle()
        self.assertFalse(self.player.playing)
        self.assertEqual(len(self.speaker.started()), 3)

    async def test_failed_home_stop_does_not_claim_success_or_forget_player(self):
        self.player.playing = True
        self.player.pid = 101
        self.player.started_at = self.clock()
        for failure in [SimpleNamespace(exit_code=1), TimeoutError()]:
            with patch.object(self.player, 'run_shell', new=AsyncMock(side_effect=[failure])):
                result = await self.player.command('停止播放')
                self.assertIn('没有响应', result['say'])
                self.assertTrue(self.player.playing)
                self.assertEqual(self.player.pid, 101)

    async def test_ducking_turns_down_only_the_music(self):
        await self.player.command("播放梁静茹的勇气")
        await self.player.duck()
        self.assertEqual(self.speaker.volumes()[-1], softvol(20))
        self.assertEqual(softvol(20), 155)
        # A song started while ducked starts quiet.
        await self.player.command("下一首")
        self.assertIn(f"cset name=xqmusicvol {softvol(20)}", self.speaker.started()[-1])
        await self.player.unduck()
        self.assertEqual(self.speaker.volumes()[-1], 255)
        self.assertFalse(self.player.ducked)

    async def test_listening_reapplies_quiet_level_without_ramping_up(self):
        self.player.settings.music_db = 10
        self.player.settings.duck_db = 45
        self.player.playing = True
        self.active = True
        await self.player.duck()
        await self.player.duck()
        await self.player.unduck()  # A late exit must not raise the volume.
        self.assertEqual(self.speaker.volumes(), [softvol(55), softvol(55)])
        self.active = False
        await self.player.unduck()
        self.assertEqual(self.speaker.volumes()[-1], softvol(10))

    async def test_queued_restore_checks_for_new_session_after_lock(self):
        self.player.playing = True
        await self.player.duck()
        async with self.player._lock:
            restore = asyncio.create_task(self.player.unduck())
            await asyncio.sleep(0)
            self.active = True
        await restore
        self.assertTrue(self.player.ducked)
        self.assertEqual(self.speaker.volumes(), [softvol(20)])

    async def test_failed_volume_command_is_not_reported_as_success(self):
        self.player.playing = True
        with (patch('xiaozhi.services.music.player.HEALTH') as health,
              patch.object(self.player, 'run_shell', return_value=SimpleNamespace(exit_code=1))):
            await self.player.duck()
            await self.player.unduck()
            health.emit.assert_not_called()
        await self.player.unduck()
        self.assertEqual(self.speaker.volumes()[-1], 255)

    async def test_watchdog_restores_the_music_without_a_conversation(self):
        await self.player.command("播放梁静茹的勇气")
        await self.player.duck()
        watchdog = asyncio.create_task(self.player.watchdog(interval=0.01))
        self.addCleanup(watchdog.cancel)
        self.active = True
        self.clock.now += 60
        await asyncio.sleep(0.05)
        self.assertTrue(self.player.ducked)  # a conversation keeps it down
        # A mixer reset on the speaker cannot be detected from the cached flag.
        self.assertGreater(len(self.speaker.volumes()), 2)
        self.assertEqual(set(self.speaker.volumes()[1:]), {softvol(20)})
        self.active = False
        await asyncio.sleep(0.05)
        self.assertFalse(self.player.ducked)
        self.assertEqual(self.speaker.volumes()[-1], 255)


class ServerTests(unittest.TestCase):
    def test_byte_ranges(self):
        self.assertIsNone(byte_range(None, 100))
        self.assertEqual(byte_range("bytes=0-", 100), (0, 99))
        self.assertEqual(byte_range("bytes=10-19", 100), (10, 19))
        self.assertEqual(byte_range("bytes=-10", 100), (90, 99))
        self.assertEqual(byte_range("bytes=50-500", 100), (50, 99))
        self.assertIs(byte_range("bytes=100-", 100), False)

    def test_mp3_resumes_from_the_frames_at_that_second(self):
        track = SimpleNamespace(ext="mp3", duration=100.0, audio_start=1000, audio_end=101000)
        self.assertEqual(track_span(track, 101128, 0), (0, 101128))
        self.assertEqual(track_span(track, 101128, 50), (51000, 101000))
        flac = SimpleNamespace(ext="flac", duration=100.0, audio_start=None, audio_end=None)
        self.assertEqual(track_span(flac, 5000, 50), (0, 5000))


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_serves_files_and_requests(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "梁静茹"))
            with open(os.path.join(root, "梁静茹", "勇气.mp3"), "wb") as f:
                f.write(bytes(range(256)) * 4)
            speaker = FakeSpeaker()
            ended = Mock()
            settings = MusicSettings(enabled=True, library=root, http_port=0, index_path="")
            service = MusicService(settings, asyncio.get_running_loop(), speaker, end_after_reply=ended)
            service.library.scan()
            from xiaozhi.services.music import server
            httpd = server.serve(service, 0)
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            track = service.library.tracks[0]

            def get(path, headers=None, data=None):
                request = urllib.request.Request(base + path, headers=headers or {}, data=data)
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, response.read()

            loop = asyncio.get_running_loop()
            status, body = await loop.run_in_executor(None, get, f"/music/track/{track.id}.mp3")
            self.assertEqual((status, len(body)), (200, 1024))
            status, body = await loop.run_in_executor(
                None, lambda: get(f"/music/track/{track.id}.mp3", {"Range": "bytes=10-19"}))
            self.assertEqual((status, body), (206, bytes(range(10, 20))))
            with patch("xiaozhi.services.music.player.HEALTH"):
                for request in ({}, {"query": None}, {"query": ""}, {"query": "  "}, {"query": "。！？"},
                                {"query": ["勇气"]}):
                    status, body = await asyncio.to_thread(get, "/music/play", {}, json.dumps(request).encode())
                    result = json.loads(body)
                    self.assertFalse(result["handled"])
                    self.assertFalse(result["playable"])
                self.assertEqual(speaker.started(), [])
                ended.assert_not_called()
                status, body = await loop.run_in_executor(
                    None, lambda: get("/music/command", {"Content-Type": "application/json"},
                                      json.dumps({"text": "播放勇气"}).encode()))
                result = json.loads(body)
                self.assertEqual(result["say"], "好的，梁静茹的勇气。")
                ended.assert_called_once()
                status, body = await loop.run_in_executor(
                    None, lambda: get("/music/command", {}, json.dumps({"text": "今天天气怎么样"}).encode()))
                self.assertFalse(json.loads(body)["handled"])
                self.assertEqual(ended.call_count, 1)
                status, body = await loop.run_in_executor(None, get, "/music/status")
                self.assertTrue(json.loads(body)["playing"])
                status, body = await loop.run_in_executor(None, get, "/music/search?q=%E5%8B%87%E6%B0%94")
                self.assertEqual(json.loads(body)["title"], "勇气")
            for task in list(service.player._tasks):
                task.cancel()


class JsonSpeaker(FakeSpeaker):
    """Like XiaoAI.run_shell: the client's result as a JSON string."""

    async def __call__(self, script, timeout=10000):
        result = await super().__call__(script, timeout)
        return json.dumps({"stdout": result.stdout, "stderr": result.stderr, "exit_code": result.exit_code})


class RealShellTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_bridge_shell_answers_in_json(self):
        speaker = JsonSpeaker()
        service = MusicService(MusicSettings(enabled=True, index_path=""), asyncio.get_running_loop(), speaker)
        service.library = service.player.library = library()
        with patch("xiaozhi.services.music.player.HEALTH"):
            result = await service.player.command("放一首梁静茹的偶阵雨")
        self.assertEqual(result["say"], "好的，梁静茹的偶阵雨。")
        self.assertIn("http://192.168.5.10:4400/music/track/", speaker.started()[-1])
        self.assertTrue(service.player.playing)
        for task in list(service.player._tasks):
            task.cancel()


class SessionEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_music_stays_down_while_a_new_conversation_runs(self):
        active = [True]
        service = MusicService(MusicSettings(enabled=True, index_path=""), asyncio.get_running_loop(),
                               FakeSpeaker(), session_active=lambda: active[0])
        service.player.ducked = True
        await service.on_session_end()
        self.assertTrue(service.player.ducked)
        active[0] = False
        with patch("xiaozhi.services.music.player.HEALTH"):
            await service.on_session_end()
        self.assertFalse(service.player.ducked)


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    """The bridge turns the music down on a wake and back up when the conversation ends."""

    async def asyncSetUp(self):
        self.manager = getattr(event_module, "__EventManager")()
        with patch("xiaozhi.services.audio.kws.set_kws"):
            self.kws = _KWS()
        self.vad = SimpleNamespace(resume=Mock(), pause=Mock())
        self.xiaozhi = SimpleNamespace(
            loop=asyncio.get_running_loop(), device_state=DeviceState.IDLE,
            abort_tts_output=AsyncMock(),
            protocol=SimpleNamespace(send_abort_speaking=AsyncMock()),
        )
        self.xiaozhi.set_device_state = lambda state: setattr(self.xiaozhi, "device_state", state)
        self.music = SimpleNamespace(on_wake=AsyncMock(), on_listen=AsyncMock(), on_session_end=AsyncMock())
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {"get_env": "1", "get_xiaozhi": self.xiaozhi, "get_vad": self.vad,
                            "get_kws": self.kws, "get_audio_codec": object(), "get_speaker": object(),
                            "get_music": self.music}.items():
            self.stack.enter_context(patch(f"xiaozhi.event.{name}", return_value=value))
        self.stack.enter_context(patch("xiaozhi.event.HEALTH"))
        self.stack.enter_context(patch.dict(event_module.APP_CONFIG["vad"], {"tts_end_guard_ms": 0}))
        self.goodbye = AsyncMock()
        self.stack.enter_context(patch.dict(event_module.APP_CONFIG["wakeup"], {
            "timeout": 0.01, "exit_guard_ms": 0, "after_wakeup": self.goodbye}))

    async def test_wake_word_turns_the_music_down_before_the_prompt(self):
        order = []
        self.music.on_wake.side_effect = lambda: order.append("duck")

        async def before_wakeup(speaker, text, source):
            order.append("prompt")
            return False

        with patch.dict(event_module.APP_CONFIG["wakeup"], {"before_wakeup": before_wakeup}):
            await self.manager.wakeup("你好小七", "kws")
            self.assertEqual(order, ["duck", "prompt"])
            await self.manager.wakeup("播放音乐", "xiaoai")
        self.music.on_wake.assert_awaited_once()

    async def test_unconfirmed_pause_never_opens_the_microphone_to_lyrics(self):
        self.music.on_wake.return_value = False
        with patch.object(self.manager, '_wake_prompt') as prompt, patch.object(self.manager, 'start_session') as start:
            await self.manager.wakeup('你好小七', 'kws')
            prompt.assert_not_awaited()
            start.assert_not_called()
        self.vad.resume.assert_not_called()

    async def test_every_listen_starts_quiet_before_vad_and_keeps_pending_song(self):
        speaker = FakeSpeaker()
        music = MusicService(MusicSettings(enabled=True, index_path='', voice_recovery=True),
                             asyncio.get_running_loop(), speaker, session_active=self.manager.session_active)
        music.player.playing = True
        self.xiaozhi.ignore_tts_until_stt = Mock()
        self.xiaozhi.protocol.send_start_listening = AsyncMock()
        self.xiaozhi.protocol.send_stop_listening = AsyncMock()
        with (patch('xiaozhi.event.get_music', return_value=music),
              patch('xiaozhi.event.get_audio_codec', return_value=Mock()),
              patch('xiaozhi.event.set_speech_frames'), patch('xiaozhi.services.music.player.HEALTH'),
              patch.dict(event_module.APP_CONFIG['barge_in'], {'prompt_tone': ''})):
            for trigger in (Step.on_wakeup, Step.on_music_wake, Step.on_barge_in, Step.on_tts_end):
                with self.subTest(trigger=trigger):
                    self.manager._set_step(trigger, new_session=True)
                    music.player._ask('session', '勇气', '请确认歌名')
                    speaker.scripts.clear()
                    seen = []
                    self.vad.resume.side_effect = lambda target: seen.append(
                        (target, speaker.volumes(), music.player.awaiting()))
                    with patch.object(self.manager, 'wait_next_step', side_effect=[
                            (Step.on_speech, b'speech'), (Step.on_silence, None), ('timeout', None)]):
                        await self.manager._EventManager__start_session(self.manager.session_id, trigger)
                    self.assertEqual(seen, [('speech', [softvol(20)], True), ('silence', [softvol(20)], True)])
                    await asyncio.sleep(0)
                    self.assertEqual(speaker.volumes()[-1], 255)
                    self.assertFalse(music.player.ducked)

    async def test_watchdog_cannot_restore_over_goodbye(self):
        self.manager._set_step(Step.on_exit_words, new_session=True)
        active = []
        self.goodbye.side_effect = lambda _: active.append(self.manager.session_active())
        await self.manager._EventManager__start_session(self.manager.session_id, Step.on_exit_words)
        self.assertEqual(active, [True])
        self.assertFalse(self.manager.session_active())

    async def test_answer_to_a_music_request_ends_the_conversation_quietly(self):
        self.manager._set_step(Step.on_wakeup, new_session=True)
        self.manager.request_end_after_reply()
        self.manager._set_step(Step.on_tts_end, new_session=True)
        await self.manager._EventManager__start_session(self.manager.session_id, Step.on_tts_end)
        await asyncio.sleep(0)
        self.goodbye.assert_not_awaited()
        self.assertEqual(self.manager.current_step, Step.idle)
        self.music.on_session_end.assert_awaited_once()
        self.vad.resume.assert_not_called()

    async def test_a_new_wake_forgets_an_unanswered_music_request(self):
        self.manager.request_end_after_reply()
        self.manager._set_step(Step.on_wakeup, new_session=True)
        task = asyncio.create_task(
            self.manager._EventManager__start_session(self.manager.session_id, Step.on_wakeup))
        await asyncio.sleep(0.05)
        await task
        await asyncio.sleep(0)
        self.assertFalse(self.manager.end_after_reply)
        self.goodbye.assert_awaited_once()  # ended by the timeout, as usual
        self.music.on_session_end.assert_awaited()

    async def test_native_wake_pauses_music_and_does_not_restore_at_final(self):
        from xiaozhi.xiaoai import XiaoAI

        async def recognize(results, final=False):
            line = {'header': {'namespace': 'SpeechRecognizer', 'name': 'RecognizeResult'},
                    'payload': {'results': results, 'is_final': final}}
            await XiaoAI.on_event(json.dumps({'event': 'instruction', 'data': {'NewLine': json.dumps(line)}}))

        clock = Clock()
        speaker = FakeSpeaker()
        music = MusicService(MusicSettings(enabled=True, index_path=''), asyncio.get_running_loop(),
                             speaker, session_active=self.manager.session_active)
        music.player.playing, music.player.pid = True, 101
        self.xiaozhi.ignore_tts_until_stt = Mock()
        device = SimpleNamespace(output_times=lambda: (clock.now, None))
        with (patch('xiaozhi.xiaoai.EventManager', self.manager), patch('xiaozhi.event.get_music', return_value=music),
              patch('xiaozhi.event.get_xiaoai', return_value=device),
              patch('xiaozhi.event.time', monotonic=clock), patch('xiaozhi.services.music.player.HEALTH'),
              patch.object(self.manager, 'start_session'),
              patch.dict(event_module.APP_CONFIG['wakeup'], {'timeout': 20, 'before_wakeup': AsyncMock(return_value=True)})):
            await recognize([{'text': ''}])
            self.assertEqual(self.manager.current_step, Step.on_interrupt)
            await self.manager._EventManager__start_session(self.manager.session_id, Step.on_interrupt)
            await asyncio.sleep(0)
            self.vad.resume.assert_not_called()
            self.assertFalse(music.player.playing)
            self.assertTrue(any('kill -STOP' in s for s in speaker.scripts))
            self.xiaozhi.ignore_tts_until_stt.assert_called_once()
            self.xiaozhi.abort_tts_output.assert_awaited_once_with(native=True)
            self.xiaozhi.protocol.send_abort_speaking.assert_awaited_once()
            clock.now += 15
            await recognize([{'text': '现在'}])
            clock.now += 10
            self.assertTrue(self.manager.session_active())
            await recognize([], final=True)
            self.assertFalse(self.manager.session_active())
            watchdog = asyncio.create_task(music.player.watchdog(interval=0.01))
            self.addCleanup(watchdog.cancel)
            await asyncio.sleep(0.05)
            self.assertFalse(music.player.playing)
            self.assertFalse(any('kill -CONT' in s for s in speaker.scripts))
            await recognize([])
            clock.now += 21  # No final recognition message.
            self.assertFalse(self.manager.session_active())
            await recognize([])
            await recognize([{'text': '召唤小智'}], final=True)
            self.assertEqual(self.manager.current_step, Step.on_wakeup)
            self.assertTrue(self.manager.session_active())

    async def test_session_active(self):
        self.assertFalse(self.manager.session_active())
        self.manager._set_step(Step.on_wakeup, new_session=True)
        self.assertTrue(self.manager.session_active())
        self.manager._set_step(Step.on_interrupt, new_session=True)
        self.assertFalse(self.manager.session_active())


if __name__ == "__main__":
    unittest.main()
