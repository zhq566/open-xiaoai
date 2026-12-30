"""小爱音箱对话灯。状态更新和远端调用均在小智事件循环执行。"""
import asyncio

from config import APP_CONFIG
from xiaozhi.ref import get_xiaoai


# OH2P 1.62.2 原生问答的 led status 顺序。LX06 只确认了聆听灯。
_OH2P = {'wake': 1, 'listening': 41, 'thinking': 2, 'speaking': 3}
# 识别后可能一直没有 TTS，播放中也可能丢失结束消息。只限制灯，不打断对话。
_MAX_SECONDS = {'thinking': 30, 'speaking': 600}


def _command(phase, action):
    # 在音箱上判断型号，不缓存上次连接的机型，也不单独发查询 RPC。
    lx06 = 'effect=1' if phase == 'listening' else 'exit 0'
    return f'''case "$(micocfg_model)" in
    OH2P|oh2p|*.oh2p|*.OH2P) effect={_OH2P[phase]} ;;
    LX06|lx06|*.lx06|*.LX06) {lx06} ;;
    *) exit 0 ;;
esac
''' + 'ubus -t 1 call led ' + action + r' "{\"L\":$effect}"'


class ListeningLed:
    def __init__(self):
        self._owner = None
        self._phase = None
        self._shown = None
        self._task = None
        self._expiry = None

    def start(self, speaker, owner, phase='listening'):
        wakeup = APP_CONFIG['wakeup']
        if not wakeup.get('listening_led', True):
            return
        if getattr(get_xiaoai(), 'mode', None) != 'xiaoai':
            return
        if phase != 'listening' and not wakeup.get('dialogue_led', False):
            self.stop(owner)
            return
        self._speaker = speaker
        self._owner = owner
        self._set_phase(phase)

    def advance(self, owner, phase):
        # 迟到的识别/播报不能重新点亮已关闭的灯，或覆盖新一轮收音。
        previous = {'thinking': 'listening', 'speaking': 'thinking'}[phase]
        if self._owner == owner and self._phase == previous:
            self.start(self._speaker, owner, phase)

    def stop(self, owner=None, *, native=False):
        if owner is not None and owner != self._owner:
            return
        self._owner = None
        if native:
            # 原生小爱接管同一组灯效，不向它补发熄灯命令。
            self._shown = None
        self._set_phase(None)

    async def close(self):
        self.stop()
        if self._task and not self._task.done():
            await self._task

    def _set_phase(self, phase):
        if self._expiry:
            self._expiry.cancel()
            self._expiry = None
        self._phase = phase
        if phase in _MAX_SECONDS:
            self._expiry = asyncio.get_running_loop().call_later(_MAX_SECONDS[phase], self.stop, self._owner)
        if self._shown != phase and (not self._task or self._task.done()):
            self._task = asyncio.create_task(self._sync())

    async def _sync(self):
        # 先关旧层再开新层。每次 await 后重新看目标，跳过已经过时的中间阶段。
        while self._shown != self._phase:
            if self._shown is not None:
                action, phase = 'shut', self._shown
                self._shown = None
            else:
                action, phase = 'show', self._phase
                self._shown = phase  # 即使亮灯响应丢失，后续也尝试熄灯。
            try:
                result = await self._speaker.run_shell(_command(phase, action), timeout=1500)
                if not result or result.exit_code != 0:
                    print(f'⚠️ 对话灯 {phase} {action} 失败，继续语音对话')
            except Exception as error:
                print(f'⚠️ 对话灯 {phase} {action} 失败: {error}')
