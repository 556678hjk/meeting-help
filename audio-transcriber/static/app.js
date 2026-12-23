'use strict';

const $ = (id) => document.getElementById(id);
const COLORS = ['#1a73e8', '#e8710a', '#188038', '#d93025', '#9334e6', '#12b5cb', '#e52592', '#795548', '#f9ab00', '#5f6368'];
const STATUS = { queued: '排隊中', running: '處理中', done: '完成', error: '失敗' };

let selectedFile = null;
let recordDir = '';
let jobs = [];
let current = null;      // { id, result }
let pollTimer = null;
let wasBusy = false;
let saveTimer = null;
let hasToken = false;
let offline = false;
let cached = { whisper: [], diarization: false };
let openaiModel = 'gpt-5.4-mini';
let hasOpenAI = false;
let openaiList = null; // 這把金鑰可用的模型（向 OpenAI 查詢）
// 查不到清單時（還沒設定金鑰、沒有網路）先列出常用的
const COMMON_MODELS = ['gpt-5.4-mini', 'gpt-4o-mini', 'gpt-4o', 'gpt-4.1-mini', 'gpt-4.1'];

// ---------------------------------------------------------------- 工具
const pad = (n, w = 2) => String(n).padStart(w, '0');
function fmtTime(sec, withMs = false) {
  const ms = Math.round(sec * 1000);
  const h = Math.floor(ms / 3600000), m = Math.floor(ms / 60000) % 60, s = Math.floor(ms / 1000) % 60;
  const base = withMs ? `${pad(h)}:${pad(m)}:${pad(s)}` : (h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`);
  return withMs ? `${base},${pad(ms % 1000, 3)}` : base;
}
function fmtDate(t) {
  const d = new Date(t * 1000);
  return `${d.getMonth() + 1}/${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
async function api(path, opts = {}) {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch { /* ignore */ }
    throw new Error(msg);
  }
  return r.json();
}
function fmtSize(b) {
  if (b >= 1e9) return `${(b / 1e9).toFixed(2)} GB`;
  if (b >= 1e6) return `${(b / 1e6).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(b / 1e3))} KB`;
}
const postJSON = (path, body) => api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body) });
// 打開對話框，等使用者按下按鈕，回傳按鈕的 value（按 Esc 是 'cancel'）
function ask(dialog) {
  return new Promise((resolve) => {
    dialog.returnValue = 'cancel';
    dialog.addEventListener('close', () => resolve(dialog.returnValue), { once: true });
    dialog.showModal();
  });
}
function el(tag, props = {}, ...children) {
  const e = document.createElement(tag);
  Object.assign(e, props);
  for (const c of children) if (c != null) e.append(c);
  return e;
}

// ---------------------------------------------------------------- 初始化 / 設定
async function loadInfo() {
  const info = await api('/api/info');
  const chip = $('deviceInfo');
  if (info.device === 'cuda') {
    chip.textContent = `顯示卡加速：${info.gpu}`;
    chip.className = 'chip gpu';
  } else {
    chip.textContent = '沒有偵測到顯示卡，使用 CPU（會比較慢）';
  }
  hasToken = info.hf_token;
  if (!hasToken) { $('tokenCard').hidden = false; $('tokenMsg').hidden = true; }
  else if (!$('tokenCard').classList.contains('bad')) $('tokenCard').hidden = true;

  // 離線狀態與本機模型
  offline = info.offline;
  cached = info.cached;
  $('offlineToggle').checked = offline;
  $('offlineToggle').parentElement.classList.toggle('on', offline);
  $('modelInfo').textContent = '本機模型：' +
    (cached.whisper.length ? cached.whisper.join('、') : '尚未下載') +
    ' · 發言人辨識 ' + (cached.diarization ? '✓' : '✗');
  for (const o of $('optModel').options) {
    o.textContent = o.textContent.replace('　✓ 已下載', '') + (cached.whisper.includes(o.value) ? '　✓ 已下載' : '');
  }
  renderModels(info.models, info.cache_dirs);
  recordDir = info.record_dir;
  $('recDir').textContent = recordDir;

  // OpenAI
  hasOpenAI = info.openai_key;
  openaiModel = info.openai_model;
  $('openaiSet').hidden = !hasOpenAI;
  $('openaiUnset').hidden = hasOpenAI;
  fillModelSelects();
  if (hasOpenAI && !openaiList) {
    api('/api/openai/models').then((list) => { openaiList = list; fillModelSelects(); })
      .catch(() => fillModelSelects('查不到可用的模型清單（沒有網路或金鑰有問題），先列出常用模型'));
  }
}

// 兩個下拉選單（預設模型、潤稿時的模型）用同一份清單；目前設定的模型一定在清單裡
function fillModelSelects(hint) {
  const list = [...new Set([openaiModel, ...(openaiList && openaiList.length ? openaiList : COMMON_MODELS)])];
  for (const id of ['openaiModel', 'polishModel', 'summaryModel']) {
    const sel = $(id);
    const keep = id !== 'openaiModel' && sel.value ? sel.value : openaiModel;
    sel.replaceChildren(...list.map((m) => el('option', { value: m, textContent: m })));
    sel.value = list.includes(keep) ? keep : openaiModel;
  }
  $('openaiModelHint').textContent = hint ||
    (!hasOpenAI ? '設定金鑰後，會列出你的帳號可以使用的模型' : openaiList ? `共 ${openaiList.length} 個可用模型` : '讀取模型清單中…');
}

function folderBtn(path) {
  const b = el('button', { textContent: '開啟資料夾', title: path });
  b.onclick = () => postJSON('/api/open-folder', { path }).catch((e) => alert(e.message));
  return b;
}

function renderModels(models, dirs) {
  const box = $('modelList');
  box.textContent = '';
  box.className = '';
  if (!models.length) {
    box.append(el('div', { className: 'muted', textContent: '還沒有下載任何模型。第一次轉逐字稿時會先下載。' }));
  }
  for (const m of models) {
    box.append(el('div', { className: 'model' },
      el('div', { className: 'top' }, el('b', { textContent: m.name + (m.complete ? '' : '（不完整，下次使用時會補下載）') }),
        el('span', { className: 'muted small', textContent: fmtSize(m.size) })),
      el('div', { className: 'muted small', textContent: m.detail }),
      el('div', { className: 'muted small', textContent: `下載於 ${fmtDate(m.downloaded)}` }),
      el('div', { className: 'path' }, m.path, folderBtn(m.path))));
  }
  const total = models.reduce((a, m) => a + m.size, 0);
  const where = el('div', { className: 'model-dirs muted' },
    models.length ? `合計 ${fmtSize(total)}。` : '', '新下載的模型會存到：',
    el('div', { className: 'path' }, `語音辨識：${dirs.whisper}`),
    el('div', { className: 'path' }, `發言人辨識：${dirs.diarization}`));
  box.append(where);
}

// ---------------------------------------------------------------- Prompt 設定
const PROMPT_NAMES = { polish: 'AI 潤稿', summary: 'AI 重點整理' };
let prompts = null;
async function loadPrompts() {
  prompts = await api('/api/prompts');
  for (const k of Object.keys(PROMPT_NAMES)) {
    const b = $(`${k}PromptState`);
    b.textContent = prompts[k].custom ? '自訂' : '預設';
    b.classList.toggle('custom', !!prompts[k].custom);
  }
}

