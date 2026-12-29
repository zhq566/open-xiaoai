"""Exercise the deployed Xiaozhi handshake against an ephemeral loopback server only."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import voice_route


class VoiceHandshake(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_and_probe_use_the_same_handshake(self):
        from websockets.asyncio.server import serve
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'examples/xiaozhi'))
        self.addCleanup(sys.path.pop, 0)
        from xiaozhi.services.protocols.websocket_protocol import WebsocketProtocol
        from xiaozhi.utils.config import ConfigManager
        from config import APP_CONFIG

        seen = []
        async def reply(socket):
            self.assertEqual(socket.request.headers.get('Authorization'), 'Bearer sandbox-only')
            hello = json.loads(await socket.recv())
            self.assertEqual(hello['type'], 'hello')
            self.assertEqual(hello['audio_params']['format'], 'opus')
            seen.append(socket.request.headers['Device-Id'])
            await socket.send(json.dumps({'type': 'hello', 'transport': 'websocket'}))
            await socket.wait_closed()

        async with serve(reply, '127.0.0.1', 0) as server:
            ws = 'ws://127.0.0.1:%d/xiaozhi/v1/' % server.sockets[0].getsockname()[1]
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            cfg = dict(voice_mode='custom', voice_ws=ws)
            (root / '.env').write_text(f'XIAOAI_VOICE_WS={ws}\nXIAOAI_VOICE_TOKEN=sandbox-only\n', 'ascii')
            self.assertTrue(await voice_route.probe(cfg, root, root))
            states = []
            net = voice_route.network(cfg, root, root)
            net['LINK_STATUS'] = states.append
            with patch.dict(APP_CONFIG, xiaozhi=net), patch.object(ConfigManager, '_instance', None), \
                    patch('xiaozhi.utils.config.write_file') as write:
                client = WebsocketProtocol()
                client.config.update_config_file('VERIFICATION_CODE', '123456')
                write.assert_not_called()
                self.assertTrue(await asyncio.wait_for(client.connect(), 5))
                await client.close_audio_channel()
            self.assertEqual(states, [True, False])
            self.assertEqual(seen, [net['DEVICE_ID']] * 2)

    async def test_probe_rejects_non_xiaozhi_server(self):
        from websockets.asyncio.server import serve
        async def reply(socket):
            await socket.recv()
            await socket.send('{"type":"other"}')
        async with serve(reply, '127.0.0.1', 0) as server:
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            cfg = dict(voice_mode='custom', voice_ws='ws://127.0.0.1:%d/' % server.sockets[0].getsockname()[1])
            self.assertFalse(await voice_route.probe(cfg, root, root))


if __name__ == '__main__':
    unittest.main()
