import React, { useEffect } from 'react';
import { Platform, View } from 'react-native';
import { Redirect, Tabs, usePathname, type Href } from 'expo-router';
import { useLayout, useTheme } from '@/theme/ThemeProvider';
import { useAuth } from '@/store/auth';
import { useData } from '@/store/data';
import { useBadges } from '@/store/badges';
import { useAccess } from '@/store/access';
import { startSync } from '@/lib/sync';
import { AppNav } from '@/components/nav/AppNav';
import { SubscriptionBanner } from '@/components/SubscriptionBanner';
import { FloorAnnouncer } from '@/features/ops/FloorAnnouncer';
import { MenuScanBanner } from '@/features/catalog/scan/MenuScanBanner';
import { useSubscription } from '@/store/subscription';
import { ALERT_VOICE_REFRESH_MS, useAlertVoice } from '@/store/alertVoice';
import { rememberReturnPath } from '@/lib/returnTo';
import { t } from '@/i18n';

/** The page being opened, with its query (?table=…), to come back to after signing in. */
function currentPath(pathname: string): string {
  if (Platform.OS === 'web' && typeof window !== 'undefined') return `${window.location.pathname}${window.location.search}`;
  return pathname;
}

export default function AppLayout() {
  const { colors } = useTheme();
  const { isWide } = useLayout();
  const status = useAuth((s) => s.status);
  const tenantId = useAuth((s) => s.session?.tenantId);
  const isPlatform = useAuth((s) => s.session?.accountType === 'platform');
  const locked = useSubscription((s) => s.locked);
  const pathname = usePathname();

  useEffect(() => {
    if (status !== 'signedIn' || !tenantId || isPlatform) return undefined;
    // Never show a previous business's cached data after switching accounts
    if (useData.getState().tenantId && useData.getState().tenantId !== tenantId) useData.getState().reset();
    const stopSync = startSync();
    void useAccess.getState().refresh();
    void useBadges.getState().refresh();
    const badgeTimer = setInterval(() => void useBadges.getState().refresh(), 20_000);
    // Role or plan changes made by the owner / Storant reach open devices within a few minutes
    const accessTimer = setInterval(() => void useAccess.getState().refresh(), 180_000);
    // Subscription state for the banner (days left); a lapse also shows up as 402 on the next call
    const checkSubscription = () => void useSubscription.getState().refresh().catch(() => {});
    checkSubscription();
    const subscriptionTimer = setInterval(checkSubscription, 30 * 60_000);
    // The voice alerts' voice is set by Tallyko for every restaurant: a new one reaches open devices within minutes
    void useAlertVoice.getState().refresh();
    const voiceTimer = setInterval(() => void useAlertVoice.getState().refresh(), ALERT_VOICE_REFRESH_MS);
    return () => {
      stopSync();
      clearInterval(badgeTimer);
      clearInterval(accessTimer);
      clearInterval(subscriptionTimer);
      clearInterval(voiceTimer);
    };
  }, [status, tenantId, isPlatform]);

  if (status !== 'signedIn') {
    rememberReturnPath(currentPath(pathname)); // a deep link opened while signed out (ignored after a sign-out)
    return <Redirect href="/login" />;
  }
  if (isPlatform) return <Redirect href="/admin" />;
  // Subscription ended: only the renewal page. Offline bills stay in the outbox and sync after renewal.
  if (locked) return <Redirect href={'/subscription' as Href} />;

  return (
    // Floor voice alerts ("टेबल 5 का ऑर्डर तैयार है") sit over every screen of the app
    <View style={{ flex: 1 }}>
      <Tabs
        tabBar={(props) => (isWide ? <AppNav state={props.state} /> : <View><SubscriptionBanner placement="bottom" /><AppNav state={props.state} /></View>)}
        screenLayout={({ children }) => (isWide ? <View style={{ flex: 1 }}><SubscriptionBanner placement="top" />{children}</View> : children)}
        screenOptions={{
          headerShown: false,
          tabBarPosition: isWide ? 'left' : 'bottom',
          sceneStyle: { backgroundColor: colors.background },
          lazy: true,
        }}
      >
        <Tabs.Screen name="home" options={{ title: t('nav.navItems.home') }} />
        <Tabs.Screen name="pos" options={{ title: t('routes.layout.billing') }} />
        <Tabs.Screen name="orders" options={{ title: t('common.orders') }} />
        <Tabs.Screen name="tables" options={{ title: t('common.tables') }} />
        <Tabs.Screen name="online" options={{ title: t('common.online_orders') }} />
        <Tabs.Screen name="kitchen" options={{ title: t('common.kitchen') }} />
        <Tabs.Screen name="menu" options={{ title: t('common.menu_items') }} />
        <Tabs.Screen name="inventory" options={{ title: t('common.inventory') }} />
        <Tabs.Screen name="customers" options={{ title: t('common.customers') }} />
        <Tabs.Screen name="offers" options={{ title: t('common.offers_rewards') }} />
        <Tabs.Screen name="reports" options={{ title: t('common.reports') }} />
        <Tabs.Screen name="watch" options={{ title: t('common.owner_s_watch') }} />
        <Tabs.Screen name="settings" options={{ title: t('common.settings') }} />
        <Tabs.Screen name="more" options={{ title: t('common.more'), href: null }} />
      </Tabs>
      <FloorAnnouncer />
      {/* A menu scan keeps running while the owner works elsewhere */}
      <MenuScanBanner />
    </View>
  );
}
