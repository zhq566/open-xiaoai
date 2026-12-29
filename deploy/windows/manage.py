"""Manage this checkout's native Windows processes without changing user-wide settings."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit
import urllib.request

from dotenv import dotenv_values
import psutil
import yaml
import voice_route

HERE = Path(__file__).resolve().parent
DEPLOY = HERE.parent
RUN = HERE / '.runtime'
PROFILE = RUN / 'hermes'
MUSIC = 'http://127.0.0.1:4400'
PORTS = {'hermes': (8642,), 'gateway': (18003, 18000), 'bridge': (4400, 4399)}
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def settings():
    path = HERE / 'settings.local.json'
    if not path.exists():
        shutil.copyfile(HERE / 'settings.example.json', path)
    cfg = json.loads(path.read_text(encoding='utf-8-sig'))
    for key in ('speaker_lan', 'songloft', 'netease_metadata', 'netease_live_search'):
        if type(cfg.get(key)) is not bool:
            raise ValueError(f'Expected a boolean: {key}')
    return cfg


def services(cfg):
    return tuple(PORTS) if cfg.get('voice_mode', 'local') == 'local' else ('bridge',)


def voice_link(proc):
    if not proc:
        return {}
    try:
        file = RUN / 'voice-link.json'
        link = json.loads(file.read_text('ascii'))
        if file.stat().st_mtime >= proc.create_time() and link['pid'] in {proc.pid, *(p.pid for p in proc.children(recursive=True))}:
            return link
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        pass
    return {}


def model_endpoint(cfg):
    if cfg.get('model_provider', 'deepseek') == 'deepseek':
        return 'https://api.deepseek.com', False
    if cfg['model_provider'] != 'openai_compatible':
        raise ValueError('Unsupported model provider')
    url = cfg.get('model_base_url', '').strip().rstrip('/')
    parts = urlsplit(url)
    loopback = parts.hostname in ('127.0.0.1', 'localhost', '::1')
    if (not parts.hostname or parts.username is not None or parts.port == 0
            or not (parts.scheme == 'https' or (loopback and parts.scheme == 'http'))
            or any(ch in url for ch in ('?', '#', '\\', '$', '{', '}'))
            or any(ord(ch) < 33 or ord(ch) == 127 for ch in url)
            or url.lower().endswith(('/chat/completions', '/models', '/responses'))):
        raise ValueError('Invalid model base URL')
    return url, loopback


def model_key(cfg):
    data = dotenv_values(HERE / '.env', encoding='utf-8-sig', interpolate=False)
    if cfg.get('model_provider') == 'openai_compatible':
        # Never use a global OpenAI key for an endpoint supplied by the panel.
        if data.get('XIAOAI_OPENAI_BASE_URL') != model_endpoint(cfg)[0]:
            return ''
        return (data.get('XIAOAI_OPENAI_API_KEY') or '').strip()
    return (os.getenv('DEEPSEEK_API_KEY') or data.get('DEEPSEEK_API_KEY') or '').strip()


def configure(cfg):
    voice_route.endpoints(cfg)
    if 'hermes' not in services(cfg):
        return
    PROFILE.mkdir(exist_ok=True)
    (PROFILE / '.no-bundled-skills').touch()
    # Only copy the voice agent policy, not the upstream owner's devices, prompts or other integrations.
    seed = DEPLOY / 'hermes/profile'
    source = yaml.safe_load((seed / 'config.yaml').read_text(encoding='utf-8'))
    mcp = source['mcp_servers']['xiaoqi_music']
    mcp.update(command=str(RUN / 'gateway/Scripts/python.exe'), cwd=str(seed / 'mcp'), env={'MUSIC_URL': MUSIC})
    url, loopback = model_endpoint(cfg)
    model = {'provider': 'deepseek', 'default': cfg['model']}
    if cfg.get('model_provider') == 'openai_compatible':
        if not loopback and not model_key(cfg):
            raise ValueError('Missing API key for the configured model endpoint.')
        model.update(provider='custom', base_url=url, api_mode='chat_completions')
    profile = {
        'model': model,
        'agent': source['agent'],
        'platform_toolsets': {'api_server': ['memory', 'session_search',
                                             'xiaoqi_music' if cfg['songloft'] else 'no_mcp']},
        'platforms': {'api_server': {'enabled': True}},
        'mcp_servers': {'xiaoqi_music': mcp} if cfg['songloft'] else {},
    }
    (PROFILE / 'config.yaml').write_text(yaml.safe_dump(profile), encoding='utf-8')
    (PROFILE / 'SOUL.md').write_text(
        '你是小七，用简洁自然的中文回答。仅在用户明确请求音乐时使用音乐工具，只提交歌名和歌手。'
        '不得编造播放结果。playable=false 时转述提示，不得声称已播放。未配置家居控制。', encoding='utf-8')
    gateway = yaml.safe_load((DEPLOY / 'voice-gateway/config.example.yaml').read_text(encoding='utf-8'))
    gateway.pop('voice_devices', None)
    gateway['ASR']['SherpaASR']['num_threads'] = cfg.get('asr_threads', 2)
    if cfg.get('output') == 'edge':
        gateway['selected_module']['TTS'] = 'EdgeStreamTTS'
        gateway['TTS'].pop('SherpaOnnxTTS', None)
    llm = gateway['LLM']['HermesAgentLLM']
    for key in ('ha_url', 'ha_token', 'api_key'):
        llm.pop(key, None)
    llm.update(base_url='http://127.0.0.1:8642/v1', scene_shortcut=False,
               music_url=MUSIC if cfg['songloft'] else '')
    (RUN / 'gateway.yaml').write_text(yaml.safe_dump(gateway, allow_unicode=True), encoding='utf-8')


def command(name, cfg, key):
    env = os.environ.copy()
    for var in ('DEEPSEEK_API_KEY', 'HASS_URL', 'HASS_TOKEN', 'SONGLOFT_TOKEN', 'SONGLOFT_URL',
                'API_SERVER_KEY', 'XIAOQI_HERMES_API_KEY', 'HERMES_HOME', 'OPENAI_API_KEY',
                'OPENAI_BASE_URL', 'OPENAI_API_BASE', 'OPENROUTER_API_KEY', 'OPENROUTER_BASE_URL',
                'XIAOAI_OPENAI_API_KEY', 'XIAOAI_OPENAI_BASE_URL', 'DEEPSEEK_BASE_URL',
                'XIAOAI_SPELL_BASE', 'XIAOAI_SPELL_KEY',
                'XIAOAI_VOICE_WS', 'XIAOAI_VOICE_TOKEN'):
        env.pop(var, None)
    env.update(PYTHONUTF8='1', PYTHONUNBUFFERED='1', NO_PROXY='127.0.0.1,localhost')
    if name == 'hermes':
        program = cfg['hermes_exe'] or Path(os.environ['LOCALAPPDATA']) / 'hermes/bin/hermes.exe'
        env.update(HERMES_HOME=str(PROFILE), API_SERVER_ENABLED='true', API_SERVER_HOST='127.0.0.1',
                   API_SERVER_PORT='8642', API_SERVER_MODEL_NAME='xiaoqi-home', API_SERVER_KEY=key)
        credential = model_key(cfg)
        if cfg.get('model_provider') == 'openai_compatible':
            base, loopback = model_endpoint(cfg)
            if not credential and not loopback:
                raise ValueError('Missing API key for the configured model endpoint.')
            env.update(OPENAI_BASE_URL=base, OPENAI_API_KEY=credential or 'local-no-key')
        elif credential:
            env['DEEPSEEK_API_KEY'] = credential
        else:
            print('DeepSeek key missing: model chat is not configured.')
        return [str(program), 'gateway', 'run'], env
    server_audio = 'gateway' not in services(cfg) or cfg.get('output') == 'edge'
    env.update(PATH=str(RUN) + os.pathsep + env['PATH'],
               XIAOZHI_TTS_OUTPUT_MODE='sherpa' if server_audio else 'native_xiaomi')
    if name == 'gateway':
        env['XIAOQI_HERMES_API_KEY'] = key
        # The local Hermes listener can be healthy even without a usable upstream model.
        _, loopback = model_endpoint(cfg)
        env['XIAOAI_MODEL_MISSING'] = '1' if not loopback and not model_key(cfg) else '0'
    else:
        if cfg['songloft'] and cfg.get('music_model_help') is True and 'gateway' in services(cfg):
            base, loopback = model_endpoint(cfg)
            credential = model_key(cfg)
            if credential or loopback:
                env.update(XIAOAI_SPELL_BASE=base, XIAOAI_SPELL_KEY=credential)
        for var in ('SONGLOFT_TOKEN', 'SONGLOFT_URL'):
            if var in os.environ:
                env[var] = os.environ[var]
    return [str(RUN / name / 'Scripts/python.exe'), str(HERE / 'service.py'), name], env


def process(name):
    path = RUN / f'{name}.pid'
    if not path.exists():
        return None
    try:
        pid, created, exe, argv = json.loads(path.read_text(encoding='utf-8'))
        if type(pid) is not int or pid <= 0 or not isinstance(argv, list):
            raise ValueError
    except (ValueError, TypeError) as error:
        raise RuntimeError(f'Invalid {name}.pid; verify running processes before removing it.') from error
    try:
        proc = psutil.Process(pid)
        if (proc.create_time() == created and proc.exe() == exe and proc.cmdline() == argv
                and (argv[-2:] == ['gateway', 'run'] if name == 'hermes'
                     else argv[-2:] == [str(HERE / 'service.py'), name])):
            return proc
    except psutil.NoSuchProcess:
        pass
    return None


def verify_hermes(key):
    # Fixed loopback only; do not follow redirects, use a proxy or request inference.
    for authenticated in (False, True):
        headers = {'Authorization': 'Bearer ' + key} if authenticated else {}
        conn = HTTPConnection('127.0.0.1', PORTS['hermes'][0], timeout=5)
        try:
            conn.request('GET', '/v1/models', headers=headers)
            with conn.getresponse() as response:
                if response.status not in ((200,) if authenticated else (401, 403)):
                    raise RuntimeError(f'Hermes authentication check failed (HTTP {response.status})')
                if authenticated and not any(item.get('id') == 'xiaoqi-home'
                                             for item in json.load(response)['data']):
                    raise RuntimeError('Unexpected Hermes model alias')
        finally:
            conn.close()
    print('Hermes API authentication verified')


def required_ports(name, cfg):
    return (4399,) if name == 'bridge' and not cfg['songloft'] else PORTS[name]


def ready(name, cfg):
    port = PORTS[name][0]
    if name == 'bridge' and not cfg['songloft']:
        return True
    path = '/music/status' if name == 'bridge' else '/health'
    try:
        with HTTP.open(f'http://127.0.0.1:{port}{path}', timeout=1) as response:
            data = json.load(response)
        return name != 'bridge' or (data.get('library_ready') and not data.get('stale'))
    except (OSError, ValueError):
        return False


def owns_ports(proc, name, cfg):
    host = '0.0.0.0' if name == 'bridge' and cfg['speaker_lan'] else '127.0.0.1'
    listening = set()
    try:
        children = proc.children(recursive=True)
    except psutil.NoSuchProcess:
        return False
    for child in [proc, *children]:
        try:
            listening.update(c.laddr.port for c in child.net_connections('tcp')
                             if c.status == 'LISTEN' and c.laddr.ip == host)
        except psutil.NoSuchProcess:
            continue
    return set(required_ports(name, cfg)) <= listening


def request_hermes_stop(group):
    # Hermes 1.1.2 Windows planned-stop IPC (gateway.status.write_planned_stop_marker).
    # Unlike the general CLI stop command, this never targets an installed host service.
    try:
        record = json.loads((PROFILE / 'gateway.pid').read_text(encoding='utf-8'))
        if (Path(record['hermes_home']) != PROFILE or not any(
                proc.pid == record['pid'] and proc.is_running() for proc in group)):
            return False
        marker = dict(target_pid=record['pid'], target_start_time=record['start_time'],
                      stopper_pid=os.getpid(), written_at=datetime.now(timezone.utc).isoformat())
        path = PROFILE / '.gateway-planned-stop.json'
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(marker), encoding='utf-8')
        tmp.replace(path)
        return True
    except (KeyError, ValueError, TypeError, OSError):
        return False


def stop(names):
    for name in reversed(names):
        proc = process(name)
        if proc:
            try:
                group = [*reversed(proc.children(recursive=True)), proc]
            except psutil.NoSuchProcess:
                group = []
            if name == 'hermes' and group:
                if request_hermes_stop(group):
                    _, group = psutil.wait_procs(group, timeout=30)
                if group:
                    print('Hermes did not drain; terminating remaining project processes.')
            for child in group:
                try:
                    child.terminate()
                except psutil.NoSuchProcess:
                    pass
            if psutil.wait_procs(group, timeout=8)[1]:
                raise RuntimeError(f'{name} did not stop')
            print(name, 'stopped')
        (RUN / f'{name}.pid').unlink(missing_ok=True)


def start(cfg, bridge_only=False):
    voice_route.endpoints(cfg)
    names = ('bridge',) if bridge_only else services(cfg)
    if any(process(name) for name in (names if bridge_only else PORTS)):
        raise RuntimeError('Services are already running; use status or restart.')
    if bridge_only and 'gateway' in services(cfg):
        for name in ('hermes', 'gateway'):
            proc = process(name)
            if not proc or not owns_ports(proc, name, cfg) or not ready(name, cfg):
                raise RuntimeError('Start the voice services first.')
    for name in names:
        for port in required_ports(name, cfg):
            with socket.socket() as sock:
                try:
                    sock.bind(('0.0.0.0' if name == 'bridge' and cfg['speaker_lan'] else '127.0.0.1', port))
                except OSError as error:
                    raise RuntimeError(f'{name}: port {port} unavailable') from error
    if not bridge_only:
        configure(cfg)
    key = secrets.token_urlsafe(40)
    started = []
    try:
        for name in names:
            cmd, env = command(name, cfg, key)
            with (RUN / f'{name}.log').open('wb') as log:
                child = subprocess.Popen(cmd, cwd=RUN, env=env, stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
            started.append(name)
            proc = psutil.Process(child.pid)
            (RUN / f'{name}.pid').write_text(json.dumps([child.pid, proc.create_time(), proc.exe(), proc.cmdline()]))
            deadline = time.monotonic() + (240 if name == 'hermes' else 90)
            while child.poll() is None and time.monotonic() < deadline:
                if owns_ports(proc, name, cfg) and ready(name, cfg):
                    if name == 'hermes':
                        verify_hermes(key)
                    print(name, 'ready', required_ports(name, cfg))
                    break
                time.sleep(.5)
            else:
                raise RuntimeError(f'{name} failed; check .runtime/{name}.log locally')
    except BaseException:
        stop(started)
        raise


@contextmanager
def manager_lock():
    RUN.mkdir(exist_ok=True)
    # Serialize double-clicks across terminals. Closing the file releases the Windows byte-range lock.
    import msvcrt
    with (RUN / 'manager.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError('Another service management operation is running.') from None
        yield


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('start', 'stop', 'status', 'restart', 'configure'))
    action = parser.parse_args().action
    with manager_lock():
        run_action(action)


def run_action(action, *, prerequisite=True):
    if action in ('start', 'restart', 'bridge-start', 'bridge-restart'):
        cfg = settings()
        voice_route.endpoints(cfg)
        import speaker_network
        speaker_network.preflight(cfg)
        if prerequisite:
            import songloft_host
            songloft_host.ensure(cfg, DEPLOY, RUN)
    # Both the web panel and batch files record intentional stops for the watchdog.
    paused = RUN / 'manual-stop'
    if action in ('stop', 'restart', 'bridge-stop', 'bridge-restart'):
        paused.touch()
        stop(['bridge'] if action.startswith('bridge-') else list(PORTS))
    if action in ('stop', 'bridge-stop'):
        return
    cfg = settings()
    if action == 'configure':
        if any(process(name) for name in PORTS):
            raise RuntimeError('Stop services before regenerating configuration.')
        configure(cfg)
    elif action == 'status':
        for name in PORTS:
            proc = process(name)
            if not proc and name not in services(cfg):
                print(name, 'not required')
                continue
            ok = proc and owns_ports(proc, name, cfg) and ready(name, cfg)
            print(name, 'ready' if ok else 'unhealthy' if proc else 'stopped')
    else:
        start(cfg, bridge_only=action.startswith('bridge-'))
        paused.unlink(missing_ok=True)
        if not action.startswith('bridge-'):
            (RUN / 'pending-restart').unlink(missing_ok=True)


if __name__ == '__main__':
    main()
