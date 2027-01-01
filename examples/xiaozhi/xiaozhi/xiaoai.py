import argparse
import asyncio
import threading
import json
import time

import numpy as np
import open_xiaoai_server

from config import APP_CONFIG
from xiaozhi.event import EventManager
from xiaozhi.ref import get_music, get_speaker, get_xiaozhi, set_xiaoai
from xiaozhi.services.protocols.typing import DeviceState
from xiaozhi.services.audio.aec import SubbandEchoCanceller
from xiaozhi.services.audio.stream import GlobalStream
from xiaozhi.services.audio.health import HEALTH
from xiaozhi.services.speaker import SpeakerManager
from xiaozhi.utils.base import json_decode

ASCII_BANNER = """
▄▖      ▖▖▘    ▄▖▄▖
▌▌▛▌█▌▛▌▚▘▌▀▌▛▌▌▌▐ 
▙▌▙▌▙▖▌▌▌▌▌█▌▙▌▛▌▟▖
  ▌                
                                                                                                                
v1.0.0  by: https://del.wang
"""


# The speaker records one microphone plus a loopback of its own playback
# (see the client's echo_ref); the bridge cancels the echo.
DEFAULT_ECHO_CAPTURE = {
    "pcm": "Capture",
    "channels": 4,
    "sample_rate": 48000,
    "mic_channel": 0,
    "ref_channel": 3,
    "mic_shift": 14,
    "ref_shift": 16,
}
# Echo-reference frames older than this mean the speaker stopped sending them.
ECHO_REFERENCE_STALE_S = 2.0


