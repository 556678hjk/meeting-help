# StreamScribe — 即時逐字稿系統

## 1. 專案目標

請協助開發 StreamScribe，一個支援中文（繁體）及英文的即時語音轉文字網頁應用程式。使用者可以透過麥克風錄音，在說話時看到持續更新的逐字稿，結束後將完整逐字稿儲存為 JSON 檔案。

第一階段以可運作的 MVP 為目標，不使用 MongoDB、SQL 或其他資料庫，不需要登入系統。優先確保即時性、文字正確性與資料保存可靠性。

## 2. 技術架構

| 模組 | 建議技術 |
|---|---|
| Frontend | React + TypeScript + Vite |
| Audio Capture | MediaDevices API + AudioWorklet |
| Backend | Python + FastAPI + AsyncIO |
| Streaming | WebSocket |
| VAD | Silero VAD 或 ASR 服務內建 VAD |
| ASR | 可替換的串流 ASR API；本地 Faster-Whisper 作為後續選項 |
| Storage | 本地 JSON 檔案 |
| Optional | pyannote.audio、LLM 摘要與翻譯 |

先檢查現有 repository 與執行環境；若為空專案，依下列架構建立。不要假設 API key 已存在。選擇 ASR provider 前確認官方文件、串流協定、語言支援與音訊格式。API key 僅放在 backend 的環境變數。

```mermaid
flowchart TD
    A[Microphone] --> B[AudioWorklet]
    B --> C[Audio Buffer / Resampling]
    C --> D[WebSocket]
    D --> E[FastAPI]
    E --> F[Streaming ASR Provider]
    F --> G[Partial / Final Results]
    G --> H[Live Transcript UI]
    G --> I[JSON Storage]
```

## 3. 功能需求

### 3.1 音訊擷取與串流

- 提供開始、暫停、繼續、停止錄音功能。
- 顯示麥克風權限、連線狀態、錄音時間及音量指示。
- 使用 AudioWorklet 持續取得音訊，依 provider 規格轉換取樣率與格式；預設可採 16 kHz、mono、PCM16，但不可硬套至不同服務。
- 初始傳輸 chunk 建議 100 ms，可配置；避免等待完整錄音才傳送。
- 使用 WebSocket binary frames 傳送音訊，JSON messages 傳送控制指令與辨識結果。
- 暫停時不送入新音訊；時間戳記採 session 開始後的實際經過時間，包含暫停區間。若 provider 使用累積音訊時間，後端須轉換。
- 停止時先 flush 剩餘音訊，等待最終結果（設合理 timeout），再完成儲存。

### 3.2 即時語音辨識

- 定義可替換的 ASR adapter，例如 `start_session()`、`send_audio()`、`receive_events()`、`finish()`、`close()`。
- MVP 優先實作一個原生串流 provider；若沒有 API key，提供 mock adapter 測試 UI 與儲存，並明確標示模擬模式。
- 支援中文、英文與自動語言辨識（依 provider 能力）；繁體中文輸出可使用 OpenCC 作為可選後處理。
- 支援 partial 與 final 結果。Partial 可以反覆覆寫同一段文字，Final 則確認並保存，不能重複 append。
- 使用 VAD 或 provider endpointing 判斷語音區段；避免雙重 VAD 導致語音被截斷。
- 若後續導入 Faster-Whisper，可採 6 秒視窗、2 秒更新間隔作為初始實驗參數，處理重疊去重與時間對齊；這些數值需實測調整，不是固定最佳值。

### 3.3 前端介面

- 主畫面：錄音控制、語言設定、即時逐字稿、錄音狀態。
- Partial 以灰色或較淡文字呈現；Final 以正常文字呈現。
- 顯示每段開始時間；自動捲動，可手動關閉。
- 歷史紀錄頁：列出已保存的 session，可開啟、下載 JSON、匯出 TXT、刪除（需確認）。
- 提供複製完整逐字稿功能。
- 介面以繁體中文為主，簡潔且支援桌面與手機。

## 4. JSON 資料儲存

每場錄音建立一個獨立 JSON 檔案，例如 `data/transcripts/2026-12-17_<uuid>.json`。使用 UTF-8，不使用資料庫。

```json
{
  "schema_version": 1,
  "session_id": "example-session-uuid",
  "title": "研究會議",
  "created_at": "2026-12-17T05:00:00Z",
  "updated_at": "2026-12-17T05:00:20Z",
  "status": "completed",
  "language": "auto",
  "asr_provider": "configured-provider",
  "duration_seconds": 20.0,
  "segments": [
    {
      "segment_id": "S001",
      "start_time": 0.5,
      "end_time": 4.8,
      "speaker_id": null,
      "language": "zh-TW",
      "text": "我們今天要討論施工圖說的辨識方法。",
      "is_final": true
    },
    {
      "segment_id": "S002",
      "start_time": 5.2,
      "end_time": 8.6,
      "speaker_id": null,
      "language": "en",
      "text": "Let's review the BIM model first.",
      "is_final": true
    }
  ]
}
```

