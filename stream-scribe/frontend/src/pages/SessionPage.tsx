import { useEffect, useRef, useState } from 'react';
import { CopyButton } from '../components/CopyButton';
import { TranscriptView } from '../components/TranscriptView';
import { api, fmtDate, fmtTime, transcriptText, usageParts } from '../services/api';
import { PROVIDER_SHORT, STATUS_TEXT, type ServerInfo, type Session } from '../services/types';

export function SessionPage({ id, info }: { id: string; info: ServerInfo | null }) {
  const audio = useRef<HTMLAudioElement>(null);
  const [s, setS] = useState<Session | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showTr, setShowTr] = useState(true);

  useEffect(() => {
    api.getSession(id).then(setS).catch((e) => setError((e as Error).message));
  }, [id]);

  const remove = async () => {
    if (!s || !confirm(`確定要刪除「${s.title}」嗎？刪除後無法復原。`)) return;
    try {
      await api.deleteSession(s.session_id);
      location.hash = '#/history';
    } catch (e) {
      alert(`刪除失敗：${(e as Error).message}`);
    }
  };

  if (error) return <div className="page"><div className="alert error">{error}</div><a href="#/history">← 回歷史紀錄</a></div>;
  if (!s) return <div className="page"><p className="muted center">讀取中…</p></div>;
  const hasTr = s.segments.some((x) => x.translation);
  const usage = usageParts(s.usage, info?.providers.find((p) => p.id === s.asr_provider)?.price_per_min);
  const seek = (sec: number) => {
    const a = audio.current;
    if (!a) return;
    a.currentTime = sec;
    void a.play();
  };

  return (
    <div className="page">
      <section className="card grow">
        <a href="#/history" className="small">← 回歷史紀錄</a>
        <div className="card-head">
          <h2>{s.title}</h2>
          <span className={`chip st-${s.status}`}>{STATUS_TEXT[s.status]}</span>
        </div>
        <div className="muted small">
          {fmtDate(s.created_at)} · 長度 {fmtTime(s.duration_seconds)} · {s.segments.length} 段 · 辨識：{PROVIDER_SHORT[s.asr_provider] ?? s.asr_provider} · 語言：{s.language}
        </div>
        {usage.length > 0 && <div className="muted small usage">用量：{usage.join(' · ')}</div>}
        {s.audio_file && (
          <div className="player">
            <audio ref={audio} controls preload="metadata" src={api.audioUrl(s.session_id)} />
            <span className="muted small">點逐字稿的時間可以跳到那一段</span>
          </div>
        )}
        {s.asr_provider === 'mock' && <div className="banner mock">這份是模擬模式產生的文字，不是真實語音辨識結果。</div>}
        {s.status === 'interrupted' && <div className="alert warn">錄音中途中斷：{s.error ?? '只保留已確認的文字'}</div>}
        {s.status === 'error' && <div className="alert error">發生錯誤：{s.error}</div>}
        {s.complete === false && <div className="alert warn">停止時等待最後結果逾時，最後一段文字可能不完整。</div>}
        <div className="toolbar">
          <CopyButton text={transcriptText(s.segments, hasTr && showTr)} />
          <a className="btn primary-btn" href={api.packageUrl(s.session_id)} download
            title="ZIP：錄音 MP3（有的話）、逐字稿 CSV、即時會議記錄 Markdown">⬇ 下載資料包</a>
          <a className="btn" href={`#/notes/${s.session_id}`}>{s.notes ? '📋 會議整理' : '📋 產生會議整理'}</a>
          <a className="btn" href={api.exportUrl(s.session_id, 'json')} download>下載 JSON</a>
          <a className="btn" href={api.exportUrl(s.session_id, 'txt')} download>匯出 TXT</a>
          {s.audio_file && <a className="btn" href={api.audioUrl(s.session_id, true)} download>下載錄音</a>}
          <button className="danger-text" onClick={remove}
            disabled={s.status === 'recording' || s.status === 'paused'}>刪除</button>
          {hasTr && (
            <label className="check"><input type="checkbox" checked={showTr} onChange={(e) => setShowTr(e.target.checked)} /> 顯示翻譯</label>
          )}
        </div>
        <TranscriptView segments={s.segments} autoScroll={false} empty="這份逐字稿沒有任何文字" showTranslation={showTr}
          onSeek={s.audio_file ? seek : undefined} />
      </section>
    </div>
  );
}
