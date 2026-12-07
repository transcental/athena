import assert from 'node:assert/strict';
import { test } from 'node:test';

import { immichKeyNote } from './immichKey.ts';

test('a key Immich turned away asks for a new one', () => {
  assert.deepEqual(immichKeyNote({ available: true, set: true, status: 'rejected' }), {
    text: 'Your Immich key stopped working: set a new one or remove it.',
    problem: true,
  });
});

test('a working key, and no key', () => {
  assert.deepEqual(immichKeyNote({ available: true, set: true, status: 'ok' }), { text: 'Your key is set.', problem: false });
  // Hubs from before the status was sent
  assert.equal(immichKeyNote({ available: true, set: true }).problem, false);
  assert.equal(immichKeyNote({ available: true, set: false, status: 'rejected' }).problem, false);
  assert.equal(immichKeyNote(undefined).text, "No key set: your photos are saved with the household's account.");
});
