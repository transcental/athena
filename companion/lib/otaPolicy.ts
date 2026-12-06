// When to ask the hub for an over-the-air update, and how Settings names the running one. Kept free of React
// Native imports so it runs under plain Node in the tests.

/** Coming to the front asks the hub at most this often. */
export const CHECK_INTERVAL_MS = 15 * 60_000;

/** True when the last check (ms, null if none yet) is long enough ago. A clock that went backwards counts as due. */
export function checkDue(lastCheck: number | null, now: number): boolean {
  if (lastCheck === null) return true;
  return now - lastCheck >= CHECK_INTERVAL_MS || now < lastCheck;
}

/**
 * A downloaded update is applied when the app comes back after at least this long in the background (or at the
 * next cold start). Android reports "background" for the photo picker, permission dialogs and Settings too, so
 * applying on the way out would restart the app under the user mid-task.
 */
export const APPLY_AFTER_BACKGROUND_MS = 10 * 60_000;

export function shouldApply(ready: boolean, backgroundedAt: number | null, now: number): boolean {
  return ready && backgroundedAt !== null && now - backgroundedAt >= APPLY_AFTER_BACKGROUND_MS;
}

/** "built-in" for the JS the binary shipped with, otherwise the first 8 characters of the update's id. */
export function updateLabel(updateId: string | null | undefined, embedded: boolean): string {
  if (embedded || !updateId) return 'built-in';
  return updateId.slice(0, 8);
}
