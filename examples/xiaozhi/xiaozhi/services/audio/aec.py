"""Echo cancellation, so wake words are heard while 小七 is talking.

The speaker sends one microphone together with a hardware loopback of its own
playback, sample-aligned (see the client's echo_ref). A linear subband
canceller subtracts the playback from the microphone and leaves whoever talks
over it untouched. WebRTC's AEC3 was tried first: its residual-echo suppressor
also suppressed the talker and missed most wake words
(docs/xiaoai-barge-in-test.md).

Per frequency bin, the echo is modeled as the last `taps` reference frames
times a transfer function, estimated from exponentially averaged
cross-spectra. Speech from the room is uncorrelated with the playback, so it
barely disturbs the long average and the filter needs no double-talk detector.
The filter only learns while something is playing and is kept in between: the
echo path is the speaker's own enclosure and hardly changes.
"""

import numpy as np


class SubbandEchoCanceller:
    def __init__(
        self,
        sample_rate=16000,
        n_fft=1024,
        hop=256,
        taps=8,
        tau_s=3.0,
        solve_every=4,
        history_s=2.0,
    ):
        self.n_fft, self.hop, self.taps = n_fft, hop, taps
        self.solve_every = max(1, int(solve_every))
        self.sample_rate = sample_rate
        self.window = np.sqrt(np.hanning(n_fft + 1)[:n_fft])
        self.lam = float(np.exp(-hop / (sample_rate * tau_s)))
        bins = n_fft // 2 + 1
        self.rxx = np.tile(np.eye(taps, dtype=np.complex128) * 1e-12, (bins, 1, 1))
        self.rxy = np.zeros((bins, taps), dtype=np.complex128)
        self.filter = np.zeros((bins, taps), dtype=np.complex128)
        self.history = np.zeros((bins, taps), dtype=np.complex128)
        self.frames = 0
        # Frames are formed from the last n_fft samples; start as if preceded
        # by silence so output length always equals input length.
        self._mic = np.zeros(n_fft - hop)
        self._ref = np.zeros(n_fft - hop)
        self._overlap = np.zeros(n_fft)
        self._norm = np.zeros(n_fft)
        self._out = np.zeros(hop)  # finished samples not yet returned
        self._echo = np.zeros(hop)  # and the echo removed from them
        self.delay = n_fft  # samples from input to output
        # Recent output and echo estimate, for judging a wake word heard
        # during playback (see near_end_ratio_db).
        self._recent = int(history_s * sample_rate)
        # Publish both channels and their sample positions together. KWS and
        # VAD read them on other threads, often behind the latest packet.
        self._recent_audio = (np.zeros(0), np.zeros(0), 0, None)
        self.ref_active = False
        self._mic_power = self._out_power = 0.0

    @property
    def recent_end(self):
        return self._recent_audio[2]

    @staticmethod
    def reference_active(ref, music=False):
        # Ignore quantisation noise from a nearly muted music mixer (S16).
        if not music:
            return bool(np.any(ref))
        return bool(len(ref) and np.mean(np.square(ref, dtype=np.float64)) >= 4)

    def process(self, mic, ref, *, music=False, position=None):
        """mic, ref: float arrays of equal length. Returns as many cleaned
        samples, delayed by `self.delay`."""
        mic = np.asarray(mic, dtype=np.float64)
        ref = np.asarray(ref, dtype=np.float64)
        self._mic = np.concatenate([self._mic, mic])
        self._ref = np.concatenate([self._ref, ref])
        outs, echoes = [self._out], [self._echo]
        while len(self._mic) >= self.n_fft:
            out, echo = self._frame(self._mic[: self.n_fft], self._ref[: self.n_fft], music)
            outs.append(out)
            echoes.append(echo)
            self._mic = self._mic[self.hop :]
            self._ref = self._ref[self.hop :]
        out, echo = np.concatenate(outs), np.concatenate(echoes)
        n = len(mic)
        result, self._out = out[:n], out[n:]
        self._echo = echo[n:]
        self._remember(result, echo[:n], music, position)
        return result

    def _frame(self, mic, ref, music):
        n, hop, w = self.n_fft, self.hop, self.window
        x = np.fft.rfft(ref * w)
        y = np.fft.rfft(mic * w)
        self.history[:, 1:] = self.history[:, :-1]
        self.history[:, 0] = x
        self.ref_active = self.reference_active(ref[-hop:], music)
        if self.ref_active:
            h = self.history
            self.rxx *= self.lam
            self.rxx += (1 - self.lam) * h[:, :, None] * np.conj(h[:, None, :])
            self.rxy *= self.lam
            self.rxy += (1 - self.lam) * y[:, None] * np.conj(h)
            if self.frames % self.solve_every == 0:
                trace = np.trace(self.rxx, axis1=1, axis2=2).real
                loading = trace / self.taps * 1e-3
                if music:
                    # A sustained tone leaves most bins almost unexcited.
                    # Don't fit mic noise there: the next broadband attack
                    # would turn those large coefficients into a loud burst.
                    loading = np.maximum(loading, trace.max() / self.taps * 1e-7)
                reg = np.eye(self.taps) * (loading[:, None, None] + 1e-12)
                self.filter = np.linalg.solve(np.conj(self.rxx) + reg, self.rxy[:, :, None])[:, :, 0]
            self.frames += 1
        echo = np.sum(self.filter * self.history, axis=1)
        e = np.fft.irfft(y - echo, n) * w
        self._overlap += e
        self._norm += w * w
        out = self._overlap[:hop] / np.maximum(self._norm[:hop], 1e-6)
        self._overlap = np.concatenate([self._overlap[hop:], np.zeros(hop)])
        self._norm = np.concatenate([self._norm[hop:], np.zeros(hop)])
        if self.ref_active:
            m = mic[:hop]
            self._mic_power = 0.95 * self._mic_power + 0.05 * float(np.mean(m * m))
            self._out_power = 0.95 * self._out_power + 0.05 * float(np.mean(out * out))
        # Echo estimate for the same output samples: what was removed.
        return out, mic[:hop] - out

    def _remember(self, out, echo, music, position):
        prev_out, prev_echo, end, music_since = self._recent_audio
        if position is None:
            position = end
        if position != end:
            prev_out = prev_echo = np.zeros(0)
            music_since = None
        if music and music_since is None:
            music_since = position + self.delay
        self._recent_audio = (
            np.concatenate([prev_out, out])[-self._recent :],
            np.concatenate([prev_echo, echo])[-self._recent :],
            position + len(out), music_since if music else None,
        )

    def reduction_db(self):
        """Smoothed echo reduction while something plays (None before that)."""
        if self._mic_power <= 0 or self._out_power <= 0:
            return None
        return 10 * np.log10(self._mic_power / self._out_power)

    def near_end_ratio_db(self, window_s=1.5, slice_s=0.3, *, music=False, end=None):
        """Cleaned vs removed power at 300–3400 Hz, before input gain.

        For TTS, use the loudest slice (measured ≥ −13 dB for a call at
        3 m, volume 75, −20 dB for leakage). For music, look for near-end
        evidence across slices up to the reader's exclusive sample `end`.
        None means not enough evidence to reject a detection.
        """
        out, echo, latest, music_since = self._recent_audio
        end = latest if end is None else end
        first = max(latest - len(out), end - int(window_s * self.sample_rate))
        if music:
            if music_since is None:
                return None
            first = max(first, music_since)
        size = int(slice_s * self.sample_rate)
        if size <= 0 or end > latest or end - first < size:
            return None
        step = max(1, size // 3)
        freqs = np.fft.rfftfreq(size, 1 / self.sample_rate)
        band = (freqs >= 300) & (freqs <= 3400)
        window = np.hanning(size) if music else 1.0
        powers = []
        # Keep the original TTS slice alignment; anchor music at the hit.
        starts = range(end - size, first - 1, -step) if music else range(first, end - size + 1, step)
        for start in starts:
            i = len(out) - (latest - start)
            o = np.abs(np.fft.rfft(out[i : i + size] * window))[band]
            e = np.abs(np.fft.rfft(echo[i : i + size] * window))[band]
            powers.append((float(o @ o), float(e @ e)))
        loudest = max(powers, key=lambda p: p[0])
        if music:
            # A drum hit can be louder than a caller. Look for a caller in
            # any substantial slice, not just the loudest one. Fail open
            # without a measurable removed echo (8 S16 RMS in speech band).
            floor = 8 ** 2 * size * float(window @ window) / 2
            candidates = [(o, e) for o, e in powers if o >= loudest[0] * 0.03]
            if any(e < floor for o, e in candidates):
                return None
            po, pe = max(candidates, key=lambda p: p[0] / p[1])
        else:
            po, pe = loudest
        return float(10 * np.log10((po + 1e-12) / (pe + 1e-12)))
