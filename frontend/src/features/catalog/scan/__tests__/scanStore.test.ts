/// <reference types="jest" />
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
jest.mock('expo-document-picker', () => ({ getDocumentAsync: jest.fn() }));
jest.mock('expo-image-picker', () => ({}));
jest.mock('expo-image-manipulator', () => ({}));
jest.mock('@/lib/sync', () => {
  const { create } = require('zustand');
  return { useNet: create(() => ({ online: true })) };
});
jest.mock('@/api/endpoints', () => ({
  catalogApi: { startMenuScan: jest.fn(), menuScan: jest.fn(), cancelMenuScan: jest.fn(() => Promise.resolve()) },
}));

import AsyncStorage from '@react-native-async-storage/async-storage';
import { catalogApi } from '@/api/endpoints';
import { ApiError } from '@/api/client';
import type { MenuScanJob } from '@/api/types';
import { cancelMenuScan, clearMenuScan, hideMenuScanBanner, restoreMenuScan, retryMenuScan, startMenuScan, useMenuScan } from '../scanStore';

const job = (over: Partial<MenuScanJob>): MenuScanJob => ({
  id: 'j1', kind: 'pdf', label: 'menu.pdf', status: 'queued', done: 0, total: 20, items_found: 0, resumed: 0,
  text_pages: 0, ocr_pages: 0, queue_position: 0, result: null, error: null, ...over,
});
const result = { items: [{ name: 'Masala Dosa', price: 120, category: 'South Indian', variants: [], confidence: 1 }], categories: ['South Indian'], lines: [], warnings: [] };
const source = { kind: 'pdf' as const, label: 'menu.pdf', count: 1 };

const start = catalogApi.startMenuScan as jest.Mock;
const poll = catalogApi.menuScan as jest.Mock;

async function settle(rounds = 30) {
  for (let i = 0; i < rounds; i++) await jest.advanceTimersByTimeAsync(2000);
}

beforeEach(async () => {
  jest.useFakeTimers();
  start.mockReset();
  poll.mockReset();
  clearMenuScan();
  await AsyncStorage.clear();
});
afterEach(() => jest.useRealTimers());

describe('menu scan in the background', () => {
  it('follows the scan to the end without the scan screen and remembers the job', async () => {
    start.mockResolvedValueOnce(job({}));
    poll
      .mockResolvedValueOnce(job({ status: 'running', done: 10, items_found: 40 }))
      .mockResolvedValueOnce(job({ status: 'done', done: 20, items_found: 80, result }));
    startMenuScan(new FormData(), source, [], 't1');
    expect(useMenuScan.getState().phase).toBe('uploading');
    await jest.advanceTimersByTimeAsync(0);
    expect(JSON.parse((await AsyncStorage.getItem('tallyko.menuScan'))!).jobId).toBe('j1');
    await settle();
    expect(useMenuScan.getState().phase).toBe('ready');
    expect(useMenuScan.getState().result).toEqual(result);
  });

  it('uploads the same file again when the server forgot the job (restart), and carries on', async () => {
    start.mockResolvedValueOnce(job({ id: 'a' })).mockResolvedValueOnce(job({ id: 'b', resumed: 15 }));
    poll
      .mockRejectedValueOnce(new ApiError('gone', 404))
      .mockResolvedValueOnce(job({ id: 'b', status: 'done', done: 20, resumed: 15, result }));
    startMenuScan(new FormData(), source, [], 't1');
    await settle();
    expect(start).toHaveBeenCalledTimes(2);
    expect(useMenuScan.getState().phase).toBe('ready');
  });

  it('waits out a lost connection instead of failing', async () => {
    start.mockResolvedValueOnce(job({}));
    poll.mockRejectedValue(new ApiError('offline', 0, 'NETWORK', undefined, true));
    startMenuScan(new FormData(), source, [], 't1');
    await settle(40);
    expect(useMenuScan.getState().phase).toBe('reading');
    poll.mockReset();
    poll.mockResolvedValue(job({ status: 'done', done: 20, result }));
    await settle(20);
    expect(useMenuScan.getState().phase).toBe('ready');
  });

  it('stops with the reason when the server could not read it, and Retry sends the file again', async () => {
    start.mockResolvedValueOnce(job({})).mockResolvedValueOnce(job({ id: 'j2' }));
    poll
      .mockResolvedValueOnce(job({ status: 'failed', error: 'Could not read the menu.' }))
      .mockResolvedValueOnce(job({ id: 'j2', status: 'done', done: 20, result }));
    startMenuScan(new FormData(), source, [], 't1');
    await settle();
    expect(useMenuScan.getState().phase).toBe('failed');
    expect(useMenuScan.getState().canRetry).toBe(true);
    retryMenuScan();
    await settle();
    expect(start).toHaveBeenCalledTimes(2);
    expect(useMenuScan.getState().phase).toBe('ready');
  });

  it('Cancel stops the scan on the server too', async () => {
    start.mockResolvedValueOnce(job({}));
    poll.mockResolvedValue(job({ status: 'running', done: 3 }));
    startMenuScan(new FormData(), source, [], 't1');
    await settle(3);
    cancelMenuScan();
    expect(catalogApi.cancelMenuScan).toHaveBeenCalledWith('j1');
    expect(useMenuScan.getState().phase).toBe('idle');
    expect(await AsyncStorage.getItem('tallyko.menuScan')).toBeNull();
  });

  it('picks up a scan that ran while the app was closed', async () => {
    await AsyncStorage.setItem('tallyko.menuScan', JSON.stringify({ jobId: 'old', source, startedAt: 1, tenantId: 't1' }));
    poll.mockResolvedValue(job({ id: 'old', status: 'done', done: 20, result }));
    await restoreMenuScan('t1');
    await settle(3);
    expect(useMenuScan.getState().phase).toBe('ready');
  });

  it('the card can be closed: it comes back when the menu is read, and stays closed once closed after that', async () => {
    start.mockResolvedValueOnce(job({}));
    poll
      .mockResolvedValueOnce(job({ status: 'running', done: 5 }))
      .mockResolvedValueOnce(job({ status: 'done', done: 20, result }));
    startMenuScan(new FormData(), source, [], 't1');
    await jest.advanceTimersByTimeAsync(0);
    hideMenuScanBanner();
    expect(useMenuScan.getState().hidden).toBe(true);
    await settle();
    expect(useMenuScan.getState()).toMatchObject({ phase: 'ready', hidden: false }); // "your menu is ready" shows
    hideMenuScanBanner();
    expect(useMenuScan.getState()).toMatchObject({ phase: 'ready', hidden: true, result }); // still there to review

    // App reopened: the read menu is picked up again, without the card popping back up
    useMenuScan.setState({ phase: 'idle', job: null, result: null, hidden: false });
    poll.mockResolvedValue(job({ status: 'done', done: 20, result }));
    await restoreMenuScan('t1');
    await settle(3);
    expect(useMenuScan.getState()).toMatchObject({ phase: 'ready', hidden: true });
  });

  it("ignores another business's saved scan", async () => {
    await AsyncStorage.setItem('tallyko.menuScan', JSON.stringify({ jobId: 'old', source, startedAt: 1, tenantId: 'other' }));
    await restoreMenuScan('t1');
    expect(poll).not.toHaveBeenCalled();
    expect(useMenuScan.getState().phase).toBe('idle');
  });
});
