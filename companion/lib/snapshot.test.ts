import assert from 'node:assert/strict';
import { test } from 'node:test';

import { allDayRange, buildSnapshot, snapshotHash, syncWindow } from './snapshot.ts';

process.env.TZ = 'Europe/London';

test('window is seven local days from midnight', () => {
  const { start, end } = syncWindow(new Date(2030, 2, 28, 15, 30));
  assert.equal(start.getHours(), 0);
  assert.equal(end.getDate(), 4);
  // Crosses the end of BST: 7 days and 1 hour at most, which the hub accepts
  assert.ok(end.getTime() - start.getTime() <= (7 * 24 + 1) * 3600_000);
});

test('all-day ranges end exclusively on both platforms', () => {
  // Android: UTC midnight, exclusive end
  assert.deepEqual(allDayRange(new Date('2030-01-02T00:00:00Z'), new Date('2030-01-03T00:00:00Z'), true), {
    start: '2030-01-02',
    end: '2030-01-03',
  });
  // iOS: local midnight to 23:59:59 on the last day
  assert.deepEqual(allDayRange(new Date(2030, 6, 2), new Date(2030, 6, 3, 23, 59, 59), false), {
    start: '2030-07-02',
    end: '2030-07-04',
  });
  // Zero-length all-day events still cover their day
  assert.deepEqual(allDayRange(new Date(2030, 6, 2), new Date(2030, 6, 2), false), { start: '2030-07-02', end: '2030-07-03' });
});

test('busy calendars never send titles, unselected calendars send nothing', () => {
  const window = syncWindow(new Date(2030, 0, 1, 9));
  const snap = buildSnapshot(
    [
      { id: 'work', title: 'Work', color: '#ff0000' },
      { id: 'home', title: 'Home' },
      { id: 'secret', title: 'Secret' },
    ],
    [
      { calendarId: 'work', title: 'Board meeting', startDate: '2030-01-01T10:00:00Z', endDate: '2030-01-01T11:00:00Z', allDay: false },
      { calendarId: 'home', title: 'Dinner', startDate: '2030-01-01T19:00:00Z', endDate: '2030-01-01T20:00:00Z', allDay: false },
      { calendarId: 'secret', title: 'Hidden', startDate: '2030-01-01T12:00:00Z', endDate: '2030-01-01T13:00:00Z', allDay: false },
      { calendarId: 'home', title: 'Cancelled', startDate: '2030-01-01T08:00:00Z', endDate: '2030-01-01T09:00:00Z', allDay: false, status: 'canceled' },
      { calendarId: 'home', title: 'Too late', startDate: '2030-01-20T08:00:00Z', endDate: '2030-01-20T09:00:00Z', allDay: false },
    ],
    { work: 'busy', home: 'titles' },
    window,
    false,
  );
  assert.deepEqual(
    snap.calendars.map((c) => [c.id, c.mode, c.colour]),
    [
      ['work', 'busy', '#ff0000'],
      ['home', 'titles', null],
    ],
  );
  assert.deepEqual(
    snap.events.map((e) => [e.calendarId, e.title]),
    [
      ['work', null],
      ['home', 'Dinner'],
    ],
  );
  assert.ok(!JSON.stringify(snap).includes('Board meeting'));
  assert.ok(!JSON.stringify(snap).includes('Hidden'));
  assert.equal(snap.events[0]?.start, '2030-01-01T10:00:00.000Z');
});

test('hash changes with content', () => {
  const window = syncWindow(new Date(2030, 0, 1));
  const a = buildSnapshot([{ id: 'a', title: 'A' }], [], { a: 'busy' }, window, false);
  const b = buildSnapshot([{ id: 'a', title: 'A' }], [], { a: 'titles' }, window, false);
  assert.equal(snapshotHash(a), snapshotHash({ ...a }));
  assert.notEqual(snapshotHash(a), snapshotHash(b));
});
