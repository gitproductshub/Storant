/**
 * Adding the reviewed menu to the business (docs/features/010_AI_Menu_Generator.md).
 *
 * A PDF menu gives 150+ items. They are sent a few dozen at a time, so a small server answers each part quickly,
 * the screen can show "Adding 40 of 167", and a slow or dropped connection only repeats one small part. Sending
 * a part again is safe: the server skips names already on the menu (skip_duplicates), and items the lost attempt
 * had already added still count as added.
 */
import { ApiError } from '@/api/client';
import { catalogApi } from '@/api/endpoints';
import { normName } from '../utils';
import type { ImportItem } from './review';

export const IMPORT_CHUNK = 40;
/** Tries per part when the connection fails or times out */
const TRIES = 4;

export interface ImportProgress { done: number; total: number }
export interface ImportOutcome {
  created: number;
  /** Names that were already on the menu (not added again) */
  skipped: string[];
  /** Every name now on the menu from this import (added or already there), as normName keys */
  onMenu: Set<string>;
}

/** Stopped part way: `partial` says what got added before `cause`. */
export class ImportStopped extends Error {
  constructor(public partial: ImportOutcome, public cause: unknown) {
    super('Import stopped');
    this.name = 'ImportStopped';
  }
}

/** A failure worth trying again: no connection, timeout, server waking up / restarting. */
export function isConnectionProblem(e: unknown): boolean {
  return e instanceof ApiError && (e.network || e.status === 0 || e.status === 502 || e.status === 503 || e.status === 504);
}

interface Deps {
  send: (items: ImportItem[], printToKitchen: boolean) => Promise<{ created: number; skipped: string[] }>;
  wait: (ms: number) => Promise<void>;
}

const defaults: Deps = {
  send: (items, printToKitchen) => catalogApi.bulkImport(items, printToKitchen),
  wait: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
};

export async function importInChunks(
  items: ImportItem[],
  printToKitchen: boolean,
  alreadyOnMenu: Set<string>,
  onProgress: (p: ImportProgress) => void,
  deps: Deps = defaults,
): Promise<ImportOutcome> {
  const outcome: ImportOutcome = { created: 0, skipped: [], onMenu: new Set() };
  onProgress({ done: 0, total: items.length });
  for (let i = 0; i < items.length; i += IMPORT_CHUNK) {
    const part = items.slice(i, i + IMPORT_CHUNK);
    let retried = false;
    for (let attempt = 1; ; attempt++) {
      try {
        const r = await deps.send(part, printToKitchen);
        // After a retry, names the lost attempt already added come back as "skipped": they are new, not old ones
        const ours = retried ? r.skipped.filter((n) => !alreadyOnMenu.has(normName(n))) : [];
        outcome.created += r.created + ours.length;
        outcome.skipped.push(...r.skipped.filter((n) => !ours.includes(n)));
        part.forEach((it) => outcome.onMenu.add(normName(it.name)));
        break;
      } catch (e) {
        if (!isConnectionProblem(e) || attempt >= TRIES) throw new ImportStopped(outcome, e);
        retried = true;
        await deps.wait(2000 * 2 ** (attempt - 1));
      }
    }
    onProgress({ done: Math.min(i + part.length, items.length), total: items.length });
  }
  return outcome;
}
