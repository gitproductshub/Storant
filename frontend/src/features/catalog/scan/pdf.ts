/**
 * PDF menus and background scans (docs/features/010_AI_Menu_Generator.md).
 *  - pickPdf / checkPdf / buildPdfForm: one PDF (≤30 MB, ≤100 pages) for POST /ai/menu/jobs.
 *  - waitForScan: polls GET /ai/menu/jobs/{id} until the menu is read, reporting progress.
 */
import { Platform } from 'react-native';
import * as DocumentPicker from 'expo-document-picker';
import { catalogApi } from '@/api/endpoints';
import { ApiError } from '@/api/client';
import type { MenuScanJob, MenuScanResult } from '@/api/types';
import { t } from '@/i18n';

export const MAX_PDF_BYTES = 30 * 1024 * 1024;
export const MAX_PDF_PAGES = 100;

export interface MenuPdf {
  uri: string;
  name: string;
  size: number | null;
  /** Web: the picked File */
  file?: Blob;
  error?: string;
}

/** Why this file can't be sent, or null when it's fine. */
export function checkPdf(name: string, mimeType: string | null | undefined, size: number | null | undefined): string | null {
  const isPdf = /\.pdf$/i.test(name) || (mimeType ?? '').toLowerCase() === 'application/pdf';
  if (!isPdf) return t('catalog.scan_pdf.not_a_pdf');
  if (size != null && size > MAX_PDF_BYTES) {
    return t('catalog.scan_pdf.too_big', { size: (size / 1024 / 1024).toFixed(1), max: MAX_PDF_BYTES / 1024 / 1024 });
  }
  return null;
}

export async function pickPdf(): Promise<MenuPdf | null> {
  const r = await DocumentPicker.getDocumentAsync({ type: 'application/pdf', copyToCacheDirectory: true, multiple: false });
  if (r.canceled || !r.assets?.length) return null;
  const a = r.assets[0]!;
  const size = a.size ?? (a.file ? a.file.size : null);
  const name = a.name || 'menu.pdf';
  const error = checkPdf(name, a.mimeType, size) ?? undefined;
  return { uri: a.uri, name, size, file: a.file, error };
}

export async function buildPdfForm(pdf: MenuPdf): Promise<FormData> {
  const form = new FormData();
  const name = /\.pdf$/i.test(pdf.name) ? pdf.name : `${pdf.name}.pdf`;
  if (Platform.OS === 'web') {
    const blob = pdf.file ?? (await (await fetch(pdf.uri)).blob());
    form.append('files', blob, name);
  } else {
    form.append('files', { uri: pdf.uri, name, type: 'application/pdf' } as any);
  }
  return form;
}

/** 0–1 for the progress bar: pages read out of all pages (a little is kept back until the result is in). */
export function scanFraction(job: Pick<MenuScanJob, 'status' | 'done' | 'total'>): number {
  if (job.status === 'done') return 1;
  if (!job.total) return 0;
  return Math.min(0.97, job.done / job.total);
}

export class ScanFailed extends Error {
  constructor(message: string, readonly expired = false) {
    super(message);
  }
}

const POLL_MS = 2000;
const MAX_POLL_FAILURES = 10; // ~20 s of a server that's restarting or a phone between networks

/**
 * Polls a scan until it is read. `onProgress` gets every update; `stopped()` returning true ends the wait
 * (the caller cancels the job). Throws ScanFailed when the server could not read the menu or forgot the job.
 */
export async function waitForScan(
  first: MenuScanJob,
  onProgress: (job: MenuScanJob) => void,
  stopped: () => boolean,
): Promise<MenuScanResult | null> {
  let job = first;
  let failures = 0;
  onProgress(job);
  while (job.status === 'queued' || job.status === 'running') {
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    if (stopped()) return null;
    try {
      job = await catalogApi.menuScan(job.id);
      failures = 0;
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) throw new ScanFailed(t('catalog.scan_pdf.scan_expired'), true);
      if (e instanceof ApiError && (e.status === 401 || e.status === 402 || e.status === 403)) throw e;
      if (++failures >= MAX_POLL_FAILURES) throw e;
      continue;
    }
    if (stopped()) return null;
    onProgress(job);
  }
  if (job.status === 'done' && job.result) return job.result;
  if (job.status === 'cancelled') return null;
  throw new ScanFailed(job.error || t('catalog.scan_pdf.could_not_read'));
}