document.querySelectorAll('[data-prompt]').forEach((btn) => {
  btn.onclick = async () => {
    const kind = btn.dataset.prompt;
    await loadPrompts();
    const p = prompts[kind];
    const text = $('promptText');
    let draft = p.custom || p.default; // 自訂內容的草稿（切到預設再切回來不會不見）
    const setMode = (mode) => {
      document.querySelector(`[name="promptMode"][value="${mode}"]`).checked = true;
      text.readOnly = mode === 'default';
      text.value = mode === 'default' ? p.default : draft;
      $('promptReset').hidden = mode === 'default';
    };
    document.querySelectorAll('[name="promptMode"]').forEach((r) => {
      r.onchange = () => { if (!text.readOnly) draft = text.value; setMode(r.value); if (r.value === 'custom') text.focus(); };
    });
    $('promptReset').onclick = () => {
      if (text.value !== p.default && !confirm('確定把自訂內容換回預設的內容嗎？（按「儲存」才會生效）')) return;
      draft = text.value = p.default;
    };
    $('promptTitle').textContent = `${PROMPT_NAMES[kind]}的 prompt`;
    $('promptFormat').textContent = p.format;
    setMode(p.custom ? 'custom' : 'default');
    if ((await ask($('promptDialog'))) !== 'ok') return;
    const custom = document.querySelector('[name="promptMode"]:checked').value === 'custom';
    try {
      await postJSON('/api/prompts', { kind, text: custom ? text.value : '' });
    } catch (e) { alert('儲存失敗：' + e.message); return; }
    await loadPrompts();
  };
});

$('openaiSave').onclick = async () => {
  const v = $('openaiKey').value.trim();
  if (!v || keyProblem('openai', v)) return;
  try { await postJSON('/api/settings', { openai_key: v }); } catch (e) { alert(e.message); return; }
  $('openaiKey').value = '';
  checkOpenaiInput();
  openaiList = null;
  await loadInfo();
  checkKeys();
};
$('openaiClear').onclick = async () => {
  if (!confirm('確定清除 OpenAI API 金鑰嗎？')) return;
  await postJSON('/api/settings', { openai_key: '' });
  openaiList = null;
  $('openaiCard').classList.remove('bad');
  $('openaiMsg').hidden = true;
  await loadInfo();
};
// 選了就存（寫進 .env 的 OPENAI_MODEL）
$('openaiModel').onchange = async () => {
  try { await postJSON('/api/settings', { openai_model: $('openaiModel').value }); } catch (e) { alert(e.message); return; }
  openaiModel = $('openaiModel').value;
  $('polishModel').value = openaiModel;
  $('openaiModelSaved').textContent = '✓ 已儲存';
  setTimeout(() => { $('openaiModelSaved').textContent = ''; }, 1500);
};

$('offlineToggle').onchange = async (e) => {
  await postJSON('/api/settings', { offline: e.target.checked });
  await loadInfo();
  if (!e.target.checked) checkKeys();
};

// 貼上／輸入時馬上檢查格式，格式不對就提示原因、不能按儲存
function keyProblem(kind, v) {
  if (!v) return null;
  if (/\s/.test(v)) return '中間有空白或換行，可能多複製到其他文字';
  if (kind === 'openai') {
    if (v.startsWith('key_')) return '這是金鑰的編號（Key ID），不是金鑰。金鑰是 sk- 開頭的一長串字，只在建立時顯示一次，看不到的話請重新建立一個';
    if (v.startsWith('hf_')) return '這是 Hugging Face 權杖，請貼到上面「設定發言人辨識」';
    if (!v.startsWith('sk-')) return 'OpenAI 金鑰應該是 sk- 開頭（例如 sk-proj-…）';
    if (v.length < 40) return `只有 ${v.length} 個字，太短了，可能沒有複製完整`;
  } else {
    if (v.startsWith('sk-')) return '這是 OpenAI 金鑰，請貼到下面「AI 潤稿設定」';
    if (!v.startsWith('hf_')) return 'Hugging Face 權杖應該是 hf_ 開頭';
    if (v.length < 30) return `只有 ${v.length} 個字，太短了，可能沒有複製完整`;
  }
  return null;
}
function watchKey(inputId, btnId, checkId, kind) {
  const input = $(inputId), btn = $(btnId), box = $(checkId);
  const update = () => {
    const v = input.value.trim();
    const bad = keyProblem(kind, v);
    input.classList.toggle('bad', !!bad);
    box.className = 'key-check' + (bad ? ' bad' : v ? ' good' : '');
    box.textContent = bad ? `⚠ ${bad}` : v ? '✓ 格式正確' : '';
    btn.disabled = !v || !!bad;
  };
  input.addEventListener('input', update);
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !btn.disabled) btn.click(); });
  return update;
}
const checkTokenInput = watchKey('tokenInput', 'tokenBtn', 'tokenCheck', 'hf');
const checkOpenaiInput = watchKey('openaiKey', 'openaiSave', 'openaiCheck', 'openai');

$('tokenBtn').onclick = async () => {
  const v = $('tokenInput').value.trim();
  if (!v || keyProblem('hf', v)) return;
  try { await postJSON('/api/settings', { hf_token: v }); } catch (e) { alert(e.message); return; }
  $('tokenInput').value = '';
  checkTokenInput();
  $('tokenCard').classList.remove('bad');
  await loadInfo();
  checkKeys();
};

// 檢查 .env 裡的權杖／金鑰還能不能用；失效時告訴使用者去哪裡重新取得
const link = (href, text) => el('a', { href, textContent: text, target: '_blank', rel: 'noopener' });
async function checkKeys() {
  let r;
  try { r = await api('/api/check-keys'); } catch { return; }
  const card = $('tokenCard'), msg = $('tokenMsg');
  card.classList.remove('bad');
  msg.hidden = true;
  if (r.hf && r.hf.ok === false) {
    card.hidden = false;
    card.classList.add('bad');
    msg.hidden = false;
    if (r.hf.reason === 'invalid') {
      msg.replaceChildren(el('b', { textContent: '⚠ Hugging Face 權杖已失效（可能被刪除或過期）' }),
        el('ol', {},
          el('li', {}, '登入 ', link('https://huggingface.co/login', 'Hugging Face 帳號')),
          el('li', {}, '到 ', link('https://huggingface.co/settings/tokens', 'Access Tokens'),
            ' 建立新的 Read 權杖，貼到下面按「儲存」')));
    } else {
      msg.replaceChildren(el('b', { textContent: '⚠ 權杖有效，但還沒同意以下模型的使用條款：' }),
        el('ol', {}, ...r.hf.repos.map((repo) =>
          el('li', {}, link(`https://huggingface.co/${repo}`, repo), '：登入後填表單並按同意'))),
        el('div', { textContent: '同意後重新整理這個網頁即可，不用換權杖。' }));
    }
  } else if (hasToken) {
    card.hidden = true;
  }

  const omsg = $('openaiMsg');
  $('openaiCard').classList.toggle('bad', !!(r.openai && r.openai.ok === false));
  omsg.hidden = !(r.openai && r.openai.ok === false);
  if (!omsg.hidden) {
    const fmt = r.openai.reason === 'format';
    omsg.replaceChildren(el('b', { textContent: fmt ? '⚠ .env 裡的 OpenAI 金鑰格式不對' : '⚠ OpenAI API 金鑰已失效（可能被刪除或過期）' }),
      fmt ? el('div', { textContent: r.openai.message }) : null,
      el('ol', {},
        el('li', {}, '登入 ', link('https://platform.openai.com/login', 'OpenAI 帳號')),
        el('li', {}, '到 ', link('https://platform.openai.com/api-keys', 'API keys'),
          ' 建立新的金鑰（sk- 開頭），貼到下面按「儲存」')));
    $('openaiUnset').hidden = false; // 讓使用者直接貼新的金鑰
  }
  $('openaiState').textContent = r.openai && r.openai.ok ? '✓ API 金鑰有效' : '✓ 已設定 API 金鑰';
}

