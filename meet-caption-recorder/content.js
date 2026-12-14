// Meet 字幕記錄器：讀取 Google Meet 即時字幕（含發言人），存到 chrome.storage.local
(() => {
  'use strict';

  // ---- Meet 的 DOM 選擇器（Google 改版時通常只需要改這裡）----
  const REGION_SELECTORS = [
    'div[role="region"][aria-label*="字幕"]',
    'div[role="region"][aria-label*="aption"]', // Captions / captions
    '.a4cQT',
    '[jsname="dsyhDe"]',
  ];
  const BLOCK_SELECTORS = '.nMcdL';
  const NAME_SELECTORS = '.NWpY1d, .KcIKyf, .zs7s8d';
  const TEXT_SELECTORS = '.ygicle, .bh44bd, .iTTPOb';

  const MEETING_CODE_RE = /^\/([a-z]{3,4}-[a-z]{3,4}-[a-z]{3,4})(?:$|[/?#])/i;

  let session = null;           // { id, code, startedAt, updatedAt, entries: [{ speaker, text, t }] }
  const blockEntry = new WeakMap(); // 字幕區塊 DOM 元素 -> entry
  let saveTimer = null;
  let scanTimer = null;
  let badge = null;
  let lastRegion = null;
  let recording = false;        // 背景是否正在錄音（只影響狀態標籤）
  let lastMuted = null;

  // Meet 麥克風按鈕上有 data-is-muted；找不到時回傳 null
  function micMuted() {
    for (const b of document.querySelectorAll('[data-is-muted]')) {
      if (/麥克風|microphone/i.test(b.getAttribute('aria-label') || '')) {
        return b.getAttribute('data-is-muted') === 'true';
      }
    }
    return null;
  }

  function checkMute() {
    const muted = micMuted();
    if (muted === null || muted === lastMuted) return;
    lastMuted = muted;
    try { chrome.runtime.sendMessage({ type: 'mute', muted }).catch(() => {}); } catch { /* 擴充功能被重新載入 */ }
  }

  // ---------- 工具 ----------
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();

  function meetingCode() {
    const m = location.pathname.match(MEETING_CODE_RE);
    return m ? m[1].toLowerCase() : null;
  }

  function ensureSession(code) {
    if (session && session.code === code) return session;
    const now = Date.now();
    session = { id: `${code}_${now}`, code, startedAt: now, updatedAt: now, entries: [] };
    return session;
  }

  function scheduleSave() {
    if (saveTimer) return;
    saveTimer = setTimeout(() => {
      saveTimer = null;
      if (!session || session.entries.length === 0) return;
      session.updatedAt = Date.now();
      chrome.storage.local.set({ ['session:' + session.id]: session });
    }, 1000);
  }

  // 同一段發言的字幕會一直被更新、修正，太長時開頭也可能被 Meet 截掉
  function mergeText(oldT, newT) {
    if (!oldT || newT === oldT) return newT;
    const head = oldT.slice(0, 20);
    if (newT.includes(head)) return newT;               // 仍是完整內容（可能有修正）
    const anchor = newT.slice(0, 8);
    const p = anchor.length >= 4 ? oldT.lastIndexOf(anchor) : -1;
    if (p >= 0) return oldT.slice(0, p) + newT;         // 開頭被截掉：接回去
    if (oldT.length < 40) return newT;                  // 短句被整句改寫
    return oldT + ' ' + newT;
  }

  // ---------- 讀 DOM ----------
  function findRegion() {
    for (const sel of REGION_SELECTORS) {
      const el = document.querySelector(sel);
      if (el) return el;
    }
    return null;
  }

  function getBlocks(region) {
    const known = region.querySelectorAll(BLOCK_SELECTORS);
    if (known.length) return [...known];
    // 備援：每個字幕區塊都有發言人頭像，從頭像往上找到「姓名 + 內容」的容器
    const set = new Set();
    region.querySelectorAll('img').forEach((img) => {
      let el = img.parentElement;
      while (el && el !== region) {
        const lines = (el.innerText || '').split('\n').filter((s) => s.trim());
        if (lines.length >= 2) { set.add(el); break; }
        el = el.parentElement;
      }
    });
    return [...set];
  }

  function parseBlock(block) {
    const nameEl = block.querySelector(NAME_SELECTORS);
    const textEl = block.querySelector(TEXT_SELECTORS);
    if (nameEl && textEl) {
      return { speaker: clean(nameEl.textContent), text: clean(textEl.textContent) };
    }
    const lines = (block.innerText || '').split('\n').map((s) => s.trim()).filter(Boolean);
    if (lines.length < 2) return null;
    return { speaker: lines[0], text: clean(lines.slice(1).join(' ')) };
  }

  // Meet 有時會重建同一段發言的 DOM：找回最近同一人的那筆，避免重複
  function findRecentEntry(speaker, text) {
    const entries = session.entries;
    for (let i = entries.length - 1, n = 0; i >= 0 && n < 4; i--, n++) {
      const e = entries[i];
      if (e.speaker !== speaker) continue;
      const head = text.slice(0, 20);
      if (e.text.includes(head) || text.includes(e.text.slice(0, 20))) return e;
    }
    return null;
  }

  // ---------- 主流程 ----------
  function scan() {
    scanTimer = null;
    const code = meetingCode();
    if (!code) { updateBadge(null); return; }
    ensureSession(code);
    checkMute();

    const region = findRegion();
    lastRegion = region;
    if (!region) { updateBadge('nocc'); return; }

    let changed = false;
    for (const block of getBlocks(region)) {
      const parsed = parseBlock(block);
      if (!parsed || !parsed.text || !parsed.speaker) continue;

      let entry = blockEntry.get(block);
      if (entry && entry.speaker !== parsed.speaker) entry = null;
      if (!entry) {
        entry = findRecentEntry(parsed.speaker, parsed.text);
        if (!entry) {
          entry = { speaker: parsed.speaker, text: '', t: Date.now() };
          session.entries.push(entry);
        }
        blockEntry.set(block, entry);
      }
      const merged = mergeText(entry.text, parsed.text);
      if (merged !== entry.text) { entry.text = merged; changed = true; }
    }
    if (changed) scheduleSave();
    updateBadge('rec');
  }

  function requestScan() {
    if (!scanTimer) scanTimer = setTimeout(scan, 300);
  }

  // ---------- 頁面上的小狀態標籤 ----------
  function updateBadge(state) {
    if (!state) { if (badge) badge.style.display = 'none'; return; }
    if (!badge) {
      badge = document.createElement('div');
      badge.style.cssText =
        'position:fixed;top:8px;left:50%;transform:translateX(-50%);z-index:2147483647;' +
        'padding:4px 12px;border-radius:12px;font:13px/1.4 sans-serif;color:#fff;' +
        'pointer-events:none;box-shadow:0 1px 4px rgba(0,0,0,.3)';
      document.documentElement.appendChild(badge);
    }
    const text = (state === 'rec'
      ? `● 字幕記錄中 · ${session.entries.length} 段`
      : '⚠ 請按 CC 開啟字幕，才能開始記錄') + (recording ? ' · 🎙 錄音中' : '');
    // 只在內容改變時寫入，避免觸發自己的 MutationObserver 形成迴圈
    if (badge.textContent !== text) {
      badge.textContent = text;
      badge.style.background = state === 'rec' ? '#1e8e3e' : '#e37400';
    }
    if (badge.style.display !== 'block') badge.style.display = 'block';
  }

  // ---------- 給 popup 用的訊息 ----------
  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg.type === 'status') {
      sendResponse({
        code: meetingCode(),
        captionsOn: !!findRegion(),
        sessionId: session ? session.id : null,
        count: session ? session.entries.length : 0,
      });
    } else if (msg.type === 'get-mute') {
      sendResponse({ muted: micMuted() });
    } else if (msg.type === 'rec-state') {
      recording = msg.on;
      requestScan();
    } else if (msg.type === 'debug') {
      const region = findRegion() || lastRegion;
      sendResponse({
        found: !!region,
        html: region ? region.outerHTML.slice(0, 30000) : '',
      });
    }
  });

  // 離開頁面前立即存檔
  window.addEventListener('pagehide', () => {
    if (session && session.entries.length) {
      session.updatedAt = Date.now();
      chrome.storage.local.set({ ['session:' + session.id]: session });
    }
  });

  new MutationObserver(requestScan).observe(document.documentElement, {
    childList: true, subtree: true, characterData: true,
  });
  setInterval(requestScan, 2000);
})();
