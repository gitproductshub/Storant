import React, { useEffect, useRef, useState } from 'react';
import { Image, Platform, Pressable, ScrollView, StyleSheet, View } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { router, useNavigation, type Href } from 'expo-router';
import { catalogApi } from '@/api/endpoints';
import { ApiError, errorMessage } from '@/api/client';
import type { MenuScanResult } from '@/api/types';
import { useLayout, useTheme } from '@/theme/ThemeProvider';
import { Button, Card, IconButton, Screen, Text, toast } from '@/components/ui';
import { TopDialogHost, confirmTop } from '../dialogs';
import { can, useAuth, useRole } from '@/store/auth';
import { useData } from '@/store/data';
import { hasAccess, useAccessInfo } from '@/store/access';
import { syncNow, useNet } from '@/lib/sync';
import { NoAccess } from '../components';
import { kitchenDefault, normName, plural } from '../utils';
import { MAX_PHOTOS, PickError, buildMenuForm, pickPhotos, preparePhoto, releasePhoto, type MenuPhoto, type PickSource } from './photos';
import { MAX_PDF_PAGES, ScanFailed, buildPdfForm, notAMenu, notAMenuText, pickPdf, scanFraction, type MenuPdf } from './pdf';
import {
  cancelMenuScan, clearMenuScan, retryMenuScan, scanOwnsPhoto, scanStage, startMenuScan, useMenuScan,
  type MenuScanState,
} from './scanStore';
import { blankRow, existingNameSet, rowsFromScan, toImportItems, type ReviewRow } from './review';
import { ReviewStep, type ImportOptions } from './ReviewStep';
import { ImportStopped, importInChunks, isConnectionProblem, type ImportProgress } from './importItems';
import { brand } from '@/config/brand';
import { t as tr } from '@/i18n';

type Step = 'pick' | 'reading' | 'review' | 'done';
interface ScanError { title: string; message: string; icon: keyof typeof Ionicons.glyphMap }

export function MenuScanScreen() {
  const role = useRole();
  if (!can(role, 'manage')) {
    return (
      <Screen title={tr('catalog.scan_MenuScanScreen.scan_menu_photo')}>
        <NoAccess title={tr('catalog.scan_MenuScanScreen.only_owners_and_managers_can_import_a_menu')} message={tr('catalog.scan_MenuScanScreen.ask_your_owner_or_manager_to_scan_the_menu')} />
      </Screen>
    );
  }
  return <MenuScanFlow />;
}

