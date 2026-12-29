"""Typed, write-only credential updates for the local control panel."""
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values, set_key
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
import requests

import manage as m
import songloft_host as local
import voice_route
from music_options import DEFAULT_CORRECTIONS


# Only expose these two lists from the same project defaults used by the bridge.
def _word_defaults():
    path = m.DEPLOY.parent / 'examples/xiaozhi/config.py'
    wakeup = runpy.run_path(str(path))['APP_CONFIG']['wakeup']
    return {key: wakeup[key] for key in ('keywords', 'exit_words')}


WORD_DEFAULTS = _word_defaults()


class Problem(Exception):
    """Only fixed, user-facing messages belong here."""


class ModelSettings(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    model_provider: Literal['deepseek', 'openai_compatible']
    model_base_url: str = Field(default='', max_length=512)
    model: str = Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,159}$')

    @model_validator(mode='after')
    def provider(self):
        if self.model_provider == 'deepseek':
            if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}', self.model):
                raise ValueError('invalid DeepSeek model')
            self.model_base_url = ''
        else:
            self.model_base_url = m.model_endpoint(self.model_dump(include=set(ModelSettings.model_fields)))[0]
        return self


class ModelCheck(ModelSettings):
    key: SecretStr = SecretStr('')


class Options(ModelSettings):
    model_provider: Literal['deepseek', 'openai_compatible'] = 'deepseek'
    voice_mode: Literal['local', 'official', 'custom'] = 'local'
    voice_ws: str = Field(default='', max_length=512)
    voice_ota: str = Field(default='', max_length=512)
    voice_device: str = Field(default='', pattern=r'^(?:([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2})?$')
    songloft: bool
    netease_metadata: bool
    netease_live_search: bool
    netease_speaker_cast: bool = False
    title_corrections: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_CORRECTIONS), max_length=40)
    music_model_help: bool = False
    music_attenuation: int = Field(default=10, ge=0, le=24)
    auto_recover: bool = False
    songloft_autostart: bool = False
    songloft_recover: bool = False
    keywords: list[str] = Field(default_factory=lambda: list(WORD_DEFAULTS['keywords']), min_length=1, max_length=16)
    exit_words: list[str] = Field(default_factory=list, max_length=16)
    wake_threshold: float | None = Field(default=None, ge=.01, le=.99)
    wake_timeout: int = Field(default=20, ge=5, le=120)
    asr_threads: int = Field(default=2, ge=1, le=16)
    vad_threshold: float = Field(default=.1, ge=.01, le=.99)
    output: Literal['native_xiaomi', 'edge'] = 'native_xiaomi'

    @model_validator(mode='after')
    def voice(self):
        if self.voice_mode == 'custom' or self.voice_ws:
            voice_route.validate_url(self.voice_ws)
        if self.voice_ota:
            voice_route.validate_url(self.voice_ota, ota=True)
        return self

    @field_validator('title_corrections')
    @classmethod
    def corrections(cls, pairs):
        result = {}
        for raw, target in pairs.items():
            a, b = (re.sub(r' +', '', v.lower()) for v in (raw, target))
            if any(not re.fullmatch(r'[一-鿿a-z0-9]{2,32}', v) or re.search(r'\d{5}|密码|验证码|密钥|令牌', v)
                   for v in (a, b)) or a in result:
                raise ValueError('invalid song correction')
            result[a] = b
        if result.keys() & set(result.values()):
            raise ValueError('chained correction')
        return result

    @field_validator('keywords', 'exit_words')
    @classmethod
    def words(cls, values):
        words = list(dict.fromkeys(' '.join(v.lower().split()) for v in values))
        if any(not re.fullmatch(r'[a-z一-鿿 ]{2,24}', w) for w in words):
            raise ValueError('invalid wake word')
        return words


class Change(Options):
    script_choice: str = Field(default='', max_length=80)
    voice_token: SecretStr = SecretStr('')
    clear_voice_token: bool = False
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


def values(cfg=None):
    _, song, _ = paths()
    def get(path):
        return dotenv_values(path, encoding='utf-8-sig', interpolate=False)
    def read(source, name):
        return (os.getenv(name) or source.get(name) or '').strip()
    data = get(song)
    return (root_url(read(data, 'SONGLOFT_URL')), read(data, 'SONGLOFT_TOKEN'),
            m.model_key(m.settings() if cfg is None else cfg))


def current(cfg):
    fields = {k: cfg[k] for k in Options.model_fields if k in cfg}
    if fields.get('keywords') == []:  # Legacy settings used [] to mean project defaults.
        del fields['keywords']
    return Options.model_validate(fields)


