"""Catalogue lookup, live metadata and optional commands to Songloft's managed speaker."""

import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

from xiaozhi.services.music.library import Found, MusicLibrary, Track, normalize, split_artists
from xiaozhi.services.music.catalogue_match import Index as _Index, file_alias, key as _key

NETEASE = "daily-recommendation"
LIVE_SOURCE = "netease_live"


@dataclass
class CatalogueTrack(Track):
    source: str = "local"
    # Only a live result can carry a plugin identity. Not a bridge or library media ID.
    speaker_track: dict | None = field(default=None, repr=False)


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
        with self._request('GET', '/media-players', timeout=(1, 2)) as response:
            if response.status_code in (401, 403):
                return '请检查 Songloft 设备访问权限。'
            if response.status_code != 200:
                return '未能读取投放设备，请检查 Songloft 版本和智能音箱插件。'
            data = response.json()
        rows = data.get('devices') if isinstance(data, dict) else None
        if not isinstance(rows, list) or not all(isinstance(d, dict) for d in rows):
            return '无法确认投放设备。'
        speakers = [d for d in rows if d.get('type') in ('speaker', 'group')]
        if not speakers:
            return '未找到受管音箱，请先在 Songloft 智能音箱插件中接入音箱。'
        if len(speakers) != 1 or speakers[0]['type'] != 'speaker':
            return '投放目标不唯一，请在 Songloft 中只保留一台受管音箱，不使用分组。'
        if speakers[0].get('available') is not True:
            return 'Songloft 受管音箱离线。'
        return ''

    def send_to_speaker(self, track):
        # Only hand off the selection. No browser target, stream URL, retries or media proxy.
        song = track.speaker_track
        if track.source != LIVE_SOURCE or not song:
            return False, '没有可投放的网易云单曲标识。'
        path = f'/jsplugin/{NETEASE}/netease/play'
        with self._request('POST', path, timeout=(1, 4), stream=True,
                           json={'id': song['id'], 'target': 'speaker', 'track': song}) as response:
            if response.status_code in (401, 403):
                return False, '音箱投放未获授权，请检查 Songloft 和网易云登录。'
            if 'application/json' not in response.headers.get('Content-Type', '').lower():
                return False, '未收到有效的音箱投放回执。'
            data = response.json()
            if not isinstance(data, dict):
                return False, '未收到有效的音箱投放回执。'
            if response.status_code == 200 and data.get('accepted') is True:
                return True, f'已向 Songloft 音箱提交《{track.title}》。'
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
                          speaker_track=_speaker_track(row, names))


def _metadata(found, source):
    if found.kind == "none":
        return found
    found.source = source
    if found.kind != "ambiguous":
        label = found.tracks[0].label() if found.kind == "track" else found.artist + "的歌曲"
        where = "网易云实时搜索" if source == LIVE_SOURCE else "网易云已同步歌单"
        found.kind = "metadata"
        found.notice = f"{where}找到了{label}，请使用授权播放器播放。"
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
        self._search_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="songloft") if self.live_search else None
        self._pending = {}
        self._scan_lock = threading.Lock()
        self._home = self._online = self._unsupported = None
        self.stale = False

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
                              duration=float(row.get("duration") or 0), source=source)

    def scan(self):
        with self._scan_lock:
            try:
                rows = self.client.rows(bool(self.dav or self.netease))
                tracks, aliases = {}, {}
                for row in rows:
                    track = self._track_from_row(row)
                    if track:
                        tracks[track.id] = track
                        if track.source == 'local':
                            aliases[track.id] = file_alias(row, track.artists)
                home = [t for t in tracks.values() if t.source in ("local", "dav")]
                unsupported = [t for t in tracks.values() if t.source == "unsupported"]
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
                self.by_id = {t.id: t for t in home}
                self.tracks = home
                self.scanned_at = time.time()
                self.stale = False
            return len(home)

    def find(self, query, shuffle=random.shuffle):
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
        if found.kind != 'none' or found.notice:
            return found
        if not self.netease:
            found.stages.append(_stage(found, 'netease', 'disabled'))
            return found
        result = _metadata(online.lookup(key, shuffle), 'netease')
        result.stages = found.stages + [_stage(result, 'netease')]
        return result

    def _search_live(self, keyword):
        rows = self.client.search_songs(keyword)
        tracks = [_live_track(i, row) for i, row in enumerate(rows)]
        return _Index(tracks, self._names)

    def _forget_search(self, keyword):
        with self._lock:
            self._pending.pop(keyword, None)

    def assisted(self, query, *, model=False):
        """Keep local hits and blocking outcomes. Retry at most one validated spelling."""
        from .correction import near, plain, rewrite, split, suggestions
        from xiaozhi.services.audio.health import HEALTH

        def corrected(result, method, target):
            result.correction, result.corrected_query = method, target
            HEALTH.emit('music_correction', method=method)
            print(f'🎵 歌名纠错: {query} → {target}')
            return result

        direct = self.find(query, shuffle=lambda _: None)
        if direct.kind != 'none' or direct.notice:
            return _trace(direct)
        target = rewrite(query, self.corrections)
        if target != query:
            return corrected(self.resolve(target), 'dictionary', target)
        start = time.monotonic()
        found = self.resolve(query)
        if found.kind != 'none' or found.notice or found.reason in ('artist', 'version'):
            return found
        prefix, title = split(query)
        if not plain(title) or len(query) > 48 or not re.fullmatch('[一-鿿a-zA-Z0-9]+', query) or any(
                s.get('reason') in ('artist', 'version') for s in found.stages):
            return found
        with self._lock:
            home, online = self._home, self._online
        matched_index = home
        options = suggestions(home, query)
        if not options:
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
        elif model and self.suggest_title and time.monotonic() - start < 2:
            proposal = self.suggest_title(title)
            if not proposal or not plain(proposal) or not near(title, proposal):
                return found
            target, method = prefix + proposal, 'model'
        else:
            return found
        checked = self.resolve(target)
        if checked.kind == 'track' or (checked.kind == 'metadata' and checked.method != 'artist'):
            return corrected(checked, method, target)
        return checked if checked.notice else found

    def resolve(self, query, shuffle=random.shuffle, *, allow_live=True):
        """Resolve one explicit lookup and emit its redacted trace. Inventory uses find()."""
        found = self.find(query, shuffle)
        if found.kind != 'none' or found.notice or not _key(query):
            return _trace(found)
        if not self.live_search or not allow_live:
            found.stages.append(_stage(found, LIVE_SOURCE, 'disabled' if not self.live_search else 'skipped'))
            return _trace(found)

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
        result = _metadata(index.lookup(_key(keyword), shuffle), LIVE_SOURCE)
        if self.speaker_cast and result.kind == 'metadata':
            if result.method == 'artist':
                result.notice = '网易云找到了歌手，请说播放加完整歌名。'
            else:
                result.notice = f'网易云找到了《{result.title}》。仅检索，不投放。请直接说播放加歌名。'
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
