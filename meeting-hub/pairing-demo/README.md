# Meeting Hub 手機配對：隔離原型
此測試只展示合成會議，完全沒有原會議資料、API 金鑰、音訊、逐字稿或資料庫連線。桌面管理與手機入口分別綁定 127.0.0.1:8790/8791；各自獨立 ASGI 路由，手機端沒有管理 API。桌面只允許 Serve 驗證的指定使用者；實際對外部署前，手機端應另設專屬 HTTPS 網域及獨立程序，且僅代理手機端。測試時不使用 Funnel、不暴露原 Hub。現有使用者須連 Tailscale 才能測試私人路由，日後公開手機入口不須安裝 Tailscale。
配對方式：URL fragment 存邀請 ID（不送 proxy）、QR 只有網址，不含配對碼；6 位數驗證碼 5 分鐘有效，最多 5 次嘗試，成功即失效。會話隨機令牌以雜湊保存，Secure/HttpOnly/SameSite Strict cookie，1 小時內有效，桌面可撤銷。配對資料在記憶體，程序重啟會失效。配對碼只能證明手機端取得邀請及代碼，不能證明法律上或物理上是同一人；如要跨會議使用個人帳號，建議 Google OIDC 或 passkey。正式環境仍需獨立程序、資料隔離、共享狀態持久化、速率限制、來源檢查、反代理配置查核及安全測試。
依賴 FastAPI、uvicorn、qrcode 8.2。測試另用 pytest 與 httpx。設 PAIR_OWNER_LOGIN、PAIR_ADMIN_BASE、PAIR_GUEST_BASE 後在隔離環境執行 python app.py。設定值勿寫入 Git。沒有啟動錄音或付費 API。

配對狀態顯示訪客自訂裝置名稱、粗略系統／瀏覽器與配對時間，僅管理端可見，資料存於記憶體。不保存 IP、原始 UA、硬體 ID 或指紋；瀏覽器資料可能不準確，不能作為本人身分證明。
