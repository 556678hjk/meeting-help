# Meeting Hub

錄音 → 即時逐字稿 → 會後重點 → 進階分析/校訂 → 會議報告

Meeting Hub 是獨立的整合介面，沿用本 repository 的 StreamScribe 與 audio-transcriber。兩個原專案可以繼續獨立執行。

## 功能

- 一鍵錄音、即時字幕、可選擇保留 WAV；付費模式可選中英翻譯。
- 既有錄音或上傳音檔進階分析，完成後可重新分析。原始結果和人工作業版本分開保存。
- 逐字稿校訂：點選時間戳播放、段落循環、發言人名稱與歸屬、逐段修改；不得將未辨識身分視為確認身分。
- 會後重點與會議報告可視編輯、歷史查閱、Markdown 下載、可勾選待辦清單。
- 訂正資料庫：儲存校訂時記住改正的錯字，之後的即時錄音與 API 音檔辨識自動訂正並標示「自動訂正」，可還原原文；與 audio-transcriber 共用，只存在本機，不傳送到 API。詳見 [shared/README.md](../shared/README.md)。
- 歷史會議支援垃圾桶、復原及三次不同位置的永久刪除確認。刪除僅限 Hub 資料及本身已關聯音檔，獨立工具的原始錄音不受影響。

## 運算模式

| 功能 | 本機免費 | API 付費 |
| --- | --- | --- |
| 即時語音辨識 | Faster-Whisper large-v3（依現有服務） | gpt-live-transcribe |
| 即時翻譯 | 不提供 | 現有服務設定的 OpenAI 模型 |
| 音檔辨識 | 本機 Whisper；可用 pyannote 發言人分離 | gpt-transcribe 或 gpt-4o-transcribe-diarize |
| 會後重點 | 本機原文摘錄 | AI 摘要 |
| 會議報告 | Qwen2.5-3B-Instruct Q4_K_M，完全本機 | 既有 OPENAI_MODEL（預設 gpt-5.4-mini） |

付費請求需使用者操作確認，歷史會議保存供應商實際回報的 token、音訊秒數或未回報狀態；沒有的數據不估算。AI 摘要仍需人工確認。

## 安裝與執行

1. 依 StreamScribe、audio-transcriber 自身 README 啟動兩個服務；Hub 預設使用 localhost 的 8771、8765。兩服務需支援既有本機 API、PCM worklet 及適當的授權。
2. 在 Hub 使用獨立 Python 環境安裝 requirements.txt；若本機已建立共用預覽環境，可沿用對應依賴。
3. 在受信任的本機或經過身分驗證的私人代理上啟動 Hub。設定 PREVIEW_OWNER_LOGIN 為兩個本機工具認可的使用者識別值；MEETING_HUB_ORIGIN 為瀏覽器有效來源（預設 http://127.0.0.1:8785）。以 uvicorn hub_app:app --host 127.0.0.1 --port 8785 執行。**不要直接公開此服務**。遠端瀏覽與麥克風需使用受信任 HTTPS、驗證使用者身分及 Origin 的私人反向代理。
4. 付費模式沿用 audio-transcriber/.env 及 StreamScribe 的 API 設定；不將金鑰傳到前端。
5. 本機 AI 需另行下載官方 llama.cpp Windows Vulkan 發行檔 b11193，解壓到 local-llm/runtime/，並將 [Qwen2.5-3B-Instruct-GGUF](https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF) 的 qwen2.5-3b-instruct-q4_k_m.gguf 放在 local-llm/。模型 SHA-256：626b4a6678b86442240e33df819e00132d3ba7dddfe1cdc4fbb18e0a9615c62d。下載後模型推論只經 localhost。不自動退回付費 API。

## 測試與資料

執行 python meeting_store.py（合成資料的 SQLite 測試）；訂正資料庫的測試在 repo 根目錄執行 python -m unittest discover -s shared/tests。既有真人錄音、逐字稿、API 金鑰、資料庫、模型權重、私人預覽設定及中間開發快照均不納入 Git。不要把錄音服務對外公開。請取得參與者同意並適當管理會議內容。
