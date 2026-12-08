/**
 * Which voice speaks the voice alerts, as set by the super admin for every restaurant (GET /voice). Read when the app
 * starts and every few minutes ((app)/_layout.tsx), and kept on the device so an offline start still knows it. lib/voice.ts
 * plays the platform voice while one is live and falls back to the device's own voice whenever it can't.
 */
import { create } from 'zustand';
import { persist } from 'zustand/middleware';
import { persistStorage } from '@/lib/storage';
import { voiceApi, type AlertVoiceConfig } from '@/api/voice';

/** How often open apps look for a new voice. */
export const ALERT_VOICE_REFRESH_MS = 10 * 60_000;

interface AlertVoiceState {
  config: AlertVoiceConfig | null;
  /** Epoch ms of the last successful read; 0 = never. */
  checkedAt: number;
  /** Read the current voice; on failure (offline) the last one read stays. */
  refresh: () => Promise<void>;
}

export const useAlertVoice = create<AlertVoiceState>()(
  persist(
    (set) => ({
      config: null,
      checkedAt: 0,
      refresh: async () => {
        try {
          const config = await voiceApi.config();
          set({ config: { engine: config.engine === 'server' && config.voice ? 'server' : 'device', voice: config.voice ?? null }, checkedAt: Date.now() });
        } catch {
          /* offline / server down: keep the last voice; lib/voice.ts falls back per line anyway */
        }
      },
    }),
    {
      name: 'tallyko.alertVoice',
      storage: persistStorage,
      version: 1,
      partialize: (s) => ({ config: s.config, checkedAt: s.checkedAt }),
    },
  ),
);

/** The live platform voice's version, or null when devices use their own voice. */
export function serverVoiceVersion(config: AlertVoiceConfig | null | undefined): string | null {
  return config?.engine === 'server' && config.voice ? config.voice.version : null;
}
