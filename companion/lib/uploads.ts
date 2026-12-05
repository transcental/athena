import AsyncStorage from '@react-native-async-storage/async-storage';
import { randomUUID } from 'expo-crypto';
import { Directory, File, Paths, UploadType } from 'expo-file-system';
import { useSyncExternalStore } from 'react';

import { ApiError, authHeader, errorFrom } from './api';
import { API_BASE } from './config';
import { getSession, onSignOut } from './session';

// Photos wait here until the hub has them. Each keeps the Idempotency-Key it was given when it was picked,
// so a retry after a lost response can't put the same photo on the frame twice.
export type QueueItem = {
  key: string;
  uri: string;
  mimeType: string;
  addedAt: number;
  state: 'waiting' | 'sending' | 'failed';
  error?: string;
};
export type QueueState = { items: QueueItem[]; progress: Record<string, number>; sent: number; running: boolean };

const STORAGE = 'athena.queue';
const RETRIES_WHEN_BUSY = 5;
const MIME: Record<string, string> = {
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  heic: 'image/heic',
  heif: 'image/heif',
  png: 'image/png',
  webp: 'image/webp',
  avif: 'image/avif',
};
// Codes that won't change on retry: the item stays as "failed" until it's removed
const PERMANENT = new Set(['too_large', 'unsupported_type', 'unreadable_image', 'too_many_pixels', 'http_400']);

let state: QueueState = { items: [], progress: {}, sent: 0, running: false };
let loaded: Promise<void> | null = null;
const listeners = new Set<() => void>();

function emit(next: Partial<QueueState>) {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}

export function useQueue(): QueueState {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => state,
  );
}

function queueDir(): Directory {
  const dir = new Directory(Paths.document, 'outbox');
  if (!dir.exists) dir.create({ intermediates: true, idempotent: true });
  return dir;
}

async function persist() {
  await AsyncStorage.setItem(STORAGE, JSON.stringify(state.items));
}

function load(): Promise<void> {
  loaded ??= (async () => {
    const raw = await AsyncStorage.getItem(STORAGE);
    const items = raw ? (JSON.parse(raw) as QueueItem[]) : [];
    // An upload that was running when the app died is simply sent again (same key)
    emit({ items: items.map((i) => (i.state === 'sending' ? { ...i, state: 'waiting' } : i)) });
  })();
  return loaded;
}

function update(key: string, patch: Partial<QueueItem>) {
  emit({ items: state.items.map((i) => (i.key === key ? { ...i, ...patch } : i)) });
}

export function mimeFor(uri: string, given?: string | null): string {
  if (given && given.startsWith('image/')) return given;
  const ext = uri.split('?')[0]?.split('.').pop()?.toLowerCase() ?? '';
  return MIME[ext] ?? 'application/octet-stream';
}

/**
 * Takes photos from the picker or the share sheet into the queue and starts sending.
 * Files are moved (or copied, if they can't be moved) into documents/outbox so a retry tomorrow still has them.
 */
export async function enqueue(photos: { uri: string; mimeType?: string | null }[]): Promise<string[]> {
  await load();
  const dir = queueDir();
  const keys: string[] = [];
  const added: QueueItem[] = [];
  for (const photo of photos) {
    const key = randomUUID();
    const source = new File(photo.uri);
    const ext = source.extension || '.jpg';
    const dest = new File(dir, `${key}${ext.startsWith('.') ? ext : `.${ext}`}`);
    try {
      await source.move(dest);
    } catch {
      await source.copy(dest);
    }
    added.push({ key, uri: dest.uri, mimeType: mimeFor(photo.uri, photo.mimeType), addedAt: Date.now(), state: 'waiting' });
    keys.push(key);
  }
  emit({ items: [...state.items, ...added] });
  await persist();
  void processQueue();
  return keys;
}

export async function remove(key: string) {
  const item = state.items.find((i) => i.key === key);
  if (!item || item.state === 'sending') return;
  try {
    new File(item.uri).delete();
  } catch {
    // Already gone
  }
  emit({ items: state.items.filter((i) => i.key !== key) });
  await persist();
}

/** Puts failed items back in line and sends everything that's waiting. */
export async function retryAll() {
  await load();
  emit({ items: state.items.map((i) => (i.state === 'failed' ? { ...i, state: 'waiting', error: undefined } : i)) });
  await persist();
  await processQueue();
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function send(item: QueueItem): Promise<void> {
  const file = new File(item.uri);
  if (!file.exists) throw new ApiError(0, 'unreadable_image');
  for (let attempt = 0; ; attempt++) {
    let result;
    try {
      result = await file.upload(`${API_BASE}/v1/photos`, {
        uploadType: UploadType.BINARY_CONTENT,
        headers: { ...authHeader(), 'Content-Type': item.mimeType, 'Idempotency-Key': item.key },
        onProgress: ({ bytesSent, totalBytes }) => {
          if (totalBytes > 0) emit({ progress: { ...state.progress, [item.key]: bytesSent / totalBytes } });
        },
      });
    } catch {
      throw new ApiError(0, 'network');
    }
    if (result.status >= 200 && result.status < 300) return;
    const error = await errorFrom(result.status, result.body, result.headers);
    // The hub takes one upload per device at a time (the iOS extension may be sending too)
    if (error.code === 'one_at_a_time' && attempt < RETRIES_WHEN_BUSY) {
      await sleep((error.retryAfter ?? 2) * 1000);
      continue;
    }
    throw error;
  }
}

/** Sends waiting photos one at a time. Safe to call often: only one loop runs. */
export async function processQueue(): Promise<void> {
  await load();
  if (state.running || getSession().status !== 'paired') return;
  emit({ running: true });
  try {
    for (;;) {
      const item = state.items.find((i) => i.state === 'waiting');
      if (!item) break;
      update(item.key, { state: 'sending', error: undefined });
      try {
        await send(item);
        try {
          new File(item.uri).delete();
        } catch {
          // Already gone
        }
        emit({ items: state.items.filter((i) => i.key !== item.key), sent: state.sent + 1 });
        await persist();
      } catch (e) {
        const code = e instanceof ApiError ? e.code : 'network';
        if (PERMANENT.has(code)) {
          update(item.key, { state: 'failed', error: code });
          await persist();
          continue;
        }
        // Network trouble, limits, a revoked token: stop and try again later (on next open or Retry)
        update(item.key, { state: 'waiting', error: code });
        await persist();
        break;
      }
    }
  } finally {
    const progress = { ...state.progress };
    for (const key of Object.keys(progress)) if (!state.items.some((i) => i.key === key && i.state === 'sending')) delete progress[key];
    emit({ running: false, progress });
  }
}

onSignOut(async () => {
  await load();
  for (const item of state.items) {
    try {
      new File(item.uri).delete();
    } catch {
      // Already gone
    }
  }
  emit({ items: [], progress: {}, sent: 0 });
  await AsyncStorage.removeItem(STORAGE);
});
