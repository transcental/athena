import assert from 'node:assert/strict';
import { test } from 'node:test';

import { ApiError, parseError } from './errors.ts';
import { drainQueue, fileName, migrateItems, RETRIES_WHEN_BUSY, sendItem, type QueueItem, type SendDeps, type UploadResult } from './queue.ts';

function item(key: string, patch: Partial<QueueItem> = {}): QueueItem {
  return { key, file: `${key}.jpg`, mimeType: 'image/jpeg', addedAt: 1, state: 'waiting', ...patch };
}

const ok: UploadResult = { status: 201, body: '{}' };
const busy: UploadResult = { status: 429, body: '{"detail":"one_at_a_time"}', headers: { 'Retry-After': '3' } };
const fail = (status: number, detail: string): UploadResult => ({ status, body: JSON.stringify({ detail }) });

/** Fake network: answers from a script per call, records keys and sleeps. */
function fakeDeps(answers: (UploadResult | Error)[]) {
  const calls: string[] = [];
  const sleeps: number[] = [];
  let unauthorized = 0;
  const deps: SendDeps = {
    upload: async (it) => {
      calls.push(it.key);
      const next = answers.shift() ?? ok;
      if (next instanceof Error) throw next;
      return next;
    },
    sleep: async (ms) => {
      sleeps.push(ms);
    },
    unauthorized: async () => {
      unauthorized++;
    },
  };
  return { deps, calls, sleeps, unauthorizedCount: () => unauthorized };
}

/** In-memory queue store, like uploads.ts but without files or AsyncStorage. */
function store(items: QueueItem[], send: (it: QueueItem) => Promise<void>) {
  let list = items.map((i) => ({ ...i }));
  const sent: string[] = [];
  let persisted = 0;
  return {
    get items() {
      return list;
    },
    sent,
    persisted: () => persisted,
    ops: {
      next: () => list.find((i) => i.state === 'waiting'),
      update: (key: string, patch: Partial<QueueItem>) => {
        list = list.map((i) => (i.key === key ? { ...i, ...patch } : i));
      },
      sent: (it: QueueItem) => {
        sent.push(it.key);
        list = list.filter((i) => i.key !== it.key);
      },
      persist: async () => {
        persisted++;
      },
      send,
    },
  };
}

test('a retry after a busy hub reuses the same Idempotency-Key and honours Retry-After', async () => {
  const { deps, calls, sleeps } = fakeDeps([busy, busy, ok]);
  await sendItem(item('k1'), deps);
  // `calls` records the key each attempt was sent with
  assert.deepEqual(calls, ['k1', 'k1', 'k1']);
  assert.deepEqual(sleeps, [3000, 3000]);
});

test('one_at_a_time gives up after the retry budget and is not permanent', async () => {
  const { deps, calls, sleeps } = fakeDeps(Array.from({ length: RETRIES_WHEN_BUSY + 3 }, () => busy));
  await assert.rejects(sendItem(item('k1'), deps), (e: unknown) => e instanceof ApiError && e.code === 'one_at_a_time');
  assert.equal(calls.length, RETRIES_WHEN_BUSY + 1);
  assert.equal(sleeps.length, RETRIES_WHEN_BUSY);
});

test('busy without Retry-After waits the default', async () => {
  const { deps, sleeps } = fakeDeps([{ status: 429, body: '{"detail":"one_at_a_time"}' }, ok]);
  await sendItem(item('k1'), deps);
  assert.deepEqual(sleeps, [2000]);
});

test('a 401 signs out once and is not retried', async () => {
  const { deps, calls, unauthorizedCount } = fakeDeps([fail(401, 'unauthorized')]);
  await assert.rejects(sendItem(item('k1'), deps), (e: unknown) => e instanceof ApiError && e.status === 401);
  assert.equal(unauthorizedCount(), 1);
  assert.equal(calls.length, 1);
});

test('network errors become code "network"; ApiErrors from upload pass through', async () => {
  const net = fakeDeps([new TypeError('socket hang up')]);
  await assert.rejects(sendItem(item('k1'), net.deps), (e: unknown) => e instanceof ApiError && e.code === 'network');
  const gone = fakeDeps([new ApiError(0, 'unreadable_image')]);
  await assert.rejects(sendItem(item('k1'), gone.deps), (e: unknown) => e instanceof ApiError && e.code === 'unreadable_image');
});

