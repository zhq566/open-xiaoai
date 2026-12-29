"""Windows speaker networking. No HTTP-supplied commands, executable paths or rule names."""
import ctypes
import hashlib
from ipaddress import IPv4Address, IPv4Network
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import psutil

import manage as m

PRIVATE = tuple(map(IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


class NetworkError(RuntimeError):
    pass


def private(value):
    try:
        return isinstance(value, str) and any(IPv4Address(value) in net for net in PRIVATE)
    except ValueError:
        return False


def interfaces():
    stats = psutil.net_if_stats()
    result = []
    for name, entries in psutil.net_if_addrs().items():
        if name not in stats or not stats[name].isup:
            continue
        for item in entries:
            if not item.netmask or not private(item.address):
                continue
            net = IPv4Network((item.address, item.netmask), strict=False)
            if net.prefixlen > 30:
                continue
            virtual = any(x in name.lower() for x in ('vmware', 'vethernet', 'virtual', 'vpn', 'tunnel', 'wsl', 'tap-', 'loopback'))
            result.append(dict(name=name, ip=item.address, prefix=net.prefixlen, virtual=virtual))
    return sorted(result, key=lambda item: (item['virtual'], item['name'], item['ip']))


def validate(host, speaker, cards):
    found = [card for card in cards if card['ip'] == host]
    if len(found) != 1 or not private(host):
        raise NetworkError('请选择当前可用且地址唯一的家庭网卡。')
    if not private(speaker) or any(speaker == card['ip'] for card in cards):
        raise NetworkError('请填写音箱的内网 IPv4，不能是电脑自己的地址。')
    net = IPv4Network((host, found[0]['prefix']), strict=False)
    ip = IPv4Address(speaker)
    if ip not in net or ip in (net.network_address, net.broadcast_address):
        raise NetworkError('音箱须与所选网卡同一子网，不能使用网络地址或广播地址。')


def program():
    # The venv launcher and the uv 3.12 directory alias are NOT the WFP application ID.
    launcher = m.RUN / 'bridge/Scripts/python.exe'
    try:
        base = subprocess.check_output([str(launcher), '-I', '-S', '-X', 'utf8', '-c',
            'import sys; print(sys._base_executable)'], timeout=8, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, encoding='utf8').strip()
        path = Path(base).resolve(strict=True)
        if path.name.lower() == 'python.exe' and len(path.drive) == 2 and path.is_file():
            return str(path)
    except (subprocess.SubprocessError, OSError, ValueError, UnicodeError):
        pass
    raise NetworkError('无法确认 Bridge 解释器，请先完成 Windows 安装。')


def command(action, host='', speaker='', music=False):
    if action not in ('Check', 'Apply', 'Remove'):
        raise NetworkError('不支持的防火墙操作。')
    # Batch startup uses the gateway interpreter and must not depend on the panel's pywin32.
    buffer = ctypes.create_unicode_buffer(32768)
    if not 0 < ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer)) < len(buffer):
        raise NetworkError('无法定位 Windows 系统目录。')
    system = Path(buffer.value)
    script = Path(__file__).with_name('speaker_firewall.ps1').resolve(strict=True)
    args = [str(system / 'WindowsPowerShell/v1.0/powershell.exe'), '-NoLogo', '-NoProfile', '-NonInteractive',
            '-ExecutionPolicy', 'RemoteSigned', '-File', str(script), '-Action', action,
            '-Owner', hashlib.sha256(str(m.HERE).lower().encode()).hexdigest()[:16]]
    if action != 'Remove':
        validate(host, speaker, interfaces())
        args += ['-LocalIP', host, '-SpeakerIP', speaker, '-Program', program(), '-Music', str(int(music))]
    return args


def inspect_rules(host, speaker, music):
    args = command('Check', host, speaker, music)
    try:
        output = subprocess.check_output(args, timeout=24, cwd=Path(args[0]).parent,
            creationflags=subprocess.CREATE_NO_WINDOW, stderr=subprocess.DEVNULL, encoding='utf8')
        result = json.loads(output)
        if not isinstance(result, dict) or not isinstance(result.get('ok'), bool):
            raise ValueError
        return result
    except (subprocess.SubprocessError, OSError, ValueError):
        raise NetworkError('无法读取 Windows 防火墙。请检查 NetSecurity 权限、脚本信任及系统策略。') from None