def public():
    cfg = m.settings()
    url, token, key = values(cfg)
    custom = dict(cfg, voice_mode='custom')
    return dict(**current(cfg).model_dump(), url=url, has_token=bool(token), has_key=bool(key),
                has_voice_token=bool(cfg.get('voice_ws') and voice_route.credential(custom, m.HERE)),
                official_ws=voice_route.OFFICIAL, official_ota=voice_route.OFFICIAL_OTA, local_ws=voice_route.LOCAL,
                songloft_script=cfg.get('songloft_script', ''), word_defaults=WORD_DEFAULTS,
                speaker_lan=cfg['speaker_lan'], pending=(m.RUN / 'pending-restart').exists())


def credential(secret):
    value = secret.get_secret_value().strip()
    if value and not re.fullmatch(r'[!-~]{1,4096}', value):
        raise Problem('凭据不可包含空格、换行或非 ASCII 字符。')
    return value


def save(change):
    cfg = m.settings()
    old, _, _ = values(cfg)
    if change.script_choice:
        from .script_picker import selected
        cfg['songloft_script'] = selected(change.script_choice)
    url = root_url(change.url)
    token = credential(change.token)
    key = credential(change.key)
    voice_token = credential(change.voice_token)
    if url != old and not (url and token):
        raise Problem('更换 Songloft 地址必须同时填写新令牌。')
    if ((url != old and os.getenv('SONGLOFT_URL')) or (token and os.getenv('SONGLOFT_TOKEN'))
            or (key and change.model_provider == 'deepseek' and os.getenv('DEEPSEEK_API_KEY'))):
        raise Problem('该项由系统环境变量覆盖，请先在 Windows 中修改。')
    before = current(cfg).model_dump()
    # Older tabs may not know new fields. Only change explicitly submitted options.
    update = before | change.model_dump(include=set(Options.model_fields), exclude_unset=True)
    if update['voice_mode'] != 'custom':
        if voice_token or change.clear_voice_token:
            raise Problem('只能在自定义小智模式下修改访问令牌。')
        for name in ('voice_ws', 'voice_ota', 'voice_device'):
            update[name] = before[name]
    if voice_token and change.clear_voice_token:
        raise Problem('不能同时填写和清除小智访问令牌。')
    if change.model_provider != before['model_provider'] and 'model_provider' not in change.model_fields_set:
        raise Problem('模型设置已更改，请刷新管理页面。')
    update['model_base_url'] = change.model_base_url
    compatible = update['model_provider'] == 'openai_compatible'
    if compatible:
        base, loopback = m.model_endpoint(update)
        if not loopback and not key and (base != before['model_base_url'] or not m.model_key(update)):
            raise Problem('首次使用或更换兼容服务地址时，请填写该服务的 API 密钥。')
    if update['netease_live_search']:
        update['netease_metadata'] = True
    if not (update['songloft'] and update['netease_live_search'] and update['voice_mode'] == 'local'):
        update['netease_speaker_cast'] = False
    if url != old and update['netease_speaker_cast']:
        raise Problem('更换曲库地址时请先关闭音箱投放，保存并检查新服务的音箱后再启用。')
    if not update['songloft']:
        update['songloft_autostart'] = False
    if update['songloft_autostart']:
        try:
            local.trusted_script(cfg)
            local.local_port(url)
        except local.StartupError as exc:
            raise Problem(str(exc)) from None
    else:
        update['songloft_recover'] = False
    immediate = {'auto_recover', 'songloft_autostart', 'songloft_recover'}
    restart = bool(key or token or voice_token or change.clear_voice_token
                   or any(before[k] != v for k, v in update.items() if k not in immediate))
    ai, song, settings = paths()
    edits = {settings: {**cfg, **update}}
    if token:
        edits[song] = {'SONGLOFT_URL': url, 'SONGLOFT_TOKEN': token}
    if compatible and (key or base != before['model_base_url']):
        edits[ai] = {'XIAOAI_OPENAI_BASE_URL': base, 'XIAOAI_OPENAI_API_KEY': key}
    elif key:
        edits[ai] = {'DEEPSEEK_API_KEY': key}
    if voice_token or change.clear_voice_token or update['voice_ws'] != before['voice_ws']:
        edits.setdefault(ai, {}).update(XIAOAI_VOICE_WS=update['voice_ws'], XIAOAI_VOICE_TOKEN=voice_token)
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
                raise Problem(f'认证失败（HTTP {response.status_code}），请核对凭据和访问权限。')
            if response.status_code in (404, 405) and url.endswith('/models'):
                raise Problem(f'模型列表接口不可用（HTTP {response.status_code}），请核对基础地址和 /models 支持。')
            if response.status_code != 200:
                raise Problem(f'服务返回 HTTP {response.status_code}。')
            return response.json()


