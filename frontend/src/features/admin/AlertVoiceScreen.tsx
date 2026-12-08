/**
 * Super admin → Voice alerts: the voice that speaks the Hindi kitchen / floor alerts in every restaurant.
 *
 * Upload a free Piper voice (model .onnx + config .onnx.json), listen to it, make it live: every restaurant's apps pick it up
 * on their next start or within 10 minutes, with nothing to do per business. Change it again any day; Roll back returns to
 * the previous choice; "Device voice" goes back to each device's own built-in voice (how it worked before).
 * What the alerts say and when they fire is not changed here (lib/voiceLines.ts). Backend: app/api/platform_voice.py.
 */
import React, { useState } from 'react';
import { Platform, View } from 'react-native';
import * as DocumentPicker from 'expo-document-picker';
import { errorMessage } from '@/api/client';
import { platformVoiceApi, type PlatformVoice, type VoiceOverview } from '@/api/platformVoice';
import { Badge, Button, Card, Divider, ErrorState, Input, Loading, Text, confirm, toast } from '@/components/ui';
import { useApi } from '@/hooks/useApi';
import { ago, formatDateTime } from '@/lib/format';
import { playAudio } from '@/lib/voice';
import { TEST_LINE } from '@/lib/voiceLines';
import { useLayout } from '@/theme/ThemeProvider';
import { Callout, ChoiceChips } from '@/features/settings/components';
import { AdminPage, ReadOnlyNote, useCanEdit, useOnline } from './shared';
import { t } from '@/i18n';
import { SPEEDS, checkVoiceFiles, sizeText, voiceNameFromFile, type PickedFile } from './voiceFiles';

async function pickFile(): Promise<PickedFile | null> {
  const r = await DocumentPicker.getDocumentAsync({ type: '*/*', copyToCacheDirectory: true, multiple: false });
  if (r.canceled || !r.assets?.length) return null;
  const a = r.assets[0]!;
  return { uri: a.uri, name: a.name || 'file', size: a.size ?? (a.file ? a.file.size : null), file: a.file };
}

async function appendFile(form: FormData, field: string, f: PickedFile, type: string): Promise<void> {
  if (Platform.OS === 'web') {
    const blob = f.file ?? (await (await fetch(f.uri)).blob());
    form.append(field, blob, f.name);
  } else {
    form.append(field, { uri: f.uri, name: f.name, type } as any);
  }
}

