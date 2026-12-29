"""Choose a trusted start.bat on the interactive Windows desktop, never via HTTP paths."""
from pathlib import Path
import secrets
import threading
import time

import manage as m
import songloft_host as local
from .options import Problem

_dialog = threading.Lock()
_choice = None


def _browse():
    import pythoncom
    import win32con as con
    import win32gui as gui
    pythoncom.CoInitialize()
    try:
        folder = Path(m.settings().get('songloft_script') or m.HERE).parent
        path, _, _ = gui.GetOpenFileNameW(
            Title='Open-XiaoAI · 选择可信的 Songloft 启动脚本',
            InitialDir=str(folder if folder.is_dir() else m.HERE),
            Filter='Songloft (start.bat)\0start.bat\0\0', FilterIndex=1,
            Flags=(con.OFN_EXPLORER | con.OFN_FILEMUSTEXIST | con.OFN_PATHMUSTEXIST |
                   con.OFN_NOCHANGEDIR | con.OFN_DONTADDTORECENT | con.OFN_NODEREFERENCELINKS))
        return path
    except gui.error as exc:
        if not gui.CommDlgExtendedError():
            return None
        raise Problem('无法打开文件选择框，请确认当前用户已登录 Windows 桌面。') from exc
    finally:
        pythoncom.CoUninitialize()


def _validate(path):
    try:
        script = local.trusted_script({'songloft_script': path})
        files = []
        for path in (script, script.with_name(local.EXE)):
            stat = path.stat()
            files.append((path, stat.st_mtime_ns, stat.st_size, stat.st_ino))
        return tuple(files)
    except (local.StartupError, OSError):
        raise Problem('请选择与 Songloft Windows x64 程序同目录的本机 start.bat。') from None


def pick():
    global _choice
    if not _dialog.acquire(blocking=False):
        raise Problem('已有文件选择框打开，请先完成选择。')
    try:
        path = _browse()
        if not path:
            return {'cancelled': True}
        files = _validate(path)
        ticket = secrets.token_urlsafe(32)
        _choice = (ticket, time.monotonic() + 600, files)
        return dict(script_choice=ticket, path=str(files[0][0]))
    finally:
        _dialog.release()


def selected(ticket):
    choice = _choice
    if not choice or ticket != choice[0] or time.monotonic() >= choice[1]:
        raise Problem('脚本选择已失效，请重新选择。')
    path = str(choice[2][0][0])
    if _validate(path) != choice[2]:
        raise Problem('所选文件已更改，请重新选择。')
    return path
