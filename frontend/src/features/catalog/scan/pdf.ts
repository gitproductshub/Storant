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
  constructor(
    message: string,
    readonly expired = false,
    /** NOT_A_MENU when the server refused the photo / PDF as not a menu */
    readonly code: string | null = null,
    readonly reason: string | null = null,
    /** Which photo (1-based) */
    readonly page: number | null = null,
  ) {
    super(message);
  }
}

export interface NotAMenu { reason: 'no_text' | 'screen' | 'document'; page: number | null }

/** The scan stopped because a photo (or the PDF) isn't a menu: why, and which photo. Null for any other failure. */
export function notAMenu(e: unknown): NotAMenu | null {
  let reason: string | null | undefined;
  let page: number | null | undefined;
  if (e instanceof ScanFailed && e.code === 'NOT_A_MENU') {
    reason = e.reason;
    page = e.page;
  } else if (e instanceof ApiError && e.code === 'NOT_A_MENU') { // older single-request endpoint
    const d = (e.details ?? {}) as { reason?: string; page?: number };
    reason = d.reason;
    page = d.page;
  } else {
    return null;
  }
  const known = reason === 'no_text' || reason === 'screen' ? reason : 'document';
  return { reason: known, page: page ?? null };
}

/** "This looks like a screenshot of an app, not a menu…" in the owner's language. */
export function notAMenuText(info: NotAMenu, isPdf: boolean, photoCount = 1): string {
  if (isPdf) return t(`catalog.scan_check.pdf_${info.reason}`);
  if (photoCount > 1 && info.page) return t(`catalog.scan_check.photo_n_${info.reason}`, { n: info.page });
  return t(`catalog.scan_check.photo_${info.reason}`);
}

/** Polls quickly at first, so a photo that isn't a menu is reported within a second or two. */
const FIRST_POLLS_MS = [700, 700, 1000, 1000, 1500];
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
  let polls = 0;
  onProgress(job);
  while (job.status === 'queued' || job.status === 'running') {
    await new Promise((resolve) => setTimeout(resolve, FIRST_POLLS_MS[polls++] ?? POLL_MS));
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
  throw new ScanFailed(job.error || t('catalog.scan_pdf.could_not_read'), false, job.error_code ?? null, job.error_reason ?? null, job.error_page ?? null);
}
