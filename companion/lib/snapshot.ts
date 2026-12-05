// Pure helpers (no React Native imports) so they run under `node --test`.

export type CalendarMode = 'busy' | 'titles';
/** Selected calendar id → what to share from it. */
export type Selection = Record<string, CalendarMode>;

export interface DeviceCalendar {
  id: string;
  title: string;
  color?: string | null;
}

export interface DeviceEvent {
  calendarId: string;
  title?: string | null;
  startDate: string | Date;
  endDate: string | Date;
  allDay: boolean;
  status?: string | null;
}

// PUT /v1/me/calendar-snapshot body (backend/athena_hub/app.py `Snapshot`)
export interface Snapshot {
  windowStart: string;
  windowEnd: string;
  calendars: { id: string; name: string; colour: string | null; mode: CalendarMode }[];
  events: { calendarId: string; allDay: boolean; start: string; end: string; title: string | null }[];
}

export const MAX_CALENDARS = 20;
const MAX_EVENTS = 500;
const WINDOW_DAYS = 7;

/** Local midnight today to local midnight in seven days (the hub allows up to 7 days and 1 hour, for DST). */
export function syncWindow(now: Date): { start: Date; end: Date } {
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const end = new Date(start);
  end.setDate(end.getDate() + WINDOW_DAYS);
  return { start, end };
}

function pad(n: number): string {
  return String(n).padStart(2, '0');
}

function dateString(d: Date, utc: boolean): string {
  return utc
    ? `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`
    : `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function isMidnight(d: Date, utc: boolean): boolean {
  return utc
    ? d.getUTCHours() + d.getUTCMinutes() + d.getUTCSeconds() + d.getUTCMilliseconds() === 0
    : d.getHours() + d.getMinutes() + d.getSeconds() + d.getMilliseconds() === 0;
}

/**
 * All-day events as dates with an exclusive end, which is what the hub stores.
 *
 * Android keeps all-day events at UTC midnight with an exclusive end; iOS uses local midnight and ends
 * at 23:59:59 on the last day. An end that isn't exactly midnight therefore means "through that day".
 */
export function allDayRange(start: Date, end: Date, utc: boolean): { start: string; end: string } {
  const endDay = new Date(end);
  if (!isMidnight(end, utc)) {
    if (utc) endDay.setUTCDate(endDay.getUTCDate() + 1);
    else endDay.setDate(endDay.getDate() + 1);
  }
  const s = dateString(start, utc);
  let e = dateString(endDay, utc);
  if (e <= s) {
    const next = new Date(start);
    if (utc) next.setUTCDate(next.getUTCDate() + 1);
    else next.setDate(next.getDate() + 1);
    e = dateString(next, utc);
  }
  return { start: s, end: e };
}

/** Builds the snapshot. Titles leave the phone only for calendars set to "titles"; nothing else ever does. */
export function buildSnapshot(
  calendars: DeviceCalendar[],
  events: DeviceEvent[],
  selection: Selection,
  window: { start: Date; end: Date },
  allDayInUtc: boolean,
): Snapshot {
  // The hub caps ids at 200 characters; a longer one can't be matched to its events, so it is skipped
  const chosen = calendars.filter((c) => selection[c.id] && c.id.length <= 200).slice(0, MAX_CALENDARS);
  const modes = new Map(chosen.map((c) => [c.id, selection[c.id] as CalendarMode]));
  const out: Snapshot['events'] = [];
  for (const ev of events) {
    const mode = modes.get(ev.calendarId);
    if (!mode || ev.status === 'canceled') continue;
    const start = new Date(ev.startDate);
    const end = new Date(ev.endDate);
    if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) continue;
    const title = mode === 'titles' && ev.title ? ev.title.slice(0, 200) : null;
    if (ev.allDay) {
      out.push({ calendarId: ev.calendarId, allDay: true, ...allDayRange(start, end, allDayInUtc), title });
    } else {
      if (end <= window.start || start >= window.end) continue;
      out.push({ calendarId: ev.calendarId, allDay: false, start: start.toISOString(), end: end.toISOString(), title });
    }
  }
  out.sort((a, b) => (a.start < b.start ? -1 : a.start > b.start ? 1 : 0));
  return {
    windowStart: window.start.toISOString(),
    windowEnd: window.end.toISOString(),
    calendars: chosen.map((c) => ({
      id: c.id,
      name: (c.title || 'Calendar').slice(0, 100),
      colour: c.color ? c.color.slice(0, 20) : null,
      mode: modes.get(c.id) as CalendarMode,
    })),
    events: out.slice(0, MAX_EVENTS),
  };
}

/** FNV-1a over the JSON, to skip PUTs when nothing changed. Not a security boundary. */
export function snapshotHash(snapshot: Snapshot): string {
  const json = JSON.stringify(snapshot);
  let h = 0x811c9dc5;
  for (let i = 0; i < json.length; i++) {
    h ^= json.charCodeAt(i);
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return h.toString(16);
}
