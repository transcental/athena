import AsyncStorage from '@react-native-async-storage/async-storage';
import { randomUUID } from 'expo-crypto';
import { Directory, File, Paths, UploadType } from 'expo-file-system';
import { useSyncExternalStore } from 'react';

import { authHeader } from './api';
import { API_BASE } from './config';
import { ApiError } from './errors';
import { drainQueue, migrateItems, sendItem, type QueueItem } from './queue';
import { getSession, onSignOut, signOut } from './session';

// Photos wait here until the hub has them. Each keeps the Idempotency-Key it was given when it was picked,
// so a retry after a lost response can't put the same photo on the frame twice. The decisions (retries,
// permanent failures, sign-out on 401) live in queue.ts so they can be tested; this file does the I/O.
export type { QueueItem };
export type QueueState = { items: QueueItem[]; progress: Record<string, number>; sent: number; running: boolean };

const STORAGE = 'athena.queue';
const MIME: Record<string, string> = {
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  heic: 'image/heic',
  heif: 'image/heif',
  png: 'image/png',
  webp: 'image/webp',
  avif: 'image/avif',
};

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

/** The item's file in this install's documents folder (its absolute path can change between app updates). */
function fileOf(item: QueueItem): File {
  return new File(queueDir(), item.file);
}

/** For showing a thumbnail. */
export function queueUri(item: QueueItem): string {
  return fileOf(item).uri;
}

function deleteFile(item: QueueItem) {
  try {
    fileOf(item).delete();
  } catch {
    // Already gone
  }
}

async function persist() {
  await AsyncStorage.setItem(STORAGE, JSON.stringify(state.items));
}

function load(): Promise<void> {
  loaded ??= (async () => {
    let raw: unknown = [];
    try {
      raw = JSON.parse((await AsyncStorage.getItem(STORAGE)) ?? '[]');
    } catch {
      // Unreadable: start empty rather than never sending again
    }
    emit({ items: migrateItems(raw) });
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
    const name = `${key}${ext.startsWith('.') ? ext : `.${ext}`}`;
    const dest = new File(dir, name);
    try {
      await source.move(dest);
    } catch {
      await source.copy(dest);
    }
    added.push({ key, file: name, mimeType: mimeFor(photo.uri, photo.mimeType), addedAt: Date.now(), state: 'waiting' });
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
  deleteFile(item);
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

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

function send(item: QueueItem): Promise<void> {
  return sendItem(item, {
    upload: async (it) => {
      const file = fileOf(it);
      if (!file.exists) throw new ApiError(0, 'unreadable_image');
      const result = await file.upload(`${API_BASE}/v1/photos`, {
        uploadType: UploadType.BINARY_CONTENT,
        headers: { ...authHeader(), 'Content-Type': it.mimeType, 'Idempotency-Key': it.key },
        onProgress: ({ bytesSent, totalBytes }) => {
          if (totalBytes > 0) emit({ progress: { ...state.progress, [it.key]: bytesSent / totalBytes } });
        },
      });
      return { status: result.status, body: result.body, headers: result.headers };
    },
    sleep,
    unauthorized: () => signOut('revoked'),
  });
}

/** Sends waiting photos one at a time. Safe to call often: only one loop runs. */
export async function processQueue(): Promise<void> {
  await load();
  if (state.running || getSession().status !== 'paired') return;
  emit({ running: true });
  try {
    await drainQueue({
      next: () => state.items.find((i) => i.state === 'waiting'),
      update,
      sent: (item) => {
        deleteFile(item);
        emit({ items: state.items.filter((i) => i.key !== item.key), sent: state.sent + 1 });
      },
      persist,
      send,
    });
  } finally {
    const progress = { ...state.progress };
    for (const key of Object.keys(progress)) if (!state.items.some((i) => i.key === key && i.state === 'sending')) delete progress[key];
    emit({ running: false, progress });
  }
}

onSignOut(async () => {
  await load();
  for (const item of state.items) deleteFile(item);
  emit({ items: [], progress: {}, sent: 0 });
  await AsyncStorage.removeItem(STORAGE);
});
