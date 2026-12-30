"""Bounded, local-only diagnostic views. Never serialize arbitrary log or health records."""
from collections import deque
from datetime import datetime
import json
import math
import re
import secrets
import threading
import time

import manage as m
from .options import Problem

# These labels are the only content taken from health events. Do not interpolate error,
# device, session, path, track or peer fields from the log.
HEALTH = {
    'health_start': '桥接音频监测启动', 'health_stop': '桥接音频监测停止',
    'connected': '音箱连接建立', 'disconnected': '音箱连接断开',
    'capture_changed': '收到新的录音流', 'music_scan': '曲库扫描完成',
    'kws_ready': '唤醒检测模型就绪', 'kws_init_error': '唤醒模型初始化失败',
    'kws_error': '唤醒检测异常', 'kws_reset_error': '唤醒检测重置失败',
    'wake_hit': '命中唤醒词', 'kws_stale_hit': '唤醒状态已变化，忽略过期命中',
    'session_exit_start': '会话开始退出', 'session_exit_end': '已退出会话',
    'session_exit_prompt_error': '退出提示音播放失败',
    'input_callback_error': '音频输入处理失败', 'music_error': '音乐操作失败',
    'music_play': '家庭音乐开始播放', 'music_stop': '家庭音乐已停止',
    'music_wake': '音乐播放中唤醒', 'music_duck': '音乐已降音量',
    'music_unduck': '音乐恢复音量', 'music_listen_end': '播放中单轮对话结束',
    'music_listen_timeout': '播放中未得到有效短指令，已结束聆听',
    'music_followup': '点歌待补充或确认',
    'voice_empty': '未收到有效识别，已静默退出',
    'voice_noise_timeout': '持续输入超时，已静默退出',
    'music_cast_request': '正在向 Songloft 提交音箱投放',
    'music_cast_accepted': 'Songloft 已受理投放，未确认出声',
    'music_cast_unconfirmed': 'Songloft 未确认投放',
    'music_cast_paused': '唤醒时已临时暂停投放',
    'music_cast_pause_skipped': '音箱未确认正在播放，未暂停投放',
    'music_cast_pause_failed': '音箱未确认临时暂停投放',
    'music_cast_resumed': '对话结束，已恢复投放',
    'music_cast_resume_skipped': '音箱状态变化或未知，未自动恢复投放',
    'music_cast_resume_failed': '音箱未确认恢复投放',
    'music_cast_stopped': '音箱已确认投放停止',
    'music_cast_left_paused': '投放已暂停，已取消自动恢复',
    'music_cast_stop_failed': '音箱未确认停止投放',
}
MODE = {'active': '等待唤醒', 'listening': '正在聆听', 'speaking': '正在播报',
        'paused': '唤醒检测暂停', 'reset': '重置唤醒检测'}
CLOCK = re.compile(r'^(?:\[)?(?:\d{4}-\d\d-\d\d[ T])?((?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)(?:[.,]\d+)?\]?\s+')


def stamp(seconds):
    return datetime.fromtimestamp(seconds).strftime('%H:%M:%S')


def health_rows(start):
    path = m.RUN / 'bridge-health.jsonl'
    try:
        with path.open('rb') as f:
            f.seek(max(0, path.stat().st_size - 1048576))
            lines = f.read(1048576).splitlines()
    except OSError:
        return
    now = time.time() + 1
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or not isinstance(row.get('event'), str):
            continue
        ts = row.get('ts_ms')
        if type(ts) is int and max(start, now - 3601) * 1000 <= ts <= now * 1000:
            yield ts / 1000, row


STAGES = {'home': '家庭曲库', 'netease': '网易云已同步歌单', 'netease_live': '网易云实时搜索'}
METHODS = {'dictionary': '纠错词典', 'near': '近音建议', 'model': '模型建议', 'rewrite': 'AI 结构化改写',
           'prefix': '歌名末字补全', 'exact': '完整歌名匹配', 'phonetic': '拼音匹配', 'artist': '歌手匹配',
           'version': '基础歌名匹配（版本回退）', 'studio': '录音室版优先',
           'filename': '歌手与本地文件名匹配', 'phonetic_version': '拼音与版本回退'}
