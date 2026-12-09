/**
 * A small card on every screen while a menu scan runs in the background (scanStore.ts): progress, then
 * "Your menu is ready · Review & add", or why it stopped with Retry. Hidden on the scan screen itself.
 * X closes it: a scan still reading carries on (the card returns when it's done); a read menu stays ready to
 * review from Menu → Scan menu; a failed scan is dropped.
 */
import React, { useEffect } from 'react';
import { ActivityIndicator, StyleSheet, View } from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { router, usePathname, type Href } from 'expo-router';
import { Button, IconButton, Text } from '@/components/ui';
import { useLayout, useTheme } from '@/theme/ThemeProvider';
import { errorMessage } from '@/api/client';
import { can, useAuth, useRole } from '@/store/auth';
import { t } from '@/i18n';
import { cancelMenuScan, clearMenuScan, hideMenuScanBanner, restoreMenuScan, retryMenuScan, scanStage, useMenuScan } from './scanStore';
import { notAMenu, notAMenuText } from './pdf';

export const SCAN_ROUTE = '/menu/scan';

export function MenuScanBanner() {
  const role = useRole();
  const tenantId = useAuth((s) => s.session?.tenantId);
  const allowed = can(role, 'manage');

  // A scan that ran (or finished) while the app was closed
  useEffect(() => {
    if (allowed && tenantId) void restoreMenuScan(tenantId);
  }, [allowed, tenantId]);

  const pathname = usePathname();
  const phase = useMenuScan((s) => s.phase);
  const hidden = useMenuScan((s) => s.hidden);
  if (!allowed || phase === 'idle' || hidden || pathname.startsWith(SCAN_ROUTE)) return null;
  return <Banner />;
}

function Banner() {
  const { colors, radius, shadow } = useTheme();
  const { isWide } = useLayout();
  const { phase, job, result, error, canRetry, source } = useMenuScan();
  const open = () => router.push(SCAN_ROUTE as Href);

  const working = phase === 'uploading' || phase === 'reading';
  const notMenu = phase === 'failed' ? notAMenu(error) : null;
  const tone = phase === 'failed' ? colors.danger : phase === 'ready' ? colors.successText : colors.primary;
  const title = working
    ? t('catalog.scan_bg.reading_title', { name: source?.label ?? '' })
    : phase === 'ready'
      ? t('catalog.scan_bg.ready_title')
      : notMenu ? t('catalog.scan_check.not_a_menu_title') : t('catalog.scan_bg.failed_title');
  const detail = working
    ? `${scanStage({ phase, job })}${job ? ` · ${t('catalog.scan_pdf.items_found', { n: job.items_found })}` : ''}`
    : phase === 'ready' && result
      ? t('catalog.scan_bg.ready_detail', { items: result.items.length, categories: result.categories.length })
      : notMenu
        ? notAMenuText(notMenu, source?.kind === 'pdf', source?.count ?? 1)
        : errorMessage(error, t('catalog.scan_pdf.could_not_read'));
  const progress = working && job && job.total ? Math.min(0.97, job.done / job.total) : null;

  return (
    <View pointerEvents="box-none" style={[styles.wrap, isWide ? styles.wrapWide : styles.wrapPhone]}>
      <View
        style={[styles.card, shadow(3), { backgroundColor: colors.surface, borderColor: tone, borderRadius: radius.lg }]}
        accessibilityLiveRegion="polite"
        testID="menu-scan-banner"
      >
        <View style={styles.row}>
          {working ? <ActivityIndicator size="small" color={tone} /> : (
            <Ionicons name={phase === 'ready' ? 'checkmark-circle' : 'alert-circle'} size={20} color={tone} />
          )}
          <View style={{ flex: 1, minWidth: 0 }}>
            <Text variant="smallStrong" numberOfLines={1}>{title}</Text>
            <Text variant="small" tone="muted" numberOfLines={2}>{detail}</Text>
          </View>
          <IconButton
            icon="close"
            size="sm"
            variant="ghost"
            accessibilityLabel={phase === 'failed' ? t('catalog.scan_bg.dismiss') : t('catalog.scan_bg.hide')}
            onPress={phase === 'failed' ? clearMenuScan : hideMenuScanBanner}
            testID="menu-scan-banner-close"
          />
        </View>
        {progress != null ? (
          <View style={[styles.bar, { backgroundColor: colors.surfaceSunken }]}>
            <View style={[styles.barFill, { width: `${Math.max(3, Math.round(progress * 100))}%`, backgroundColor: tone }]} />
          </View>
        ) : null}
        <View style={[styles.row, { justifyContent: 'flex-end' }]}>
          {working ? (
            <>
              <Button title={t('common.cancel')} size="sm" variant="ghost" onPress={cancelMenuScan} />
              <Button title={t('catalog.scan_bg.view')} size="sm" variant="secondary" onPress={open} />
            </>
          ) : phase === 'ready' ? (
            <Button title={t('catalog.scan_bg.review')} size="sm" icon="list-outline" onPress={open} testID="menu-scan-review" />
          ) : (
            <>
              <Button title={t('catalog.scan_bg.view')} size="sm" variant="ghost" onPress={open} />
              {canRetry && !notMenu ? <Button title={t('common.try_again')} size="sm" icon="refresh" onPress={retryMenuScan} /> : null}
            </>
          )}
        </View>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  wrap: { position: 'absolute', zIndex: 60 },
  wrapWide: { right: 16, bottom: 16, width: 360 },
  wrapPhone: { left: 12, right: 12, bottom: 84 },
  card: { borderWidth: 1, padding: 12, gap: 8 },
  row: { flexDirection: 'row', alignItems: 'center', gap: 10 },
  bar: { height: 5, borderRadius: 3, overflow: 'hidden' },
  barFill: { height: '100%', borderRadius: 3 },
});
