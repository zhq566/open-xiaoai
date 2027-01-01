"""Catalogue lookup, live metadata and optional commands to Songloft's managed speaker."""

import os
import random
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

from xiaozhi.services.music.library import Found, MusicLibrary, Track, normalize, split_artists
from xiaozhi.services.music.catalogue_match import Index as _Index, file_alias, key as _key, version_info
from xiaozhi.services.music import speaker_status

NETEASE = "daily-recommendation"
LIVE_SOURCE = "netease_live"
AUTOPLAY_LIMIT = 20


@dataclass
class CatalogueTrack(Track):
    source: str = "local"
    # Only a live result can carry a plugin identity. Not a bridge or library media ID.
    speaker_track: dict | None = field(default=None, repr=False)
    # Ranking can change between the scan and the media identity check.
    popularity: float = field(default=0, compare=False, repr=False)


def _popularity(row):
    for key in ('popularity', 'pop', 'hot', 'playCount', 'play_count'):
        value = row.get(key)
        if type(value) in (int, float) and 0 < value < float('inf'):
            return value
    return 0


def _artist_mix(first, tracks):
    """Shuffle a bounded set of distinct songs, never drift via a duet or a fuzzy match."""
    artist = normalize(first.artist)
    online = first.source == LIVE_SOURCE
    original = _key(version_info(first.title)[0])
    seen_ids = {first.speaker_track['id'] if online else first.id}
    choices = {}
    for track in tracks:
        if artist not in map(normalize, track.artists):
            continue
        if online and not track.speaker_track:
            continue
        sid = track.speaker_track['id'] if online else track.id
        base, version = version_info(track.title)
        title = _key(base)
        if version == 'special' or sid in seen_ids or title == original:
            continue
        seen_ids.add(sid)
        # Prefer a regular recording to a live version, then retain source order.
        if title not in choices or (version != 'live' and version_info(choices[title].title)[1] == 'live'):
            choices[title] = track
    # Preserve plugin relevance for unranked search results. Home index order
    # only reflects storage/format preference, so break ties randomly there.
    ranked = list(choices.values())
    if not online:
        random.shuffle(ranked)
    ranked.sort(key=lambda t: t.popularity, reverse=True)
    mix = ranked[:AUTOPLAY_LIMIT]
    random.shuffle(mix)
    return mix


