import assert from 'node:assert/strict';
import { test } from 'node:test';

import { restoreSession, type StoredSession } from './restore.ts';

const HUB = 'https://athena.example.com';

function fakeStore(over: Partial<StoredSession> = {}) {
  const log: string[] = [];
  const store: StoredSession = {
    getToken: async () => 'tok',
    deleteToken: async () => {
      log.push('deleteToken');
    },
    getApiBase: async () => HUB,
    setApiBase: async (v) => {
      log.push(`setApiBase ${v}`);
    },
    getCachedMe: async () => JSON.stringify({ person: { name: 'Amber' } }),
    ...over,
  };
  return { store, log };
}

test('a stored token restores the pairing with the cached profile', async () => {
  const { store, log } = fakeStore();
  assert.deepEqual(await restoreSession(store, HUB), { status: 'paired', token: 'tok', me: { person: { name: 'Amber' } } });
  assert.deepEqual(log, []);
});

test('no token means unpaired', async () => {
  const { store } = fakeStore({ getToken: async () => null });
  assert.deepEqual(await restoreSession(store, HUB), { status: 'unpaired' });
});

test('a token that cannot be read is deleted and the phone shows as unpaired, never stuck loading', async () => {
  const { store, log } = fakeStore({
    getToken: async () => {
      throw new Error('KeyPermanentlyInvalidatedException');
    },
  });
  assert.deepEqual(await restoreSession(store, HUB), { status: 'unpaired' });
  assert.deepEqual(log, ['deleteToken']);
});

test('even a failing delete still ends unpaired', async () => {
  const { store } = fakeStore({
    getToken: () => Promise.reject(new Error('locked')),
    deleteToken: () => Promise.reject(new Error('still locked')),
  });
  assert.deepEqual(await restoreSession(store, HUB), { status: 'unpaired' });
});

test('a broken profile cache or a failing hub URL write does not unpair', async () => {
  const { store } = fakeStore({
    getCachedMe: async () => '{not json',
    getApiBase: async () => 'https://old.example.com',
    setApiBase: () => Promise.reject(new Error('keychain busy')),
  });
  assert.deepEqual(await restoreSession(store, HUB), { status: 'paired', token: 'tok', me: null });
});

test("the extension's copy of the hub URL follows the build", async () => {
  const { store, log } = fakeStore({ getApiBase: async () => 'https://old.example.com' });
  await restoreSession(store, HUB);
  assert.deepEqual(log, [`setApiBase ${HUB}`]);
});
