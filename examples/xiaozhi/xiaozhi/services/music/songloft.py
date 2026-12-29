"""Offline catalogue lookup plus opt-in live metadata search for explicit music requests."""

import os
import random
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests

from xiaozhi.services.music.library import Found, MusicLibrary, Track, normalize, pinyin, split_artists

NETEASE = "daily-recommendation"
LIVE_SOURCE = "netease_live"
LIVE = re.compile(r"(?:live版?|现场版?|演唱会版?)$", re.I)


@dataclass
class CatalogueTrack(Track):
    source: str = "local"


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


def _key(text):
    return LIVE.sub("live", normalize(text))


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
                          album if isinstance(album, str) else "", source=LIVE_SOURCE)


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


class _Index:
    """Exact spelling before homophones. Never strip version suffixes or guess a different song."""

    def __init__(self, tracks, names):
        self.tracks = tracks
        self.exact = defaultdict(list)
        self.phonetic = defaultdict(list)
        self.artists = defaultdict(list)
        for track in tracks:
            title = _key(track.title)
            keys = {title}
            for name in names(track):
                artist = normalize(name)
                if not artist:
                    continue
                self.artists[artist].append(track)
                keys.update((artist + title, artist + "的" + title, artist + "唱的" + title, title + artist))
            for key in keys:
                self.exact[key].append(track)
            for key in {pinyin(k) for k in keys}:
                self.phonetic[key].append(track)
        for name in list(self.artists):
            self.artists[name] = list({t.id: t for t in self.artists[name]}.values())

    def lookup(self, key, shuffle):
        matches = self.exact.get(key)
        score = 1.0
        if not matches and key in self.artists:
            queue = list(self.artists[key])
            shuffle(queue)
            return Found("artist", queue, artist=queue[0].artist, score=1.0)
        if not matches:
            matches = self.phonetic.get(pinyin(key))
            score = 0.97
        if not matches:
            return Found("none")
        # The scan orders copies by source and format, never by the upstream list's recency.
        choices = {}
        for track in matches:
            choices.setdefault((normalize(track.title), tuple(map(normalize, track.artists))), track)
        if len(choices) > 1:
            labels = "、".join(t.label() for t in list(choices.values())[:3])
            return Found("ambiguous", notice=f"找到多个版本：{labels}。请说出歌手和完整歌名。")
        track = next(iter(choices.values()))
        return Found("track", [track], artist=track.artist, title=track.title, score=score, source=track.source)


class SongloftLibrary(MusicLibrary):
    def __init__(self, settings):
        super().__init__("", settings.formats, aliases=settings.aliases)
        self.client = SongloftClient(settings.songloft_url, os.getenv("SONGLOFT_TOKEN", "").strip())
        self.dav = settings.songloft_dav_plugin.strip()
        if self.dav and self.dav not in ("dav", "webdav", "wendav"):
            raise ValueError("仅能将自有 WebDAV 插件（dav/webdav/wendav）设为家庭来源")
        self.live_search = settings.songloft_netease_live_search is True
        self.netease = self.live_search or settings.songloft_netease_metadata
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
                tracks = {t.id: t for row in rows if (t := self._track_from_row(row))}
                home = [t for t in tracks.values() if t.source in ("local", "dav")]
                unsupported = [t for t in tracks.values() if t.source == "unsupported"]
                home.sort(key=lambda t: (t.source != "local", self.formats.index(t.ext), t.id))
                online = [t for t in tracks.values() if t.source == "netease"]
                home_index = _Index(home, self._names)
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
            return Found("none", notice="Songloft 曲库尚未同步完成。")
        key = _key(query)
        if not key:
            queue = list(home.tracks)
            shuffle(queue)
            return Found("all" if queue else "none", queue)
        found = home.lookup(key, shuffle)
        if found.kind != "none":
            return found
        if unsupported.lookup(key, shuffle).kind != "none":
            return Found("unsupported", notice="家庭曲库中有匹配项，但音箱不支持该格式或格式未知。")
        if stale:
            return Found("none", notice="家庭曲库同步失败，暂时无法确认这首歌。")
        return _metadata(online.lookup(key, shuffle), "netease")

    def _search_live(self, keyword):
        rows = self.client.search_songs(keyword)
        tracks = [_live_track(i, row) for i, row in enumerate(rows)]
        return _Index(tracks, self._names)

    def _forget_search(self, keyword):
        with self._lock:
            self._pending.pop(keyword, None)

    def resolve(self, query, shuffle=random.shuffle):
        """Explicit searches only. Inventory, shuffle and diagnostics use offline find()."""
        found = self.find(query, shuffle)
        if not self.live_search or found.kind != "none" or found.notice or not _key(query):
            return found
        keyword = query.strip()
        if len(keyword) > 100 or not keyword.isprintable() or re.search(r"://|[/\\]|@", keyword):
            return Found("none", notice="请只提供歌名和歌手。")

        # Share simultaneous identical searches, never cache past keywords or queue unbounded work.
        with self._lock:
            pending = self._pending.get(keyword)
            if pending is None:
                if len(self._pending) >= 4:
                    return Found("unavailable", source=LIVE_SOURCE, notice="网易云实时搜索繁忙，请稍后再试。")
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
            return Found("unavailable", source=LIVE_SOURCE, notice="网易云实时搜索未获授权，请检查 Songloft 和插件授权。")
        except (requests.RequestException, ValueError, TimeoutError):
            return Found("unavailable", source=LIVE_SOURCE, notice="网易云实时搜索暂时不可用，请稍后再试。")
        return _metadata(index.lookup(_key(keyword), shuffle), LIVE_SOURCE)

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