class SongloftClient:
    def __init__(self, url, token):
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.query or parts.fragment or not token):
            raise ValueError("请设置 songloft_url 实例根地址及 SONGLOFT_TOKEN 环境变量")
        self.base = url.rstrip("/") + "/api/v1"
        self._token = token

    def request(self, method, suffix="", **kwargs):
        return self._request(method, "/songs" + suffix, timeout=(3, 12), **kwargs)

    def _request(self, method, path, **kwargs):
        # Don't forward credentials through redirects, proxies or the speaker URL.
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update({"Authorization": "Bearer " + self._token, "Accept-Encoding": "identity"})
            return session.request(method, self.base + path, allow_redirects=False, **kwargs)

    def search_songs(self, keyword):
        path = f"/jsplugin/{NETEASE}/netease/search"
        with self._request("POST", path, timeout=(2, 5), json={"keyword": keyword, "kind": "song"}) as response:
            if response.status_code in (401, 403):
                raise PermissionError
            if response.status_code != 200:
                raise ValueError("搜索服务不可用")
            data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("songs"), list):
            raise ValueError("无效的单曲搜索响应")
        return data["songs"]

    def check_speaker(self):
        """Return the readiness error and the identity to pin for automatic handoffs."""
        device = {}

        def read_devices():
            with self._request('GET', '/media-players', timeout=(1, 2)) as response:
                if response.status_code in (401, 403):
                    raise PermissionError
                if response.status_code != 200:
                    raise ValueError
                return response.json()

        try:
            problem = speaker_status.check_speaker(read_devices, ready=device.update)
            identity = device.get('id')
            valid = (isinstance(identity, str) and identity.strip()) or (type(identity) is int and identity > 0)
            return problem, identity if valid else None
        except PermissionError:
            return '请检查 Songloft 设备访问权限。', None
        except (requests.RequestException, ValueError):
            return '未能读取音箱状态，请检查智能音箱插件。', None

    def daily_first(self):
        """Read today's authorized list, without refreshing it or requesting media."""
        with self._request('GET', f'/jsplugin/{NETEASE}/manage', timeout=(1, 3)) as response:
            if response.status_code in (401, 403):
                raise PermissionError
            if response.status_code != 200:
                raise ValueError
            data = response.json()
        daily = data.get('netease') if isinstance(data, dict) else None
        if not isinstance(daily, dict):
            raise ValueError
        if daily.get('authorized') is not True:
            raise PermissionError
        songs = daily.get('songs')
        if (daily.get('issue') or not data.get('day') or daily.get('date') != data['day']
                or not isinstance(songs, list) or not songs):
            return None
        first = _live_track(0, songs[0])
        return first if first.speaker_track else None

    def send_daily(self, first):
        # This is the plugin's recommended queue, NOT a single /netease/play.
        # Pin its starting row so a changed list cannot silently start elsewhere.
        return self._submit('/manage/play', {'source': 'netease', 'songId': first.speaker_track['id']})

    def send_to_speaker(self, track):
        # Only hand off the selection. No browser target, stream URL, retries or media proxy.
        song = track.speaker_track
        if track.source != LIVE_SOURCE or not song:
            return False, '没有可投放的网易云单曲标识。'
        return self._submit('/netease/play', {'id': song['id'], 'target': 'speaker', 'track': song})

    def _submit(self, endpoint, payload):
        path = f'/jsplugin/{NETEASE}{endpoint}'
        with self._request('POST', path, timeout=(1, 4), stream=True, json=payload) as response:
            if response.status_code in (401, 403):
                return False, '音箱投放未获授权，请检查 Songloft 和网易云登录。'
            if 'application/json' not in response.headers.get('Content-Type', '').lower():
                return False, '未收到有效的音箱投放回执。'
            data = response.json()
            if not isinstance(data, dict):
                return False, '未收到有效的音箱投放回执。'
            if response.status_code == 200 and data.get('accepted') is True:
                return True, '已提交播放请求。'
            if data.get('error') in ('netease_unavailable', 'playlist_track_changed'):
                return False, '每日推荐不可用或已更新，请重新点播。'
            if data.get('error') == 'speaker_missing':
                return False, '没有找到 Songloft 已接管的音箱。'
            if data.get('error') == 'speaker_ambiguous':
                return False, '有多台受管音箱，未能确定投放目标。'
            return False, '投放未获确认，请检查网易云播放权限和音箱状态。'

    def rows(self, include_remote):
        params = {"type": "local,remote" if include_remote else "local", "limit": 200, "after": ""}
        cursors = set()
        while True:
            with self.request("GET", params=params) as response:
                if response.status_code != 200:
                    raise ValueError(f"曲库返回 HTTP {response.status_code}")
                page = response.json()
            rows = page["songs"]
            if rows is None and page.get("has_more") is False:
                return
            if not isinstance(rows, list) or not isinstance(page.get("has_more"), bool):
                raise ValueError("无效的 Songloft 分页响应")
            yield from rows
            if not page["has_more"]:
                return
            cursor = page.get("next_cursor")
            if not rows or not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise ValueError("无效的 Songloft 游标")
            cursors.add(cursor)
            params["after"] = cursor


def _speaker_track(row, names):
    # Match the plugin's search-result shape, never forward URLs or opaque playback fields.
    sid = row.get('id')
    if type(sid) is not int or not 0 < sid < 2**53 or not names:
        return None
    song = {'id': sid, 'title': row['title'].strip(), 'artist': ' / '.join(names)}
    artists = []
    for artist in row.get('artists') or []:
        if isinstance(artist, dict) and isinstance(artist.get('name'), str) and artist['name'].strip():
            item = {'name': artist['name'].strip()}
            if type(artist.get('id')) is int:
                item['id'] = artist['id']
            artists.append(item)
    if artists:
        song['artists'] = artists
    for key, types in [('album', (str,)), ('albumId', (int,)), ('duration', (int, float)), ('vip', (bool,))]:
        if type(row.get(key)) in types:
            song[key] = row[key]
    return song


