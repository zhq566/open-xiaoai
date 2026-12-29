"""Opt-in integration check. Interrupts voice services, leaves the three services running."""
import time

import requests
import manage as m
from center import URL
from center.options import paths


def run():
    session = requests.Session()
    session.trust_env = False
    def state():
        r = session.get(URL + '/api/status', timeout=15)
        r.raise_for_status()
        return r.json()

    def control(action, expected):
        response = session.post(URL + '/api/services/' + action, json={}, headers=headers, timeout=5)
        response.raise_for_status()
        end = time.monotonic() + 480
        while time.monotonic() < end:
            data = state()
            if not data['busy'] and [r['state'] for r in data['rows']] == expected:
                print('PASS', action, expected, flush=True)
                return
            if not data['busy'] and data['failed']:
                raise SystemExit('Service operation failed: ' + action)
            time.sleep(1)
        raise SystemExit('Timed out: ' + action)

    data = state()
    ready = ['ready'] * 3
    if (data['busy'] or data['pending'] or data['peer'] or data['music'].get('playing')
            or [r['state'] for r in data['rows']] != ready):
        raise SystemExit('Requires idle services, no speaker attached, no pending configuration.')
    initial = {p: p.stat().st_mtime_ns for p in paths() if p.exists()}
    headers = {'Origin': URL, 'X-Panel': session.get(URL + '/api/config', timeout=5).json()['nonce']}
    original = [m.process(n).pid for n in m.PORTS]
    control('bridge-restart', ready)
    current = [m.process(n).pid for n in m.PORTS]
    assert original[:2] == current[:2] and original[2] != current[2]
    control('stop', ['stopped'] * 3)
    assert state()['paused']
    control('start', ready)
    assert not state()['paused']
    control('restart', ready)
    assert all(p.stat().st_mtime_ns == stamp for p, stamp in initial.items())
    print('PASS config files untouched and management center remained reachable')


if __name__ == '__main__':
    import sys
    if sys.argv[1:] != ['--restart-services']:
        raise SystemExit('Explicit --restart-services required; this test interrupts services.')
    run()
