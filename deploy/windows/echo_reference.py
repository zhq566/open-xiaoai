"""Interactive OH2P client check and reversible upgrade. SSH handles authentication."""
import hashlib
import ipaddress
import json
from pathlib import Path
import shutil
import subprocess
import time


RUN = Path(__file__).resolve().parent / '.runtime'
CLIENT = RUN / 'client-2026.10.09'
OLD = '9ab7e19731fe3bfae29a927b1c8d8d5bb11bdc5fde96ecb203b0054c2e2d658c'
NEW = '9fb67fb8c18ee3a110e542c164e6d355d94b80bfe0abef3a6e009f92aa9310a3'
ASSET = 'https://api.github.com/repos/OwnDing/open-xiaoai/releases/assets/623922788'

# Only check the model, installation and binary hashes, not audio or server contents.
PRECHECK = '''set -eu
cd /data/open-xiaoai
case "$(micocfg_model)" in OH2P|oh2p|*.oh2p|*.OH2P) ;; *) echo 'Not OH2P' >&2; exit 2;; esac
[ -f client ] && [ -x client ] && [ ! -L client ] || exit 3
[ -s server.txt ] && [ -s /data/init.sh ] || { echo 'Check speaker autostart first' >&2; exit 4; }
command -v sha256sum >/dev/null || { echo 'Missing sha256sum' >&2; exit 4; }
hash() { value=$(sha256sum "$1") || return 1; echo "${value%% *}"; }
'''
CHECK = PRECHECK + '''echo "installed=$(hash client)"
if [ -f client.before-echo ] && [ ! -L client.before-echo ]; then echo "backup=$(hash client.before-echo)"; fi
for pid in $(pidof client || true); do
    if [ "$(readlink /proc/$pid/exe)" = /data/open-xiaoai/client ]; then echo "running=$(hash /proc/$pid/exe)"; fi
done
'''
# Staging in the same directory means a failed transfer never truncates the
# installed binary, even while it is executing. Never overwrite the backup.
STAGE = PRECHECK + '''umask 077
tmp=$(mktemp ./client.new.XXXXXX)
trap 'rm -f "$tmp"' EXIT
'''
INSTALL = STAGE + f'''[ "$(hash client)" = {OLD} ] || exit 5
cat > "$tmp"
[ "$(hash "$tmp")" = {NEW} ] || exit 6
if [ ! -e client.before-echo ]; then ln client client.before-echo; fi
[ ! -L client.before-echo ] && [ "$(hash client.before-echo)" = {OLD} ] || exit 7
chmod 755 "$tmp"
mv -f "$tmp" client
sync
'''
RESTORE = STAGE + f'''[ "$(hash client)" = {NEW} ] || exit 5
[ ! -L client.before-echo ] && [ "$(hash client.before-echo)" = {OLD} ] || exit 7
cat client.before-echo > "$tmp"
[ "$(hash "$tmp")" = {OLD} ] || exit 6
chmod 755 "$tmp"
mv -f "$tmp" client
sync
'''


def verified_client():
    if CLIENT.exists():
        data = CLIENT.read_bytes()
    else:
        import requests
        response = requests.get(ASSET, headers={'Accept': 'application/octet-stream'}, timeout=20)
        response.raise_for_status()
        data = response.content
    if hashlib.sha256(data).hexdigest() != NEW:
        raise ValueError('新版客户端校验失败，停止升级。')
    return data


def latest():
    log = RUN / 'bridge-health.jsonl'
    if not log.exists():
        return None, None
    peer = summary = None
    for line in log.read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('event') in ('health_start', 'disconnected', 'connected'):
            peer = row.get('peer', '').split(':')[0] or None
            summary = None
        elif row.get('event') == 'summary':
            summary = row
    if not summary or not 0 <= time.time() - summary['ts_ms'] / 1000 < 30:
        return None, None
    return peer, summary


def ssh(host, command, data=None):
    exe = shutil.which('ssh')
    if not exe:
        git = shutil.which('git')
        if not git:
            raise RuntimeError('未找到 OpenSSH 或 Git for Windows。')
        exe = str(Path(git).resolve().parents[1] / 'usr/bin/ssh.exe')
    args = [exe, '-T', '-o', 'StrictHostKeyChecking=yes', '-o', 'HostKeyAlgorithms=+ssh-rsa',
            '-o', 'ConnectTimeout=6', 'root@' + str(ipaddress.IPv4Address(host)), command]
    # Use binary stdin for the asset. The password prompt stays on the terminal.
    proc = subprocess.run(args, input=data, stdout=subprocess.PIPE, timeout=120)
    if proc.returncode:
        raise RuntimeError(f'SSH 或设备检查失败（{proc.returncode}），请检查登录授权、型号、启动脚本和校验工具。')
    return proc.stdout.decode('utf-8', errors='replace')


def main():
    peer, summary = latest()
    if summary:
        live = summary.get('echo_reference_live')
        print('最近 30 秒桥接状态：回采包在线 =', live if live is not None else '未知')
        if live:
            print('参考声道有信号 =', summary.get('aec_ref_active', '未知'),
                  '回声衰减 dB =', summary.get('aec_reduction_db', '未知'))
            print('安静时参考声道可以没有信号；请在音箱持续播放十几秒后查看。')
    else:
        print('没有近期桥接状态，请先检查桥接是否在线。')
    print('最近连接的音箱：', peer or '未知')
    print('仅用于 OH2P。SSH 密码只在本机 SSH 提示中输入。')
    address = input('输入音箱 IPv4 地址检查客户端，直接回车退出：').strip()
    if not address:
        return
    host = str(ipaddress.IPv4Address(address))
    info = dict(line.split('=', 1) for line in ssh(host, CHECK).splitlines() if '=' in line)
    names = {OLD: '2026.10.07（单声道）', NEW: '2026.10.09（支持回采）'}
    installed = info.get('installed')
    print('已安装：', names.get(installed, '非已知版本，不替换'), '正在运行：', names.get(info.get('running'), '未确认'))
    if installed == OLD:
        if input('输入 UPGRADE 并回车，备份并升级到 2026.10.09；直接回车不修改：').strip() != 'UPGRADE':
            return
        ssh(host, INSTALL, verified_client())
    elif installed == NEW and info.get('backup') == OLD:
        if input('已是回采版，无需升级。仅需回退时输入 ROLLBACK，直接回车退出：').strip() != 'ROLLBACK':
            return
        ssh(host, RESTORE)
    else:
        if installed == NEW:
            print('如刚升级请重启音箱。若仍无回采，请检查实际运行版本和录音配置。')
        return
    print('已校验并替换客户端。请在方便时手动重启音箱，连接后再次运行本工具检查回采。')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, EOFError) as exc:
        raise SystemExit(str(exc)) from None
