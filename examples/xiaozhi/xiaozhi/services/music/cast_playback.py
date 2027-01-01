"""Temporary control of playback on the current speaker.

The native player has no xqmusicvol. Never change the master volume, replay
an online request, or infer that a cast is playing from its receipt alone.
All operations are serialized by MusicPlayer's lock.
"""
import asyncio
import json

from xiaozhi.services.audio.health import HEALTH


class CastPlayback:
    def __init__(self, run_shell, expires, duration=0):
        self.run_shell = run_shell
        self.expires = expires
        self.duration = duration
        self.cancel_autoplay = False
        self.paused_here = False
        self.connected = True

    async def _command(self, action):
        # A disconnect can arrive between checking state and sending an action.
        if not self.connected:
            return None
        try:
            result = await self.run_shell('/usr/bin/mphelper ' + action, 700)
            if self.connected and result.exit_code == 127:
                # Match the firmware monitor on devices with mphelper elsewhere on PATH.
                result = await self.run_shell('mphelper ' + action, 700)
            if self.connected and result.exit_code == 0:
                return result.stdout.strip()
            if action == 'mute_stat' and self.connected:
                HEALTH.emit('music_status_error', exit_code=result.exit_code)
        except Exception as error:
            if action == 'mute_stat':
                HEALTH.emit('music_status_error', reason=type(error).__name__)
        return None

    async def state(self):
        value = await self._command('mute_stat')
        state = {'0': 'idle', '1': 'playing', '2': 'paused'}.get(value, 'unknown')
        if state == 'unknown' and value is not None:
            # Do not log arbitrary firmware output or song metadata.
            code = value if len(value) <= 3 and value.lstrip('-').isdigit() else None
            HEALTH.emit('music_status_unrecognized', code=code, length=len(value))
        return state

    async def finished(self, clock, lock, current):
        """A receipt/timer alone is not an end event. Require observed playback
        followed by idle near the expected end; unknown and manual pause abort."""
        if not 10 <= self.duration <= 3600:
            return False
        start = last = clock()
        played = 0
        playing = False
        while current():
            await asyncio.sleep(4)
            async with lock:
                if not current():
                    return False
                now = clock()
                gap, last = now - last, now
                if gap > 12:
                    return False
                if self.paused_here:
                    continue
                state = await self.state()
                if state == 'playing':
                    playing = True
                    played += gap
                elif state == 'idle':
                    if playing:
                        return played + gap >= self.duration - min(6, self.duration * .1)
                    if now - start > 12:
                        return False
                else:
                    return False
        return False

    async def _after(self, previous):
        # An operation can return before the native player changes state.
        for delay in (0, 0.08, 0.16):
            if delay:
                await asyncio.sleep(delay)
            state = await self.state()
            if state != previous:
                return state
        return state

    async def pause_for_wake(self, still_current=lambda: True, *, idle_if_unknown=None):
        """True: paused here; None: already quiet; False: unsafe or unknown."""
        if self.paused_here:
            return True
        state = await self.state()
        if state != 'playing':
            if state == 'idle':
                self.expires = 0
            HEALTH.emit('music_cast_pause_skipped', reason=state)
            if state != 'unknown':
                return None
            # Only the initial, unowned probe may use independent idle evidence.
            # Never turn a failed pause or a failed restore check into success.
            if idle_if_unknown and still_current() and idle_if_unknown():
                HEALTH.emit('music_wake_idle_reference')
                return None
            return False
        if not still_current():
            return False
        reply = await self._command('pause')
        # Firmware may return either an empty successful shell result or a
        # JSON acknowledgement. Require the actual transition in both cases.
        try:
            ack = json.loads(reply or '{}')
        except ValueError:
            ack = None
        accepted = reply == '' or (isinstance(ack, dict) and type(ack.get('code')) is int and ack['code'] == 0)
        if accepted and await self._after('playing') == 'paused':
            self.paused_here = True
            HEALTH.emit('music_cast_paused')
            return True
        HEALTH.emit('music_cast_pause_failed')
        return False

    async def restore(self, still_idle):
        if not self.paused_here:
            return
        state = await self.state()
        if not self.paused_here or not still_idle():
            return
        self.paused_here = False
        if state != 'paused':
            if state == 'idle':
                self.expires = 0
            HEALTH.emit('music_cast_resume_skipped', reason=state)
            return
        await self._command('play')
        if await self._after('paused') == 'playing':
            HEALTH.emit('music_cast_resumed')
        else:
            HEALTH.emit('music_cast_resume_failed')

    async def stop(self):
        # An explicit stop always revokes the automatic resume, even on timeout.
        self.cancel_autoplay = True
        self.paused_here = False
        state = await self.state()
        if state in ('playing', 'paused'):
            await self._command('stop')
            state = await self._after(state)
            if state == 'playing':
                # Some firmware only supports play/pause. Report this distinctly.
                await self._command('pause')
                state = await self._after('playing')
        if state == 'idle':
            HEALTH.emit('music_cast_stopped')
            return 'cast_stopped'
        if state == 'paused':
            HEALTH.emit('music_cast_left_paused')
            return 'cast_paused'
        HEALTH.emit('music_cast_stop_failed')
        return None
