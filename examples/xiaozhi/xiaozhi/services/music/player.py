"""Plays the library on the speaker, apart from 小七's voice.

The speaker's own miplayer streams each song from the bridge's HTTP server.
It runs as a copy named xqmusic: native TTS stops its clips with
`killall miplayer`, which matches the executable and must not stop the
music. Its ALSA output goes through an extra softvol, "xqmusicvol", on top of
the master volume (a private ALSA config, only for this process). Calling
"你好小七" turns that one down, so the music gets quieter while 小七's
answer keeps its volume.
"""

import asyncio
import json
import random
import re
import secrets
import shlex
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import NamedTuple

import requests

from xiaozhi.services.audio.health import HEALTH
from xiaozhi.ref import get_speaker, get_xiaoai
from xiaozhi.services.native_turn import wait_quiet, output_quiet
from xiaozhi.services.music.cast_playback import CastPlayback
from xiaozhi.services.music.intent import Intent, clean, parse, version_number, voice_song
from xiaozhi.services.music.library import Found, Track

SPEAKER_DIR = "/tmp/xq-music"
# The softvol spans 51 dB in 255 steps.
STEP_DB = 51 / 255
# A song that ends this soon failed to play (bad file, no network).
QUICK_FAIL_S = 3.0
MAX_FAILURES = 3
# One wait on the speaker covers this long; then it is asked again.
WAIT_S = 30
# A late "ended" after the speaker reconnects is not a normal end of track.
PLAYBACK_STALE_S = 3 * WAIT_S

SETUP = r"""
d=/tmp/xq-music
mkdir -p $d && cd $d || exit 1
[ -x xqmusic ] || cp /usr/bin/miplayer xqmusic
if [ ! -s alsa.conf ]; then
  sed 's#"/etc/asound.conf"#"/tmp/xq-music/asound.conf"#' /usr/share/alsa/alsa.conf > alsa.conf.new
  { cat /etc/asound.conf; cat <<'EOF'

# xiaoqi music: its own volume on top of the master volume
pcm.!default {
    type plug
    slave.pcm "xq_music"
}
pcm.xq_music {
    type softvol
    slave.pcm "Playback"
    control {
        name "xqmusicvol"
        card 0
    }
    min_dB -51.0
    max_dB 0.0
}
EOF
  } > asound.conf && mv alsa.conf.new alsa.conf
fi
amixer cget name=xqmusicvol >/dev/null 2>&1 || head -c 3840 /dev/zero | ALSA_CONFIG_PATH=$d/alsa.conf aplay -q -t raw -f S16_LE -r 48000 -c 2 - 2>/dev/null
"""

# Retire a suspended decoder without briefly making it audible again. Leave
# normal players on their existing graceful shutdown path.
STOP_PLAYER = """
for p in $(pidof xqmusic); do
  if grep -q '^State:.*T' /proc/$p/status 2>/dev/null; then kill -9 "$p"; fi
done
killall xqmusic 2>/dev/null
"""

START = STOP_PLAYER + """
amixer -q cset name=xqmusicvol {volume}
ALSA_CONFIG_PATH=/tmp/xq-music/alsa.conf ./xqmusic -f {url} >/dev/null 2>&1 </dev/null &
echo $! > pid
echo "pid=$!"
"""

WAIT = """
i=0
while [ $i -lt {seconds} ]; do
  kill -0 {pid} 2>/dev/null || {{ echo ended; exit 0; }}
  sleep 1
  i=$((i+1))
done
echo running
"""

STOP = STOP_PLAYER + """
rm -f /tmp/xq-music/pid
i=0
while pidof xqmusic >/dev/null; do
  [ $i -lt 10 ] || exit 1
  sleep 0.05
  i=$((i+1))
done
exit 0
"""

# Hold the decoder, stream and exact position even for non-seekable Songloft
# tracks. Never signal a pid that no longer identifies our own player.
OWN_PLAYER = '''p={pid}
[ "$(cat /tmp/xq-music/pid)" = "$p" ] && [ "$(readlink /proc/$p/exe)" = /tmp/xq-music/xqmusic ] || exit 1
'''
FREEZE = OWN_PLAYER + '''kill -STOP "$p" || exit 1
i=0
while [ $i -lt 10 ]; do
  grep -q '^State:.*T' /proc/$p/status && exit 0
  sleep 0.02
  i=$((i+1))
done
exit 1'''
THAW = OWN_PLAYER + '''grep -q '^State:.*T' /proc/$p/status || exit 1
[ "$(mphelper mute_stat)" = 0 ] || exit 1
amixer -q cset name=xqmusicvol {volume} && kill -CONT "$p"'''

# Where the speaker reaches the bridge (the address its client connected to).
BRIDGE_ADDRESS = (
    "netstat -tn 2>/dev/null | awk '$6==\"ESTABLISHED\" && $5 ~ /:4399$/ {print $5; exit}'"
)

DEFAULT_REPLIES = {
    "play_track": "好的，{artist}的{title}。",
    "play_title": "好的，{title}。",
    "play_artist": "好的，播放{artist}的歌。",
    "play_missing": "没找到{title}，先放{artist}的歌。",
    "play_all": "好的，先放{artist}的{title}。",
    "play_all_title": "好的，先放{title}。",
    "not_found": "曲库里没找到{query}。",
    "now_playing": "这是{artist}的{title}。",
    "now_playing_title": "这首是{title}。",
    "now_playing_album": "这首是{artist}的{title}，出自{album}。",
    "now_playing_no_album": "这首是{artist}的{title}，不知道是哪张专辑。",
    "library_count": "曲库里一共有{count}首歌，{singers}位歌手。",
    "library_artists": "曲库里有{singers}位歌手，歌比较多的有{top}。",
    "library_has_track": "有，{artist}的{title}。",
    "library_has_artist": "有，{artist}的歌有{count}首。",
    "library_missing_title": "有{artist}的歌，但没有{title}。",
    "library_missing": "曲库里没有{query}。",
    "not_ready": "曲库还在整理，等一下再试。",
    "error": "音箱没有响应，等一下再试。",
    "stop": "",
    "next": "",
    "prev": "",
    "resume": "",
    "mode_repeat_one": "好的，单曲循环。",
    "mode_shuffle": "好的，随机播放。",
    "mode_sequence": "好的，顺序播放。",
}
NOT_HANDLED = {"handled": False, "say": "", "end": False}


class MusicError(Exception):
    pass


