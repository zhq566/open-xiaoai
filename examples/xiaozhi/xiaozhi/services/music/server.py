"""HTTP for the music: the speaker fetches songs here, and the xiaozhi
provider and Hermes' music tool send requests here.

    GET  /music/track/<id>.<ext>[?start=<s>]  the file (Range supported);
                                              start: an MP3 from that second
    GET  /music/status                        what is playing
    GET  /music/search?q=<text>               what a request would play
    GET  /music/artists                       singers and their song counts
    POST /music/command {"text"}              a spoken request -> {"handled", "say", "end"}
    POST /music/play    {"query"}             play what the query finds
    POST /music/control {"action"}            stop, next, prev, resume
    POST /music/rescan                        read the folder again
"""

import json
import os
import re
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

CHUNK = 64 * 1024
CONTENT_TYPES = {"mp3": "audio/mpeg", "flac": "audio/flac", "wav": "audio/wav", "m4a": "audio/mp4",
                 "ogg": "audio/ogg", "aac": "audio/aac"}
RANGE = re.compile(r"bytes=(\d*)-(\d*)$")


def track_span(track, size, start_s):
    """Bytes [begin, end) to send for `track` played from `start_s` seconds.

    MP3 frames stand alone, so a song resumes by sending the frames from
    about that point on (the player finds the next frame header)."""
    if (start_s > 0 and track.ext == "mp3" and track.duration and track.audio_start is not None
            and track.audio_end):
        span = track.audio_end - track.audio_start
        return track.audio_start + int(span * min(start_s / track.duration, 0.99)), track.audio_end
    return 0, size


def byte_range(header, length):
    """(first, last) byte of a Range header within `length`, None for all, False if unsatisfiable."""
    match = RANGE.match((header or "").strip())
    if not match or length <= 0:
        return None
    first, last = match.groups()
    if not first:
        if not last:
            return None
        first, last = max(0, length - int(last)), length - 1
    else:
        first, last = int(first), min(int(last), length - 1) if last else length - 1
    if first >= length or first > last:
        return False
    return first, last


class MusicHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service):
        self.service = service
        super().__init__(address, MusicRequestHandler)


