// 在背景隱藏頁面中錄音：Meet 分頁聲音（其他人）+ 麥克風（你），混成一個 .webm 檔
'use strict';

let rec = null; // { recorder, chunks, ctx, streams, micGain, filename }

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg.target !== 'offscreen') return;

  if (msg.type === 'start') {
    start(msg).then(sendResponse, (e) => {
      cleanup();
      sendResponse({ ok: false, error: String(e.message || e) });
    });
    return true;
  }
  if (msg.type === 'stop') {
    stop();
    sendResponse({ ok: true });
  }
  if (msg.type === 'mute' && rec && rec.micGain) {
    // 在 Meet 靜音時，錄音也不收你的麥克風
    rec.micGain.gain.value = msg.muted ? 0 : 1;
  }
});

async function start({ streamId, filename }) {
  if (rec) return { ok: false, error: '已經在錄音中' };

  const tabStream = await navigator.mediaDevices.getUserMedia({
    audio: { mandatory: { chromeMediaSource: 'tab', chromeMediaSourceId: streamId } },
    video: false,
  });

  const ctx = new AudioContext();
  const dest = ctx.createMediaStreamDestination();
  const tabSrc = ctx.createMediaStreamSource(tabStream);
  tabSrc.connect(ctx.destination); // 擷取分頁會讓分頁靜音，這裡把聲音播回來，你才聽得到會議
  tabSrc.connect(dest);

  const streams = [tabStream];
  let micGain = null;
  let micOk = false;
  try {
    const micStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true },
    });
    streams.push(micStream);
    micGain = ctx.createGain();
    ctx.createMediaStreamSource(micStream).connect(micGain).connect(dest);
    micOk = true;
  } catch {
    // 沒有麥克風權限：只錄其他人的聲音
  }

  const recorder = new MediaRecorder(dest.stream, {
    mimeType: 'audio/webm;codecs=opus',
    audioBitsPerSecond: 64000,
  });
  const chunks = [];
  recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  recorder.onstop = finish;
  recorder.start(10000);

  // Meet 分頁關閉時自動停止並存檔
  tabStream.getAudioTracks()[0].addEventListener('ended', stop);

  rec = { recorder, chunks, ctx, streams, micGain, filename };
  return { ok: true, micOk };
}

function stop() {
  if (rec && rec.recorder.state !== 'inactive') rec.recorder.stop();
}

function finish() {
  const { chunks, filename } = rec;
  cleanup();
  if (!chunks.length) {
    chrome.runtime.sendMessage({ type: 'rec-failed' });
    return;
  }
  const url = URL.createObjectURL(new Blob(chunks, { type: 'audio/webm' }));
  chrome.runtime.sendMessage({ type: 'rec-saved', url, filename });
}

function cleanup() {
  if (!rec) return;
  rec.streams.forEach((s) => s.getTracks().forEach((t) => t.stop()));
  rec.ctx.close();
  rec = null;
}
