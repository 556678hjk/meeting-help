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

/** 用量：transcribe（辨識）、translate（翻譯）各自累計，例如 { seconds, requests } 或 { input_tokens, output_tokens, requests } */
export type Usage = Record<string, Record<string, number>>;

export interface Todo { text: string; owner: string; done: boolean }

/** 會議整理（AI 產生，可以修改） */
export interface MeetingNotes {
  purpose: string;
  key_points: string[];
  conclusions: string[];
  todos: Todo[];
  model: string;
  created_at: string;
  segment_count: number;
  elapsed_seconds: number | null;
  edited_at: string | null;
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
  record_audio?: boolean;
  audio_file?: string | null;
  usage?: Usage;
  notes?: MeetingNotes | null;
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
  has_audio?: boolean;
  has_notes?: boolean;
  translate?: boolean;
  usage?: Usage;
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

export interface RecordingInfo {
  available: boolean;
  format: string;
  mb_per_hour: number;
  reason: string | null;
}

export interface KeyInfo {
  configured: boolean;
  masked: string | null;
  source: string | null;
  shared_file: string;
  verified?: boolean;
}

export interface ServerInfo {
  providers: ProviderInfo[];
  translation: TranslationInfo;
  recording?: RecordingInfo;
  openai_key: KeyInfo;
  notes: { available: boolean; model: string };
  default_provider: ProviderId | null;
  gpu: string | null;
  openai_key_source: string | null;
  chunk_ms: number;
  final_timeout: number;
  data_dir: string;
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
