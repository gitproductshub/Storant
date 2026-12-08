/// <reference types="jest" />
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
import { scanTimeoutMs } from '@/api/endpoints';

describe('menu photo scan time limit', () => {
  it('gives each photo its own 90 s on top of a minute for the upload', () => {
    expect(scanTimeoutMs(1)).toBe(150_000);
    expect(scanTimeoutMs(3)).toBe(330_000);
    expect(scanTimeoutMs(5)).toBe(510_000);
  });

  it('never goes below one photo or above five', () => {
    expect(scanTimeoutMs(0)).toBe(150_000);
    expect(scanTimeoutMs(NaN)).toBe(150_000);
    expect(scanTimeoutMs(9)).toBe(510_000);
  });
});
