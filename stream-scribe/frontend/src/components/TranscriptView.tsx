import { useEffect, useRef } from 'react';
import { fmtTime } from '../services/api';

interface Seg {
  segment_id: string;
  text: string;
  start_time: number | null;
  language: string | null;
  is_final: boolean;
}

export function TranscriptView({ segments, autoScroll, empty }: { segments: Seg[]; autoScroll: boolean; empty: string }) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (autoScroll && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [segments, autoScroll]);

  return (
    <div className="transcript" ref={box}>
      {segments.length === 0 && <p className="muted center">{empty}</p>}
      {segments.map((s) => (
        <div key={s.segment_id} className={`seg${s.is_final ? '' : ' partial'}`}>
          <span className="ts">{fmtTime(s.start_time)}</span>
          <span className="text" lang={s.language?.startsWith('en') ? 'en' : 'zh-Hant'}>{s.text}</span>
        </div>
      ))}
    </div>
  );
}
