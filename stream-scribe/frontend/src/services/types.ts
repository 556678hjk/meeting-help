export type Language = 'auto' | 'zh' | 'en';
export type SessionStatus = 'recording' | 'paused' | 'completed' | 'interrupted' | 'error';

export interface Segment {
  segment_id: string;
  start_time: number | null;
  end_time: number | null;
  speaker_id: string | null;
  language: string | null;
  text: string;
  is_final: boolean;
  translation?: string | null;
  translation_language?: string | null;
}

export interface Session {
  schema_version: number;
  session_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  status: SessionStatus;
  language: Language;
  asr_provider: string;
  translate?: boolean;
  duration_seconds: number | null;
  segments: Segment[];
  complete: boolean | null;
  error: string | null;
}

export interface SessionSummary {
  session_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  status: SessionStatus;
  language: Language;
  asr_provider: string;
  duration_seconds: number | null;
  segment_count: number;
  preview: string;
}

export type ProviderId = 'openai' | 'local' | 'mock';

export interface ProviderInfo {
  id: ProviderId;
  label: string;
  detail: string;
  mock: boolean;
  cloud: boolean;
  sample_rate: number;
  price_per_min: number | null;
  available: boolean;
  reason: string | null;
}

export interface TranslationInfo {
  available: boolean;
  model: string;
  cloud: boolean;
  reason: string | null;
}

export interface ServerInfo {
  providers: ProviderInfo[];
  translation: TranslationInfo;
  default_provider: ProviderId | null;
  gpu: string | null;
  openai_key_source: string | null;
  chunk_ms: number;
  final_timeout: number;
}

export const PROVIDER_SHORT: Record<string, string> = { openai: 'OpenAI', local: '本機 Whisper', mock: '模擬' };

interface EventBase { session_id: string }
export interface TranscriptEvent extends EventBase {
  type: 'partial' | 'final';
  segment_id: string;
  text: string;
  start_time: number | null;
  end_time: number | null;
  language: string | null;
}
export type ServerEvent =
  | (EventBase & { type: 'ready'; provider: string; mock: boolean; sample_rate: number; chunk_ms: number })
  | TranscriptEvent
  | (EventBase & { type: 'translation'; segment_id: string; text: string; language: string })
  | (EventBase & { type: 'status'; status: SessionStatus })
  | (EventBase & { type: 'error'; code: string; message: string; segment_id?: string })
  | (EventBase & { type: 'completed'; complete: boolean; duration_seconds: number; segment_count: number });

export const STATUS_TEXT: Record<SessionStatus, string> = {
  recording: '錄音中',
  paused: '已暫停',
  completed: '已完成',
  interrupted: '中斷',
  error: '錯誤',
};
