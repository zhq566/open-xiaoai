"""小七's music: songs from a local folder, played on the speaker.

The library (library.py) is read from the folder mounted at
`music.library`; the speaker fetches each song from the bridge over HTTP
(server.py) and plays it with its own player (player.py). Requests arrive
from the xiaozhi provider ("播放梁静茹的勇气", "暂停") and from Hermes' music
tool; "你好小七" turns the music down until the conversation ends.
"""

import asyncio
import os
import secrets
import threading
import time

from xiaozhi.ref import set_music
from xiaozhi.services.audio.health import HEALTH
from xiaozhi.services.music import server
from xiaozhi.services.music.library import MusicLibrary, normalize
from xiaozhi.services.music.player import NOT_HANDLED, MusicError, MusicPlayer, MusicSettings, shell_results, match_details
from xiaozhi.services.music.intent import parse, voice_song


class MusicService:
    def __init__(self, settings, loop, run_shell, session_active=lambda: False,
                 end_after_reply=None, names=()):
        self.settings = settings
        self.loop = loop
        if settings.backend == "songloft":
            from xiaozhi.services.music.songloft import SongloftLibrary
            self.library = SongloftLibrary(settings)
        else:
            self.library = MusicLibrary(settings.library, settings.formats, settings.exclude_dirs,
                                        settings.aliases, settings.index_path)
        self.player = MusicPlayer(self.library, shell_results(run_shell), settings, session_active)
        self.end_after_reply = end_after_reply
        self.names = tuple(names)
        self._preview_lock = threading.Lock()
        self._preview = None
        self._rescan_lock = threading.Lock()
        self._next_scan_at = None

    def start(self):
        server.serve(self, self.settings.http_port)
        threading.Thread(target=self._scan_loop, name="music-scan", daemon=True).start()
        asyncio.run_coroutine_threadsafe(self.player.watchdog(), self.loop)
        print(f"🎵 音乐服务已启动：{self.settings.backend}，端口 {self.settings.http_port}")

    def _scan_loop(self):
        while True:
            self._next_scan_at = None
            self.rescan()
            delay = max(60.0, float(self.settings.rescan_minutes) * 60)
            self._next_scan_at = time.time() + delay
            time.sleep(delay)

    def rescan(self):
        # A panel click during an automatic scan must not queue another full scan.
        if not self._rescan_lock.acquire(blocking=False):
            return {"busy": True, "error": "曲库正在同步"}
        try:
            return self._rescan()
        finally:
            self._rescan_lock.release()

    def _rescan(self):
        before = len(self.library.tracks) if self.library.ready else None
        started = time.monotonic()
        try:
            count = self.library.scan()
        except Exception as error:
            print(f"❌ 读取曲库失败: {error}")
            HEALTH.emit("music_scan_error", error=str(error)[:200])
            return {"error": str(error)}
        if count != before:
            print(f"🎵 曲库共 {count} 首（{time.monotonic() - started:.1f}s）")
            HEALTH.emit("music_scan", tracks=count, seconds=round(time.monotonic() - started, 1))
        return {"tracks": count}

    def _call(self, coro, timeout=20):
        """Run on the bridge's loop from an HTTP thread."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def _answered(self, text, result):
        if result.get("handled"):
            print(f"🎵 音乐请求: {text} -> {result.get('say')!r}")
            if result.get("end") and self.end_after_reply:
                # The conversation ends once this is answered, and the
                # music comes back to full volume.
                self.end_after_reply()
        return result

    # ---- requests -------------------------------------------------------

    def command(self, text, session=''):
        """A spoken request, from the xiaozhi provider."""
        history = self.settings.song_history if session and self.settings.voice_recovery else None
        generation = history.begin() if history else None
        trace = {} if history else None
        # Local voice may wait for both the spoken introduction and the player.
        reply = self._call(self.player.command(text, self.names, session, trace=trace), timeout=35 if session else 20)
        if trace and trace.get('query') and reply.get('handled'):
            history.diagnostic(text, trace['query'])
            history.record(generation, text, trace, reply)
        return self._answered(text, reply)

    def simulate(self, text):
        """Resolve a hypothetical first utterance without entering the player or issuing a cast ticket."""
        if self.settings.backend != 'songloft' or not self.settings.voice_recovery:
            return dict(result='请使用本地智能模式并启用 Songloft。')
        intent = parse(text, self.names)
        if not intent or intent.action == 'play':
            intent = voice_song(text, self.names, soundtracks=bool(self.settings.rewrite_song)) or intent
        if intent and intent.action == 'lyrics':
            return dict(result='识别到按歌词找歌。文字模拟不调用模型，也不搜索歌词。')
        if intent and intent.action == 'daily':
            message = ('将通过 Songloft 投放网易云每日推荐歌单，模拟不播放。' if self.library.speaker_cast
                       else '请先启用网易云实时检索和音箱投放。')
            return dict(query='每日推荐', kind='daily', result=message)
        if intent and intent.action == 'clarify_song':
            return dict(result='听到了两个点歌请求，请只说一个完整歌名。')
        if intent and intent.action == 'confirm_title':
            return dict(query=intent.query, result='语句不完整，需要先确认播放才会检索。')
        if not intent or intent.action != 'play' or not intent.query or not intent.explicit:
            return dict(result='不是明确的单曲点歌，请输入“播放 + 歌名”或“播放 + 歌手的歌名”。')
        query = intent.query
        found = self.library.voice_lookup(intent, simulation=True)
        info = dict(query=query, **match_details(found), stages=found.stages)
        if found.kind == 'track' and (intent.clipped or found.correction == 'prefix'):
            reason = '家庭曲库有匹配项，需要确认完整歌名后才会播放。'
        elif found.kind in ('track', 'artist'):
            reason = '匹配到家庭曲库，优先使用家庭播放器。'
        elif found.kind == 'metadata' and self.library.speaker_cast and found.method != 'artist':
            if found.source == 'netease':
                reason = '命中同步歌单，实际投放前还需核对实时单曲。'
            elif found.tracks[0].speaker_track:
                if self.library.needs_cast_confirmation(intent, found):
                    reason = '实时单曲需要语音确认后才会投放。'
                else:
                    reason = '实时单曲无需二次确认，尚未检查设备和播放权限。'
            else:
                reason = '缺少可投放的单曲标识。'
        else:
            reason = found.notice or '没有匹配，需补充歌手或歌名。'
        return dict(**info, result=reason)

    def play_query(self, query):
        """Tool requests must name a target. Only the voice parser can request shuffle."""
        invalid = {**NOT_HANDLED, "playable": False, "say": "未指定歌名或歌手，没有播放。"}
        if not isinstance(query, str) or not normalize(query):
            return invalid
        if not self.library.ready:
            return {"handled": False, "error": "曲库还在整理"}
        turn = self.player._turn
        found = self.library.resolve(query)
        if found.kind == "all":  # Backend-specific normalization can also remove the query.
            return invalid
        if found.notice:
            return self._answered(query, self.player.notice(found))
        if found.kind == "none":
            return {**NOT_HANDLED, "error": f"曲库里没有{query}"}

        async def play():
            if turn != self.player._turn or self.player.voice_blocked:
                return {**NOT_HANDLED, 'error': '播放请求已被打断'}
            try:
                return await self.player.play_found(found)
            except MusicError as error:
                return {"handled": False, "error": str(error)}

        result = self._answered(query, self._call(play()))
        return {**result, "status": self.player.status()}

    def control(self, action):
        """stop, next, prev or resume, for Hermes' tool."""
        actions = {
            "stop": self.player.stop,
            "stop_speaker": lambda: self.player.stop(include_cast=True),
            "next": lambda: self.player.skip(1),
            "prev": lambda: self.player.skip(-1),
            "resume": self.player.resume,
        }
        if action not in actions:
            return {"handled": False, "error": f"unknown action {action!r}"}
        if action not in ('stop', 'stop_speaker') and not self.player.queue:
            return {"handled": False, "error": "没有可以继续的歌单，先点歌"}

        async def run():
            if action not in ('stop', 'stop_speaker') and self.player.voice_blocked:
                return {'handled': False, 'error': '小爱已接管，请重新唤醒小七'}
            try:
                outcome = await actions[action]()
                if action == 'stop_speaker':
                    return {'handled': True, 'outcome': outcome}
                return {"handled": True}
            except MusicError as error:
                return {"handled": False, "error": str(error)}

        result = self._call(run())
        if action == 'stop_speaker':
            return result
        if result.get("handled") and self.end_after_reply:
            self.end_after_reply()
        return {**result, "status": self.player.status()}

    def status(self):
        status = self.player.status()
        if self.settings.backend == "songloft":
            status.update(self.library.scan_status(), backend="songloft",
                          scanning=self._rescan_lock.locked(), next_scan_at=self._next_scan_at,
                          netease_live_search=self.library.live_search,
                          netease_speaker_cast=self.library.speaker_cast)
        else:
            status.update(library_ready=self.library.ready, library_tracks=len(self.library.tracks))
        return status

    def cast_preview(self, ticket):
        with self._preview_lock:
            if (not self._preview or ticket != self._preview[0] or time.monotonic() >= self._preview[1]):
                return dict(accepted=False, say='投放选择已失效，请重新搜索。')
            _, _, query, track = self._preview
            self._preview = None  # Consume before any device or plugin I/O, including on timeouts.
        return self._call(self.player.confirm_cast(query, track, panel=True))

    def search(self, query, limit=10, *, panel=False):
        if self.settings.backend == 'songloft' and self.settings.voice_recovery:
            found = self.library.assisted(query)
        else:
            found = self.library.resolve(query, shuffle=lambda tracks: None)
        details = {}
        if self.settings.backend == 'songloft':
            from .catalogue_match import version_info
            details = dict(stages=found.stages, method=found.method)
            if found.correction:
                details.update(correction=found.correction, corrected_query=found.corrected_query)
            if len(found.tracks) == 1 and found.method != 'artist':
                base, version = version_info(found.tracks[0].title)
                details.update(base_title=base, version=version)
                track = found.tracks[0]
                if (panel and self.library.speaker_cast and found.kind == 'metadata'
                        and (track.speaker_track or (found.source == 'netease' and track.artist))):
                    ticket = secrets.token_urlsafe(32)
                    with self._preview_lock:
                        self._preview = (ticket, time.monotonic() + 60, found.corrected_query or query, track)
                    details['cast_ticket'] = ticket
                    found.notice = '尚未播放。确认投放时会重新核对网易云实时单曲和音箱状态。'
        return {
            **details,
            "kind": found.kind, "artist": found.artist, "title": found.title,
            "missing_title": found.missing_title, "score": round(found.score, 2),
            "count": len(found.tracks),
            **({"source": found.source} if found.source else {}),
            **({"playable": False, "notice": found.notice} if found.notice else {}),
            "tracks": [{"title": t.title, "artist": t.artist, "album": t.album}
                       for t in found.tracks[:limit]],
        }

    def artists(self):
        return [{"artist": name, "songs": count} for name, count in self.library.artists()]

    # ---- conversation ---------------------------------------------------

    async def on_wake(self):
        self.player.reset_turn()
        return await self.player.duck()

    async def on_listen(self):
        # A follow-up may still need the pending song/title confirmation.
        # Once listening starts the session itself controls the quiet window.
        await self.player.duck(hold=False)

    async def announce(self, text):
        from xiaozhi.ref import get_kws, get_speaker
        if not self.player.session_active() or self.player.voice_blocked:
            return False
        kws = get_kws()
        kws.pause()
        try:
            return await get_speaker().play(text=text, timeout=9000)
        finally:
            kws.resume(reason='music_announcement')

    async def on_session_end(self):
        # An exit cancelled by a new conversation must not bring the music back.
        if not self.player.session_active():
            self.player.reset_turn()
            await self.player.unduck()


def start_music(config, loop, run_shell, session_active, end_after_reply, names=()):
    """The music service, or None when it is off or has no folder."""
    settings = MusicSettings.from_config(config)
    if not settings.enabled:
        return None
    if settings.backend not in ("folder", "songloft"):
        print("⚠️ 未知曲库类型，不启用音乐")
        return None
    if settings.backend == "folder" and not os.path.isdir(settings.library):
        print(f"⚠️ 没有找到音乐目录 {settings.library}，不启用音乐")
        return None
    try:
        service = MusicService(settings, loop, run_shell, session_active, end_after_reply, names)
    except ValueError:
        print("⚠️ 请检查音乐后端地址、自有 WebDAV 来源和 SONGLOFT_TOKEN，不启用音乐")
        return None
    if settings.voice_recovery:
        service.player.announce = service.announce
    set_music(service)
    service.start()
    return service
