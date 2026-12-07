// Pure (no React Native imports) so it runs under `node --test`. session.ts supplies the real stores.

export type Person = { id?: string; name: string; colour?: string | null };
/** Whether the hub takes a personal Immich key, and whether this person has set one. The key itself never comes back. */
export type ImmichKeyState = { available: boolean; set: boolean; status?: 'ok' | 'rejected' | 'unreadable' };
export type Me = { clientId?: string; deviceName?: string; person: Person | null; isAdmin?: boolean; immichKey?: ImmichKeyState };

export type Session =
  | { status: 'loading' }
  | { status: 'unpaired'; reason?: 'revoked' }
  | { status: 'paired'; token: string; me: Me | null };

export interface StoredSession {
  getToken(): Promise<string | null>;
  deleteToken(): Promise<void>;
  getApiBase(): Promise<string | null>;
  setApiBase(value: string): Promise<void>;
  getCachedMe(): Promise<string | null>;
}

/**
 * Reads the pairing from the keychain / Keystore. Never throws, so the app can't hang on "loading":
 * a token that can't be read (an Android Keystore key invalidated by a lock-screen change, say) is
 * deleted, best effort, and the phone shows as unpaired so it can pair again.
 */
export async function restoreSession(store: StoredSession, apiBase: string): Promise<Session> {
  let token: string | null;
  try {
    token = await store.getToken();
  } catch {
    try {
      await store.deleteToken();
    } catch {
      // Nothing more to do; pairing again overwrites it
    }
    return { status: 'unpaired' };
  }
  if (!token) return { status: 'unpaired' };
  let me: Me | null = null;
  try {
    const cached = await store.getCachedMe();
    me = cached ? (JSON.parse(cached) as Me) : null;
  } catch {
    // Only a cache: /v1/me refills it
  }
  try {
    // Keep the share extension's copy of the hub URL in step with this build
    if ((await store.getApiBase()) !== apiBase) await store.setApiBase(apiBase);
  } catch {
    // The app still works; the next launch tries again
  }
  return { status: 'paired', token, me };
}
