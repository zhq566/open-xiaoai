"""No account, platform traffic, music files or real equipment needed."""
import asyncio
import json
import os
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from xiaozhi.services.music import MusicService, start_music
from xiaozhi.services.music.player import MusicSettings
from xiaozhi.services.music.server import MusicHTTPServer
from xiaozhi.services.music.songloft import NETEASE, SongloftLibrary


def song(sid, title, artist="林雪", plugin=""):
    return {"id": sid, "title": title, "artist": artist, "type": "remote" if plugin else "local",
            "plugin_entry_path": plugin, "duration": 65, "format": "mp3", "url": "https://unused.invalid"}


class FakeSongloft(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data, mime="application/json", **headers):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_POST(self):
        self.server.calls.append((self.command, self.path))
        if self.path != "/sub/api/v1/jsplugin/daily-recommendation/netease/search":
            return self.reply(404, b"")
        if self.headers.get("Authorization") != "Bearer test-only":
            return self.reply(401, b"denied")
        self.server.queries.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        if self.server.redirect:
            return self.reply(302, b"", Location="/must-not-follow")
        self.reply(self.server.search_status, json.dumps(self.server.results).encode())

    def do_GET(self):
        url = urlsplit(self.path)
        self.server.calls.append((self.command, self.path))
        if url.path == "/sub/api/v1/health":
            return self.reply(200, b'{"status":"ok"}')
        if url.path == "/sub/api/v1/version":
            return self.reply(200, b'{"version":"2.13.17"}')
        if self.headers.get("Authorization") != "Bearer test-only":
            return self.reply(401, b"denied")
        if url.path == "/sub/api/v1/playlists":
            return self.reply(200, b'{"total":1,"playlists":[{"name":"private-list"}]}')
        if url.path == "/sub/api/v1/songs":
            query = parse_qs(url.query, keep_blank_values=True)
            cursor = query["after"][0]
            if cursor and self.server.fail_page:
                return self.reply(503, b"upstream secrets must not be logged")
            data = {"songs": self.server.songs[2:] if cursor else self.server.songs[:2],
                    "has_more": not cursor, "next_cursor": "2026-12-01T10:10:00Z,123"}
            return self.reply(200, json.dumps(data).encode())
        if url.path == "/sub/api/v1/songs/1":
            return self.reply(200, json.dumps(self.server.songs[0]).encode())
        if url.path != "/sub/api/v1/songs/1/play":
            return self.reply(404, b"")
        if self.server.redirect:
            return self.reply(302, b"", Location="/must-not-follow")
        if self.headers.get("Range") == "bytes=2-5":
            return self.reply(206, b"2345", "audio/mpeg", **{"Content-Range": "bytes 2-5/10"})
        if self.headers.get("Range"):
            return self.reply(416, b"", **{"Content-Range": "bytes */10"})
        return self.reply(200, b"0123456789", "audio/mpeg")

    do_HEAD = do_GET


def background(server):
    threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


class SongloftTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, SONGLOFT_TOKEN="test-only")
        env.start()
        self.addCleanup(env.stop)
        self.host = ThreadingHTTPServer(("127.0.0.1", 0), FakeSongloft)
        self.host.calls = []
        self.host.fail_page = self.host.redirect = False
        self.host.queries = []
        self.host.search_status = 200
        self.host.results = {"songs": [
            {"title": "女孩", "artist": "另一个人"},
            {"title": "帕莎女孩", "artist": "好烦", "album": "多云", "url": "private-url", "sourceId": 1},
        ]}
        self.host.songs = [song(1, "晴空"), song(2, "晴空", plugin=NETEASE),
                           song(3, "远方", plugin=NETEASE), song(4, "晴空 (Live)", plugin="dav"),
                           song(5, "未知来源", plugin="other"), song(6, "星河"), song(7, "星河", "云山")]
        root = background(self.host)
        self.addCleanup(self.host.server_close)
        self.addCleanup(self.host.shutdown)
        self.settings = MusicSettings(enabled=True, backend="songloft", songloft_url=root + "/sub/",
                                      library="missing-dir", songloft_dav_plugin="dav",
                                      songloft_netease_metadata=True)
        self.scripts = []

    async def shell(self, script, timeout):
        if "kill -0" in script:
            await asyncio.Event().wait()
        self.scripts.append(script)
        return SimpleNamespace(stdout="pid=20", stderr="", exit_code=0)

    async def asyncSetUp(self):
        self.service = MusicService(self.settings, asyncio.get_running_loop(), self.shell)
        self.lib = self.service.library
        self.bridge = MusicHTTPServer(("127.0.0.1", 0), self.service)
        self.settings.base_url = background(self.bridge)
        self.addCleanup(self.bridge.server_close)
        self.addCleanup(self.bridge.shutdown)
        await asyncio.to_thread(self.lib.scan)

    async def asyncTearDown(self):
        for task in list(self.service.player._tasks):
            task.cancel()

    def test_read_only_smoke(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from tests.songloft_smoke import check

        output = StringIO()
        with redirect_stdout(output):
            check(self.settings)
        report = output.getvalue()
        self.assertIn("PASS cursor advances", report)
        self.assertIn("PASS synced metadata lookup", report)
        for private in ("test-only", "private-list", "林雪", "晴空", "http://"):
            self.assertNotIn(private, report)
        for method, path in self.host.calls:
            self.assertEqual(method, "GET")
            self.assertFalse(path.endswith("/play"))

    def test_catalogue_and_source_priority(self):
        self.assertEqual(len(self.host.calls), 2)
        self.assertEqual(self.service.status()["netease_metadata_tracks"], 2)
        self.assertEqual(self.service.search("林雪的晴空")["source"], "local")
        self.assertEqual(self.service.search("林雪的晴空现场版")["source"], "dav")
        self.assertEqual(self.service.search("林雪的星河")["kind"], "track")
        self.assertEqual(self.service.search("星河")["kind"], "ambiguous")
        self.assertEqual(self.service.search("未知来源")["kind"], "none")
        self.assertEqual(self.service.search("林雪的缺歌")["kind"], "none")
        self.assertEqual(self.service.search("林雪的远方")["source"], "netease")
        self.assertNotIn("2", self.lib.by_id)
        self.assertEqual(len(self.host.calls), 2, "lookup must not call the server")

    def test_remote_opt_in_and_directory_independent_startup(self):
        config = dict(enabled=True, backend="songloft", library="missing-dir", songloft_url=self.settings.songloft_url)
        with patch.object(MusicService, "start"), patch("xiaozhi.services.music.set_music"):
            service = start_music(config, None, None, None, None)
            self.assertIsNotNone(service)
            service.rescan()
            self.assertIn("type=local&", self.host.calls[-1][1])
            self.assertEqual(service.library.online_count, 0)
            self.assertNotIn("4", service.library.by_id)
            with patch.dict(os.environ, SONGLOFT_TOKEN=""):
                self.assertIsNone(start_music(config, None, None, None, None))
        self.settings.songloft_dav_plugin = NETEASE
        with self.assertRaises(ValueError):
            SongloftLibrary(self.settings)

    def test_failed_sync_preserves_last_snapshot(self):
        self.host.fail_page = True
        self.host.songs[0] = song(8, "未完成")
        self.assertNotIn("secrets", self.service.rescan()["error"])
        self.assertTrue(self.service.status()["stale"])
        self.assertEqual(self.lib.find("晴空").tracks[0].id, "1")
        self.assertEqual(self.lib.find("远方").kind, "none")
        self.assertNotIn("8", self.lib.by_id)

    async def test_metadata_and_ambiguity_do_not_play(self):
        for text, kind in (("林雪的远方", "metadata"), ("星河", "ambiguous")):
            spoken = await self.service.player.command("播放" + text)
            tool = await asyncio.to_thread(self.service.play_query, text)
            self.assertEqual(spoken, tool)
            self.assertEqual(spoken["kind"], kind)
            self.assertFalse(spoken["playable"])
        await self.service.player.command("播放林雪的没有这首")
        self.assertEqual(self.scripts, [])
        self.assertFalse(self.service.player.queue)

    def enable_live(self, synced=2):
        self.settings.songloft_netease_metadata = False  # live search must still include synced songs
        self.settings.songloft_netease_live_search = True
        self.service = MusicService(self.settings, asyncio.get_running_loop(), self.shell)
        self.bridge.service = self.service
        self.lib = self.service.library
        self.addCleanup(self.lib._search_pool.shutdown)
        self.assertIn("尚未同步", self.service.search("帕莎女孩")["notice"])
        self.lib.scan()
        self.assertTrue(self.service.status()["netease_live_search"])
        self.assertEqual(self.lib.online_count, synced)
        self.assertFalse(self.host.queries)

    async def test_three_tiers_and_live_metadata_only(self):
        self.enable_live()
        for query, source in (("晴空", "local"), ("晴空现场版", "dav"), ("林雪的远方", "netease")):
            self.assertEqual(self.service.search(query)["source"], source)
        self.assertEqual(self.lib.find("帕莎女孩").kind, "none")
        self.assertFalse(self.host.queries)
        result = (await self.fetch(self.settings.base_url + "/music/search?q=帕莎女孩")).json()
        self.assertEqual(self.host.queries, [{"keyword": "帕莎女孩", "kind": "song"}])
        self.assertEqual(result["tracks"], [{"title": "帕莎女孩", "artist": "好烦", "album": "多云"}])
        self.assertEqual((result["kind"], result["source"], result["playable"]), ("metadata", "netease_live", False))
        self.assertNotIn("private-url", str(result))
        spoken = await self.service.player.command("请播放帕莎女孩")
        tool = await asyncio.to_thread(self.service.play_query, "帕莎女孩")
        self.assertEqual(spoken, tool)
        self.assertIn("帕莎女孩", spoken["say"])
        self.assertFalse(spoken["playable"])
        self.assertTrue(all(q == self.host.queries[0] for q in self.host.queries))
        track = self.lib.resolve("帕莎女孩").tracks[0]
        self.assertNotIn(track.id, self.lib.by_id)
        self.assertNotIn(track, self.lib.find("").tracks)
        with self.assertRaises(ValueError):
            self.lib.open_media(track, False, None)
        self.assertFalse(self.service.player.queue)
        self.assertFalse(self.scripts)
        self.assertFalse(any(path.endswith("/play") for _, path in self.host.calls))

    async def test_live_search_requires_confirmed_miss_and_music_intent(self):
        self.host.songs.extend([song(8, "远方", "另一位", NETEASE), dict(song(9, "不支持"), format="ogg")])
        self.enable_live(synced=3)
        for query, kind in (("", "all"), ("林雪", "artist"), ("不支持", "unsupported"),
                            ("星河", "ambiguous"), ("远方", "ambiguous")):
            self.assertEqual(self.service.search(query)["kind"], kind)
        for text in ("换个灯光", "放假了吗", "来点甜品", "播放新闻", "曲库有多少首歌", "有没有帕莎女孩这首歌"):
            await self.service.player.command(text)
        for query in ("https://example.invalid/test", "D:\\private\\song", "a@b.example", "长" * 101):
            self.assertIn("notice", self.service.search(query))
        self.host.fail_page = True
        self.service.rescan()
        self.assertIn("同步失败", self.service.search("帕莎女孩")["notice"])
        self.assertFalse(self.host.queries)
        self.assertFalse(self.scripts)

    async def test_live_ranking_versions_participants_and_empty_results(self):
        self.enable_live()
        self.host.results = {"songs": [{"title": "帕莎女孩 (Live)", "artist": "好烦"}]}
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "none")
        self.assertEqual(self.service.search("好烦的帕莎女孩现场版")["source"], "netease_live")
        self.host.results = {"songs": [{"title": "帕莎女孩", "artists": [{"name": "好烦"}, {"name": "小青"}]},
                                       {"title": "帕莎女孩", "artist": "小红"}]}
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "ambiguous")
        self.assertEqual(self.service.search("小青的帕沙女孩")["score"], 0.97)
        self.assertEqual(self.service.search("林雪的帕莎女孩")["kind"], "none")
        self.host.results = {"songs": []}
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "none")

    async def test_live_failures_are_not_misses(self):
        self.enable_live()
        self.host.results = {"error": "private-upstream-details"}
        for status in (401, 403, 503, 200):
            self.host.search_status = status
            reply = await self.service.player.command("播放帕莎女孩")
            self.assertTrue(reply["handled"])
            self.assertFalse(reply["playable"])
            self.assertEqual(reply["kind"], "unavailable")
            self.assertNotIn("private", str(reply))
            if status in (401, 403):
                self.assertIn("授权", reply["say"])
        self.host.results = {"songs": [None]}
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "unavailable")
        self.host.redirect = True
        self.assertEqual(self.service.search("帕莎女孩")["kind"], "unavailable")
        self.assertFalse(any("must-not-follow" in path for _, path in self.host.calls))
        with patch.object(self.lib.client, "search_songs", side_effect=requests.Timeout("private")):
            result = self.service.search("测试超时")
            self.assertEqual(result["kind"], "unavailable")
            self.assertNotIn("private", str(result))
        self.assertFalse(self.scripts)

    async def test_simultaneous_voice_and_tool_share_one_search_without_blocking_loop(self):
        self.enable_live()
        started, release, joined = threading.Event(), threading.Event(), threading.Event()
        original = self.lib.client.search_songs

        def delayed(keyword):
            started.set()
            if not release.wait(3):
                raise requests.Timeout()
            return original(keyword)

        with patch.object(self.lib.client, "search_songs", side_effect=delayed):
            voice = asyncio.create_task(self.service.player.command("我想听帕莎女孩"))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                pending = self.lib._pending["帕莎女孩"]
                wait = pending.result

                def signal_wait(*args, **kwargs):
                    joined.set()
                    return wait(*args, **kwargs)

                with patch.object(pending, "result", side_effect=signal_wait):
                    tool = asyncio.create_task(asyncio.to_thread(self.service.search, "帕莎女孩"))
                    self.assertTrue(await asyncio.to_thread(joined.wait, 1))
                    self.assertEqual(self.service.search("晴空")["source"], "local")
            finally:
                release.set()
            self.assertEqual((await voice)["source"], "netease_live")
            self.assertEqual((await tool)["source"], "netease_live")
        self.assertEqual(len(self.host.queries), 1)

    async def start(self):
        await self.service.player.command("播放林雪的晴空")
        script = self.scripts[-1]
        self.assertNotIn("test-only", script)
        return re.search(r"http://[^\s']+", script).group()

    async def fetch(self, url, method="GET", **headers):
        def request():
            with requests.Session() as session:
                session.trust_env = False
                return session.request(method, url, headers=headers, timeout=3)
        return await asyncio.to_thread(request)

    async def test_ticket_head_range_and_cancellation(self):
        url = await self.start()
        self.assertEqual((await self.fetch(url.split("?")[0])).status_code, 404)
        self.assertEqual((await self.fetch(url.replace("1.mp3", "3.mp3"))).status_code, 404)
        self.assertEqual((await self.fetch(url, "HEAD")).headers["Content-Length"], "10")
        self.assertEqual((await self.fetch(url)).content, b"0123456789")
        part = await self.fetch(url, Range="bytes=2-5")
        self.assertEqual((part.status_code, part.content), (206, b"2345"))
        self.assertEqual(part.headers["Content-Range"], "bytes 2-5/10")
        self.assertEqual((await self.fetch(url, Range="bytes=10-")).status_code, 416)
        await self.service.player.stop()
        self.assertEqual((await self.fetch(url)).status_code, 404)

    async def test_expired_ticket_is_not_forwarded(self):
        url = await self.start()
        self.service.player.clock = lambda: 10**15
        self.assertEqual((await self.fetch(url)).status_code, 404)
        self.assertEqual(len(self.host.calls), 2)

    def test_unsupported_home_recording_is_not_a_miss(self):
        self.host.songs[0]["format"] = "wma"
        self.lib.scan()
        found = self.service.search("晴空")
        self.assertEqual(found["kind"], "unsupported")
        self.assertFalse(found["playable"])
        self.assertNotIn("1", self.lib.by_id)

    async def test_redirect_and_changed_source_fail_closed(self):
        url = await self.start()
        self.host.redirect = True
        self.assertEqual((await self.fetch(url)).status_code, 502)
        self.assertFalse(any("must-not-follow" in path for _, path in self.host.calls))
        self.host.redirect = False
        self.host.songs[0] = song(1, "晴空", plugin=NETEASE)
        self.assertEqual((await self.fetch(url)).status_code, 502)
        self.assertFalse(self.host.calls[-1][1].endswith("/play"))
