// Pure helpers (no React Native imports) so they run under `node --test`.
// Link codes put several devices on one person (backend API.md, "Linking devices"). They use the same
// 8 characters as frame pairing codes, so pairing.ts's normaliseCode / isValidCode apply to both.
import type { ImmichKeyState, Me, Person } from './restore';

/** POST /v1/link: a new phone joins the person whose device made the code. Same shape as /v1/pair. */
export type LinkResponse = { token: string; clientId: string; person: Person; isAdmin?: boolean };
/** POST /v1/me/join. `merged` means this phone's old person had no other devices and was folded in. */
export type JoinResponse = { person: Person; isAdmin: boolean; merged: boolean };

/** When a code from POST /v1/me/link-code stops working, in ms since the epoch. */
export function linkCodeExpiry(now: number, expiresInS: number): number {
  return now + Math.max(0, expiresInS) * 1000;
}

export function secondsLeft(expiresAt: number, now: number): number {
  return Math.max(0, Math.ceil((expiresAt - now) / 1000));
}

/** 600 → "10:00", 59 → "0:59". */
export function formatCountdown(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** "K7Q4MXRA" → "K7Q4 MXRA", easier to read out. The space is dropped again when it's typed in. */
export function displayCode(code: string): string {
  return code.length === 8 ? `${code.slice(0, 4)} ${code.slice(4)}` : code;
}

/** Where the code goes on the other device. Matches the labels in pair.tsx and the website's You tab. */
export const LINK_CODE_HELP =
  "On your other phone: Settings → Join my other device, or when pairing a new phone, choose \"I have a link code from my other device\". In a browser: the You tab, or \"I have a link code\" on a new one.";

/** Link-code wording for describeError; `invalid_code` otherwise tells people to ask the frame. */
export const LINK_MESSAGES: Record<string, string> = {
  invalid_code: "That code didn't work. Link codes last 10 minutes and work once: get a new one on your other device.",
};

/** The join confirmation. Joining can't be undone from the app, so say what moves. */
export function joinConfirmMessage(key: ImmichKeyState | undefined): string {
  const text =
    "This phone moves to the person on your other device. If it's the only device under your current name, your photos, calendars and feedback move too and that name goes away.";
  if (!key?.set) return text;
  return `${text} If both have an Immich key, the other device's key is kept.`;
}

/** What Settings says after a join. */
export function joinedMessage(res: JoinResponse): string {
  const name = res.person.name || 'your other device';
  if (res.merged) return `Linked: this phone is now ${name}'s, and everything you'd sent moved with it.`;
  return `Linked: this phone is now ${name}'s. Your other devices under your old name stay as they were.`;
}

/** The session's Me after a join, for when GET /v1/me can't be reached straight after. */
export function meAfterJoin(me: Me | null, res: JoinResponse): Me {
  return { ...(me ?? {}), person: res.person, isAdmin: res.isAdmin };
}

/** Whether a join whose answer never arrived went through anyway: this device's person changed. Only a person id we
 * knew before and can see now counts, so an unknown either side reads as "didn't". */
export function joinWentThrough(before: Me | null, after: Me | null): boolean {
  const was = before?.person?.id;
  const now = after?.person?.id;
  return was !== undefined && now !== undefined && String(was) !== String(now);
}

/** What Settings says when the join's answer was lost but /v1/me shows it worked. */
export function joinedLateMessage(after: Me): string {
  return `Linked: this phone is now ${after.person?.name || "your other device"}'s.`;
}
