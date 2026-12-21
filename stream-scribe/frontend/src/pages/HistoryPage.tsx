import { useEffect, useState } from 'react';
import { api, fmtDate, fmtTime, usageParts } from '../services/api';
import { PROVIDER_SHORT, STATUS_TEXT, type ServerInfo, type SessionSummary } from '../services/types';

export function HistoryPage({ info }: { info: ServerInfo | null }) {
  const price = (provider: string) => info?.providers.find((p) => p.id === provider)?.price_per_min;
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

  const openFolder = async () => {
    try {
      await api.openFolder();
    } catch (e) {
      alert(`無法開啟資料夾：${(e as Error).message}`);
    }
  };

  return (
    <div className="page">
      <section className="card grow">
        <div className="card-head"><h2>歷史紀錄</h2><button onClick={load}>重新整理</button></div>
        {info?.data_dir && (
          <div className="data-dir muted small">
            存放位置：<code title={info.data_dir}>{info.data_dir}</code>
            <button onClick={openFolder}>開啟資料夾</button>
          </div>
        )}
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
                  {s.has_audio && ' · 🎧 有錄音'}
                  {s.has_notes && ' · 📋 已整理'}
                </div>
                {usageParts(s.usage, price(s.asr_provider)).length > 0 && (
                  <div className="muted small usage">用量：{usageParts(s.usage, price(s.asr_provider)).join(' · ')}</div>
                )}
                {s.preview && <div className="h-preview">{s.preview}</div>}
              </a>
              <div className="h-actions">
                <a className="btn primary-btn" href={api.packageUrl(s.session_id)} download
                  title={`ZIP：${s.has_audio ? '錄音 MP3、' : ''}逐字稿 CSV、即時會議記錄 Markdown`}>⬇ 下載</a>
                {s.segment_count > 0 && <a className="btn" href={`#/notes/${s.session_id}`}>會議整理</a>}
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
