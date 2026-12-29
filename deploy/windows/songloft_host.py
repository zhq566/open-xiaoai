"""Optional local Songloft prerequisite. Never stop or replace an existing server."""
from http.client import HTTPException
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit
import urllib.request

from dotenv import dotenv_values
import psutil

EXE = 'songloft-windows-amd64.exe'


class StartupError(RuntimeError):
    pass


def enabled(cfg):
    return cfg.get('songloft') is True and cfg.get('songloft_autostart') is True


def instance_url(deploy):
    value = os.getenv('SONGLOFT_URL') or dotenv_values(
        deploy / 'xiaozhi/.env', encoding='utf-8-sig', interpolate=False).get('SONGLOFT_URL')
    return (value or '').strip().rstrip('/')


def local_port(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme in ('http', 'https') and parts.hostname in ('127.0.0.1', 'localhost', '::1')
                and parts.username is None and not parts.query and not parts.fragment and parts.port != 0):
            return parts.port or (443 if parts.scheme == 'https' else 80)
    except ValueError:
        pass
    raise StartupError('联动启动仅支持直连本机的 Songloft 地址。')


def trusted_script(cfg):
    # The path can only be provisioned locally, never posted by the browser.
    value = cfg.get('songloft_script')
    path = Path(value if isinstance(value, str) else '')
    if (not path.is_absolute() or len(path.drive) != 2 or path.name.lower() != 'start.bat'
            or path.resolve() != path or not path.is_file()):
        raise StartupError('请在本机配置中指定有效的 Songloft start.bat 绝对路径。')
    exe = path.with_name(EXE)
    if not exe.is_file() or exe.resolve() != exe:
        raise StartupError('启动脚本同目录缺少 Songloft Windows x64 程序。')
    return path


def version_ready(url):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    try:
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with client.open(url + '/api/v1/version', timeout=2) as response:
            data = json.loads(response.read(8192))
        return isinstance(data, dict) and bool(data.get('version'))
    except (HTTPException, OSError, ValueError):
        return False


def inspect(script, port):
    """Return (matching process, owns listener). Fail closed on a foreign listener."""
    owners = {c.pid for c in psutil.net_connections('tcp')
              if c.status == psutil.CONN_LISTEN and c.laddr.port == port}
    found = None
    for proc in psutil.process_iter(['name']):
        if (proc.info['name'] or '').lower() != EXE:
            continue
        try:
            if Path(proc.exe()) != script.with_name(EXE):
                continue
            if owners == {proc.pid}:
                return proc, True
            found = proc
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            raise StartupError('无法核验已有 Songloft 进程，已取消重复启动。') from None
    if owners:
        raise StartupError('曲库端口由其他进程占用，未启动脚本。请检查地址和程序路径。')
    return found, False


def launch(script, record):
    env = os.environ.copy()
    for key in ('DEEPSEEK_API_KEY', 'API_SERVER_KEY', 'XIAOQI_HERMES_API_KEY', 'SONGLOFT_TOKEN',
                'SONGLOFT_URL', 'HASS_TOKEN', 'HERMES_HOME', 'OPENAI_API_KEY', 'OPENAI_BASE_URL',
                'XIAOAI_OPENAI_API_KEY', 'XIAOAI_OPENAI_BASE_URL', 'OPENROUTER_API_KEY', 'XIAOAI_VOICE_TOKEN'):
        env.pop(key, None)
    # Use the Windows interpreter explicitly and a constant command. Neither path nor
    # credentials are interpolated into the command or captured in the panel log.
    cmd = Path(os.environ['SystemRoot']) / 'System32/cmd.exe'
    child = subprocess.Popen([str(cmd), '/d', '/c', '.\\start.bat'], cwd=script.parent,
                             env=env, creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        born = psutil.Process(child.pid).create_time()
    except psutil.NoSuchProcess:
        return child
    temp = record.with_suffix('.tmp')
    temp.write_text(json.dumps([child.pid, born]), 'ascii')
    temp.replace(record)
    return child


def launching(record):
    try:
        pid, born = json.loads(record.read_text('ascii'))
        return psutil.Process(pid).create_time() == born
    except (FileNotFoundError, ValueError, TypeError, psutil.NoSuchProcess):
        return False


def target(cfg, deploy):
    url = instance_url(deploy)
    return trusted_script(cfg), local_port(url), url


def ensure(cfg, deploy, run, notify=print, timeout=90, *, allow_launch=True):
    """Called under the shared management lock, including the batch entry points."""
    if not enabled(cfg):
        return
    script, port, url = target(cfg, deploy)
    record = run / 'songloft-launch.json'
    proc, listening = inspect(script, port)
    child = None
    if not proc and not launching(record):
        if not allow_launch:
            raise StartupError('Songloft 未运行，语音恢复暂停。请先启动曲库。')
        notify('正在后台启动 Songloft…')
        try:
            child = launch(script, record)
        except OSError:
            raise StartupError('无法启动 Songloft 或记录进程，请检查本机文件权限。') from None
    else:
        notify('已检测到 Songloft，等待曲库服务就绪…')
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if listening and version_ready(url) and proc.is_running():
            notify('Songloft 已就绪')
            return proc
        if not proc and child is not None and child.poll() not in (None, 0):
            raise StartupError('Songloft 启动脚本异常退出，请手动检查脚本。')
        time.sleep(1)
        proc, listening = inspect(script, port)
    raise StartupError('Songloft 启动超时，请检查本机曲库地址、端口和脚本。')
