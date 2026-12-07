import assert from 'node:assert/strict';
import { test } from 'node:test';

import { immichKeyNote, showImmichKey } from './immichKey.ts';
import type { ImmichKeyState } from './restore.ts';

test('a key that stopped working asks for a new one', () => {
  for (const status of ['rejected', 'unreadable', 'something new'] as ImmichKeyState['status'][]) {
    assert.deepEqual(immichKeyNote({ available: true, set: true, status }), {
      text: 'Your Immich key stopped working: set a new one or remove it.',
      problem: true,
    });
  }
});

test('a saved key can be removed even when the hub takes no keys', () => {
  assert.equal(showImmichKey({ available: false, set: true, status: 'unreadable' }), true);
  assert.deepEqual(immichKeyNote({ available: false, set: true, status: 'unreadable' }), {
    text: 'Your Immich key stopped working: remove it.',
    problem: true,
  });
  assert.equal(showImmichKey({ available: true, set: false }), true);
  assert.equal(showImmichKey({ available: false, set: false }), false);
  assert.equal(showImmichKey(undefined), false);
});

test('a working key, and no key', () => {
  assert.deepEqual(immichKeyNote({ available: true, set: true, status: 'ok' }), { text: 'Your key is set.', problem: false });
  // Hubs from before the status was sent
  assert.equal(immichKeyNote({ available: true, set: true }).problem, false);
  assert.equal(immichKeyNote({ available: true, set: false, status: 'rejected' }).problem, false);
  assert.equal(immichKeyNote(undefined).text, "No key set: your photos are saved with the household's account.");
});
