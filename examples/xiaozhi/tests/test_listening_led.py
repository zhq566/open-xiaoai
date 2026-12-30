import asyncio
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import xiaozhi.event as event
from xiaozhi.event import Step


class ListeningLedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = getattr(event, '__EventManager')()
        self.led = self.manager.listening_led
        self.speaker = SimpleNamespace(run_shell=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
        self.protocol = SimpleNamespace(send_abort_speaking=AsyncMock(), send_start_listening=AsyncMock(),
                                        send_stop_listening=AsyncMock())
        self.xz = SimpleNamespace(protocol=self.protocol, set_device_state=Mock(),
                                  abort_tts_output=AsyncMock(), ignore_tts_until_stt=Mock())
        self.device = SimpleNamespace(mode='xiaoai')
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('xiaozhi.services.listening_led.get_xiaoai', return_value=self.device))
        stack.enter_context(patch.dict(event.APP_CONFIG['wakeup'], {
            'listening_led': True, 'dialogue_led': False, 'local_gateway': True,
        }))
        stack.enter_context(patch.dict(event.APP_CONFIG['vad'], {'tts_end_guard_ms': 0}))
        stack.enter_context(patch.dict(event.APP_CONFIG['barge_in'], {'prompt_tone': ''}))
        stack.enter_context(patch.object(event, 'set_speech_frames'))
        for name, value in {'get_env': '1', 'get_xiaozhi': self.xz, 'get_speaker': self.speaker,
                            'get_vad': Mock(read_position=None), 'get_audio_codec': Mock(),
                            'get_kws': Mock(), 'get_music': None}.items():
            stack.enter_context(patch.object(event, name, return_value=value))

    def actions(self):
        return [call.args[0].split('call led ')[1].split()[0] for call in self.speaker.run_shell.await_args_list]

    async def turn(self, trigger, steps):
        self.manager._set_step(trigger, new_session=True)
        results = iter(steps)

        async def wait(*args, **kwargs):
            await asyncio.sleep(0)
            step = next(results)
            self.assertEqual(self.actions(), ['show', 'shut'] if step == Step.on_stt else ['show'])
            return step, b'speech'

        with patch.object(self.manager, 'wait_next_step', wait):
            await self.manager._EventManager__start_session(self.manager.session_id, trigger)
        await asyncio.sleep(0)
        self.assertEqual(self.actions(), ['show', 'shut'])

    async def test_wait_and_capture_share_one_light_until_before_recognition(self):
        for trigger in (Step.on_wakeup, Step.on_tts_end, Step.on_barge_in, Step.on_music_wake):
            with self.subTest(trigger=trigger):
                self.speaker.run_shell.reset_mock()
                await self.turn(trigger, [Step.on_speech, Step.on_silence, Step.on_stt])

    async def test_no_speech_and_noise_timeouts(self):
        await self.turn(Step.on_wakeup, ['timeout'])
        self.speaker.run_shell.reset_mock()
        await self.turn(Step.on_wakeup, [Step.on_speech, 'timeout'])

    async def test_cancelled_wait_releases_light_unless_native_takes_over(self):
        for native in (False, True):
            self.speaker.run_shell.reset_mock()
            self.manager._set_step(Step.on_wakeup, new_session=True)
            shown = asyncio.Event()
            self.speaker.run_shell.side_effect = lambda *a, **kw: shown.set() or SimpleNamespace(exit_code=0)
            task = asyncio.create_task(self.manager._EventManager__start_session(self.manager.session_id, Step.on_wakeup))
            await asyncio.wait_for(shown.wait(), 1)
            if native:
                self.manager._set_step(Step.on_interrupt, new_session=True)
                await asyncio.wait_for(task, 1)
            else:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            await asyncio.sleep(0)
            self.assertEqual(self.actions(), ['show'] if native else ['show', 'shut'])

    async def test_slow_show_does_not_block_or_outlive_new_turn(self):
        release = asyncio.Event()

        async def slow(*args, **kwargs):
            await release.wait()
            return SimpleNamespace(exit_code=0)

        self.speaker.run_shell.side_effect = slow
        self.led.start(self.speaker, 1)
        await asyncio.sleep(0)
        self.led.start(self.speaker, 2)
        self.led.stop(1)
        await asyncio.sleep(0)
        self.assertEqual(self.actions(), ['show'])
        self.led.stop(2)
        await asyncio.sleep(0)
        self.assertEqual(self.actions(), ['show'])
        release.set()
        await asyncio.wait_for(self.led.close(), 1)
        self.assertEqual(self.actions(), ['show', 'shut'])

    async def test_lost_show_response_still_attempts_shut(self):
        self.speaker.run_shell.side_effect = [TimeoutError(), SimpleNamespace(exit_code=0)]
        await self.turn(Step.on_wakeup, [Step.on_speech, Step.on_silence, Step.on_stt])
        self.protocol.send_stop_listening.assert_awaited_once()

    def effects(self):
        return [(action, int(call.args[0].split('effect=', 1)[1].split()[0]))
                for action, call in zip(self.actions(), self.speaker.run_shell.await_args_list)]

    async def test_native_sequence_and_followup(self):
        async def greeting(*args):
            await asyncio.sleep(0)
            return True

        event.APP_CONFIG['wakeup'].update(dialogue_led=True, before_wakeup=greeting)
        self.xz.loop = asyncio.get_running_loop()
        steps = iter([Step.on_speech, Step.on_silence, Step.on_stt, 'timeout'])

        async def wait(*args, **kwargs):
            await asyncio.sleep(0)
            return next(steps), b'speech'

        with patch.object(self.manager, 'wait_next_step', wait):
            await self.manager.wakeup('你好小七', 'kws')
            await asyncio.wrap_future(self.manager.session_future)
            self.manager.on_tts_start('server-id')
            await asyncio.sleep(0)
            self.manager.on_tts_end('server-id')
            await asyncio.wrap_future(self.manager.session_future)
        await self.led.close()
        self.assertEqual(self.effects(), [(action, effect) for effect in (1, 41, 2, 3, 41)
                                          for action in ('show', 'shut')])
        for call in self.speaker.run_shell.await_args_list:
            command = call.args[0]
            expected = 'effect=1' if 'effect=41' in command else 'exit 0'
            self.assertIn('*.LX06) ' + expected + ' ;;', command)
            self.assertIn('*) exit 0 ;;', command)

    async def test_no_recognition_releases_transition(self):
        event.APP_CONFIG['wakeup']['dialogue_led'] = True
        steps = iter([Step.on_speech, Step.on_silence, 'timeout'])

        async def wait(*args, **kwargs):
            await asyncio.sleep(0)
            return next(steps), b'speech'

        with patch.object(self.manager, 'wait_next_step', wait):
            await self.manager._EventManager__start_session(0, Step.on_wakeup)
        await asyncio.sleep(0)
        self.manager.on_tts_start('late')
        await asyncio.sleep(0)
        self.assertEqual(self.effects(), [('show', 41), ('shut', 41), ('show', 2), ('shut', 2)])

    async def test_native_takeover_during_reply_does_not_shut_native_light(self):
        event.APP_CONFIG['wakeup']['dialogue_led'] = True
        self.led.start(self.speaker, 0, 'thinking')
        self.manager.on_tts_start('reply')
        await asyncio.sleep(0)
        owner = self.manager._set_step(Step.on_interrupt, new_session=True)
        await self.manager._EventManager__start_session(owner, Step.on_interrupt)
        self.manager.on_tts_start('late')
        await self.led.close()
        self.assertEqual(self.manager.current_step, Step.on_interrupt)
        self.assertEqual(self.effects(), [('show', 3)])

    async def test_slow_switch_cannot_relight_after_barge_in(self):
        event.APP_CONFIG['wakeup']['dialogue_led'] = True
        release = asyncio.Event()
        self.led.start(self.speaker, 1)
        await asyncio.sleep(0)

        async def slow(*args, **kwargs):
            await release.wait()
            return SimpleNamespace(exit_code=0)

        self.speaker.run_shell.side_effect = slow
        self.led.advance(1, 'thinking')
        await asyncio.sleep(0)
        self.led.advance(1, 'speaking')
        self.led.start(self.speaker, 2)
        self.led.advance(1, 'speaking')
        release.set()
        await asyncio.sleep(0)
        await self.led.close()
        self.assertEqual(self.effects(), [('show', 41), ('shut', 41)] * 2)

    async def test_lost_reply_events_have_a_light_only_deadline(self):
        event.APP_CONFIG['wakeup']['dialogue_led'] = True
        with patch.dict('xiaozhi.services.listening_led._MAX_SECONDS', thinking=0, speaking=0):
            for phase in ('thinking', 'speaking'):
                self.led.start(self.speaker, 1, phase)
                await asyncio.sleep(0.02)
                self.assertEqual(self.actions(), ['show', 'shut'])
                self.speaker.run_shell.reset_mock()
        self.xz.abort_tts_output.assert_not_awaited()

    async def test_disabled_and_pc_mode_do_not_send_commands(self):
        with patch.dict(event.APP_CONFIG['wakeup'], {'listening_led': False}):
            self.led.start(self.speaker, 1)
            await asyncio.sleep(0)
        self.device.mode = 'xiaozhi'
        self.led.start(self.speaker, 2)
        await asyncio.sleep(0)
        await self.led.close()
        self.speaker.run_shell.assert_not_awaited()
