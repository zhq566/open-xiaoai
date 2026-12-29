"""Opt-in Songloft metadata smoke test. From examples/xiaozhi: python -m tests.songloft_smoke

No speaker, playback, plugin actions or writes. Never print credentials, URLs,
server error bodies, track names or playlist names. Only use an operator-provided
instance root, not a destination discovered from the network or the library.
"""
import os
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import requests

from xiaozhi.services.music.library import normalize
from xiaozhi.services.music.player import MusicSettings
from xiaozhi.services.music.songloft import NETEASE, SongloftLibrary, _key


def configure():
    # Read only the specified keys; don't evaluate shell expressions or expand variables.
    env_file = Path(__file__).resolve().parents[3] / 'deploy' / 'xiaozhi' / '.env'
    if env_file.is_file():
        for line in env_file.read_text(encoding='utf-8-sig').splitlines():
            key, sep, value = line.partition('=')
            key = key.strip()
            if sep and key in ('SONGLOFT_URL', 'SONGLOFT_TOKEN', 'SONGLOFT_DAV_PLUGIN'):
                os.environ.setdefault(key, value.strip().strip('"\''))
    url = os.getenv('SONGLOFT_URL', '').strip().rstrip('/')
    if not url or not os.getenv('SONGLOFT_TOKEN', '').strip():
        raise ValueError('missing configuration')
    parts = urlsplit(url)
    if (parts.scheme not in ('https', 'http') or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or parts.path.endswith('/api/v1')):
        raise ValueError('invalid configuration')
    return MusicSettings(backend='songloft', songloft_url=url, songloft_netease_metadata=True,
                         songloft_dav_plugin=os.getenv('SONGLOFT_DAV_PLUGIN', '').strip())


def check(settings):
    library = SongloftLibrary(settings)
    root = settings.songloft_url.rstrip('/') + '/api/v1'
    with requests.Session() as session:
        session.trust_env = False

        def read(path, authenticated=False, **params):
            headers = {}
            if authenticated:
                headers['Authorization'] = 'Bearer ' + os.environ['SONGLOFT_TOKEN'].strip()
            with session.get(root + path, headers=headers, params=params, allow_redirects=False,
                             timeout=(4, 15)) as response:
                if response.status_code != 200:
                    print('FAIL', path.split('/')[1], 'HTTP', response.status_code)
                    raise ValueError('HTTP error')
                return response.json()

        if read('/health').get('status') != 'ok':
            raise ValueError('health')
        print('PASS health')
        version = read('/version')['version']
        print('PASS version', version if re.fullmatch(r'v?\d+\.\d+\.\d+', version) else 'custom')
        playlists = read('/playlists', True, limit=1)
        if type(playlists['total']) is not int or not isinstance(playlists['playlists'] or [], list):
            raise ValueError('playlist schema')
        print('PASS authenticated playlists, total:', playlists['total'])
        first = read('/songs', True, type='local,remote', limit=1, after='')
        if not isinstance(first['has_more'], bool):
            raise ValueError('pagination schema')
        if first['has_more']:
            cursor = first['next_cursor']
            if not cursor:
                raise ValueError('missing cursor')
            second = read('/songs', True, type='local,remote', limit=1, after=cursor)
            if first['songs'][0]['id'] == second['songs'][0]['id']:
                raise ValueError('cursor did not advance')
            print('PASS cursor advances')
        else:
            print('SKIP second page: fewer than two rows')
        if first['songs']:
            item = first['songs'][0]
            if type(item['id']) is not int:
                raise ValueError('invalid song id')
            detail = read('/songs/' + str(item['id']), True)
            if any(detail.get(k) != item.get(k) for k in ('id', 'type', 'plugin_entry_path', 'title')):
                raise ValueError('list vs detail')
            print('PASS song details')
        else:
            print('SKIP details: no visible songs')

    counts = Counter()
    exclusions = Counter()
    seen = set()
    original_rows = library.client.rows

    def counted_rows(include_remote):
        for row in original_rows(include_remote):
            if row['id'] in seen:
                raise ValueError('duplicate ID in paginated catalogue')
            seen.add(row['id'])
            entry = row.get('plugin_entry_path')
            if row['type'] == 'local':
                fmt = (row.get('format') or '').lower().lstrip('.')
                if row.get('is_video') or entry or not normalize(row.get('title')):
                    exclusions['video/plugin/missing title'] += 1
                elif fmt not in library.formats:
                    label = fmt if fmt in ('ogg', 'aac', 'wma', 'ape', 'opus', 'aiff', 'dsf') else 'other'
                    exclusions[label if fmt else 'unknown'] += 1
            key = 'local' if row['type'] == 'local' else (
                'netease' if entry == NETEASE else 'dav' if entry in ('dav', 'webdav', 'wendav') else 'other')
            counts[key] += 1
            yield row

    library.client.rows = counted_rows
    print('Checking bridge catalogue sync ...', flush=True)
    total = library.scan()
    print('PASS sync: rows by source', dict(counts), 'home indexed:', total,
          'NetEase metadata indexed:', library.online_count)
    print('Unique rows:', len(seen), 'local exclusions:', dict(exclusions))

    def check_matches(tracks, home):
        kinds = Counter()
        for track in tracks:
            query = track.artist + '的' + track.title if track.artist else track.title
            result = library.find(query)
            kinds[result.kind] += 1
            if result.kind == 'ambiguous':
                continue
            if not home and result.kind == 'unsupported':
                continue
            if result.kind not in (('track',) if home else ('track', 'metadata')) or not result.tracks:
                raise ValueError('unexpected match type')
            selected = result.tracks[0]
            if result.kind == 'track' and selected.source not in ('local', 'dav'):
                raise ValueError('non-home track in playback result')
            if result.kind == 'metadata' and (selected.source != 'netease' or not result.notice):
                raise ValueError('unexpected metadata match')
            if (_key(selected.title) != _key(track.title) or
                    track.artist and normalize(track.artist) not in map(normalize, selected.artists)):
                raise ValueError('artist or title mismatch')
        return dict(kinds)

    if library.tracks:
        if any(t.source not in ('local', 'dav') for t in library.find('').tracks):
            raise ValueError('non-home track in shuffle queue')
        print('PASS home lookup (artist+title):', check_matches(library.tracks, True))
    else:
        print('SKIP home lookup: no supported home tracks')
    if not library.online_count:
        print('SKIP NetEase: no matching synced metadata visible')
    else:
        sample = library._online.tracks[:100]
        results = Counter(library.find(track.title).kind for track in sample)
        print('Title-only match distribution:', dict(results))
        print('PASS synced metadata lookup sample (artist+title):', check_matches(sample, False))


if __name__ == '__main__':
    try:
        settings = configure()
    except (OSError, ValueError):
        sys.exit('NOT RUN: check SONGLOFT_URL and SONGLOFT_TOKEN in the environment or deploy/xiaozhi/.env')
    try:
        check(settings)
    except Exception as error:
        sys.exit('FAIL: ' + type(error).__name__ + ' (private response details suppressed)')
