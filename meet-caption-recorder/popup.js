'use strict';

const $ = (id) => document.getElementById(id);
const pad = (n) => String(n).padStart(2, '0');
const fmtDate = (t) => {
  const d = new Date(t);
  return `${d.getFullYear()}/${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
const fmtTime = (t) => {
  const d = new Date(t);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
};

let myName = '';
const SELF_NAMES = new Set(['你', 'You', '您']);

function speakerName(s) {
  return myName && SELF_NAMES.has(s) ? myName : s;
}

function buildTranscript(session) {
  const lines = [
    `Google Meet 逐字稿`,
    `會議代碼：${session.code}`,
    `開始時間：${fmtDate(session.startedAt)}`,
    `最後更新：${fmtDate(session.updatedAt)}`,
    '----------------------------------------',
    '',
  ];
  for (const e of session.entries) {
    if (!e.text) continue;
    lines.push(`[${fmtTime(e.t)}] ${speakerName(e.speaker)}：${e.text}`);
  }
  return lines.join('\r\n');
}

function download(session) {
  const blob = new Blob(['﻿' + buildTranscript(session)], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const d = new Date(session.startedAt);
  const a = document.createElement('a');
  a.href = url;
  a.download = `逐字稿_${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}_${session.code}.txt`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

async function renderSessions() {
  const all = await chrome.storage.local.get(null);
  const sessions = Object.entries(all)
    .filter(([k]) => k.startsWith('session:'))
    .map(([, v]) => v)
    .sort((a, b) => b.startedAt - a.startedAt);

  const box = $('sessions');
  box.textContent = '';
  if (!sessions.length) {
    box.innerHTML = '<div class="empty">還沒有記錄。進入 Meet 會議並開啟字幕（CC）後就會開始。</div>';
    return;
  }
  for (const s of sessions) {
    const speakers = new Set(s.entries.map((e) => speakerName(e.speaker)));
    const div = document.createElement('div');
    div.className = 'session';
    div.innerHTML = `
      <div><b></b></div>
      <div class="meta"></div>
      <div class="actions">
        <button data-act="dl">下載逐字稿 .txt</button>
        <button data-act="copy" class="secondary">複製</button>
        <button data-act="del" class="danger">刪除</button>
      </div>`;
    div.querySelector('b').textContent = fmtDate(s.startedAt) + '　' + s.code;
    div.querySelector('.meta').textContent = `${s.entries.length} 段 · ${speakers.size} 位發言人`;
    div.querySelector('[data-act="dl"]').onclick = () => download(s);
    div.querySelector('[data-act="copy"]').onclick = async (ev) => {
      await navigator.clipboard.writeText(buildTranscript(s));
      ev.target.textContent = '已複製';
    };
    div.querySelector('[data-act="del"]').onclick = async () => {
      if (!confirm('確定要刪除這場會議的逐字稿嗎？')) return;
      await chrome.storage.local.remove('session:' + s.id);
      renderSessions();
    };
    box.appendChild(div);
  }
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

let currentCode = null;

async function renderStatus() {
  const el = $('status');
  const tab = await activeTab();
  try {
    const st = await chrome.tabs.sendMessage(tab.id, { type: 'status' });
    currentCode = st.code;
    if (!st.code) {
      el.textContent = '這個分頁不在會議中。';
    } else if (!st.captionsOn) {
      el.className = 'status warn';
      el.textContent = `會議 ${st.code}：字幕沒開。請在 Meet 按 CC（或鍵盤 c）開啟字幕。`;
    } else {
      el.className = 'status ok';
      el.textContent = `會議 ${st.code}：記錄中，已記下 ${st.count} 段。`;
    }
  } catch {
    el.textContent = '請在 Google Meet 會議分頁打開這個視窗。（剛安裝的話，請重新整理 Meet 頁面）';
  }
}

// ---------- 錄音 ----------
let recTimer = null;

async function renderRec() {
  const { rec = null } = await chrome.storage.session.get('rec');
  const btn = $('recBtn');
  const st = $('recStatus');
  clearInterval(recTimer);
  if (rec) {
    btn.textContent = '■ 停止錄音並存檔';
    btn.className = 'stop';
    const tick = () => {
      const sec = Math.floor((Date.now() - rec.startedAt) / 1000);
      st.textContent = `🎙 錄音中（${rec.code}）${pad(Math.floor(sec / 60))}:${pad(sec % 60)}` +
        (rec.micOk ? '' : '　⚠ 沒錄到你的麥克風');
    };
    tick();
    recTimer = setInterval(tick, 1000);
  } else {
    btn.textContent = '● 開始錄音';
    btn.className = '';
    st.textContent = '未錄音';
  }
}

$('recBtn').onclick = async () => {
  const msg = $('recMsg');
  msg.textContent = '';
  const { rec = null } = await chrome.storage.session.get('rec');

  if (rec) {
    msg.textContent = '存檔中…檔案會出現在「下載」資料夾的 Meet錄音 裡。';
    await chrome.runtime.sendMessage({ type: 'rec-stop' });
    return;
  }

  if (!currentCode) {
    msg.textContent = '請在 Google Meet 會議分頁中開始錄音。';
    return;
  }

  // 第一次使用：先取得麥克風權限（錄你自己的聲音）
  const perm = await navigator.permissions.query({ name: 'microphone' });
  if (perm.state !== 'granted') {
    chrome.tabs.create({ url: 'mic.html' });
    return; // popup 會關閉；允許後回來再按一次
  }

  if (!confirm('開始錄音前，請先告知所有與會者並取得同意。\n\n要開始錄音嗎？')) return;

  try {
    const tab = await activeTab();
    const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tab.id });
    const res = await chrome.runtime.sendMessage({ type: 'rec-start', tabId: tab.id, streamId, code: currentCode });
    if (!res || !res.ok) msg.textContent = '無法開始錄音：' + ((res && res.error) || '未知錯誤');
    else if (!res.micOk) msg.textContent = '只錄到會議其他人的聲音，沒有錄到你的麥克風。';
  } catch (e) {
    msg.textContent = '無法開始錄音：' + (e.message || e);
  }
};

chrome.storage.session.onChanged.addListener((changes) => {
  if ('rec' in changes) renderRec();
});

$('debugBtn').onclick = async () => {
  const msg = $('debugMsg');
  try {
    const tab = await activeTab();
    const res = await chrome.tabs.sendMessage(tab.id, { type: 'debug' });
    if (!res.found) {
      msg.textContent = '找不到字幕區。請確認字幕（CC）已開啟，而且有人正在說話。';
      return;
    }
    await navigator.clipboard.writeText(res.html);
    msg.textContent = '已複製到剪貼簿，可以貼給 Claude 調整程式。（內容含字幕文字，請注意隱私）';
  } catch {
    msg.textContent = '請在 Google Meet 會議分頁使用。';
  }
};

$('myName').addEventListener('input', (e) => {
  myName = e.target.value.trim();
  chrome.storage.local.set({ myName });
  renderSessions();
});

(async () => {
  ({ myName = '' } = await chrome.storage.local.get('myName'));
  $('myName').value = myName;
  renderStatus();
  renderRec();
  renderSessions();
})();
