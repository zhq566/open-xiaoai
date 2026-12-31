"""Local-only API. No proxy trust, no generic shell, URL proxy, file or log reader."""
from pathlib import Path
import secrets
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import manage as m
from . import HOST, PORT, URL
from . import options
import speaker_network as network
from .monitor import Monitor, diagnostics, search
from .diagnostics import LiveView, bridge_events
from .supervisor import Supervisor, shortcut, startup

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
assets = Path(__file__).parent / 'static'
supervisor = Supervisor()
monitor = Monitor()
nonce = secrets.token_urlsafe(32)


def error(text, status=400):
    return JSONResponse({'error': text}, status_code=status)


@app.middleware('http')
async def local_only(req: Request, next_handler):
    h = req.headers
    if (not req.client or req.client.host != HOST or h.get('host') != f'{HOST}:{PORT}' or
            h.get('origin', URL) != URL or h.get('sec-fetch-site', 'none') not in ('none', 'same-origin')):
        return error('仅允许从本机管理页面访问。', 403)
    if req.method != 'GET':
        if (req.method != 'POST' or h.get('origin') != URL or h.get('x-panel') != nonce
                or h.get('content-type', '').split(';')[0] != 'application/json'):
            return error('请刷新管理页面后重试。', 403)
        if not h.get('content-length', '').isdigit() or int(h['content-length']) > 16384:
            return error('请求过大。', 413)
    try:
        response = await next_handler(req)
    except Exception:
        return error('操作未完成，请检查服务、网络和本地配置。', 503)
    response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
        'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
        'Content-Security-Policy': "default-src 'self'; media-src blob:; frame-ancestors 'none'; "
                                   "base-uri 'none'; form-action 'none'; object-src 'none'"})
    return response


@app.exception_handler(RequestValidationError)
async def invalid(req, exc):
    # FastAPI's default response includes rejected inputs, which could be credentials.
    if req.url.path.startswith('/api/network/'):
        return error('请检查音箱接入操作和 IPv4 地址。', 422)
    if req.url.path == '/api/music/simulate':
        return error('请输入 1–100 个字符的点歌指令。', 422)
    if any('music_model_max_tokens' in issue['loc'] for issue in exc.errors()):
        return error('点歌纠错输出上限须为 64–8192 之间的整数。', 422)
    if req.url.path == '/api/check/model/rewrite' and any('utterance' in issue['loc'] for issue in exc.errors()):
        return error('请输入 2–100 字的点歌原话，不要包含敏感信息或链接。', 422)
    if req.url.path == '/api/check/model/spelling' and any(
            issue['loc'][-1] not in ('model', 'model_provider', 'model_base_url', 'key') for issue in exc.errors()):
        return error('请检查纠错样例：无候选时限 2–18 个汉字；最多 5 个候选，预期须在候选中。请勿输入敏感信息。', 422)
    if req.url.path.startswith('/api/check/model/'):
        return error('请检查服务类型、模型 ID 和基础地址。远程须用 HTTPS，地址不要包含 /chat/completions 或 /models。', 422)
    if any('title_corrections' in issue['loc'] for issue in exc.errors()):
        return error('纠错词典最多 40 行，每项 2–32 个中英文字或数字。不要重复、串联或填写敏感信息。', 422)
    if any('keywords' in issue['loc'] for issue in exc.errors()):
        return error('请保留 1–16 个唤醒词，每个 2–24 个字符，仅限中文、英文和空格。', 422)
    return error('请检查小智地址、设备 ID、模型及语音参数。公网请使用 WSS / HTTPS。', 422)


@app.exception_handler(network.NetworkError)
@app.exception_handler(options.Problem)
async def problem(req, exc):
    return error(str(exc))


@app.get('/')
def index():
    return FileResponse(assets / 'index.html')


@app.get('/app.js')
def script():
    return FileResponse(assets / 'app.js', media_type='application/javascript')


@app.get('/style.css')
def stylesheet():
    return FileResponse(assets / 'style.css')


@app.get('/api/config')
def config():
    return dict(options=options.public(), startup=shortcut().exists(), nonce=nonce)


@app.get('/api/status')
def status():
    return dict(**monitor.snapshot(), busy=supervisor.busy, message=supervisor.message,
                failed=supervisor.failed, attempts=supervisor.attempts, song_attempts=supervisor.song_attempts,
                pending=(m.RUN / 'pending-restart').exists(), paused=(m.RUN / 'manual-stop').exists())