def check_voice():
    with m.manager_lock():
        cfg = m.settings()
        voice_route.endpoints(cfg)
        link = m.voice_link(m.process('bridge'))
        pending = (m.RUN / 'pending-restart').exists()
        if not pending and link.get('mode') == cfg.get('voice_mode', 'local') and link.get('connected'):
            return '桥接已完成小智握手，当前连接在线。'
        if cfg.get('voice_mode', 'local') == 'local':
            gateway = m.process('gateway')
            if gateway and m.owns_ports(gateway, 'gateway', cfg):
                health = request('http://127.0.0.1:18003/health', timeout=2)
                if health.get('devices'):
                    return '本地网关已连接小智客户端，未发起新会话。'
        if (link.get('connected') and pending and cfg.get('voice_mode') == link.get('mode')
                and cfg.get('voice_mode') != 'local'):
            raise Problem('桥接仍在使用旧配置，请先全部重启或停止桥接再测试，避免重复设备上线。')
        exe = m.RUN / 'bridge/Scripts/python.exe'
        if not exe.is_file():
            raise Problem('请先安装 Windows 桥接运行环境。')
        try:
            result = subprocess.run([str(exe), '-X', 'utf8', str(m.HERE / 'voice_route.py')],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=13, cwd=m.RUN)
        except subprocess.TimeoutExpired:
            raise Problem('小智握手超时，请检查地址及网络。') from None
        if result.returncode:
            raise Problem('小智握手失败，请检查 WebSocket 地址、服务状态、设备绑定和令牌。')
        return '小智 WebSocket 握手成功，未发送语音。此测试不验证 OTA 或对话。'


def check(kind):
    if kind == 'voice':
        return check_voice()
    if kind in ('songloft', 'speaker'):
        url, token, _ = values()
        if not url or not token:
            raise Problem('请先保存 Songloft 地址与令牌。')
        if kind == 'speaker':
            data = request(url + '/api/v1/media-players', token)
            rows = data.get('devices') if isinstance(data, dict) else None
            if not isinstance(rows, list) or not all(isinstance(d, dict) for d in rows):
                raise Problem('无法确认设备列表，请检查 Songloft 版本。')
            speakers = [d for d in rows if d.get('type') in ('speaker', 'group')]
            if not speakers:
                raise Problem('未找到受管音箱。请在 Songloft 启用智能音箱插件，接入并勾选目标音箱。')
            if len(speakers) != 1 or speakers[0]['type'] != 'speaker':
                raise Problem('请在 Songloft 中只保留一台受管音箱，不使用投放分组。')
            if speakers[0].get('available') is not True:
                raise Problem('受管音箱离线，请检查 Songloft 智能音箱插件。')
            return '检测到一台在线受管音箱。未发送播放指令，歌曲权限由网易云插件判断。'
        data = request(url + '/api/v1/songs?type=local&limit=1&after=', token)
        if not isinstance(data, dict) or 'songs' not in data:
            raise Problem('未收到有效的曲库响应。')
        return '曲库认证成功'
    return check_model()


def check_model(form: ModelCheck | None = None):
    saved = m.settings()
    cfg = saved if form is None else form.model_dump(exclude={'key'})
    base, loopback = m.model_endpoint(cfg)
    same = (cfg.get('model_provider', 'deepseek') == saved.get('model_provider', 'deepseek')
            and base == m.model_endpoint(saved)[0])
    key = credential(form.key) if form is not None else ''
    changed = bool(key) or not same or cfg['model'] != saved['model']
    if not key and same:
        key = m.model_key(saved)
    if not key and not loopback:
        raise Problem('请填写当前模型服务的 API 密钥。更换服务或地址后不能沿用原密钥。')
    try:
        data = request(base + '/models', key, timeout=8)
    except requests.exceptions.JSONDecodeError:
        data = None
    except requests.RequestException:
        raise Problem('无法连接模型服务，请检查基础地址、网络和证书。') from None
    if not isinstance(data, dict) or not isinstance(data.get('data'), list):
        raise Problem('未收到兼容的模型列表，请检查基础地址及 /models 支持。')
    found = any(isinstance(x, dict) and x.get('id') == cfg['model'] for x in data['data'])
    result = '连接成功，列表中包含所选模型。' if found else '连接成功，但列表中未找到所选模型。'
    return result + ('当前填写的配置尚未保存。' if changed else '本次使用已保存的配置。')