@dataclass
class MusicSettings:
    enabled: bool = False
    library: str = "/music"
    http_port: int = 4400
    # How the speaker reaches the bridge's HTTP server; empty: the address its
    # client connected to.
    base_url: str = ""
    # How much quieter the music gets while 小七 listens and answers (dB).
    duck_db: float = 20.0
    # The music's own level below 小七's voice (dB, 0: as loud).
    music_db: float = 0.0
    # Ducking ends this long after the wake word at the latest when no
    # conversation follows (the wake prompt plays before one starts).
    duck_hold_s: float = 8.0
    formats: list = field(default_factory=lambda: ["mp3", "flac", "wav", "m4a", "ogg", "aac"])
    exclude_dirs: list = field(default_factory=lambda: ["Podcasts", "Lyrics", "Images", "Album Artwork"])
    aliases: dict = field(default_factory=dict)
    replies: dict = field(default_factory=dict)
    index_path: str = "/app/logs/music-index.json"
    rescan_minutes: float = 10.0
    backend: str = "folder"
    songloft_url: str = ""
    songloft_dav_plugin: str = ""
    songloft_netease_metadata: bool = False
    songloft_netease_live_search: bool = False
    songloft_netease_cast: bool = False
    music_autoplay: bool = True
    voice_recovery: bool = False
    pause_native_on_wake: bool = False
    title_corrections: dict = field(default_factory=dict)
    suggest_title: object = None
    rewrite_song: object = None
    song_history: object = None

    @classmethod
    def from_config(cls, config):
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in (config or {}).items() if k in known})


def shell_results(run_shell):
    """XiaoAI.run_shell answers with the client's JSON ({"stdout", "stderr",
    "exit_code"}); the player reads .stdout like SpeakerManager's results."""
    async def run(script, timeout=10000):
        raw = await run_shell(script, timeout)
        if isinstance(raw, (str, bytes)):
            data = json.loads(raw)
            return SimpleNamespace(stdout=data.get("stdout") or "", stderr=data.get("stderr") or "",
                                   exit_code=data.get("exit_code", 0))
        return raw
    return run


def softvol(db):
    """xqmusicvol's value for `db` below full volume."""
    return max(0, min(255, round(255 - max(0.0, db) / STEP_DB)))


def match_details(found):
    return dict(corrected=found.corrected_query, correction=found.correction, method=found.method,
                artist=found.artist, title=found.title, source=found.source)


class Followup(NamedTuple):
    expires: float
    session: str
    query: str
    track: Track | Intent | None
    home_only: bool
    choices: tuple[Track, ...]


