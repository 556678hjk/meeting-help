import { useEffect, useState } from 'react';
import { api, fmtDate, fmtTime } from '../services/api';
import { PROVIDER_SHORT, STATUS_TEXT, type SessionSummary } from '../services/types';

export function HistoryPage() {
  const [items, setItems] = useState<SessionSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = () => api.listSessions().then(setItems).catch((e) => setError((e as Error).message));
  useEffect(() => { void load(); }, []);

  const remove = async (s: SessionSummary) => {
    if (!confirm(`確定要刪除「${s.title}」嗎？刪除後無法復原。`)) return;
    try {
      await api.deleteSession(s.session_id);
      await load();
    } catch (e) {
      alert(`刪除失敗：${(e as Error).message}`);
    }
  };

  return (
    <div className="page">
      <section className="card grow">
        <div className="card-head"><h2>歷史紀錄</h2><button onClick={load}>重新整理</button></div>
        {error && <div className="alert error">{error}</div>}
        {items && items.length === 0 && <p className="muted center">還沒有任何逐字稿</p>}
        {!items && !error && <p className="muted center">讀取中…</p>}
        <ul className="history">
          {items?.map((s) => (
            <li key={s.session_id}>
              <a className="h-main" href={`#/history/${s.session_id}`}>
                <div className="h-title">
                  {s.title}
                  <span className={`chip st-${s.status}`}>{STATUS_TEXT[s.status]}</span>
                  <span className={`chip ${s.asr_provider === 'mock' ? 'mock' : ''}`}>{PROVIDER_SHORT[s.asr_provider] ?? s.asr_provider}</span>
                </div>
                <div className="muted small">
                  {fmtDate(s.created_at)} · {fmtTime(s.duration_seconds)} · {s.segment_count} 段
                </div>
                {s.preview && <div className="h-preview">{s.preview}</div>}
              </a>
              <div className="h-actions">
                <a className="btn" href={api.exportUrl(s.session_id, 'json')} download>JSON</a>
                <a className="btn" href={api.exportUrl(s.session_id, 'txt')} download>TXT</a>
                <button className="danger-text" onClick={() => remove(s)}
                  disabled={s.status === 'recording' || s.status === 'paused'}>刪除</button>
              </div>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
