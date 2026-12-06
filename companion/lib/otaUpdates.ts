import * as Updates from 'expo-updates';
import { useEffect } from 'react';
import { AppState } from 'react-native';

import { checkDue, updateLabel } from './otaPolicy';

// Off in dev builds (Metro serves the JS) and in builds without an update URL or certificate (app.config.ts)
const ACTIVE = !__DEV__ && Updates.isEnabled;

/** What Settings shows after the build number: "built-in" or the start of the running update's id. */
export const RUNNING_UPDATE = updateLabel(Updates.updateId, Updates.isEmbeddedLaunch);

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

/**
 * JS and asset updates from the hub, signed by CI (README, "Over-the-air updates"). At launch and when the app
 * comes to the front (at most every 15 minutes) it asks the hub and downloads a new update in the background;
 * the update is applied the next time the app goes to the background, so nobody sees the app restart under
 * their finger. Errors (offline, the test builds' placeholder hub) are logged and otherwise ignored.
 */
export function useOtaUpdates() {
  useEffect(() => {
    if (!ACTIVE) return;
    let lastCheck: number | null = null;
    let checking = false;
    let ready = false;

    async function check() {
      if (checking || ready || !checkDue(lastCheck, Date.now())) return;
      checking = true;
      lastCheck = Date.now();
      try {
        const found = await Updates.checkForUpdateAsync();
        if (!found.isAvailable) return;
        // The manifest's signature and every asset's hash are checked natively before this resolves
        await Updates.fetchUpdateAsync();
        ready = true;
      } catch (e) {
        console.log(`update check failed: ${message(e)}`);
      } finally {
        checking = false;
      }
    }

    void check();
    const sub = AppState.addEventListener('change', (state) => {
      if (state === 'active') void check();
      else if (state === 'background' && ready) {
        Updates.reloadAsync().catch((e) => console.log(`applying the update failed: ${message(e)}`));
      }
    });
    return () => sub.remove();
  }, []);
}