OUTCOMES = {'none': '没有匹配的歌手、歌名或版本', 'artist': '命中歌手', 'track': '命中歌曲',
            'metadata': '仅命中元数据', 'ambiguous': '候选不唯一，请补充歌手或版本',
            'unsupported': '格式不支持', 'pending': '等待索引', 'stale': '索引过期', 'invalid': '关键词无效',
            'disabled': '未开启', 'skipped': '未执行', 'busy': '繁忙', 'denied': '未获授权', 'unavailable': '服务不可用'}


def music_stages(stages):
    if not isinstance(stages, list):
        return []
    lines = []
    for step in stages[:3]:
        if not isinstance(step, dict):
            continue
        name = STAGES.get(str(step.get('stage')))
        result = OUTCOMES.get(str(step.get('outcome')))
        if not name or not result:
            continue
        if step.get('outcome') == 'none':
            result = {'version': '存在同名候选，版本条件不符', 'artist': '同名候选的歌手不符',
                      'empty': '无搜索结果'}.get(str(step.get('reason')), result)
        parts = [name, result]
        if 'returned' in step:
            parts.append('返回 ' + number(step['returned']) + ' 条')
        if step.get('candidates'):
            parts.append('候选 ' + number(step['candidates']) + ' 项')
        if method := METHODS.get(str(step.get('method'))):
            parts.append(method)
        lines.append(' · '.join(parts))
    return lines


def health_event(row):
    event = row['event']
    if event == 'music_stop' and row.get('reason') == 'link_timeout':
        return '音箱播放状态超时，已暂停自动续播'
    if event == 'music_announcement':
        return '点歌报幕完成' if row.get('ok') is True else '点歌报幕失败，未启动播放'
    if event == 'music_cast_request' and row.get('daily') is True:
        return '正在向 Songloft 提交网易云每日推荐歌单'
    if event == 'music_correction':
        method = METHODS.get(str(row.get('method')))
        return '歌名纠错 · ' + method if method else None
    if event == 'music_lookup':
        steps = music_stages(row.get('stages'))
        if steps and len(steps) < 3:
            steps.append('后续来源未查询')
        return '点歌检索 · ' + ' → '.join(steps) if steps else None
    if event == 'recording_rpc' and row.get('ok') is False:
        return '录音请求超时' if 'timeout' in str(row.get('error')).lower() else '录音请求失败'
    if event == 'kws_mode':
        return MODE.get(str(row.get('mode')))
    return HEALTH.get(event)


def number(value, precision=0):
    if type(value) not in (float, int) or not 0 <= value <= 1e9:
        return '—'
    return f'{value:.{precision}f}'


def audio_status(ts, row):
    status = MODE.get(str(row.get('kws_mode')), '未知')
    if time.time() - ts > 25:
        status = '统计已过期'
    elif row.get('kws_thread_alive') is False:
        status = '唤醒线程未运行'
    elif not row.get('level_samples'):
        status = '未收到音频'
    elif row.get('peak') == 0:
        status = '输入全静音'
    ratio = row.get('clip_ratio')
    if type(ratio) in (int, float) and 0 <= ratio <= 1:
        status += f' · 削波 {ratio:.1%}'
        if ratio >= .05:
            status += '（输入失真，建议降低播放音量）'
    return (f"{stamp(ts)}  {status} · 输入 {number(row.get('input_rate_hz'))} Hz · "
            f"RMS {number(row.get('rms'), 4)} · 峰值 {number(row.get('peak'), 3)} · "
            f"最大间隔 {number(row.get('max_input_gap_ms'))} ms")


def bridge_events():
    proc = m.process('bridge')
    if not proc:
        return [], '桥接未运行'
    started = proc.create_time()
    events = [stamp(started) + '  Bridge 进程启动']
    summary = None
    for ts, row in health_rows(started):
        if row['event'] == 'summary':
            summary = (ts, row)
        elif label := health_event(row):
            events.append(stamp(ts) + '  ' + label)
    return events[:1] + events[1:][-79:], audio_status(*summary) if summary else '等待音频统计（约 10 秒）'


# Only these exact Bridge print prefixes can carry temporary text. Reject secret-shaped
# messages in full, not just a matching substring. Never return arbitrary service output.
TEXT = {'🔥 触发唤醒: ': '唤醒词', '💬 我说：': '识别', '🤖 小智：': '回答',
        '🎵 音乐请求: ': '点歌请求', '🎵 歌名纠错: ': '歌名纠错', '🎵 点歌检索词: ': '提取的检索词'}