export default function AlertVoiceScreen() {
  const { width } = useLayout();
  const canEdit = useCanEdit();
  const online = useOnline();
  const overview = useApi(() => platformVoiceApi.list(), []);
  const [busy, setBusy] = useState<string | null>(null);
  const [previewText, setPreviewText] = useState(TEST_LINE);
  const data = overview.data;
  const twoCol = width >= 1180;

  /** Runs one change; the answer is the new overview. */
  const run = async (key: string, action: () => Promise<VoiceOverview>, done: string) => {
    setBusy(key);
    try {
      overview.setData(await action());
      toast.success(done);
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };

  const preview = async (voice: PlatformVoice) => {
    setBusy(`preview:${voice.id}`);
    try {
      const audio = await platformVoiceApi.preview(voice.id, previewText.trim() || undefined);
      await playAudio(audio);
    } catch (e) {
      toast.error(e instanceof Error && e.name === 'NotAllowedError' ? t('admin.AlertVoiceScreen.cannot_play') : errorMessage(e, t('admin.AlertVoiceScreen.cannot_play')));
    } finally {
      setBusy(null);
    }
  };

  const makeLive = async (voice: PlatformVoice | null) => {
    const ok = await confirm({
      title: voice ? t('admin.AlertVoiceScreen.make_live_title', { name: voice.name }) : t('admin.AlertVoiceScreen.device_voice_title'),
      message: voice ? t('admin.AlertVoiceScreen.make_live_message') : t('admin.AlertVoiceScreen.device_voice_message'),
      confirmLabel: voice ? t('admin.AlertVoiceScreen.make_live') : t('admin.AlertVoiceScreen.use_device_voice'),
    });
    if (!ok) return;
    await run(`live:${voice?.id ?? 'device'}`, () => platformVoiceApi.makeLive(voice?.id ?? null),
      voice ? t('admin.AlertVoiceScreen.now_live', { name: voice.name }) : t('admin.AlertVoiceScreen.device_voice_now'));
  };

  const rollback = async () => {
    if (!data) return;
    const to = data.live.previous_name ?? t('admin.AlertVoiceScreen.device_voice');
    const ok = await confirm({ title: t('admin.AlertVoiceScreen.rollback_title', { name: to }), message: t('admin.AlertVoiceScreen.make_live_message'),
      confirmLabel: t('admin.AlertVoiceScreen.roll_back') });
    if (!ok) return;
    await run('rollback', () => platformVoiceApi.rollback(), t('admin.AlertVoiceScreen.rolled_back', { name: to }));
  };

  const remove = async (voice: PlatformVoice) => {
    const ok = await confirm({ title: t('admin.AlertVoiceScreen.delete_title', { name: voice.name }), message: t('admin.AlertVoiceScreen.delete_message'),
      confirmLabel: t('admin.AlertVoiceScreen.delete'), danger: true });
    if (!ok) return;
    await run(`delete:${voice.id}`, () => platformVoiceApi.remove(voice.id), t('admin.AlertVoiceScreen.deleted', { name: voice.name }));
  };

  if (!data) {
    return (
      <AdminPage title={t('admin.AlertVoiceScreen.title')}>
        {overview.loading ? <Loading /> : null}
        {overview.error && !overview.loading ? <ErrorState message={overview.error} onRetry={overview.reload} /> : null}
      </AdminPage>
    );
  }

  const live = data.voices.find((v) => v.live) ?? null;
  const offline = !online;
  const liveCard = (
    <Card style={{ gap: 12 }}>
      <View style={{ flexDirection: 'row', gap: 10, alignItems: 'flex-start' }}>
        <View style={{ flex: 1, minWidth: 0 }}>
          <Text variant="h3" accessibilityRole="header">{t('admin.AlertVoiceScreen.live_voice')}</Text>
          <Text variant="small" tone="muted">{t('admin.AlertVoiceScreen.live_voice_desc')}</Text>
        </View>
        <Badge label={live ? live.name : t('admin.AlertVoiceScreen.device_voice')} tone={live ? 'success' : 'neutral'} icon={live ? 'mic' : 'phone-portrait-outline'} />
      </View>
      {data.live.changed_at ? (
        <Text variant="small" tone="subtle">
          {t('admin.AlertVoiceScreen.changed_by', { when: formatDateTime(data.live.changed_at), ago: ago(data.live.changed_at), by: data.live.changed_by ?? '—' })}
        </Text>
      ) : null}
      {canEdit ? (
        <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>
          {data.live.can_roll_back ? (
            <Button title={t('admin.AlertVoiceScreen.roll_back_to', { name: data.live.previous_name ?? t('admin.AlertVoiceScreen.device_voice') })} icon="arrow-undo-outline"
              variant="secondary" onPress={rollback} loading={busy === 'rollback'} disabled={offline || !!busy} />
          ) : null}
          {live ? (
            <Button title={t('admin.AlertVoiceScreen.use_device_voice')} icon="phone-portrait-outline" variant="outline" onPress={() => makeLive(null)}
              loading={busy === 'live:device'} disabled={offline || !!busy} />
          ) : null}
        </View>
      ) : null}
    </Card>
  );

  const serviceNote = !data.tts.configured ? (
    <Callout tone="warning" icon="warning-outline">{t('admin.AlertVoiceScreen.tts_not_configured')}</Callout>
  ) : !data.tts.reachable ? (
    <Callout tone="danger" icon="alert-circle-outline">{t('admin.AlertVoiceScreen.tts_down')}</Callout>
  ) : null;

  const list = (
    <Card style={{ gap: 12 }}>
      <Text variant="h3" accessibilityRole="header">{t('admin.AlertVoiceScreen.voices')}</Text>
      <Input label={t('admin.AlertVoiceScreen.preview_text')} value={previewText} onChangeText={setPreviewText} maxLength={300}
        hint={t('admin.AlertVoiceScreen.preview_text_hint')} />
      {data.voices.length === 0 ? <Text variant="small" tone="subtle">{t('admin.AlertVoiceScreen.no_voices')}</Text> : null}
      {data.voices.map((voice, i) => (
        <View key={voice.id} style={{ gap: 8 }}>
          {i ? <Divider /> : null}
          <VoiceRow voice={voice} canEdit={canEdit} busy={busy} offline={offline} onPreview={() => preview(voice)} onLive={() => makeLive(voice)}
            onDelete={() => remove(voice)}
            onSpeed={(speed) => run(`speed:${voice.id}`, () => platformVoiceApi.update(voice.id, { speed }), t('admin.AlertVoiceScreen.speed_saved'))} />
        </View>
      ))}
    </Card>
  );

  const upload = canEdit ? (
    <UploadCard maxMb={data.limits.max_model_mb} disabled={offline || !!busy || !data.tts.configured}
      onUploaded={(next) => overview.setData(next)} />
  ) : null;

  return (
    <AdminPage title={t('admin.AlertVoiceScreen.title')} subtitle={t('admin.AlertVoiceScreen.subtitle')}
      refreshing={overview.refreshing} onRefresh={overview.reload}>
      {!canEdit ? <ReadOnlyNote what={t('admin.AlertVoiceScreen.read_only_what')} /> : null}
      {serviceNote}
      {twoCol ? (
        <View style={{ flexDirection: 'row', gap: 20, alignItems: 'flex-start' }}>
          <View style={{ flex: 1.4, minWidth: 0, gap: 20 }}>{liveCard}{list}</View>
          <View style={{ flex: 1, minWidth: 0, gap: 20 }}>{upload}</View>
        </View>
      ) : (
        <View style={{ gap: 20 }}>{liveCard}{upload}{list}</View>
      )}
    </AdminPage>
  );
}

function VoiceRow({ voice, canEdit, busy, offline, onPreview, onLive, onDelete, onSpeed }: {
  voice: PlatformVoice; canEdit: boolean; busy: string | null; offline: boolean;
  onPreview: () => void; onLive: () => void; onDelete: () => void; onSpeed: (speed: number) => void;
}) {
  const facts = [voice.language, sizeText(voice.size_bytes), voice.sample_rate ? `${voice.sample_rate} Hz` : null].filter(Boolean).join(' · ');
  return (
    <View style={{ gap: 8 }}>
      <View style={{ flexDirection: 'row', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <Text variant="bodyStrong" style={{ flexShrink: 1 }}>{voice.name}</Text>
        {voice.live ? <Badge label={t('admin.AlertVoiceScreen.live')} tone="success" icon="radio-outline" /> : null}
      </View>
      <Text variant="small" tone="muted">{facts}</Text>
      <Text variant="caption" tone="subtle">
        {t('admin.AlertVoiceScreen.uploaded_by', { by: voice.uploaded_by ?? '—', when: formatDateTime(voice.created_at) })}
      </Text>
      {canEdit ? (
        <View style={{ gap: 6 }}>
          <Text variant="smallStrong">{t('admin.AlertVoiceScreen.speed')}</Text>
          <ChoiceChips<number> value={SPEEDS.includes(voice.speed) ? voice.speed : -1} onChange={onSpeed} accessibilityLabel={t('admin.AlertVoiceScreen.speed')}
            options={SPEEDS.map((s) => ({ value: s, label: s === 1 ? t('admin.AlertVoiceScreen.speed_normal') : `${s}×` }))} />
        </View>
      ) : (
        <Text variant="small" tone="muted">{t('admin.AlertVoiceScreen.speed')}: {voice.speed}×</Text>
      )}
      <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>
        <Button title={t('admin.AlertVoiceScreen.listen')} icon="play-circle-outline" variant="outline" size="sm" onPress={onPreview}
          loading={busy === `preview:${voice.id}`} disabled={offline || (!!busy && busy !== `preview:${voice.id}`)} />
        {canEdit && !voice.live ? (
          <Button title={t('admin.AlertVoiceScreen.make_live')} icon="radio-outline" variant="primary" size="sm" onPress={onLive}
            loading={busy === `live:${voice.id}`} disabled={offline || !!busy} />
        ) : null}
        {canEdit && !voice.live ? (
          <Button title={t('admin.AlertVoiceScreen.delete')} icon="trash-outline" variant="dangerOutline" size="sm" onPress={onDelete}
            loading={busy === `delete:${voice.id}`} disabled={offline || !!busy} />
        ) : null}
      </View>
    </View>
  );
}

function UploadCard({ maxMb, disabled, onUploaded }: { maxMb: number; disabled: boolean; onUploaded: (next: VoiceOverview) => void }) {
  const [name, setName] = useState('');
  const [model, setModel] = useState<PickedFile | null>(null);
  const [config, setConfig] = useState<PickedFile | null>(null);
  const [uploading, setUploading] = useState(false);
  const problem = checkVoiceFiles(model, config, maxMb);

  const pick = async (which: 'model' | 'config') => {
    try {
      const f = await pickFile();
      if (!f) return;
      if (which === 'model') {
        setModel(f);
        if (!name.trim()) setName(voiceNameFromFile(f.name));
      } else {
        setConfig(f);
      }
    } catch (e) {
      toast.error(errorMessage(e));
    }
  };

  const upload = async () => {
    if (problem || !model || !config) {
      toast.error(problem ?? t('admin.AlertVoiceScreen.pick_both'));
      return;
    }
    setUploading(true);
    try {
      const form = new FormData();
      form.append('name', name.trim() || voiceNameFromFile(model.name));
      await appendFile(form, 'model', model, 'application/octet-stream');
      await appendFile(form, 'config', config, 'application/json');
      onUploaded(await platformVoiceApi.upload(form));
      toast.success(t('admin.AlertVoiceScreen.uploaded'));
      setName('');
      setModel(null);
      setConfig(null);
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setUploading(false);
    }
  };

  return (
    <Card style={{ gap: 12 }}>
      <View>
        <Text variant="h3" accessibilityRole="header">{t('admin.AlertVoiceScreen.add_voice')}</Text>
        <Text variant="small" tone="muted">{t('admin.AlertVoiceScreen.add_voice_desc')}</Text>
      </View>
      <Input label={t('admin.AlertVoiceScreen.voice_name')} value={name} onChangeText={setName} maxLength={80} placeholder="Priyamvada (female)" />
      <FileLine label={t('admin.AlertVoiceScreen.model_file')} file={model} onPick={() => pick('model')} disabled={uploading} />
      <FileLine label={t('admin.AlertVoiceScreen.config_file')} file={config} onPick={() => pick('config')} disabled={uploading} />
      {model && config && problem ? <Text variant="small" tone="danger">{problem}</Text> : null}
      <Button title={uploading ? t('admin.AlertVoiceScreen.uploading') : t('admin.AlertVoiceScreen.upload')} icon="cloud-upload-outline" onPress={upload}
        loading={uploading} disabled={disabled || !!problem} style={{ alignSelf: 'flex-start' }} />
      <Text variant="caption" tone="subtle">{t('admin.AlertVoiceScreen.upload_hint', { max: maxMb })}</Text>
    </Card>
  );
}

function FileLine({ label, file, onPick, disabled }: { label: string; file: PickedFile | null; onPick: () => void; disabled: boolean }) {
  return (
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
      <View style={{ flex: 1, minWidth: 160 }}>
        <Text variant="smallStrong">{label}</Text>
        <Text variant="small" tone={file ? 'default' : 'subtle'} numberOfLines={1}>
          {file ? `${file.name}${file.size != null ? ` · ${sizeText(file.size)}` : ''}` : t('admin.AlertVoiceScreen.no_file')}
        </Text>
      </View>
      <Button title={file ? t('admin.AlertVoiceScreen.change_file') : t('admin.AlertVoiceScreen.choose_file')} icon="document-outline" variant="outline" size="sm"
        onPress={onPick} disabled={disabled} />
    </View>
  );
}
