# meeting-help

Meeting toolkit: speech-to-text transcription (Whisper + speaker diarization)

- [audio-transcriber](audio-transcriber/)：會議錄音轉逐字稿（Whisper + 發言人辨識），在本機執行
- [stream-scribe](stream-scribe/)：即時逐字稿（邊說邊出字，存成 JSON）。沒有 NVIDIA 顯示卡用 OpenAI 即時轉錄，有顯示卡可以改用本機 Faster-Whisper
- [meet-caption-recorder](meet-caption-recorder/)：Chrome 擴充功能，記錄 Google Meet 字幕與錄音
