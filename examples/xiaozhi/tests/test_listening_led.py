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
        stack.enter_context(patch.dict(event.APP_CONFIG['wakeup'], {'listening_led': True, 'local_gateway': True}))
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

    async def test_disabled_and_pc_mode_do_not_send_commands(self):
        with patch.dict(event.APP_CONFIG['wakeup'], {'listening_led': False}):
            self.led.start(self.speaker, 1)
            await asyncio.sleep(0)
        self.device.mode = 'xiaozhi'
        self.led.start(self.speaker, 2)
        await asyncio.sleep(0)
        await self.led.close()
        self.speaker.run_shell.assert_not_awaited()
