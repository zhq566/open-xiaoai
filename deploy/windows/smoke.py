"""Opt-in read-only smoke test after start.bat. No model inference, searches or playback."""
import asyncio
import json

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import yaml

import manage


async def check():
    cfg = manage.settings()
    if (manage.RUN / 'pending-restart').exists():
        raise SystemExit('Apply saved settings before checking services')
    for name in manage.services(cfg):
        proc = manage.process(name)
        if not proc or not manage.owns_ports(proc, name, cfg) or not manage.ready(name, cfg):
            raise SystemExit(f'{name} not ready')
    if 'gateway' not in manage.services(cfg):
        link = manage.voice_link(manage.process('bridge'))
        if link.get('mode') != cfg['voice_mode'] or not link.get('connected'):
            raise SystemExit('Bridge running but no verified Xiaozhi WebSocket connection')
        print('PASS bridge health and Xiaozhi connection; local Gateway and Hermes not required')
        return
    with manage.HTTP.open('http://127.0.0.1:18003/health', timeout=3) as response:
        if not json.load(response).get('devices'):
            raise SystemExit('No WebSocket client connected to Voice Gateway')
    print('PASS service health and Voice Gateway client connection')
    if not cfg['songloft']:
        return
    profile = yaml.safe_load((manage.PROFILE / 'config.yaml').read_text(encoding='utf-8'))
    server = profile['mcp_servers']['xiaoqi_music']
    if 'xiaoqi_music' not in profile['platform_toolsets']['api_server'] or server['env']['MUSIC_URL'] != manage.MUSIC:
        raise SystemExit('Unexpected API toolset or music URL')
    expected = {'music_artists', 'music_search', 'music_play', 'music_control', 'music_status'}
    async with stdio_client(StdioServerParameters(**server)) as pipes:
        async with ClientSession(*pipes) as client:
            await client.initialize()
            if {tool.name for tool in (await client.list_tools()).tools} != expected:
                raise SystemExit('Unexpected music tool list')
            result = await client.call_tool('music_status', {})
            if result.isError:
                raise SystemExit('music_status failed')
            data = getattr(result, 'structuredContent', None) or json.loads(result.content[0].text)
            if data.get('backend') != 'songloft' or not data.get('library_ready') or data.get('stale'):
                raise SystemExit('Songloft index not ready')
            if data.get('netease_live_search') != cfg['netease_live_search']:
                raise SystemExit('Live search configuration changed; restart services')
            print('PASS five MCP tools, Songloft index and live search setting')


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(check(), timeout=30))
