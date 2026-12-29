"""Local Windows service entrypoints. Secrets are passed via child environments, not argv."""
import os
from pathlib import Path
import runpy
import sys

HERE = Path(__file__).resolve().parent
DEPLOY = HERE.parent
RUN = HERE / '.runtime'


def bridge():
    import json
    import uuid
    from dotenv import dotenv_values

    root = DEPLOY.parent / 'examples' / 'xiaozhi'
    os.chdir(root)
    sys.path.insert(0, str(root))
    from config import APP_CONFIG

    settings = json.loads((HERE / 'settings.local.json').read_text(encoding='utf-8-sig'))
    if settings.get('keywords'):
        APP_CONFIG['wakeup']['keywords'] = settings['keywords']
    if 'wake_timeout' in settings:
        APP_CONFIG['wakeup']['timeout'] = settings['wake_timeout']
    if 'vad_threshold' in settings:
        APP_CONFIG['vad']['threshold'] = settings['vad_threshold']
    os.environ.update(CLI='true', OPEN_XIAOAI_MODEL_DIR=str(RUN / 'models'),
                      OPEN_XIAOAI_BIND_HOST='0.0.0.0' if settings['speaker_lan'] is True else '127.0.0.1',
                      OPEN_XIAOAI_HEALTH_LOG=str(RUN / 'bridge-health.jsonl'))
    # Keep this installation's device ID stable without writing the host MAC into tracked config.py.
    identity = RUN / 'device-id'
    if not identity.exists():
        identity.write_text('02:' + uuid.uuid4().bytes[:5].hex(':'), encoding='ascii')
    APP_CONFIG['xiaozhi'].update(WEBSOCKET_URL='ws://127.0.0.1:18000/xiaozhi/v1/',
                                 OTA_URL='', WEBSOCKET_ACCESS_TOKEN='', DEVICE_ID=identity.read_text().strip())
    music = APP_CONFIG['music']
    music['enabled'] = settings['songloft'] is True
    if music['enabled']:
        env = dotenv_values(DEPLOY / 'xiaozhi' / '.env', encoding='utf-8-sig', interpolate=False)

        def value(name):
            return (os.getenv(name) or env.get(name) or '').strip()

        os.environ['SONGLOFT_TOKEN'] = value('SONGLOFT_TOKEN')
        music.update(backend='songloft', http_port=4400, base_url=settings['speaker_base_url'],
                     songloft_url=value('SONGLOFT_URL'), songloft_dav_plugin=value('SONGLOFT_DAV_PLUGIN'),
                     songloft_netease_metadata=settings['netease_metadata'] is True,
                     songloft_netease_live_search=settings['netease_live_search'] is True)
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