// ---------------------------------------------------------------- 上傳
function pickFile(f) {
  if (!f) return;
  selectedFile = f;
  $('dropText').innerHTML = '';
  $('dropText').append(el('b', { textContent: f.name }), el('br'),
    el('small', { textContent: `${(f.size / 1048576).toFixed(1)} MB · 點這裡換檔案` }));
  $('drop').classList.add('has-file');
  $('startBtn').disabled = false;
}
$('fileInput').onchange = (e) => pickFile(e.target.files[0]);
$('pickBtn').onclick = () => $('fileInput').click();
const drop = $('drop');
drop.ondragover = (e) => { e.preventDefault(); drop.classList.add('over'); };
drop.ondragleave = () => drop.classList.remove('over');
drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove('over'); pickFile(e.dataTransfer.files[0]); };

$('startBtn').onclick = () => startJob();
async function startJob() {
  if (!selectedFile) return;
  if ($('optDiar').checked && !hasToken &&
      !confirm('還沒有設定 Hugging Face 權杖，這次不會分辨發言人。要繼續嗎？')) return;
  if (offline) {
    const missing = [];
    if (!cached.whisper.includes($('optModel').value)) missing.push(`語音辨識模型 ${$('optModel').value}`);
    if ($('optDiar').checked && hasToken && !cached.diarization) missing.push('發言人辨識模型');
    if (missing.length) {
      alert(`目前是「強制離線」，但這台電腦還沒有：${missing.join('、')}。\n\n請改選已下載的模型，或先關閉強制離線，連網處理一次讓它下載。`);
      return;
    }
  } else if (!(await confirmDownload())) {
    return;
  }
  const fd = new FormData();
  fd.append('file', selectedFile);
  fd.append('language', $('optLang').value);
  fd.append('num_speakers', $('optSpk').value);
  fd.append('model', $('optModel').value);
  fd.append('traditional', $('optTrad').checked);
  fd.append('diarize', $('optDiar').checked);
  fd.append('file_mtime', selectedFile.lastModified || 0); // 推算會議時間用
  const btn = $('startBtn');
  btn.disabled = true;
  btn.textContent = '上傳中…';
  try {
    const job = await api('/api/jobs', { method: 'POST', body: fd });
    selectedFile = null;
    $('fileInput').value = '';
    $('drop').classList.remove('has-file');
    $('dropText').innerHTML = '把錄音檔拖到這裡，或<u>點這裡選擇檔案</u><br><small>支援 webm、mp3、m4a、wav、mp4…</small>';
    await refreshJobs();
    openJob(job.id);
  } catch (e) {
    alert('上傳失敗：' + e.message);
    btn.disabled = false;
  } finally {
    btn.textContent = '開始轉逐字稿';
  }
}

// ---------------------------------------------------------------- 一鍵錄音
// 用麥克風錄音，按停止後直接用目前的選項開始轉逐字稿。
// 錄音只存在記憶體裡，停止前關掉視窗就會不見，所以錄音中會擋住關閉。
let rec = null; // { recorder, stream, chunks, startedAt, elapsed, resumedAt, timer, ctx, raf }

function setRecording(on) {
  // 桌面版：讓 Python 端知道正在錄音，關視窗時先確認
  try { window.pywebview?.api?.set_recording?.(on); } catch { /* 瀏覽器版沒有 */ }
}
window.addEventListener('beforeunload', (e) => { if (rec) { e.preventDefault(); e.returnValue = ''; } });

function recElapsed() {
  return rec.elapsed + (rec.resumedAt ? Date.now() - rec.resumedAt : 0);
}
function showRecError(msg) {
  $('recErr').textContent = msg;
  $('recErr').hidden = !msg;
}

$('recDirOpen').onclick = () => postJSON('/api/open-folder', { path: recordDir }).catch((e) => alert(e.message));
$('recDirPick').onclick = async () => {
  let path;
  try {
    path = (await api('/api/pick-folder', { method: 'POST' })).path;
  } catch {
    path = prompt('請輸入錄音要存放的資料夾（完整路徑）：', recordDir);
  }
  if (!path || path === recordDir) return;
  try {
    await postJSON('/api/settings', { record_dir: path });
    await loadInfo();
  } catch (e) { alert(e.message); }
};

$('recBtn').onclick = async () => {
  showRecError('');
  $('recSaved').hidden = true;
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
    showRecError('這個瀏覽器不支援錄音，請改用 Chrome 或 Edge。');
    return;
  }
  let stream;
  try {
    // 會議錄音：關掉通話用的回音消除、降噪（會把遠處講話的人削弱），保留自動音量
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: true, channelCount: 1 },
    });
  } catch (e) {
    showRecError(e.name === 'NotAllowedError' ? '沒有麥克風權限：請在瀏覽器網址列左邊允許使用麥克風，再按一次。'
      : e.name === 'NotFoundError' ? '找不到麥克風，請確認已經接上。'
        : `無法開始錄音：${e.message}`);
    return;
  }
  const mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4']
    .find((t) => MediaRecorder.isTypeSupported(t)) || '';
  const recorder = new MediaRecorder(stream, { ...(mime && { mimeType: mime }), audioBitsPerSecond: 64000 });
  rec = { recorder, stream, chunks: [], startedAt: Date.now(), elapsed: 0, resumedAt: Date.now() };
  recorder.ondataavailable = (e) => { if (e.data.size) rec.chunks.push(e.data); };
  recorder.start(1000); // 每秒交一次資料，不用等到最後
  // 麥克風被拔掉 → 自動停止，已經錄到的照常轉逐字稿
  stream.getAudioTracks().forEach((t) => { t.onended = () => { if (rec) stopRecording(true); }; });

  // 音量表
  try {
    rec.ctx = new AudioContext();
    const an = rec.ctx.createAnalyser();
    an.fftSize = 1024;
    rec.ctx.createMediaStreamSource(stream).connect(an);
    const buf = new Uint8Array(an.fftSize);
    const draw = () => {
      if (!rec) return;
      an.getByteTimeDomainData(buf);
      let peak = 0;
      for (const v of buf) peak = Math.max(peak, Math.abs(v - 128));
      $('recLevel').style.width = rec.resumedAt ? `${Math.min(100, (peak / 128) * 160)}%` : '0';
      rec.raf = requestAnimationFrame(draw);
    };
    draw();
  } catch { /* 沒有音量表也可以錄 */ }

  const tick = () => {
    const s = Math.floor(recElapsed() / 1000);
    $('recTime').textContent = `${pad(Math.floor(s / 3600))}:${pad(Math.floor(s / 60) % 60)}:${pad(s % 60)}`;
  };
  tick();
  rec.timer = setInterval(tick, 500);
  $('recBtn').hidden = true;
  $('recPanel').hidden = false;
  $('recPanel').classList.remove('paused');
  $('recPause').textContent = '⏸ 暫停';
  setRecording(true);
};

