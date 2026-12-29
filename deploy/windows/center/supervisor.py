"""Windows login and bounded recovery. Songloft is a start-only prerequisite."""
import hashlib
from pathlib import Path
import subprocess
import sys
import threading
import time

import manage as m
import songloft_host as local
from .options import Problem


def shortcut():
    from win32com.shell import shell, shellcon
    folder = shell.SHGetFolderPath(0, shellcon.CSIDL_STARTUP, 0, 0)
    suffix = hashlib.sha256(str(m.HERE).lower().encode()).hexdigest()[:10]
    return Path(folder) / f'Open-XiaoAI-{suffix}.lnk'


def startup(enable):
    import pythoncom
    from win32com.client import Dispatch
    pythoncom.CoInitialize()
    try:
        path = shortcut()
        target = Path(sys.executable).with_name('pythonw.exe')
        script = str(m.HERE / 'center_host.py')
        args = subprocess.list2cmdline(['-X', 'utf8', script, 'login'])
        link = Dispatch('WScript.Shell').CreateShortcut(str(path))
        if path.exists() and (Path(link.TargetPath) != target or link.Arguments != args):
            raise Problem('已存在不同的快捷方式，请先检查用户启动目录。')
        if enable:
            link.TargetPath = str(target)
            link.Arguments = args
            link.WorkingDirectory = str(m.HERE)
            link.Description = 'Open-XiaoAI Windows 管理中心与语音服务'
            link.Save()
        else:
            path.unlink(missing_ok=True)
        return path.exists()
    finally:
        pythoncom.CoUninitialize()


class Supervisor:
    def __init__(self):
        self.lock = threading.Lock()
        self.message = '等待操作'
        self.failed = False
        self.attempts = 0
        self.due = 0
        self.armed = False
        self.healthy_since = None
        self.events = []
        self.song_target = None
        self.song_attempts = 0
        self.song_identity = None
        self.song_since = None

    @property
    def busy(self):
        return self.lock.locked()

    def notify(self, text, failed=False):
        self.message, self.failed = text, failed
        self.events = (self.events + [time.strftime('%H:%M:%S') + '  ' + text])[-50:]

    def submit(self, action):
        if not self.lock.acquire(blocking=False):
            raise Problem('已有操作进行中，请稍后再试。')
        self.notify('正在处理：' + action)
        threading.Thread(target=self._run, args=(action,), daemon=True).start()

    def _run(self, action):
        automatic = action in ('recover', 'login')
        try:
            with m.manager_lock():
                cfg = m.settings()
                if action == 'recover' and ((m.RUN / 'manual-stop').exists() or not cfg.get('auto_recover')):
                    self.armed = False
                    self.notify('已取消语音恢复')
                    return
                if action in ('bridge-start', 'bridge-restart') and (m.RUN / 'pending-restart').exists():
                    raise Problem('配置已更改，请使用全部重启。')
                if action.startswith('songloft-') and not local.enabled(cfg):
                    raise Problem('请先在配置管理中启用 Songloft 联动启动。')
                if action == 'songloft-recover' and (cfg.get('songloft_recover') is not True
                        or self.song_target != local.target(cfg, m.DEPLOY)):
                    self.notify('设置已更改，已取消 Songloft 恢复')
                    return
                if not action.endswith('stop') and local.enabled(cfg):
                    # A voice recovery may not bypass the separate Songloft retry limit.
                    proc = local.ensure(cfg, m.DEPLOY, m.RUN, notify=self.notify, allow_launch=action != 'recover')
                    if cfg.get('songloft_recover') is True:
                        self._observe(local.target(cfg, m.DEPLOY), proc, time.monotonic())
                    if action.startswith('songloft-'):
                        return
                    self.notify('正在处理语音服务：' + action)
                if automatic:
                    active = [name for name in m.PORTS if m.process(name)]
                    desired = m.services(cfg)
                    if active and (m.RUN / 'pending-restart').exists():
                        raise Problem('有待生效的配置，请在空闲时全部重启。')
                    if tuple(active) != desired:
                        if 'gateway' in desired and active == ['hermes', 'gateway']:
                            m.run_action('bridge-start', prerequisite=False)
                        else:
                            # A fresh Hermes key requires the gateway to restart with it.
                            if active:
                                m.stop(list(m.PORTS))
                            m.run_action('start', prerequisite=False)
                else:
                    m.run_action(action, prerequisite=False)
                    self.attempts = 0
                self.armed = not action.endswith('stop')
                self.notify('操作完成：' + action)
        except (Problem, local.StartupError) as exc:
            self.notify(str(exc), True)
        except Exception as exc:
            message = str(exc)
            if 'already running' in message:
                hint = '已有服务运行，请选择重启。'
            elif 'management operation' in message:
                hint = '批处理正在操作，请稍后重试。'
            elif 'port ' in message and 'unavailable' in message:
                hint = '端口已被占用，请检查对应服务。'
            else:
                name = next((n for n in m.PORTS if n in message.lower()), '')
                hint = f'{name} 操作失败，请检查配置、依赖及本地日志。'
            self.notify(hint, True)
        finally:
            self.due = time.monotonic() + 20
            self.lock.release()

    def login(self):
        # Only called via explicit login opt-in. No persistent registration on install.
        self.submit('login')

    def _observe(self, target, proc, now):
        identity = (proc.pid, proc.create_time())
        if self.song_target != target:
            self.song_attempts = 0
        if self.song_identity != identity or self.song_since is None:
            self.song_since = now
        if now - self.song_since >= 300:
            self.song_attempts = 0
        self.song_identity, self.song_target = identity, target

    def _watch_song(self, cfg, now):
        if not local.enabled(cfg) or cfg.get('songloft_recover') is not True:
            self.song_target = self.song_identity = self.song_since = None
            self.song_attempts = 0
            return False
        target = local.target(cfg, m.DEPLOY)
        script, port, url = target
        if target != self.song_target:
            self.song_identity = self.song_since = None
            self.song_attempts = 0
        proc, listening = local.inspect(script, port)
        if listening and local.version_ready(url) and proc.is_running():
            self._observe(target, proc, now)
        else:
            self.song_since = None
            # Never replace an unresponsive process or start an unseen instance.
            if (not proc and self.song_identity and self.song_attempts < 3
                    and not local.launching(m.RUN / 'songloft-launch.json')):
                self.song_attempts += 1
                self.submit('songloft-recover')
                return True
        return False

    def tick(self):
        now = time.monotonic()
        if self.busy or now < self.due:
            return
        self.due = now + 10
        try:
            cfg = m.settings()
            if self._watch_song(cfg, now):
                return
            if (m.RUN / 'manual-stop').exists() or cfg.get('auto_recover') is not True:
                self.healthy_since = None
                self.attempts = 0
                self.armed = False
                return
            if (m.RUN / 'pending-restart').exists():
                return
            if all(m.process(n) for n in m.services(cfg)):
                self.armed = True
                self.healthy_since = self.healthy_since or now
                if now - self.healthy_since >= 300:
                    self.attempts = 0
                return
            self.healthy_since = None
            if self.armed and self.attempts < 3:
                self.attempts += 1
                self.submit('recover')
        except local.StartupError as exc:
            self.song_since = None
            if self.message != str(exc):
                self.notify(str(exc), True)
        except (OSError, RuntimeError, ValueError, m.psutil.Error, Problem):
            self.notify('自动恢复暂停，请检查配置与进程记录。', True)
