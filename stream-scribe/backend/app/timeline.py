"""把 provider 的「累積音訊時間」（不含暫停）換算成 session 時間（從開始錄音算起的實際經過時間，含暫停）。

每次開始或繼續錄音時記一個錨點 (音訊時間, session 時間)。音訊時間 t 落在哪個錨點之後，
就用那個錨點換算：session = 錨點 session 時間 + (t - 錨點音訊時間)。
"""
from __future__ import annotations

import bisect
import time
from typing import Callable, Optional


class Timeline:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._t0 = clock()
        self._audio_s = 0.0          # 已送出的音訊時間
        self._anchors_audio = [0.0]
        self._anchors_session = [0.0]
        self.paused = False

    def elapsed(self) -> float:
        return self._clock() - self._t0

    def add_audio(self, seconds: float) -> None:
        self._audio_s += seconds

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        if not self.paused:
            return
        self.paused = False
        self._anchors_audio.append(self._audio_s)
        self._anchors_session.append(self.elapsed())

    def to_session(self, audio_t: Optional[float]) -> Optional[float]:
        if audio_t is None:
            return None
        # 落在錨點上時算後面那段（繼續錄音後的第一個音），所以用 bisect_right
        i = max(0, bisect.bisect_right(self._anchors_audio, audio_t) - 1)
        return round(self._anchors_session[i] + (audio_t - self._anchors_audio[i]), 3)