$('recPause').onclick = () => {
  if (!rec) return;
  if (rec.recorder.state === 'recording') {
    rec.recorder.pause();
    rec.elapsed = recElapsed();
    rec.resumedAt = null;
    $('recPause').textContent = '▶ 繼續';
    $('recPanel').classList.add('paused');
  } else if (rec.recorder.state === 'paused') {
    rec.recorder.resume();
    rec.resumedAt = Date.now();
    $('recPause').textContent = '⏸ 暫停';
    $('recPanel').classList.remove('paused');
  }
};

$('recStop').onclick = () => stopRecording(true);
$('recCancel').onclick = () => {
  if (rec && confirm('確定要放棄這段錄音嗎？錄到的內容會刪掉，不會轉逐字稿。')) stopRecording(false);
};

async function stopRecording(keep) {
  if (!rec) return;
  const r = rec;
  rec = null;
  clearInterval(r.timer);
  cancelAnimationFrame(r.raf);
  const stopped = new Promise((res) => { r.recorder.onstop = res; });
  if (r.recorder.state !== 'inactive') r.recorder.stop();
  else r.recorder.onstop();
  await stopped;
  r.stream.getTracks().forEach((t) => t.stop());
  r.ctx?.close().catch(() => {});
  $('recPanel').hidden = true;
  $('recBtn').hidden = false;
  setRecording(false);
  if (!keep) return;

  const type = r.recorder.mimeType || 'audio/webm';
  const blob = new Blob(r.chunks, { type });
  if (!blob.size) {
    showRecError('沒有錄到聲音，請確認麥克風是否正常。');
    return;
  }
  const ext = type.includes('mp4') ? 'm4a' : type.includes('ogg') ? 'ogg' : 'webm';
  const d = new Date(r.startedAt);
  const name = `錄音 ${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}-${pad(d.getMinutes())}.${ext}`;
  // lastModified 設成開始錄音的時間 → 重點整理的「會議時間」會是開會的時間
  const file = new File([blob], name, { type, lastModified: r.startedAt });
  pickFile(file);
  // 先存一份到「錄音存放位置」，之後轉逐字稿取消或失敗也不會不見
  const fd = new FormData();
  fd.append('file', file);
  try {
    const saved = await api('/api/recordings', { method: 'POST', body: fd });
    $('recSaved').textContent = `✓ 錄音已存到 ${saved.path}`;
    $('recSaved').hidden = false;
  } catch (e) {
    showRecError(`錄音沒有存到資料夾（${e.message}），但還是會轉逐字稿。`);
  }
  // 直接開始轉逐字稿；如果使用者在確認視窗按取消或上傳失敗，錄音會留在上面，可以再按「開始轉逐字稿」
  await startJob();
}

// 需要的模型還沒下載 → 列出要下載什麼、多大、存到哪裡，讓使用者確認
async function confirmDownload() {
  let plan;
  try {
    const q = new URLSearchParams({ model: $('optModel').value, diarize: $('optDiar').checked });
    plan = await api(`/api/download-plan?${q}`);
  } catch { return true; } // 查不到就照常開始，處理時一樣會下載
  if (!plan.items.length) return true;
  const queued = jobs.some((j) => j.status === 'queued' || j.status === 'running');
  $('dlItems').replaceChildren(...plan.items.map((it) =>
    el('tr', {}, el('td', {}, it.name, el('div', { className: 'muted small', textContent: it.repo })),
      el('td', { textContent: `約 ${fmtSize(it.size)}` }))));
  $('dlTotal').textContent = `約 ${fmtSize(plan.total)}`;
  const dirs = [...new Set(plan.items.map((it) => it.path))];
  const free = Math.min(...plan.items.map((it) => it.free));
  $('dlWhere').replaceChildren('下載位置：', ...dirs.map((d) => el('div', { className: 'path', textContent: d })),
    `磁碟剩餘空間：${fmtSize(free)}`,
    queued ? el('div', { textContent: '（如果前面排隊的工作也用同一個模型，可能已經在下載中）' }) : null);
  const low = free < plan.total * 1.1;
  $('dlWarn').textContent = low ? '⚠ 磁碟空間可能不夠，請先清出空間。' : '';
  return (await ask($('dlDialog'))) === 'ok';
}

// ---------------------------------------------------------------- 工作清單
async function refreshJobs() {
  jobs = await api('/api/jobs');
  renderJobs();
  const busy = jobs.some((j) => j.status === 'queued' || j.status === 'running' || isPolishing(j) || isSummarizing(j));
  if (wasBusy && !busy) loadInfo(); // 處理完可能多了新下載的模型
  wasBusy = busy;
  clearTimeout(pollTimer);
  if (busy) pollTimer = setTimeout(refreshJobs, 1500);
  // 正在看的工作剛完成 → 載入結果
  if (current && !current.result) {
    const j = jobs.find((x) => x.id === current.id);
    if (j && j.status === 'done') openJob(j.id);
  }
  // 正在看的工作潤稿狀態改變 → 更新畫面（剛潤稿完就重新載入）
  if (current && current.result) {
    const j = jobs.find((x) => x.id === current.id);
    const st = j && j.polish ? j.polish.status : null;
    const sst = j && j.summary ? j.summary.status : null;
    if (current.polishWas === 'running' && st !== 'running') openJob(j.id);
    else if (current.summaryWas === 'running' && sst !== 'running') openJob(j.id, sst === 'done' ? 'summary' : null);
    else { renderPolish(j); renderSummaryState(j); }
  }
}

const isPolishing = (j) => !!(j.polish && j.polish.status === 'running');
const isSummarizing = (j) => !!(j.summary && j.summary.status === 'running');

function renderJobs() {
  const box = $('jobList');
  box.textContent = '';
  if (!jobs.length) { box.append(el('div', { className: 'muted', textContent: '還沒有任何檔案' })); return; }
  for (const j of jobs) {
    const del = el('button', { className: 'del', title: '刪除', textContent: '✕' });
    del.onclick = async (e) => {
      e.stopPropagation();
      if (!confirm(`確定刪除「${j.filename}」和它的逐字稿嗎？`)) return;
      try { await api(`/api/jobs/${j.id}`, { method: 'DELETE' }); } catch (err) { alert(err.message); return; }
      if (current && current.id === j.id) closeViewer();
      refreshJobs();
    };
    let status = STATUS[j.status];
    if (j.status === 'running') status = `${j.stage} ${Math.round(j.progress * 100)}%`;
    if (j.status === 'done' && j.duration) status = `完成 · 長度 ${fmtTime(j.duration)}`;
    if (isPolishing(j)) status = `AI 潤稿中 ${Math.round((j.polish.progress || 0) * 100)}%`;
    else if (j.polish && j.polish.status === 'done') status += ' · ✨ 已潤稿';
    if (isSummarizing(j)) status = `AI 重點整理中 ${Math.round((j.summary.progress || 0) * 100)}%`;
    else if (j.summary && j.summary.status === 'done') status += ' · 📋 已整理';
    const item = el('div', { className: 'job' + (current && current.id === j.id ? ' active' : '') },
      el('div', { className: 'name', textContent: j.filename }),
      el('div', { className: 'sub' }, el('span', { textContent: `${fmtDate(j.created)} · ${status}` }), del));
    if (j.status === 'running' || j.status === 'queued') {
      const bar = el('div', { className: 'bar' }, el('div'));
      bar.firstChild.style.width = `${Math.round(j.progress * 100)}%`;
      item.append(bar);
    }
    if (j.status === 'error') item.append(el('div', { className: 'err', textContent: j.error }));
    item.onclick = () => openJob(j.id);
    box.append(item);
  }
}

