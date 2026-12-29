"""Start the panel independently of the services it supervises."""
import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import webbrowser

import psutil
import manage as m
from center import HOST, PORT, URL

SCRIPT = str(m.HERE / 'center_host.py')
PID = m.RUN / 'center.pid'
STOP = m.RUN / 'center.stop'


def owner():
    try:
        pid, born, exe = json.loads(PID.read_text('utf8'))
        proc = psutil.Process(pid)
        argv = proc.cmdline()
        if (proc.create_time() == born and proc.exe() == exe and SCRIPT in argv
                and argv[-1] in ('serve', 'login')):
            return proc
    except (FileNotFoundError, psutil.NoSuchProcess):
        pass
    return None


def online():
    proc = owner()
    if not proc:
        return False
    try:
        return any(c.status == 'LISTEN' and c.laddr == (HOST, PORT) for c in proc.net_connections('tcp'))
    except psutil.NoSuchProcess:
        return False


async def serve(login):
    import uvicorn
    from center.web import app, supervisor
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, PORT))
        proc = psutil.Process()
        STOP.unlink(missing_ok=True)
        temp = PID.with_suffix('.tmp')
        temp.write_text(json.dumps([proc.pid, proc.create_time(), proc.exe()]), 'utf8')
        temp.replace(PID)
        try:
            server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORT, access_log=False,
                                    proxy_headers=False, ws='none', log_level='warning', lifespan='off'))
            async def watch():
                while not server.started and not server.should_exit:
                    await asyncio.sleep(.1)
                if login and not server.should_exit and not STOP.exists():
                    supervisor.login()
                while not server.should_exit:
                    if STOP.exists() and not supervisor.busy:
                        server.should_exit = True
                        break
                    await asyncio.sleep(1)
                    if not STOP.exists():
                        await asyncio.to_thread(supervisor.tick)
            task = asyncio.create_task(watch())
            try:
                await server.serve(sockets=[sock])
            finally:
                task.cancel()
        finally:
            PID.unlink(missing_ok=True)
            STOP.unlink(missing_ok=True)


def main(action):
    m.RUN.mkdir(exist_ok=True)
    if action == 'stop':
        proc = owner()
        if proc:
            STOP.touch()
            try:
                proc.wait(timeout=15)
            except psutil.TimeoutExpired:
                raise SystemExit('Panel will close after the current operation finishes.')
        else:
            PID.unlink(missing_ok=True)
        print('Management center stopped. Voice services unchanged.')
    elif action in ('serve', 'login'):
        if not online():
            asyncio.run(serve(action == 'login'))
    elif action in ('open', 'start'):
        if not online():
            with (m.RUN / 'center.log').open('ab') as log:
                child = subprocess.Popen([sys.executable, '-X', 'utf8', SCRIPT, 'serve'], cwd=m.HERE,
                                         creationflags=subprocess.CREATE_NO_WINDOW,
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            for _ in range(80):
                if online():
                    break
                if child.poll() is not None:
                    break
                time.sleep(.2)
        if not online():
            raise SystemExit('Panel unavailable. Check port 59420 and .runtime/center.log.')
        print(URL)
        if action == 'open':
            webbrowser.open(URL)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['open', 'start', 'stop', 'serve', 'login'])
    main(parser.parse_args().action)