test('permanent codes mark the item failed and the queue moves on', async () => {
  const s = store([item('a'), item('b'), item('c')], async (it) => {
    if (it.key === 'a') throw new ApiError(413, 'too_large');
    if (it.key === 'b') throw new ApiError(0, 'unreadable_image');
  });
  const result = await drainQueue(s.ops);
  assert.deepEqual(result, { sent: 1 });
  assert.deepEqual(s.sent, ['c']);
  assert.deepEqual(
    s.items.map((i) => [i.key, i.state, i.error]),
    [
      ['a', 'failed', 'too_large'],
      ['b', 'failed', 'unreadable_image'],
    ],
  );
});

test('retryable codes leave the item waiting, keep its key and stop the queue', async () => {
  for (const code of ['network', 'daily_limit', 'one_at_a_time', 'low_disk', 'http_502', 'unauthorized']) {
    const tried: string[] = [];
    const s = store([item('a'), item('b')], async (it) => {
      tried.push(it.key);
      throw new ApiError(code === 'network' ? 0 : 429, code);
    });
    const result = await drainQueue(s.ops);
    assert.deepEqual(result, { sent: 0, stoppedBy: code }, code);
    assert.deepEqual(tried, ['a'], code);
    assert.deepEqual(
      s.items.map((i) => [i.key, i.state, i.error]),
      [
        ['a', 'waiting', code],
        ['b', 'waiting', undefined],
      ],
      code,
    );
  }
});

test('non-ApiError throws count as network trouble', async () => {
  const s = store([item('a')], async () => {
    throw new Error('boom');
  });
  assert.deepEqual(await drainQueue(s.ops), { sent: 0, stoppedBy: 'network' });
  assert.equal(s.items[0]?.state, 'waiting');
});

test('a revoked token stops the queue after one attempt', async () => {
  const { deps, calls, unauthorizedCount } = fakeDeps([fail(401, 'unauthorized'), ok, ok]);
  const s = store([item('a'), item('b')], (it) => sendItem(it, deps));
  const result = await drainQueue(s.ops);
  assert.equal(result.stoppedBy, 'unauthorized');
  assert.deepEqual(calls, ['a']);
  assert.equal(unauthorizedCount(), 1);
});

test('sent items are removed and persisted, in order', async () => {
  const s = store([item('a'), item('b', { state: 'failed', error: 'too_large' }), item('c')], async () => {});
  assert.deepEqual(await drainQueue(s.ops), { sent: 2 });
  assert.deepEqual(s.sent, ['a', 'c']);
  assert.deepEqual(
    s.items.map((i) => i.key),
    ['b'],
  );
  assert.ok(s.persisted() >= 2);
});

test('stored items keep only a file name; old absolute URIs are migrated', () => {
  const old = [
    {
      key: 'k1',
      uri: 'file:///var/mobile/Containers/Data/Application/OLD-UUID/Documents/outbox/k1.heic',
      mimeType: 'image/heic',
      addedAt: 5,
      state: 'sending',
    },
    { key: 'k2', file: 'k2.jpg', mimeType: 'image/jpeg', addedAt: 6, state: 'failed', error: 'too_large' },
    { key: 'k3', uri: 'file:///data/user/0/app/files/outbox/k3%20copy.png?x=1', mimeType: 'image/png', addedAt: 7, state: 'waiting' },
    { nonsense: true },
    null,
  ];
  const items = migrateItems(old);
  assert.deepEqual(items, [
    { key: 'k1', file: 'k1.heic', mimeType: 'image/heic', addedAt: 5, state: 'waiting' },
    { key: 'k2', file: 'k2.jpg', mimeType: 'image/jpeg', addedAt: 6, state: 'failed', error: 'too_large' },
    { key: 'k3', file: 'k3 copy.png', mimeType: 'image/png', addedAt: 7, state: 'waiting' },
  ]);
  for (const i of items) assert.ok(!i.file.includes('/'));
  assert.ok(!JSON.stringify(items).includes('OLD-UUID'));
  assert.deepEqual(migrateItems('garbage'), []);
  assert.equal(fileName('/a/b/c.jpg'), 'c.jpg');
});

test('parseError reads detail and Retry-After from either header shape', () => {
  const a = parseError(429, '{"detail":"one_at_a_time"}', { 'retry-after': '4' });
  assert.equal(a.code, 'one_at_a_time');
  assert.equal(a.retryAfter, 4);
  const b = parseError(502, '<html>bad gateway</html>', { get: (n: string) => (n === 'retry-after' ? 'soon' : null) });
  assert.equal(b.code, 'http_502');
  assert.equal(b.retryAfter, undefined);
});
