# StreamScribe — 即時逐字稿

用麥克風錄音，說話的同時就看到逐字稿持續更新（中文繁體／英文），可以開啟中英即時翻譯，結束後每場錄音存成一個 JSON 檔。不用資料庫、不用登入。

第一次使用請看「[第一次使用](#第一次使用windows)」，操作方式看「[怎麼使用](#怎麼使用)」。

## 第一次使用（Windows）

1. 先安裝 [Python 3.10 以上](https://www.python.org/downloads/)（勾選 Add to PATH）和 [Node.js 18 以上](https://nodejs.org/)
2. **OpenAI 金鑰**：如果同一個資料夾的 audio-transcriber 已經設定過 OpenAI 金鑰，會直接共用，不用再設定。否則複製 `.env.example` 成 `.env`，填入 `OPENAI_API_KEY=sk-...`
3. （只有 NVIDIA 顯示卡、想用本機模型）雙擊 **`install_local.bat`**
4. 雙擊 `.\stream-scribe\start.bat` （在 meeting-help 底下直接執行會找不到檔案）
   - 第一次會自動安裝套件、建置前端（幾分鐘）
   - 完成後瀏覽器會打開 http://127.0.0.1:8770
   - 黑色視窗要保持開著，關掉就會停止
5. 選語言和辨識服務，按「● 開始錄音」，瀏覽器問要不要使用麥克風時按「允許」

前端程式有更新時（包括 `git pull` 拉下新版），`start.bat` 會自動重新建置前端，不用手動刪除任何資料夾；`package.json` 有變動時也會先自動安裝套件。

## 怎麼使用

### 錄音

1. 打開 http://127.0.0.1:8770（`start.bat` 會自動打開），在上方的「**錄音**」頁
2. **標題**：可以留空，會自動用「錄音 日期 時間」
3. **語言**
   - 自動偵測（中英混合）：預設，適合中英夾雜的會議
   - 中文（繁體）／英文：確定只講一種語言時選這個，會比較準
4. **辨識服務**
   - 沒有 NVIDIA 顯示卡的電腦：固定是 OpenAI 即時轉錄，不用選
   - 有 NVIDIA 顯示卡的電腦：從下拉選單選「本機 Faster-Whisper」或「OpenAI 即時轉錄」，下次打開會記得上次的選擇
   - 下面一行小字會說明錄音會不會傳出去、大約多少錢
   - **中英即時翻譯**：要的話勾起來（下次會記得）。每一句確認後，中文翻成英文、英文翻成繁體中文，譯文顯示在原文下方。詳見「[中英即時翻譯](#中英即時翻譯)」
5. 按「**● 開始錄音**」，第一次瀏覽器會問要不要使用麥克風，按「允許」
6. 開始說話。上方的狀態列會顯示：
   - 狀態（錄音中／已暫停…）、麥克風權限、連線狀態、錄音時間
   - **音量條**：說話時綠色的條要會動。不動代表麥克風沒有收到聲音，請檢查 Windows 的麥克風設定
7. 文字出現在「即時逐字稿」：
   - **灰色**：辨識中，還會變動
   - **黑色**：已經確認，而且已經存檔。說完一句、停頓約 0.6 秒後，灰色會變成黑色
   - 左邊的時間是從按下開始錄音算起（**包含暫停的時間**）
   - 有開翻譯時，黑色那句下面先出現灰色的「翻譯中…」，約 1 秒後換成**藍色的譯文**
8. 需要中斷時按「**⏸ 暫停**」，要繼續按「**▶ 繼續**」。暫停時不會送出音訊（用 OpenAI 時也不計費），時間會繼續算
9. 結束時按「**■ 停止並儲存**」。程式會把最後一句送出去並等待結果（最多 10 秒），完成後會出現「已儲存 N 段文字」和連到這份逐字稿的連結

其他：

- 「自動捲動」打勾時，畫面會一直捲到最新的文字；想往回看時把勾拿掉
- 「複製全文」會複製已確認（黑色）的文字，每行前面有時間，可以直接貼到 Word 或訊息；有譯文時放在原文下一行
- 錄音中可以切到「歷史紀錄」頁看別的逐字稿，錄音不會中斷
- **錄音中不要關掉或重新整理這個分頁**（會中斷錄音；瀏覽器會先跳出提醒）。已確認的文字不會不見

### 歷史紀錄

上方的「**歷史紀錄**」頁會列出所有存過的逐字稿（最新的在最上面），每一筆顯示標題、狀態、用的辨識服務、日期、長度、段數和開頭幾句。

- 點標題可以打開整份逐字稿
- **JSON**：下載完整資料（含每段的時間、語言）
- **TXT**：下載純文字，每行是「[時間] 文字」，有譯文時放在下一行（「→ 譯文」）
- 有譯文的逐字稿會多一個「顯示翻譯」勾選框，拿掉勾就只看原文（複製全文也只會複製原文）
- **刪除**：會先確認，刪除後無法復原。錄音中的那一場不能刪除
- 打開一份逐字稿後，也可以「複製全文」

逐字稿檔案存在 `data/transcripts/` 資料夾，也可以直接備份或複製這個資料夾。

### 畫面上的提示是什麼意思

| 提示 | 意思／該怎麼做 |
|---|---|
| 沒有麥克風權限 | 點網址列左邊的圖示，允許使用麥克風，再按一次「開始錄音」 |
| 找不到麥克風 | 確認麥克風已經接上，並在 Windows 設定裡啟用 |
| OpenAI 即時轉錄：沒有設定 OPENAI_API_KEY | 見「第一次使用」第 2 步設定金鑰 |
| 與 OpenAI 的連線中斷，已自動重新連線 | 程式已經自己處理，繼續錄就好 |
| 這一段的文字遺失／這一段辨識失敗 | 那一句沒有辨識到，其他句子不受影響 |
| 等待最後結果逾時：最後一段文字可能不完整 | 按停止後太久沒有收到最後一句的結果，最後一句可能缺漏 |
| 與伺服器的連線中斷（紅色） | 錄音已經停止，已確認的文字都已存檔。確認黑色視窗（`start.bat`）還開著，再按「開始錄音」開新的一場 |
| 歷史紀錄裡的「中斷」 | 錄音中途斷線或程式被關掉，只保留到中斷前已確認的文字 |
| 有一句沒有翻譯成功／（這句翻譯失敗） | 那一句沒有譯文，逐字稿和其他句子的翻譯不受影響 |
| 停止時還有 N 句沒翻譯完 | 按停止後最多再等 10 秒翻譯，逾時的句子不會有譯文 |
| 中英即時翻譯：無法使用 | 翻譯要用 OpenAI 的文字模型，需要 `OPENAI_API_KEY`（見「第一次使用」第 2 步） |
| 模擬模式（黃色橫幅） | 目前不是真實辨識，文字是固定的示範句子。通常是還沒設定 OpenAI 金鑰 |

### 讓辨識更準

- 麥克風靠近說話的人；會議室建議用外接的全向會議麥克風
- 盡量一次一個人說話，同時說話很容易辨識錯
- 確定只講一種語言時，語言選固定的（中文或英文）
- 句子之間自然停頓一下，文字會比較快確認
- 筆電喇叭外放的聲音也會被錄進去；線上會議建議戴耳機，或只錄現場的聲音
- 人名、專有名詞容易聽錯（例如實測時「BIM」被聽成「變」），重要的內容請再核對

## 中英即時翻譯

勾選「中英即時翻譯」後，每一句**確認後**（變成黑色時）自動翻成另一種語言：

- 中文 → 英文；英文 → 繁體中文（台灣用語）；中英混合的句子以中文為準，翻成英文
- 只有數字或符號的句子不翻
- 辨識中的灰色文字不翻（一直在變，翻了也會被蓋掉，只會多花錢）
- 翻譯時會附上前兩句當上下文（只用來理解，不會翻），代名詞和專有名詞比較不會翻錯
- 譯文和原文一起存在 JSON（每段的 `translation`、`translation_language`），TXT 匯出也會帶出

**用什麼翻**：OpenAI 的文字模型 `gpt-5.4-mini`，不開推理模式（最快）。實測每句在確認後 **0.8–1.2 秒**出現譯文。

**會傳出去的資料**：辨識出的**文字**（不是錄音）會傳到 OpenAI。就算辨識用的是本機 Faster-Whisper（錄音不離開電腦），開翻譯也會把文字傳出去，畫面上有標示。

**費用**：照 OpenAI 文字模型的用量計費（每句大約一百多個 token，前後文也算在內），和語音轉錄分開算。模擬模式用「【模擬翻譯】」，不連網、不花錢。

翻譯失敗（網路問題、額度用完）時，那一句沒有譯文，**錄音和逐字稿照常進行**。

## 用哪一種辨識

| 電腦 | 可以用的辨識服務 |
|---|---|
| **沒有 NVIDIA 顯示卡** | 只有 **OpenAI 即時轉錄**（錄音會傳到 OpenAI） |
| **有 NVIDIA 顯示卡** | 在畫面上選 **本機 Faster-Whisper**（錄音不離開電腦、免費）或 **OpenAI 即時轉錄** |

程式啟動時會自動偵測（用 `nvidia-smi`），畫面右上角會顯示偵測結果。

另外有一個**模擬模式**，只用來測試錄音和存檔流程：它不會辨識你說的內容，只會顯示「【模擬】」開頭的固定句子。只有在沒有任何真實服務可用（例如還沒設定 OpenAI 金鑰），或設定 `ENABLE_MOCK=1` 時才會出現。

### OpenAI 即時轉錄

- 模型預設 `gpt-live-transcribe`：邊說邊出字。實測中文、英文的第一段文字約在開始說話後 **1.2–1.4 秒**出現
- 費用約 **US$0.017／分鐘**，只計算有說話的部分，安靜時不送音訊。1 小時的會議大約 US$0.5–1
  - 可以改用 `gpt-transcribe`（約 US$0.0045／分鐘），但要等一句講完才會出字（在 `.env` 設定 `OPENAI_TRANSCRIBE_MODEL`）
  - 價格來源：OpenAI 官方價目表（2026-12 查閱），以 OpenAI 帳單為準
- `gpt-live-transcribe` 的中文輸出是簡體，程式會自動用 OpenCC 轉成繁體（台灣用語）
- **錄音會即時傳到 OpenAI。錄製別人的聲音前，請先取得對方同意。**

### 本機 Faster-Whisper（只有 NVIDIA 顯示卡）

- 錄音不會離開電腦，不用錢
- 說話中每 2 秒重新辨識一次這一句（灰色字），一句講完再完整辨識一次（黑色字）
- 第一次使用要先執行 `install_local.bat`（約 1.5 GB），模型 large-v3 約 3 GB。如果 audio-transcriber 已經下載過，會直接共用
- 第一次開始錄音時要載入模型，會等比較久

## 硬體需求（預估）

### 使用 OpenAI 即時轉錄（沒有顯示卡的電腦也可以）

辨識在 OpenAI 做，這台電腦只負責錄音、切句、轉送，需求很低：

| 項目 | 需求 |
|---|---|
| CPU／記憶體 | 一般文書筆電即可（2 核心、4 GB 記憶體以上） |
| 顯示卡 | 不需要 |
| 麥克風 | 內建或外接都可以；會議室建議用外接麥克風，辨識會準很多 |
| 瀏覽器 | 新版 Chrome、Edge（建議）、Firefox 或 Safari |
| 網路 | 說話時上傳約 **0.5 Mbps**（24 kHz、16-bit、單聲道 = 384 kbps，送給 OpenAI 時再加上 base64 編碼約多 1/3），安靜時不上傳；網路越穩，延遲越低 |
| 硬碟 | 逐字稿 JSON 很小，1 小時的會議大約幾十到一百多 KB；預設不存錄音 |
| 軟體 | Python 3.10 以上、Node.js 18 以上（只有建置前端時需要） |

### 使用本機 Faster-Whisper

即時逐字稿要「一邊錄、一邊辨識」，辨識速度必須比說話快很多：說話中每 2 秒要重新辨識一次整句，所以速度至少要是錄音長度的 **5–6 倍以上**，文字才能在 1–2 秒內出現。

用 [audio-transcriber](../audio-transcriber/) 和這個專案在兩台電腦上的實測：

| 電腦 | 實測（large-v3） | 能不能即時 |
|---|---|---|
| **NVIDIA RTX 2060 SUPER（8 GB 顯示記憶體）** | 約為錄音速度的 20 倍（46 秒錄音約 2 秒） | **可以**，延遲預估約 2–4 秒（還沒有在這台實測過 StreamScribe） |
| **筆電：Intel Core Ultra 5 228V、Intel Arc 130V 內顯、32 GB**（沒有 NVIDIA 顯示卡，用 CPU） | StreamScribe 實測：12 秒的語音花了 43 秒才辨識完 | **不行**（所以這類電腦只提供 OpenAI） |

建議的硬體（估計值，實際要測過）：

- **NVIDIA 顯示卡、6 GB 以上顯示記憶體**（RTX 2060 / 3060 等級或更好），驅動程式要支援 CUDA 12
  - faster-whisper large-v3 用 float16 大約需要 4–5 GB 顯示記憶體
- 硬碟：CUDA 執行檔約 1.5 GB、large-v3 模型約 3 GB
- 只有 CPU 或 Intel／AMD 內顯：跟不上即時，請用 OpenAI

## 一般命令列（Windows PowerShell／macOS／Linux）

```bash
# 後端
cd stream-scribe/backend
python -m venv .venv
# Windows：.venv\Scripts\activate　　macOS/Linux：source .venv/bin/activate
pip install -r requirements.txt
# 有 NVIDIA 顯示卡、想用本機模型時再加：pip install -r requirements-local.txt

# 前端（建置一次，由後端一起提供網頁）
cd ../frontend
npm install
npm run build

# 啟動（在 backend 資料夾）
cd ../backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8770
# 打開 http://127.0.0.1:8770
```

### 開發模式（前端改了馬上看到）

```bash
# 終端機 1：後端
cd stream-scribe/backend
.venv/Scripts/python -m uvicorn app.main:app --port 8770 --reload   # macOS/Linux 用 .venv/bin/python

# 終端機 2：前端（Vite，API 和 WebSocket 會自動轉給 8770）
cd stream-scribe/frontend
npm run dev
# 打開 http://127.0.0.1:5173
```

## 環境變數

複製 `.env.example` 成 `.env`（放在 `stream-scribe/` 或 `stream-scribe/backend/`）。**API key 只放在後端的 `.env`，不要加入 Git，也不會傳到瀏覽器。**

| 變數 | 預設 | 說明 |
|---|---|---|
| `OPENAI_API_KEY` | （借用 audio-transcriber/.env） | OpenAI 金鑰 |
| `OPENAI_TRANSCRIBE_MODEL` | `gpt-live-transcribe` | 或 `gpt-transcribe`（便宜，但講完一句才出字） |
| `ASR_PROVIDER` | `openai` | 預設的辨識服務：`openai`、`local`、`mock`；畫面上可以改選（依上面的規則） |
| `LOCAL_WHISPER_MODEL` | `large-v3` | 本機模型（也可以用 `large-v3-turbo`，較快） |
| `LOCAL_PARTIAL_INTERVAL` | `2` | 本機模型說話中每隔幾秒更新一次 |
| `VAD_END_SILENCE_MS` | `600` | 安靜多久算一句結束（毫秒） |
| `ENABLE_MOCK` | `0` | `1` = 選單裡一直有模擬模式 |
| `CHUNK_MS` | `100` | 每包音訊的長度（毫秒） |
| `FINAL_TIMEOUT_SECONDS` | `10` | 停止後等待最後結果的時間 |
| `OPENCC_TRADITIONAL` | `1` | 中文結果轉繁體（台灣用語） |
| `OPENAI_TRANSLATE_MODEL` | `gpt-5.4-mini` | 中英即時翻譯用的文字模型 |
| `TRANSLATE_CONTEXT` | `2` | 翻譯時附上前面幾句當上下文（`0` = 不附） |
| `DATA_DIR` | `data/transcripts` | 逐字稿 JSON 的位置 |

## 運作方式

```
麥克風 → AudioWorklet（轉成服務要的取樣率：OpenAI 24 kHz、本機 16 kHz）→ 每 100 ms 一包
      → WebSocket → 後端 → VAD 切句（WebRTC VAD）→ OpenAI 或本機 Whisper
      → partial（灰色，只在畫面上）/ final（黑色，立刻寫入 JSON）→ 瀏覽器
      → （有開翻譯）final 在背景送去翻譯 → translation（寫入 JSON）→ 瀏覽器
```

- **斷句只做一次**：OpenAI 的 `gpt-live-transcribe` 不支援伺服器端斷句，本機 Whisper 也不做，所以由後端用 WebRTC VAD 判斷一句話結束（安靜 0.6 秒，或一句超過 12 秒時遇到短暫停頓）
- **時間**：每段的開始時間從按下開始錄音算起，**包含暫停的時間**
- **OpenAI 連線中斷**：自動重新連線，並重送正在說的這一句。已經送出、還沒拿到結果的句子救不回來，畫面會明確顯示「這一段的文字遺失」
- **斷線（瀏覽器和後端之間）**：明確顯示「連線中斷」，已確認的文字保留，不會自動重連或假裝成功

## 資料存放

- 每場錄音一個檔案：`data/transcripts/<日期>_<session_id>.json`（UTF-8），裡面記錄用了哪一種辨識（`asr_provider`）
- 只有確認過的文字（final）會寫入；辨識中的文字只在畫面上
- 寫入方式：每個 session 一把鎖、先寫暫存檔再取代，寫到一半當機也不會壞檔
- 狀態：`recording`、`paused`、`completed`、`interrupted`（中斷）、`error`
  - 錄音中伺服器被關掉的話，下次啟動時會自動標成 `interrupted`，已確認的文字保留
  - `complete: false` 表示停止時等待最後結果逾時，最後一段可能不完整
- 預設**不存錄音**，只存文字
- 逐字稿、`.env` 已經列在 `.gitignore`，不會加入 Git

## 測試

```bash
cd stream-scribe/backend
.venv/Scripts/python -m pytest -q        # 69 項（不連網、不花錢）

cd ../frontend
npm run typecheck                        # 前端型別檢查

# 端對端：先啟動後端，再送音訊（WAV 必須是 PCM16 mono，取樣率 = OpenAI 24000 / 本機 16000）
node ../scripts/smoke_e2e.mjs --provider openai --wav 測試語音.wav
node ../scripts/smoke_e2e.mjs --provider openai --translate --wav 中文.wav --wav 英文.wav   # 加上翻譯
```

自動測試涵蓋：JSON 讀寫與去重、並行寫入、path traversal、異常結束後的復原、暫停時間換算、VAD 斷句、服務選擇規則（有沒有顯示卡）、OpenAI 協定（用假的 OpenAI 伺服器：partial/final、結果順序顛倒、重複事件、辨識失敗、連線中斷後重連與重送、commit 後斷線）、靜音、停止時的 flush 與逾時、斷線、錯誤的音訊格式；翻譯（中英判斷、上下文、背景翻譯並存檔、失敗不中斷錄音、停止時的逾時、沒有金鑰、OpenAI 請求格式與重試）。

### 實測紀錄（2026-12-17，Intel Core Ultra 5 228V 筆電，OpenAI gpt-live-transcribe）

用 Windows 內建的語音合成（台灣中文 Hanhan、英文 Zira）產生語音，以真實速度送進後端：

| 項目 | 結果 |
|---|---|
| 中文 | 「我們今天要討論施工圖說的辨識方法，下週之前請大家把資料整理好。」完全正確（已轉繁體） |
| 英文 | 「Let's review the BIM model first, and then we will check the schedule.」完全正確 |
| 中英混合 | 「這個**變** model我們下週 review一下。」（BIM 被聽成「變」，合成語音的發音不標準也有影響） |
| 首次 partial 延遲 | 1.23–1.42 秒（開始說話 → 第一段文字） |
| final 延遲 | 0.49–1.17 秒（停止說話 → 確認），其中 0.6 秒是等待判斷一句結束 |
| 長時間 | 連續 3 分鐘、27 句：全部確認並存檔，沒有遺失、重複或錯誤 |

**中英即時翻譯**（2026-12-18，同一台筆電，`gpt-5.4-mini`）：中、英各兩段合成語音交錯（約 30 秒，5 句），5 句都翻譯並存檔，譯文在每句確認後 0.79–1.24 秒出現。例如「我們下週要跟客戶開會，確認施工圖說的細節。」→「Next week we need to meet with the client to confirm the details of the construction drawings.」；「Can you send me the updated cost estimate by Friday?」→「你可以在星期五前把更新後的成本估算寄給我嗎？」

**還沒測的**：真人對著麥克風說話、會議室的多人和吵雜環境、1 小時以上的長時間錄音、本機 Faster-Whisper 在 NVIDIA 顯示卡上的實際延遲（這台筆電沒有顯示卡，只用 CPU 確認過程式能跑：12 秒語音花了 43 秒，辨識結果正確）。

## 新增其他辨識服務

後端定義了可替換的 ASR adapter（[backend/app/asr/base.py](backend/app/asr/base.py)）：`start_session()`、`send_audio()`、`receive_events()`、`finish()`、`close()`。參考 [openai_realtime.py](backend/app/asr/openai_realtime.py)，在 [providers.py](backend/app/asr/providers.py) 註冊。

## 已知限制

- 沒有發言人辨識（要看過整段錄音才分得準，適合錄完後用 audio-transcriber 處理）
- 斷線後不能接續同一場錄音，要重新開始一場（已確認的文字會保留在原本那場）
- OpenAI 官方文件沒有寫一個連線最長能用多久；斷線時會自動重連，但正在等結果的那一句可能遺失（畫面會提示）
- 翻譯只翻已確認的句子，所以譯文比原文晚約 1 秒出現；一句話被切成兩段時，兩段會分開翻
- 只在本機（127.0.0.1）使用；如果要給其他電腦連，需要 HTTPS/WSS、登入驗證和存取控制