class XiaoAI:
    mode = "xiaoai"
    speaker = SpeakerManager()
    async_loop: asyncio.AbstractEventLoop = None
    echo = None  # SubbandEchoCanceller, created on the first stereo frame
    echo_gain = 1.0
    _echo_seen = None
    _output_at = None
    reference_since = None  # first packet of the current continuous reference
    _music_peak = 0.0
    _music_until = -1  # end of delayed music and room tail in GlobalStream
    # GlobalStream input up to this sample may still carry (cancelled) playback.
    echo_until = -1

    @classmethod
    def setup_mode(cls):
        set_xiaoai(cls)
        parser = argparse.ArgumentParser(
            description="小爱音箱接入小智 AI | by: https://del.wang"
        )
        parser.add_argument(
            "--mode",
            type=str,
            choices=["xiaoai", "xiaozhi"],
            default="xiaoai",
            help="运行模式：【xiaoai】使用小爱音箱的输入输出音频（默认）、【xiaozhi】使用本地电脑的输入输出音频",
        )
        args = parser.parse_args()
        if args.mode == "xiaozhi":
            cls.mode = "xiaozhi"

    @classmethod
    def on_input_data(cls, data: bytes):
        HEALTH.pcm(np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0)
        cls._feed_input(data)

    @classmethod
    def _feed_input(cls, data):
        audio_array = np.frombuffer(data, dtype=np.uint16)
        GlobalStream.input(audio_array.tobytes())

    @classmethod
    def on_input_packet(cls, packet):
        data, metadata = packet
        metadata = json.loads(metadata)
        if metadata.get("layout") == "mic_ref":
            data = cls._cancel_echo(data)
        HEALTH.pcm(np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0, metadata)
        cls._feed_input(data)

    @classmethod
    def _music_playing(cls):
        # Cast receipts may outlive playback. Only trust a local player or
        # the speaker's actual media status, never poll it on the audio thread.
        if getattr(get_xiaozhi(), 'device_state', None) == DeviceState.SPEAKING:
            return False
        player = getattr(get_music(), 'player', None)
        return bool(getattr(player, 'playing', False) or
                    (cls.speaker.status == 'playing' and not getattr(player, 'cast_paused', False)))

    @classmethod
    def _input_gain(cls, samples, limit):
        # Follow the peak with instant attack and a 250 ms decay. Unlike a
        # per-packet maximum this gives the same result at any packet size.
        if limit is None or not len(samples):
            cls._music_peak = 0.0
            return cls.echo_gain
        decay = np.exp(-np.arange(1, len(samples) + 1) / (0.25 * cls.echo.sample_rate))
        peaks = np.maximum.accumulate(np.abs(samples) / decay)
        peaks = np.maximum(peaks, cls._music_peak) * decay
        cls._music_peak = float(peaks[-1])
        return np.minimum(cls.echo_gain, (32767 * limit) / np.maximum(peaks, 1e-9))

    @classmethod
    def _cancel_echo(cls, data):
        """Stereo [mic, playback] S16 in, the microphone without the
        playback out, as mono S16 at the level the rest expects."""
        frames = np.frombuffer(data, dtype="<i2").reshape(-1, 2)
        settings = APP_CONFIG.get("barge_in", {}).get("echo_canceller", {})
        position = GlobalStream.samples
        if cls.echo is None or cls.echo.recent_end != position or not cls.echo_reference_live():
            # A mono interval or a stalled stream breaks sample alignment.
            # Never replay a previous capture's buffered audio or decisions.
            cls._music_peak = 0.0
            cls._output_at = None
            cls.reference_since = None
            cls._music_until = cls.echo_until = -1
            cls.echo = SubbandEchoCanceller(
                taps=int(settings.get("taps", 8)),
                tau_s=float(settings.get("tau_s", 3.0)),
            )
            cls.echo_gain = float(settings.get("output_gain", 64))
        music = cls._music_playing()
        cleaned = cls.echo.process(frames[:, 0], frames[:, 1], music=music, position=position)
        now = time.monotonic()
        if cls.reference_since is None or cls._echo_seen is None or now - cls._echo_seen > 0.5:
            cls.reference_since = now
        active = cls.echo.reference_active(frames[:, 1], music)
        if active:
            cls._output_at = now
        cls._echo_seen = now
        if active:
            # This packet's echo reaches the output one canceller delay later
            # and the room keeps ringing a little after that.
            hangover = int(APP_CONFIG.get("barge_in", {}).get("echo_vad_hangover_ms", 300)) * 16
            cls.echo_until = position + len(frames) + cls.echo.delay + hangover
            if music:
                cls._music_until = cls.echo_until
        # The player can stop before its last samples leave the canceller.
        # Limit just that prefix, even if a packet spans the end of the tail.
        protected = min(len(cleaned), max(0, cls._music_until - position))
        limit = settings.get('music_peak_limit', 0.9)
        if limit is None or not 0 < limit <= 1:
            protected = 0
        gain = cls._input_gain(cleaned[:protected], limit)
        # The canceller retains the unscaled signal for near-end decisions.
        scaled = np.empty_like(cleaned)
        scaled[:protected] = cleaned[:protected] * gain
        scaled[protected:] = cleaned[protected:] * cls.echo_gain
        if protected < len(cleaned):
            cls._music_peak = 0.0
        reduction = cls.echo.reduction_db()
        HEALTH.update(aec_ref_active=cls.echo.ref_active, aec_music=music,
                      aec_input_gain=round(float(np.min(gain)), 2),
                      aec_reduction_db=None if reduction is None else round(reduction, 1))
        return np.clip(np.round(scaled), -32768, 32767).astype("<i2").tobytes()

    @classmethod
    def music_near_end_db(cls, end, *, wake=False):
        """Judge only live, music-backed samples, before gain or clipping."""
        echo = cls.echo
        if echo is None or end is None or end > cls._music_until or not cls.echo_reference_live():
            return None
        if wake:
            return echo.near_end_ratio_db(music=True, end=end)
        # Three Silero frames: enough to reject sustained leakage, short
        # enough to follow speech onset and not delay the end of a command.
        return echo.near_end_ratio_db(window_s=0.096, slice_s=0.096, music=True, end=end)

    @classmethod
    def output_times(cls):
        # Use timestamps of actual loopback packets, never silence inferred from a stalled stream.
        return cls._echo_seen, cls._output_at

    @classmethod
    def echo_reference_live(cls):
        seen = cls._echo_seen
        return seen is not None and time.monotonic() - seen < ECHO_REFERENCE_STALE_S

    @classmethod
    def on_health_event(cls, event):
        record = json.loads(event)
        HEALTH.emit(record["event"], **record.get("fields", {}))
        if record['event'] in ('connected', 'disconnected'):
            cls._echo_seen = cls._output_at = cls.reference_since = None
            cls.speaker.status = 'idle'
            EventManager.speaker_changed()
            music = get_music()
            if music and not music.loop.is_closed():
                music.loop.call_soon_threadsafe(music.player.speaker_changed)

    @classmethod
    def on_output_data(cls, data: bytes):
        async def on_output_data_async(data: bytes):
            return await open_xiaoai_server.on_output_data(data)

        asyncio.run_coroutine_threadsafe(
            on_output_data_async(data),
            cls.async_loop,
        )

    @classmethod
    async def run_shell(cls, script: str, timeout: float = 10 * 1000):
        return await open_xiaoai_server.run_shell(script, timeout)

    @classmethod
    async def on_event(cls, event: str):
        event_json = json_decode(event) or {}
        event_data = event_json.get("data", {})
        event_type = event_json.get("event")

        if not event_json.get("event"):
            return

        if event_type == "instruction" and event_data.get("NewLine"):
            line = json_decode(event_data.get("NewLine"))
            header = (line or {}).get('header') or {}
            namespace, name = header.get('namespace'), header.get('name')
            dialog = header.get('dialog_id')
            if namespace == 'SpeechRecognizer' and name == 'RecognizeResult':
                payload = line.get("payload", {})
                results = payload.get("results") or []
                text = results[0].get("text") if results else ""
                if payload.get("is_final"):
                    if text:
                        print(f"🔥 收到指令: {text}")
                    await EventManager.on_native_final(text, dialog)
                elif not text and not payload.get("is_vad_begin"):
                    print("🔥 唤醒小爱")
                    EventManager.on_interrupt(dialog)
                else:
                    EventManager.on_native_speech(dialog)
            elif namespace in ('AudioPlayer', 'PlaybackController', 'VideoPlayer'):
                EventManager.on_native_media()
            elif namespace == 'SpeechSynthesizer' and name == 'Speak':
                EventManager.on_native_reply(dialog)
        elif event_type == "playing":
            get_speaker().status = event_data.lower()
            if get_speaker().status == 'playing':
                EventManager.on_native_media()

    @classmethod
    def __init_background_event_loop(cls):
        def run_event_loop():
            cls.async_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(cls.async_loop)
            cls.async_loop.run_forever()

        thread = threading.Thread(target=run_event_loop, daemon=True)
        thread.start()

    @classmethod
    def __on_event(cls, event: str):
        asyncio.run_coroutine_threadsafe(
            cls.on_event(event),
            cls.async_loop,
        )

    @classmethod
    async def init_xiaoai(cls):
        from xiaozhi.ref import get_kws, get_xiaozhi
        missing_reference = False

        def probe():
            nonlocal missing_reference
            live = cls.echo_reference_live()
            age = HEALTH.peek()['input_age_ms']
            missing = bool(barge_in.get('echo_reference') and not live and age is not None and age < 1000)
            if missing and not missing_reference:
                print('⚠️ 音箱有录音但未收到播放回采，无法消除外放回声，请检查音箱客户端版本和回采声道')
                HEALTH.emit('echo_reference_missing')
            missing_reference = missing
            kws = get_kws()
            stream = getattr(kws, "stream", None)
            state = getattr(get_xiaozhi(), "device_state", None)
            return {"echo_reference_live": live,
                    "kws_paused": bool(getattr(kws, "paused", False)), "device_state": getattr(state, "name", str(state)),
                    "kws_reset_pending": getattr(kws, "_reset_reason", None) is not None,
                    "kws_thread_alive": bool(getattr(kws, "thread", None) and kws.thread.is_alive()),
                    "kws_buffer_samples": len(getattr(stream, "input_bytes", [])) // 2}
        barge_in = APP_CONFIG.get("barge_in", {})
        HEALTH.start(probe)
        GlobalStream.on_output_data = cls.on_output_data
        if barge_in.get("echo_reference", False):
            capture = {**DEFAULT_ECHO_CAPTURE, **barge_in.get("capture", {})}
            open_xiaoai_server.set_echo_ref(json.dumps(capture))
            print("🔁 请音箱同时发送播放回采，用于消除回声"
                  + ("；小七说话时可以喊唤醒词打断" if barge_in.get("enabled") else ""))
        open_xiaoai_server.register_fn("on_input_data", cls.on_input_data)
        open_xiaoai_server.register_fn("on_input_packet", cls.on_input_packet)
        open_xiaoai_server.register_fn("on_health_event", cls.on_health_event)
        open_xiaoai_server.register_fn("on_event", cls.__on_event)
        cls.__init_background_event_loop()
        print(ASCII_BANNER)
        await open_xiaoai_server.start_server()