// ---------------------------------------------------------------- 檢視 / 編輯
function closeViewer() {
  current = null;
  $('viewer').hidden = true;
  $('empty').hidden = false;
  $('audio').removeAttribute('src');
}

async function openJob(id, tab = null) {
  if (summarySaveTimer && current && current.summary) await saveSummary();
  const j = jobs.find((x) => x.id === id);
  if (!j) return;
  if (j.status !== 'done') {
    current = { id, result: null };
    $('viewer').hidden = true;
    $('empty').hidden = false;
    $('empty').firstElementChild.textContent =
      j.status === 'error' ? `處理失敗：${j.error}` : '處理中，完成後會自動顯示逐字稿…';
    renderJobs();
    return;
  }
  await flushSave();
  const [result, polished, summary] = await Promise.all([
    api(`/api/jobs/${id}/result`),
    api(`/api/jobs/${id}/result?version=polished`).catch(() => null),
    api(`/api/jobs/${id}/summary`).catch(() => null),
  ]);
  const prevTab = current && current.id === id ? current.tab : null;
  current = { id, result, polished, summary, view: 'original' };
  $('empty').hidden = true;
  $('viewer').hidden = false;
  $('vTitle').textContent = j.filename;
  $('saveState').textContent = '';
  const audio = $('audio');
  if (!audio.src.endsWith(`/api/jobs/${id}/audio`)) audio.src = `/api/jobs/${id}/audio`;
  renderPolish(j);
  renderSummaryState(j);
  renderSummary();
  showTab(tab || prevTab || 'transcript');
  renderJobs();
}

// ---------------------------------------------------------------- 分頁：逐字稿 / 重點整理
// 「逐字稿」和「逐字稿（AI 潤稿）」共用同一個畫面，只是顯示的版本不同
function showTab(name) {
  current.tab = name;
  document.querySelectorAll('.tabs [data-tab]').forEach((b) => b.classList.toggle('on', b.dataset.tab === name));
  $('tabTranscript').hidden = name === 'summary';
  $('tabSummary').hidden = name !== 'summary';
  if (name !== 'summary') {
    current.view = name === 'polished' ? 'polished' : 'original';
    renderSpeakers();
    renderSegments();
  }
}
// 目前顯示的逐字稿版本（在重點整理分頁時，是最後看的那個版本）
function doc() {
  return current.view === 'polished' && current.polished ? current.polished : current.result;
}
document.querySelectorAll('.tabs [data-tab]').forEach((b) => { b.onclick = () => showTab(b.dataset.tab); });

// ---------------------------------------------------------------- AI 重點整理
const WEEK = '日一二三四五六';
function fmtMeeting(t) {
  const d = new Date(t * 1000);
  return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}（${WEEK[d.getDay()]}）${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function renderSummaryState(j) {
  const p = (j && j.summary) || {};
  current.summaryWas = p.status || null;
  const running = p.status === 'running';
  $('summaryBtn').disabled = running;
  const bar = $('summaryBar');
  bar.className = 'polish-bar';
  bar.hidden = !(running || p.status === 'error');
  if (running) {
    $('summaryText').textContent = `AI 重點整理中（${p.model}）… ${Math.round((p.progress || 0) * 100)}%`;
    bar.querySelector('.bar > div').style.width = `${Math.max(5, Math.round((p.progress || 0) * 100))}%`;
  } else if (p.status === 'error') {
    bar.classList.add('error');
    $('summaryText').textContent = `AI 重點整理失敗：${p.error}`;
  }
}

// 可編輯的文字：改了就更新資料並自動儲存
function editable(value, onChange, ph = '點這裡輸入…') {
  const t = el('div', { className: 'txt', contentEditable: 'plaintext-only', textContent: value, spellcheck: false });
  t.dataset.ph = ph;
  t.oninput = () => { onChange(t.textContent.trim()); scheduleSummarySave(); };
  t.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); t.blur(); } }; // 一項一行
  return t;
}

// 可編輯的清單：每項可以修改、刪除，最後有「新增」
function editList(arr, key, { todo = false, addText = '＋ 新增一項' } = {}) {
  const ul = el('ul', { className: 'edit-list' + (todo ? ' todo-list' : '') });
  ul.dataset.list = key;
  arr.forEach((item, i) => {
    const del = el('button', { className: 'item-del', title: '刪除這一項', textContent: '✕' });
    del.onclick = () => { arr.splice(i, 1); renderSummary(); saveSummary(); };
    if (todo) {
      const txt = editable(item.text, (v) => { item.text = v; }, '輸入待辦事項…');
      txt.classList.toggle('done', item.done);
      const cb = el('input', { type: 'checkbox', checked: item.done });
      cb.onchange = () => { item.done = cb.checked; txt.classList.toggle('done', item.done); saveSummary(); };
      ul.append(el('li', {}, cb, txt, del));
    } else {
      ul.append(el('li', {}, el('span', { className: 'bullet', textContent: '•' }),
        editable(item, (v) => { arr[i] = v; }), del));
    }
  });
  const add = el('button', { className: 'add', textContent: addText });
  add.onclick = () => {
    arr.push(todo ? { text: '', done: false } : '');
    renderSummary();
    const items = document.querySelectorAll(`[data-list="${key}"] .txt`);
    if (items.length) items[items.length - 1].focus();
  };
  return el('div', {}, ul, add);
}

function renderSummary() {
  const box = $('tabSummary');
  box.textContent = '';
  const sm = current.summary, r = current.result;
  box.classList.toggle('is-empty', !sm);
  if (!sm) {
    const btn = el('button', { className: 'primary', textContent: '📋 產生重點整理' });
    btn.onclick = () => $('summaryBtn').click();
    box.append(el('div', { className: 'placeholder' },
      el('div', { textContent: '還沒有重點整理。' }),
      el('div', { className: 'small', textContent: '會整理出會議時間、目的、重點、結論、各發言人的重點和待辦事項。' }), btn));
    return;
  }
  const name = (sid) => r.speakers[sid] || sid;
  const who = (sid) => {
    const dot = el('span', { className: 'dot' });
    dot.style.background = colorOf(sid);
    return el('div', { className: 'who' }, dot, name(sid));
  };

  const copyBtn = el('button', { textContent: '複製' });
  copyBtn.onclick = async () => {
    await navigator.clipboard.writeText(summaryMarkdown());
    copyBtn.textContent = '✓ 已複製';
    setTimeout(() => { copyBtn.textContent = '複製'; }, 1500);
  };
  const mdBtn = el('button', { textContent: '匯出 Markdown' });
  mdBtn.onclick = () => download(summaryMarkdown(), `${baseName()}_會議重點.md`);
  box.append(el('div', { className: 's-head' },
    el('span', { className: 'muted small', textContent: `由 ${sm.model} 整理於 ${fmtDate(sm.time)} · 點文字可以直接修改，會自動儲存` }),
    el('div', { className: 'btns' }, copyBtn, mdBtn)));

  box.append(el('h3', { textContent: '會議時間' }),
    el('div', {}, fmtMeeting(sm.meeting.time), `，長度 ${fmtTime(r.duration)}`),
    el('div', { className: 'muted small', textContent: `依據：${sm.meeting.source}` }));
  const purpose = editable(sm.purpose, (v) => { sm.purpose = v; }, '輸入會議目的…');
  purpose.classList.add('purpose');
  purpose.onkeydown = null; // 目的可以多行
  box.append(el('h3', { textContent: '會議目的' }), purpose);
  box.append(el('h3', { textContent: '會議重點' }), editList(sm.key_points, 'key_points'));
  box.append(el('h3', { textContent: '會議結論' }), editList(sm.conclusions, 'conclusions'));

  // 逐字稿裡有、但整理結果沒有的發言人，也列出來，可以手動補上
  for (const sid of speakerIds()) {
    if (r.diarized && !sm.speakers.some((sp) => sp.id === sid)) sm.speakers.push({ id: sid, points: [], todos: [] });
  }
  box.append(el('h3', { textContent: '各發言人重點整理' }));
  if (!sm.speakers.length) box.append(el('div', { className: 'empty-note', textContent: '（沒有分辨發言人）' }));
  for (const sp of sm.speakers) box.append(who(sp.id), editList(sp.points, `p-${sp.id}`));

  box.append(el('h3', { textContent: '各發言人待辦事項' }));
  for (const sp of sm.speakers) {
    box.append(who(sp.id), editList(sp.todos, `t-${sp.id}`, { todo: true, addText: '＋ 新增待辦事項' }));
  }
}

