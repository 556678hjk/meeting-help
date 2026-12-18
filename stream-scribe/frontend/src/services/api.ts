import type { Language, ProviderId, ServerInfo, Session, SessionSummary } from './types';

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
  createSession: (title: string, language: Language, provider: ProviderId, translate: boolean) =>
    req<Session>('/api/sessions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title, language, provider, translate }),
    }),
  listSessions: () => req<SessionSummary[]>('/api/sessions'),
  getSession: (id: string) => req<Session>(`/api/sessions/${encodeURIComponent(id)}`),
  deleteSession: (id: string) => req<void>(`/api/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  exportUrl: (id: string, format: 'json' | 'txt') =>
    `/api/sessions/${encodeURIComponent(id)}/export?format=${format}`,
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

/** 複製用的純文字。有譯文時放在原文下一行（withTranslation=false 時不放）。 */
export function transcriptText(segments: { start_time: number | null; text: string; translation?: string | null }[],
  withTranslation = true): string {
  return segments.filter((s) => s.text).map((s) => {
    const line = `[${fmtTime(s.start_time)}] ${s.text}`;
    return withTranslation && s.translation ? `${line}\n        → ${s.translation}` : line;
  }).join('\n');
}
