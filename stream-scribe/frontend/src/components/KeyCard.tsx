import { useState } from 'react';
import { api } from '../services/api';
import type { KeyInfo } from '../services/types';

/**
 * OpenAI API 金鑰：和 audio-transcriber 共用（存在 audio-transcriber/.env）。
 * 完整金鑰只會從瀏覽器送到這台電腦的後端，不會再傳回瀏覽器（只顯示 sk-…abcd）。
 */
export function KeyCard({ keyInfo, onChange }: { keyInfo: KeyInfo | null; onChange: () => void }) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const showForm = !keyInfo?.configured || editing;

  const save = async () => {
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      const r = await api.saveKey(value.trim());
      setValue('');
      setEditing(false);
      setNote(r.verified === false ? '已儲存，但現在連不上 OpenAI，沒辦法確認金鑰能不能用' : '✓ 已儲存，金鑰可以使用');
      onChange();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const clear = async () => {
    if (!confirm('確定要清除 OpenAI API 金鑰嗎？audio-transcriber 也會一起清除（兩邊共用）。')) return;
    setBusy(true);
    try {
      await api.clearKey();
      setNote(null);
      onChange();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="card key-card">
      <div className="card-head"><h2>OpenAI API 金鑰</h2><span className="chip">和 audio-transcriber 共用</span></div>
      <p className="muted small">
        即時辨識、中英翻譯、會議整理都用這把金鑰，使用量由你的 OpenAI 帳戶付費。
        金鑰存在這台電腦的 <code>{keyInfo?.shared_file ?? 'audio-transcriber/.env'}</code>，只有後端會讀取，在這裡改了 audio-transcriber 也會一起換。
      </p>
      {keyInfo?.configured && !editing && (
        <div className="key-row">
          <span className="key-ok">✓ 已設定 <code>{keyInfo.masked}</code></span>
          <span className="muted small">來源：{keyInfo.source}</span>
          <button onClick={() => { setEditing(true); setNote(null); }} disabled={busy}>更換</button>
          <button className="danger-text" onClick={clear} disabled={busy}>清除</button>
        </div>
      )}
      {showForm && (
        <>
          <small className="muted">
            到 <a href="https://platform.openai.com/api-keys" target="_blank" rel="noopener noreferrer">platform.openai.com/api-keys</a> 建立金鑰（<code>sk-</code> 開頭），貼到下面：
          </small>
          <form className="key-row" onSubmit={(e) => { e.preventDefault(); void save(); }}>
            <input type="password" value={value} onChange={(e) => setValue(e.target.value)}
              placeholder="sk-xxxxxxxx" autoComplete="off" spellCheck={false} />
            <button type="submit" className="primary" disabled={busy || !value.trim()}>{busy ? '確認中…' : '儲存'}</button>
            {editing && <button type="button" onClick={() => { setEditing(false); setValue(''); setError(null); }}>取消</button>}
          </form>
        </>
      )}
      {error && <div className="alert error">{error}</div>}
      {note && <div className={`alert ${note.startsWith('✓') ? 'ok' : 'warn'}`}>{note}</div>}
    </section>
  );
}
