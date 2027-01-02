"""Conservative title/version matching. Never open files or follow a catalogue path."""
from collections import defaultdict
from pathlib import PureWindowsPath
import re
import unicodedata

from .library import Found, TRACK_NUMBER, normalize, pinyin

# Recognize whole version markers, not a substring of a song like 'Alive'.
LIVE = re.compile(r'(?<![a-z])(?:live版?|现场版?|演唱会版?)$', re.I)
SUFFIX = re.compile(r'(?:[\s(（\[【\-–—]+|(?<=[\u4e00-\u9fff]))'
                    r'(?P<version>live版?|现场版?|演唱会版?|录音室版|原版)[\s)）\]】]*$', re.I)
SPECIAL = re.compile(r'伴奏|翻唱|纯音乐|串烧|混音|改编|剪辑|加速|慢速|降调|升调|电音|合唱版|片段|铃声|'
                     r'cover|remix|instrumental|karaoke|medley|mashup|demo|dj|伴唱|无人声|消音', re.I)
STUDIO = ('录音室版', '原版')


def key(text):
    return LIVE.sub('live', normalize(text))


def version_info(title):
    text = unicodedata.normalize('NFKC', title).strip()
    if SPECIAL.search(text):
        return title, 'special'
    match = SUFFIX.search(text)
    if match and normalize(text[:match.start()]):
        base = text[:match.start()].strip()
        return base, 'studio' if match['version'] in STUDIO else 'live'
    return title, 'plain'


def file_alias(row, artists):
    # Only a leaf with an independently confirmed artist. No directories, URLs or
    # file names are returned in diagnostics, and aliases cannot change the media ID.
    path = row.get('file_path')
    if not isinstance(path, str) or '://' in path or not path.isprintable():
        return []
    leaf = PureWindowsPath(path)
    if leaf.suffix.lower().lstrip('.') != (row.get('format') or '').lower().lstrip('.'):
        return []
    stem = TRACK_NUMBER.sub('', leaf.stem).strip()
    stem = re.sub(r'\s*[(（\[【](?:无损|高品质|高音质|flac|sq|hq|hi-res|\d{2,3}kbps)[)）\]】]$', '', stem, flags=re.I)
    if not stem or len(stem) > 150 or SPECIAL.search(stem) or re.search(r'[@=?#%]', stem):
        return []
    names = {normalize(name) for name in artists}
    for sep in re.finditer(r'\s*[-–—_]\s*', stem):
        left, right = stem[:sep.start()], stem[sep.end():]
        for artist, title in ((left, right), (right, left)):
            if normalize(artist) in names and 2 <= len(normalize(title)) <= 80:
                return [title]
    return []


def keys(title, artists):
    result = {title}
    for name in artists:
        result.update((name + title, name + '的' + title, name + '唱的' + title, title + name))
    return result


def choice_notice(choices, *, selectable=False):
    """Speak common metadata once; never invent a version from a platform ID."""
    shown = choices[:3]
    numbers = ('第一个', '第二个', '第三个')[:len(shown)]
    labels = [t.label() for t in shown]
    albums = [a.strip()[:14] if a and a.isprintable() and '://' not in a else ''
              for a in (t.album for t in shown)]
    common = len(set(labels)) == 1
    prefix = (labels[0] + '，' if common else '') + '找到多个版本'
    if len(choices) > len(shown):
        prefix += '，先列前三个'
    if common and len(set(albums)) == 1:
        message = prefix + ('，专辑信息相同。' if albums[0] else '，没有专辑信息。')
        if selectable:
            return message + '请选' + '、'.join(numbers[:-1]) + '或' + numbers[-1] + '。'
    else:
        details = []
        for number, label, album in zip(numbers, labels, albums):
            detail = '' if common else label
            if album and labels.count(label) > 1:
                detail += f'《{album}》'
            details.append(number + (detail or '专辑未知'))
        message = prefix + '：' + '，'.join(details) + '。'
    if selectable:
        return message + '播放第几个？'
    return message + '请补充歌手或完整歌名。'


