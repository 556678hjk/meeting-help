import { useEffect, useRef, useState } from 'react';
import { CopyButton } from '../components/CopyButton';
import { KeyCard } from '../components/KeyCard';
import { api, fmtDate, fmtTime, notesMarkdown } from '../services/api';
import type { MeetingNotes, ServerInfo, Session, SessionSummary, Todo } from '../services/types';

/**
 * 會議整理：選一場逐字稿 → AI 整理出會議目的、重點、結論、待辦事項。
 * 整理結果可以直接修改、勾選待辦事項，會自動儲存。
 */
export function NotesPage({ id, info, reloadInfo }: { id: string | null; info: ServerInfo | null; reloadInfo: () => void }) {
  const [list, setList] = useState<SessionSummary[] | null>(null);
  const [s, setS] = useState<Session | null>(null);
  const [models, setModels] = useState<string[]>([]);
  const [model, setModel] = useState('');
  const [running, setRunning] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const keyOk = !!info?.openai_key?.configured;

  // 可以整理的：有文字、不是正在錄音的
  useEffect(() => {
    api.listSessions().then((all) => setList(all.filter((x) => x.segment_count > 0))).catch((e) => setError((e as Error).message));
  }, []);
  // 沒指定哪一場：選最新的
  useEffect(() => {
    if (!id && list?.length) location.replace(`#/notes/${list[0].session_id}`);
  }, [id, list]);
  useEffect(() => {
    setS(null);
    setError(null);
    if (id) api.getSession(id).then(setS).catch((e) => setError((e as Error).message));
  }, [id]);
  useEffect(() => {
    if (!keyOk) return;
    setModel((m) => m || info?.notes.model || '');
    api.openaiModels().then(setModels).catch(() => setModels([]));
  }, [keyOk, info?.notes.model]);

  const mock = s?.asr_provider === 'mock';
  const live = s?.status === 'recording' || s?.status === 'paused';
  const chars = s ? s.segments.reduce((n, x) => n + x.text.length, 0) : 0;
  const canRun = !!s && !live && chars > 0 && (mock || keyOk) && !running;

  const run = async () => {
    if (!s) return;
    if (s.notes?.edited_at && !confirm('重新整理會蓋掉你修改過的內容（包括勾選的待辦事項），確定嗎？')) return;
    setRunning(true);
    setError(null);
    setElapsed(0);
    const t0 = Date.now();
    const timer = setInterval(() => setElapsed((Date.now() - t0) / 1000), 500);
    try {
      const updated = await api.makeNotes(s.session_id, mock ? undefined : model);
      setS(updated);
      setList((l) => l?.map((x) => (x.session_id === s.session_id ? { ...x, has_notes: true, usage: updated.usage } : x)) ?? l);
    } catch (e) {
      setError(`會議整理失敗：${(e as Error).message}`);
    } finally {
      clearInterval(timer);
      setRunning(false);
    }
  };

  return (
    <div className="page">
      <KeyCard keyInfo={info?.openai_key ?? null} onChange={reloadInfo} />

      <section className="card grow">
        <div className="card-head"><h2>會議整理</h2></div>
        {list && list.length === 0 && <p className="muted center">還沒有任何有文字的逐字稿，先到「錄音」錄一場</p>}
        {list && list.length > 0 && (
          <div className="fields">
            <label>逐字稿
              <select value={id ?? ''} onChange={(e) => { location.hash = `#/notes/${e.target.value}`; }} disabled={running}>
                {list.map((x) => (
                  <option key={x.session_id} value={x.session_id}>
                    {x.has_notes ? '✓ ' : ''}{x.title}（{fmtDate(x.created_at)} · {fmtTime(x.duration_seconds)}）
                  </option>
                ))}
              </select>
            </label>
            {!mock && keyOk && (
              <label className="model-field">模型
                <select value={model} onChange={(e) => setModel(e.target.value)} disabled={running}>
                  {!models.includes(model) && model && <option value={model}>{model}</option>}
                  {models.map((m) => <option key={m} value={m}>{m}</option>)}
                </select>
              </label>
            )}
          </div>
        )}

        {s && (
          <>
            <div className="buttons">
              <button className="primary" onClick={run} disabled={!canRun}>
                {running ? `整理中… ${Math.floor(elapsed)} 秒` : s.notes ? '🔄 重新整理' : '📋 產生會議整理'}
              </button>
              <a className="btn" href={`#/history/${s.session_id}`}>開啟逐字稿</a>
              <a className="btn" href={api.packageUrl(s.session_id)} download>⬇ 下載資料包</a>
            </div>
            <div className="muted small">
              {live && '這場還在錄音，停止後才能整理。'}
              {!live && mock && '這是模擬模式的逐字稿：會產生「【模擬】」開頭的整理，不會呼叫 OpenAI。'}
              {!live && !mock && !keyOk && '要先在上面設定 OpenAI API 金鑰才能整理。'}
              {!live && !mock && keyOk && <>會把這份逐字稿的<b>文字</b>（約 {chars.toLocaleString()} 字）傳到 OpenAI 整理，錄音不會傳出去。通常 10–60 秒。</>}
            </div>
            {s.notes && s.notes.segment_count < s.segments.filter((x) => x.text).length && (
              <div className="alert warn">整理之後逐字稿又多了幾段，可以按「重新整理」。</div>
            )}
          </>
        )}
        {error && <div className="alert error">{error}</div>}
        {s?.notes && (
          <NotesEditor key={`${s.session_id}-${s.notes.created_at}`} session={s}
            onSaved={(updated) => setS(updated)} />
        )}
        {s && !s.notes && !running && keyOk && !live && <p className="muted center">還沒有會議整理，按上面的「產生會議整理」</p>}
      </section>
    </div>
  );
}

