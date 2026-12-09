/**
 * The menu scan running in the background (docs/features/010_AI_Menu_Generator.md).
 *
 * The server reads the menu; this store follows it from anywhere in the app, so the owner can leave the scan
 * screen, use billing or any other screen, or close the app and come back. A banner on every screen
 * (MenuScanBanner) shows the progress and, when the menu is read, opens the review.
 *
 *  - The job id is remembered on the device, so reopening the app picks the scan up again.
 *  - Network gone: it waits and carries on. Server restarted (the job is gone): the same file is uploaded
 *    again by itself while the app still has it; the server continues from the pages it had already read.
 *  - Failed: Retry uploads the same file again (the server again continues where it stopped).
 */
import { create } from 'zustand';
import AsyncStorage from '@react-native-async-storage/async-storage';
import { catalogApi } from '@/api/endpoints';
import { ApiError } from '@/api/client';
import type { MenuScanJob, MenuScanResult } from '@/api/types';
import { useNet } from '@/lib/sync';
import { t } from '@/i18n';
import { ScanFailed, waitForScan } from './pdf';
import { releasePhoto, type MenuPhoto } from './photos';

export type ScanPhase = 'idle' | 'uploading' | 'reading' | 'ready' | 'failed';
export interface ScanSource { kind: 'pdf' | 'photos'; label: string; count: number }

export interface MenuScanState {
  phase: ScanPhase;
  source: ScanSource | null;
  job: MenuScanJob | null;
  result: MenuScanResult | null;
  /** Why it stopped (ApiError / ScanFailed / Error) */
  error: unknown;
  /** The app still has the file, so Retry can send it again */
  canRetry: boolean;
  startedAt: number;
  tenantId: string | null;
  /** The owner closed the banner (the scan carries on; the banner comes back when the menu is read or fails) */
  hidden: boolean;
}

const idle: MenuScanState = {
  phase: 'idle', source: null, job: null, result: null, error: null, canRetry: false, startedAt: 0, tenantId: null, hidden: false,
};
export const useMenuScan = create<MenuScanState>(() => ({ ...idle }));

const STORAGE_KEY = 'tallyko.menuScan';
/** Uploads of the same file when the server forgot the job (it restarted), before giving up */
const MAX_REUPLOADS = 3;

let form: FormData | null = null;
let ownedPhotos: MenuPhoto[] = [];
let run = 0;
/** The banner was closed after the menu was read, before the app was closed: keep it closed after reopening */
let closedWhenReady = false;

const set = (patch: Partial<MenuScanState>) => useMenuScan.setState(patch);
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

interface Saved { jobId: string; source: ScanSource | null; startedAt: number; tenantId: string | null; hidden?: boolean }

function remember(jobId: string) {
  const s = useMenuScan.getState();
  const saved: Saved = { jobId, source: s.source, startedAt: s.startedAt, tenantId: s.tenantId, hidden: s.hidden && s.phase === 'ready' };
  void AsyncStorage.setItem(STORAGE_KEY, JSON.stringify(saved)).catch(() => {});
}

function forget() {
  void AsyncStorage.removeItem(STORAGE_KEY).catch(() => {});
}

function releaseFiles() {
  ownedPhotos.forEach((p) => releasePhoto(p));
  ownedPhotos = [];
  form = null;
}

/** Photos the running scan still needs (the scan screen must not free them when it closes). */
export function scanOwnsPhoto(key: string): boolean {
  return ownedPhotos.some((p) => p.key === key);
}

/** A connection problem worth waiting out, rather than a real answer from the server. */
function isConnectionProblem(e: unknown): boolean {
  if (e instanceof ApiError) return e.network || e.status === 0 || e.status === 502 || e.status === 503 || e.status === 504;
  return false;
}

async function waitUntilOnline(id: number) {
  while (id === run && !useNet.getState().online) await sleep(3000);
}

/** Start reading a menu. The scan owns `photos` from now on (freed when the scan is cleared). */
export function startMenuScan(upload: FormData, source: ScanSource, photos: MenuPhoto[], tenantId: string | null) {
  const previous = useMenuScan.getState().job;
  if (previous && (previous.status === 'queued' || previous.status === 'running')) void catalogApi.cancelMenuScan(previous.id).catch(() => {});
  // Free the previous scan's photos, except those sent again (still on the screen)
  const keep = new Set(photos.map((p) => p.key));
  ownedPhotos.filter((p) => !keep.has(p.key)).forEach((p) => releasePhoto(p));
  form = upload;
  ownedPhotos = photos;
  closedWhenReady = false;
  useMenuScan.setState({ ...idle, phase: 'uploading', source, canRetry: true, startedAt: Date.now(), tenantId });
  void drive(++run);
}

