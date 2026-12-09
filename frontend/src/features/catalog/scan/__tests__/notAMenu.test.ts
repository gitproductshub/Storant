/// <reference types="jest" />
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
jest.mock('expo-document-picker', () => ({ getDocumentAsync: jest.fn() }));
jest.mock('@/api/endpoints', () => ({ catalogApi: { menuScan: jest.fn() } }));

import { catalogApi } from '@/api/endpoints';
import { ApiError } from '@/api/client';
import type { MenuScanJob } from '@/api/types';
import { ScanFailed, notAMenu, notAMenuText, waitForScan } from '../pdf';
import { scanStage } from '../scanStore';
import { groupByCategory } from '../review';

const job = (over: Partial<MenuScanJob>): MenuScanJob => ({
  id: 'j1', kind: 'photos', label: '1 photo(s)', status: 'running', done: 0, total: 1, items_found: 0,
  text_pages: 0, ocr_pages: 0, queue_position: 0, result: null, error: null, ...over,
});

describe('a photo that is not a menu', () => {
  const menuScan = catalogApi.menuScan as jest.Mock;
  beforeEach(() => menuScan.mockReset());

  it('stops the wait with the reason and the photo', async () => {
    menuScan.mockResolvedValueOnce(job({
      status: 'failed', error: 'Photo 2 looks like a screenshot', error_code: 'NOT_A_MENU', error_reason: 'screen', error_page: 2,
    }));
    const err = await waitForScan(job({ status: 'queued' }), () => {}, () => false).catch((e) => e);
    expect(err).toBeInstanceOf(ScanFailed);
    expect(notAMenu(err)).toEqual({ reason: 'screen', page: 2 });
  });

  it('is asked for again quickly at first, so the refusal shows within a second or two', async () => {
    jest.useFakeTimers();
    try {
      menuScan.mockResolvedValue(job({ status: 'failed', error_code: 'NOT_A_MENU', error_reason: 'no_text', error_page: 1 }));
      const waiting = waitForScan(job({ status: 'queued' }), () => {}, () => false).catch((e) => e);
      await jest.advanceTimersByTimeAsync(700);
      expect(menuScan).toHaveBeenCalledTimes(1);
      expect(notAMenu(await waiting)?.reason).toBe('no_text');
    } finally {
      jest.useRealTimers();
    }
  });

  it('says what is wrong in the owner\'s words, naming the photo when there are several', () => {
    expect(notAMenuText({ reason: 'screen', page: 1 }, false)).toMatch(/screenshot/);
    expect(notAMenuText({ reason: 'screen', page: 2 }, false, 3)).toMatch(/^Photo 2 /);
    expect(notAMenuText({ reason: 'no_text', page: 1 }, false)).toMatch(/no menu writing/);
    expect(notAMenuText({ reason: 'document', page: 1 }, true)).toMatch(/^This PDF/);
  });

  it('understands the older single-request answer and ignores other failures', () => {
    expect(notAMenu(new ApiError('x', 422, 'NOT_A_MENU', { reason: 'document', page: 1 }))).toEqual({ reason: 'document', page: 1 });
    expect(notAMenu(new ScanFailed('Could not read the menu.'))).toBeNull();
    expect(notAMenu(new ApiError('x', 400, 'ERROR'))).toBeNull();
  });

  it('shows "checking" while the sample is read', () => {
    expect(scanStage({ phase: 'reading', job: job({ stage: 'checking' }) })).toMatch(/Checking/);
    expect(scanStage({ phase: 'reading', job: job({ stage: 'reading' }) })).toMatch(/Reading names/);
  });
});

describe('review grouped by category', () => {
  it('keeps each category together, in the order categories first appear, uncategorised last', () => {
    const rows = [
      { name: 'Tomato Soup', category: 'Soups' }, { name: 'Butter Naan', category: 'Breads' },
      { name: 'Mystery', category: '' }, { name: 'Manchow Soup', category: 'SOUPS' }, { name: 'Roti', category: 'Breads' },
    ];
    expect(groupByCategory(rows).map((r) => r.name)).toEqual(['Tomato Soup', 'Manchow Soup', 'Butter Naan', 'Roti', 'Mystery']);
  });
});
