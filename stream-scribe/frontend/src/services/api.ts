import type { KeyInfo, Language, MeetingNotes, ProviderId, ServerInfo, Session, SessionSummary, Usage } from './types';

const json = (method: string, body: unknown): RequestInit => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(path, init);
  if (!r.ok) {
    let msg = `${r.status} ${r.statusText}`;
    try {
      const body = await r.json();
      if (body.detail) msg = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
    } catch { /* 不是 JSON */ }
    throw new Error(msg);
  }
  return (r.status === 204 ? undefined : await r.json()) as T;
}

export const api = {
  info: () => req<ServerInfo>('/api/info'),
  createSession: (title: string, language: Language, provider: ProviderId, translate: boolean, recordAudio: boolean) =>
    req<Session>('/api/sessions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title, language, provider, translate, record_audio: recordAudio }),
    }),
  listSessions: () => req<SessionSummary[]>('/api/sessions'),
  openFolder: () => req<void>('/api/open-folder', { method: 'POST' }),
  getSession: (id: string) => req<Session>(`/api/sessions/${encodeURIComponent(id)}`),
  deleteSession: (id: string) => req<void>(`/api/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  exportUrl: (id: string, format: 'json' | 'txt') =>
    `/api/sessions/${encodeURIComponent(id)}/export?format=${format}`,
  packageUrl: (id: string) => `/api/sessions/${encodeURIComponent(id)}/package`,
  makeNotes: (id: string, model?: string) =>
    req<Session>(`/api/sessions/${encodeURIComponent(id)}/notes`, json('POST', { model: model || null })),
  saveNotes: (id: string, notes: MeetingNotes) =>
    req<Session>(`/api/sessions/${encodeURIComponent(id)}/notes`, json('PUT', notes)),
  getKey: () => req<KeyInfo>('/api/settings/openai'),
  saveKey: (apiKey: string) => req<KeyInfo>('/api/settings/openai', json('PUT', { api_key: apiKey })),
  clearKey: () => req<KeyInfo>('/api/settings/openai', { method: 'DELETE' }),
  openaiModels: () => req<string[]>('/api/openai/models'),
  audioUrl: (id: string, download = false) =>
    `/api/sessions/${encodeURIComponent(id)}/audio${download ? '?download=1' : ''}`,
};

export function wsUrl(sessionId: string): string {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${location.host}/ws/transcribe/${encodeURIComponent(sessionId)}`;
}

export function fmtTime(sec: number | null | undefined): string {
  if (sec == null) return '--:--';
  const s = Math.floor(sec);
  const h = Math.floor(s / 3600);
  const mm = String(Math.floor(s / 60) % 60).padStart(2, '0');
  const ss = String(s % 60).padStart(2, '0');
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

export function fmtDate(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('zh-TW', { hour12: false });
}

const num = (n: number) => Math.round(n).toLocaleString('en-US');

function fmtSeconds(sec: number): string {
  const s = Math.round(sec);
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  return s % 60 ? `${m} 分 ${s % 60} 秒` : `${m} 分`;
}

/** 用量的每一項（顯示用），例如 ["辨識 3 分 20 秒（約 US$0.06）", "翻譯 1,234 token"]。
 *  pricePerMin：辨識服務每分鐘價格（按秒計費的服務才有）。 */
export function usageParts(usage: Usage | undefined, pricePerMin?: number | null): string[] {
  const parts: string[] = [];
  const tr = usage?.transcribe;
  if (tr?.seconds != null) {
    const cost = pricePerMin ? `（約 US$${((tr.seconds / 60) * pricePerMin).toFixed(3)}）` : '';
    parts.push(`辨識 ${fmtSeconds(tr.seconds)}${cost}`);
  } else if (tr && (tr.input_tokens || tr.output_tokens)) {
    parts.push(`辨識 ${num((tr.input_tokens ?? 0) + (tr.output_tokens ?? 0))} token`);
  }
  for (const [kind, name] of [['translate', '翻譯'], ['notes', '會議整理']] as const) {
    const t = usage?.[kind];
    if (t && (t.input_tokens || t.output_tokens)) {
      parts.push(`${name} ${num((t.input_tokens ?? 0) + (t.output_tokens ?? 0))} token`);
    }
  }
  return parts;
}

/** 複製用的純文字。有譯文時放在原文下一行（withTranslation=false 時不放）。 */
export function transcriptText(segments: { start_time: number | null; text: string; translation?: string | null }[],
  withTranslation = true): string {
  return segments.filter((s) => s.text).map((s) => {
    const line = `[${fmtTime(s.start_time)}] ${s.text}`;
    return withTranslation && s.translation ? `${line}\n        → ${s.translation}` : line;
  }).join('\n');
}

/** 會議整理 → Markdown（複製用） */
export function notesMarkdown(title: string, n: MeetingNotes): string {
  const list = (items: string[]) => (items.length ? items.map((x) => `- ${x}`) : ['（無）']);
  return [
    `# ${title}｜會議整理`, '',
    '## 會議目的', '', n.purpose || '（無）', '',
    '## 會議重點', '', ...list(n.key_points), '',
    '## 會議結論', '', ...list(n.conclusions), '',
    '## 待辦事項', '',
    ...(n.todos.length ? n.todos.map((t) => `- [${t.done ? 'x' : ' '}] ${t.text}${t.owner ? `（負責：${t.owner}）` : ''}`) : ['（無）']),
  ].join('\n') + '\n';
}