function MenuScanFlow() {
  const { colors } = useTheme();
  const { isPhone, isWide } = useLayout();
  const navigation = useNavigation();
  const settings = useData((s) => s.settings);
  const online = useNet((s) => s.online);

  const [step, setStep] = useState<Step>('pick');
  const [photos, setPhotos] = useState<MenuPhoto[]>([]);
  const [pdf, setPdf] = useState<MenuPdf | null>(null);
  // The scan itself runs in the background (scanStore): leaving this screen doesn't stop it
  const bg = useMenuScan();
  const tenantId = useAuth((s) => s.session?.tenantId ?? null);
  // PDF upload is a per-business switch the super admin turns on (feature menu_pdf); until access has loaded the
  // tile shows and the server has the last word (MENU_PDF_OFF)
  const pdfAllowed = hasAccess(useAccessInfo(), { feature: 'menu_pdf' }) !== false;
  const reviewedResult = useRef<MenuScanResult | null>(null);
  const [preparing, setPreparing] = useState(0);
  const [error, setError] = useState<ScanError | null>(null);
  // A "not a menu" answer the owner has acted on (removed or changed the photos): stop showing it
  const [handled, setHandled] = useState<unknown>(null);
  const [scan, setScan] = useState<MenuScanResult | null>(null);
  const [rows, setRows] = useState<ReviewRow[]>([]);
  const [options, setOptions] = useState<ImportOptions>(() => ({
    taxRate: null,
    printToKitchen: kitchenDefault(settings?.business_type),
    applyVeg: settings?.business_type !== 'retail',
  }));
  const [importing, setImporting] = useState(false);
  const [importProgress, setImportProgress] = useState<ImportProgress | null>(null);
  const [result, setResult] = useState<{ created: number; skipped: string[] } | null>(null);
  const [existingNames, setExistingNames] = useState<Set<string>>(() => existingNameSet(useData.getState().products));
  const [existingCategories, setExistingCategories] = useState<string[]>(() => useData.getState().categories.filter((c) => c.is_active).map((c) => c.name));
  const photosRef = useRef(photos);
  useEffect(() => {
    photosRef.current = photos;
  }, [photos]);

  // Fresh product names for duplicate detection (cache is the fallback)
  useEffect(() => {
    let alive = true;
    catalogApi.products().then((p) => { if (alive) setExistingNames(existingNameSet(p)); }).catch(() => {});
    catalogApi.categories().then((c) => { if (alive) setExistingCategories(c.map((x) => x.name)); }).catch(() => {});
    return () => {
      alive = false;
      // Photos a running scan still needs are freed by the scan when it is done with them
      photosRef.current.forEach((p) => { if (!scanOwnsPhoto(p.key)) releasePhoto(p); });
    };
  }, []);

  // The menu was read (maybe while the owner was on another screen): open the review
  useEffect(() => {
    const res = bg.phase === 'ready' ? bg.result : null;
    if (!res || reviewedResult.current === res || step === 'done') return;
    reviewedResult.current = res;
    setScan(res);
    if (!res.items.length) {
      clearMenuScan();
      setError({
        title: tr('catalog.scan_MenuScanScreen.no_menu_items_found'),
        message: tr('catalog.scan_MenuScanScreen.we_could_not_find_item_names_with_prices'),
        icon: 'search-outline',
      });
      setStep('pick');
      return;
    }
    setError(null);
    setRows(rowsFromScan(res.items, existingNames, existingCategories));
    setStep('review');
  }, [bg.phase, bg.result, step, existingNames, existingCategories]);

  // A photo (or the PDF) isn't a menu: mark it in red, so the owner removes it and adds a menu photo instead
  useEffect(() => {
    const info = bg.phase === 'failed' ? notAMenu(bg.error) : null;
    if (!info) return;
    const mark = tr('catalog.scan_check.mark');
    if (bg.source?.kind === 'pdf') {
      setPdf((p) => (p && !p.error ? { ...p, error: mark } : p));
      return;
    }
    const index = (info.page ?? 1) - 1;
    setPhotos((list) => list.map((p, i) => (i === index && !p.error ? { ...p, error: mark } : p)));
  }, [bg.phase, bg.error, bg.source]);

  // Don't lose a reviewed list to an accidental back press
  const unsaved = step === 'review' && rows.length > 0 && !importing;
  useEffect(() => {
    if (!unsaved) return undefined;
    const sub = navigation.addListener('beforeRemove' as any, (e: any) => {
      e.preventDefault();
      void confirmTop({ title: tr('catalog.scan_MenuScanScreen.leave_without_importing'), message: tr(bg.result ? 'catalog.scan_bg.leave_review_message' : 'catalog.scan_MenuScanScreen.the_items_you_reviewed_will_be_lost'), confirmLabel: tr('catalog.scan_MenuScanScreen.leave'), danger: true })
        .then((ok) => { if (ok) navigation.dispatch(e.data.action); });
    });
    return sub;
  }, [navigation, unsaved, bg.result]);

  const addPdf = async () => {
    setError(null);
    try {
      const picked = await pickPdf();
      if (!picked) return;
      // One source at a time: a PDF replaces any photos
      photos.forEach((p) => releasePhoto(p));
      setPhotos([]);
      actOnRefusal();
      setPdf(picked);
    } catch (e) {
      toast.error(errorMessage(e, tr('catalog.scan_pdf.could_not_open')));
    }
  };

  const addPhotos = async (source: PickSource) => {
    setError(null);
    setPdf(null);
    const remaining = MAX_PHOTOS - photos.length;
    if (remaining <= 0) return toast.info(tr('catalog.scan_MenuScanScreen.you_can_add_up_to_max_photos_photos_at_a', { MAX_PHOTOS }));
    try {
      const assets = await pickPhotos(source, remaining);
      if (!assets.length) return;
      setPreparing(assets.length);
      const prepared: MenuPhoto[] = [];
      for (let i = 0; i < assets.length; i++) {
        prepared.push(await preparePhoto(assets[i]!, photos.length + i));
        setPreparing(assets.length - i - 1);
      }
      actOnRefusal();
      setPhotos((list) => [...list, ...prepared].slice(0, MAX_PHOTOS));
    } catch (e) {
      if (e instanceof PickError) setError({ title: tr('catalog.scan_MenuScanScreen.permission_needed'), message: e.message, icon: 'lock-closed-outline' });
      else toast.error(errorMessage(e, 'Could not open the photo.'));
    } finally {
      setPreparing(0);
    }
  };

  // Removing or adding a photo / file answers a "not a menu" refusal
  const actOnRefusal = () => { if (bg.phase === 'failed' && notAMenu(bg.error)) setHandled(bg.error); };

  const removePhoto = (key: string) => {
    actOnRefusal();
    setPhotos((list) => {
      const gone = list.find((p) => p.key === key);
      if (gone) releasePhoto(gone);
      return list.filter((p) => p.key !== key);
    });
  };

  const canRead = pdf ? !pdf.error : photos.length > 0 && !photos.some((p) => p.error);

  const read = async () => {
    if (!canRead) {
      if (bg.phase === 'failed' && bg.canRetry) retryMenuScan(); // the file is still in the app: send it again
      return;
    }
    if (!online) {
      setError({ title: tr('catalog.scan_MenuScanScreen.you_are_offline'), message: tr('catalog.scan_MenuScanScreen.reading_a_menu_photo_needs_an_internet'), icon: 'cloud-offline-outline' });
      return;
    }
    setError(null);
    try {
      // Upload, then the server reads the menu in the background; the app follows it from any screen.
      // The same file sent again continues from the pages the server already read.
      const form = pdf ? await buildPdfForm(pdf) : await buildMenuForm(photos);
      const source = pdf
        ? { kind: 'pdf' as const, label: pdf.name, count: 1 }
        : { kind: 'photos' as const, label: plural(photos.length, 'photo'), count: photos.length };
      reviewedResult.current = null;
      startMenuScan(form, source, pdf ? [] : photos, tenantId);
    } catch (e) {
      setError(describeError(e));
    }
  };

  const cancelRead = () => {
    cancelMenuScan();
    setStep('pick');
    toast.info(tr('catalog.scan_MenuScanScreen.stopped_reading_the_menu'));
  };

  const typeInstead = () => {
    setScan(null);
    setRows([blankRow()]);
    setError(null);
    setStep('review');
  };

  const doImport = async () => {
    const items = toImportItems(rows, { taxRate: options.taxRate, applyVeg: options.applyVeg });
    if (!items.length) return;
    setImporting(true);
    try {
      const r = await importInChunks(items, options.printToKitchen, existingNames, setImportProgress);
      setResult({ created: r.created, skipped: r.skipped });
      setStep('done');
      clearMenuScan(); // imported: the background scan is finished with
      void syncNow();
    } catch (e) {
      const partial = e instanceof ImportStopped ? e.partial : null;
      const cause = e instanceof ImportStopped ? e.cause : e;
      if (partial?.onMenu.size) {
        // What did get added is now on the menu: untick it, so "Add" again sends only the rest
        setRows((list) => list.map((row) => (partial.onMenu.has(normName(row.name)) ? { ...row, include: false, existing: true } : row)));
        setExistingNames((names) => new Set([...names, ...partial.onMenu]));
        void syncNow();
      }
      toast.error(importErrorMessage(cause, partial?.onMenu.size ?? 0, items.length));
    } finally {
      setImporting(false);
      setImportProgress(null);
    }
  };

  const restart = () => {
    clearMenuScan();
    photos.forEach((p) => releasePhoto(p));
    setPhotos([]);
    setPdf(null);
    setRows([]);
    setScan(null);
    setResult(null);
    setError(null);
    setStep('pick');
    catalogApi.products().then((p) => setExistingNames(existingNameSet(p))).catch(() => {});
    catalogApi.categories().then((c) => setExistingCategories(c.map((x) => x.name))).catch(() => {});
  };

  const back = () => {
    // Pop back to the menu list when we were pushed from it; otherwise (deep link / refresh) replace
    const stack = navigation.getState();
    if (stack && stack.index > 0) navigation.goBack();
    else router.replace('/menu' as Href);
  };

  const busy = bg.phase === 'uploading' || bg.phase === 'reading';
  const subtitle = {
    pick: 'Photograph your printed menu — we read the items and prices for you',
    reading: tr('catalog.scan_pdf.reading_subtitle'),
    review: 'Check the list, fix anything we misread, then import',
    done: 'Your menu is ready',
  }[busy ? 'reading' : step];

  const shownStep: Step = busy ? 'reading' : step;
  const refused = bg.phase === 'failed' && notAMenu(bg.error) !== null && handled !== bg.error; // sending the same file again won't help
  const shownError = error ?? (bg.phase === 'failed' && handled !== bg.error ? describeError(bg.error, bg.source) : null);
  const canTryAgain = canRead || (bg.phase === 'failed' && bg.canRetry && !refused);

  return (
    <Screen
      title={tr('catalog.scan_MenuScanScreen.scan_menu_photo')}
      subtitle={subtitle}
      actions={<Button title={isPhone ? undefined : tr('catalog.scan_MenuScanScreen.back_to_menu')} icon="arrow-back" variant="secondary" onPress={back} accessibilityLabel={tr('catalog.scan_MenuScanScreen.back_to_menu')} />}
      toolbar={<Steps step={shownStep} />}
      scroll={shownStep !== 'review'}
      contentStyle={shownStep === 'review' ? { flex: 1 } : undefined}
      maxWidth={shownStep === 'review' ? 1280 : 1040}
    >
      {shownStep === 'pick' ? (
        <View style={[styles.pickGrid, !isWide && { flexDirection: 'column' }]}>
          <View style={{ flex: isWide ? 1.6 : undefined, gap: 16, alignSelf: 'stretch' }}>
            {!online ? (
              <Notice icon="cloud-offline-outline" tone="warning" title={tr('catalog.scan_MenuScanScreen.no_internet_connection')} message={tr('catalog.scan_MenuScanScreen.reading_a_menu_photo_needs_internet_you')} />
            ) : null}
            {shownError ? (
              <Notice icon={shownError.icon} tone="danger" title={shownError.title} message={shownError.message}
                action={<View style={{ flexDirection: 'row', gap: 8, flexWrap: 'wrap' }}>
                  {canTryAgain ? <Button title={tr('common.try_again')} icon="refresh" size="sm" onPress={() => void read()} /> : null}
                  <Button title={tr('catalog.scan_MenuScanScreen.type_items_instead')} size="sm" variant="secondary" onPress={typeInstead} />
                </View>} />
            ) : null}
            {pdf ? (
              <Card style={{ gap: 14 }}>
                <Text variant="h3">{tr('catalog.scan_pdf.pdf_menu')}</Text>
                <View style={[styles.pdfRow, { borderColor: pdf.error ? colors.danger : colors.border, backgroundColor: colors.surfaceSunken }]}>
                  <Ionicons name="document-text" size={32} color={pdf.error ? colors.danger : colors.primary} />
                  <View style={{ flex: 1, minWidth: 0 }}>
                    <Text variant="bodyStrong" numberOfLines={1}>{pdf.name}</Text>
                    <Text variant="small" tone={pdf.error ? 'danger' : 'muted'}>
                      {pdf.error ?? (pdf.size == null ? 'PDF' : pdf.size < 1024 * 1024 ? `${Math.max(1, Math.round(pdf.size / 1024))} KB` : `${(pdf.size / 1024 / 1024).toFixed(1)} MB`)}
                    </Text>
                  </View>
                  <IconButton icon="close" size="sm" variant="secondary" accessibilityLabel={tr('catalog.scan_pdf.remove_pdf')} onPress={() => { actOnRefusal(); setPdf(null); }} />
                </View>
                <Text variant="small" tone="subtle">{tr('catalog.scan_pdf.pdf_hint', { pages: MAX_PDF_PAGES })}</Text>
              </Card>
            ) : (
            <Card style={{ gap: 14 }}>
              <View style={{ flexDirection: 'row', alignItems: 'center' }}>
                <Text variant="h3" style={{ flex: 1 }}>{tr('catalog.scan_MenuScanScreen.menu_photos')}</Text>
                <Text variant="smallStrong" tone="muted">{photos.length} / {MAX_PHOTOS}</Text>
              </View>
              <View style={styles.thumbs}>
                {photos.map((p, i) => (
                  <View key={p.key} style={[styles.thumb, { borderColor: p.error ? colors.danger : colors.border, backgroundColor: colors.surfaceSunken }]}>
                    <Image source={{ uri: p.previewUri }} style={StyleSheet.absoluteFill} resizeMode="cover" accessibilityLabel={tr('catalog.scan_MenuScanScreen.menu_photo_v', { v: i + 1 })} />
                    {p.error ? null : (
                      <View style={[styles.thumbNum, { backgroundColor: colors.overlay }]}>
                        <Text variant="caption" color={colors.onMedia}>{tr('catalog.scan_MenuScanScreen.page')} {i + 1}</Text>
                      </View>
                    )}
                    <View style={styles.thumbRemove}>
                      <IconButton icon="close" size="sm" variant="secondary" accessibilityLabel={tr('catalog.scan_MenuScanScreen.remove_photo_v', { v: i + 1 })} onPress={() => removePhoto(p.key)} />
                    </View>
                    {p.error ? (
                      <View style={[styles.thumbError, { backgroundColor: colors.dangerSoft }]}>
                        <Text variant="caption" tone="danger" numberOfLines={4}>{p.error}</Text>
                      </View>
                    ) : null}
                  </View>
                ))}
                {preparing > 0 ? (
                  <View style={[styles.thumb, styles.addTile, { borderColor: colors.border }]}>
                    <Ionicons name="hourglass-outline" size={22} color={colors.textSubtle} />
                    <Text variant="small" tone="muted">{tr('catalog.scan_MenuScanScreen.preparing')}</Text>
                  </View>
                ) : null}
                {photos.length < MAX_PHOTOS && !preparing ? (
                  <>
                    {Platform.OS !== 'web' ? (
                      <AddTile icon="camera" label={tr('catalog.scan_MenuScanScreen.take_photo')} onPress={() => void addPhotos('camera')} primary />
                    ) : null}
                    <AddTile icon="images-outline" label={Platform.OS === 'web' ? tr('catalog.scan_MenuScanScreen.choose_photos') : tr('catalog.scan_MenuScanScreen.from_gallery')} onPress={() => void addPhotos('library')} primary={Platform.OS === 'web'} />
                  </>
                ) : null}
                {pdfAllowed && !photos.length && !preparing ? (
                  <AddTile icon="document-text-outline" label={tr('catalog.scan_pdf.upload_pdf')} onPress={() => void addPdf()} />
                ) : null}
              </View>
              {photos.some((p) => p.error) ? (
                <Text variant="smallStrong" tone="danger">{tr('catalog.scan_MenuScanScreen.remove_the_photo_marked_in_red_to_continue')}</Text>
              ) : (
                <Text variant="small" tone="subtle">
                  {tr('catalog.scan_MenuScanScreen.one_photo_per_page_jpeg_png_webp_or_heic', { MAX_PHOTOS })}
                  {photos.length || !pdfAllowed ? '' : ` ${tr('catalog.scan_pdf.or_pdf', { pages: MAX_PDF_PAGES })}`}
                </Text>
              )}
            </Card>
            )}
            <View style={[styles.cta, isPhone && { flexDirection: 'column-reverse', alignItems: 'stretch' }]}>
              <Button title={tr('catalog.scan_MenuScanScreen.type_items_instead')} variant="ghost" onPress={typeInstead} />
              {isPhone ? null : <View style={{ flex: 1 }} />}
              <Button
                title={pdf ? tr('catalog.scan_pdf.read_pdf') : photos.length ? tr('catalog.scan_MenuScanScreen.read_menu_plural', { plural: plural(photos.length, 'photo') }) : tr('catalog.scan_MenuScanScreen.read_menu')}
                icon="sparkles"
                size="lg"
                onPress={read}
                disabled={!canRead || preparing > 0}
                full={isPhone}
              />
            </View>
          </View>
          <Tips wide={isWide} />
        </View>
      ) : null}

      {shownStep === 'reading' ? <Reading photos={photos} scan={bg} onCancel={cancelRead} onLeave={back} /> : null}

      {shownStep === 'review' ? (
        <ReviewStep rows={rows} setRows={setRows} scan={scan} settings={settings} options={options} setOptions={setOptions}
          importing={importing} importProgress={importProgress} onImport={doImport} onRescan={restart} />
      ) : null}

      <TopDialogHost />
      {shownStep === 'done' && result ? (
        <Done result={result} onMenu={back} onAgain={restart} />
      ) : null}
    </Screen>
  );
}