- Partial 僅保留在記憶體，不寫入正式逐字稿。
- 每次收到 final 結果即更新 JSON，不必等到錄音結束。
- 使用 session lock、temporary file + atomic replace，避免並行寫入與檔案損壞。
- 依 segment_id 去重；時間戳記以秒為單位，缺少可靠資訊時使用 null，不捏造精度。
- Session status 可為 recording、paused、completed、interrupted、error；異常終止後保留已確認的文字，重新啟動時辨識未完成 session。
- 歷史紀錄直接掃描 JSON 檔案；MVP 不建立額外索引資料庫。
- 預設不保存原始錄音。若未來需要錄音回放，再增加獨立音訊檔案及使用者選項。
- 不將逐字稿、API key 或錄音加入 Git；限制檔案路徑，避免 path traversal。

## 5. 通訊介面

建議 REST endpoints：

| Method | Endpoint | 功能 |
|---|---|---|
| POST | `/api/sessions` | 建立 session |
| GET | `/api/sessions` | 歷史清單 |
| GET | `/api/sessions/{id}` | 讀取逐字稿 |
| GET | `/api/sessions/{id}/export?format=json` | 匯出 JSON 或 TXT |
| DELETE | `/api/sessions/{id}` | 刪除已結束 session |
| WS | `/ws/transcribe/{id}` | 音訊串流及辨識事件 |

WebSocket 控制事件：`start`、`pause`、`resume`、`stop`；伺服器事件：`ready`、`partial`、`final`、`status`、`error`、`completed`。每個辨識事件包含 session_id、segment_id、text 及可用時間戳記。定義事件 schema 並驗證輸入。斷線時明確顯示狀態，保存已確認文字，不可默默遺失音訊或假裝成功重連。

## 6. 專案目錄

```text
StreamScribe/
├── CLAUDE.md
├── README.md
├── .env.example
├── .gitignore
├── frontend/
│   ├── src/
│   │   ├── components/
│   │   ├── hooks/
│   │   ├── pages/
│   │   └── services/
│   └── public/
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── api/
│   │   ├── asr/
│   │   ├── schemas/
│   │   └── storage/
│   ├── tests/
│   └── requirements.txt
└── data/
    └── transcripts/
```

## 7. 開發順序

1. 建立 frontend/backend、環境設定與 README。
2. 實作 JSON storage、session API 與單元測試。
3. 實作 WebSocket protocol、mock adapter 與即時文字 UI。
4. 串接麥克風、AudioWorklet、音訊轉換與真實 ASR provider。
5. 完成錄音控制、異常處理、final flush 與歷史紀錄匯出。
6. 進行中英文混合語音、長時間錄音、斷線與重複事件測試。
7. MVP 完成後才評估本地模型、說話者辨識、LLM 摘要及翻譯。

## 8. 驗收標準

- 可以在瀏覽器完成開始、暫停、繼續與停止錄音。
- 說話期間顯示 partial，收到 final 後正確替換，不出現重複文字。
- 停止錄音後最後一段語音能正確 flush；若逾時須提示資料可能不完整。
- JSON 可正常解析，重新啟動後可讀取歷史紀錄。
- 測試中文、英文、中英混合、靜音、拒絕麥克風權限、API 錯誤、斷線及重複 final 事件。
- 以實測紀錄首次 partial 延遲、final 延遲及長時間穩定性。初始目標：正常環境下首次 partial 約 1–2 秒內；非保證值，需依 provider 與網路調整。
- 本地開發預設 localhost；若公開部署，需 HTTPS/WSS、驗證及存取控制。使用雲端 ASR 前告知使用者音訊會傳至第三方服務，錄製他人語音前應取得適當同意。

## 9. 給 Claude Code 的工作指示

請先檢查 repository，提出簡短實作計畫，接著直接開始建立可運作的 MVP。不要只提供架構說明或程式碼片段。優先使用簡單、可維護的設計，不要引入不必要的資料庫或服務。

每個階段完成後執行對應測試，修正錯誤並更新 README，提供 Windows 與一般命令列的啟動方式、環境變數及 ASR 設定步驟。缺少 API key 時仍應能以明確標示的 mock 模式驗證流程；不得將模擬測試宣稱為真實語音辨識測試。若需要選擇付費服務或處理尚未確認的重大需求，先說明選項與限制。
