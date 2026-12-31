"""Read-only process metrics and allowlisted, transcript-free diagnostics."""
import re
import threading
import time
from urllib.parse import quote

import psutil
import requests

import manage as m
import songloft_host as local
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
            link = {}
            required = m.services(cfg)
            for name in m.PORTS:
                row = dict(name=name, ports=m.required_ports(name, cfg), state='stopped', cpu=0, mb=0, seconds=0)
                row['required'] = name in required
                rows.append(row)
                try:
                    proc = m.process(name)
                    if not proc:
                        if not row['required']:
                            row['state'] = 'unused'
                        continue
                    if name == 'bridge':
                        link = m.voice_link(proc)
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
                                 'netease_metadata_tracks', 'netease_live_search', 'netease_speaker_cast',
                                 'library_total', 'last_scan_at', 'next_scan_at', 'scanning', 'playing', 'queue_length')}
                        filtered = status.get('library_filtered')
                        if isinstance(filtered, dict):
                            music['library_filtered'] = {k: filtered[k] for k in (
                                'video', 'source', 'invalid', 'duplicate', 'missing_format', 'unsupported_format')
                                if type(filtered.get(k)) is int and filtered[k] > 0}
                        if not music['library_ready'] or music['stale']:
                            continue
                    elif name != 'bridge':
                        data = request(f'http://127.0.0.1:{m.PORTS[name][0]}/health', timeout=1)
                        if name == 'gateway':
                            clients = data.get('devices', 0)
                    row['state'] = 'ready'
                except (psutil.Error, OSError, ValueError, Problem, RuntimeError):
                    row['state'] = 'unhealthy'
            if peer != self.last_peer:
                self.last_peer, self.since = peer, now if peer else None
            url, _, model_key = values(cfg)
            missing = 'hermes' in required and not model_key and not m.model_endpoint(cfg)[1]
            metrics = None
            linked = local.enabled(cfg)
            if linked:
                try:
                    proc, listening = local.inspect(local.trusted_script(cfg), local.local_port(url))
                    if listening:
                        identity = (proc.pid, proc.create_time())
                        samples[identity] = sample = self.samples.get(identity, proc)
                        metrics = dict(cpu=round(sample.cpu_percent() / (psutil.cpu_count() or 1), 1),
                                       mb=round(sample.memory_info().rss / 1048576),
                                       seconds=max(0, int(now - identity[1])))
                except (local.StartupError, psutil.Error, OSError, ValueError):
                    pass
                self.song_check = (0, bool(metrics and local.version_ready(url)))
            elif now >= self.song_check[0] or getattr(self, 'url', None) != url:
                self.url = url
                try:
                    ok = bool(url and isinstance(request(url + '/api/v1/version', timeout=2), dict))
                except (requests.RequestException, Problem, ValueError):
                    ok = False
                self.song_check = (now + 20, ok)
            self.samples = samples
            return dict(rows=rows, voice_mode=cfg.get('voice_mode', 'local'), running_mode=link.get('mode'),
                        voice_connected=link.get('connected'), song=self.song_check[1], song_process=metrics, song_linked=linked,
                        song_recover=linked and cfg.get('songloft_recover') is True,
                        url=url, music=music, clients=clients, model_missing=missing,
                        peer=peer[1].ip if peer else None, connected=int(now - self.since) if peer else 0)


# Never expose arbitrary raw log lines (voice, URLs, device IDs, paths and auth headers).
EVENTS = [
    ('sensevoice asr ready', 'SenseVoice 识别模型已就绪（不是唤醒事件）'),
    ('ASR empty device=', '语音识别 · 没有识别到文字'),
    ('ASR device=', '语音识别 · 已得到文字'),
    ('turn done .*aborted=True', '对话被中断'), ('turn done .*aborted=False', '对话处理完成'),
    ('触发唤醒:', '命中唤醒词'), ('唤醒处理失败', '唤醒处理失败'),
    ('唤醒提示音调用成功', '唤醒提示音 · 音箱命令返回成功'), ('唤醒提示音调用失败', '唤醒提示音 · 音箱命令失败'),
    ('等待用户说话', '正在等待说话'), ('没有识别到用户说的内容', '没有识别到内容，提示重说'),
    ('我说：', '已收到识别文字'), ('小智：', '已收到回复文字'),
    ('原生小爱 TTS 会话已开始', '回答播报 · 开始合成'), ('原生小爱 TTS 已生成', '回答播报 · 已生成音频'),
    ('原生小爱 TTS 播放完成', '回答播报 · 报告播放完成'), ('原生小爱 TTS 合成失败', '回答播报 · 合成失败'),
    ('原生小爱 TTS 播放失败', '回答播报 · 播放失败'), ('原生小爱 TTS 拒绝朗读', '回答播报 · 拒绝朗读'),
    ('原生小爱 TTS 已中断', '回答播报 · 已中断'), ('已退出唤醒', '已退出唤醒'),
    ('traceback|exception|error|错误|失败', '错误 · 请在本机检查服务日志'),
    ('warn|警告|超时', '警告 · 服务报告异常或超时'),
    ('disconnected|已断开', '连接断开'), ('connected|已连接|connection open', '连接建立'),
    ('曲库共|music_scan', '曲库扫描完成'), ('音乐服务已启动', '音乐服务启动'),
    ('registered .*tool', '工具注册完成'), ('sensevoice|asr model', '识别模型事件'),
    ('ready|started|listening|已启动|running on', '服务启动或就绪'),
    ('shutdown|stopped|stopping', '服务停止'), ('/health', '健康检查'),
]


def diagnostics(name):
    from .diagnostics import CLOCK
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
            clock = CLOCK.match(line)
            result.append((clock[1] if clock else '[原日志无时间]') + '  ' + event)
    return result[-60:]