// ------------------------------------------------------------ 可以修改的整理結果（自動儲存）
function NotesEditor({ session, onSaved }: { session: Session; onSaved: (s: Session) => void }) {
  const [n, setN] = useState<MeetingNotes>(session.notes!);
  const [state, setState] = useState<'saved' | 'dirty' | 'saving' | 'error'>('saved');
  const timer = useRef<number>();
  const latest = useRef(n);

  const save = async () => {
    timer.current = undefined;
    setState('saving');
    try {
      onSaved(await api.saveNotes(session.session_id, latest.current));
      setState('saved');
    } catch {
      setState('error');
    }
  };
  const update = (next: MeetingNotes, immediate = false) => {
    setN(next);
    latest.current = next;
    setState('dirty');
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(save, immediate ? 0 : 800);
  };
  // 離開頁面前把還沒存的存起來
  useEffect(() => () => {
    if (timer.current) {
      window.clearTimeout(timer.current);
      void api.saveNotes(session.session_id, latest.current).catch(() => {});
    }
  }, [session.session_id]);

  const STATE_TEXT = { saved: '已儲存', dirty: '尚未儲存…', saving: '儲存中…', error: '⚠ 儲存失敗，請再改一次' };
  const setList = (k: 'key_points' | 'conclusions', items: string[], immediate = false) => update({ ...n, [k]: items }, immediate);
  const setTodos = (todos: Todo[], immediate = false) => update({ ...n, todos }, immediate);

  return (
    <div className="notes">
      <div className="notes-head">
        <span className="muted small">
          由 {n.model === 'mock' ? '模擬模式' : n.model} 整理於 {fmtDate(n.created_at)}
          {n.elapsed_seconds != null && n.model !== 'mock' ? `（花了 ${n.elapsed_seconds} 秒）` : ''}
          · 直接點文字就可以修改 · <span className={state === 'error' ? 'danger-text' : ''}>{STATE_TEXT[state]}</span>
        </span>
        <CopyButton text={notesMarkdown(session.title, n)} label="複製（Markdown）" />
      </div>

      <h3>會議時間</h3>
      <div>{fmtDate(session.created_at)}，長度 {fmtTime(session.duration_seconds)}</div>

      <h3>會議目的</h3>
      <AutoTextarea value={n.purpose} placeholder="輸入會議目的…" onChange={(v) => update({ ...n, purpose: v })} />

      <h3>會議重點</h3>
      <EditList items={n.key_points} onChange={(v, i) => setList('key_points', v, i)} />

      <h3>會議結論</h3>
      <EditList items={n.conclusions} onChange={(v, i) => setList('conclusions', v, i)} />

      <h3>待辦事項</h3>
      <ul className="edit-list todo-list">
        {n.todos.map((t, i) => {
          const set = (patch: Partial<Todo>, immediate = false) =>
            setTodos(n.todos.map((x, j) => (j === i ? { ...x, ...patch } : x)), immediate);
          return (
            <li key={i} className={t.done ? 'done' : ''}>
              <input type="checkbox" checked={t.done} onChange={(e) => set({ done: e.target.checked }, true)} title="完成" />
              <AutoTextarea value={t.text} placeholder="輸入待辦事項…" onChange={(v) => set({ text: v })} />
              <input className="owner" value={t.owner} placeholder="負責人" onChange={(e) => set({ owner: e.target.value })} />
              <button className="item-del" title="刪除這一項" onClick={() => setTodos(n.todos.filter((_, j) => j !== i), true)}>✕</button>
            </li>
          );
        })}
      </ul>
      <button className="add" onClick={() => setTodos([...n.todos, { text: '', owner: '', done: false }])}>＋ 新增待辦事項</button>
    </div>
  );
}

function EditList({ items, onChange }: { items: string[]; onChange: (items: string[], immediate?: boolean) => void }) {
  return (
    <>
      {items.length === 0 && <div className="muted small">（無）</div>}
      <ul className="edit-list">
        {items.map((x, i) => (
          <li key={i}>
            <span className="bullet">•</span>
            <AutoTextarea value={x} placeholder="點這裡輸入…" onChange={(v) => onChange(items.map((y, j) => (j === i ? v : y)))} />
            <button className="item-del" title="刪除這一項" onClick={() => onChange(items.filter((_, j) => j !== i), true)}>✕</button>
          </li>
        ))}
      </ul>
      <button className="add" onClick={() => onChange([...items, ''])}>＋ 新增一項</button>
    </>
  );
}

/** 跟著內容長高的文字框 */
function AutoTextarea({ value, placeholder, onChange }: { value: string; placeholder: string; onChange: (v: string) => void }) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${el.scrollHeight}px`;
  }, [value]);
  return <textarea ref={ref} rows={1} value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value)} />;
}
