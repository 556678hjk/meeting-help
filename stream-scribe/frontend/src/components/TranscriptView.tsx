import { useEffect, useRef } from 'react';
import { fmtTime } from '../services/api';

interface Seg {
  segment_id: string;
  text: string;
  start_time: number | null;
  language: string | null;
  is_final: boolean;
  translation?: string | null;
  translationFailed?: boolean;
}

/** 跟後端一樣：只有數字或符號的句子不翻譯 */
const translatable = (text: string) => /[\u3400-\u9fffA-Za-z]/.test(text);

const htmlLang = (lang: string | null | undefined) => (lang?.startsWith('en') ? 'en' : 'zh-Hant');

/**
 * 逐字稿：每段一列。有譯文時顯示在原文下方。
 * awaitTranslation：這場有開翻譯，已確認但還沒有譯文的段落顯示「翻譯中…」。
 * onSeek：有錄音時，點時間跳到那一段。
 */
export function TranscriptView({ segments, autoScroll, empty, showTranslation = true, awaitTranslation = false, onSeek }: {
  segments: Seg[]; autoScroll: boolean; empty: string; showTranslation?: boolean; awaitTranslation?: boolean;
  onSeek?: (sec: number) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (autoScroll && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [segments, autoScroll]);

  return (
    <div className="transcript" ref={box}>
      {segments.length === 0 && <p className="muted center">{empty}</p>}
      {segments.map((s) => (
        <div key={s.segment_id} className={`seg${s.is_final ? '' : ' partial'}`}>
          {onSeek && s.start_time != null
            ? <button className="ts seek" title="從這裡播放" onClick={() => onSeek(s.start_time!)}>{fmtTime(s.start_time)}</button>
            : <span className="ts">{fmtTime(s.start_time)}</span>}
          <div className="body">
            <span className="text" lang={htmlLang(s.language)}>{s.text}</span>
            {showTranslation && s.translation && (
              <span className="tr" lang={s.language?.startsWith('en') ? 'zh-Hant' : 'en'}>{s.translation}</span>
            )}
            {showTranslation && s.translationFailed && <span className="tr failed">（這句翻譯失敗）</span>}
            {showTranslation && awaitTranslation && s.is_final && !s.translation && !s.translationFailed
              && translatable(s.text) && <span className="tr pending">翻譯中…</span>}
          </div>
        </div>
      ))}
    </div>
  );
}
