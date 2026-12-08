/// <reference types="jest" />
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
jest.mock('expo-document-picker', () => ({ getDocumentAsync: jest.fn() }));
jest.mock('@/api/endpoints', () => ({ catalogApi: { menuScan: jest.fn() } }));

import { catalogApi } from '@/api/endpoints';
import { ApiError } from '@/api/client';
import type { MenuScanJob } from '@/api/types';
import { MAX_PDF_BYTES, ScanFailed, checkPdf, scanFraction, waitForScan } from '../pdf';

const job = (over: Partial<MenuScanJob>): MenuScanJob => ({
  id: 'j1', kind: 'pdf', label: 'menu.pdf', status: 'queued', done: 0, total: 3, items_found: 0,
  text_pages: 0, ocr_pages: 0, queue_position: 0, result: null, error: null, ...over,
});
const result = { items: [{ name: 'Veg Pizza', price: 179, category: 'Pizza', variants: [], confidence: 1 }], categories: ['Pizza'], lines: [], warnings: [] };

describe('PDF menu checks', () => {
  it('accepts a PDF by name or type and refuses other files', () => {
    expect(checkPdf('menu.pdf', null, 1000)).toBeNull();
    expect(checkPdf('menu', 'application/pdf', 1000)).toBeNull();
    expect(checkPdf('menu.jpg', 'image/jpeg', 1000)).not.toBeNull();
  });

  it('refuses a PDF over the size limit', () => {
    expect(checkPdf('menu.pdf', 'application/pdf', MAX_PDF_BYTES + 1)).not.toBeNull();
    expect(checkPdf('menu.pdf', 'application/pdf', MAX_PDF_BYTES)).toBeNull();
  });
});

describe('scan progress', () => {
  it('follows pages read and only reaches 100% when done', () => {
    expect(scanFraction(job({ done: 0, total: 4 }))).toBe(0);
    expect(scanFraction(job({ status: 'running', done: 2, total: 4 }))).toBe(0.5);
    expect(scanFraction(job({ status: 'running', done: 4, total: 4 }))).toBeLessThan(1);
    expect(scanFraction(job({ status: 'done', done: 4, total: 4 }))).toBe(1);
  });
});

describe('waiting for a background scan', () => {
  const menuScan = catalogApi.menuScan as jest.Mock;
  beforeEach(() => {
    jest.useFakeTimers();
    menuScan.mockReset();
  });
  afterEach(() => jest.useRealTimers());

  async function run(promise: Promise<unknown>) {
    for (let i = 0; i < 40; i++) await jest.advanceTimersByTimeAsync(2000);
    return promise;
  }

  it('polls until the menu is read and reports every step', async () => {
    menuScan
      .mockResolvedValueOnce(job({ status: 'running', done: 1 }))
      .mockResolvedValueOnce(job({ status: 'running', done: 2 }))
      .mockResolvedValueOnce(job({ status: 'done', done: 3, result }));
    const seen: number[] = [];
    const out = await run(waitForScan(job({}), (j) => seen.push(j.done), () => false));
    expect(out).toEqual(result);
    expect(seen).toEqual([0, 1, 2, 3]);
  });

  it('rides out a few failed polls (server restarting, network switch)', async () => {
    menuScan
      .mockRejectedValueOnce(new ApiError('down', 0, 'NETWORK', undefined, true))
      .mockRejectedValueOnce(new ApiError('bad gateway', 502))
      .mockResolvedValueOnce(job({ status: 'done', done: 3, result }));
    await expect(run(waitForScan(job({}), () => {}, () => false))).resolves.toEqual(result);
  });

  it('tells the user to upload again when the server forgot the scan', async () => {
    menuScan.mockRejectedValueOnce(new ApiError('gone', 404));
    const p = waitForScan(job({}), () => {}, () => false);
    const check = expect(p).rejects.toMatchObject({ expired: true });
    await run(p.catch(() => {}));
    await check;
  });

  it('shows the server message when reading failed', async () => {
    menuScan.mockResolvedValueOnce(job({ status: 'failed', error: 'Could not read the menu.' }));
    const p = waitForScan(job({}), () => {}, () => false);
    const check = expect(p).rejects.toBeInstanceOf(ScanFailed);
    await run(p.catch(() => {}));
    await check;
  });

  it('stops quietly when the user cancels', async () => {
    let stop = false;
    menuScan.mockImplementation(async () => { stop = true; return job({ status: 'running', done: 1 }); });
    await expect(run(waitForScan(job({}), () => {}, () => stop))).resolves.toBeNull();
  });
});