class Index:
    def __init__(self, tracks, names, aliases=None):
        self.tracks = tracks
        self.exact = defaultdict(list)
        self.phonetic = defaultdict(list)
        self.artists = defaultdict(list)
        self.studio = defaultdict(list)
        self.version = defaultdict(list)
        self.filename = defaultdict(list)
        self.base_phonetic = defaultdict(list)
        self.titles = defaultdict(set)
        self.bases = defaultdict(set)
        self.completions = {}
        for track in tracks:
            artists = {normalize(name) for name in names(track) if normalize(name)}
            for artist in artists:
                self.artists[artist].append(track)
            full = keys(key(track.title), artists)
            for term in full:
                self.exact[term].append(track)
            for term in {pinyin(k) for k in full}:
                self.phonetic[term].append(track)
            base, version = version_info(track.title)
            self.titles[key(base)].add(track.id)
            # Only one missing final character, only plain home titles. None
            # marks competing titles; lookup still checks artist ambiguity.
            if (track.source in ('local', 'dav') and version == 'plain'
                    and re.fullmatch('[一-鿿]{3,5}', base)):
                prefix = base[:-1]
                if self.completions.setdefault(prefix, base) != base:
                    self.completions[prefix] = None
            for term in keys(key(base), artists):
                self.bases[term].add(track.id)
            if version == 'special' or not artists:
                continue
            if version != 'plain':
                terms = keys(key(base), artists)
                # A bare online title isn't enough to infer a particular singer's live recording.
                if track.source in ('netease', 'netease_live'):
                    terms.discard(key(base))
                index = self.studio if version == 'studio' else self.version
                for term in terms:
                    index[term].append(track)
                for term in {pinyin(k) for k in terms}:
                    self.base_phonetic[term].append(track)
            for alias in (aliases or {}).get(track.id, ()):
                candidate, variant = version_info(alias)
                if variant != 'plain' or key(candidate) == key(base):
                    continue
                # A conflicting tag can only be overridden by an exact singer + filename pair.
                for term in keys(key(candidate), artists) - {key(candidate)}:
                    self.filename[term].append(track)

    def lookup(self, term, shuffle):
        if term in self.exact:
            return self.select(self.exact[term], 'exact', 1.0)
        if term in self.artists:
            queue = list(self.artists[term])
            shuffle(queue)
            return Found('artist', queue, artist=queue[0].artist, score=1.0, method='artist', candidates=len(queue))
        explicit = bool(LIVE.search(term) or term.endswith(STUDIO) or SPECIAL.search(term))
        if not explicit:
            if term in self.studio:
                return self.select(self.studio[term], 'studio', 0.98)
            if term in self.version:
                return self.select(self.version[term], 'version', 0.98)
            if term in self.filename:
                return self.select(self.filename[term], 'filename', 0.98)
        sound = pinyin(term)
        if sound in self.phonetic:
            return self.select(self.phonetic[sound], 'phonetic', 0.97)
        if not explicit and sound in self.base_phonetic:
            return self.select(self.base_phonetic[sound], 'phonetic_version', 0.96)
        base = LIVE.sub('', term)
        for suffix in STUDIO:
            base = base.removesuffix(suffix)
        if base in self.bases:
            return Found('none', reason='version', candidates=len(self.bases[base]))
        # Report an exact title with a different artist, but never play it.
        if '的' in base:
            title = base.split('的', 1)[1]
            if title in self.titles:
                return Found('none', reason='artist', candidates=len(self.titles[title]))
        return Found('none')

    @staticmethod
    def select(matches, method, score):
        # Equivalent copies keep the source/format order established by scan().
        choices = {}
        for track in matches:
            identity = (normalize(track.title), tuple(map(normalize, track.artists)))
            # Same label is not proof that distinct platform recordings are interchangeable.
            if track.source == 'netease_live':
                identity += ((track.speaker_track or {}).get('id', track.id),)
            if method in ('version', 'studio', 'phonetic_version', 'filename') or version_info(track.title)[1] == 'live':
                identity += (normalize(track.album),)
            choices.setdefault(identity, track)
        if len(choices) > 1:
            options = tuple(choices.values())
            return Found('ambiguous', notice=choice_notice(options), choices=options,
                         candidates=len(options), method=method)
        track = next(iter(choices.values()))
        return Found('track', [track], artist=track.artist, title=track.title, score=score,
                     source=track.source, method=method, candidates=1)
