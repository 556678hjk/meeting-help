import { useCallback, useEffect, useRef, useState } from 'react';
import { api, wsUrl } from '../services/api';
import { AudioCapture, MicPermissionError, openMicrophone } from '../services/audio';
import type { Language, ProviderId, ServerEvent, TranscriptEvent } from '../services/types';

export type Phase = 'idle' | 'starting' | 'recording' | 'paused' | 'stopping' | 'done' | 'disconnected' | 'error';
export type MicState = 'unknown' | 'granted' | 'denied';
export type ConnState = 'none' | 'connecting' | 'connected' | 'closed';

export interface LiveSegment {
  segment_id: string;
  text: string;
  start_time: number | null;
  end_time: number | null;
  language: string | null;
  is_final: boolean;
  translation?: string | null;
  translationFailed?: boolean;
}

export interface Latency {
  firstPartial: number | null; // 開始說話 → 第一個 partial（秒）
  lastFinal: number | null;    // 停止說話 → final（秒）
}

const SPEECH_LEVEL = 0.02; // 音量（RMS）超過這個值視為正在說話，只用來量延遲

/** 合併一個 partial / final 事件：partial 覆寫同一段；final 確認後不再改，也不會重複加入。 */
export function applyEvent(prev: LiveSegment[], ev: TranscriptEvent): LiveSegment[] {
  const i = prev.findIndex((s) => s.segment_id === ev.segment_id);
  if (i >= 0 && prev[i].is_final) return prev;
  if (ev.type === 'final' && !ev.text.trim()) return i >= 0 ? prev.filter((_, j) => j !== i) : prev;
  const seg: LiveSegment = {
    segment_id: ev.segment_id, text: ev.text, start_time: ev.start_time, end_time: ev.end_time,
    language: ev.language, is_final: ev.type === 'final',
  };
  if (i < 0) return [...prev, seg];
  const next = prev.slice();
  next[i] = seg;
  return next;
}

/** 收到譯文：放到對應的段落（找不到就忽略，例如空白的 final 已被移除）。 */
export function applyTranslation(prev: LiveSegment[], segmentId: string, text: string | null): LiveSegment[] {
  const i = prev.findIndex((s) => s.segment_id === segmentId);
  if (i < 0) return prev;
  const next = prev.slice();
  next[i] = text === null ? { ...prev[i], translationFailed: true } : { ...prev[i], translation: text };
  return next;
}

