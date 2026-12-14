// 背景程式：管理錄音狀態，負責建立 offscreen 文件和下載錄音檔
'use strict';

const OFFSCREEN_URL = 'offscreen.html';

async function ensureOffscreen() {
  if (await chrome.offscreen.hasDocument()) return;
  await chrome.offscreen.createDocument({
    url: OFFSCREEN_URL,
    reasons: ['USER_MEDIA', 'AUDIO_PLAYBACK'],
    justification: '錄下 Google Meet 分頁和麥克風的聲音，並讓使用者繼續聽到會議聲音',
  });
}

async function getRec() {
  const { rec = null } = await chrome.storage.session.get('rec');
  return rec;
}

async function setRec(rec) {
  if (rec) await chrome.storage.session.set({ rec });
  else await chrome.storage.session.remove('rec');
  await chrome.action.setBadgeText({ text: rec ? 'REC' : '' });
  if (rec) await chrome.action.setBadgeBackgroundColor({ color: '#d93025' });
}

function notifyTab(tabId, msg) {
  chrome.tabs.sendMessage(tabId, msg).catch(() => {});
}

const pad = (n) => String(n).padStart(2, '0');

async function startRecording({ tabId, streamId, code }) {
  if (await getRec()) return { ok: false, error: '已經在錄音中' };
  await ensureOffscreen();
  const d = new Date();
  const filename = `Meet錄音/錄音_${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}_${code}.webm`;
  const res = await chrome.runtime.sendMessage({ target: 'offscreen', type: 'start', streamId, filename });
  if (!res || !res.ok) return res || { ok: false, error: '無法啟動錄音' };

  await setRec({ tabId, code, startedAt: Date.now(), micOk: res.micOk });
  notifyTab(tabId, { type: 'rec-state', on: true });
  // 同步目前 Meet 的靜音狀態
  try {
    const { muted } = await chrome.tabs.sendMessage(tabId, { type: 'get-mute' });
    if (muted !== null) chrome.runtime.sendMessage({ target: 'offscreen', type: 'mute', muted });
  } catch { /* content script 沒回應就維持收音 */ }
  return res;
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.target === 'offscreen') return; // 給 offscreen 的，不處理

  if (msg.type === 'rec-start') {
    startRecording(msg).then(sendResponse, (e) => sendResponse({ ok: false, error: String(e.message || e) }));
    return true;
  }

  if (msg.type === 'rec-stop') {
    chrome.runtime.sendMessage({ target: 'offscreen', type: 'stop' }).catch(() => {});
    sendResponse({ ok: true });
    return;
  }

  if (msg.type === 'mute') {
    getRec().then((rec) => {
      if (rec && sender.tab && sender.tab.id === rec.tabId) {
        chrome.runtime.sendMessage({ target: 'offscreen', type: 'mute', muted: msg.muted }).catch(() => {});
      }
    });
    return;
  }

  if (msg.type === 'rec-saved') {
    (async () => {
      const rec = await getRec();
      await chrome.downloads.download({ url: msg.url, filename: msg.filename, conflictAction: 'uniquify' });
      if (rec) notifyTab(rec.tabId, { type: 'rec-state', on: false });
      await setRec(null);
    })();
    return;
  }

  if (msg.type === 'rec-failed') {
    getRec().then((rec) => {
      if (rec) notifyTab(rec.tabId, { type: 'rec-state', on: false });
      setRec(null);
    });
  }
});
