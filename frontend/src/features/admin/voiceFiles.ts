/** Pure helpers of Super admin → Voice alerts (AlertVoiceScreen.tsx): file checks before an upload, labels. */
import { t } from '@/i18n';

export const SPEEDS = [0.8, 0.9, 1, 1.1, 1.2];

export interface PickedFile { uri: string; name: string; size: number | null; file?: File | null }

/** "hi_IN-pratham-medium.onnx" → "hi_IN-pratham-medium" (a starting name for the voice). */
export function voiceNameFromFile(name: string): string {
  return name.replace(/\.onnx(\.json)?$/i, '').replace(/\.json$/i, '').trim().slice(0, 80);
}

/** Why these two files can't be uploaded (already localised), or null when they look right. */
export function checkVoiceFiles(model: PickedFile | null, config: PickedFile | null, maxMb: number): string | null {
  if (!model || !config) return t('admin.AlertVoiceScreen.pick_both');
  if (!/\.onnx$/i.test(model.name)) return t('admin.AlertVoiceScreen.model_must_be_onnx');
  if (!/\.json$/i.test(config.name)) return t('admin.AlertVoiceScreen.config_must_be_json');
  if (model.size != null && model.size > maxMb * 1024 * 1024) return t('admin.AlertVoiceScreen.model_too_big', { max: maxMb });
  return null;
}

export function sizeText(bytes: number): string {
  return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}
