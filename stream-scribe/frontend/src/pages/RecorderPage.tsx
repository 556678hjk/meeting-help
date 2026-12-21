import { useEffect, useState } from 'react';
import { CopyButton } from '../components/CopyButton';
import { LevelMeter } from '../components/LevelMeter';
import { TranscriptView } from '../components/TranscriptView';
import { useRecorder } from '../hooks/useRecorder';
import { fmtTime, transcriptText } from '../services/api';
import type { Language, ProviderId, ServerInfo } from '../services/types';

const PHASE_TEXT = {
  idle: '待命', starting: '準備中…', recording: '錄音中', paused: '已暫停', stopping: '正在收尾…',
  done: '已完成', disconnected: '連線中斷', error: '錯誤',
} as const;
const MIC_TEXT = { unknown: '尚未要求', granted: '已允許', denied: '被拒絕' } as const;
const CONN_TEXT = { none: '未連線', connecting: '連線中…', connected: '已連線', closed: '已關閉' } as const;

const PREF_KEY = 'streamscribe.provider';
const TRANSLATE_KEY = 'streamscribe.translate';
const AUDIO_KEY = 'streamscribe.saveAudio'; // 預設保存錄音：只有使用者取消勾選過才是 '0'

export function RecorderPage({ info }: { info: ServerInfo | null }) {
  const r = useRecorder();
  const [title, setTitle] = useState('');
  const [language, setLanguage] = useState<Language>('auto');
  const [autoScroll, setAutoScroll] = useState(true);
  const [providerId, setProviderId] = useState<ProviderId | null>(null);
  const [translate, setTranslate] = useState(() => localStorage.getItem(TRANSLATE_KEY) === '1');
  const [recordAudio, setRecordAudio] = useState(() => localStorage.getItem(AUDIO_KEY) !== '0');
  const providers = info?.providers ?? [];

  // 預設：上次選的（如果這台電腦還能用），否則伺服器建議的
  useEffect(() => {
    if (!info) return;
    const saved = localStorage.getItem(PREF_KEY);
    const ok = (id: string | null) => info.providers.some((p) => p.id === id && p.available);
    setProviderId((ok(saved) ? saved : info.default_provider) as ProviderId | null);
  }, [info]);

  const choose = (id: ProviderId) => {
    setProviderId(id);
    localStorage.setItem(PREF_KEY, id);
  };
  const provider = providers.find((p) => p.id === providerId) ?? null;
  // 模擬模式用模擬翻譯（不需要金鑰）；其他服務要有 OpenAI 金鑰才能翻譯
  const canTranslate = !!provider && (provider.mock || !!info?.translation?.available);
  const wantTranslate = translate && canTranslate;
  const toggleTranslate = (on: boolean) => {
    setTranslate(on);
    localStorage.setItem(TRANSLATE_KEY, on ? '1' : '0');
  };
  const canRecord = !!info?.recording?.available;
  const wantAudio = recordAudio && canRecord;
  const toggleAudio = (on: boolean) => {
    setRecordAudio(on);
    localStorage.setItem(AUDIO_KEY, on ? '1' : '0');
  };
  const finals = r.segments.filter((s) => s.is_final);
  const showMock = r.sessionId ? r.mock : !!provider?.mock;

  return (
    <div className="page recorder">
      {showMock && (
        <div className="banner mock">
          <b>模擬模式</b>：後端目前使用 mock ASR，不會做真實語音辨識。說話時會出現「【模擬】」開頭的固定句子，只用來測試錄音、串流和存檔流程。
        </div>
      )}

      <section className="card controls">
        <div className="fields">
          <label>標題
            <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="例如：研究會議（可留空）"
              disabled={r.active} maxLength={200} />
          </label>
          <label>語言
            <select value={language} onChange={(e) => setLanguage(e.target.value as Language)} disabled={r.active}>
              <option value="auto">自動偵測（中英混合）</option>
              <option value="zh">中文（繁體）</option>
              <option value="en">英文</option>
            </select>
          </label>
          <label>辨識服務
            {providers.length > 1 ? (
              <select value={providerId ?? ''} onChange={(e) => choose(e.target.value as ProviderId)} disabled={r.active}>
                {providers.map((p) => (
                  <option key={p.id} value={p.id} disabled={!p.available}>
                    {p.label}{p.available ? '' : '（無法使用）'}
                  </option>
                ))}
              </select>
            ) : (
              <div className="fixed-value">{provider ? provider.label : '讀取中…'}</div>
            )}
          </label>
        </div>
        {provider && (
          <div className="muted small provider-note">
            {provider.detail}
            {provider.cloud && (
              <>
                {' · '}<b>錄音會即時傳到 OpenAI 辨識</b>
                {provider.price_per_min ? `（約 US$${provider.price_per_min}/分鐘，只計算有說話的部分）` : ''}
                。錄製別人的聲音前，請先取得對方同意。
              </>
            )}
            {!provider.cloud && !provider.mock && ' · 在這台電腦上辨識，錄音不會離開這台電腦'}
            {!info?.gpu && providers.some((p) => p.id === 'openai') && ' · 這台電腦沒有 NVIDIA 顯示卡，只能使用 OpenAI'}
          </div>
        )}
        <div className="translate-row">
          <label className="check">
            <input type="checkbox" checked={wantTranslate} disabled={r.active || !canTranslate}
              onChange={(e) => toggleTranslate(e.target.checked)} />
            中英即時翻譯
          </label>
          <span className="muted small">
            {!canTranslate && provider
              ? `無法使用：${info?.translation?.reason ?? '翻譯服務沒有設定'}`
              : provider?.mock
                ? '模擬模式會產生「【模擬翻譯】」，不會呼叫翻譯服務'
                : <>每一句確認後，中文翻成英文、英文翻成繁體中文。<b>辨識出的文字會傳到 OpenAI 翻譯</b>
                  （{info?.translation?.model}）{provider && !provider.cloud ? '，錄音本身不會離開這台電腦' : ''}</>}
          </span>
        </div>
        <div className="translate-row">
          <label className="check">
            <input type="checkbox" checked={wantAudio} disabled={r.active || !canRecord}
              onChange={(e) => toggleAudio(e.target.checked)} />
            保存錄音（MP3）
          </label>
          <span className="muted small">
            {!canRecord
              ? `無法使用：${info?.recording?.reason ?? '讀取中…'}`
              : `和逐字稿存在同一個資料夾，之後可以邊聽邊看、點時間跳到那一段。一小時約 ${info?.recording?.mb_per_hour ?? 28} MB`}
          </span>
        </div>
        {providers.filter((p) => !p.available && p.reason).map((p) => (
          <div key={p.id} className="alert warn">{p.label}：{p.reason}</div>
        ))}
        <div className="buttons">
          {!r.active && (
            <button className="primary big" disabled={!provider?.available}
              onClick={() => provider && r.start(title, language, provider.id, wantTranslate, wantAudio)}>● 開始錄音</button>
          )}
          {r.phase === 'recording' && <button className="big" onClick={r.pause}>⏸ 暫停</button>}
          {r.phase === 'paused' && <button className="big" onClick={r.resume}>▶ 繼續</button>}
          {(r.phase === 'recording' || r.phase === 'paused') && (
            <button className="danger big" onClick={() => r.stop()}>■ 停止並儲存</button>
          )}
          {(r.phase === 'starting' || r.phase === 'stopping') && <button className="big" disabled>{PHASE_TEXT[r.phase]}</button>}
        </div>
        <div className="status-row">
          <span className={`chip phase-${r.phase}`}>{PHASE_TEXT[r.phase]}</span>
          <span className={`chip ${r.mic === 'denied' ? 'bad' : ''}`}>麥克風：{MIC_TEXT[r.mic]}</span>
          <span className={`chip ${r.phase === 'disconnected' ? 'bad' : ''}`}>連線：{CONN_TEXT[r.conn]}</span>
          <span className="chip time">⏱ {fmtTime(r.elapsed)}</span>
          <LevelMeter level={r.phase === 'paused' ? 0 : r.level} />
        </div>
        {(r.latency.firstPartial != null || r.latency.lastFinal != null) && (
          <div className="muted small">
            延遲實測：首次 partial {r.latency.firstPartial?.toFixed(1) ?? '–'} 秒
            　最近一次 final {r.latency.lastFinal?.toFixed(1) ?? '–'} 秒（從說話停止算起）
          </div>
        )}
        {r.error && <div className="alert error">{r.error}</div>}
        {r.warning && <div className="alert warn">{r.warning}</div>}
        {r.phase === 'done' && r.sessionId && (
          <div className="alert ok">
            已儲存 {finals.length} 段文字。<a href={`#/history/${r.sessionId}`}>查看這份逐字稿</a>
            {finals.length > 0 && <>　·　<a href={`#/notes/${r.sessionId}`}>📋 會議整理</a></>}
          </div>
        )}
        {r.phase === 'disconnected' && r.sessionId && (
          <div className="muted small"><a href={`#/history/${r.sessionId}`}>查看已保存的部分</a></div>
        )}
      </section>

      <section className="card grow">
        <div className="card-head">
          <h2>即時逐字稿</h2>
          <label className="check"><input type="checkbox" checked={autoScroll} onChange={(e) => setAutoScroll(e.target.checked)} /> 自動捲動</label>
          <CopyButton text={transcriptText(finals)} />
        </div>
        <TranscriptView segments={r.segments} autoScroll={autoScroll} awaitTranslation={r.translating && r.active}
          empty={r.active ? '開始說話後，文字會出現在這裡（灰色是辨識中，黑色是已確認）' : '按「開始錄音」開始'} />
      </section>
    </div>
  );
}