/** Adding the items failed: say what happened to them, never "the menu could not be read" (it was read). */
function importErrorMessage(e: unknown, added: number, total: number): string {
  if (added > 0) return tr('catalog.scan_import.stopped_part', { added, total });
  if (isConnectionProblem(e)) return tr('catalog.scan_import.stopped_offline');
  return tr('catalog.scan_import.stopped_error', { reason: errorMessage(e) });
}

function describeError(e: unknown, source?: { kind: 'pdf' | 'photos'; count: number } | null): ScanError {
  const notMenu = notAMenu(e);
  if (notMenu) {
    return {
      title: tr('catalog.scan_check.not_a_menu_title'),
      message: notAMenuText(notMenu, source?.kind === 'pdf', source?.count ?? 1),
      icon: notMenu.reason === 'screen' ? 'phone-portrait-outline' : 'image-outline',
    };
  }
  if (e instanceof ScanFailed) {
    return { title: tr('catalog.scan_MenuScanScreen.could_not_read_the_menu'), message: e.message, icon: e.expired ? 'time-outline' : 'alert-circle-outline' };
  }
  if (e instanceof ApiError) {
    if (e.network && e.code === 'TIMEOUT') return { title: tr('catalog.scan_MenuScanScreen.this_took_too_long'), message: tr('catalog.scan_MenuScanScreen.the_menu_could_not_be_read_in_time_try'), icon: 'time-outline' };
    if (e.network) return { title: tr('catalog.scan_MenuScanScreen.cannot_reach_brand', { brand: brand.name }), message: tr('catalog.scan_MenuScanScreen.reading_a_menu_photo_needs_an_internet_2'), icon: 'cloud-offline-outline' };
    if (e.status === 429) return { title: tr('catalog.scan_MenuScanScreen.too_many_scans'), message: tr('catalog.scan_MenuScanScreen.you_have_scanned_several_times_in_the'), icon: 'hourglass-outline' };
    if (e.status === 400 || e.status === 413 || e.status === 422) return { title: tr('catalog.scan_MenuScanScreen.this_photo_could_not_be_used'), message: e.message || tr('catalog.scan_MenuScanScreen.use_clear_jpeg_png_webp_or_heic_photos'), icon: 'image-outline' };
    if (e.status === 401 || e.status === 403) return { title: tr('catalog.scan_MenuScanScreen.not_allowed'), message: errorMessage(e), icon: 'lock-closed-outline' };
    return { title: tr('catalog.scan_MenuScanScreen.could_not_read_the_menu'), message: e.message || tr('catalog.scan_MenuScanScreen.something_went_wrong_please_try_again'), icon: 'alert-circle-outline' };
  }
  return { title: tr('catalog.scan_MenuScanScreen.could_not_read_the_menu'), message: errorMessage(e), icon: 'alert-circle-outline' };
}