let summarySaveTimer = null;
function scheduleSummarySave() {
  $('saveState').textContent = '尚未儲存…';
  clearTimeout(summarySaveTimer);
  summarySaveTimer = setTimeout(saveSummary, 800);
}

async function saveSummary() {
  clearTimeout(summarySaveTimer);
  summarySaveTimer = null;
  const { id, summary } = current;
  try {
    await api(`/api/jobs/${id}/summary`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(summary) });
    if (current && current.id === id) $('saveState').textContent = '✓ 已儲存';
  } catch (e) { $('saveState').textContent = '儲存失敗：' + e.message; }
}

function summaryMarkdown() {
  const sm = current.summary, r = current.result;
  const name = (sid) => r.speakers[sid] || sid;
  const filled = (a) => a.filter((t) => (typeof t === 'string' ? t : t.text).trim());
  const items = (a, empty = '（逐字稿中沒有明確提到）') => (filled(a).length ? filled(a).map((t) => `- ${t}`) : [empty]);
  const out = [`# 會議重點：${r.filename || ''}`, '',
    '## 會議時間', `${fmtMeeting(sm.meeting.time)}，長度 ${fmtTime(r.duration)}`, '',
    '## 會議目的', sm.purpose || '（逐字稿中沒有明確說明）', '',
    '## 會議重點', ...items(sm.key_points), '',
    '## 會議結論', ...items(sm.conclusions), '',
    '## 各發言人重點整理'];
  for (const sp of sm.speakers.filter((x) => filled(x.points).length)) out.push('', `### ${name(sp.id)}`, ...items(sp.points));
  out.push('', '## 各發言人待辦事項');
  const withTodos = sm.speakers.filter((sp) => filled(sp.todos).length);
  if (!withTodos.length) out.push('（會議中沒有明確指派的待辦事項）');
  for (const sp of withTodos) out.push('', `### ${name(sp.id)}`, ...filled(sp.todos).map((t) => `- [${t.done ? 'x' : ' '}] ${t.text}`));
  return out.join('\r\n') + '\r\n';
}

$('summaryBtn').onclick = async () => {
  if (!current || !current.result) return;
  if (!hasOpenAI) {
    alert('請先在左邊「AI 潤稿設定」貼上 OpenAI API 金鑰。');
    $('openaiCard').scrollIntoView({ behavior: 'smooth' });
    return;
  }
  if (offline) { alert('目前是「強制離線」，AI 重點整理需要連網，請先關閉強制離線。'); return; }
  const r = current.result;
  $('summaryModel').value = openaiModel;
  $('summaryChars').textContent = r.segments.reduce((a, s) => a + s.text.length, 0).toLocaleString();
  $('summarySrc').textContent = current.polished ? '會使用「AI 潤稿」版的逐字稿來整理。' : '';
  $('summaryInfo').textContent = current.summary ? '已經有重點整理了，重新整理會取代目前的內容（包含待辦事項的勾選）。' : '';
  if ((await ask($('summaryDialog'))) !== 'ok') return;
  const { id } = current;
  try {
    await flushSave(); // 先存好改過的發言人名字和文字，整理時才會用到
    await postJSON(`/api/jobs/${id}/summary`, { model: $('summaryModel').value });
  } catch (e) { alert('無法開始整理：' + e.message); return; }
  showTab('summary');
  await refreshJobs();
};

// ---------------------------------------------------------------- AI 潤稿
function renderPolish(j) {
  const p = (j && j.polish) || {};
  current.polishWas = p.status || null;
  const running = p.status === 'running';
  const pct = Math.round((p.progress || 0) * 100);
  $('polishBtn').disabled = running;
  $('unpolishBtn').hidden = running || !current.polished;
  $('polishedTab').textContent = running ? `逐字稿（AI 潤稿中 ${pct}%）` : '逐字稿（AI 潤稿）';
  const bar = $('polishBar');
  bar.className = 'polish-bar';
  bar.hidden = !(running || p.status === 'error');
  if (running) {
    $('polishText').textContent = `AI 潤稿中（${p.model}）… ${pct}%，原本的逐字稿可以照常編輯`;
    bar.querySelector('.bar > div').style.width = `${Math.max(3, pct)}%`;
  } else if (p.status === 'error') {
    bar.classList.add('error');
    $('polishText').textContent = `AI 潤稿失敗：${p.error}`;
  }
  if (current.view === 'polished' && running) renderSegments(); // 更新「潤稿中」的提示
}

$('polishBtn').onclick = async () => {
  if (!current || !current.result) return;
  if (!hasOpenAI) {
    alert('請先在左邊「AI 潤稿設定」貼上 OpenAI API 金鑰。');
    $('openaiCard').scrollIntoView({ behavior: 'smooth' });
    return;
  }
  if (offline) { alert('目前是「強制離線」，AI 潤稿需要連網，請先關閉強制離線。'); return; }
  const r = current.result;
  $('polishModel').value = openaiModel; // 每次打開都從預設模型開始，這次可以改選別的
  $('polishChars').textContent = r.segments.reduce((a, s) => a + s.text.length, 0).toLocaleString();
  $('polishInfo').textContent = current.polished ? '已經有 AI 潤稿版了，重新潤稿會從原本的逐字稿重做，並取代目前的潤稿版（包含你在潤稿版做的修改）。' : '';
  if ((await ask($('polishDialog'))) !== 'ok') return;
  const { id } = current;
  try {
    await flushSave();
    await postJSON(`/api/jobs/${id}/polish`, { model: $('polishModel').value, glossary: $('polishGlossary').value });
  } catch (e) { alert('無法開始潤稿：' + e.message); return; }
  await refreshJobs();
  showTab('polished'); // 打開新的分頁，顯示進度，完成後顯示結果
};

$('unpolishBtn').onclick = async () => {
  if (!confirm('確定刪除「逐字稿（AI 潤稿）」嗎？原本的逐字稿不受影響。')) return;
  const { id } = current;
  try { await api(`/api/jobs/${id}/polished`, { method: 'DELETE' }); } catch (e) { alert(e.message); return; }
  await refreshJobs();
  openJob(id, 'transcript');
};

function speakerIds() {
  return Object.keys(current.result.speakers);
}
function colorOf(sid) {
  return COLORS[speakerIds().indexOf(sid) % COLORS.length];
}

function renderMeta() {
  const r = doc();
  const n = speakerIds().length;
  const fixes = r === current.result ? r.segments.reduce((a, s) => a + autoFixes(s).length, 0) : 0;
  $('vMeta').textContent = `長度 ${fmtTime(r.duration)} · ${r.segments.length} 段` +
    (r.diarized ? ` · ${n} 位發言人` : ' · 未分辨發言人') + (fixes ? ` · 自動訂正 ${fixes} 處` : '');
}

