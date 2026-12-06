import assert from 'node:assert/strict';
import { test } from 'node:test';

import { APPLY_AFTER_BACKGROUND_MS, CHECK_INTERVAL_MS, checkDue, shouldApply, updateLabel } from './otaPolicy.ts';

test('the first foreground checks, then at most once per interval', () => {
  assert.equal(checkDue(null, 1_000), true);
  assert.equal(checkDue(1_000, 1_000 + CHECK_INTERVAL_MS - 1), false);
  assert.equal(checkDue(1_000, 1_000 + CHECK_INTERVAL_MS), true);
});

test('a clock that went backwards does not stop checks', () => {
  assert.equal(checkDue(10_000_000, 5_000), true);
});

test('Settings names the running update', () => {
  assert.equal(updateLabel('0f5e8a2c-1b2d-4e3f-9a8b-7c6d5e4f3a2b', false), '0f5e8a2c');
  assert.equal(updateLabel('0f5e8a2c-1b2d-4e3f-9a8b-7c6d5e4f3a2b', true), 'built-in');
  assert.equal(updateLabel(null, false), 'built-in');
  assert.equal(updateLabel(undefined, false), 'built-in');
});

test('an update is applied only after a real absence, never on a quick trip to the picker or Settings', () => {
  assert.equal(shouldApply(false, 0, APPLY_AFTER_BACKGROUND_MS * 2), false);
  assert.equal(shouldApply(true, null, 1_000), false);
  assert.equal(shouldApply(true, 1_000, 1_000 + APPLY_AFTER_BACKGROUND_MS - 1), false);
  assert.equal(shouldApply(true, 1_000, 1_000 + APPLY_AFTER_BACKGROUND_MS), true);
});
