"""Typed, write-only credential updates for the local control panel."""
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values, set_key
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
import requests

import manage as m


class Problem(Exception):
    """Only fixed, user-facing messages belong here."""


class Options(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    model: str = Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}$')
    songloft: bool
    netease_metadata: bool
    netease_live_search: bool
    auto_recover: bool = False
    keywords: list[str] = Field(default_factory=list, max_length=16)
    wake_timeout: int = Field(default=20, ge=5, le=120)
    asr_threads: int = Field(default=2, ge=1, le=16)
    vad_threshold: float = Field(default=.1, ge=.01, le=.99)
    output: Literal['native_xiaomi', 'edge'] = 'native_xiaomi'

    @field_validator('keywords')
    @classmethod
    def words(cls, values):
        words = list(dict.fromkeys(' '.join(v.lower().split()) for v in values))
        if any(not re.fullmatch(r'[a-z一-鿿 ]{2,24}', w) for w in words):
            raise ValueError('invalid wake word')
        return words


class Change(Options):
    url: str = Field(max_length=512)
    token: SecretStr = SecretStr('')
    key: SecretStr = SecretStr('')


def root_url(value):
    value = value.strip().rstrip('/')
    if not value:
        return ''
    try:
        parts = urlsplit(value)
        if (parts.scheme in ('http', 'https') and parts.hostname and parts.username is None
                and not parts.query and not parts.fragment and parts.port != 0
                and not value.endswith('/api/v1') and not re.search(r'[\\\s\x00-\x1f]', value)):
            return value
    except ValueError:
        pass
    raise Problem('请填写不含凭据、参数和 /api/v1 的 Songloft 根地址。')


def paths():
    return m.HERE / '.env', m.DEPLOY / 'xiaozhi/.env', m.HERE / 'settings.local.json'


def values():
    ai, song, _ = paths()
    def get(path):
        return dotenv_values(path, encoding='utf-8-sig', interpolate=False)
    def read(source, name):
        return (os.getenv(name) or source.get(name) or '').strip()
    data = get(song)
    return (root_url(read(data, 'SONGLOFT_URL')), read(data, 'SONGLOFT_TOKEN'),
            read(get(ai), 'DEEPSEEK_API_KEY'))


def current(cfg):
    return Options.model_validate({k: cfg[k] for k in Options.model_fields if k in cfg})


def public():
    cfg = m.settings()
    url, token, key = values()
    return dict(**current(cfg).model_dump(), url=url, has_token=bool(token), has_key=bool(key),
                speaker_lan=cfg['speaker_lan'], pending=(m.RUN / 'pending-restart').exists())


def save(change):
    cfg = m.settings()
    old, _, _ = values()
    url = root_url(change.url)
    token = change.token.get_secret_value().strip()
    key = change.key.get_secret_value().strip()
    if any(s and not re.fullmatch(r'[!-~]{1,4096}', s) for s in (token, key)):
        raise Problem('凭据不可包含空格、换行或非 ASCII 字符。')
    if url != old and not (url and token):
        raise Problem('更换 Songloft 地址必须同时填写新令牌。')
    if ((url != old and os.getenv('SONGLOFT_URL')) or (token and os.getenv('SONGLOFT_TOKEN'))
            or (key and os.getenv('DEEPSEEK_API_KEY'))):
        raise Problem('该项由系统环境变量覆盖，请先在 Windows 中修改。')
    update = change.model_dump(include=set(Options.model_fields))
    if update['netease_live_search']:
        update['netease_metadata'] = True
    before = current(cfg).model_dump()
    restart = bool(key or token or any(before[k] != v for k, v in update.items() if k != 'auto_recover'))
    ai, song, settings = paths()
    edits = {settings: {**cfg, **update}}
    if token:
        edits[song] = {'SONGLOFT_URL': url, 'SONGLOFT_TOKEN': token}
    if key:
        edits[ai] = {'DEEPSEEK_API_KEY': key}
    # Stage only inside ignored storage, preserve unrelated dotenv entries and roll back on I/O errors.
    with TemporaryDirectory(dir=m.RUN) as temp:
        pending, originals = {}, {}
        for idx, (path, fields) in enumerate(edits.items()):
            tmp = Path(temp) / str(idx)
            originals[path] = path.read_bytes() if path.exists() else None
            if path == settings:
                tmp.write_text(json.dumps(fields, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
            else:
                tmp.write_text((originals[path] or b'').decode('utf-8-sig'), encoding='utf8')
                for name, value in fields.items():
                    set_key(str(tmp), name, value)
                check = dotenv_values(tmp, interpolate=False)
                if any(check.get(k) != v for k, v in fields.items()):
                    raise Problem('无法安全写入凭据，请改用本地配置文件。')
            pending[path] = tmp
        replaced = []
        try:
            for path, tmp in pending.items():
                tmp.replace(path)
                replaced.append(path)
            if restart:
                (m.RUN / 'pending-restart').touch()
        except OSError:
            for path in reversed(replaced):
                if originals[path] is None:
                    path.unlink(missing_ok=True)
                else:
                    pending[path].write_bytes(originals[path])
                    pending[path].replace(path)
            raise
    return public()


def request(url, bearer='', timeout=4):
    with requests.Session() as session:
        session.trust_env = False
        headers = {'Authorization': 'Bearer ' + bearer} if bearer else {}
        with session.get(url, headers=headers, allow_redirects=False, timeout=(2, timeout)) as response:
            if response.status_code in (401, 403):
                raise Problem('认证失败，请核对已保存的凭据。')
            if response.status_code != 200:
                raise Problem(f'服务返回 HTTP {response.status_code}。')
            return response.json()


def check(kind):
    url, token, key = values()
    if kind == 'songloft':
        if not url or not token:
            raise Problem('请先保存 Songloft 地址与令牌。')
        data = request(url + '/api/v1/songs?type=local&limit=1&after=', token)
        if not isinstance(data, dict) or 'songs' not in data:
            raise Problem('未收到有效的曲库响应。')
        return '曲库认证成功'
    if not key:
        raise Problem('尚未配置 DeepSeek 密钥。')
    data = request('https://api.deepseek.com/models', key, timeout=8)
    if not isinstance(data, dict) or not isinstance(data.get('data'), list):
        raise Problem('模型列表响应异常。')
    return ('密钥有效，模型在列表中' if any(x.get('id') == m.settings()['model'] for x in data['data'])
            else '密钥有效，但列表中未找到所选模型')