async function drive(id: number) {
  let uploads = 0;
  let waitMs = 3000;
  for (;;) {
    if (id !== run) return;
    let job = useMenuScan.getState().job;
    try {
      if (!job) {
        if (!form) throw new ScanFailed(t('catalog.scan_pdf.scan_expired'), true);
        set({ phase: 'uploading' });
        await waitUntilOnline(id);
        if (id !== run) return;
        job = await catalogApi.startMenuScan(form);
        uploads += 1;
        if (id !== run) {
          void catalogApi.cancelMenuScan(job.id).catch(() => {});
          return;
        }
        set({ job, phase: 'reading' });
        remember(job.id);
      }
      const result = await waitForScan(job, (j) => { if (id === run) set({ job: j, phase: 'reading' }); }, () => id !== run);
      if (id !== run) return;
      if (!result) { // cancelled on the server
        useMenuScan.setState({ ...idle });
        releaseFiles();
        forget();
        return;
      }
      set({ phase: 'ready', result, hidden: closedWhenReady }); // the banner on every screen says so
      closedWhenReady = false;
      return;
    } catch (e) {
      if (id !== run) return;
      if (e instanceof ScanFailed && e.expired && form && uploads < MAX_REUPLOADS) {
        // The server restarted and forgot the job: send the file again; it continues from the pages already read
        set({ job: null });
        continue;
      }
      if (isConnectionProblem(e)) {
        // No internet / server waking up: wait and carry on (polling an existing job, or uploading again)
        set({ phase: job ? 'reading' : 'uploading' });
        await sleep(waitMs);
        waitMs = Math.min(waitMs * 2, 30_000);
        await waitUntilOnline(id);
        continue;
      }
      set({ phase: 'failed', hidden: false, error: e, canRetry: !!form, job: e instanceof ScanFailed && e.expired ? null : useMenuScan.getState().job });
      forget();
      return;
    }
  }
}

/** Send the same file again after a failure; the server continues from the pages it already read. */
export function retryMenuScan() {
  if (!form) return;
  set({ phase: 'uploading', job: null, error: null, result: null });
  void drive(++run);
}

/** Stop reading (frees the server too: a 100-page PDF would otherwise keep it busy). */
export function cancelMenuScan() {
  const job = useMenuScan.getState().job;
  run += 1;
  if (job && (job.status === 'queued' || job.status === 'running')) void catalogApi.cancelMenuScan(job.id).catch(() => {});
  useMenuScan.setState({ ...idle });
  releaseFiles();
  forget();
}

/** Close the banner. A scan still reading carries on (the banner returns when it's done); a read menu stays ready
 * to review from the scan screen (Menu → Scan menu), also after the app is reopened. */
export function hideMenuScanBanner() {
  set({ hidden: true });
  const job = useMenuScan.getState().job;
  if (job) remember(job.id);
}

/** The menu was imported (or the owner started over): forget the scan. */
export function clearMenuScan() {
  run += 1;
  useMenuScan.setState({ ...idle });
  releaseFiles();
  forget();
}

/** After the app opens: pick up a scan that was running (or finished) while the app was closed. */
export async function restoreMenuScan(tenantId: string) {
  if (useMenuScan.getState().phase !== 'idle') return;
  let saved: Saved | null = null;
  try {
    const raw = await AsyncStorage.getItem(STORAGE_KEY);
    saved = raw ? (JSON.parse(raw) as Saved) : null;
  } catch {
    saved = null;
  }
  if (!saved?.jobId) return;
  if (saved.tenantId && saved.tenantId !== tenantId) {
    forget(); // another business's scan
    return;
  }
  const id = ++run;
  let job: MenuScanJob | null = null;
  for (let attempt = 0; attempt < 20 && id === run; attempt++) {
    try {
      job = await catalogApi.menuScan(saved.jobId);
      break;
    } catch (e) {
      if (!isConnectionProblem(e)) { // expired (server restarted / 6 h passed) or not allowed: nothing to show
        forget();
        return;
      }
      await sleep(3000);
      await waitUntilOnline(id);
    }
  }
  if (!job || id !== run) return;
  useMenuScan.setState({ ...idle, source: saved.source, startedAt: saved.startedAt, tenantId, job, phase: 'reading' });
  closedWhenReady = !!saved.hidden;
  void drive(id);
}

/** For the banner and the scan screen: "page 3 of 20" style progress text. */
export function scanStage(state: Pick<MenuScanState, 'phase' | 'job'>): string {
  const job = state.job;
  if (state.phase === 'uploading' || !job) return t('catalog.scan_pdf.uploading');
  if (job.status === 'queued' && job.queue_position > 0) return t('catalog.scan_pdf.waiting_in_line', { n: job.queue_position });
  if (job.stage === 'checking' && job.done === 0) return t('catalog.scan_check.checking');
  if (job.total > 1) return t('catalog.scan_pdf.reading_page_of', { page: Math.min(job.done + 1, job.total), total: job.total });
  return t('catalog.scan_pdf.reading_names_and_prices');
}
