"""Windows Xiaozhi routes. No upstream credentials in settings, argv or probe output."""
import asyncio
from hashlib import sha256
import ipaddress
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

from dotenv import dotenv_values

LOCAL = 'ws://127.0.0.1:18000/xiaozhi/v1/'
OFFICIAL = 'wss://api.tenclass.net/xiaozhi/v1/'
OFFICIAL_OTA = 'https://api.tenclass.net/xiaozhi/ota/'


def validate_url(value, *, ota=False):
    parts = urlsplit(value)
    secure, plain = ('https', 'http') if ota else ('wss', 'ws')
    host = parts.hostname
    if (not host or parts.username is not None or parts.port == 0 or not value.isascii()
            or re.search(r'[\s\\?#\x00-\x1f\x7f]', value) or '%' in parts.netloc):
        raise ValueError('Invalid Xiaozhi URL')
    if parts.scheme == plain:
        if host != 'localhost':
            address = ipaddress.ip_address(host)
            lan = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7')
            if not address.is_loopback and not any(address in ipaddress.ip_network(net) for net in lan):
                raise ValueError('TLS required outside the LAN')
    elif parts.scheme != secure:
        raise ValueError('Invalid Xiaozhi scheme')
    return value


def endpoints(cfg):
    mode = cfg.get('voice_mode', 'local')
    if mode == 'local':
        return LOCAL, ''
    if mode == 'official':
        return OFFICIAL, OFFICIAL_OTA
    if mode != 'custom':
        raise ValueError('Unknown voice mode')
    ws, ota = cfg.get('voice_ws', ''), cfg.get('voice_ota', '')
    return validate_url(ws), validate_url(ota, ota=True) if ota else ''


def credential(cfg, here):
    if cfg.get('voice_mode') != 'custom':
        return ''
    env = dotenv_values(here / '.env', encoding='utf-8-sig', interpolate=False)
    if env.get('XIAOAI_VOICE_WS') != endpoints(cfg)[0]:
        return ''
    return (env.get('XIAOAI_VOICE_TOKEN') or '').strip()


def device_id(cfg, run):
    mode = cfg.get('voice_mode', 'local')
    if mode == 'custom' and cfg.get('voice_device'):
        device = cfg['voice_device']
        if not re.fullmatch(r'(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}', device):
            raise ValueError('Invalid device ID')
        return device
    # Retain the existing local identity, but never reuse it on another service.
    suffix = '' if mode == 'local' else '-' + mode + '-' + sha256(endpoints(cfg)[0].encode()).hexdigest()[:16]
    path = run / ('device-id' + suffix)
    if not path.exists():
        try:
            with path.open('x', encoding='ascii') as file:
                file.write('02:' + uuid.uuid4().bytes[:5].hex(':'))
        except FileExistsError:
            pass
    device = path.read_text('ascii').strip()
    if not re.fullmatch(r'(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}', device):
        raise ValueError('Invalid stored device ID')
    return device


def network(cfg, here, run):
    ws, ota = endpoints(cfg)
    return dict(WEBSOCKET_URL=ws, OTA_URL=ota, WEBSOCKET_ACCESS_TOKEN=credential(cfg, here),
                DEVICE_ID=device_id(cfg, run), MANAGED_WINDOWS=True)


async def probe(cfg, here, run):
    # Run under the bridge interpreter, which already ships the same websockets client.
    from websockets.asyncio.client import connect

    class Direct(connect):
        def process_redirect(self, exc):
            return exc

    ws, _ = endpoints(cfg)
    headers = {'Protocol-Version': '1', 'Client-Id': str(uuid.uuid4()), 'Device-Id': device_id(cfg, run)}
    token = credential(cfg, here)
    if token:
        headers['Authorization'] = 'Bearer ' + token
    async with Direct(ws, additional_headers=headers, proxy=None, open_timeout=4, close_timeout=1,
                      max_size=65536) as socket:
        await socket.send(json.dumps(dict(type='hello', version=1, transport='websocket',
                               audio_params=dict(format='opus', sample_rate=16000, channels=1, frame_duration=60))))
        reply = json.loads(await asyncio.wait_for(socket.recv(), 5))
        return isinstance(reply, dict) and reply.get('type') == 'hello' and reply.get('transport') == 'websocket'


if __name__ == '__main__':
    root = Path(__file__).resolve().parent
    try:
        settings = json.loads((root / 'settings.local.json').read_text('utf-8-sig'))
        ok = asyncio.run(probe(settings, root, root / '.runtime'))
    except Exception:
        ok = False
    raise SystemExit(0 if ok else 1)
