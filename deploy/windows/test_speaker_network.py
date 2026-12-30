"""Offline speaker onboarding tests. Never elevate or change the machine firewall."""
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

import manage as m
import speaker_network as net
from center.web import NetworkChange

HOST = '192.168.1.20'
SPEAKER = '192.168.1.30'
CARDS = [dict(ip=HOST, prefix=24), dict(ip='10.0.0.1', prefix=24)]


class SpeakerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.multiple(m, HERE=root, RUN=root))
        self.file = root / 'settings.local.json'
        self.cfg = dict(speaker_lan=False, speaker_base_url='', songloft=True, netease_metadata=True,
                        netease_live_search=False, unrelated='keep')
        self.file.write_text(json.dumps(self.cfg))
        self.enterContext(patch.object(net, 'interfaces', return_value=CARDS))
        self.rules = self.enterContext(patch.object(net, 'inspect_rules', return_value={'ok': True}))
        self.live = self.enterContext(patch.object(net, 'live', return_value=dict(lan=False, music=False, peer=None)))
        self.auth = self.enterContext(patch.object(net, 'elevate'))
        self.enterContext(patch.object(net, 'program', return_value='C:/Python/python.exe'))

        self.listeners = self.enterContext(patch.object(net, 'listeners', return_value=[]))

    def test_local_ports_detect_wildcard_and_ipv6(self):
        rows = net.local_services([SimpleNamespace(laddr=SimpleNamespace(ip=ip, port=port))
                                   for ip, port in [('127.0.0.1', 8642), ('::1', 18000), ('::', 18000),
                                                    ('0.0.0.0', 18003)]])
        self.assertEqual({r['port']: r['state'] for r in rows},
                         {8642: 'local', 18000: 'external', 18003: 'external', 59420: 'stopped'})

    def test_song_target_requires_local_instance_and_nonreserved_port(self):
        cfg = self.cfg | dict(netease_speaker_cast=True)
        with patch.object(net.local, 'instance_url') as url, patch.object(net.local, 'trusted_script') as script:
            script.return_value = Path('D:/Songs/start.bat')
            for value in ('https://remote.invalid', 'http://localhost:8642', 'http://localhost:4400',
                          'http://localhost:59420', 'http://localhost:80'):
                url.return_value = value
                self.assertIsNone(net.song_target(cfg)[0])
            url.return_value = 'http://localhost:58801'
            self.assertIsNone(net.song_target(self.cfg)[0])
            self.assertEqual(net.song_target(cfg)[0], (Path('D:/Songs') / net.local.EXE, 58801))

    def setup_song(self):
        self.file.write_text(json.dumps(self.cfg | dict(speaker_lan=True, speaker_ip=SPEAKER,
                             speaker_base_url=f'http://{HOST}:4400', netease_speaker_cast=True)))
        path = Path('D:/Songs') / net.local.EXE
        self.enterContext(patch.object(net, 'song_target', return_value=((path, 58091), '')))
        self.listeners.return_value = [SimpleNamespace(pid=42, laddr=SimpleNamespace(ip='::', port=58091))]
        proc = self.enterContext(patch.object(net.psutil, 'Process')).return_value
        proc.exe.return_value = str(path)
        self.live.return_value.update(lan=True, music=True, peer=SPEAKER)
        return self.enterContext(patch.object(net, 'read_report', return_value=dict(ok=False, policy=True)))

    def test_song_only_repair_with_running_bridge(self):
        read = self.setup_song()
        read.side_effect = [dict(ok=False, policy=True), dict(ok=True)]
        result = net.operate('song-apply', HOST, SPEAKER, True)
        self.assertTrue(result['song']['rules']['ok'])
        args = self.auth.call_args.args[0]
        self.assertIn('Songloft', args)
        self.assertIn('58091', args)
        self.assertNotIn('-Music', args)
        self.assertEqual(read.call_count, 2)
        net.operate('song-remove', '', '', False)
        self.assertEqual(self.auth.call_args.args[0][-2:], ['-Target', 'Songloft'])

    def test_song_rejects_different_peer_foreign_or_local_only_listener_and_legacy(self):
        read = self.setup_song()
        with self.assertRaises(net.NetworkError):
            net.operate('song-apply', HOST, '192.168.1.32', True)
        for ip, pid in [('127.0.0.1', 42), ('0.0.0.0', None)]:
            self.listeners.return_value = [SimpleNamespace(pid=pid, laddr=SimpleNamespace(ip=ip, port=58091))]
            with self.assertRaises(net.NetworkError):
                net.operate('song-apply', HOST, SPEAKER, True)
        self.listeners.return_value = [SimpleNamespace(pid=42, laddr=SimpleNamespace(ip=HOST, port=58091))]
        read.return_value = dict(ok=False, policy=True, legacy=True)
        with self.assertRaises(net.NetworkError):
            net.operate('song-apply', HOST, SPEAKER, True)
        read.return_value = dict(ok=True, policy=True, legacy=True)
        self.assertTrue(net.operate('song-apply', HOST, SPEAKER, True)['song']['rules']['ok'])
        self.auth.assert_not_called()

    def test_reject_foreign_network_special_addresses_and_injection(self):
        for value in [HOST, '10.0.0.1', '192.168.1.0', '192.168.1.255', '192.168.2.1', '8.8.8.8',
                      '0.0.0.0', '::1', '127.0.0.1', '192.168.1.01', '192.168.1.1/24', '1;echo', '']:
            with self.subTest(value=value), self.assertRaises(net.NetworkError):
                net.operate('apply', HOST, value, True)
        with self.assertRaises(net.NetworkError):
            net.validate(HOST, SPEAKER, CARDS + CARDS)
        with self.assertRaises(net.NetworkError):
            net.validate('192.168.1.2', SPEAKER, CARDS)
        self.rules.assert_not_called()
        self.auth.assert_not_called()

    def test_no_browser_program_or_command(self):
        for extra in [dict(program='other.exe'), dict(ports=[80]), dict(owner='other'), dict(action='Remove')]:
            with self.assertRaises(ValidationError):
                NetworkChange(host=HOST, speaker=SPEAKER, music=True, **extra)
        with self.assertRaises(net.NetworkError):
            net.command('other')

    def test_save_does_not_touch_unrelated_settings(self):
        self.assertTrue(net.operate('enable', HOST, SPEAKER, True)['changed'])
        expected = self.cfg | dict(speaker_ip=SPEAKER, speaker_lan=True, speaker_base_url='http://' + HOST + ':4400')
        self.assertEqual(m.settings(), expected)
        mark = m.RUN / 'pending-restart'
        self.assertTrue(mark.exists())
        self.assertFalse(net.operate('enable', HOST, SPEAKER, True)['changed'])
        self.assertTrue(net.operate('disable', '', '', False)['changed'])
        self.assertEqual(m.settings(), self.cfg | dict(speaker_ip=''))
        self.assertTrue(mark.exists())
        self.auth.assert_not_called()

    def test_failed_write_restores_pending_state(self):
        with patch.object(Path, 'replace', side_effect=OSError), self.assertRaises(OSError):
            net.operate('enable', HOST, SPEAKER, True)
        self.assertEqual(m.settings(), self.cfg)
        self.assertFalse((m.RUN / 'pending-restart').exists())

    def test_no_enable_if_unverified_or_music_changed(self):
        self.rules.return_value = dict(ok=False)
        for music in (True, False):
            with self.assertRaises(net.NetworkError):
                net.operate('enable', HOST, SPEAKER, music)
        self.assertEqual(m.settings(), self.cfg)
        self.auth.assert_not_called()

    def test_idempotent_and_read_only_legacy_rules(self):
        self.rules.return_value = dict(ok=True, legacy=True)
        for action in ('apply', 'check'):
            self.assertTrue(net.operate(action, HOST, SPEAKER, True)['rules']['ok'])
        self.rules.return_value = dict(ok=False, legacy=True, policy=True)
        with self.assertRaises(net.NetworkError):
            net.operate('apply', HOST, SPEAKER, True)
        self.auth.assert_not_called()

    def test_repair_requires_stopped_lan_and_private_policy(self):
        for policy in (True, False):
            self.rules.return_value = dict(ok=False, policy=policy)
            self.live.return_value['lan'] = policy
            with self.assertRaises(net.NetworkError):
                net.operate('apply', HOST, SPEAKER, True)
        self.auth.assert_not_called()

    def test_repair_rechecks_and_does_not_enable_lan(self):
        self.rules.side_effect = [dict(ok=False, policy=True), dict(ok=False)]
        self.assertFalse(net.operate('apply', HOST, SPEAKER, True)['rules']['ok'])
        self.assertEqual(self.auth.call_count, 1)
        self.assertIn('Apply', self.auth.call_args.args[0])
        self.assertEqual(m.settings(), self.cfg)

    def test_cancelled_authorization_leaves_settings_unchanged(self):
        self.rules.return_value = dict(ok=False, policy=True)
        self.auth.side_effect = net.NetworkError('cancelled')
        with self.assertRaisesRegex(net.NetworkError, 'cancelled'):
            net.operate('apply', HOST, SPEAKER, True)
        self.assertEqual(m.settings(), self.cfg)

    def test_removal_requires_disabled_and_no_lan_listener(self):
        self.live.return_value['music'] = True
        with self.assertRaises(net.NetworkError):
            net.operate('remove', '', '', False)
        self.live.return_value['music'] = False
        net.operate('enable', HOST, SPEAKER, True)
        with self.assertRaises(net.NetworkError):
            net.operate('remove', '', '', False)
        net.operate('disable', '', '', True)
        self.assertTrue(net.operate('remove', '', '', False)['removed'])
        self.auth.assert_called_once()
        args = self.auth.call_args.args[0]
        self.assertIn('Remove', args)
        self.assertNotIn('-Program', args)

    def test_check_before_restart_and_legacy_compatibility(self):
        net.preflight(self.cfg | dict(speaker_lan=True))
        self.rules.assert_not_called()
        net.operate('enable', HOST, SPEAKER, True)
        self.rules.return_value = dict(ok=False)
        with patch.object(m, 'stop') as stop, self.assertRaises(net.NetworkError):
            m.run_action('bridge-restart', prerequisite=False)
        stop.assert_not_called()
        self.assertFalse((m.RUN / 'manual-stop').exists())

    def test_no_music_uses_single_port_plan(self):
        self.file.write_text(json.dumps(self.cfg | dict(songloft=False)))
        self.rules.side_effect = [dict(ok=False, policy=True), dict(ok=True)]
        self.assertTrue(net.operate('apply', HOST, SPEAKER, False)['rules']['ok'])
        self.assertEqual(self.auth.call_args.args[0][-2:], ['-Music', '0'])


if __name__ == '__main__':
    unittest.main()