function renderSpeakers() {
  const r = doc();
  const box = $('speakerList');
  box.textContent = '';
  for (const sid of speakerIds()) {
    const count = r.segments.filter((s) => s.speaker === sid).length;
    const dot = el('span', { className: 'dot' });
    dot.style.background = colorOf(sid);
    const input = el('input', { type: 'text', value: r.speakers[sid] });
    input.oninput = () => {
      const v = input.value.trim() || sid;
      // 兩個版本的發言人名字一起改
      for (const [ver, d] of [['original', current.result], ['polished', current.polished]]) {
        if (d && d.speakers) { d.speakers[sid] = v; scheduleSave(ver); }
      }
      if (current.summary) renderSummary();
      document.querySelectorAll(`option[value="${sid}"]`).forEach((o) => { o.textContent = v; });
    };
    const chip = el('label', { className: 'spk' }, dot, input, el('span', { className: 'n', textContent: `${count} 段` }));
    if (!speakerUsed(sid) && speakerIds().length > 1) { // 沒有任何段落的發言人可以刪掉（例如多加了一個）
      const del = el('button', { className: 'spk-del', textContent: '×', title: '刪除這位發言人' });
      del.onclick = (e) => { e.preventDefault(); removeSpeaker(sid); };
      chip.append(del);
    }
    box.append(chip);
  }
  const add = el('button', { className: 'spk-add', textContent: '＋ 新增發言人',
    title: '自動分辨把兩個人當成同一人、或漏掉某個人時，新增後在每一段左邊的選單改成他' });
  add.onclick = addSpeaker;
  box.append(add);
  renderMeta();
}

// 兩個版本（原始 / AI 潤稿）共用同一組發言人
function speakerDocs() {
  return [['original', current.result], ['polished', current.polished]].filter(([, d]) => d && d.speakers);
}
function speakerUsed(sid) {
  return speakerDocs().some(([, d]) => d.segments.some((s) => s.speaker === sid));
}

function addSpeaker() {
  const ids = speakerIds();
  let n = ids.length + 1;
  while (ids.includes(`S${n}`)) n++;
  const sid = `S${n}`;
  for (const [ver, d] of speakerDocs()) {
    if (!d.diarized) { // 原本沒分辨發言人：唯一的「講者」改成「講者 1」，之後開始分人
      for (const k of Object.keys(d.speakers)) if (d.speakers[k] === '講者') d.speakers[k] = '講者 1';
      d.diarized = true;
    }
    d.speakers[sid] = `講者 ${n}`;
    scheduleSave(ver);
  }
  renderSpeakers();
  renderSegments();
  if (current.summary) renderSummary();
  const inputs = $('speakerList').querySelectorAll('.spk input'); // 直接讓使用者輸入名字
  const last = inputs[inputs.length - 1];
  if (last) { last.focus(); last.select(); }
}

function removeSpeaker(sid) {
  if (speakerUsed(sid)) return;
  for (const [ver, d] of speakerDocs()) { delete d.speakers[sid]; scheduleSave(ver); }
  renderSpeakers();
  renderSegments();
  if (current.summary) renderSummary();
}

function renderSegments() {
  const box = $('segments');
  box.textContent = '';
  lastPlaying = null;
  // 還沒有潤稿版：這個分頁是空的，只顯示說明（不顯示發言人列、不能匯出）
  const empty = current.view === 'polished' && !current.polished;
  $('speakersBar').hidden = empty;
  document.querySelectorAll('[data-export]').forEach((b) => { b.disabled = empty; });
  if (empty) {
    const j = jobs.find((x) => x.id === current.id);
    const p = (j && j.polish) || {};
    if (p.status === 'running') {
      box.append(el('div', { className: 'placeholder' },
        el('div', { textContent: `AI 潤稿中… ${Math.round((p.progress || 0) * 100)}%` }),
        el('div', { className: 'small', textContent: '完成後會顯示在這裡。原本的逐字稿可以照常編輯。' })));
    } else {
      const btn = el('button', { className: 'primary', textContent: '✨ 產生 AI 潤稿逐字稿' });
      btn.onclick = () => $('polishBtn').click();
      box.append(el('div', { className: 'placeholder' },
        el('div', { textContent: '還沒有 AI 潤稿版。' }),
        el('div', { className: 'small', textContent: '會修正錯字、刪除語助詞、修正斷句，結果放在這個分頁，原本的逐字稿不會被改動。' }),
        btn));
    }
    return;
  }
  const r = doc();
  const ver = current.view === 'polished' ? 'polished' : 'original';
  r.segments.forEach((s, i) => {
    const time = el('button', { className: 'time', textContent: fmtTime(s.start), title: '從這裡播放' });
    time.onclick = () => { const a = $('audio'); a.currentTime = s.start; a.play(); };

    const sel = el('select');
    for (const sid of speakerIds()) sel.append(el('option', { value: sid, textContent: r.speakers[sid] }));
    sel.value = s.speaker;
    sel.style.color = colorOf(s.speaker);
    sel.onchange = () => {
      s.speaker = sel.value;
      sel.style.color = colorOf(s.speaker);
      row.style.borderLeftColor = colorOf(s.speaker);
      renderSpeakers();
      scheduleSave(ver);
    };

    const text = el('div', { className: 'text', contentEditable: 'plaintext-only', textContent: s.text, spellcheck: false });
    text.oninput = () => { s.text = text.textContent; scheduleSave(ver); };
    // 改完一段（離開這段）才算確認的訂正，記到訂正資料庫；打字中的自動儲存不學
    let editStart = s.text;
    text.onfocus = () => { editStart = s.text; };
    text.onblur = () => {
      if (ver === 'original' && s.text !== editStart) { editStart = s.text; scheduleSave(ver, i); flushSave().catch(() => {}); }
    };
    const cell = el('div', { className: 'seg-cell' }, text);
    if (ver === 'original' && autoFixes(s).length && typeof s.asr_text === 'string') {
      const undo = el('button', { className: 'fix-undo', textContent: '還原原文', title: '改回語音辨識的原文；之後這筆自動訂正不會再套用在相同情況' });
      const note = el('div', { className: 'auto-fix' },
        el('span', { className: 'fix-badge', textContent: `自動訂正 ${autoFixes(s).length}`,
          title: autoFixes(s).map((f) => `${f.old} → ${f.new}`).join('\n') }),
        el('span', { className: 'muted small', textContent: `原文：${s.asr_text}` }), undo);
      undo.onclick = () => {
        s.text = s.asr_text;
        text.textContent = s.text;
        editStart = s.text;
        delete s.auto_corrections;
        note.remove();
        renderMeta();
        scheduleSave(ver, i);
        flushSave().catch(() => {});
      };
      cell.append(note);
    }

    const row = el('div', { className: 'seg' }, time, sel, cell);
    row.dataset.i = i;
    row.style.borderLeftColor = colorOf(s.speaker);
    box.append(row);
  });
}

