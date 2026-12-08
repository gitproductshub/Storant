/// <reference types="jest" />
jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));
jest.mock('@/api/endpoints', () => ({ catalogApi: { bulkImport: jest.fn() } }));

import { ApiError } from '@/api/client';
import { IMPORT_CHUNK, ImportStopped, importInChunks } from '../importItems';
import type { ImportItem } from '../review';

const item = (n: number): ImportItem => ({ name: `Dish ${n}`, price: 100 + n, category: 'Starters', variants: [], tax_rate: null, is_veg: null });
const menu = Array.from({ length: 167 }, (_, i) => item(i));
const timeout = () => new ApiError('timed out', 0, 'TIMEOUT', undefined, true);
const wait = jest.fn(() => Promise.resolve());

describe('adding a scanned menu', () => {
  it('sends a few dozen items at a time and reports progress', async () => {
    const send = jest.fn((items: ImportItem[]) => Promise.resolve({ created: items.length, skipped: [] as string[] }));
    const progress: number[] = [];
    const out = await importInChunks(menu, true, new Set(), (p) => progress.push(p.done), { send, wait });
    expect(send).toHaveBeenCalledTimes(Math.ceil(167 / IMPORT_CHUNK));
    expect(out.created).toBe(167);
    expect(progress[0]).toBe(0);
    expect(progress[progress.length - 1]).toBe(167);
  });

  it('a timed-out part is sent again; items the lost try had added still count as added', async () => {
    let calls = 0;
    const send = jest.fn((items: ImportItem[]) => {
      calls += 1;
      if (calls === 2) return Promise.reject(timeout()); // the server added them, but the answer never came
      if (calls === 3) return Promise.resolve({ created: 0, skipped: items.map((i) => i.name) });
      return Promise.resolve({ created: items.length, skipped: [] as string[] });
    });
    const out = await importInChunks(menu.slice(0, 80), true, new Set(['dish 0']), () => {}, { send, wait });
    expect(out.created).toBe(80);
    expect(out.skipped).toEqual([]);
  });

  it('names already on the menu are reported as skipped', async () => {
    const send = jest.fn((items: ImportItem[]) => Promise.resolve({ created: items.length - 1, skipped: [items[0]!.name] }));
    const out = await importInChunks(menu.slice(0, 10), true, new Set(['dish 0']), () => {}, { send, wait });
    expect(out).toMatchObject({ created: 9, skipped: ['Dish 0'] });
  });

  it('stops after a few tries and says how much got added', async () => {
    let calls = 0;
    const send = jest.fn((items: ImportItem[]) => {
      calls += 1;
      return calls === 1 ? Promise.resolve({ created: items.length, skipped: [] as string[] }) : Promise.reject(timeout());
    });
    const err = await importInChunks(menu, true, new Set(), () => {}, { send, wait }).catch((e) => e);
    expect(err).toBeInstanceOf(ImportStopped);
    expect(err.partial.created).toBe(IMPORT_CHUNK);
    expect(err.partial.onMenu.has('dish 0')).toBe(true);
    expect(err.partial.onMenu.has(`dish ${IMPORT_CHUNK}`)).toBe(false);
  });

  it('a refusal (bad data) is not retried', async () => {
    const send = jest.fn(() => Promise.reject(new ApiError('Price too high', 422)));
    await expect(importInChunks(menu, true, new Set(), () => {}, { send, wait })).rejects.toBeInstanceOf(ImportStopped);
    expect(send).toHaveBeenCalledTimes(1);
  });
});
