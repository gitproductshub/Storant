/**
 * Super admin console → Voice alerts: `/api/v1/platform/voices/*` (backend/app/api/platform_voice.py).
 * Every platform login may list and preview; uploads, edits, going live, roll back and delete need `super_admin`.
 */
import { api, request } from './client';

export interface PlatformVoice {
  id: string;
  name: string;
  language: string | null;
  sample_rate: number | null;
  num_speakers: number;
  speaker_id: number | null;
  speed: number;
  size_bytes: number;
  uploaded_by: string | null;
  created_at: string | null;
  last_live_at: string | null;
  version: string;
  live: boolean;
}

export interface VoiceOverview {
  live: {
    /** null = every device speaks with its own built-in voice */
    voice_id: string | null;
    changed_at: string | null;
    changed_by: string | null;
    can_roll_back: boolean;
    previous_voice_id: string | null;
    previous_name: string | null;
  };
  voices: PlatformVoice[];
  tts: { configured: boolean; reachable: boolean };
  limits: { max_model_mb: number; max_voices: number };
}

const P = '/platform/voices';

export const platformVoiceApi = {
  list: () => api.get<VoiceOverview>(P),
  /** Multipart: name, model (.onnx), config (.onnx.json). Large files: long time limit. */
  upload: (form: FormData) => request<VoiceOverview>('POST', P, { form, timeoutMs: 10 * 60_000 }),
  update: (id: string, body: { name?: string; speed?: number; speaker_id?: number; clear_speaker?: boolean }) => api.put<VoiceOverview>(`${P}/${id}`, body),
  preview: (id: string, text?: string) => request<Blob>('POST', `${P}/${id}/preview`, { body: { text: text ?? null }, blob: true, timeoutMs: 60_000 }),
  makeLive: (voiceId: string | null) => api.post<VoiceOverview>(`${P}/live`, { voice_id: voiceId }),
  rollback: () => api.post<VoiceOverview>(`${P}/rollback`),
  remove: (id: string) => api.delete<VoiceOverview>(`${P}/${id}`),
};
