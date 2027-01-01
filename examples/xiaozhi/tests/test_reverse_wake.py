"""Bridge wakes during native playback, with a simulated speaker and clock."""
import asyncio
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from xiaozhi.event import EventManager, Step
from xiaozhi.services.music import MusicService
from xiaozhi.services.music.player import MusicSettings
from xiaozhi.services.native_tts import NativeXiaomiTTS
from xiaozhi.services.native_turn import NativeTurn


class ReverseWakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100.0
        self.sound = 99.9
        self.live = True
        self.state = '1'
        self.calls = []
        self.event = type(EventManager)()
        self.device = SimpleNamespace(mode='xiaoai', output_times=self.times)
        self.speaker = SimpleNamespace(status='playing', run_shell=self.shell)
        self.service = MusicService(MusicSettings(enabled=True, index_path='', voice_recovery=True,
                                    pause_native_on_wake=True, songloft_netease_cast=True),
                                    None, self.shell, session_active=self.event.session_active)
        self.player = self.service.player
        self.on_tick = None
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module in ('xiaozhi.services.native_turn', 'xiaozhi.services.native_tts',
                       'xiaozhi.event', 'xiaozhi.services.music.player'):
            stack.enter_context(patch(module + '.time', monotonic=lambda: self.now))
        stack.enter_context(patch('xiaozhi.services.native_turn.asyncio', sleep=self.tick))
        for name, obj in [('get_music', self.service), ('get_speaker', self.speaker),
                          ('get_env', '1'), ('get_xiaoai', self.device)]:
            stack.enter_context(patch('xiaozhi.event.' + name, return_value=obj))
        stack.enter_context(patch('xiaozhi.services.music.player.get_xiaoai', return_value=self.device))
        stack.enter_context(patch('xiaozhi.services.music.player.get_speaker', return_value=self.speaker))
        self.event.start_session = Mock()
        self.event._wake_prompt = AsyncMock(return_value=True)

    def times(self):
        return (self.now if self.live else None, self.sound)

    async def tick(self, dt):
        self.now += dt
        if self.on_tick:
            self.on_tick()
        await asyncio.sleep(0)

    async def shell(self, command, timeout):
        action = command.split()[-1]
        self.calls.append(action)
        if action == 'mute_stat':
            return SimpleNamespace(stdout=self.state, exit_code=0)
        self.state = {'pause': '2', 'play': '1'}[action]
        self.speaker.status = 'paused' if action == 'pause' else 'playing'
        return SimpleNamespace(stdout='', exit_code=0)

    async def wake(self):
        self.service.loop = asyncio.get_running_loop()
        await self.event.wakeup('你好小七', 'kws')

    async def test_wait_for_quiet_on_both_sides_then_resume_once(self):
        await self.wake()
        self.assertEqual(self.event.current_step, Step.on_music_wake)
        self.assertGreaterEqual(self.now, 100.8)
        self.assertEqual(self.calls, ['mute_stat', 'pause', 'mute_stat', 'mute_stat'])
        self.event.current_step = Step.idle
        self.sound = self.now
        # Simulate simultaneous watchdog and session-end restore attempts.
        await asyncio.gather(self.service.on_session_end(), self.player.unduck())
        await self.service.on_session_end()
        self.assertGreaterEqual(self.now - self.sound, 1.5)
        self.assertEqual(self.calls.count('play'), 1)

    async def test_no_added_wait_on_idle_speaker(self):
        self.sound = None
        self.state, self.speaker.status = '0', 'idle'
        await self.wake()
        self.event._wake_prompt.assert_awaited_once()
        self.assertEqual(self.now, 100)

    async def test_unknown_status_with_idle_monitor_and_quiet_reference_can_greet(self):
        self.state, self.speaker.status, self.sound = 'unknown', 'idle', None
        self.device.reference_since = 95
        await self.wake()
        self.event._wake_prompt.assert_awaited_once()
        self.event.start_session.assert_called_once()
        self.assertEqual(self.event.current_step, Step.on_wakeup)
        self.assertFalse(self.player.cast_paused)
        self.event.current_step = Step.idle
        await self.service.on_session_end()
        self.assertEqual(self.calls, ['mute_stat'])
        self.assertEqual(self.now, 100)

    async def test_unknown_status_cannot_bypass_playing_monitor_or_missing_reference(self):
        self.state, self.sound = 'unknown', None
        for status, live in [('playing', True), ('idle', False)]:
            self.speaker.status, self.live = status, live
            await self.wake()
        self.event._wake_prompt.assert_not_awaited()
        self.event.start_session.assert_not_called()

    async def test_unknown_status_cannot_override_recent_cast(self):
        from xiaozhi.services.music.cast_playback import CastPlayback
        self.state, self.speaker.status, self.sound = 'unknown', 'idle', None
        self.player._cast_playback = CastPlayback(self.shell, expires=self.player.clock() + 60)
        await self.wake()
        self.event._wake_prompt.assert_not_awaited()
        self.event.start_session.assert_not_called()

    async def test_unknown_status_does_not_override_pending_native_reply(self):
        self.state, self.speaker.status, self.sound = 'unknown', 'idle', None
        turn = NativeTurn('native', 6, lambda: self.now)
        self.event._set_step(Step.on_interrupt, new_session=True, native_turn=turn)
        turn.final('现在几点')
        await self.wake()
        self.event._wake_prompt.assert_not_awaited()
        self.event.start_session.assert_not_called()

    async def test_unknown_status_with_recent_sound_cannot_start_prompt(self):
        self.state = 'unknown'
        self.speaker.status = 'idle'
        await self.wake()
        self.event.start_session.assert_not_called()
        self.event._wake_prompt.assert_not_awaited()
        self.assertNotIn('play', self.calls)

    async def test_stalled_reference_neither_greets_nor_restores(self):
        self.live = False
        await self.wake()
        self.event.start_session.assert_not_called()
        self.assertFalse(self.player.cast_paused)
        await self.service.on_session_end()
        self.assertNotIn('play', self.calls)

    async def test_reference_gap_restarts_quiet_window(self):
        self.live = False

        def reconnect_audio():
            if self.now >= 101 and not self.live:
                self.live = True
                self.device.reference_since = self.now
        self.on_tick = reconnect_audio
        await self.wake()
        self.assertGreaterEqual(self.now - self.device.reference_since, 0.8)
        self.event.start_session.assert_called_once()

    async def test_stream_stalled_mid_sentence_is_not_idle(self):
        self.state, self.speaker.status = '0', 'idle'
        self.device.output_times = lambda: (98, 97.9)
        await self.wake()
        self.event._wake_prompt.assert_not_awaited()
        self.event.start_session.assert_not_called()

    async def test_cloud_reply_timeout_does_not_start_greeting(self):
        self.state, self.speaker.status, self.sound = '0', 'idle', None
        turn = NativeTurn('native', 6, lambda: self.now)
        self.event._set_step(Step.on_interrupt, new_session=True, native_turn=turn)
        turn.final('天气怎么样')
        await self.wake()
        self.assertLess(self.now, 108.1)
        self.event._wake_prompt.assert_not_awaited()
        self.event.start_session.assert_not_called()

    async def test_native_reply_after_cloud_delay(self):
        self.state, self.speaker.status = '0', 'idle'
        self.sound = None
        turn = NativeTurn('native', 6, lambda: self.now)
        self.event._set_step(Step.on_interrupt, new_session=True, native_turn=turn)
        turn.final('现在几点')

        def reply():
            if self.now >= 101 and not turn.reply_at:
                self.event.on_native_reply('native')
            if 102 <= self.now <= 103:
                self.sound = self.now
        self.on_tick = reply
        await self.wake()
        self.assertGreaterEqual(self.now, 103.75)
        self.event._wake_prompt.assert_awaited_once()
        self.assertEqual(self.event.current_step, Step.on_wakeup)
        self.event.on_native_reply('different-id')
        self.assertEqual(self.event.current_step, Step.on_wakeup)
        self.event.on_native_reply('native')
        self.assertEqual(self.event.current_step, Step.on_interrupt)
        self.assertTrue(self.event.native_block)

    async def test_same_dialog_reply_at_music_handoff_interrupts_before_greeting(self):
        turn = NativeTurn('native', 6, lambda: self.now)
        turn.media_seen = True
        self.event._set_step(Step.on_interrupt, new_session=True, native_turn=turn)

        def start(owner, trigger, **context):
            if trigger == Step.on_music_wake:
                self.event.on_native_reply('native')

        self.event.start_session.side_effect = start
        await self.wake()
        self.assertEqual(self.event.start_session.call_count, 2)
        self.assertEqual(self.event.current_step, Step.on_interrupt)
        self.event._wake_prompt.assert_not_awaited()

    async def test_reconnect_revokes_pending_wake(self):
        self.on_tick = self.event.speaker_changed
        await self.wake()
        self.event.start_session.assert_not_called()
        self.event._wake_prompt.assert_not_awaited()
        self.assertFalse(self.event.session_active())

    async def test_media_replacement_revokes_resume_even_when_paused_again(self):
        await self.wake()
        self.event.current_step = Step.idle
        self.event.on_native_media()
        await asyncio.sleep(0)
        await self.service.on_session_end()
        self.assertNotIn('play', self.calls)

    async def test_stop_during_silence_wait_wins_without_waiting_for_lock(self):
        await self.wake()
        self.event.current_step = Step.idle
        restore = asyncio.create_task(self.service.on_session_end())
        await asyncio.sleep(0)
        await self.player.stop(include_cast=True)
        await restore
        self.assertNotIn('play', self.calls)
        self.assertFalse(self.player.cast_paused)

    async def test_missing_replacement_song_does_not_restart_previous_music(self):
        await self.wake()
        await self.player.command('播放一首没找到的歌', session='new')
        self.event.current_step = Step.idle
        await self.service.on_session_end()
        self.assertNotIn('play', self.calls)

    async def test_no_restore_when_reference_stops_during_answer(self):
        await self.wake()
        self.event.current_step = Step.idle
        self.live = False
        await self.service.on_session_end()
        self.live = True
        await self.player.unduck()
        self.assertFalse(self.player.cast_paused)
        self.assertNotIn('play', self.calls)

    async def test_tts_fallback_requires_verified_pause_and_quiet(self):
        with (patch('xiaozhi.ref.get_music', return_value=None),
              patch('xiaozhi.ref.get_xiaoai', return_value=self.device)):
            for state in ('unknown', '2', '1'):
                with self.subTest(state=state):
                    self.state = state
                    self.calls.clear()
                    tts = NativeXiaomiTTS(self.speaker)
                    await tts._pause_music_if_needed()
                    self.sound = self.now
                    await tts._restore_music_if_needed()
                    if state == '1':
                        self.assertGreaterEqual(self.now - self.sound, 1.5)
                        self.assertEqual(self.calls.count('play'), 1)
                    else:
                        self.assertEqual(self.calls, ['mute_stat'])

    async def test_new_wake_cancels_old_waiter(self):
        first = asyncio.create_task(self.wake())
        async with asyncio.timeout(2):
            while not self.player.cast_paused:
                await asyncio.sleep(0)
        await self.wake()
        await first
        self.event.start_session.assert_called_once()
        self.assertEqual(self.calls.count('pause'), 1)
        self.assertNotIn('play', self.calls)