@app.get('/api/logs/{name}')
def logs(name: Literal['hermes', 'gateway', 'bridge', 'center']):
    result = {'lines': supervisor.events if name == 'center' else diagnostics(name)}
    if name == 'bridge':
        result['timeline'], result['audio'] = bridge_events()
    return result


live_view = LiveView()


class Window(BaseModel, strict=True, extra='forbid'):
    seconds: Literal[60, 180, 300]


class Ticket(BaseModel, strict=True, extra='forbid'):
    ticket: str = Field(pattern=r'^[A-Za-z0-9_-]{43}$')


@app.post('/api/diagnostics/start')
def start_diagnostics(data: Window):
    return live_view.start(data.seconds)


@app.post('/api/diagnostics/{action}')
def read_diagnostics(action: Literal['read', 'stop'], data: Ticket):
    return live_view.read(data.ticket, stop=action == 'stop')


@app.post('/api/services/{action}')
def control(action: Literal['start', 'stop', 'restart', 'bridge-start', 'bridge-stop', 'bridge-restart',
                            'songloft-start']):
    supervisor.submit(action)
    return {'message': '已接收操作，请等待状态更新。'}


@app.post('/api/config')
def save(change: options.Change):
    if supervisor.busy:
        raise options.Problem('请等待服务操作完成。')
    with m.manager_lock():
        return options.save(change)


class NetworkChange(BaseModel, extra='forbid', strict=True):
    host: str = Field(default='', max_length=15)
    speaker: str = Field(default='', max_length=15)
    music: bool


@app.get('/api/network')
def network_state():
    return network.current()


@app.post('/api/network/{action}')
def network_action(action: Literal['check', 'apply', 'enable', 'disable', 'remove',
                                   'song-apply', 'song-remove'], change: NetworkChange):
    if not supervisor.lock.acquire(blocking=False):
        raise options.Problem('请等待服务操作完成。')
    try:
        with m.manager_lock():
            return network.operate(action, **change.model_dump())
    finally:
        supervisor.lock.release()


@app.post('/api/songloft/pick-script')
def choose_script():
    from .script_picker import pick
    return pick()


@app.post('/api/startup/{action}')
def set_startup(action: Literal['on', 'off']):
    with m.manager_lock():
        return {'enabled': startup(action == 'on')}


@app.post('/api/check/model/current')
def check_current_model(form: options.ModelCheck):
    return {'message': options.check_model(form)}


@app.post('/api/check/model/rewrite')
def probe_rewrite(form: options.RewriteCheck):
    return options.probe_spelling(form)


@app.post('/api/check/model/spelling')
def probe_spelling(form: options.SpellingCheck):
    return options.probe_spelling(form)


@app.post('/api/check/model/{kind}')
def probe_model(kind: Literal['chat', 'tool'], form: options.ModelCheck):
    return {'message': options.probe_model(form, kind)}


@app.post('/api/check/{kind}')
def check(kind: Literal['songloft', 'speaker', 'deepseek', 'model', 'voice']):
    return {'message': options.check(kind)}


class Query(BaseModel):
    query: str = Field(min_length=1, max_length=100)


@app.post('/api/music/history/{action}')
def song_history(action: Literal['read', 'enable', 'disable', 'clear']):
    from song_history import SongHistory
    from .monitor import describe_song
    data = SongHistory(m.RUN).panel(action)
    return dict(enabled=data['enabled'], rows=[describe_song(row) for row in data['rows']])


@app.post('/api/music/simulate')
def simulate_music(data: Query):
    from .monitor import simulate
    return simulate(data.query.strip())


@app.post('/api/music/cast')
def cast_music(data: Ticket):
    if supervisor.busy or (m.RUN / 'pending-restart').exists():
        raise options.Problem('请等待服务操作完成，配置有变更时请先重启。')
    with m.manager_lock():
        from .monitor import cast_music as cast
        return cast(data.ticket)


@app.post('/api/music/rescan')
def rescan_music():
    if supervisor.busy or (m.RUN / 'pending-restart').exists():
        raise options.Problem('请等待服务操作完成，配置有变更时请先重启。')
    from .monitor import rescan_music as rescan
    return rescan()


@app.post('/api/music/stop')
def stop_music():
    if supervisor.busy:
        raise options.Problem('请等待服务操作完成。')
    with m.manager_lock():
        from .monitor import stop_music as stop
        return stop()


@app.post('/api/search')
def lookup(data: Query):
    query = data.query.strip()
    if not query or not query.isprintable():
        raise options.Problem('请输入歌名或歌手。')
    return search(query)
