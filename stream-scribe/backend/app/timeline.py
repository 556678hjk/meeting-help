"""把 provider 的「累積音訊時間」（不含暫停）換算成 session 時間（從開始錄音算起的實際經過時間，含暫停）。

每次開始或繼續錄音時記一個錨點 (音訊時間, session 時間)。音訊時間 t 落在哪個錨點之後，
就用那個錨點換算：session = 錨點 session 時間 + (t - 錨點音訊時間)。

provider 會在每句前面多留一點音訊（OpenAI 約 0.3 秒），所以繼續錄音後的第一句，開頭可能落在暫停之前一點點。
這種情況（跨過錨點不到 SNAP 秒）把開頭對齊到繼續錄音的那一刻，不然時間會早了一整段暫停。
"""
from __future__ import annotations

import bisect
import time
from typing import Callable, Optional


SNAP = 0.5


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

    @property
    def resumed_at(self) -> float:
        """最近一次開始或繼續錄音時的 session 時間。"""
        return self._anchors_session[-1]

    def span(self, start: Optional[float], end: Optional[float]) -> tuple[Optional[float], Optional[float]]:
        """一句話的開始、結束時間。開頭只因為前置緩衝跨過暫停時，對齊到繼續錄音那一刻。"""
        if start is not None and end is not None:
            i = max(0, bisect.bisect_right(self._anchors_audio, end) - 1)
            anchor = self._anchors_audio[i]
            if start < anchor and anchor - start <= SNAP:
                start = anchor
        return self.to_session(start), self.to_session(end)

    def to_session(self, audio_t: Optional[float]) -> Optional[float]:
        if audio_t is None:
            return None
        # 落在錨點上時算後面那段（繼續錄音後的第一個音），所以用 bisect_right
        i = max(0, bisect.bisect_right(self._anchors_audio, audio_t) - 1)
        return round(self._anchors_session[i] + (audio_t - self._anchors_audio[i]), 3)
