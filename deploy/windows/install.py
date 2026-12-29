"""Reproducible bootstrap for native x64 Windows, separate from the Docker install."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import urllib.request
import zipfile

import zstandard

import manage
from manage import HERE, RUN, DEPLOY


def digest(path):
    with path.open('rb') as src:
        return hashlib.file_digest(src, 'sha256').hexdigest()


def fetch(name, url, sha):
    dest = RUN / name
    if dest.is_file() and digest(dest) == sha:
        return dest
    print('Downloading', name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + '.part')
    with urllib.request.urlopen(url, timeout=100) as response, tmp.open('wb') as out:
        shutil.copyfileobj(response, out)
    if digest(tmp) != sha:
        raise ValueError(f'Checksum mismatch: {name}')
    tmp.replace(dest)
    return dest


def conda_binary(package, sha, filename, target):
    archive = fetch(package, 'https://conda.anaconda.org/conda-forge/win-64/' + package, sha)
    with zipfile.ZipFile(archive) as z:
        pkg = next(n for n in z.namelist() if n.startswith('pkg-'))
        with z.open(pkg) as compressed, zstandard.ZstdDecompressor().stream_reader(compressed) as reader:
            with tarfile.open(fileobj=reader, mode='r|') as tar:
                for member in tar:
                    if member.isfile() and member.name.endswith(filename):
                        target.write_bytes(tar.extractfile(member).read())
                        return
    raise RuntimeError(f'Missing binary: {filename}')


def models():
    base = 'https://modelscope.cn/models/pengzhendong/sherpa-onnx-sense-voice-zh-en-ja-ko-yue/resolve/master/'
    for name, sha in [('model.int8.onnx', 'c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51'),
                      ('tokens.txt', 'f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc')]:
        fetch('sensevoice/' + name, base + name, sha)
    directory = RUN / 'models'
    directory.mkdir(exist_ok=True)
    prefix = 'sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20'
    kws = fetch('kws.tar.bz2', 'https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/'
                + prefix + '.tar.bz2', '68447f4fbc67e70eee3a93961f36e81e98f47aef73ce7e7ca00885c6cd3616a6')
    with tarfile.open(kws) as tar:
        names = {'tokens.txt': 'tokens.txt', 'en.phone': 'en.phone'}
        for part in ('encoder', 'decoder', 'joiner'):
            names[part + '.onnx'] = part + '-epoch-13-avg-2-chunk-16-left-64.onnx'
        for name, member in names.items():
            (directory / name).write_bytes(tar.extractfile(prefix + '/' + member).read())
    vad = directory / 'silero_vad.onnx'
    if not vad.is_file() or digest(vad) != '2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f':
        with urllib.request.urlopen('https://pypi.org/pypi/silero-vad/5.1.2/json', timeout=30) as response:
            url = next(f['url'] for f in json.load(response)['urls'] if f['filename'].endswith('.whl'))
        wheel = fetch('vad.whl', url, '93b41953d7774b165407fda6b533c119c5803864e367d5034dc626c82cfdf661')
        with zipfile.ZipFile(wheel) as z:
            vad.write_bytes(z.read('silero_vad/data/silero_vad.onnx'))


def build():
    triple = 'x86_64-pc-windows-gnu'
    env = dict(os.environ, CARGO_HOME=str(RUN / 'cargo'), RUSTUP_HOME=str(RUN / 'rustup'),
               PYO3_PYTHON=str(RUN / 'bridge/Scripts/python.exe'), CARGO_TARGET_DIR=str(RUN / 'target'))
    cargo = RUN / 'cargo/bin/cargo.exe'
    tools = RUN / 'rustup/toolchains' / ('stable-' + triple) / 'lib/rustlib' / triple / 'bin/self-contained'
    if not cargo.exists() or not tools.exists():
        init = fetch('rustup-init.exe', f'https://static.rust-lang.org/rustup/dist/{triple}/rustup-init.exe',
                     '3363f8d4543cb7fc4fccd01acfd3cab48d17d6c2243e4fd8e8cc82db71ad5def')
        subprocess.run([init, '-y', '--no-modify-path', '--profile', 'minimal', '--default-host', triple,
                        '--default-toolchain', 'stable-' + triple], env=env, check=True)
    conda_binary('binutils_impl_win-64-2.46.1-bootstrap_h173839c_3.conda',
                 '71a36768949cd3e0fdad797cbb9c90d274124acbec2f21af0374c3862111a938', 'as.exe', tools / 'as.exe')
    env['PATH'] = os.pathsep.join([str(cargo.parent), str(tools), env['PATH']])
    subprocess.run([cargo, 'build', '--locked', '--release'], env=env, check=True,
                   cwd=DEPLOY.parent / 'examples/xiaozhi')
    shutil.copyfile(RUN / 'target/release/open_xiaoai_server.dll',
                    RUN / 'bridge/Lib/site-packages/open_xiaoai_server.pyd')
    subprocess.run([env['PYO3_PYTHON'], '-c', 'import open_xiaoai_server'], env=env, check=True)


def hermes(cfg):
    exe = Path(cfg['hermes_exe'] or Path(os.environ['LOCALAPPDATA']) / 'hermes/bin/hermes.exe')
    if not exe.is_file():
        if cfg['hermes_exe']:
            raise FileNotFoundError(exe)
        installer = fetch('hermes-win.ps1', 'https://hermesagent.com/install.ps1',
                          '37f27f41828ace2a52e586257adaa33975772bb5c89020ed700980e304327331')
        subprocess.run(['pwsh', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned',
                        '-File', installer, '-Channel', 'stable', '-NonInteractive', '-NoGatewayService',
                        '-SkipBrowser', '-SkipComputerUse'], check=True)
    subprocess.run([exe, 'gateway', 'run', '--help'], check=True, stdout=subprocess.DEVNULL)


if __name__ == '__main__':
    if any(manage.process(name) for name in manage.PORTS):
        raise SystemExit('Stop the Windows services before installing.')
    cfg = manage.settings()
    if not (HERE / '.env').exists():
        shutil.copyfile(HERE / '.env.example', HERE / '.env')
    conda_binary('libopus-1.6.1-h6a83c73_1.conda', '0ca8a5f9c6505344d3c57068b50d2cfffe497e3ce1aa697deb46d8ab502d3cfa',
                 '/opus.dll', RUN / 'opus.dll')
    models()
    build()
    hermes(cfg)
    manage.configure(cfg)
