import asyncio
import json
import unittest
from unittest.mock import patch

from xiaozhi.event import EventManager, Step
from xiaozhi.services.native_turn import NativeTurn
from xiaozhi.xiaoai import XiaoAI


class NativeTurnTests(unittest.TestCase):
    def test_only_recognized_short_commands_can_return_music(self):
        now = 100
        for text, expected in [('今天天气怎么样', True), ('现在几点了', True), ('打开卧室灯', True),
                               ('播放晴天', False), ('暂停', False), ('停止播放', False),
                               ('下一首', False), ('讲故事', False), ('听电台', False),
                               ('打开灯再放一首歌', False), ('打开未知应用', False)]:
            with self.subTest(text=text):
                turn = NativeTurn('a', 5, lambda: now)
                turn.final(text)
                now += 5
                self.assertIs(turn.decision(now - 5, (now, now - 2)), expected)

    def test_stale_loopback_lost_partial_and_timeout_fail_closed(self):
        now = 0
        turn = NativeTurn('a', 5, lambda: now)
        turn.partial = True
        now = 6
        self.assertFalse(turn.decision(0, (now, None)))
        turn.final('明天天气怎么样')
        now = 10
        self.assertFalse(turn.decision(0, (None, None)))
        self.assertFalse(turn.decision(0, (8, 7)))
        self.assertIsNone(turn.decision(0, (now, 4)))  # sound before the result
        self.assertIsNone(turn.decision(0, (now, 9.5)))
        turn.reply_at = 9
        self.assertIsNone(turn.decision(0, (now, 8)))  # next sentence not yet played
        now = 50
        self.assertFalse(turn.decision(0, (now, 12)))

    def test_empty_final_is_a_silent_wake_but_not_instant_permission(self):
        now = 1
        turn = NativeTurn('a', 20, lambda: now)
        now = 4
        turn.final('')
        self.assertIsNone(turn.decision(1, (now, None)))
        now = 6
        self.assertTrue(turn.decision(1, (now, None)))

    def test_event_routing_and_late_recognition(self):
        manager = type(EventManager)()

        async def instruction(namespace, name, dialog, **payload):
            line = {'header': dict(namespace=namespace, name=name, dialog_id=dialog), 'payload': payload}
            await XiaoAI.on_event(json.dumps({'event': 'instruction', 'data': {'NewLine': json.dumps(line)}}))

        async def run():
            await instruction('SpeechRecognizer', 'RecognizeResult', 'A')
            await instruction('SpeechRecognizer', 'RecognizeResult', 'A')
            self.assertEqual(manager.session_id, 1)
            await instruction('SpeechRecognizer', 'RecognizeResult', 'B')
            manager.on_speech(b'old')
            self.assertEqual(manager.current_step, Step.on_interrupt)
            self.assertTrue(manager.native_block)
            await instruction('SpeechRecognizer', 'RecognizeResult', 'A', is_final=True, results=[{'text': '播放'}])
            self.assertIsNone(manager.native_turn.final_at)
            await instruction('SpeechSynthesizer', 'Speak', 'B')
            self.assertIsNotNone(manager.native_turn.reply_at)
            await instruction('AudioPlayer', 'Play', 'B')
            self.assertTrue(manager.native_turn.blocked)

        with patch('xiaozhi.xiaoai.EventManager', manager), patch('xiaozhi.event.get_env', return_value=True), \
                patch.object(manager, 'start_session'):
            asyncio.run(run())
