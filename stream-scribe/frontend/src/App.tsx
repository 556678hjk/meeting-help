import { useEffect, useState } from 'react';
import { HistoryPage } from './pages/HistoryPage';
import { NotesPage } from './pages/NotesPage';
import { RecorderPage } from './pages/RecorderPage';
import { SessionPage } from './pages/SessionPage';
import { api } from './services/api';
import type { ServerInfo } from './services/types';

// 用 hash 路由（#/、#/notes、#/notes/<id>、#/history、#/history/<id>），不需要額外套件，後端也不用處理前端路徑
function useHash(): string {
  const [hash, setHash] = useState(location.hash);
  useEffect(() => {
    const h = () => setHash(location.hash);
    window.addEventListener('hashchange', h);
    return () => window.removeEventListener('hashchange', h);
  }, []);
  return hash;
}

export function App() {
  const hash = useHash();
  const [info, setInfo] = useState<ServerInfo | null>(null);
  const [offline, setOffline] = useState(false);
  const reloadInfo = () => api.info().then((i) => { setInfo(i); setOffline(false); }).catch(() => setOffline(true));
  useEffect(() => { void reloadInfo(); }, []);

  const m = hash.match(/^#\/history\/([0-9a-f-]{36})$/);
  const n = hash.match(/^#\/notes(?:\/([0-9a-f-]{36}))?$/);
  const page = m ? 'session' : n ? 'notes' : hash.startsWith('#/history') ? 'history' : 'record';

  return (
    <>
      <header>
        <h1>StreamScribe</h1>
        <nav>
          <a href="#/" className={page === 'record' ? 'on' : ''}>錄音</a>
          <a href="#/notes" className={page === 'notes' ? 'on' : ''}>會議整理</a>
          <a href="#/history" className={page === 'history' || page === 'session' ? 'on' : ''}>歷史紀錄</a>
        </nav>
        {info && <span className="chip">{info.gpu ? `NVIDIA：${info.gpu}` : '沒有 NVIDIA 顯示卡'}</span>}
      </header>
      {offline && <div className="banner error">無法連線到後端（{location.host}）。請確認後端已經啟動。</div>}
      {/* 錄音頁一直保留在畫面背後：切到歷史紀錄看時，錄音不會中斷 */}
      <div hidden={page !== 'record'}><RecorderPage info={info} /></div>
      {page === 'notes' && <NotesPage id={n?.[1] ?? null} info={info} reloadInfo={reloadInfo} />}
      {page === 'history' && <HistoryPage info={info} />}
      {page === 'session' && m && <SessionPage id={m[1]} info={info} />}
    </>
  );
}
