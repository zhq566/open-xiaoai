"""Opt-in local voice song history, shared by the Windows bridge and control panel."""
from contextlib import closing
import re
import sqlite3


# Never store arbitrary tool results, service errors, credentials or device identifiers.
PRIVATE = re.compile(r'(?i)密码|口令|密钥|验证码|令牌|凭据|授权码|私钥|银行卡|身份证|手机|电话|地址|账号|隐私|'
                     r'auth|bearer|cookie|token|secret|passw|api[ _-]?key|sk-|www\.|[/\\@=:：]|'
                     r'[a-z0-9_-]{16,}|(?:\d[ .-]*){5}|(?:\d+\.){3}\d+')
FIELDS = ('text', 'query', 'corrected', 'correction', 'method', 'artist', 'title', 'source', 'result')


def safe(text):
    return isinstance(text, str) and len(text) <= 120 and text.isprintable() and not PRIVATE.search(text)


class SongHistory:
    @staticmethod
    def safe_query(query):
        return safe(query) and bool(re.fullmatch('[一-鿿A-Za-z0-9]{1,64}', query))

    def __init__(self, root):
        self.path = root / 'song-history.sqlite3'
        self.live_until = root / 'song-diagnostics-until'

    def diagnostic(self, text, query):
        import time
        if not self.safe_query(query) or not safe(text):
            return
        try:
            if 0 < float(self.live_until.read_text('ascii')) - time.time() <= 300:
                print(f'🎵 点歌检索词: {query}')
        except (OSError, ValueError):
            pass

    def _open(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.execute('PRAGMA secure_delete=ON')
        return db

    def panel(self, action):
        if not self.path.exists() and action != 'enable':
            return dict(enabled=False, rows=[])
        with closing(self._open()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS state (enabled INTEGER, generation INTEGER)')
            db.execute('CREATE TABLE IF NOT EXISTS songs (text, query, corrected, correction, method, artist, title, source, result)')
            if not db.execute('SELECT 1 FROM state').fetchone():
                db.execute('INSERT INTO state VALUES (0, 0)')
            if action in ('disable', 'clear'):
                db.execute('DELETE FROM songs')
                db.execute('UPDATE state SET generation=generation+1')
            if action in ('enable', 'disable'):
                db.execute('UPDATE state SET enabled=?', (int(action == 'enable'),))
            enabled = bool(db.execute('SELECT enabled FROM state').fetchone()[0])
            rows = db.execute('SELECT text, query, corrected, correction, method, artist, title, source, result '
                              'FROM songs ORDER BY rowid DESC LIMIT 20')
            return dict(enabled=enabled, rows=[dict(zip(FIELDS, row)) for row in rows] if enabled else [])

    def begin(self):
        if not self.path.exists():
            return None
        try:
            with closing(self._open()) as db:
                row = db.execute('SELECT generation FROM state WHERE enabled=1').fetchone()
                return row[0] if row else None
        except sqlite3.Error:
            return None

    def record(self, generation, text, trace, reply):
        if generation is None or not trace.get('query') or not reply.get('handled'):
            return
        # Reply text may include arbitrary service data. Keep only known outcome categories.
        if reply.get('accepted') is True:
            result = '投放已提交，未确认出声'
        elif reply.get('accepted') is False:
            reason = reply.get('say')
            result = reason if reason in (
                '搜索结果缺少可投放的单曲标识。', '家庭曲库正在播放，请先停止播放再投放。',
                '检索已过期，请重新点歌。', '暂时无法确认音箱在线，请稍后再试。',
                '音箱已变化，请重新点歌。', '未能读取音箱状态，请检查智能音箱插件。',
                '音箱投放未获授权，请检查 Songloft 和网易云登录。',
                '投放目标不唯一，请在 Songloft 中只保留一台受管音箱，不使用分组。',
                '未找到受管音箱，请先在 Songloft 智能音箱插件中接入音箱。',
            ) else '投放未成功或未确认'
        elif reply.get('followup'):
            result = {'none': '未匹配，等待补充', 'ambiguous': '多个候选，等待补充'}.get(trace.get('kind'), '等待确认')
        elif reply.get('kind') == 'metadata':
            result = '仅检索到歌曲信息'
        elif reply.get('kind') in ('unsupported', 'unavailable'):
            result = '格式不支持或服务不可用'
        else:
            result = trace.get('result', '未播放')
        data = dict(trace, text=text, result=result)
        values = tuple(data.get(k, '') for k in FIELDS)
        if not all(map(safe, values)) or not self.safe_query(trace['query']):
            return
        try:
            with closing(self._open()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                # A clear or disable during lookup invalidates even an in-flight voice turn.
                if db.execute('SELECT 1 FROM state WHERE enabled=1 AND generation=?', (generation,)).fetchone():
                    db.execute('INSERT INTO songs VALUES (?,?,?,?,?,?,?,?,?)', values)
                    db.execute('DELETE FROM songs WHERE rowid NOT IN (SELECT rowid FROM songs ORDER BY rowid DESC LIMIT 20)')
        except sqlite3.Error:
            print('点歌记录写入失败，未影响播放。')