class MusicPlayer:
    def __init__(self, library, run_shell, settings, session_active=lambda: False, clock=time.monotonic):
        self.library = library
        self.run_shell = run_shell
        self.settings = settings
        self.session_active = session_active
        self.clock = clock
        self.replies = {**DEFAULT_REPLIES, **(settings.replies or {})}
        self.queue = []
        self._single_request = False
        self.index = 0
        self.mode = "sequence"
        self.playing = False
        self.pid = None
        self.started_at = None
        self.offset = 0.0
        # Where the current song was when it was stopped.
        self.position = 0.0
        self.ducked = False
        self._duck_until = 0.0
        self._cast_playback = None
        self._speaker_generation = 0
        self._token = 0
        self._failures = 0
        self._base_url = None
        self.stream_ticket = None
        self._lock = asyncio.Lock()
        self._tasks = set()
        self.pending = None
        self._turn = 0
        self.announce = None  # Bound only by the local voice bridge, never by a panel request.
        self._native_owner = None
        self._voice_blocked = lambda: False
        self._wake_revision = 0

    @property
    def voice_blocked(self):
        return self._voice_blocked()

    # ---- state ----------------------------------------------------------

    def cancel_native_resume(self):
        self._wake_revision += 1
        cast = self._cast_playback
        if cast and cast.paused_here:
            cast.paused_here = False
            cast.cancel_autoplay = True
            if not cast.expires:
                self._cast_playback = None
            HEALTH.emit('music_cast_left_paused')

    def native_media_changed(self, previous):
        # A new media event revokes authority even if it is paused again later.
        if self.cast_paused and self._cast_playback is previous:
            self.cancel_native_resume()
            self._cast_playback = None

    def speaker_changed(self):
        # A new connection may lead to another device. Never resume across it.
        self.reset_turn()
        self._speaker_generation += 1
        self._native_owner = None
        if self._cast_playback:
            self._cast_playback.connected = False
        self._cast_playback = None

    @property
    def recent_cast(self):
        cast = self._cast_playback
        return cast if cast and (cast.paused_here or self.clock() < cast.expires) else None

    @property
    def cast_paused(self):
        return bool(self._cast_playback and self._cast_playback.paused_here)

    @property
    def current(self):
        return self.queue[self.index] if self.queue else None

    def elapsed(self):
        if not self.playing or self.started_at is None:
            return self.position
        return self.offset + self.clock() - self.started_at

    def status(self):
        track = self.current
        return {
            "playing": self.playing,
            "ducked": self.ducked,
            "mode": self.mode,
            "position": round(self.elapsed(), 1),
            "queue_length": len(self.queue),
            "index": self.index,
            "track": None if not track else {
                "id": track.id, "title": track.title, "artist": track.artist,
                "album": track.album, "duration": track.duration, "path": track.path,
            },
        }

    def _level(self, ducked=None):
        ducked = self.ducked if ducked is None else ducked
        return softvol(self.settings.music_db + (self.settings.duck_db if ducked else 0))

    # ---- requests -------------------------------------------------------

    def _reply(self, key, end=True, **fields):
        template = self.replies.get(key, "")
        try:
            say = template.format(**fields)
        except (KeyError, IndexError, ValueError):
            say = template
        return {"handled": True, "say": say, "end": end}

    @staticmethod
    def notice(found):
        return {"handled": True, "say": found.notice, "end": False,
                "kind": found.kind, "source": found.source, "playable": False}

    def reset_turn(self):
        self.pending = None
        self._turn += 1

    def awaiting(self):
        return bool(self.pending and self.clock() < self.pending.expires)

    def _ask(self, session, query, message, track=None, *, home_only=False, choices=()):
        self.pending = Followup(self.clock() + 20, session, query, track, home_only, choices)
        HEALTH.emit('music_followup', confirm=track is not None)
        return dict(handled=True, say=message, end=False, followup=True, playable=False)

    def _ask_track(self, session, query, track, *, home_only=False):
        artist = f'“{track.artist}”的' if track.artist else ''
        return self._ask(session, query, f'是否播放{artist}“{track.title}”？', track, home_only=home_only)

    @staticmethod
    def _announcement(track, daily=False):
        artist = f'“{track.artist}”的' if track.artist else ''
        prefix = '为你播放网易云每日推荐，第一首是' if daily else '为你播放'
        return f'{prefix}{artist}“{track.title}”。'

    async def _announce(self, text):
        try:
            ok = await asyncio.wait_for(self.announce(text), 10)
        except Exception:
            ok = False
        HEALTH.emit('music_announcement', ok=bool(ok))
        return ok

    async def _daily(self, turn):
        started = self.clock()
        try:
            first = await asyncio.to_thread(self.library.client.daily_first)
        except PermissionError:
            return dict(handled=True, say='请先在 Songloft 登录网易云并授权每日推荐。', end=True)
        except (requests.RequestException, ValueError):
            return dict(handled=True, say='暂时无法读取网易云每日推荐，请稍后再试。', end=True)
        if turn != self._turn:
            return dict(handled=True, say='', end=True)
        if not first:
            return dict(handled=True, say='今天的每日推荐还没准备好，请在 Songloft 更新网易云。', end=True)
        return await self._cast(first, turn, started, daily=True)

    async def _cast(self, track, turn, started, *, daily=False, panel=False):
        # The plugin chooses the managed speaker. Never place this track in the local queue.
        def result(message, accepted=False):
            return dict(handled=True, end=True, say=message, kind='cast' if accepted else 'unavailable',
                        source='netease_live', accepted=accepted, playable=False)

        if not track.speaker_track:
            return result('搜索结果缺少可投放的单曲标识。')
        try:
            problem, device = await asyncio.to_thread(self.library.client.check_speaker)
            if turn != self._turn:
                return result('')
            if problem:
                return result(problem)
            async with self._lock:
                if turn != self._turn:
                    return result('')
                if self.playing and not daily:
                    return result('家庭曲库正在播放，请先停止播放再投放。')
                if self.library.stale or self.clock() - started > 6:
                    return result('检索已过期，请重新点歌。')
                if daily and self.playing:
                    try:
                        await self._stop_home_locked()
                    except MusicError as error:
                        HEALTH.emit('music_error', error=str(error))
                        return result(str(error))
                    if turn != self._turn:
                        return result('')
                    if self.library.stale or self.clock() - started > 6:
                        return result('检索已过期，请重新点歌。')
                announcement = self._announcement(track, daily)
                announced = False
                if not panel and self.announce:
                    announced = await self._announce(announcement)
                    if turn != self._turn:
                        return result('')
                    if not announced:
                        return result('报歌名失败，未开始播放，请重新点歌。')
                    if self.library.stale or not self.session_active():
                        return result('点歌已失效，请重新点歌。')
                accepted, message, cast = await self._send_cast(track, daily)
                if cast and not daily and device and self.settings.music_autoplay and cast.duration:
                    self._spawn(self._watch_cast(cast, device, track))
                if accepted and not panel:
                    message = '' if announced else announcement
                return result(message, accepted)
        except (requests.RequestException, ValueError):
            return result('未能确认音箱投放结果，请在 Songloft 中查看。')

    async def _send_cast(self, track, daily=False):
        # Caller holds the lock. Never retry an unconfirmed command.
        send = self.library.client.send_daily if daily else self.library.client.send_to_speaker
        HEALTH.emit('music_cast_request', daily=daily)
        generation = self._speaker_generation
        owner = self._native_owner
        if self._cast_playback:
            self._cast_playback.cancel_autoplay = True
        accepted, message = await asyncio.to_thread(send, track)
        cast = None
        if accepted and generation == self._speaker_generation and self._native_owner is owner:
            duration = track.speaker_track.get('duration') or 0
            lifetime = 2 * 3600 if daily else min(3600, max(60, (duration or 300) + 60))
            cast = CastPlayback(self.run_shell, self.clock() + lifetime, duration)
            self._cast_playback = cast
        HEALTH.emit('music_cast_accepted' if accepted else 'music_cast_unconfirmed')
        return accepted, message, cast

    def _can_continue_cast(self, cast):
        return (self.recent_cast is cast and cast.connected and not cast.cancel_autoplay
                and self.settings.music_autoplay and self.library.speaker_cast
                and not self.library.stale and not self.playing)

    async def _watch_cast(self, cast, device, first):
        """Keep the original singer and one bounded batch, separate from the home queue."""
        remaining = None
        try:
            while cast and self._can_continue_cast(cast):
                if not await cast.finished(self.clock, self._lock, lambda: self._can_continue_cast(cast)):
                    return
                turn = self._turn
                if remaining is None:
                    remaining = await asyncio.to_thread(self.library.artist_mix, first)
                if not remaining or not self._can_continue_cast(cast):
                    return
                started = self.clock()
                problem, target = await asyncio.to_thread(self.library.client.check_speaker)
                if problem or target != device:
                    return
                async with self._lock:
                    # Stop, wake, replacement playback or a disconnect during lookup wins.
                    if (not self._can_continue_cast(cast) or await cast.state() != 'idle'
                            or not self._can_continue_cast(cast) or turn != self._turn or self.ducked
                            or self.session_active() or self.clock() - started > 6):
                        return
                    _, _, cast = await self._send_cast(remaining.pop(0))
                if not remaining:
                    return
        except (requests.RequestException, PermissionError, ValueError):
            HEALTH.emit('music_cast_autoplay_failed')

    async def confirm_cast(self, query, track, *, panel=False, selected=False):
        if panel:
            self.reset_turn()  # an explicit selection cancels any pending automatic resume
        started, turn = self.clock(), self._turn
        changed = dict(handled=True, say='投放曲目有变化，请重新点歌。', end=True)
        current = await asyncio.to_thread(self.library.resolve, query)
        if turn != self._turn or not self.library.speaker_cast:
            return changed
        # A panel preview can be a synced row; a voice confirmation already has a plugin ID.
        if track.source == 'netease' and current.tracks != [track]:
            return changed
        current = await asyncio.to_thread(self.library.for_cast, current)
        if current.kind == 'unavailable':
            return {**self.notice(current), 'end': True}
        if (current.source != 'netease_live' or current.method == 'artist' or turn != self._turn
                or not self.library.speaker_cast):
            return changed
        candidates = current.tracks if current.kind == 'metadata' else []
        if selected and current.kind == 'ambiguous':
            # Live result positions can change. Only an explicit ordinal authorizes
            # picking one out of a still-ambiguous response, never a generic yes.
            candidates = [t for t in current.choices if t.speaker_track == track.speaker_track]
        if len(candidates) != 1:
            return changed
        candidate = candidates[0]
        if track.source == 'netease_live' and candidate.speaker_track != track.speaker_track:
            return changed
        return await self._cast(candidate, turn, started, panel=panel)

    async def _choose_version(self, pending, number, trace):
        if not 1 <= number <= len(pending.choices):
            return self._ask(pending.session, pending.query, f'请在刚才的{len(pending.choices)}个版本中选择。',
                             home_only=pending.home_only, choices=pending.choices)
        track = pending.choices[number - 1]
        if trace is not None:
            trace.update(query=pending.query, artist=track.artist, title=track.title, source=track.source,
                         method='ordinal', result='未播放')
        if not self.library.ready or self.library.stale:
            return dict(handled=True, say='曲库暂时不可用，请稍后再试。', end=True)
        if self.cast_paused:
            self.cancel_native_resume()
        if track.source == 'netease_live':
            if not self.library.speaker_cast or not track.speaker_track or pending.home_only:
                return dict(handled=True, say='这个版本暂时无法投放。', end=True)
            return await self.confirm_cast(pending.query, track, selected=True)
        if track.source not in ('local', 'dav') or self.library.by_id.get(track.id) != track:
            return dict(handled=True, say='曲库有变化，请重新点歌。', end=True)
        found = Found('track', [track], artist=track.artist, title=track.title, source=track.source,
                      method='ordinal', candidates=1)
        return await self.play_found(found, trace, voice=True)

    async def _recover(self, intent, session, previous, turn, trace=None, *, utterance=''):
        if trace is not None:
            trace.update(query=intent.query, result='检索未完成')
        started = self.clock()
        query = intent.query
        try:
            def lookup():
                found = self.library.voice_lookup(intent, model=bool(session), utterance=utterance,
                                                  current=lambda: turn == self._turn)
                return self.library.for_cast(found, voice_query=query) if session and turn == self._turn else found

            found = await asyncio.wait_for(asyncio.to_thread(lookup), 10)
        except asyncio.TimeoutError:
            return dict(handled=True, say='音乐检索超时，请稍后再试。', end=True)
        if turn != self._turn:
            return dict(handled=True, say='', end=True)
        if trace is not None:
            trace.update(match_details(found), kind=found.kind, result='未播放')
        if intent.action == 'lyrics' and found.kind in ('none', 'ambiguous'):
            if previous:
                return dict(handled=True, say='还是没认出这首歌，请换一句歌词再试。', end=True)
            return self._ask(session, '', '还不能确定是哪首歌，请说“歌词是”，再加上更长的一句。')
        if found.kind == 'track':
            if intent.clipped or found.correction in ('prefix', 'near', 'model', 'rewrite') or previous:
                return self._ask_track(session, found.corrected_query or query, found.tracks[0],
                                       home_only=intent.home_only)
            return await self.play_found(found, trace, voice=bool(session))
        if (session and found.kind == 'metadata' and found.source == 'netease_live'
                and found.method != 'artist' and len(found.tracks) == 1 and self.library.speaker_cast):
            track = found.tracks[0]
            if not track.speaker_track:
                return await self._cast(track, turn, started)
            if self.library.needs_cast_confirmation(intent, found, previous):
                return self._ask_track(session, found.corrected_query or query, track)
            return await self._cast(track, turn, started)
        if found.kind == 'artist' and found.correction:
            return dict(handled=True, say='纠错结果只有歌手，请说完整歌名。', end=True)
        if found.notice:
            if found.kind == 'ambiguous' and not previous:
                choices = found.choices[:3]
                target = found.corrected_query or query
                if session and choices and (all(t.source in ('local', 'dav') for t in choices) or
                        (found.source == 'netease_live' and self.library.speaker_cast and not intent.home_only)):
                    from .catalogue_match import choice_notice
                    return self._ask(session, target, choice_notice(found.choices, selectable=True),
                                     home_only=intent.home_only, choices=choices)
                return self._ask(session, target, found.notice, home_only=intent.home_only)
            return {**self.notice(found), 'end': True}
        if found.kind == 'none':
            if previous:
                return dict(handled=True, say='仍未找到，已结束本次点歌。', end=True)
            message = '家庭曲库里没找到，请补充歌手或歌名。' if intent.home_only else '没有匹配到歌曲，请补充歌手或歌名。'
            return self._ask(session, found.corrected_query or query, message, home_only=intent.home_only)
        return await self.play_found(found, trace, voice=bool(session))

    async def command(self, text, names=(), session='', *, trace=None):
        """Follow-ups belong to one short-lived voice turn, never to a search or MCP call."""
        intent = parse(text, names)
        if self.voice_blocked and (not intent or intent.action != 'stop'):
            return dict(handled=True, say='', end=False)
        recovery = self.settings.backend == 'songloft' and self.settings.voice_recovery
        pending = self.pending if recovery and self.awaiting() and self.pending.session == session else None
        self.reset_turn()
        turn = self._turn
        if recovery and session and (not intent or intent.action == 'play'):
            intent = voice_song(text, names, soundtracks=bool(self.settings.rewrite_song)) or intent
        # A replacement request supersedes the old song even if lookup fails.
        if self.cast_paused and intent and (intent.action in ('daily', 'next', 'prev', 'clarify_song', 'lyrics')
                                            or (intent.action == 'play' and not intent.resume
                                                and (intent.explicit or intent.music))):
            self.cancel_native_resume()
        if intent and intent.action == 'lyrics':
            if not (recovery and session):
                return NOT_HANDLED
            if intent.home_only or (pending and pending.home_only):
                return dict(handled=True, say='仅查家庭曲库时不能按歌词找歌，请说歌名或歌手。', end=True)
            if not self.settings.rewrite_song:
                return dict(handled=True, say='按歌词找歌需要先开启模型辅助纠错和结构化搜索改写。', end=True)
            if not self.library.ready or self.library.stale:
                return dict(handled=True, say='曲库暂时不可用，请稍后再试。', end=True)
            if len(intent.query) < 4:
                return self._ask(session, '', '请说“歌词是”，再加上你记得的一句。')
            return await self._recover(intent, session, pending is not None, turn, trace, utterance=text)
        if intent and intent.action == 'daily':
            if trace is not None:
                trace.update(query=intent.query, source='netease', kind='daily', result='每日推荐未投放')
            if not (recovery and session and self.library.speaker_cast):
                return dict(handled=True, say='每日推荐需要本地语音模式并开启网易云音箱投放。', end=True)
            return await self._daily(turn)
        if intent and intent.action == 'confirm_title':
            if pending:
                return dict(handled=True, say='请重新唤醒后说播放加歌名。', end=True)
            # A clipped phrase isn't enough authority to search online or start playback.
            if trace is not None:
                trace['query'] = intent.query
            return self._ask(session, intent.query, f'是否播放“{intent.query}”？', intent)
        if intent and (intent.action == 'clarify_song' or (intent.clipped and not (recovery and session))):
            return dict(handled=True, say='听到了两个点歌请求，请只说一个完整歌名。', end=True)
        try:
            if (recovery and session and self.recent_cast and not self.playing
                    and (clean(text, names) == '关机' or (intent and intent.action == 'stop'))):
                outcome = await self.stop(include_cast=True)
                say = '投放已暂停。' if outcome == 'cast_paused' else '已停止播放。'
                return dict(handled=True, say=say, end=True)
            if recovery and clean(text, names) == '关机':
                if self.playing or await self._left_playing():
                    await self.stop()
                    return dict(handled=True, say='已停止播放。', end=True)
                return dict(handled=True, say='已退出对话。', end=True)
            if recovery and session:
                number = version_number(text, names)
                if number is not None:
                    if pending and pending.choices:
                        return await self._choose_version(pending, number, trace)
                    if intent and intent.action == 'play' and clean(text, names).endswith(('个', '版本', '版')):
                        return dict(handled=True, say='当前没有可选版本，请重新点歌。', end=True)
            # A bare “播放” answers the pending question, not a new shuffle request.
            if recovery and session and intent and intent.resume:
                if pending and pending.track is not None:
                    intent = None
                elif not self.queue:
                    return dict(handled=True, say='请说歌名或歌手。', end=False)
            if pending and not intent:
                from .correction import followup_query
                old, track, home_only = pending.query, pending.track, pending.home_only
                answer = clean(text, names)
                if answer in ('取消', '算了', '不用了', '不是', '不对'):
                    if trace is not None:
                        trace.update(query=old, result='已取消')
                    return dict(handled=True, say='已取消。', end=True)
                if track and answer in ('确认播放', '确认', '播放', '是', '是的', '对', '没错'):
                    if trace is not None:
                        trace.update(query=old, result='未播放')
                    if isinstance(track, Intent) and track.action == 'confirm_title':
                        return await self._recover(Intent('play', query=old, explicit=True, music=True),
                                                   session, False, turn, trace)
                    if session and getattr(track, 'source', '') == 'netease_live' and self.library.speaker_cast:
                        return await self.confirm_cast(old, track)
                    current = self.library.find(old, shuffle=lambda _: None)
                    if current.kind == 'track' and current.tracks == [track] and not self.library.stale:
                        return await self.play_found(current, trace, voice=bool(session))
                    return dict(handled=True, say='曲库有变化，请重新点歌。', end=True)
                if track or not old:
                    # No chain of confirmations or implicit lyric uploads from ambient speech.
                    return NOT_HANDLED
                query = followup_query(answer, old, self.library, home_only=home_only)
                if not query:
                    return NOT_HANDLED
                intent = Intent('play', query=query, explicit=True, music=True, home_only=home_only)
            if not intent:
                return NOT_HANDLED
            if recovery and intent.action == 'play' and intent.query and intent.explicit and self.library.ready:
                if pending and pending.home_only and not intent.platform:
                    intent.home_only = True
                # A bare follow-up is not permission to upload conversational text.
                utterance = text if session and not pending and intent.mode != 'artist_only' else ''
                return await self._recover(intent, session, pending is not None, turn, trace, utterance=utterance)
            result = await self._command(intent, voice=bool(recovery and session))
            if recovery and result.get('handled') and not result.get('say') and not result.get('announced'):
                return {**result, 'say': '已停止播放。' if intent.action == 'stop' else '好的。'}
            return result
        except MusicError as error:
            if trace is not None:
                trace['result'] = '家庭播放失败'
            print(f"❌ 音乐播放失败: {error}")
            HEALTH.emit("music_error", error=str(error)[:200])
            return self._reply("error")

    async def _command(self, intent, *, voice=False):
        action = intent.action
        if action == "stop":
            if not (self.playing or intent.explicit or await self._left_playing()):
                return NOT_HANDLED
            await self.stop()
            return self._reply("stop")
        if action in ("next", "prev"):
            if not self.queue:
                return NOT_HANDLED
            await self.skip(1 if action == "next" else -1)
            return self._reply(action)
        if action == "mode":
            if not self.playing:
                if intent.mode != "shuffle":
                    return NOT_HANDLED
                self.mode = "shuffle"
                return await self.play_found(self.library.find(""), voice=voice)
            await self.set_mode(intent.mode)
            return self._reply(f"mode_{intent.mode}")
        if action == "resume":
            if self.playing:
                return self._reply("resume")
            if not self.queue:
                return NOT_HANDLED
            await self.resume()
            return self._reply("resume")
        if action == "library":
            return self._library(intent)
        if action == "now_playing":
            track = self.current
            if not self.playing or not track:
                return NOT_HANDLED
            if intent.mode == "album":
                key = "now_playing_album" if track.album else "now_playing_no_album"
                return self._reply(key, artist=track.artist or "这首歌", title=track.title, album=track.album)
            if track.artist:
                return self._reply("now_playing", artist=track.artist, title=track.title)
            return self._reply("now_playing_title", title=track.title)

        if intent.resume and self.queue:
            # A bare "播放": keep what is on, or go on with what was stopped.
            if not self.playing:
                await self.resume()
            return self._reply("resume")
        if not self.library.ready:
            return self._reply("not_ready", end=False) if intent.music else NOT_HANDLED
        if self.settings.backend == "songloft" and intent.query:
            if intent.home_only:
                found = self.library.resolve(intent.query, home_only=True)
            elif self.library.live_search and intent.explicit:
                turn = self._turn
                found = await asyncio.to_thread(self.library.resolve, intent.query)
                if turn != self._turn:
                    return dict(handled=True, say='', end=True)
            else:
                found = self.library.resolve(intent.query, allow_live=False)
        else:
            found = self.library.find(intent.query)
        if found.notice:
            return self.notice(found) if intent.music or found.kind != "none" else NOT_HANDLED
        weak = found.kind == "none" or (intent.strict and (found.score < 0.95 or found.missing_title))
        if weak:
            if intent.music:
                return self._reply("not_found", end=False, query=intent.query)
            return NOT_HANDLED
        return await self.play_found(found, voice=voice)

    def _library(self, intent):
        """Answers about the library itself; the conversation goes on after them."""
        if not self.library.ready:
            return self._reply("not_ready", end=False)
        tracks = self.library.tracks
        singers = {}
        for track in tracks:
            if track.artist:
                singers[track.artist] = singers.get(track.artist, 0) + 1
        if intent.mode == "count":
            return self._reply("library_count", end=False, count=len(tracks), singers=len(singers))
        if intent.mode == "artists":
            top = sorted(singers, key=lambda name: -singers[name])[:6]
            return self._reply("library_artists", end=False, singers=len(singers), top="、".join(top))
        found = self.library.find(intent.query)
        if found.notice:
            return self.notice(found)
        # "有没有梁静茹的勇气": the singer is known even if the song is not.
        weak = found.kind in ("none", "all") or (
            intent.strict and found.score < (0.85 if found.missing_title else 0.95))
        if intent.mode == "artist_count" and found.kind == "track":
            weak = True  # "勇气有几首歌" names no singer
        if weak:
            if intent.music:
                return self._reply("library_missing", end=False, query=intent.query)
            return NOT_HANDLED
        if found.kind == "track" and intent.mode == "has":
            return self._reply("library_has_track", end=False, artist=found.artist or "", title=found.title)
        if found.missing_title:
            return self._reply("library_missing_title", end=False, artist=found.artist, title=found.missing_title)
        if found.kind == "track":  # artist_count for a song's singer
            found = self.library.find(found.artist)
        return self._reply("library_has_artist", end=False, artist=found.artist, count=len(found.tracks))

    async def play_found(self, found, trace=None, *, voice=False):
        if found.notice:
            return self.notice(found)
        if not found.tracks:
            return self._reply("not_found", end=False, query="")
        announced = False
        if voice and self.announce and not found.missing_title:
            turn = self._turn
            announced = await self._announce(self._announcement(found.tracks[0]))
            if turn != self._turn or not self.session_active():
                return dict(handled=True, say='', end=True)
            if not announced:
                return dict(handled=True, say='报歌名失败，未开始播放，请重新点歌。', end=True)
        tracks = found.tracks
        single = found.kind == 'track' and (self.settings.backend == 'songloft' or not self.settings.music_autoplay)
        if single:
            tracks = [tracks[0]]
            if self.settings.music_autoplay:
                tracks.extend(self.library.artist_mix(tracks[0]))
        await self.play(tracks, single_request=single)
        if trace is not None:
            trace.update(match_details(found), result='已启动家庭播放')
        HEALTH.emit("music_request", kind=found.kind, artist=found.artist, title=found.title,
                    missing=found.missing_title, queue=len(tracks))
        if announced:
            return dict(handled=True, say='', end=True, announced=True)
        if voice and not found.missing_title:
            return dict(handled=True, say=self._announcement(found.tracks[0]), end=True)
        if found.kind == "track":
            if found.artist:
                return self._reply("play_track", artist=found.artist, title=found.title)
            return self._reply("play_title", title=found.title)
        if found.kind == "artist":
            if found.missing_title:
                return self._reply("play_missing", artist=found.artist, title=found.missing_title)
            return self._reply("play_artist", artist=found.artist)
        # "随便放首歌": say which one it picked.
        first = found.tracks[0]
        if first.artist:
            return self._reply("play_all", artist=first.artist, title=first.title)
        return self._reply("play_all_title", title=first.title)

    # ---- playback -------------------------------------------------------

    async def play(self, tracks, index=0, *, single_request=False):
        turn = self._turn
        async with self._lock:
            if turn != self._turn:
                raise MusicError('播放请求已失效')
            self._single_request = single_request
            self.queue = list(tracks)
            self.index = index
            self.position = 0.0
            self._failures = 0
            self._base_url = None  # the bridge's address may have changed
            await self._start(0.0)

    async def skip(self, step):
        async with self._lock:
            if not self.queue:
                return
            self.index = (self.index + step) % len(self.queue)
            self._failures = 0
            await self._start(0.0)

    async def resume(self):
        async with self._lock:
            track = self.current
            if not track:
                return
            offset = self.position if self._resumable(track) else 0.0
            if track.duration and offset > track.duration - 5:
                self.index = (self.index + 1) % len(self.queue)
                offset = 0.0
            self._failures = 0
            await self._start(offset)

    def take_over(self, turn, current, device, voice_blocked=lambda: False):
        """Run on the music loop, invalidate outstanding searches before any await."""
        self.reset_turn()
        self._voice_blocked = voice_blocked
        self._wake_revision += 1
        self._native_owner = turn
        if self._cast_playback:
            self._cast_playback.cancel_autoplay = True
            # Never let the volume watchdog resume a cast from an older conversation.
            self._cast_playback.paused_here = False
        self.ducked = False
        return self._spawn(self._native_pause(turn, current, device, self._turn, self._speaker_generation))

    async def _native_pause(self, turn, current, device, revision, generation):
        """Suspend on wake; recheck ownership after every remote read before playing."""
        def valid():
            return (self._native_owner is turn and current() and generation == self._speaker_generation
                    and revision == self._turn and not turn.blocked)

        def can_resume():
            since = getattr(device, 'reference_since', None)
            return (valid() and (since is None or since <= paused_at)
                    and turn.decision(paused_at, device.output_times()) is True)

        pid = token = cast = None
        try:
            async with self._lock:
                if self._native_owner is not turn or generation != self._speaker_generation:
                    return
                if self.playing:
                    self.position = self.elapsed()
                    self._token += 1  # invalidate end-of-song, including an end already queued
                    token, pid = self._token, self.pid
                    self.playing = False
                    self.pid = None
                    if not pid:
                        await self._discard_home()
                        return
                    if not valid():
                        return
                    result = await self.run_shell(FREEZE.format(pid=pid), 1200)
                    if result.exit_code != 0:
                        HEALTH.emit('music_native_pause_failed')
                        return
                else:
                    cast = self.recent_cast
                    if not cast:
                        # A previous bridge process may have left xqmusic behind.
                        if await self._left_playing() and generation == self._speaker_generation:
                            await self._discard_home()
                        return

                    def can_pause():
                        return valid() and turn.final_at is None and self.recent_cast is cast

                    if not can_pause() or not await cast.pause_for_wake(can_pause):
                        return
                    cast.paused_here = False  # only this task can restore it
                paused_at = self.clock()
                HEALTH.emit('music_native_pause', source='cast' if cast else 'home')

            while valid() and not self.playing and (cast is not None or token == self._token):
                decision = turn.decision(paused_at, device.output_times())
                if decision is False:
                    return
                if decision is None:
                    await asyncio.sleep(0.15)
                    continue
                async with self._lock:
                    if not valid() or self.playing or (not cast and self._token != token):
                        return
                    if cast:
                        if self.recent_cast is not cast:
                            return
                        cast.paused_here = True
                        try:
                            await cast.restore(lambda: self.recent_cast is cast and can_resume())
                        finally:
                            cast.paused_here = False
                        return
                    if await CastPlayback(self.run_shell, expires=0).state() != 'idle':
                        return
                    if not can_resume():
                        return
                    result = await self.run_shell(THAW.format(pid=pid, volume=self._level(False)), 1200)
                    if result.exit_code or not valid():
                        return
                    self.pid, self.playing = pid, True
                    self.offset, self.started_at = self.position, self.clock()
                    self._spawn(self._watch(token, pid, self.current))
                    HEALTH.emit('music_native_resume', position=round(self.position, 1))
                    return
        except Exception as error:
            HEALTH.emit('music_native_pause_failed', reason=type(error).__name__)
        finally:
            async with self._lock:
                if (pid and token == self._token and not self.playing
                        and generation == self._speaker_generation):
                    await self._discard_home()
                if self._native_owner is turn:
                    self._native_owner = None
                    if cast and self._cast_playback is cast and turn.blocked:
                        # Media commands may have replaced the track; the old receipt
                        # no longer authorizes a subsequent pause, stop or resume.
                        self._cast_playback = None

    async def _discard_home(self):
        self.stream_ticket = None
        try:
            if (await self.run_shell(STOP, 1500)).exit_code:
                raise MusicError('停止未确认')
            HEALTH.emit('music_native_hold', position=round(self.position, 1))
        except Exception:
            HEALTH.emit('music_native_stop_failed')
            await self._set_levels([0])  # fail quiet, never change the master volume

    async def stop(self, *, include_cast=False):
        self._wake_revision += 1
        self.reset_turn()
        async with self._lock:
            cast = self.recent_cast
            if cast and not self.playing:
                if not include_cast:
                    raise MusicError('投放请在本机管理中心或 Songloft 停止。')
                if cast.expires == 0 and cast.paused_here:
                    # No cast receipt: an explicit stop only cancels our temporary resume.
                    self._cast_playback = None
                    HEALTH.emit('music_cast_left_paused')
                    return 'cast_paused'
                try:
                    outcome = await asyncio.wait_for(cast.stop(), 6)
                except asyncio.TimeoutError:
                    HEALTH.emit('music_cast_stop_failed')
                    raise MusicError('投放停止超时。') from None
                if not outcome or self._cast_playback is not cast:
                    raise MusicError('投放停止未确认，请检查音箱。')
                self._cast_playback = None
                return outcome
            await self._stop_home_locked()
            return 'home_stopped'

    async def _stop_home_locked(self):
        """Stop home playback without invalidating the voice turn requesting a handoff."""
        try:
            result = await self.run_shell(STOP, 5000)
        except Exception as error:
            raise MusicError('家庭播放停止未确认。') from error
        if result.exit_code != 0:
            raise MusicError('家庭播放停止未确认。')
        self._token += 1
        self.stream_ticket = None
        if self.playing:
            self.position = self.elapsed()
        self.playing = False
        self.pid = None
        HEALTH.emit("music_stop", position=round(self.position, 1))
        print("⏹️ 家庭音乐已停止")

    async def set_mode(self, mode, shuffle=random.shuffle):
        """repeat_one keeps the song; sequence and shuffle reorder what is still to come."""
        async with self._lock:
            self.mode = mode
            if mode == "repeat_one" or not self.queue:
                return
            current, rest = self.queue[self.index], self.queue[:self.index] + self.queue[self.index + 1:]
            if mode == "sequence":
                rest.sort(key=lambda t: t.path)
            else:
                shuffle(rest)
            self.queue, self.index = [current, *rest], 0

    async def _left_playing(self):
        """Music the speaker still plays from before the bridge restarted."""
        try:
            result = await self.run_shell("pidof xqmusic", 3000)
        except Exception:
            return False
        return bool((result.stdout or "").strip())

    @staticmethod
    def _resumable(track):
        return (track.ext == "mp3" and track.duration and track.audio_start is not None
                and track.audio_end)

    async def _speaker_base_url(self):
        if self.settings.base_url:
            return self.settings.base_url.rstrip("/")
        if not self._base_url:
            try:
                result = await self.run_shell(BRIDGE_ADDRESS, 5000)
            except Exception as error:
                raise MusicError(f"问音箱桥接地址失败: {error}") from error
            host = (result.stdout or "").strip().rsplit(":", 1)[0]
            if not host:
                raise MusicError("音箱上找不到桥接的地址")
            self._base_url = f"http://{host}:{self.settings.http_port}"
        return self._base_url

    async def _start(self, offset):
        """Play the current song from `offset` seconds (caller holds the lock)."""
        track = self.current
        base = await self._speaker_base_url()
        url = f"{base}/music/track/{track.id}.{track.ext}"
        if self.settings.backend == "songloft":
            # The speaker may issue HEAD and several Range requests before run_shell returns.
            ticket = secrets.token_urlsafe(24)
            lifetime = min(24 * 3600, max(600, (track.duration or 3600) + 300))
            self.stream_ticket = (ticket, track, self.clock() + lifetime)
            url += f"?ticket={ticket}"
        elif offset >= 1:
            url += f"?start={int(offset)}"
        script = SETUP + START.format(volume=self._level(), url=shlex.quote(url))
        self._token += 1
        token = self._token
        try:
            result = await self.run_shell(script, 8000)
        except Exception as error:
            self.stream_ticket = None
            self.playing = False
            if self.settings.backend == "songloft":
                raise MusicError("启动播放失败") from error
            raise MusicError(f"启动播放失败: {error}") from error
        match = re.search(r"pid=(\d+)", result.stdout or "")
        if not match:
            self.stream_ticket = None
            self.playing = False
            if self.settings.backend == "songloft":
                raise MusicError("音箱未确认启动")
            raise MusicError(f"启动播放失败: {(result.stderr or result.stdout or '').strip()[:200]}")
        self._cast_playback = None
        self.pid = int(match.group(1))
        self.playing = True
        self.started_at = self.clock()
        self.offset = offset
        self.position = offset
        print(f"🎵 播放: {track.label()} ({track.path}){f' 从 {int(offset)} 秒' if offset >= 1 else ''}")
        HEALTH.emit("music_play", id=track.id, path=track.path, offset=int(offset), index=self.index,
                    queue=len(self.queue), ducked=self.ducked)
        self._spawn(self._watch(token, self.pid, track))

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _watch(self, token, pid, track):
        """Wait for the song to end on the speaker, then play the next one."""
        last_confirmed = self.started_at
        while token == self._token and self.clock() - last_confirmed < PLAYBACK_STALE_S:
            try:
                result = await self.run_shell(WAIT.format(seconds=WAIT_S, pid=pid), (WAIT_S + 10) * 1000)
                state = (result.stdout or "").strip()
            except Exception:
                state = ""
            if token != self._token:
                return
            now = self.clock()
            if now - last_confirmed >= PLAYBACK_STALE_S or state == "ended":
                break
            if state != "running":
                await asyncio.sleep(2)  # link hiccup: ask again
                continue
            last_confirmed = now
            if track.duration and self.elapsed() > track.duration + 60:
                print(f"⚠️ 歌曲超时未结束，跳到下一首: {track.path}")
                await self.run_shell(STOP, 5000)
                break
        async with self._lock:
            if token != self._token or self._native_owner is not None:
                return
            self.stream_ticket = None
            if self.clock() - last_confirmed >= PLAYBACK_STALE_S:
                # Keep the queue, but never count offline time as music or send commands
                # to a possibly different speaker after a reconnect.
                self.position = self.offset + last_confirmed - self.started_at
                self.playing = False
                self.pid = None
                self._base_url = None
                HEALTH.emit("music_stop", position=round(self.position, 1), reason="link_timeout")
                print("⏸️ 音箱播放状态超时，已暂停自动续播，可说“继续播放”")
                return
            played = self.clock() - self.started_at
            self._failures = self._failures + 1 if played < QUICK_FAIL_S else 0
            HEALTH.emit("music_end", id=track.id, played=round(played, 1), failures=self._failures)
            if self._failures >= MAX_FAILURES:
                print("❌ 连续几首都放不了，停止播放")
                self.playing = False
                self.pid = None
                self.position = 0.0
                return
            last = self._single_request and self.index == len(self.queue) - 1
            if (last or (self.settings.voice_recovery and len(self.queue) == 1)) and self.mode != 'repeat_one':
                self.playing = False
                self.pid = None
                self.position = 0.0
                HEALTH.emit('music_stop', position=0)
                return
            if self._failures:
                print(f"⚠️ 放不了，跳过: {track.path}")
            if self.mode != "repeat_one" or self._failures:
                self.index = (self.index + 1) % len(self.queue)
            try:
                await self._start(0.0)
            except MusicError as error:
                print(f"❌ {error}")
                HEALTH.emit("music_error", error=str(error)[:200])

    # ---- ducking --------------------------------------------------------

    @staticmethod
    def _idle_by_reference():
        """A failed optional probe is not evidence that an idle speaker is busy."""
        device = get_xiaoai()
        return (getattr(device, 'mode', None) == 'xiaoai'
                and getattr(get_speaker(), 'status', None) in ('idle', 'paused')
                and output_quiet(device, 0, 0.8, time.monotonic()))

    async def duck(self, *, hold=True):
        """Request quiet playback even if a song starts after listening begins."""
        if hold:
            self._wake_revision += 1
        revision = self._wake_revision
        self._duck_until = self.clock() + self.settings.duck_hold_s if hold else 0.0
        first = not self.ducked
        self.ducked = True
        async with self._lock:
            if revision != self._wake_revision:
                return False
            if self.playing and self.ducked:
                # Write the target directly: replaying a fade from full volume
                # would briefly turn the music UP on each listening turn.
                quiet = await self._set_levels([self._level(True)])
                if quiet and first:
                    HEALTH.emit("music_duck")
                if not quiet and self.settings.voice_recovery:
                    return False

            elif self.ducked and hold:
                # Only a fresh bridge wake can pause native playback, never a
                # follow-up, native XiaoAI recognition or the volume watchdog.
                cast = self.recent_cast
                if (not cast and self.settings.pause_native_on_wake and self.settings.voice_recovery
                        and self.settings.songloft_netease_cast):
                    # The speaker can still be playing after a bridge restart.
                    # Zero lifetime: no authority beyond this verified pause.
                    cast = CastPlayback(self.run_shell, expires=0)
                    self._cast_playback = cast  # speaker_changed invalidates in-flight reads
                if cast:
                    def current():
                        return (revision == self._wake_revision and cast.connected and self.ducked
                                and self._cast_playback is cast)
                    paused = await cast.pause_for_wake(
                        current, idle_if_unknown=self._idle_by_reference if not cast.expires else None
                    )
                    if not current():
                        cast.paused_here = False
                        return False
                    if paused is False:
                        return False
                    if cast.paused_here and cast.expires == 0:
                        HEALTH.emit('music_native_wake_pause')

    async def unduck(self):
        revision = self._wake_revision
        cast = self._cast_playback if self.cast_paused else None
        device = get_xiaoai()
        check = cast is not None and getattr(device, 'mode', None) == 'xiaoai'

        def current():
            return (cast is not None and revision == self._wake_revision and self._cast_playback is cast
                    and cast.connected and cast.paused_here and not self.playing and not self.session_active())

        if check:
            if not self.ducked or not current():
                return
            if not await wait_quiet(device, current, quiet_s=1.5, timeout=5):
                if current():
                    self.cancel_native_resume()
                    self.ducked = False
                return
        async with self._lock:
            # A new session may have started while we waited for the player.
            if revision != self._wake_revision or not self.ducked or self.session_active():
                return
            if self.cast_paused and self._cast_playback is not cast:
                return  # a pause was confirmed while waiting for the lock; watchdog will retry
            self.ducked = False
            if self.playing:
                start, end = self._level(True), self._level(False)
                levels = [round(start + (end - start) * i / 4) for i in range(1, 5)]
                if await self._set_levels(levels):
                    HEALTH.emit("music_unduck")
                else:
                    self.ducked = True  # Retry the restore on the next idle check.

            elif cast and self.cast_paused and current():
                await cast.restore(lambda: current() and not self.ducked and
                                   (not check or output_quiet(device, 0, 1.5, time.monotonic())))
                if self.cast_paused and revision == self._wake_revision:
                    self.cancel_native_resume()

    async def _set_levels(self, levels):
        script = " && sleep 0.05 && ".join(f"amixer -q cset name=xqmusicvol {v}" for v in levels)
        try:
            result = await self.run_shell(script, 3000)
            if result.exit_code:
                raise MusicError(f"amixer exit={result.exit_code}")
            return True
        except Exception as error:
            print(f"⚠️ 调整音乐音量失败: {error}")
            return False

    async def watchdog(self, interval=1.0):
        """Reapply the quiet level while listening and recover after a native
        capture or a wake that did not start a conversation."""
        while True:
            await asyncio.sleep(interval)
            if not self.ducked:
                continue
            if self.session_active():
                if self.playing:
                    async with self._lock:
                        # Never let a delayed refresh undo a completed restore.
                        if self.ducked and self.playing and self.session_active():
                            await self._set_levels([self._level(True)])
            elif self.clock() > self._duck_until:
                await self.unduck()
