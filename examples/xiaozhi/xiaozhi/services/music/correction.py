"""Bounded voice-only recovery. A suggestion is never a playback instruction."""
from functools import lru_cache
import re

from pypinyin import lazy_pinyin

from .catalogue_match import SPECIAL, version_info
from .library import normalize


@lru_cache(maxsize=4096)
def syllables(title):
    return tuple(lazy_pinyin(title))


def near(a, b):
    """One small final/initial difference, at most two for longer names."""
    if len(a) != len(b) or not 3 <= len(a) <= 18:
        return False
    differences = 0
    for x, y in zip(syllables(a), syllables(b), strict=True):
        if x == y:
            continue
        differences += 1
        if differences > (2 if len(a) >= 4 else 1):
            return False
        if re.sub(r'^([zcs])h', r'\1', x) == re.sub(r'^([zcs])h', r'\1', y):
            continue
        if x.removesuffix('g') == y.removesuffix('g'):
            continue
        # Short finals including sha/shang, pa/pai and sha/she.
        initial = re.match(r'zh|ch|sh|[bpmfdtnlgkhjqxrzcsyw]', x)
        if not initial or not y.startswith(initial[0]):
            return False
        s, t = x[initial.end():], y[initial.end():]
        if not (s and t and (s.startswith(t) or t.startswith(s) or len(s) == len(t) == 1)):
            return False
    return differences > 0


def plain(text):
    return bool(re.fullmatch('[一-鿿]{3,18}', text) and version_info(text)[1] == 'plain'
                and not re.search('密码|验证码|令牌|密钥|手机|地址|身份证|账号|隐私|银行卡|关机|暂停|停止', text))


def split(query):
    singer, sep, title = query.partition('的')
    if sep and singer and len(title) >= 2:
        return singer + sep, title
    return '', query


def compatible_artist(query, title, artist, library):
    """Keep named artists; allow phonetic correction of unknown names and transliteration."""
    from .intent import SOUNDTRACK
    prefix, _ = split(query)
    if not prefix or SOUNDTRACK.search(query):
        return True
    named = normalize(prefix[:-1].removesuffix('唱'))
    other = normalize(artist)
    if named == other:
        return True
    if library.find(named, shuffle=lambda _: None).method == 'artist':
        return False
    # Some song titles themselves contain 的, without an artist qualifier.
    if normalize(title) == normalize(query):
        return True
    if not named or not other:
        return False
    cross_language = bool(re.search('[a-z]', named)) != bool(re.search('[a-z]', other))
    return cross_language or syllables(named) == syllables(other) or near(named, other)


def rewrite(query, aliases):
    if SPECIAL.search(query) or version_info(query)[1] != 'plain':
        return query
    prefix, title = split(query)
    return aliases.get(query, prefix + aliases.get(title, title))


def suggestions(index, query):
    """Use only a known artist prefix and whole plain Chinese titles."""
    prefix, title = split(query)
    if not plain(title):
        return set()
    candidates = index.artists.get(prefix[:-1], ()) if prefix else index.tracks
    result = set()
    for track in candidates:
        name = normalize(track.title)
        if len(name) == len(title) and version_info(track.title)[1] == 'plain' and plain(name) and near(title, name):
            result.add(prefix + name)
            if len(result) > 1:
                break
    return result


def followup_query(text, previous, library, *, home_only=False):
    """Never send an arbitrary fragment of conversation to a search plugin."""
    if not re.fullmatch('[一-鿿a-zA-Z0-9]{2,40}', text):
        return ''
    if re.search('密码|验证码|令牌|密钥|手机|地址|身份证|账号|银行卡|[0-9]{5}|关机|暂停|停止|退出|天气|取消|不要', text):
        return ''
    prefix, title = split(previous)
    platform = re.fullmatch(r'(?:在|用|去|是)?网易云(?:音乐)?(?:的|里|上)?(?:找|搜|搜索)?(.*)', text)
    if platform:
        text = platform[1] or previous
    if text.startswith(('歌手是', '歌手叫')):
        text = text[3:]
        return text + '的' + title if text else ''
    if text.startswith(('歌名是', '歌名叫', '我说的是')):
        return text[4:] if text.startswith('我说的是') else text[3:]
    if text.endswith('唱的') and len(text) > 2:
        return text[:-2] + '的' + title
    known = library.find(text, shuffle=lambda _: None, home_only=home_only)
    if known.method == 'artist':
        return text + '的' + title
    if known.kind in ('track', 'metadata', 'ambiguous') or platform or text in library.corrections:
        return text
    if plain(text) and plain(title) and (near(text, title) or syllables(text) == syllables(title)):
        return prefix + text
    return ''