PRIVATE = re.compile(r'(?i)密码|口令|密钥|验证码|令牌|凭据|授权码|私钥|银行卡|身份证|手机号|'
                     r'auth|bearer|cookie|token|secret|passw|api[ _-]?key|sk-|\w+://|www\.|'
                     r'[/\\@=]|[a-z0-9_-]{16,}|(?:\d[ .-]*){5}|(?:\d+\.){3}\d+')


def conversation(line):
    match = CLOCK.match(line)
    message = line[match.end():] if match else line
    for prefix, label in TEXT.items():
        if message.startswith(prefix):
            text = message[len(prefix):].strip()
            if label == '点歌请求':
                text = text.partition(' -> ')[0]
            if not text or not text.isprintable() or PRIVATE.search(text) or len(text) > 240:
                text = '【敏感或过长内容已隐藏】'
            return (match[1] if match else '约 ' + stamp(time.time())) + f'  {label}：{text}'
    return None


class LiveView:
    """One tab holds a short, non-renewable lease. Keep only a cursor, never conversations."""
    def __init__(self):
        self.lock = threading.Lock()
        self.lease = None
        self.timer = None

    def _clear(self):
        if self.timer:
            self.timer.cancel()
        self.timer = self.lease = None
        try:
            (m.RUN / 'song-diagnostics-until').unlink(missing_ok=True)
        except OSError:
            pass  # The bridge also checks the hard expiry time.

    def _expire(self, ticket):
        with self.lock:
            if self.lease and self.lease[0] == ticket:
                self._clear()

    def start(self, seconds):
        with self.lock:
            if seconds not in (60, 180, 300):
                raise Problem('请选择 1、3 或 5 分钟。')
            proc = m.process('bridge')
            path = m.RUN / 'bridge.log'
            if not proc or not path.is_file():
                raise Problem('请先启动桥接。')
            with path.open('rb') as f:
                end = f.seek(0, 2)
                if end:
                    f.seek(-1, 2)
                skip = bool(end and f.read(1) != b'\n')
            ticket = secrets.token_urlsafe(32)
            self._clear()
            self.lease = (ticket, time.monotonic() + seconds, time.time() + seconds,
                          proc.create_time(), path.stat().st_ino, end, skip)
            (m.RUN / 'song-diagnostics-until').write_text(str(self.lease[2]), encoding='ascii')
            self.timer = threading.Timer(seconds, self._expire, args=(ticket,))
            self.timer.daemon = True
            self.timer.start()
            return dict(ticket=ticket, remaining=seconds)

    def read(self, ticket, stop=False):
        with self.lock:
            if not self.lease or not secrets.compare_digest(self.lease[0], ticket):
                return dict(remaining=0)
            _, deadline, until, born, inode, offset, skip = self.lease
            if stop or time.monotonic() >= deadline or time.time() >= until:
                self._clear()
                return dict(remaining=0)
            proc = m.process('bridge')
            path = m.RUN / 'bridge.log'
            if (not proc
                    or proc.create_time() != born or not path.is_file() or path.stat().st_ino != inode
                    or path.stat().st_size < offset):
                self._clear()
                return dict(remaining=0)
            with path.open('rb') as f:
                begin = max(offset, f.seek(0, 2) - 65536)
                f.seek(begin)
                if skip or begin > offset:
                    skip = not f.readline(65536).endswith(b'\n')
                # Only advance past complete lines. Do not cache any message text.
                begin = f.tell()
                data, sep, _ = f.read(65536).rpartition(b'\n')
                next_offset = begin + len(data) + len(sep)
            lines = deque(maxlen=40)
            for raw in data.split(b'\n'):
                item = conversation(raw.decode('utf8', 'replace').rstrip('\r'))
                if item:
                    lines.append(item)
            from speaker_network import current
            state = current()
            remaining = min(deadline - time.monotonic(), until - time.time())
            if remaining <= 0:
                self._clear()
                return dict(remaining=0)
            self.lease = (ticket, deadline, until, born, inode, next_offset, skip)
            return dict(remaining=math.ceil(remaining), lines=list(lines),
                        host=state['host'], peer=state['live']['peer'])
