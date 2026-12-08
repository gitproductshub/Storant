/**
 * Voice alerts: which voice speaks the Hindi kitchen / floor alerts (set once by the super admin for every restaurant)
 * and the audio of one line. Shapes mirror `backend/app/api/voice.py`.
 */
import { request } from './client';

export interface AlertVoiceInfo {
  id: string;
  name: string;
  /** Changes when the voice, its speed or its speaker changes: audio cached for another version is not used. */
  version: string;
  language: string | null;
}

/** `server` = play the platform voice's audio; `device` = each device's own built-in voice (as before). */
export interface AlertVoiceConfig {
  engine: 'server' | 'device';
  voice: AlertVoiceInfo | null;
}

export const voiceApi = {
  config: () => request<AlertVoiceConfig>('GET', '/voice', { timeoutMs: 10_000 }),
  /** WAV audio of a line in the live voice (409 VOICE_DEVICE when none is live, 503 when the voice service is down). */
  speak: (text: string) => request<Blob>('POST', '/voice/speak', { body: { text }, blob: true, timeoutMs: 15_000 }),
};
