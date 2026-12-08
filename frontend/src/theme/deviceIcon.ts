import { Dimensions, Platform } from 'react-native';

export type DeviceKind = 'phone' | 'tablet' | 'desktop';

/** Works out the kind of device from a browser's user agent and touch points (pure, for tests). */
export function deviceKindFromBrowser(userAgent: string, maxTouchPoints = 0): DeviceKind {
  const ua = userAgent || '';
  if (/iPad|Tablet|PlayBook|Silk/i.test(ua) || (/Android/i.test(ua) && !/Mobile/i.test(ua))) return 'tablet';
  // iPadOS reports itself as a Mac; a touch screen gives it away
  if (/Macintosh/i.test(ua) && maxTouchPoints > 1) return 'tablet';
  if (/Mobi|iPhone|iPod|Android|Windows Phone/i.test(ua)) return 'phone';
  return 'desktop';
}

/** The device this app runs on: a phone, a tablet or a computer. Fixed for the session. */
let cached: DeviceKind | null = null;
export function deviceKind(): DeviceKind {
  if (cached) return cached;
  if (Platform.OS === 'web') {
    const nav = typeof navigator !== 'undefined' ? navigator : undefined;
    cached = deviceKindFromBrowser(nav?.userAgent ?? '', nav?.maxTouchPoints ?? 0);
  } else {
    const { width, height } = Dimensions.get('screen');
    cached = Math.min(width, height) >= 600 ? 'tablet' : 'phone';
  }
  return cached;
}

/** Icon for the "System" appearance choice: the device it follows (computer, phone or tablet). */
export function systemThemeIcon(kind: DeviceKind = deviceKind()): 'desktop-outline' | 'phone-portrait-outline' | 'tablet-portrait-outline' {
  if (kind === 'phone') return 'phone-portrait-outline';
  if (kind === 'tablet') return 'tablet-portrait-outline';
  return 'desktop-outline';
}