def _live_track(index, row):
    # Search results are not Songloft song IDs. Never import URLs or plugin playback data.
    if not isinstance(row, dict) or not isinstance(row.get("title"), str) or not normalize(row["title"]):
        raise ValueError("无效的搜索曲目")
    artists = row.get("artists") or []
    if not isinstance(artists, list):
        raise ValueError("无效的歌手列表")
    names = [a["name"].strip() for a in artists if isinstance(a, dict)
             and isinstance(a.get("name"), str) and a["name"].strip()]
    if not names and isinstance(row.get("artist"), str):
        names = split_artists(row["artist"])
    album = row.get("album")
    return CatalogueTrack(f"live:{index}", "", "", row["title"].strip(), names,
                          album if isinstance(album, str) else "", source=LIVE_SOURCE,
                          speaker_track=_speaker_track(row, names), popularity=_popularity(row))


def _metadata(found, source, speaker_cast):
    if found.kind == "none":
        return found
    found.source = source
    if found.kind != "ambiguous":
        label = found.tracks[0].label() if found.kind == "track" else found.artist + "的歌曲"
        where = "网易云实时搜索" if source == LIVE_SOURCE else "网易云已同步歌单"
        found.kind = "metadata"
        if not speaker_cast:
            found.notice = f'{where}找到了{label}。当前仅检索，未启用 Songloft 音箱投放。'
        elif found.method == 'artist':
            found.notice = '网易云找到了歌手，请说播放加完整歌名。'
        elif source == LIVE_SOURCE and not found.tracks[0].speaker_track:
            found.notice = '搜索结果缺少可投放的单曲标识。'
        else:
            found.notice = f'{where}找到了{label}。本次仅检索，请对音箱说播放加歌名。'
    return found


def _stage(found, stage, outcome=None, returned=None):
    item = dict(stage=stage, outcome=outcome or found.kind, candidates=found.candidates, method=found.method)
    if found.reason:
        item['reason'] = found.reason
    if returned is not None:
        item['returned'] = returned
        if returned == 0:
            item['reason'] = 'empty'
    return item


def _trace(found):
    # One bounded event per lookup. Never pass query, track labels, paths or upstream responses.
    from xiaozhi.services.audio.health import HEALTH
    if found.stages:
        HEALTH.emit('music_lookup', stages=found.stages)
    return found


