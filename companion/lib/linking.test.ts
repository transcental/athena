import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  LINK_CODE_HELP,
  LINK_MESSAGES,
  displayCode,
  formatCountdown,
  joinConfirmMessage,
  joinWentThrough,
  joinedLateMessage,
  joinedMessage,
  linkCodeExpiry,
  meAfterJoin,
  secondsLeft,
} from './linking.ts';
import { isValidCode, normaliseCode } from './pairing.ts';

test('the countdown runs from the hub\'s expiresInS', () => {
  const now = 1_000_000;
  const expiresAt = linkCodeExpiry(now, 600);
  assert.equal(secondsLeft(expiresAt, now), 600);
  assert.equal(formatCountdown(secondsLeft(expiresAt, now)), '10:00');
  // Rounds up, so it never shows 0:00 while the code still works
  assert.equal(formatCountdown(secondsLeft(expiresAt, now + 1)), '10:00');
  assert.equal(formatCountdown(secondsLeft(expiresAt, now + 541_000)), '0:59');
  assert.equal(secondsLeft(expiresAt, expiresAt), 0);
  assert.equal(secondsLeft(expiresAt, expiresAt + 5000), 0);
  assert.equal(linkCodeExpiry(now, -5), now);
  assert.equal(formatCountdown(-3), '0:00');
});

test('a shown code types back in as the same code', () => {
  assert.equal(displayCode('K7Q4MXRA'), 'K7Q4 MXRA');
  assert.equal(normaliseCode(displayCode('K7Q4MXRA')), 'K7Q4MXRA');
  assert.ok(isValidCode(normaliseCode('k7q4 mxra')));
  assert.equal(displayCode('ABC'), 'ABC');
});

test('a bad link code says to ask the other device, not the frame', () => {
  assert.match(LINK_MESSAGES.invalid_code ?? '', /other device/);
  assert.doesNotMatch(LINK_MESSAGES.invalid_code ?? '', /frame/);
});

test('the help names the labels the app and website use', () => {
  for (const label of ['Join my other device', 'I have a link code from my other device', 'You tab', 'I have a link code']) {
    assert.ok(LINK_CODE_HELP.includes(label), label);
  }
});

test('joining says what moves, and the Immich key rule only to people with a key', () => {
  assert.match(joinConfirmMessage(undefined), /photos, calendars and feedback move too/);
  assert.doesNotMatch(joinConfirmMessage({ available: true, set: false }), /Immich/);
  assert.match(joinConfirmMessage({ available: true, set: true }), /other device's key is kept/);
});

test('after joining, the message depends on whether the old person was merged', () => {
  const person = { id: '1', name: 'Amber' };
  assert.match(joinedMessage({ person, isAdmin: true, merged: true }), /now Amber's, and everything you'd sent moved/);
  assert.match(joinedMessage({ person, isAdmin: true, merged: false }), /other devices under your old name stay/);
  assert.match(joinedMessage({ person: { name: '' }, isAdmin: false, merged: true }), /your other device's/);
});

test('the session takes the new person and admin rights when /v1/me fails after a join', () => {
  const me = { clientId: 'c1', deviceName: 'Phone', person: { id: '2', name: 'Carina' }, isAdmin: false };
  const res = { person: { id: '1', name: 'Amber' }, isAdmin: true, merged: true };
  assert.deepEqual(meAfterJoin(me, res), { clientId: 'c1', deviceName: 'Phone', person: res.person, isAdmin: true });
  assert.deepEqual(meAfterJoin(null, res), { person: res.person, isAdmin: true });
});

test('a join whose answer was lost counts only when the person visibly changed', () => {
  const before = { person: { id: '2', name: 'Carina' } };
  assert.equal(joinWentThrough(before, { person: { id: '1', name: 'Amber' } }), true);
  assert.equal(joinWentThrough(before, { person: { id: '2', name: 'Carina' } }), false);
  assert.equal(joinWentThrough(null, { person: { id: '1', name: 'Amber' } }), false);
  assert.equal(joinWentThrough(before, null), false);
  assert.equal(joinWentThrough({}, { person: { id: '1', name: 'Amber' } }), false);
  assert.match(joinedLateMessage({ person: { id: '1', name: 'Amber' } }), /now Amber's/);
  assert.match(joinedLateMessage({ person: { name: '' } }), /your other device's/);
});
