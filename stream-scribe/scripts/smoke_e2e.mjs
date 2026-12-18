// 端對端冒煙測試：對已經啟動的後端，建立 session → WebSocket 以真實速度送音訊（每 100 ms 一包）→
// 確認收到 partial / final / completed，讀回 JSON，並量延遲。
//
// 用法：
//   node scripts/smoke_e2e.mjs [--base http://127.0.0.1:8770] [--provider mock|openai|local] [--language auto|zh|en]
//                              [--wav a.wav --wav b.wav ...] [--translate]
// 沒有 --wav 時送合成的嗶聲（只適合 mock）。--wav 必須是 PCM16 mono，取樣率要等於該服務需要的
// （OpenAI 24000、本機 16000）；多個檔案之間會插入 1.5 秒靜音。
import fs from 'node:fs';

const args = process.argv.slice(2);
const opt = (name, def) => { const i = args.indexOf(`--${name}`); return i >= 0 ? args[i + 1] : def; };
const wavs = args.flatMap((a, i) => (a === '--wav' ? [args[i + 1]] : []));
const translate = args.includes('--translate');
const base = opt('base', 'http://127.0.0.1:8770');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const info = await (await fetch(`${base}/api/info`)).json();
const providerId = opt('provider', info.default_provider);
const provider = info.providers.find((p) => p.id === providerId);
if (!provider?.available) { console.error('無法使用', providerId, provider?.reason); process.exit(1); }
const SR = provider.sample_rate;
console.log('provider', providerId, provider.detail, SR, 'Hz');

function readWav(path) {
  const b = fs.readFileSync(path);
  let o = 12; let fmt = null;
  while (o < b.length) {
    const id = b.toString('ascii', o, o + 4); const size = b.readUInt32LE(o + 4);
    if (id === 'fmt ') fmt = { ch: b.readUInt16LE(o + 10), rate: b.readUInt32LE(o + 12), bits: b.readUInt16LE(o + 22) };
    if (id === 'data') {
      if (!fmt || fmt.ch !== 1 || fmt.bits !== 16 || fmt.rate !== SR) throw new Error(`${path} 必須是 ${SR} Hz、16-bit、mono`);
      return new Int16Array(b.buffer.slice(b.byteOffset + o + 8, b.byteOffset + o + 8 + size));
    }
    o += 8 + size + (size % 2);
  }
  throw new Error(`${path} 沒有 data`);
}
function tone(sec, amp = 6000) {
  const a = new Int16Array(Math.round(SR * sec));
  for (let i = 0; i < a.length; i++) a[i] = Math.round(amp * Math.sin((2 * Math.PI * 220 * i) / SR));
  return a;
}
const silence = (sec) => new Int16Array(Math.round(SR * sec));
const concat = (xs) => {
  const out = new Int16Array(xs.reduce((s, x) => s + x.length, 0));
  let o = 0;
  for (const x of xs) { out.set(x, o); o += x.length; }
  return out;
};
const parts = wavs.length
  ? [silence(0.5), ...wavs.flatMap((w) => [readWav(w), silence(1.5)])]
  : [silence(0.5), tone(2), silence(1), tone(1.5), silence(1)];
// 記下每段語音（非靜音部分）的起訖，用來量延遲
const speech = [];
let pos = 0;
for (const p of parts) {
  const isSilence = p.every((v) => v === 0);
  if (!isSilence) speech.push({ start: pos / SR, end: (pos + p.length) / SR });
  pos += p.length;
}
const pcm = concat(parts);

const session = await (await fetch(`${base}/api/sessions`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ title: '冒煙測試', language: opt('language', 'auto'), provider: providerId, translate }),
})).json();
if (!session.session_id) { console.error(session); process.exit(1); }

const ws = new WebSocket(`${base.replace(/^http/, 'ws')}/ws/transcribe/${session.session_id}`);
ws.binaryType = 'arraybuffer';
const events = [];
let t0 = 0;
const now = () => (performance.now() - t0) / 1000;
const done = new Promise((resolve, reject) => {
  ws.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    ev.at = now();
    events.push(ev);
    if (ev.type === 'final') console.log(`${ev.at.toFixed(2)}s final [${ev.start_time}–${ev.end_time}] ${ev.language} ${ev.text}`);
    if (ev.type === 'translation') {
      const f = events.find((e) => e.type === 'final' && e.segment_id === ev.segment_id);
      console.log(`${ev.at.toFixed(2)}s translation (+${f ? (ev.at - f.at).toFixed(2) : '?'}s) ${ev.language} ${ev.text}`);
    }
    if (ev.type === 'error') console.log('error', ev.code, ev.message);
    if (ev.type === 'completed') resolve(ev);
    if (ev.type === 'error' && !['asr_warning', 'translate_warning'].includes(ev.code)) reject(new Error(ev.message));
  };
  ws.onclose = () => reject(new Error('連線關閉，沒有收到 completed'));
});
await new Promise((r) => { ws.onopen = r; });
ws.send(JSON.stringify({ type: 'start', sample_rate: SR, encoding: 'pcm16', channels: 1 }));
while (!events.some((e) => e.type === 'ready')) await sleep(20);

const chunk = (SR * info.chunk_ms) / 1000;
t0 = performance.now();
for (let i = 0; i < pcm.length; i += chunk) {
  ws.send(pcm.slice(i, i + chunk).buffer);
  const due = ((i + chunk) / SR) * 1000;
  await sleep(Math.max(0, due - (performance.now() - t0)));
}
ws.send(JSON.stringify({ type: 'stop' }));
const completed = await done;

const saved = await (await fetch(`${base}/api/sessions/${session.session_id}`)).json();
const partials = events.filter((e) => e.type === 'partial');
const finals = events.filter((e) => e.type === 'final' && e.text);
// 延遲：每段語音開始 → 第一個 partial；每段語音結束 → final
const lat = speech.map((s, i) => {
  const p = partials.find((e) => e.at >= s.start && (!speech[i + 1] || e.at < speech[i + 1].start));
  const f = finals.find((e) => e.at >= s.end);
  return { speechStart: s.start, firstPartial: p ? +(p.at - s.start).toFixed(2) : null, final: f ? +(f.at - s.end).toFixed(2) : null };
});
console.log({ partials: partials.length, finals: finals.length, saved: saved.segments.length, status: saved.status,
  complete: completed.complete });
if (translate) {
  const trs = events.filter((e) => e.type === 'translation');
  const lag = trs.map((t) => t.at - (events.find((e) => e.type === 'final' && e.segment_id === t.segment_id)?.at ?? t.at));
  console.log({ translations: trs.length, savedTranslations: saved.segments.filter((x) => x.translation).length,
    translationLagSec: lag.map((x) => +x.toFixed(2)) });
}
console.table(lat);
const ok = finals.length === saved.segments.length && saved.status === 'completed' && finals.length > 0;
console.log(ok ? 'OK' : 'FAILED');
process.exit(ok ? 0 : 1);