def elevate(args):
    import pythoncom
    import pywintypes
    import win32event
    import win32process
    from win32com.shell import shell, shellcon
    pythoncom.CoInitialize()
    try:
        result = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS, lpVerb='runas',
            lpFile=args[0], lpParameters=subprocess.list2cmdline(args[1:]),
            lpDirectory=str(Path(args[0]).parent), nShow=0)
        handle = result['hProcess']
        try:
            if win32event.WaitForSingleObject(handle, 100_000) != win32event.WAIT_OBJECT_0:
                raise NetworkError('等待授权超时，操作可能仍在进行。请检查系统窗口并重新检查规则。')
            code = win32process.GetExitCodeProcess(handle)
        finally:
            handle.Close()
    except pywintypes.error as exc:
        raise NetworkError('已取消授权，未修改规则。' if exc.winerror == 1223 else '无法启动管理员授权窗口，请在本机桌面操作。') from None
    finally:
        pythoncom.CoUninitialize()
    if code != 0:
        raise NetworkError({2: '请检查网卡、专用网络及防火墙策略。', 3: '检测到同名或旧版手工规则，未接管，请先人工核对。',
                            4: '已取消防火墙更改。'}.get(code, '操作未完成，规则可能不完整。请保持桥接停止，重新检查并修复规则。'))


def live():
    proc = m.process('bridge')
    result = dict(running=bool(proc), lan=False, music=False, peer=None, loopback=False)
    if proc:
        for child in [proc, *proc.children(recursive=True)]:
            try:
                for conn in child.net_connections(kind='tcp4'):
                    if conn.status == 'LISTEN' and conn.laddr.port in (4399, 4400):
                        if conn.laddr.ip == '127.0.0.1':
                            result['loopback'] = True
                        elif conn.laddr.port == 4399:
                            result['lan'] = True
                        else:
                            result['music'] = True
                    if conn.status == 'ESTABLISHED' and conn.laddr.port == 4399 and conn.raddr:
                        result['peer'] = conn.raddr.ip
            except psutil.NoSuchProcess:
                continue
    return result


def current():
    cfg = m.settings()
    cards = interfaces()
    state = live()
    host = urlsplit(cfg.get('speaker_base_url', '')).hostname
    ip = cfg.get('speaker_ip') or state['peer'] or ''
    return dict(cards=cards, enabled=cfg['speaker_lan'], music=cfg['songloft'],
                host=host if private(host) else '', speaker=ip if private(ip) else '', live=state)


def save(cfg, enabled, host='', speaker=''):
    changed = dict(cfg, speaker_lan=enabled, speaker_ip=speaker if enabled else '',
                   speaker_base_url=f'http://{host}:4400' if enabled else '')
    if cfg == changed:
        return False
    path = m.HERE / 'settings.local.json'
    marker = m.RUN / 'pending-restart'
    with TemporaryDirectory(dir=m.RUN) as folder:
        tmp = Path(folder) / 'settings'
        tmp.write_text(json.dumps(changed, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
        if m.settings() != cfg:
            raise NetworkError('本机配置已改变，请重新读取。')
        existed = marker.exists()
        if not existed:
            marker.touch()
        try:
            tmp.replace(path)
        except OSError:
            if not existed:
                marker.unlink(missing_ok=True)
            raise
    return True


def operate(action, host, speaker, music):
    cfg = m.settings()
    if action == 'disable':
        return dict(changed=save(cfg, False))
    if action == 'remove':
        state = live()
        if cfg['speaker_lan'] or state['lan'] or state['music']:
            raise NetworkError('请先关闭并保存局域网接入，再停止或全部重启语音服务，确认不再对外监听。')
        elevate(command('Remove'))
        return dict(removed=True)
    if music != cfg['songloft']:
        raise NetworkError('曲库设置已改变，请重新读取音箱接入页面。')
    validate(host, speaker, interfaces())
    report = inspect_rules(host, speaker, music)
    if action == 'apply' and not report['ok']:
        if report.get('legacy') or report.get('collision'):
            raise NetworkError('检测到旧版或非本项目规则。请先人工核对，不会覆盖或删除。')
        if not report.get('policy'):
            raise NetworkError('请选择专用家庭网络，并确认防火墙已开启、默认阻止入站且允许本机规则。')
        state = live()
        if state['lan'] or state['music']:
            raise NetworkError('修复规则前请先在概览停止桥接。不会自动中断会话。')
        elevate(command('Apply', host, speaker, music))
        report = inspect_rules(host, speaker, music)
    if action == 'enable':
        if not report['ok']:
            raise NetworkError('规则未通过检查，请先配置或修复防火墙。')
        return dict(changed=save(cfg, True, host, speaker))
    return dict(rules=report, live=live())


def preflight(cfg):
    # Preserve legacy, manually administered installations without a managed speaker IP.
    if not cfg.get('speaker_lan') or not cfg.get('speaker_ip'):
        return
    host = urlsplit(cfg['speaker_base_url']).hostname
    if cfg['speaker_base_url'] != f'http://{host}:4400' or not inspect_rules(host, cfg['speaker_ip'], cfg['songloft'])['ok']:
        raise NetworkError('音箱接入规则或地址已变化，请在「音箱接入」中检查并修复。')
