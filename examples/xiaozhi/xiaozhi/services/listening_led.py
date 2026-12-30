"""小爱音箱的聆听灯。所有状态更新和远端调用都在小智事件循环上执行。"""
import asyncio

from config import APP_CONFIG
from xiaozhi.ref import get_xiaoai


# 在音箱上选灯效，避免先查询型号再发第二次 RPC，也不缓存上次连接的机型。
_SELECT_EFFECT = '''case "$(micocfg_model)" in
    OH2P|oh2p|*.oh2p|*.OH2P) effect=41 ;;
    LX06|lx06|*.lx06|*.LX06) effect=1 ;;
    *) exit 0 ;;
esac
'''


class ListeningLed:
    def __init__(self):
        self._owner = None
        self._shown = False
        self._task = None

    def start(self, speaker, owner):
        if not APP_CONFIG['wakeup'].get('listening_led', True):
            return
        if getattr(get_xiaoai(), 'mode', None) != 'xiaoai':
            return
        self._speaker = speaker
        self._owner = owner
        self._schedule()

    def stop(self, owner=None, *, native=False):
        if owner is not None and owner != self._owner:
            return  # 取消旧会话时，新一轮可能已经在听。
        self._owner = None
        if native:
            # 原生小爱使用同一层灯效，它会自行熄灯。
            self._shown = False
        self._schedule()

    async def close(self):
        self.stop()
        if self._task and not self._task.done():
            await self._task

    def _schedule(self):
        if self._shown != (self._owner is not None) and (not self._task or self._task.done()):
            self._task = asyncio.create_task(self._sync())

    async def _sync(self):
        # 串行下发，避免慢到的亮灯命令覆盖熄灯；中途切换只跟进最新状态。
        while self._shown != (self._owner is not None):
            # 亮灯响应丢失时也要尝试熄灯。原生接管可以在等待响应时放弃所有权。
            self._shown = self._owner is not None
            action = 'show' if self._shown else 'shut'
            command = _SELECT_EFFECT + 'ubus -t 1 call led ' + action + r' "{\"L\":$effect}"'
            try:
                result = await self._speaker.run_shell(command, timeout=1500)
                if not result or result.exit_code != 0:
                    print(f'⚠️ 聆听灯 {action} 失败，继续语音对话')
            except Exception as error:
                print(f'⚠️ 聆听灯 {action} 失败: {error}')