function Steps({ step }: { step: Step }) {
  const { colors } = useTheme();
  const { isPhone } = useLayout();
  const list: { key: Step; label: string }[] = [
    { key: 'pick', label: tr('catalog.scan_MenuScanScreen.photos') },
    { key: 'reading', label: tr('catalog.scan_MenuScanScreen.reading') },
    { key: 'review', label: tr('catalog.scan_MenuScanScreen.review') },
    { key: 'done', label: tr('common.done') },
  ];
  const current = list.findIndex((s) => s.key === step);
  return (
    <View style={styles.steps} accessibilityRole="progressbar" accessibilityLabel={tr('catalog.scan_MenuScanScreen.step_v_of_4_label', { v: current + 1, label: list[current]?.label })}>
      {list.map((s, i) => {
        const done = i < current || step === 'done';
        const active = i === current;
        return (
          <React.Fragment key={s.key}>
            {i > 0 ? <View style={[styles.stepLine, { backgroundColor: done || active ? colors.primary : colors.border }]} /> : null}
            <View style={styles.stepItem}>
              <View style={[styles.stepDot, { backgroundColor: done || active ? colors.primary : colors.surfaceSunken, borderColor: done || active ? colors.primary : colors.border }]}>
                {done ? <Ionicons name="checkmark" size={13} color={colors.primaryText} /> : <Text variant="caption" color={active ? colors.primaryText : colors.textSubtle}>{i + 1}</Text>}
              </View>
              {!isPhone || active ? <Text variant="smallStrong" color={active ? colors.text : colors.textMuted}>{s.label}</Text> : null}
            </View>
          </React.Fragment>
        );
      })}
    </View>
  );
}

