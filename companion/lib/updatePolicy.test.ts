import assert from 'node:assert/strict';
import { test } from 'node:test';

import { CHECK_INTERVAL_MS, decide, dueForCheck, type UpdateInfo } from './updatePolicy.ts';

const available = (versionCode: number, immediateAllowed = true): UpdateInfo => ({ availability: 'available', versionCode, immediateAllowed });

test('a new build opens the update screen once, then leaves a banner', () => {
  assert.deepEqual(decide(available(7), null), { showBanner: true, autoStart: true });
  assert.deepEqual(decide(available(7), 6), { showBanner: true, autoStart: true });
  assert.deepEqual(decide(available(7), 7), { showBanner: true, autoStart: false });
});

test('an interrupted update is resumed every time', () => {
  const info: UpdateInfo = { availability: 'inProgress', versionCode: 7, immediateAllowed: true };
  assert.deepEqual(decide(info, 7), { showBanner: true, autoStart: true });
});

test('nothing when there is no update, Play cannot say, or the immediate flow is not allowed', () => {
  const none = { showBanner: false, autoStart: false };
  assert.deepEqual(decide(null, null), none);
  assert.deepEqual(decide({ availability: 'none', versionCode: 0, immediateAllowed: false }, null), none);
  assert.deepEqual(decide({ availability: 'unknown', versionCode: 0, immediateAllowed: false }, null), none);
  assert.deepEqual(decide(available(7, false), null), none);
});

test('checks are throttled', () => {
  assert.equal(dueForCheck(null, 1000), true);
  assert.equal(dueForCheck(1000, 1000 + CHECK_INTERVAL_MS - 1), false);
  assert.equal(dueForCheck(1000, 1000 + CHECK_INTERVAL_MS), true);
});
