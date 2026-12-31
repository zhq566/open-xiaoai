"""Read-only Songloft speaker readiness check shared with the Windows panel.

Keep this module dependency-free: the panel does not install the audio stack.
"""
import time


def check_speaker(read_devices, *, ready=None):
    """Return an explanation on failure, or an empty string for one ready speaker."""
    # MIoT returns its cached snapshot first and refreshes presence asynchronously.
    # Leave time for the bridge's 6 s freshness check. Never retry a play action.
    deadline = time.monotonic() + 4.5
    target = None
    unavailable = '暂时无法确认音箱在线，请稍后再试。'
    for delay in (0, 0.35, 0.65, 1, 1.2, 1):
        if delay:
            if time.monotonic() + delay >= deadline:
                return unavailable
            time.sleep(delay)
        data = read_devices()
        rows = data.get('devices') if isinstance(data, dict) else None
        if not isinstance(rows, list) or not all(isinstance(d, dict) for d in rows):
            return '无法确认投放设备。'
        speakers = [d for d in rows if d.get('type') in ('speaker', 'group')]
        if not speakers:
            return '未找到受管音箱，请先在 Songloft 智能音箱插件中接入音箱。'
        if len(speakers) != 1 or speakers[0]['type'] != 'speaker':
            return '投放目标不唯一，请在 Songloft 中只保留一台受管音箱，不使用分组。'
        speaker = speakers[0]
        identity = speaker.get('id')
        if target is not None and identity != target:
            return '音箱已变化，请重新点歌。'
        if speaker.get('available') is True:
            if ready:
                ready(speaker)
            return ''
        if speaker.get('available') is not False or not isinstance(identity, str) or not identity.strip():
            return unavailable
        target = identity
    return unavailable