class MusicRequestHandler(BaseHTTPRequestHandler):
    server_version = "XiaoqiMusic/1.0"

    def log_message(self, fmt, *args):
        pass  # the speaker fetches often; requests are logged by the player

    @property
    def service(self):
        return self.server.service

    def do_HEAD(self):
        self._route(head=True)

    def do_GET(self):
        self._route(head=False)

    def _route(self, head):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path.startswith("/music/track/"):
            return self._track(unquote(url.path.rsplit("/", 1)[-1]), query, head)
        if url.path == "/music/status":
            return self._json(self.service.status(), head=head)
        if url.path == "/music/search":
            panel = not head and self._local_panel() and query.get('panel') == ['1']
            return self._json(self.service.search(query.get("q", [""])[0], panel=panel), head=head)
        if url.path == "/music/artists":
            return self._json(self.service.artists(), head=head)
        self.send_error(404)

    def _local_panel(self):
        return (self.client_address[0] == '127.0.0.1' and 'Origin' not in self.headers
                and self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}')

    def do_POST(self):
        path = urlsplit(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        except ValueError:
            return self._json({"error": "bad json"}, 400)
        try:
            if path == "/music/command":
                # Only the local voice gateway may use contextual, model-assisted requests.
                session = body.get('voice_session') if self.client_address[0] == '127.0.0.1' else None
                if not isinstance(session, str) or len(session) > 80:
                    session = ''
                result = self.service.command(str(body.get('text') or ''), session)
            elif path == '/music/simulate':
                if not self._local_panel() or self.headers.get_content_type() != 'application/json':
                    return self._json({'error': 'local panel only'}, 403)
                text = body.get('text') if isinstance(body, dict) else None
                if not isinstance(text, str) or not 1 <= len(text) <= 100 or not text.isprintable():
                    return self._json({'error': 'invalid text'}, 400)
                result = self.service.simulate(text)
            elif path == '/music/cast':
                if not self._local_panel() or self.headers.get_content_type() != 'application/json':
                    return self._json({'error': 'local panel only'}, 403)
                if not isinstance(body, dict) or set(body) != {'ticket'}:
                    return self._json({'error': 'invalid selection'}, 400)
                result = self.service.cast_preview(body['ticket'])
            elif path == "/music/play":
                result = self.service.play_query(body.get("query") if isinstance(body, dict) else None)
            elif path == "/music/control":
                action = str(body.get("action") or "")
                if action == 'stop_speaker' and (not self._local_panel() or self.headers.get_content_type() != 'application/json'):
                    return self._json({'error': 'local panel only'}, 403)
                result = self.service.control(action)
            elif path == "/music/rescan":
                result = self.service.rescan()
            else:
                return self.send_error(404)
        except Exception as error:
            print(f"❌ 音乐请求出错: {path}")
            traceback.print_exc()
            return self._json({"error": f"{type(error).__name__}: {error}"}, 500)
        self._json(result)

    def _json(self, data, status=200, head=False):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if not head:
            self.wfile.write(payload)

    def _track(self, name, query, head):
        if self.service.settings.backend == "songloft":
            return self._songloft(name, query.get("ticket", [""])[0], head)
        track = self.service.library.by_id.get(name.split(".", 1)[0])
        if not track:
            return self.send_error(404)
        path = self.service.library.path_of(track)
        try:
            size = os.path.getsize(path)
            start_s = float(query.get("start", ["0"])[0] or 0)
        except (OSError, ValueError):
            return self.send_error(404)
        begin, end = track_span(track, size, start_s)
        length = end - begin
        wanted = byte_range(self.headers.get("Range"), length)
        if wanted is False:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{length}")
            self.end_headers()
            return
        first, last = wanted or (0, length - 1)
        self.send_response(206 if wanted else 200)
        self.send_header("Content-Type", CONTENT_TYPES.get(track.ext, "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(last - first + 1))
        if wanted:
            self.send_header("Content-Range", f"bytes {first}-{last}/{length}")
        self.end_headers()
        if head:
            return
        try:
            with open(path, "rb") as f:
                f.seek(begin + first)
                remaining = last - first + 1
                while remaining > 0:
                    chunk = f.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass  # the player stopped or skipped

    def _songloft(self, name, ticket, head):
        import requests

        player = self.service.player
        library = self.service.library
        lease = player.stream_ticket
        if not lease or ticket != lease[0] or player.clock() >= lease[2]:
            return self.send_error(404)
        track = lease[1]
        if name != f"{track.id}.{track.ext}" or library.by_id.get(track.id) != track:
            return self.send_error(404)
        requested = self.headers.get("Range")
        if requested and (not RANGE.fullmatch(requested) or requested == "bytes=-" or len(requested) > 60):
            return self.send_error(416)
        sent = False
        try:
            with library.open_media(track, head, requested) as response:
                if player.stream_ticket is not lease:
                    return self.send_error(404)
                status = response.status_code
                span = response.headers.get("Content-Range", "")
                if status == 416:
                    self.send_response(416)
                    if re.fullmatch(r"bytes \*/[0-9]+", span):
                        self.send_header("Content-Range", span)
                    self.end_headers()
                    return
                mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if (status not in (200, 206) or not (mime.startswith("audio/") or mime == "application/octet-stream")
                        or response.headers.get("Content-Encoding", "identity") != "identity"):
                    return self.send_error(502)
                length = response.headers.get("Content-Length")
                if length is not None and not re.fullmatch(r"[0-9]{1,20}", length):
                    return self.send_error(502)
                if status == 206:
                    match = re.fullmatch(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20})", span)
                    if not match or not requested:
                        return self.send_error(502)
                    first, last, size = map(int, match.groups())
                    if (byte_range(requested, size) != (first, last)
                            or length is not None and int(length) != last - first + 1):
                        return self.send_error(502)
                    length = str(last - first + 1)
                self.send_response(status)
                self.send_header("Content-Type", CONTENT_TYPES.get(track.ext, "application/octet-stream"))
                self.send_header("Cache-Control", "no-store")
                if length is not None:
                    self.send_header("Content-Length", length)
                if status == 206 or response.headers.get("Accept-Ranges") == "bytes":
                    self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header("Content-Range", span)
                self.end_headers()
                sent = True
                if not head:
                    for chunk in response.iter_content(CHUNK):
                        if player.stream_ticket is not lease:
                            break
                        self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (requests.RequestException, ValueError, TimeoutError):
            if not sent:
                self.send_error(502)
            self.close_connection = True


def serve(service, port):
    server = MusicHTTPServer((os.getenv("OPEN_XIAOAI_BIND_HOST", "0.0.0.0"), port), service)
    threading.Thread(target=server.serve_forever, name="music-http", daemon=True).start()
    return server