def rescan_music():
    cfg = m.settings()
    proc = m.process('bridge')
    if not cfg['songloft'] or not proc or not m.owns_ports(proc, 'bridge', cfg):
        raise Problem('请先启动音乐桥接。')
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(m.MUSIC + '/music/rescan', json={}, timeout=(1, 60), allow_redirects=False)
            data = response.json() if response.status_code == 200 else None
    except (requests.RequestException, ValueError):
        raise Problem('未确认同步结果，请查看上次成功时间。') from None
    if isinstance(data, dict):
        if data.get('busy') is True:
            raise Problem('曲库正在同步，请稍候。')
        if not data.get('error') and type(data.get('tracks')) is int and data['tracks'] >= 0:
            return {'tracks': data['tracks']}
    raise Problem('曲库同步失败，请检查 Songloft 服务和凭据。')


def stop_music():
    proc = m.process('bridge')
    cfg = m.settings()
    if not cfg['songloft'] or not proc or not m.owns_ports(proc, 'bridge', cfg):
        raise Problem('请先启动音乐桥接。')
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(m.MUSIC + '/music/control', json={'action': 'stop_speaker'},
                                    timeout=(1, 8), allow_redirects=False)
        data = response.json() if response.status_code == 200 else None
    except (requests.RequestException, ValueError):
        data = None
    messages = {
        'home_stopped': '家庭播放器已停止。若仍有声音，请检查 Songloft 中的投放。',
        'cast_stopped': '音箱已确认投放停止。',
        'cast_paused': '音箱已暂停投放，不会在会话结束后自动恢复。结束整个歌单请用 Songloft。',
    }
    if isinstance(data, dict) and data.get('handled') is True:
        message = messages.get(str(data.get('outcome')))
        if message:
            return {'message': message}
    raise Problem('停止播放未得到确认，请检查音箱连接和 Songloft 播放状态。')


def describe_song(data):
    from .diagnostics import METHODS, music_stages
    sources = {'local': '家庭本地', 'dav': '自有 WebDAV', 'netease': '已同步歌单', 'netease_live': '网易云实时搜索'}
    result = {k: data[k][:200] for k in ('text', 'query', 'corrected', 'artist', 'title', 'result')
              if isinstance(data.get(k), str)}
    return dict(**result, correction=METHODS.get(data.get('correction'), ''),
                method=METHODS.get(data.get('method'), ''), source=sources.get(data.get('source'), ''),
                stages=music_stages(data.get('stages')))


def simulate(text):
    from song_history import safe
    if not text or not safe(text):
        raise Problem('请输入简短点歌指令，不要包含敏感信息或链接。')
    cfg = m.settings()
    proc = m.process('bridge')
    if not cfg['songloft'] or not proc or not m.owns_ports(proc, 'bridge', cfg):
        raise Problem('请先启动音乐桥接。')
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(m.MUSIC + '/music/simulate', json={'text': text},
                                timeout=(1, 17), allow_redirects=False)
    if response.status_code != 200:
        raise Problem('模拟检索失败，请检查桥接版本并重启桥接。')
    return describe_song(dict(response.json(), text=text))


def cast_music(ticket):
    cfg = m.settings()
    proc = m.process('bridge')
    if (not cfg['songloft'] or cfg.get('netease_speaker_cast') is not True or cfg.get('voice_mode') != 'local'
            or not cfg.get('netease_live_search') or not proc or not m.owns_ports(proc, 'bridge', cfg)):
        raise Problem('请先启用本地智能、网易云实时检索和音箱投放，并重启桥接。')
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(m.MUSIC + '/music/cast', json={'ticket': ticket},
                                    timeout=(1, 16), allow_redirects=False)
            if response.status_code != 200:
                raise Problem('投放结果未确认，请检查桥接版本和 Songloft 状态。')
            data = response.json()
    except (requests.RequestException, ValueError):
        raise Problem('投放结果未确认，请先在 Songloft 查看播放状态。') from None
    if data.get('accepted') is not True:
        raise Problem(data.get('say') or '未确认投放，请先检查音箱状态。')
    return {'message': '已向 Songloft 音箱提交投放，实际播放请在 Songloft 查看。'}


def search(query):
    cfg = m.settings()
    proc = m.process('bridge')
    if not cfg['songloft'] or not proc or not m.owns_ports(proc, 'bridge', cfg):
        raise Problem('请先启动音乐桥接。')
    data = request(m.MUSIC + '/music/search?panel=1&q=' + quote(query, safe=''), timeout=12)
    result = {k: data.get(k) for k in ('kind', 'count', 'source', 'notice', 'title', 'artist')}
    if re.fullmatch(r'[A-Za-z0-9_-]{43}', str(data.get('cast_ticket'))):
        result['cast_ticket'] = data['cast_ticket']
    from .diagnostics import METHODS, music_stages
    result['stages'] = music_stages(data.get('stages'))
    result['method'] = METHODS.get(str(data.get('method')), '')
    correction = METHODS.get(str(data.get('correction')))
    target = data.get('corrected_query')
    if correction and isinstance(target, str) and re.fullmatch('[一-鿿a-zA-Z0-9]{2,80}', target):
        result.update(correction=correction, corrected_query=target)
    result['version'] = {'live': '现场版标签', 'plain': '无常见版本标记', 'studio': '录音室版标签',
                         'special': '特殊版本标签'}.get(str(data.get('version')), '')
    if result['version'] and isinstance(data.get('base_title'), str):
        result['base_title'] = data['base_title'][:160]
    result['tracks'] = [{k: track.get(k) for k in ('title', 'artist', 'album', 'source')}
                        for track in data.get('tracks', [])[:10]]
    return result
