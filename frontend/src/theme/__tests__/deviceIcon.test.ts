import { deviceKindFromBrowser, systemThemeIcon } from '../deviceIcon';

describe('System appearance icon follows the device', () => {
  it('shows a computer on desktop browsers', () => {
    expect(deviceKindFromBrowser('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36')).toBe('desktop');
    expect(deviceKindFromBrowser('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/605.1.15', 0)).toBe('desktop');
    expect(systemThemeIcon('desktop')).toBe('desktop-outline');
  });

  it('shows a phone on Android and iPhone browsers and the installed PWA', () => {
    expect(deviceKindFromBrowser('Mozilla/5.0 (Linux; Android 14; RMX3741) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36')).toBe('phone');
    expect(deviceKindFromBrowser('Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148')).toBe('phone');
    expect(systemThemeIcon('phone')).toBe('phone-portrait-outline');
  });

  it('shows a tablet on Android tablets and iPads (which report a Mac with touch)', () => {
    expect(deviceKindFromBrowser('Mozilla/5.0 (Linux; Android 13; SM-X200) AppleWebKit/537.36 Chrome/131.0 Safari/537.36')).toBe('tablet');
    expect(deviceKindFromBrowser('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/605.1.15', 5)).toBe('tablet');
    expect(systemThemeIcon('tablet')).toBe('tablet-portrait-outline');
  });
});
