"""Read-only process metrics and allowlisted, transcript-free diagnostics."""
import re
import threading
import time
from urllib.parse import quote

import psutil
import requests

import manage as m
from .options import request, values, Problem


class Monitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.samples = {}
        self.last_peer = None
        self.since = None
        self.song_check = (0, False)

    def snapshot(self):
        with self.lock:
            cfg = m.settings()
            now = time.time()
            rows = []
            peer, music, clients = None, {}, 0
            samples = {}
            for name in m.PORTS:
                row = dict(name=name, ports=m.required_ports(name, cfg), state='stopped', cpu=0, mb=0, seconds=0)
                rows.append(row)
                try:
                    proc = m.process(name)
                    if not proc:
                        continue
                    row.update(state='unhealthy', seconds=max(0, int(now - proc.create_time())))
                    for p in [proc, *proc.children(recursive=True)]:
                        try:
                            identity = (p.pid, p.create_time())
                            samples[identity] = child = self.samples.get(identity, p)
                            row['cpu'] += child.cpu_percent() / (psutil.cpu_count() or 1)
                            row['mb'] += child.memory_info().rss / 1048576
                            if name == 'bridge':
                                for c in child.net_connections('tcp'):
                                    if c.laddr.port == 4399 and c.status == 'ESTABLISHED' and c.raddr:
                                        peer = (identity, c.raddr)
                        except psutil.NoSuchProcess:
                            continue
                    row['cpu'], row['mb'] = round(row['cpu'], 1), round(row['mb'])
                    if not m.owns_ports(proc, name, cfg):
                        continue
                    if name == 'bridge' and cfg['songloft']:
                        status = request(m.MUSIC + '/music/status', timeout=1)
                        music = {k: status.get(k) for k in ('library_tracks', 'library_ready', 'stale',
                                 'netease_metadata_tracks', 'netease_live_search', 'playing', 'queue_length')}
                        if not music['library_ready'] or music['stale']:
                            continue
                    elif name != 'bridge':
                        data = request(f'http://127.0.0.1:{m.PORTS[name][0]}/health', timeout=1)
                        if name == 'gateway':
                            clients = data.get('devices', 0)
                    row['state'] = 'ready'
                except (psutil.Error, OSError, ValueError, Problem, RuntimeError):
                    row['state'] = 'unhealthy'
            self.samples = samples
            if peer != self.last_peer:
                self.last_peer, self.since = peer, now if peer else None
            url = values()[0]
            if now >= self.song_check[0] or getattr(self, 'url', None) != url:
                self.url = url
                try:
                    ok = bool(url and isinstance(request(url + '/api/v1/version', timeout=2), dict))
                except (requests.RequestException, Problem, ValueError):
                    ok = False
                self.song_check = (now + 20, ok)
            return dict(rows=rows, song=self.song_check[1], url=url, music=music, clients=clients,
                        peer=peer[1].ip if peer else None, connected=int(now - self.since) if peer else 0)


# Never expose arbitrary raw log lines (voice, URLs, device IDs, paths and auth headers).
EVENTS = [
    ('traceback|exception|error|错误|失败', '错误 · 请在本机检查服务日志'),
    ('warn|警告|超时', '警告 · 服务报告异常或超时'),
    ('disconnected|已断开', '连接断开'), ('connected|已连接|connection open', '连接建立'),
    ('曲库共|music_scan', '曲库扫描完成'), ('音乐服务已启动', '音乐服务启动'),
    ('registered .*tool', '工具注册完成'), ('sensevoice|asr model', '识别模型事件'),
    ('ready|started|listening|已启动|running on', '服务启动或就绪'),
    ('shutdown|stopped|stopping', '服务停止'), ('/health', '健康检查'),
]


def diagnostics(name):
    path = m.RUN / f'{name}.log'
    if not path.is_file():
        return []
    with path.open('rb') as stream:
        stream.seek(max(0, path.stat().st_size - 65536))
        lines = stream.read(65536).decode('utf8', 'ignore').splitlines()
    result = []
    for line in lines:
        event = next((text for pattern, text in EVENTS if re.search(pattern, line, re.I)), None)
        if event:
            stamp = re.search(r'\b\d\d:\d\d:\d\d\b', line[:32])
            result.append((stamp.group() if stamp else '--:--:--') + '  ' + event)
    return result[-60:]


def search(query):
    cfg = m.settings()
    proc = m.process('bridge')
    if not cfg['songloft'] or not proc or not m.owns_ports(proc, 'bridge', cfg):
        raise Problem('请先启动音乐桥接。')
    data = request(m.MUSIC + '/music/search?q=' + quote(query, safe=''), timeout=12)
    result = {k: data.get(k) for k in ('kind', 'count', 'source', 'notice', 'title', 'artist')}
    result['tracks'] = [{k: track.get(k) for k in ('title', 'artist', 'album', 'source')}
                        for track in data.get('tracks', [])[:10]]
    return result
