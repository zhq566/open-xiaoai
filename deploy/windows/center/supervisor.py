"""Windows startup shortcut and bounded recovery. Never supervise Songloft itself."""
import hashlib
from pathlib import Path
import subprocess
import sys
import threading
import time

import manage as m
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
                if automatic:
                    if (m.RUN / 'manual-stop').exists() and action != 'login':
                        self.armed = False
                        self.notify('手动停止，已取消恢复')
                        return
                    active = [name for name in m.PORTS if m.process(name)]
                    if len(active) != len(m.PORTS):
                        if active == ['hermes', 'gateway']:
                            m.run_action('bridge-start')
                        else:
                            # A fresh Hermes key requires the gateway to restart with it.
                            m.stop(list(m.PORTS))
                            m.run_action('start')
                else:
                    if action.startswith('bridge-') and action != 'bridge-stop' and (m.RUN / 'pending-restart').exists():
                        raise Problem('配置已更改，请使用全部重启。')
                    m.run_action(action)
                    self.attempts = 0
                self.armed = not action.endswith('stop')
                self.notify('操作完成：' + action)
        except Problem as exc:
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

    def tick(self):
        now = time.monotonic()
        if self.busy or now < self.due:
            return
        self.due = now + 10
        try:
            if (m.RUN / 'manual-stop').exists():
                self.armed = False
                self.attempts = 0
                return
            if m.settings().get('auto_recover') is not True:
                self.attempts = 0
                self.armed = False
                return
            if all(m.process(n) for n in m.PORTS):
                self.armed = True
                self.healthy_since = self.healthy_since or now
                if now - self.healthy_since >= 300:
                    self.attempts = 0
                return
            self.healthy_since = None
            if self.armed and self.attempts < 3:
                self.attempts += 1
                self.submit('recover')
        except (OSError, RuntimeError, ValueError, m.psutil.Error, Problem):
            self.notify('自动恢复暂停，请检查配置与进程记录。', True)
