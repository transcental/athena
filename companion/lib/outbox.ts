import { Directory, File, Paths } from 'expo-file-system';

import { APP_GROUP } from './config';

const MAX_AGE_MS = 24 * 3600_000;

/**
 * Deletes share-extension outbox files older than a day. The extension re-sends younger leftovers itself
 * next time it runs; past a day they're more likely to surprise than help.
 */
export function cleanShareOutbox(): void {
  try {
    const container = Paths.appleSharedContainers[APP_GROUP];
    if (!container) return;
    const outbox = new Directory(container, 'outbox');
    if (!outbox.exists) return;
    for (const entry of outbox.list()) {
      if (entry instanceof File && Date.now() - (entry.info().modificationTime ?? Date.now()) > MAX_AGE_MS) entry.delete();
    }
  } catch {
    // Missing entitlement in a dev build, or a file vanished mid-listing
  }
}