function AddTile({ icon, label, onPress, primary }: { icon: keyof typeof Ionicons.glyphMap; label: string; onPress: () => void; primary?: boolean }) {
  const { colors } = useTheme();
  return (
    <Pressable
      onPress={onPress}
      accessibilityRole="button"
      accessibilityLabel={label}
      style={({ hovered, pressed }: any) => [
        styles.thumb,
        styles.addTile,
        {
          borderColor: primary ? colors.primary : colors.borderStrong,
          backgroundColor: hovered || pressed ? colors.primarySoft : primary ? colors.surfaceAlt : colors.surface,
        },
        Platform.OS === 'web' && ({ cursor: 'pointer' } as any),
      ]}
    >
      <Ionicons name={icon} size={26} color={primary ? colors.primary : colors.textMuted} />
      <Text variant="smallStrong" color={primary ? colors.primary : colors.text} align="center">{label}</Text>
    </Pressable>
  );
}

function Tips({ wide }: { wide: boolean }) {
  const { colors } = useTheme();
  const tips: { icon: keyof typeof Ionicons.glyphMap; title: string; text: string }[] = [
    { icon: 'scan-outline', title: tr('catalog.scan_MenuScanScreen.whole_page_in_frame'), text: tr('catalog.scan_MenuScanScreen.all_four_edges_visible_one_page_per_photo') },
    { icon: 'sunny-outline', title: tr('catalog.scan_MenuScanScreen.good_even_light'), text: tr('catalog.scan_MenuScanScreen.no_shadows_or_glare_from_laminated_menus') },
    { icon: 'phone-portrait-outline', title: tr('catalog.scan_MenuScanScreen.flat_and_straight'), text: tr('catalog.scan_MenuScanScreen.hold_the_phone_parallel_to_the_menu_not') },
    { icon: 'text-outline', title: tr('catalog.scan_MenuScanScreen.printed_english_works_best'), text: tr('catalog.scan_MenuScanScreen.handwritten_or_hindi_only_text_is_not') },
  ];
  return (
    <Card style={{ flex: wide ? 1 : undefined, gap: 14, alignSelf: wide ? 'flex-start' : 'stretch' }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
        <Ionicons name="bulb-outline" size={18} color={colors.accentText} />
        <Text variant="h3">{tr('catalog.scan_MenuScanScreen.tips_for_a_perfect_scan')}</Text>
      </View>
      {tips.map((t) => (
        <View key={t.title} style={{ flexDirection: 'row', gap: 12 }}>
          <View style={[styles.tipIcon, { backgroundColor: colors.surfaceSunken }]}>
            <Ionicons name={t.icon} size={17} color={colors.textMuted} />
          </View>
          <View style={{ flex: 1 }}>
            <Text variant="smallStrong">{t.title}</Text>
            <Text variant="small" tone="muted">{t.text}</Text>
          </View>
        </View>
      ))}
      <View style={[styles.privacy, { backgroundColor: colors.surfaceSunken }]}>
        <Ionicons name="shield-checkmark-outline" size={16} color={colors.textMuted} />
        <Text variant="small" tone="muted" style={{ flex: 1 }}>{tr('catalog.scan_MenuScanScreen.photos_are_read_on_brand_s_server_and_not', { brand: brand.name })}</Text>
      </View>
    </Card>
  );
}

function Reading({ photos, scan, onCancel, onLeave }: { photos: MenuPhoto[]; scan: MenuScanState; onCancel: () => void; onLeave: () => void }) {
  const { colors } = useTheme();
  const { isPhone } = useLayout();
  const { job } = scan;
  const isPdf = scan.source?.kind === 'pdf';
  const [elapsed, setElapsed] = useState(0);
  useEffect(() => {
    const started = scan.startedAt || Date.now();
    const tick = () => setElapsed(Math.max(0, (Date.now() - started) / 1000));
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, [scan.startedAt]);
  // Real progress from the server (pages read / pages); before it answers, the upload is in progress
  const progress = job ? scanFraction(job) : 0;
  const pageWord = isPdf ? 'page' : 'photo';
  const stage = scanStage(scan);
  const resumed = job?.resumed ?? 0;
  const minutes = Math.floor(elapsed / 60);
  const clock = `${minutes}:${String(Math.floor(elapsed % 60)).padStart(2, '0')}`;
  return (
    <Card style={styles.reading}>
      <View style={styles.readingThumbs}>
        {isPdf || !photos.length ? (
          <View style={[styles.readingThumb, styles.readingPdf, { borderColor: colors.border, backgroundColor: colors.surfaceSunken }]}>
            <Ionicons name={isPdf ? 'document-text' : 'images-outline'} size={40} color={colors.primary} />
          </View>
        ) : photos.slice(0, 5).map((p, i) => (
          <Image key={p.key} source={{ uri: p.previewUri }} style={[styles.readingThumb, { borderColor: colors.border, transform: [{ rotate: `${(i - (photos.length - 1) / 2) * 5}deg` }] }]} />
        ))}
      </View>
      <Text variant="h2" align="center">{tr('catalog.scan_MenuScanScreen.reading_your_menu')}</Text>
      <Text tone="muted" align="center" accessibilityLiveRegion="polite">{stage}</Text>
      <View style={[styles.bar, { backgroundColor: colors.surfaceSunken }]} accessibilityRole="progressbar" accessibilityValue={{ min: 0, max: 100, now: Math.round(progress * 100) }}>
        <View style={[styles.barFill, { width: `${Math.max(3, Math.round(progress * 100))}%`, backgroundColor: colors.primary }]} />
      </View>
      <Text variant="small" tone="subtle" align="center">
        {job ? `${plural(job.done, pageWord)} / ${job.total} · ${tr('catalog.scan_pdf.items_found', { n: job.items_found })} · ${clock}` : clock}
      </Text>
      {resumed ? (
        <Text variant="smallStrong" tone="success" align="center">{tr('catalog.scan_bg.resumed', { n: resumed })}</Text>
      ) : null}
      <View style={[styles.freeNote, { backgroundColor: colors.primarySoft }]}>
        <Ionicons name="phone-portrait-outline" size={18} color={colors.primary} />
        <Text variant="small" style={{ flex: 1 }}>{tr('catalog.scan_bg.free_to_leave')}</Text>
      </View>
      <View style={[{ flexDirection: 'row', gap: 10 }, isPhone && { flexDirection: 'column', alignSelf: 'stretch' }]}>
        <Button title={tr('catalog.scan_bg.keep_using_app')} icon="apps-outline" onPress={onLeave} full={isPhone} testID="scan-keep-using" />
        <Button title={tr('common.cancel')} variant="secondary" onPress={onCancel} full={isPhone} />
      </View>
    </Card>
  );
}

function Done({ result, onMenu, onAgain }: { result: { created: number; skipped: string[] }; onMenu: () => void; onAgain: () => void }) {
  const { colors } = useTheme();
  const { isPhone } = useLayout();
  return (
    <Card style={styles.done}>
      <View style={[styles.doneIcon, { backgroundColor: result.created ? colors.successSoft : colors.warningSoft }]}>
        <Ionicons name={result.created ? 'checkmark-circle' : 'information-circle'} size={44} color={result.created ? colors.success : colors.warning} />
      </View>
      <Text variant="display" align="center">{result.created ? tr('catalog.scan_MenuScanScreen.plural_added', { plural: plural(result.created, 'item') }) : tr('catalog.scan_MenuScanScreen.nothing_new_to_add')}</Text>
      <Text tone="muted" align="center" style={{ maxWidth: 480 }}>
        {result.created
          ? tr('catalog.scan_MenuScanScreen.they_are_on_your_billing_screen_now_fine')
          : tr('catalog.scan_MenuScanScreen.every_item_you_ticked_is_already_on_your')}
      </Text>
      {result.skipped.length ? (
        <View style={[styles.skipped, { backgroundColor: colors.surfaceSunken }]}>
          <Text variant="smallStrong" tone="muted">{plural(result.skipped.length, 'item')} {tr('catalog.scan_MenuScanScreen.skipped_already_on_your_menu')}</Text>
          <Text variant="small" tone="subtle" numberOfLines={4}>{result.skipped.join(', ')}</Text>
        </View>
      ) : null}
      <View style={[{ flexDirection: 'row', gap: 12, marginTop: 8 }, isPhone && { flexDirection: 'column', alignSelf: 'stretch' }]}>
        <Button title={tr('catalog.scan_MenuScanScreen.go_to_menu')} icon="fast-food-outline" size="lg" onPress={onMenu} full={isPhone} />
        <Button title={tr('catalog.scan_MenuScanScreen.scan_another_menu')} icon="camera-outline" size="lg" variant="secondary" onPress={onAgain} full={isPhone} />
      </View>
    </Card>
  );
}

function Notice({ icon, title, message, tone, action }: {
  icon: keyof typeof Ionicons.glyphMap; title: string; message: string; tone: 'warning' | 'danger'; action?: React.ReactNode;
}) {
  const { colors } = useTheme();
  const bg = tone === 'danger' ? colors.dangerSoft : colors.warningSoft;
  const fg = tone === 'danger' ? colors.danger : colors.warning;
  return (
    <View style={[styles.notice, { backgroundColor: bg, borderColor: fg }]} accessibilityRole="alert">
      <Ionicons name={icon} size={22} color={fg} />
      <View style={{ flex: 1, gap: 4 }}>
        <Text variant="bodyStrong" tone={tone}>{title}</Text>
        <Text variant="small" tone={tone}>{message}</Text>
        {action ? <View style={{ marginTop: 6 }}>{action}</View> : null}
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  pickGrid: { flexDirection: 'row', gap: 16, alignItems: 'flex-start' },
  thumbs: { flexDirection: 'row', flexWrap: 'wrap', gap: 12 },
  thumb: { width: 128, height: 168, borderRadius: 12, borderWidth: 1, overflow: 'hidden' },
  thumbNum: { position: 'absolute', left: 6, bottom: 6, borderRadius: 6, paddingHorizontal: 6, paddingVertical: 2 },
  thumbRemove: { position: 'absolute', top: 4, right: 4 },
  thumbError: { position: 'absolute', left: 0, right: 0, bottom: 0, padding: 6 },
  addTile: { borderStyle: 'dashed', borderWidth: 1.5, alignItems: 'center', justifyContent: 'center', gap: 8, padding: 8 },
  cta: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  tipIcon: { width: 32, height: 32, borderRadius: 8, alignItems: 'center', justifyContent: 'center' },
  privacy: { flexDirection: 'row', gap: 8, borderRadius: 10, padding: 10, alignItems: 'flex-start' },
  steps: { flexDirection: 'row', alignItems: 'center', gap: 8, paddingVertical: 4 },
  stepItem: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  stepDot: { width: 22, height: 22, borderRadius: 11, borderWidth: 1, alignItems: 'center', justifyContent: 'center' },
  stepLine: { flex: 1, maxWidth: 64, height: 2, borderRadius: 1 },
  reading: { alignItems: 'center', gap: 14, paddingVertical: 40, maxWidth: 560, width: '100%', alignSelf: 'center' },
  readingThumbs: { flexDirection: 'row', justifyContent: 'center', marginBottom: 8, height: 110 },
  readingThumb: { width: 76, height: 104, borderRadius: 8, borderWidth: 2, marginHorizontal: -10 },
  readingPdf: { alignItems: 'center', justifyContent: 'center', marginHorizontal: 0 },
  pdfRow: { flexDirection: 'row', alignItems: 'center', gap: 12, borderWidth: 1, borderRadius: 12, padding: 12 },
  freeNote: { flexDirection: 'row', alignItems: 'center', gap: 10, borderRadius: 12, padding: 12, alignSelf: 'stretch', marginHorizontal: 8 },
  bar: { height: 8, borderRadius: 4, overflow: 'hidden', alignSelf: 'stretch', marginHorizontal: 24 },
  barFill: { height: '100%', borderRadius: 4 },
  done: { alignItems: 'center', gap: 12, paddingVertical: 40, maxWidth: 640, width: '100%', alignSelf: 'center' },
  doneIcon: { width: 80, height: 80, borderRadius: 40, alignItems: 'center', justifyContent: 'center' },
  skipped: { borderRadius: 12, padding: 12, gap: 4, alignSelf: 'stretch' },
  notice: { flexDirection: 'row', gap: 12, borderWidth: 1, borderRadius: 14, padding: 14 },
});
