import asyncio
import concurrent.futures
import re
import shlex
import threading
import time

from config import APP_CONFIG
from xiaozhi.ref import (
    get_audio_codec,
    get_kws,
    get_music,
    get_speaker,
    get_vad,
    get_xiaoai,
    get_xiaozhi,
    set_speech_frames,
)
from xiaozhi.services.audio.stream import GlobalStream
from xiaozhi.services.listening_led import ListeningLed
from xiaozhi.services.native_turn import NativeTurn, wait_quiet, output_quiet
from xiaozhi.services.protocols.typing import AbortReason, DeviceState, ListeningMode
from xiaozhi.services.audio.health import HEALTH
from xiaozhi.utils.base import get_env


def get_vad_setting(key, default):
    return APP_CONFIG.get("vad", {}).get(key, default)


def get_barge_in_setting(key, default):
    return APP_CONFIG.get("barge_in", {}).get(key, default)


def guarded_player():
    player = getattr(get_music(), 'player', None)
    if player and getattr(player.settings, 'voice_recovery', False):
        return player
    return None


DEFAULT_EXIT_WORDS = ("拜拜", "再见", "退出", "退下", "没事了", "不用了", "结束对话", "bye", "goodbye")
# Exit words that mean nothing but goodbye: opening an utterance they end the
# conversation even when more follows.
_GOODBYES = ("拜拜", "再见", "bye", "goodbye")
# Said around an exit word without changing what it means.
_EXIT_FILLERS = ("你好", "您好", "好的", "好吧", "好", "行", "嗯", "哦", "那", "那就",
                 "谢谢", "谢了", "没事", "不用", "ok", "okay")
_PARTICLES = "吧啦了呀啊哈哦喔嘛呗"
_CLAUSE_BREAKS = re.compile(r"[，。！？、；：,.!?;:…]+")


def _plain(text):
    return "".join(ch for ch in str(text).lower() if ch.isalnum())


def _bye(plain):
    """"Bye bye" as the recognizer spells it ("拜 by", "拜e bye", "Goode bye")."""
    plain = re.sub(r"goode?(?=by)", "", plain)
    return re.sub(r"(?:拜e?|bye?){2,}", "拜拜", plain)


def _exit_list(words):
    return sorted({_bye(w) for w in map(_plain, words) if w}, key=len, reverse=True)


def _strip_exit_tail(rest, exits):
    """Drop exit words, fillers and particles from the end of `rest`; returns
    the exit word said last (None if there was none) and what is left."""
    found = None
    while rest:
        word = next((w for w in exits if rest.endswith(w)), None)
        if word:
            found = found or word
        else:
            word = next((w for w in _EXIT_FILLERS if rest.endswith(w)), None)
            if not word and rest[-1] in _PARTICLES:
                word = rest[-1]
            if not word:
                break
        rest = rest[: -len(word)]
    return found, rest


def _names(keywords):
    names = {k for k in map(_plain, keywords) if k}
    return names | {k[i:] for k in names for i in range(len(k) - 1)}  # 小七 for 你好小七


def _strip_leading(rest, names):
    leading = sorted(names | set(_EXIT_FILLERS), key=len, reverse=True)
    while rest:
        word = next((w for w in leading if rest.startswith(w)), None)
        if not word:
            break
        rest = rest[len(word):]
    return rest


def match_exit_words(text, words, keywords=()):
    """The exit word `text` asks to end the conversation with, or None.

    Only when that is all it says: "拜拜", "好的，谢谢，再见", "你好小七，拜拜".
    In the follow-up window the wake word reaches the recognizer too, at times
    misheard ("你好小琪", "亲"), and after a barge-in the end of "七" can come
    along. So at most one character outside the wake words may be left over;
    "关灯，拜拜" or "用英语怎么说再见" go to the server as usual.
    """
    found, rest = _strip_exit_tail(_bye(_plain(text)), _exit_list(words))
    if not found:
        return None
    names = _names(keywords)
    rest = _strip_leading(rest, names)
    name_chars = set("".join(names))
    return found if sum(ch not in name_chars for ch in rest) <= 1 else None


