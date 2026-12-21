"""可替換的串流 ASR adapter 介面。

每個 provider 實作一個 ASRAdapter。後端的 WebSocket 處理流程只透過這個介面跟 provider 溝通：

    await adapter.start_session(cfg)
    await adapter.send_audio(pcm_bytes)      # 重複呼叫，暫停時不呼叫
    async for ev in adapter.receive_events(): ...  # 另一個 task 持續讀
    await adapter.finish()                   # 停止：flush 剩餘音訊，之後 receive_events 會結束
    await adapter.close()                    # 一定會呼叫，釋放連線

事件的時間（start/end）是「送進 provider 的累積音訊時間」（不含暫停），由後端換算成 session 時間。
"""
from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import AsyncIterator, Literal, Optional


@dataclass
class ASRConfig:
    language: str = "auto"      # auto / zh / en
    sample_rate: int = 16000
    encoding: str = "pcm16"     # little-endian signed 16-bit
    channels: int = 1


@dataclass
class ASREvent:
    # partial：辨識中（可以被覆寫）；final：確認；notice：不中斷錄音的警告（例如某一段辨識失敗），text 是訊息
    type: Literal["partial", "final", "notice"]
    key: str                         # provider 端的語句識別；同一句的 partial / final 用同一個 key
    text: str
    start: Optional[float] = None    # 秒，provider 累積音訊時間；沒有可靠資訊就是 None
    end: Optional[float] = None
    language: Optional[str] = None
    # 這一句的用量（只有 final；服務有回報才有），例如 {"seconds": 6, "requests": 1}
    usage: Optional[dict] = None


class ASRError(Exception):
    """provider 回報錯誤（例如金鑰錯誤、連線中斷）。訊息會顯示給使用者，不能包含金鑰。"""


class ASRAdapter(abc.ABC):
    name: str = "base"
    is_mock: bool = False
    # provider 需要的音訊格式；前端依這個轉換（不可硬套 16 kHz 到不同服務）
    sample_rate: int = 16000

    @abc.abstractmethod
    async def start_session(self, config: ASRConfig) -> None: ...

    @abc.abstractmethod
    async def send_audio(self, chunk: bytes) -> None: ...

    @abc.abstractmethod
    def receive_events(self) -> AsyncIterator[ASREvent]:
        """非同步產生辨識事件；finish() 後把剩下的結果送完就結束。"""

    @abc.abstractmethod
    async def finish(self) -> None: ...

    @abc.abstractmethod
    async def close(self) -> None: ...
