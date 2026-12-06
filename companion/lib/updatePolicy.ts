// When to tell the user about a Play update and when to open Play's update screen by itself. Kept free of
// React Native imports so it runs under plain Node in the tests.

export type UpdateInfo = {
  availability: 'available' | 'inProgress' | 'none' | 'unknown';
  versionCode: number;
  immediateAllowed: boolean;
};

export type UpdateDecision = { showBanner: boolean; autoStart: boolean };

/**
 * A new build opens Play's update screen once by itself (that is the auto update); after that, until the user
 * updates, a banner with an Update button stays. An update that was already started and interrupted (the app
 * was closed mid-install) is resumed straight away, as Play asks.
 */
export function decide(info: UpdateInfo | null, lastAutoStarted: number | null): UpdateDecision {
  if (!info) return { showBanner: false, autoStart: false };
  if (info.availability === 'inProgress') return { showBanner: true, autoStart: true };
  if (info.availability !== 'available' || !info.immediateAllowed) return { showBanner: false, autoStart: false };
  return { showBanner: true, autoStart: lastAutoStarted !== info.versionCode };
}

/** Checks run on launch and when the app comes to the front, but not more often than this. */
export const CHECK_INTERVAL_MS = 5 * 60_000;

export function dueForCheck(lastCheck: number | null, now: number): boolean {
  return lastCheck === null || now - lastCheck >= CHECK_INTERVAL_MS;
}