export function useRecorder() {
  const [phase, setPhase] = useState<Phase>('idle');
  const [mic, setMic] = useState<MicState>('unknown');
  const [conn, setConn] = useState<ConnState>('none');
  const [segments, setSegments] = useState<LiveSegment[]>([]);
  const [elapsed, setElapsed] = useState(0);
  const [level, setLevel] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [warning, setWarning] = useState<string | null>(null);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [mock, setMock] = useState(false);
  const [translating, setTranslating] = useState(false);
  const [latency, setLatency] = useState<Latency>({ firstPartial: null, lastFinal: null });

  const wsRef = useRef<WebSocket | null>(null);
  const capRef = useRef<AudioCapture | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const pausedRef = useRef(false);
  const completedRef = useRef(false);
  const completeWaiter = useRef<(() => void) | null>(null);
  const timerRef = useRef<number | null>(null);
  const startedAt = useRef(0);
  const speech = useRef({ talking: false, startedAt: 0, endedAt: 0, gotFirstPartial: false });

  const stopTimer = () => {
    if (timerRef.current) clearInterval(timerRef.current);
    timerRef.current = null;
  };

  const releaseAudio = useCallback(async () => {
    const cap = capRef.current;
    capRef.current = null;
    if (cap) await cap.stop();
    else streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    setLevel(0);
  }, []);

  const trackLevel = (rms: number) => {
    setLevel(rms);
    const s = speech.current;
    const now = performance.now();
    if (rms >= SPEECH_LEVEL) {
      if (!s.talking) { s.talking = true; s.startedAt = now; }
      s.endedAt = now;
    } else if (s.talking && now - s.endedAt > 300) {
      s.talking = false;
    }
  };

  const onEvent = useCallback((ev: ServerEvent, stream: MediaStream, ws: WebSocket) => {
    switch (ev.type) {
      case 'ready': {
        setMock(ev.mock);
        const cap = new AudioCapture(stream, {
          targetRate: ev.sample_rate,
          chunkMs: ev.chunk_ms,
          onChunk: (pcm) => {
            if (!pausedRef.current && ws.readyState === WebSocket.OPEN) ws.send(pcm);
          },
          onLevel: trackLevel,
        });
        capRef.current = cap;
        cap.start().then(() => {
          startedAt.current = Date.now();
          timerRef.current = window.setInterval(() => setElapsed((Date.now() - startedAt.current) / 1000), 250);
          setPhase('recording');
        }).catch((e) => {
          setError(`無法開始擷取音訊：${(e as Error).message}`);
          setPhase('error');
          ws.close();
        });
        break;
      }
      case 'partial':
      case 'final': {
        const s = speech.current;
        if (ev.type === 'partial' && !s.gotFirstPartial && s.startedAt) {
          s.gotFirstPartial = true;
          setLatency((l) => ({ ...l, firstPartial: (performance.now() - s.startedAt) / 1000 }));
        }
        if (ev.type === 'final' && s.endedAt && !s.talking) {
          setLatency((l) => ({ ...l, lastFinal: (performance.now() - s.endedAt) / 1000 }));
        }
        setSegments((prev) => applyEvent(prev, ev));
        break;
      }
      case 'translation':
        setSegments((prev) => applyTranslation(prev, ev.segment_id, ev.text));
        break;
      case 'status':
        if (ev.status === 'paused' || ev.status === 'recording') setPhase(ev.status);
        break;
      case 'error':
        if (ev.code === 'translate_warning') {
          setWarning(ev.message); // 翻譯失敗：逐字稿照常
          if (ev.segment_id) setSegments((prev) => applyTranslation(prev, ev.segment_id!, null));
          break;
        }
        if (ev.code === 'audio_warning') {
          setWarning(ev.message); // 錄音檔有問題：逐字稿照常
          break;
        }
        if (ev.code === 'asr_warning') {
          setWarning(ev.message); // 不中斷錄音的警告（例如某一段辨識失敗、自動重新連線）
          break;
        }
        setError(ev.message);
        if (ev.code === 'asr_error' || ev.code === 'server_error' || ev.code === 'invalid_state') setPhase('error');
        break;
      case 'completed':
        completedRef.current = true;
        if (!ev.complete) setWarning('等待最後結果逾時：最後一段文字可能不完整');
        setPhase('done');
        completeWaiter.current?.();
        break;
    }
  }, []);

  const start = useCallback(async (title: string, language: Language, providerId: ProviderId, translate: boolean,
    recordAudio = false) => {
    setError(null);
    setWarning(null);
    setSegments([]);
    setElapsed(0);
    setLatency({ firstPartial: null, lastFinal: null });
    setSessionId(null);
    setTranslating(translate);
    pausedRef.current = false;
    completedRef.current = false;
    speech.current = { talking: false, startedAt: 0, endedAt: 0, gotFirstPartial: false };
    setPhase('starting');
    try {
      const info = await api.info();
      const provider = info.providers.find((p) => p.id === providerId);
      if (!provider) throw new Error('這台電腦不能使用選擇的辨識服務');
      if (!provider.available) throw new Error(provider.reason ?? `${provider.label} 目前不能使用`);
      setMock(provider.mock);
      const stream = await openMicrophone();
      setMic('granted');
      streamRef.current = stream;
      const session = await api.createSession(title, language, providerId, translate, recordAudio);
      setSessionId(session.session_id);
      setConn('connecting');
      const ws = new WebSocket(wsUrl(session.session_id));
      ws.binaryType = 'arraybuffer';
      wsRef.current = ws;
      ws.onopen = () => {
        setConn('connected');
        // 依服務需要的取樣率送（OpenAI 24 kHz、本機 Whisper 16 kHz），不寫死
        ws.send(JSON.stringify({ type: 'start', sample_rate: provider.sample_rate, encoding: 'pcm16', channels: 1 }));
      };
      ws.onmessage = (m) => {
        try { onEvent(JSON.parse(m.data as string) as ServerEvent, stream, ws); } catch { /* 忽略無法解析的訊息 */ }
      };
      ws.onclose = () => {
        setConn('closed');
        stopTimer();
        void releaseAudio();
        if (!completedRef.current) {
          // 不自動重連，也不假裝成功：明確告訴使用者
          setPhase((p) => (p === 'error' ? p : 'disconnected'));
          setError((e) => e ?? '與伺服器的連線中斷。已確認（黑色）的文字已經存檔；這場錄音無法繼續，請重新開始。');
        }
        completeWaiter.current?.();
      };
    } catch (e) {
      if (e instanceof MicPermissionError) setMic('denied');
      setError((e as Error).message);
      setPhase('error');
      await releaseAudio();
    }
  }, [onEvent, releaseAudio]);

  const send = (msg: object) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg));
  };

  const pause = useCallback(() => {
    pausedRef.current = true; // 先停止送音訊，再通知伺服器
    send({ type: 'pause' });
  }, []);

  const resume = useCallback(() => {
    send({ type: 'resume' });
    pausedRef.current = false;
  }, []);

  const stop = useCallback(async (timeoutSec = 15) => {
    const ws = wsRef.current;
    if (!ws) return;
    setPhase('stopping');
    // 錄音中：把最後不足一包的音訊送出去；暫停中：剩下的是暫停期間的音訊，不送
    if (!pausedRef.current) await capRef.current?.flush();
    pausedRef.current = true;
    send({ type: 'stop' });
    stopTimer();
    await releaseAudio();
    if (!completedRef.current && ws.readyState === WebSocket.OPEN) {
      await new Promise<void>((resolve) => {
        const t = setTimeout(resolve, timeoutSec * 1000);
        completeWaiter.current = () => { clearTimeout(t); resolve(); };
      });
      completeWaiter.current = null;
    }
    if (!completedRef.current) {
      setWarning('沒有收到伺服器的完成通知：最後一段文字可能沒有存到');
      ws.close();
    }
  }, [releaseAudio]);

  // 離開頁面時釋放麥克風和連線
  useEffect(() => () => {
    stopTimer();
    wsRef.current?.close();
    void releaseAudio();
  }, [releaseAudio]);

  const active = phase === 'starting' || phase === 'recording' || phase === 'paused' || phase === 'stopping';
  useEffect(() => {
    if (!active) return;
    const h = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = ''; };
    window.addEventListener('beforeunload', h);
    return () => window.removeEventListener('beforeunload', h);
  }, [active]);

  return { phase, active, mic, conn, segments, elapsed, level, error, warning, sessionId, mock, latency, translating,
    start, pause, resume, stop };
}