def match_exit_intent(text, words, keywords=()):
    """How `text` asks to end the conversation: ("now", word),
    ("after_answer", word) or (None, None).

    now: it says nothing else (match_exit_words), or a goodbye opens it and the
    rest went to someone else ("拜拜，15加12已经27天没换水了").
    after_answer: the server answers first, then the conversation ends instead
    of listening again. A goodbye closing it ("关灯，拜拜"), after a wake word
    misheard beyond repair ("你好傻次，拜拜", "再师拜拜"), or another exit word
    opening it ("不用了，帮我把灯关掉").
    "用英语怎么说再见" or "再见用英语怎么说" are not exits.
    """
    word = match_exit_words(text, words, keywords)
    if word:
        return "now", word
    names = _names(keywords)
    clauses = [c for c in _CLAUSE_BREAKS.split(str(text)) if _strip_leading(_plain(c), names)]
    if len(clauses) > 1:
        word = match_exit_words(clauses[0], words, keywords)
        if word:
            return ("now" if word in _exit_list(_GOODBYES) else "after_answer"), word
        word = match_exit_words(clauses[-1], words, keywords)
        if word:
            return "after_answer", word
    found, rest = _strip_exit_tail(_bye(_plain(text)), _exit_list(words))
    # A misheard wake word keeps its length in characters ("你好傻次").
    longest = max((sum(not ch.isascii() for ch in _plain(k)) for k in keywords), default=0)
    if found and rest and len(rest) <= longest:
        return "after_answer", found
    return None, None


def _exit_config():
    wakeup = APP_CONFIG.get("wakeup", {})
    return wakeup.get("exit_words", DEFAULT_EXIT_WORDS), wakeup.get("keywords", ())


def exit_word(text):
    return match_exit_words(text, *_exit_config())


def exit_intent(text):
    return match_exit_intent(text, *_exit_config())


class Step:
    idle = "idle"
    on_interrupt = "on_interrupt"
    on_music_wake = "on_music_wake"
    on_wakeup = "on_wakeup"
    on_barge_in = "on_barge_in"
    on_exit_words = "on_exit_words"
    on_tts_start = "on_tts_start"
    on_tts_end = "on_tts_end"
    on_speech = "on_speech"
    on_silence = "on_silence"
    on_stt = "on_stt"


