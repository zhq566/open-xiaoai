"""Local Windows service entrypoints. Secrets are passed via child environments, not argv."""
import os
from pathlib import Path
import runpy
import sys
import threading
import time


class TimedOutput:
    """Stamp Python output at emission, including when print writes a line in chunks."""
    def __init__(self, stream):
        self.stream = stream
        self.start = True
        self.lock = threading.RLock()

    def write(self, text):
        with self.lock:
            for part in text.splitlines(keepends=True):
                if self.start and part.strip():
                    self.stream.write(time.strftime('%H:%M:%S  '))
                self.stream.write(part)
                self.start = part.endswith(('\n', '\r'))
        return len(text)

    def __getattr__(self, key):
        return getattr(self.stream, key)

HERE = Path(__file__).resolve().parent
DEPLOY = HERE.parent
RUN = HERE / '.runtime'


def apply_voice_settings(config, settings):
    wake = config['wakeup']
    for key in ('keywords', 'exit_words'):
        if settings.get(key):
            wake[key] = settings[key]
    if settings.get('wake_threshold') is not None:
        wake['keyword_thresholds'] = dict.fromkeys(wake['keywords'], settings['wake_threshold'])
    if 'wake_timeout' in settings:
        wake['timeout'] = settings['wake_timeout']
    if 'vad_threshold' in settings:
        config['vad']['threshold'] = settings['vad_threshold']


def bridge():
    sys.stdout = TimedOutput(sys.stdout)
    sys.stderr = TimedOutput(sys.stderr)
    import json
    import voice_route
    from dotenv import dotenv_values

    root = DEPLOY.parent / 'examples' / 'xiaozhi'
    os.chdir(root)
    sys.path.insert(0, str(root))
    from config import APP_CONFIG

    settings = json.loads((HERE / 'settings.local.json').read_text(encoding='utf-8-sig'))
    apply_voice_settings(APP_CONFIG, settings)
    os.environ.update(CLI='true', OPEN_XIAOAI_MODEL_DIR=str(RUN / 'models'),
                      OPEN_XIAOAI_BIND_HOST='0.0.0.0' if settings['speaker_lan'] is True else '127.0.0.1',
                      OPEN_XIAOAI_HEALTH_LOG=str(RUN / 'bridge-health.jsonl'))
    APP_CONFIG['xiaozhi'].update(voice_route.network(settings, HERE, RUN))
    mode = settings.get('voice_mode', 'local')
    APP_CONFIG['wakeup']['local_gateway'] = mode == 'local'

    def report(connected):
        path = RUN / 'voice-link.json'
        temp = path.with_suffix('.tmp')
        try:
            temp.write_text(json.dumps(dict(pid=os.getpid(), mode=mode, connected=connected)), 'ascii')
            temp.replace(path)
        except OSError:
            pass  # Monitoring must not take down a live session.

    APP_CONFIG['xiaozhi']['LINK_STATUS'] = report
    report(False)
    music = APP_CONFIG['music']
    music['enabled'] = settings['songloft'] is True
    if music['enabled']:
        env = dotenv_values(DEPLOY / 'xiaozhi' / '.env', encoding='utf-8-sig', interpolate=False)

        def value(name):
            return (os.getenv(name) or env.get(name) or '').strip()

        os.environ['SONGLOFT_TOKEN'] = value('SONGLOFT_TOKEN')
        from title_spelling import from_environment
        from music_options import DEFAULT_CORRECTIONS
        from song_history import SongHistory
        music.update(voice_recovery=mode == 'local',
                     music_autoplay=settings.get('music_autoplay', True) is True,
                     song_history=SongHistory(RUN) if mode == 'local' else None,
                     # Use the private mixer's lowest level, never the master volume.
                     music_db=settings.get('music_attenuation', 10), duck_db=51 if mode == 'local' else 45,
                     pause_native_on_wake=music.get('pause_native_on_wake', True),
                     title_corrections=settings.get('title_corrections', DEFAULT_CORRECTIONS))
        helper = 'rewrite_song' if settings.get('music_model_rewrite') is True else 'suggest_title'
        music[helper] = from_environment(settings)
        music.update(backend='songloft', http_port=4400, base_url=settings['speaker_base_url'],
                     songloft_url=value('SONGLOFT_URL'), songloft_dav_plugin=value('SONGLOFT_DAV_PLUGIN'),
                     songloft_netease_metadata=settings['netease_metadata'] is True,
                     songloft_netease_live_search=settings['netease_live_search'] is True,
                     songloft_netease_cast=settings.get('netease_speaker_cast') is True)
    runpy.run_path(str(root / 'xiaozhi/services/audio/kws/keywords.py'), run_name='__main__')
    runpy.run_path(str(root / 'main.py'), run_name='__main__')


def gateway():
    sys.path.insert(0, str(DEPLOY / 'voice-gateway'))
    os.environ.update(GATEWAY_WS_HOST='127.0.0.1', GATEWAY_HTTP_HOST='127.0.0.1',
                      GATEWAY_WS_PORT='18000', GATEWAY_HTTP_PORT='18003',
                      GATEWAY_ASR_MODEL_DIR=str(RUN / 'sensevoice'),
                      GATEWAY_HEALTH_LOG=str(RUN / 'gateway-health.jsonl'),
                      HERMES_PROVIDER_DIR=str(DEPLOY / 'hermes/xiaozhi-provider'),
                      HOME_RULES_DIR=str(DEPLOY / 'hermes/profile/mcp/home_rules'))
    from gateway.main import run_forever
    import asyncio
    asyncio.run(run_forever(RUN / 'gateway.yaml'))


if __name__ == '__main__':
    service = sys.argv.pop(1)
    if service == 'bridge':
        bridge()
    elif service == 'gateway':
        gateway()
    else:
        raise SystemExit('Unknown service')
