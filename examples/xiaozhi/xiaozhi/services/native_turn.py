"""Evidence required before returning a paused home player to the speaker."""
import asyncio
import re
import time


# Do not infer a short answer just because no media keyword was recognized.
_MEDIA = re.compile(r'放|播|听|歌|音乐|电台|故事|小说|停|换|下一|上一|继续|关机|静音|视频|电影|电视|取消')
_SHORT = re.compile(r'天气|气温|下雨|几点|时间|几号|星期|周几|日期|几度|温度|湿度|'
                    r'(?:开|关|调|设置|打开|关闭).{0,12}(?:灯|空调|窗帘|风扇|插座|加湿器|净化器)')


def output_quiet(device, since, quiet_s, now):
    """Require real loopback packets through the end of the quiet window."""
    seen, sound = device.output_times()
    continuous = getattr(device, 'reference_since', None) or 0
    return (seen is not None and 0 <= now - seen <= 0.5
            and seen - max(since, continuous, sound or 0) >= quiet_s)


async def wait_quiet(device, current, *, ready=lambda: True, quiet_s=0.8, timeout=8.0):
    """Never hold a player lock during the wait; a newer wake or stop wins."""
    start = time.monotonic()
    while current():
        now = time.monotonic()
        if now - start >= timeout:
            break
        if ready() and output_quiet(device, start, quiet_s, now):
            return True
        await asyncio.sleep(0.05)
    return False


class NativeTurn:
    """One firmware wake. The event thread records evidence; only the music loop acts."""
    quiet_s = 1.5
    max_s = 45.0

    def __init__(self, dialog, timeout, clock=time.monotonic):
        self.dialog = dialog
        self.clock = clock
        self.started = clock()
        self.listen_until = self.started + timeout
        self.final_at = None
        self.reply_at = None
        self.empty = True
        self.blocked = False
        self.partial = False
        self.media_seen = False

    def awaiting_reply(self, device, now):
        # The firmware may still be recognizing or waiting for a cloud reply.
        # A media start can be handled by pausing the player, not by waiting
        # for an additional spoken response.
        if self.reply_at is not None:
            expected = self.reply_at
        elif self.media_seen:
            return False
        elif self.final_at is None:
            return now < self.listen_until
        elif self.empty:
            return False
        else:
            expected = self.final_at
        _, sound = device.output_times()
        return now - expected < 10 and (sound is None or sound <= expected)

    def matches(self, dialog):
        return not self.dialog or not dialog or self.dialog == dialog

    def final(self, text):
        if self.final_at is not None:
            self.blocked = True  # conflicting results: no automatic play
            return
        text = (text or '').strip()
        self.empty = not text
        if self.empty:
            self.listen_until = self.clock()
        if text and (_MEDIA.search(text) or not _SHORT.search(text)):
            self.blocked = True
        if self.empty and self.partial:
            self.blocked = True
        self.final_at = self.clock()

    def decision(self, paused_at, output_times):
        """True: eligible for a fresh media check; None: wait; False: abandon."""
        now = self.clock()
        if self.blocked or now - self.started >= self.max_s:
            return False
        seen, sound = output_times
        if seen is None or now - seen > 0.5:
            return False
        if self.final_at is None:
            if now < self.listen_until:
                return None
            if self.partial:
                return False
        after = max(paused_at + 0.35, self.final_at if self.final_at is not None else self.listen_until)
        if self.reply_at is not None:
            after = max(after, self.reply_at)
        # A final transcript or Speak instruction is not the end of playback.
        # Require actual post-pause audio for a spoken request. A silent wake
        # may time out without a reply; give the firmware time to close its mic.
        if not self.empty or self.reply_at is not None:
            if sound is None or sound <= after:
                return None
        elif now < self.listen_until:
            return None
        if seen - max(after, sound or 0) < self.quiet_s:
            return None
        return True
