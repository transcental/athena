// When to ask the hub for an over-the-air update, and how Settings names the running one. Kept free of React
// Native imports so it runs under plain Node in the tests.

/** Coming to the front asks the hub at most this often. */
export const CHECK_INTERVAL_MS = 15 * 60_000;

/** True when the last check (ms, null if none yet) is long enough ago. A clock that went backwards counts as due. */
export function checkDue(lastCheck: number | null, now: number): boolean {
  if (lastCheck === null) return true;
  return now - lastCheck >= CHECK_INTERVAL_MS || now < lastCheck;
}

/** "built-in" for the JS the binary shipped with, otherwise the first 8 characters of the update's id. */
export function updateLabel(updateId: string | null | undefined, embedded: boolean): string {
  if (embedded || !updateId) return 'built-in';
  return updateId.slice(0, 8);
}
