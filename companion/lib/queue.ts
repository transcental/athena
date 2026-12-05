// The upload queue's decisions, without React Native (uploads.ts supplies the file system, the network
// and storage), so they run under `node --test`.

import { ApiError, parseError } from './errors.ts';

export type QueueItem = {
  key: string;
  /** File name inside the queue folder (documents/outbox). Never an absolute path: see migrateItems. */
  file: string;
  mimeType: string;
  addedAt: number;
  state: 'waiting' | 'sending' | 'failed';
  error?: string;
};

/** How many times an upload waits and tries again when the hub is busy with another from this device. */
export const RETRIES_WHEN_BUSY = 5;
/** Seconds to wait on `one_at_a_time` when the hub sends no Retry-After. */
export const DEFAULT_BUSY_WAIT = 2;
// Codes that won't change on retry: the item stays as "failed" until it's removed
export const PERMANENT = new Set(['too_large', 'unsupported_type', 'unreadable_image', 'too_many_pixels', 'http_400']);

/** The last path component of a file:// URI or path, without a query. */
export function fileName(uri: string): string {
  const path = uri.split(/[?#]/)[0] ?? '';
  const last = path.split('/').filter(Boolean).pop() ?? '';
  try {
    return decodeURIComponent(last);
  } catch {
    return last;
  }
}

/**
 * Reads what was stored. Older items kept an absolute `uri`, but the iOS app container's path
 * changes with every update (TestFlight build), so only the file name is kept now and the path is rebuilt
 * from the current documents folder. An upload that was running when the app died is simply sent again
 * (same key).
 */
export function migrateItems(raw: unknown): QueueItem[] {
  if (!Array.isArray(raw)) return [];
  const out: QueueItem[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== 'object') continue;
    const old = entry as Partial<QueueItem> & { uri?: unknown };
    const file = typeof old.file === 'string' && old.file ? old.file : typeof old.uri === 'string' ? fileName(old.uri) : '';
    if (typeof old.key !== 'string' || !file) continue;
    const state = old.state === 'failed' ? 'failed' : 'waiting';
    const item: QueueItem = {
      key: old.key,
      file,
      mimeType: typeof old.mimeType === 'string' ? old.mimeType : 'application/octet-stream',
      addedAt: typeof old.addedAt === 'number' ? old.addedAt : Date.now(),
      state,
    };
    if (typeof old.error === 'string') item.error = old.error;
    out.push(item);
  }
  return out;
}

export type UploadResult = { status: number; body: string; headers?: Record<string, string> };

export interface SendDeps {
  /** One POST /v1/photos with the item's Idempotency-Key. Throw an ApiError to fail with that code. */
  upload(item: QueueItem): Promise<UploadResult>;
  sleep(ms: number): Promise<void>;
  /** The hub said the token is gone (401): forget the pairing. */
  unauthorized(): Promise<void>;
}

/** Sends one item, waiting and retrying (same key) while the hub is busy with another upload from this phone. */
export async function sendItem(item: QueueItem, deps: SendDeps): Promise<void> {
  for (let attempt = 0; ; attempt++) {
    let result: UploadResult;
    try {
      result = await deps.upload(item);
    } catch (e) {
      throw e instanceof ApiError ? e : new ApiError(0, 'network');
    }
    if (result.status >= 200 && result.status < 300) return;
    const error = parseError(result.status, result.body, result.headers);
    if (result.status === 401) {
      await deps.unauthorized();
      throw error;
    }
    // The hub takes one upload per device at a time (the iOS extension may be sending too)
    if (error.code === 'one_at_a_time' && attempt < RETRIES_WHEN_BUSY) {
      await deps.sleep((error.retryAfter ?? DEFAULT_BUSY_WAIT) * 1000);
      continue;
    }
    throw error;
  }
}

export interface QueueOps {
  /** The next item to send (the first waiting one), if any. */
  next(): QueueItem | undefined;
  update(key: string, patch: Partial<QueueItem>): void;
  /** The hub has it: delete the file and drop the item. */
  sent(item: QueueItem): void;
  persist(): Promise<void>;
  send(item: QueueItem): Promise<void>;
}

/**
 * Sends waiting items one at a time. A permanent failure marks that item "failed" and moves on; anything
 * else (network trouble, limits, a revoked token) leaves it waiting and stops, to try again later.
 */
export async function drainQueue(ops: QueueOps): Promise<{ sent: number; stoppedBy?: string }> {
  let sent = 0;
  for (;;) {
    const item = ops.next();
    if (!item) return { sent };
    ops.update(item.key, { state: 'sending', error: undefined });
    try {
      await ops.send(item);
    } catch (e) {
      const code = e instanceof ApiError ? e.code : 'network';
      if (PERMANENT.has(code)) {
        ops.update(item.key, { state: 'failed', error: code });
        await ops.persist();
        continue;
      }
      ops.update(item.key, { state: 'waiting', error: code });
      await ops.persist();
      return { sent, stoppedBy: code };
    }
    ops.sent(item);
    sent++;
    await ops.persist();
  }
}