const pendingSaves = {}; // version → 儲存函式
const pendingLearn = {}; // version → 改完、要記到訂正資料庫的段落編號
function scheduleSave(version = 'original', learnIndex = null) {
  $('saveState').textContent = '尚未儲存…';
  clearTimeout(saveTimer);
  const { id } = current;
  const data = version === 'polished' ? current.polished : current.result;
  if (learnIndex != null && version === 'original') (pendingLearn[version] ||= new Set()).add(learnIndex);
  pendingSaves[version] = async () => {
    delete pendingSaves[version];
    const learnSet = pendingLearn[version];
    delete pendingLearn[version];
    const learnParam = learnSet && learnSet.size ? `&learn=${[...learnSet].join(',')}` : '';
    try {
      const r = await api(`/api/jobs/${id}/result?version=${version}${learnParam}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });
      if (current && current.id === id) $('saveState').textContent = '✓ 已儲存' + learnedText(r.corrections);
    } catch (e) {
      if (learnSet) for (const k of learnSet) (pendingLearn[version] ||= new Set()).add(k); // 下次儲存成功時再記
      $('saveState').textContent = '儲存失敗：' + e.message;
      throw e;
    }
  };
  saveTimer = setTimeout(() => flushSave().catch(() => {}), 800);
}
// 還沒存的修改馬上存（例如開始潤稿、切換檔案前）
async function flushSave() {
  clearTimeout(saveTimer);
  for (const fn of Object.values(pendingSaves)) await fn();
}

// 播放時標示目前這一段
let lastPlaying = null;
$('audio').ontimeupdate = () => {
  if (!current || !current.result) return;
  const t = $('audio').currentTime;
  if (current.view === 'polished' && !current.polished) return;
  const segs = doc().segments;
  let idx = -1;
  for (let i = 0; i < segs.length; i++) {
    if (segs[i].start <= t) idx = i; else break;
  }
  if (idx >= 0 && t > segs[idx].end + 2) idx = -1; // 段落之間的空白
  const row = idx >= 0 ? $('segments').querySelector(`.seg[data-i="${idx}"]`) : null;
  if (row === lastPlaying) return;
  if (lastPlaying) lastPlaying.classList.remove('playing');
  lastPlaying = row;
  if (row) {
    row.classList.add('playing');
    if ($('follow').checked && !$('audio').paused && !row.contains(document.activeElement)) {
      row.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }
  }
};

// ---------------------------------------------------------------- 匯出
function exportText(fmt) {
  const r = doc();
  const name = (sid) => r.speakers[sid] || sid;
  if (fmt === 'txt') {
    const lines = [`逐字稿：${r.filename || ''}`, `長度：${fmtTime(r.duration)}`, ''];
    for (const s of r.segments) lines.push(`[${fmtTime(s.start)}] ${name(s.speaker)}：${s.text}`);
    return lines.join('\r\n');
  }
  if (fmt === 'srt') {
    return r.segments.map((s, i) =>
      `${i + 1}\r\n${fmtTime(s.start, true)} --> ${fmtTime(s.end, true)}\r\n${name(s.speaker)}：${s.text}\r\n`).join('\r\n');
  }
  // csv
  const q = (v) => `"${String(v).replace(/"/g, '""')}"`;
  const rows = [['開始', '結束', '發言人', '內容'].map(q).join(',')];
  for (const s of r.segments) rows.push([fmtTime(s.start), fmtTime(s.end), name(s.speaker), s.text].map(q).join(','));
  return rows.join('\r\n');
}

document.querySelectorAll('[data-export]').forEach((btn) => {
  btn.onclick = () => {
    const fmt = btn.dataset.export;
    const suffix = doc() === current.polished ? '_逐字稿(AI潤稿)' : '_逐字稿';
    download(exportText(fmt), `${baseName()}${suffix}.${fmt}`);
  };
});

// 下載資料包（ZIP，伺服器端產生）：先把還沒存的修改存起來，資料包才會是最新的
$('packageBtn').onclick = async () => {
  const btn = $('packageBtn');
  btn.disabled = true;
  try {
    await flushSave();
    if (summarySaveTimer && current.summary) await saveSummary();
    const a = el('a', { href: `/api/jobs/${current.id}/package`, download: '' });
    a.click();
  } catch (e) {
    alert(`下載失敗：${e.message}`);
  } finally {
    setTimeout(() => { btn.disabled = false; }, 1000);
  }
};

function baseName() {
  return (current.result.filename || 'transcript').replace(/\.[^.]+$/, '');
}
function download(text, filename) {
  const blob = new Blob(['\ufeff' + text], { type: 'text/plain;charset=utf-8' });
  const a = el('a', { href: URL.createObjectURL(blob), download: filename });
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

// ---------------------------------------------------------------- 啟動
loadPrompts().catch(() => {});
loadInfo().then(checkKeys).catch(() => { $('deviceInfo').textContent = '無法連線到伺服器'; });
refreshJobs();

// ---------------------------------------------------------------- 訂正資料庫（與 Meeting Hub 共用）
function autoFixes(s) { return Array.isArray(s && s.auto_corrections) ? s.auto_corrections : []; }
function learnedText(c) {
  if (!c) return '';
  if (c.error) return `（${c.error}）`;
  const parts = [];
  if (c.learned) parts.push(`記住 ${c.learned} 筆訂正`);
  if (c.rejected) parts.push(`停止套用 ${c.rejected} 筆被還原的自動訂正`);
  return parts.length ? `（訂正資料庫：${parts.join('，')}）` : '';
}
const CORR_KIND = { utterance: '整句', context: '前後文', phrase: '詞語' };
const CORR_STATUS = { active: '使用中', disabled: '已停用', inactive: '已無依據', rejected: '已被還原，不套用', conflict: '有衝突，不套用' };
async function renderCorrections() {
  const box = $('corrList');
  let rules;
  try { rules = (await api('/api/corrections')).rules || []; } catch (e) { box.textContent = '無法讀取訂正資料庫：' + e.message; return; }
  box.textContent = '';
  if (!rules.length) { box.append(el('p', { className: 'muted', textContent: '尚無訂正紀錄。修改逐字稿的文字後，會自動記住改過的錯字。' })); return; }
  for (const r of rules) {
    const toggle = el('input', { type: 'checkbox', checked: r.enabled, title: '啟用這筆訂正' });
    toggle.onchange = async () => {
      toggle.disabled = true;
      try { await api(`/api/corrections/${r.id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: toggle.checked }) }); }
      catch (e) { toggle.checked = !toggle.checked; alert(e.message); }
      await renderCorrections();
    };
    const del = el('button', { className: 'item-del', textContent: '刪除', title: '刪除這筆訂正' });
    del.onclick = async () => {
      if (!confirm('刪除這筆訂正？之後不會再自動套用，也不會再記住相同的修改。已產生的逐字稿不受影響。')) return;
      try { await api(`/api/corrections/${r.id}`, { method: 'DELETE' }); } catch (e) { alert(e.message); }
      await renderCorrections();
    };
    const where = r.kind === 'context' ? `：${r.left}［${r.old}］${r.right}` : '';
    box.append(el('div', { className: 'corr-row' },
      el('div', { className: 'corr-main' },
        el('div', {}, el('del', { textContent: r.old }), ' → ', el('b', { textContent: r.new })),
        el('div', { className: 'muted small', textContent:
          `${CORR_KIND[r.kind] || r.kind}${where}｜${CORR_STATUS[r.status] || r.status}｜學習 ${r.support} 次・自動訂正 ${r.applied} 次${r.rejected ? `・被還原 ${r.rejected} 次` : ''}` })),
      el('label', { className: 'check' }, toggle, '啟用'), del));
  }
}
$('corrBtn').onclick = async () => {
  $('corrList').textContent = '正在載入…';
  $('corrDialog').showModal();
  await renderCorrections();
};