class SongloftLibrary(MusicLibrary):
    def __init__(self, settings):
        super().__init__("", settings.formats, aliases=settings.aliases)
        self.client = SongloftClient(settings.songloft_url, os.getenv("SONGLOFT_TOKEN", "").strip())
        self.dav = settings.songloft_dav_plugin.strip()
        if self.dav and self.dav not in ("dav", "webdav", "wendav"):
            raise ValueError("仅能将自有 WebDAV 插件（dav/webdav/wendav）设为家庭来源")
        self.live_search = settings.songloft_netease_live_search is True
        self.netease = self.live_search or settings.songloft_netease_metadata
        self.speaker_cast = self.live_search and settings.voice_recovery and settings.songloft_netease_cast is True
        self.corrections = dict(settings.title_corrections)
        self.suggest_title = settings.suggest_title
        self.rewrite_song = settings.rewrite_song
        self._search_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="songloft") if self.live_search else None
        self._pending = {}
        self._scan_lock = threading.Lock()
        self._home = self._online = self._unsupported = None
        self._filtered = {}
        self.stale = False

    def scan_status(self):
        # Keep counts, exclusions and completion time from the same successful snapshot.
        with self._lock:
            count = len(self.tracks)
            return dict(library_ready=self.ready, library_tracks=count, stale=self.stale,
                        library_total=count + sum(self._filtered.values()) if self.ready else None,
                        library_filtered=self._filtered.copy(), last_scan_at=self.scanned_at,
                        netease_metadata_tracks=self.online_count)

    def _track_from_row(self, row):
        if row.get("is_video"):
            return None
        plugin = row.get("plugin_entry_path")
        if row["type"] == "local" and not plugin:
            source = "local"
        elif row["type"] == "remote" and self.dav and plugin == self.dav:
            source = "dav"
        elif row["type"] == "remote" and self.netease and plugin == NETEASE:
            source = "netease"
        else:
            return None
        sid = row["id"]
        title = (row.get("title") or "").strip()
        if type(sid) is not int or sid <= 0 or not normalize(title):
            return None
        ext = (row.get("format") or "").lower().lstrip(".")
        if source != "netease" and (ext not in self.formats or not re.fullmatch(r"[a-z0-9]+", ext)):
            source = "unsupported"
        # No upstream URL, path, cookie or plugin source_data is retained.
        return CatalogueTrack(str(sid), f"songloft/{sid}", ext, title,
                              split_artists(row.get("artist")), row.get("album") or "",
                              duration=float(row.get("duration") or 0), source=source, popularity=_popularity(row))

    def scan(self):
        with self._scan_lock:
            try:
                rows = self.client.rows(bool(self.dav or self.netease))
                tracks, aliases = {}, {}
                filtered = Counter()
                for row in rows:
                    track = self._track_from_row(row)
                    # Only count local and explicitly enabled DAV rows, not cloud metadata.
                    if row['type'] == 'local' or (row['type'] == 'remote' and self.dav
                                                 and row.get('plugin_entry_path') == self.dav):
                        if row.get('is_video'):
                            filtered['video'] += 1
                        elif row['type'] == 'local' and row.get('plugin_entry_path'):
                            filtered['source'] += 1
                        elif not track:
                            filtered['invalid'] += 1
                        elif track.id in tracks:
                            filtered['duplicate'] += 1
                    if track:
                        tracks[track.id] = track
                        if track.source == 'local':
                            aliases[track.id] = file_alias(row, track.artists)
                home = [t for t in tracks.values() if t.source in ("local", "dav")]
                unsupported = [t for t in tracks.values() if t.source == "unsupported"]
                for track in unsupported:
                    filtered['unsupported_format' if track.ext.strip() else 'missing_format'] += 1
                home.sort(key=lambda t: (t.source != "local", self.formats.index(t.ext), t.id))
                online = [t for t in tracks.values() if t.source == "netease"]
                home_index = _Index(home, self._names, aliases)
                online_index = _Index(online, self._names)
                unavailable = _Index(unsupported, self._names)
            except Exception:
                with self._lock:
                    self.stale = True
                raise RuntimeError("Songloft 同步失败，请检查服务、凭据及分页响应") from None
            with self._lock:
                self._home, self._online, self._unsupported = home_index, online_index, unavailable
                self._filtered = dict(filtered)
                self.by_id = {t.id: t for t in home}
                self.tracks = home
                self.scanned_at = time.time()
                self.stale = False
            return len(home)

    def find(self, query, shuffle=random.shuffle, *, home_only=False):
        with self._lock:
            home, online, stale = self._home, self._online, self.stale
            unsupported = self._unsupported
        if home is None:
            found = Found('none', notice='Songloft 曲库尚未同步完成。')
            found.stages.append(_stage(found, 'home', 'pending'))
            return found
        key = _key(query)
        if not key:
            queue = list(home.tracks)
            shuffle(queue)
            return Found('all' if queue else 'none', queue)
        found = home.lookup(key, shuffle)
        if found.kind == 'none' or (found.method not in ('exact', 'artist') and key in unsupported.exact):
            unavailable = unsupported.lookup(key, shuffle)
            if unavailable.kind != 'none':
                found = Found('unsupported', method=unavailable.method, candidates=unavailable.candidates,
                              notice='家庭曲库中有匹配项，但音箱不支持该格式或格式未知。')
            elif stale:
                found.notice = '家庭曲库同步失败，暂时无法确认这首歌。'
        found.stages.append(_stage(found, 'home', 'stale' if stale and found.kind == 'none' else found.kind))
        if found.kind != 'none' or found.notice or home_only:
            return found
        if not self.netease:
            found.stages.append(_stage(found, 'netease', 'disabled'))
            return found
        result = _metadata(online.lookup(key, shuffle), 'netease', self.speaker_cast)
        result.stages = found.stages + [_stage(result, 'netease')]
        return result

    def artist_mix(self, first):
        """Only expand an actual playback request. Never cross the home/plugin boundary."""
        artist = normalize(first.artist)
        if not artist or self.stale:
            return []
        if first.source == LIVE_SOURCE:
            if (not self.speaker_cast or not first.speaker_track or len(first.artist) > 100
                    or not first.artist.isprintable() or re.search(r'[/\\@]', first.artist)):
                return []
            rows = self.client.search_songs(first.artist)
            tracks = []
            for i, row in enumerate(rows):
                try:
                    tracks.append(_live_track(i, row))
                except ValueError:
                    continue
        else:
            with self._lock:
                if first.source not in ('local', 'dav') or self.by_id.get(first.id) != first:
                    return []
                tracks = self._home.artists.get(artist, ())
        return _artist_mix(first, tracks)

    def _search_live(self, keyword):
        rows = self.client.search_songs(keyword)
        tracks = [_live_track(i, row) for i, row in enumerate(rows)]
        return _Index(tracks, self._names)

    def _forget_search(self, keyword):
        with self._lock:
            self._pending.pop(keyword, None)

    def _rewritten(self, query, utterance, found, current, *, lyrics=False):
        """A model may nominate one search, never a playback target or a version change."""
        from .catalogue_match import LIVE, version_info
        from .correction import compatible_artist

        if (not current() or LIVE.search(query) or version_info(query)[1] != 'plain'
                or not re.fullmatch(r'[一-鿿a-zA-Z0-9]{2,64}', query)):
            return found
        proposal = self.rewrite_song(utterance)
        if not proposal or not current():
            return found
        keyword, title, artist = (proposal[k] for k in ('keyword', 'title', 'artist'))
        if (normalize(keyword) == normalize(query) or version_info(title)[1] != 'plain'
                or LIVE.search(title) or normalize(keyword) != normalize(title + artist)):
            return found
        if lyrics:
            # A line can contain 的 anywhere. Never search a model echo of the line.
            if not normalize(artist) or normalize(title) == normalize(query):
                return found
        elif not compatible_artist(query, title, artist, self):
            return found
        checked = self.resolve(keyword)
        if not current():
            return found
        if checked.kind in ('ambiguous', 'unavailable', 'unsupported'):
            return checked
        if checked.kind not in ('track', 'metadata') or checked.method != 'exact' or len(checked.tracks) != 1:
            return found
        track = checked.tracks[0]
        if (normalize(title) != normalize(track.title) or version_info(track.title)[1] != 'plain'
                or (artist and normalize(artist) not in {normalize(a) for a in track.artists})):
            return found
        checked.correction, checked.corrected_query = 'rewrite', keyword
        from xiaozhi.services.audio.health import HEALTH
        HEALTH.emit('music_correction', method='rewrite')
        return checked

    def voice_lookup(self, intent, *, model=False, simulation=False, utterance='', current=lambda: True):
        """The simulator and voice player must use the same scope and retry rules."""
        if intent.action == 'lyrics':
            # No title lookup, spelling fallback or plugin request with the raw clue.
            miss = Found('none')
            if (not model or simulation or intent.home_only or not self.rewrite_song or not utterance
                    or not self.ready or self.stale or len(intent.query) < 4):
                return miss
            return self._rewritten(intent.query, utterance, miss, current, lyrics=True)
        if intent.clipped:
            # Never send joined attempts online or guess a version from an incomplete title.
            found = self.resolve(intent.query, home_only=True)
            if found.kind == 'track' and found.method == 'exact' and not self.stale:
                return found
            return Found('none', stages=found.stages, notice='没听清完整歌名，请只说一次播放加歌名。')
        return self.assisted(intent.query, model=model, simulation=simulation, utterance=utterance,
                             current=current, home_only=intent.home_only,
                             suggest_prefix=(model or simulation) and not intent.platform and intent.mode != 'artist_only')

    def assisted(self, query, *, model=False, simulation=False, utterance='', current=lambda: True,
                 home_only=False, suggest_prefix=False):
        """Keep local hits and blocking outcomes. Retry at most one validated suggestion."""
        from .correction import near, plain, rewrite, split, suggestions, syllables
        from xiaozhi.services.audio.health import HEALTH

        def corrected(result, method, target):
            result.correction, result.corrected_query = method, target
            if not simulation:
                HEALTH.emit('music_correction', method=method)
                print(f'🎵 歌名纠错: {query} → {target}')
            return result

        direct = self.find(query, shuffle=lambda _: None, home_only=home_only)
        if direct.kind != 'none' or direct.notice:
            return _trace(direct)
        target = rewrite(query, self.corrections)
        if target != query:
            return corrected(self.resolve(target, home_only=home_only), 'dictionary', target)
        if (suggest_prefix and not self.stale and not any(s.get('reason') for s in direct.stages)
                and '的' not in query and re.fullmatch('[一-鿿]{2,4}', query)):
            with self._lock:
                target = self._home.completions.get(query)
            if target:
                candidate = self.find(target, home_only=True)
                if candidate.kind == 'track' and candidate.method == 'exact':
                    return corrected(_trace(candidate), 'prefix', target)
        start = time.monotonic()
        if home_only:
            model = False
        found = _trace(direct) if home_only else self.resolve(query)
        if found.kind != 'none' or found.notice:
            return found
        reasons = {found.reason, *(s.get('reason') for s in found.stages)}
        if 'version' in reasons:
            return found
        structured = model and not simulation and self.rewrite_song and utterance
        prefix, title = split(query)
        simple = (plain(title) and len(query) <= 48 and re.fullmatch('[一-鿿a-zA-Z0-9]+', query)
                  and 'artist' not in reasons)
        if not simple and not structured:
            return found
        with self._lock:
            home, online = self._home, self._online
        matched_index = home
        options = suggestions(home, query) if simple else set()
        if simple and not options and not home_only:
            matched_index = online
            options = suggestions(online, query)
        method = 'near'
        if len(options) > 1:
            conflict = Found('ambiguous', notice='有多个近音歌名，请补充歌手和完整歌名。',
                             candidates=len(options), method='near')
            conflict.stages = [_stage(conflict, 'home' if home is matched_index else 'netease')]
            return _trace(conflict)
        if options:
            target = options.pop()
        elif not model or simulation or time.monotonic() - start >= 2 or not current():
            return found
        elif structured:
            return self._rewritten(query, utterance, found, current)
        elif self.suggest_title:
            proposal = self.suggest_title(title)
            if (not proposal or proposal == title or not plain(proposal) or len(proposal) != len(title)
                    or not (syllables(title) == syllables(proposal) or near(title, proposal))):
                return found
            target, method = prefix + proposal, 'model'
        else:
            return found
        checked = self.resolve(target, home_only=home_only)
        if checked.kind == 'track' or (checked.kind == 'metadata' and checked.method != 'artist'):
            return corrected(checked, method, target)
        return checked if checked.notice else found

    def resolve(self, query, shuffle=random.shuffle, *, allow_live=True, home_only=False):
        """Resolve one explicit lookup and emit its redacted trace. Inventory uses find()."""
        found = self.find(query, shuffle, home_only=home_only)
        if home_only or found.kind != 'none' or found.notice or not _key(query):
            return _trace(found)
        if not self.live_search or not allow_live:
            found.stages.append(_stage(found, LIVE_SOURCE, 'disabled' if not self.live_search else 'skipped'))
            return _trace(found)

        return self._live_lookup(query, found, shuffle)

    @staticmethod
    def needs_cast_confirmation(intent, found, previous=False):
        if (previous or intent.action != 'play' or intent.clipped
                or found.correction not in ('', 'dictionary')):
            return True
        if found.method == 'exact':
            return False
        if (found.method != 'phonetic' or found.candidates != 1 or len(found.tracks) != 1
                or not intent.explicit or found.reason or found.correction):
            return True
        # The search index joins syllables (e.g. 西安 and 先). Playback requires
        # matching boundaries, the full title and any spoken artist, not an alias.
        from .catalogue_match import keys
        from .correction import syllables
        track = found.tracks[0]
        if version_info(track.title)[1] != 'plain':
            return True
        query = normalize(intent.query)
        if not re.fullmatch('[一-鿿]+', query):
            return True
        labels = keys(normalize(track.title), {normalize(name) for name in track.artists})
        return not any(syllables(query) == syllables(label) for label in labels)

    def for_cast(self, found, *, voice_query=''):
        """Only explicit cast requests can resolve a synced label to a fresh plugin ID."""
        if not (self.speaker_cast and found.kind == 'metadata' and found.source == 'netease'
                and found.method != 'artist' and len(found.tracks) == 1):
            return found
        track = found.tracks[0]
        if not normalize(track.artist):
            return Found('unavailable', notice='同步歌曲缺少歌手，无法核对投放曲目。')
        result = self._live_lookup(f'{track.title} {track.artist}', found, random.shuffle,
                                   synced=track, voice_query=voice_query)
        result.correction, result.corrected_query = found.correction, found.corrected_query
        return result

    def _live_lookup(self, query, found, shuffle, synced=None, voice_query=''):
        def finish(result, outcome=None, returned=None):
            result.stages = found.stages + [_stage(result, LIVE_SOURCE, outcome, returned)]
            return _trace(result)

        keyword = query.strip()
        if len(keyword) > 100 or not keyword.isprintable() or re.search(r"://|[/\\]|@", keyword):
            return finish(Found('none', notice='请只提供歌名和歌手。'), 'invalid')

        # Share simultaneous identical searches, never cache past keywords or queue unbounded work.
        with self._lock:
            pending = self._pending.get(keyword)
            if pending is None:
                if len(self._pending) >= 4:
                    return finish(Found('unavailable', source=LIVE_SOURCE, notice='网易云实时搜索繁忙，请稍后再试。'), 'busy')
                future = self._search_pool.submit(self._search_live, keyword)
                self._pending[keyword] = future
        if pending is None:
            # A completed future may invoke the callback synchronously, so register outside the lock.
            future.add_done_callback(lambda _: self._forget_search(keyword))
        else:
            future = pending
        try:
            index = future.result(timeout=8)
        except PermissionError:
            return finish(Found('unavailable', source=LIVE_SOURCE, notice='网易云实时搜索未获授权，请检查 Songloft 和插件授权。'), 'denied')
        except (requests.RequestException, ValueError, TimeoutError):
            return finish(Found('unavailable', source=LIVE_SOURCE, notice='网易云实时搜索暂时不可用，请稍后再试。'))
        if synced is None:
            match = index.lookup(_key(keyword), shuffle)
        else:
            # Never use the Songloft catalogue ID or fall back to a different recording.
            matches = [t for t in index.tracks if normalize(t.title) == normalize(synced.title)
                       and set(map(normalize, t.artists)) == set(map(normalize, synced.artists))
                       and (not synced.album or normalize(t.album) == normalize(synced.album))]
            if not matches:
                return finish(Found('unavailable', source=LIVE_SOURCE,
                                    notice='已在同步歌单找到歌曲，但实时搜索未匹配到相同歌手和版本，未投放。'),
                              returned=len(index.tracks))
            match = index.select(matches, found.method, found.score)
            if voice_query and found.method == 'phonetic' and match.kind == 'track':
                # Filtering by the synced artist/album can hide other recordings
                # matching what was actually spoken. Reuse this same live response.
                spoken = index.lookup(_key(voice_query), shuffle)
                if spoken.method != 'phonetic' or spoken.tracks != match.tracks or spoken.candidates != 1:
                    match.reason = 'phonetic_conflict'
        result = _metadata(match, LIVE_SOURCE, self.speaker_cast)
        return finish(result, returned=len(index.tracks))

    def open_media(self, track, head, requested):
        # Only rows from the home snapshot are eligible. Check the source again
        # in case the upstream catalogue changed between scans.
        if track.source not in ("local", "dav") or self.by_id.get(track.id) != track:
            raise ValueError("不可播放的来源")
        suffix = f"/{track.id}"
        with self.client.request("GET", suffix) as response:
            if response.status_code != 200:
                raise ValueError("无法确认曲目来源")
            row = response.json()
            if not isinstance(row, dict) or not row.get("type") or self._track_from_row(row) != track:
                raise ValueError("曲目已变化，请重新同步")
        headers = {"Range": requested} if requested else {}
        return self.client.request("HEAD" if head else "GET", suffix + "/play", headers=headers, stream=True)

    @property
    def online_count(self):
        return len(self._online.tracks) if self._online else 0