class __EventManager:
    def __init__(self):
        self.session_id = 0
        self.current_step = Step.idle
        self.next_step_future = None
        self.next_step_loop = None
        self.session_future = None
        self.state_lock = threading.Lock()
        self.native_block = False
        self.native_turn = None
        self._wake_attempt = 0
        self._wake_pending = None
        self._last_native = None
        self.listening_led = ListeningLed()
        self._exit_prompt_session = None
        # After a barge-in: where the keyword (roughly) ended and where
        # listening starts.
        self.keyword_at = None
        self.listen_from = None
        # The last thing said ends the conversation once it is answered.
        self.exit_after_answer = False
        # A music request ("播放……", "下一首") was handled: once its short
        # answer is spoken, the conversation ends and the music comes back.
        self.end_after_reply = False
        self._background = set()

    @staticmethod
    def _resolve_future(future, result):
        if not future.done():
            future.set_result(result)

    def _set_step(
        self,
        step: Step,
        step_data=None,
        new_session=False,
        ignored_steps=(),
        native_turn=None,
        wake_attempt=None,
    ):
        with self.state_lock:
            if self.current_step in ignored_steps:
                return None
            if wake_attempt is not None:
                if wake_attempt != self._wake_pending:
                    return None
                # From this point a late native reply must interrupt the new session.
                self._wake_pending = None
            if new_session:
                self.session_id += 1
            session_id = self.session_id
            if step == Step.on_interrupt:
                self.native_block = True
                self.native_turn = self._last_native = native_turn
                self._wake_pending = None
            elif new_session:
                self.native_turn = None
            self.current_step = step
            future = self.next_step_future
            future_loop = self.next_step_loop
            self.next_step_future = None
            self.next_step_loop = None

        if future and future_loop and not future_loop.is_closed():
            future_loop.call_soon_threadsafe(
                self._resolve_future,
                future,
                (step, step_data),
            )
        return session_id

    def update_step(self, step: Step, step_data=None):
        if not get_env("CLI"):
            return
        self._set_step(step, step_data, ignored_steps=(Step.on_interrupt,))

    def _is_current_session(self, session_id):
        with self.state_lock:
            return session_id == self.session_id

    async def wait_next_step(self, session_id, timeout=None):
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        with self.state_lock:
            if session_id != self.session_id:
                future.cancel()
                return ("interrupted", None)
            previous_future = self.next_step_future
            previous_loop = self.next_step_loop
            self.next_step_future = future
            self.next_step_loop = loop

        if previous_future and previous_loop and not previous_loop.is_closed():
            previous_loop.call_soon_threadsafe(
                self._resolve_future,
                previous_future,
                ("interrupted", None),
            )

        try:
            if timeout is None:
                result = await future
            else:
                result = await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            result = ("timeout", None)
        finally:
            with self.state_lock:
                if self.next_step_future is future:
                    self.next_step_future = None
                    self.next_step_loop = None
            if not future.done():
                future.cancel()

        if not self._is_current_session(session_id):
            # 当前 session 已经结束
            return ("interrupted", None)
        return result

    def _begin_session(self, step, ignored_steps=(), *, wake_attempt=None, **context):
        if not get_env("CLI"):
            return
        session_id = self._set_step(
            step,
            new_session=True,
            ignored_steps=ignored_steps,
            wake_attempt=wake_attempt,
        )
        if session_id is None:
            return
        self.start_session(session_id, step, **context)

    def speaker_changed(self):
        with self.state_lock:
            self._wake_pending = None
            self.native_turn = self._last_native = None

    def on_interrupt(self, dialog=None):
        """Firmware owns the speaker until a new bridge wake."""
        if not get_env('CLI'):
            return
        previous = self.native_turn
        if previous and dialog and previous.dialog == dialog:
            return
        turn = NativeTurn(dialog, APP_CONFIG['wakeup']['timeout'], time.monotonic)
        session_id = self._set_step(Step.on_interrupt, new_session=True, native_turn=turn)
        self.start_session(session_id, Step.on_interrupt)

    def on_native_speech(self, dialog=None):
        turn = self.native_turn
        if turn and turn.matches(dialog):
            if turn.final_at is not None:
                turn.blocked = True
            turn.partial = True
            turn.listen_until = time.monotonic() + APP_CONFIG['wakeup']['timeout']

    def on_native_media(self):
        turn = self.native_turn
        if turn:
            turn.blocked = True
            turn.media_seen = True
        music = get_music()
        if music and music.player.cast_paused and not music.loop.is_closed():
            music.loop.call_soon_threadsafe(music.player.native_media_changed, music.player.recent_cast)

    def on_native_reply(self, dialog):
        turn = self._last_native
        if not turn or not turn.matches(dialog):
            return
        # After handoff only trust the previous firmware dialog's exact id.
        # Unrelated Speak messages may be the bridge's own Xiaomi synthesis.
        if turn is not self.native_turn and not (dialog and dialog == turn.dialog):
            return
        turn.reply_at = time.monotonic()
        if self._wake_pending is not None:
            return  # the quiet waiter will observe the new sentence
        if self.current_step not in (Step.idle, Step.on_interrupt):
            turn.blocked = True
            HEALTH.emit('native_late_reply')
            owner = self._set_step(Step.on_interrupt, new_session=True, native_turn=turn)
            self.start_session(owner, Step.on_interrupt)
        elif self.current_step == Step.idle:
            # Do not restart a paused song underneath a delayed answer.
            music = get_music()
            if music and not music.loop.is_closed():
                music.loop.call_soon_threadsafe(music.player.cancel_native_resume)

    async def on_native_final(self, text, dialog=None):
        turn = self.native_turn
        if turn:
            if not turn.matches(dialog):
                return
            turn.final(text)
        if text:
            await self.wakeup(text, 'xiaoai')

    def on_wakeup(self):
        """用户唤醒（你好小智）"""
        self._begin_session(Step.on_wakeup)

    def barge_in(self, text, position=None):
        """小七说话时用户喊了唤醒词：马上停下，接着听

        position: 唤醒词大约在哪个输入采样点结束；之后已经说出的话会补给 VAD。
        """
        canceller = getattr(get_xiaoai(), "echo", None)
        ratio = canceller.near_end_ratio_db() if canceller else None
        min_db = get_barge_in_setting("near_end_min_db", None)
        rejected = min_db is not None and ratio is not None and ratio < min_db
        HEALTH.emit("barge_in", keyword=text, near_end_db=None if ratio is None else round(ratio, 1),
                    rejected=rejected)
        if rejected:
            print(f"🙉 忽略疑似小七自己的声音: {text} ({ratio:.1f} dB)")
            return
        tail = int(get_barge_in_setting("keyword_tail_ms", 100)) * 16
        self.keyword_at = position
        self.listen_from = None if position is None else max(0, position - tail)
        print(f"✋ 打断小七: {text}")
        self._begin_session(Step.on_barge_in, ignored_steps=(Step.on_interrupt,))

    def on_exit_words(self, text):
        """用户说了退出词（拜拜、再见……）：不等超时，马上退出唤醒"""
        print(f"👋 退出词: {text}")
        self._begin_session(Step.on_exit_words, ignored_steps=(Step.idle, Step.on_interrupt))

    def on_tts_end(self, session_id):
        """TTS结束"""
        self._begin_session(
            Step.on_tts_end,
            ignored_steps=(Step.idle, Step.on_interrupt, Step.on_tts_end, Step.on_barge_in,
                           Step.on_exit_words),
        )

    def on_tts_start(self, session_id):
        """TTS 开始。服务端的连接 ID 不是本地对话轮次。"""
        if get_env('CLI'):
            owner = self._set_step(Step.on_tts_start, ignored_steps=(Step.on_interrupt,))
            if owner is not None:
                self.listening_led.advance(owner, 'speaking')

    def on_speech(self, speech_buffer: bytes):
        """检测到声音（开始说话"""
        self.update_step(Step.on_speech, speech_buffer)

    def on_silence(self):
        """检测到静音（说话结束）"""
        self.update_step(Step.on_silence)

    def on_stt(self, exit_after_answer=False):
        """服务端识别出了用户说的话

        exit_after_answer: 话里带着告别（“关灯，拜拜”），回答完就退出唤醒，不再接着听。
        """
        with self.state_lock:
            self.exit_after_answer = exit_after_answer
        self.update_step(Step.on_stt)

    def request_end_after_reply(self):
        """The current request was for the music; end the conversation once it is answered."""
        with self.state_lock:
            if self.current_step != Step.on_interrupt:
                self.end_after_reply = True

    def session_active(self):
        """Keep music quiet for the bridge conversation or native capture."""
        if self._wake_pending is not None:
            return True  # the volume watchdog must not undo a pause while waiting for silence
        if self.current_step == Step.on_interrupt:
            turn = self.native_turn
            return bool(turn and turn.final_at is None and time.monotonic() < turn.listen_until)
        # The state is already idle while the goodbye and its echo guard play.
        return self.current_step != Step.idle or self._exit_prompt_session == self.session_id

    def _on_session_done(self, future):
        with self.state_lock:
            if self.session_future is future:
                self.session_future = None
        try:
            future.result()
        except concurrent.futures.CancelledError:
            pass
        except Exception as error:
            print(f"❌ 对话状态机异常: {error}")

    def start_session(self, session_id, trigger_step, **context):
        xiaozhi = get_xiaozhi()
        loop = getattr(xiaozhi, "loop", None)
        if not loop or loop.is_closed() or not loop.is_running():
            print("❌ 对话状态机异常: 主事件循环不可用")
            return

        future = asyncio.run_coroutine_threadsafe(
            self.__start_session(session_id, trigger_step, **context), loop
        )
        with self.state_lock:
            previous_future = self.session_future
            self.session_future = future
        if previous_future and not previous_future.done():
            previous_future.cancel()
        future.add_done_callback(self._on_session_done)

    async def __start_session(self, session_id, trigger_step, *, music_keyword=None):
        if not get_env("CLI"):
            return

        if not self._is_current_session(session_id):
            return
        # 上一轮收到 STT 后协程已经返回，但回答灯仍归它所有。
        self.listening_led.stop(native=trigger_step == Step.on_interrupt)
        with self.state_lock:
            exit_after_answer, self.exit_after_answer = self.exit_after_answer, False
            # Only the answer to the music request itself ends the conversation;
            # a new wake or barge-in starts over.
            end_after_reply, self.end_after_reply = self.end_after_reply, False
        exit_after_answer = exit_after_answer or (end_after_reply and trigger_step == Step.on_tts_end)

        local = APP_CONFIG['wakeup'].get('local_gateway') is True
        player = guarded_player()
        followup = bool(player and player.awaiting() and trigger_step == Step.on_tts_end)
        guarded = bool(player and (player.playing or getattr(player, 'cast_paused', False) or followup))
        if guarded and trigger_step == Step.on_tts_end and not followup:
            exit_after_answer = True
            HEALTH.emit('music_listen_end')
        vad = get_vad()
        codec = get_audio_codec()
        speaker = get_speaker()
        xiaozhi = get_xiaozhi()

        # 先取消之前的 VAD 检测和音频输入输出流
        xiaozhi.set_device_state(DeviceState.IDLE)
        listen_from = keyword_at = None
        if trigger_step in (Step.on_barge_in, Step.on_music_wake, Step.on_interrupt):
            listen_from, self.listen_from = self.listen_from, None
            keyword_at, self.keyword_at = self.keyword_at, None
            # Whatever the server still sends for the interrupted reply is dropped.
            xiaozhi.ignore_tts_until_stt()
        if trigger_step == Step.on_interrupt:
            music = get_music()
            turn = self.native_turn
            if music and turn:
                music.player.take_over(turn, lambda: self.native_turn is turn, get_xiaoai(),
                                       lambda: self.native_block)
            # Neither a stalled network abort nor audio cleanup should delay the other.
            results = await asyncio.gather(xiaozhi.abort_tts_output(native=True),
                                           xiaozhi.protocol.send_abort_speaking(AbortReason.ABORT),
                                           return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    HEALTH.emit('native_abort_failed', reason=type(result).__name__)
            return  # Native XiaoAI handles its own microphone and prompt.
        # TTS 正常结束时不要反向取消刚完成的任务。所有状态切换均在
        # XiaoZhi.loop 上执行，避免跨事件循环等待 Task。
        if trigger_step != Step.on_tts_end:
            await xiaozhi.abort_tts_output()
        if not self._is_current_session(session_id):
            return
        if trigger_step == Step.on_exit_words:
            # Stop the server's answer to "拜拜" (it would not be played, see
            # ignore_tts_until_stt) and say goodbye at once. After "退出" or
            # "关闭" the server closes the connection itself.
            try:
                await xiaozhi.protocol.send_abort_speaking(AbortReason.ABORT)
            except Exception as error:
                print(f"⚠️ 退出时通知服务端失败: {error}")
            await self._end_session(session_id, xiaozhi, speaker, reason="exit_words")
            return
        if trigger_step == Step.on_tts_end and exit_after_answer:
            # The answer already said goodbye; no second goodbye.
            print("👋 回答完了，退出唤醒")
            await self._end_session(session_id, xiaozhi, speaker, reason="exit_after_answer",
                                    goodbye=False)
            return
        await xiaozhi.protocol.send_abort_speaking(AbortReason.ABORT)
        if not self._is_current_session(session_id):
            return

        if music_keyword is not None:
            # 先停掉上一轮收音，再播放问候。不要回放包含问候语的麦克风历史。
            if not await self._wake_prompt(music_keyword, 'kws'):
                await self._end_session(session_id, xiaozhi, speaker, reason='wake_cancelled', goodbye=False)
                return
            if not self._is_current_session(session_id):
                return

        if trigger_step == Step.on_barge_in:
            # A short tone instead of the wake greeting; listen at once. The
            # tone's echo is cancelled like 小七's voice.
            self._play_tone(speaker, get_barge_in_setting("prompt_tone", ""))

        # 只留一小段时间避开音箱自己的余音，然后马上开始听。
        # 以前要先等到 0.5s 安静才开始听，用户一接话就会被丢掉。
        if trigger_step == Step.on_tts_end:
            await asyncio.sleep(get_vad_setting("tts_end_guard_ms", 300) / 1000)
            if not self._is_current_session(session_id):
                return

        # 小爱转入、打断和追问不一定经过关键词唤醒。每轮收音前都重新压低音乐，
        # 但不要让音箱控制超时阻塞收音，或让旧会话重新开启 VAD。
        if get_music():
            try:
                await asyncio.wait_for(self._music("on_listen"), 0.5)
            except asyncio.TimeoutError:
                pass  # 播放器会在会话期间重试。
        if not self._is_current_session(session_id):
            return

        # 等待开口时设备状态仍是 IDLE，但用户此时已经可以说话。
        print(f"🎙️ 等待用户说话: session={session_id} trigger={trigger_step}")
        limit = 10 if guarded else (30 if local else None)
        self.listening_led.start(speaker, session_id)
        captured = False
        try:
            if listen_from is None:
                vad.resume("speech")
            else:
                vad.resume("speech", since=listen_from)
            timeout = APP_CONFIG['wakeup']['timeout']
            step, speech_buffer = await self.wait_next_step(
                session_id, timeout=min(timeout, 6) if guarded else timeout,
            )
            heard_speech = step == Step.on_speech
            if heard_speech:
                speech_end = getattr(vad, "read_position", None)
                if listen_from is not None and keyword_at is not None and speech_end is not None:
                    speech_buffer = self._with_lookback(speech_buffer, speech_end, listen_from, keyword_at)
                set_speech_frames(speech_buffer)
                if speech_end is None:
                    codec.input_stream.start_stream()  # 开启录音
                else:
                    # After a barge-in the VAD is still catching up with the replayed
                    # audio when it hears speech; continuing from "now" lost 0.2-0.35 s
                    # ("宁波市中心" became "播中心"). Continue where it stopped reading.
                    codec.input_stream.start_stream(since=speech_end)
                await xiaozhi.protocol.send_start_listening(ListeningMode.MANUAL)
                xiaozhi.set_device_state(DeviceState.LISTENING)

                # 等待说话结束
                vad.resume("silence")
                step, _ = await self.wait_next_step(session_id, timeout=limit)
                captured = step == Step.on_silence
        finally:
            if not captured:
                self.listening_led.stop(session_id, native=self.current_step == Step.on_interrupt)

        if not heard_speech:
            if step == "timeout":
                await self._end_session(session_id, xiaozhi, speaker, goodbye=not (guarded or local))
            return
        if step == 'timeout' and limit is not None:
            # Continuous background playback is not a command. Discard, don't transcribe.
            xiaozhi.set_device_state(DeviceState.IDLE)
            HEALTH.emit('music_listen_timeout' if guarded else 'voice_noise_timeout')
            try:
                await xiaozhi.protocol.send_abort_speaking(AbortReason.ABORT)
            finally:
                await self._end_session(session_id, xiaozhi, speaker,
                                        reason='music_noise' if guarded else 'voice_noise', goodbye=False)
            return
        if step != Step.on_silence:
            return

        # 收音结束后切换到原生过渡灯。收到 STT 后由 TTS 或下一轮会话接手。
        self.listening_led.advance(session_id, 'thinking')
        try:
            # Only a fresh captured bridge utterance can accept STT again.
            with self.state_lock:
                if self.session_id != session_id:
                    return
                self.native_block = False
            await xiaozhi.protocol.send_stop_listening()
            xiaozhi.set_device_state(DeviceState.IDLE)

            # 服务端没识别出内容时不会回复，也就不会再触发 TTS 结束。
            # 本地网关没有识别结果时直接结束，避免重说提示被麦克风再录进去。
            step, _ = await self.wait_next_step(
                session_id, timeout=get_vad_setting("no_reply_timeout", 5)
            )
        finally:
            if step not in (Step.on_stt, Step.on_tts_start):
                self.listening_led.stop(session_id, native=self.current_step == Step.on_interrupt)
        if step != "timeout":
            return
        if guarded or local:
            HEALTH.emit('music_listen_timeout' if guarded else 'voice_empty')
            await self._end_session(session_id, xiaozhi, speaker,
                                    reason='music_empty' if guarded else 'voice_empty', goodbye=False)
            return
        print("🤷 没有识别到用户说的内容，提示重说")
        prompt = get_vad_setting("no_reply_prompt", "我没听清，再说一遍？")
        if prompt:
            await speaker.play(text=prompt)
        if self._is_current_session(session_id):
            self._begin_session(Step.on_tts_end)

    @staticmethod
    def _with_lookback(speech, speech_end, listen_from, keyword_at):
        """Said in one breath ("你好小七宁波市中心在哪里"), the request starts
        as the keyword ends, but the keyword is recognized up to ~0.4 s later.
        The VAD starts just before the hit so the end of "七" cannot pass for
        speech; the recognizer gets audio from further back. SenseVoice ignored
        that leading tail in every recorded case. Only when the VAD buffer
        reaches back to where listening began: otherwise it already holds the
        pause before the request and nothing was cut."""
        start = speech_end - len(speech) // 2
        if start > listen_from:
            return speech
        lookback = int(get_barge_in_setting("speech_lookback_ms", 350)) * 16
        return GlobalStream.recent(keyword_at - lookback, start) + bytes(speech)

    def _play_tone(self, speaker, path):
        if not path:
            return
        task = asyncio.ensure_future(
            speaker.run_shell(f"miplayer -f {shlex.quote(path)} >/dev/null 2>&1", timeout=3000)
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _end_session(self, session_id, xiaozhi, speaker, reason="no_speech_timeout",
                           goodbye=True):
        with self.state_lock:
            if session_id != self.session_id:
                return
            self._exit_prompt_session = session_id
            self.current_step = Step.idle
        kws = get_kws()
        kws.pause()
        HEALTH.emit("session_exit_start", session_id=session_id, reason=reason)
        try:
            # IDLE stops VAD and the conversation streams. KWS has its own
            # stream, so keep it paused through the goodbye and its echo.
            xiaozhi.set_device_state(DeviceState.IDLE)
            print("👋 已退出唤醒")
            after_wakeup = APP_CONFIG["wakeup"].get("after_wakeup") if goodbye else None
            if callable(after_wakeup):
                HEALTH.emit("session_exit_prompt_start", session_id=session_id)
                try:
                    await after_wakeup(speaker)
                except Exception as error:
                    HEALTH.emit("session_exit_prompt_error", session_id=session_id, error=type(error).__name__)
                    print(f"❌ 退出提示播放失败: {error}")
                else:
                    HEALTH.emit("session_exit_prompt_end", session_id=session_id)
                guard_ms = max(0, APP_CONFIG["wakeup"].get("exit_guard_ms", 300))
                await asyncio.sleep(guard_ms / 1000)
                HEALTH.emit("session_exit_guard_end", session_id=session_id, guard_ms=guard_ms)
        except asyncio.CancelledError:
            HEALTH.emit("session_exit_cancelled", session_id=session_id)
            raise
        finally:
            # resume only requests a reset; the inference thread owns the model.
            # Nested pauses keep an interrupted exit from unpausing a new wake.
            with self.state_lock:
                if self._exit_prompt_session == session_id:
                    self._exit_prompt_session = None
            kws.resume(reason="session_exit")
            HEALTH.emit("session_exit_end", session_id=session_id, kws_paused=kws.paused)
            self._in_background(self._music("on_session_end"))

    def _in_background(self, coro):
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    @staticmethod
    async def _music(event):
        """Notify the music player of wake, listening and session exit."""
        music = get_music()
        if not music:
            return
        try:
            return await getattr(music, event)()
        except Exception as error:
            print(f"⚠️ 调整音乐音量失败: {error}")
            return False

    async def _speaker_quiet(self, player, current):
        device = get_xiaoai()
        if getattr(device, 'mode', None) != 'xiaoai':
            return True
        busy = get_speaker().status == 'playing'
        if player and player.playing:
            return not busy  # the private mixer only quiets home music
        paused = bool(player and player.cast_paused)
        turn = self.native_turn or self._last_native
        now = time.monotonic()
        seen, sound = device.output_times()
        # A stalled stream after speech cannot prove that the speaker went quiet.
        unfinished = sound is not None and (seen is None or seen - sound < 0.8)
        if not (paused or busy or unfinished or (turn and turn.awaiting_reply(device, now))):
            return True
        if not paused and busy and not turn:
            return False  # media still active, no confirmed pause
        HEALTH.emit('bridge_wait_quiet', paused=paused)

        def ready():
            return not (turn and turn.awaiting_reply(device, time.monotonic()))

        if not await wait_quiet(device, current, ready=ready):
            return False
        # A Speak packet may have arrived while the media status RPC was in flight.
        from xiaozhi.services.music.cast_playback import CastPlayback
        state = await CastPlayback(get_speaker().run_shell, expires=0).state()
        if not current() or not ready() or not output_quiet(device, 0, 0.8, time.monotonic()):
            return False
        if paused:
            return state == 'paused' and player.cast_paused
        if state == 'unknown':
            return (not busy and get_speaker().status in ('idle', 'paused')
                    and not (player and player.recent_cast))
        return state in ('idle', 'paused')

    async def wakeup(self, text, source, position=None):
        owner = self.session_id
        if source != 'kws':
            if await self._wake_prompt(text, source) and self._is_current_session(owner):
                self.on_wakeup()
            return
        self._wake_attempt += 1
        attempt = self._wake_pending = self._wake_attempt

        def current():
            return self._wake_pending == attempt and self._is_current_session(owner)

        try:
            if self.native_turn:
                self.native_turn.blocked = True
            player = guarded_player()
            try:
                ready = await asyncio.wait_for(asyncio.shield(self._music('on_wake')), 1.5)
            except asyncio.TimeoutError:
                ready = False
            if not current():
                return
            if ready is False or not await self._speaker_quiet(player, current):
                HEALTH.emit('music_wake_blocked')
                if current() and player and hasattr(player, 'cancel_native_resume'):
                    # Invalidate a shielded pause even if its acknowledgement is late.
                    player.cancel_native_resume()
                return
            if not current():
                return
            if player and (player.playing or getattr(player, 'cast_paused', False)):
                greeting = APP_CONFIG['wakeup'].get('music_greeting', True)
                HEALTH.emit('music_wake', greeting=greeting)
                self.keyword_at = None if greeting else position
                self.listen_from = max(0, position - 1600) if self.keyword_at is not None else None
                self._begin_session(Step.on_music_wake, wake_attempt=attempt,
                                    music_keyword=text if greeting else None)
                return
            turn = self._last_native
            reply = turn.reply_at if turn else None
            if await self._wake_prompt(text, source) and current():
                if turn and turn.reply_at != reply:
                    HEALTH.emit('native_late_reply')
                    return
                self._begin_session(Step.on_wakeup, wake_attempt=attempt)
        finally:
            if self._wake_pending == attempt:
                self._wake_pending = None

    async def _wake_prompt(self, text, source):
        before_wakeup = APP_CONFIG["wakeup"]["before_wakeup"]
        # 仅本地唤醒在小智循环上执行。原生转入在另一个循环，灯仍由固件控制。
        owner = object()
        get_kws().pause()  # 暂停 KWS 检测
        try:
            if source == 'kws':
                self.listening_led.start(get_speaker(), owner, 'wake')
            return await before_wakeup(get_speaker(), text, source)
        except Exception as error:
            print(f"❌ 唤醒处理失败: {error}")
            return False
        finally:
            if source == 'kws':
                self.listening_led.stop(owner, native=self.current_step == Step.on_interrupt)
            get_kws().resume()  # 恢复 KWS 检测


EventManager = __EventManager()
