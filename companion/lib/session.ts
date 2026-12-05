import AsyncStorage from '@react-native-async-storage/async-storage';
import * as SecureStore from 'expo-secure-store';
import { useSyncExternalStore } from 'react';

import { API_BASE, KEYCHAIN_GROUP } from './config';

// The iOS share extension reads these two items (targets/share/ShareViewController.swift): service
// "athena:no-auth", account "deviceToken" / "apiBase". That is expo-secure-store 58.0.3's layout, which
// is why the package is pinned exactly.
const STORE: SecureStore.SecureStoreOptions = {
  keychainService: 'athena',
  keychainAccessible: SecureStore.AFTER_FIRST_UNLOCK,
  accessGroup: KEYCHAIN_GROUP,
};
const TOKEN = 'deviceToken';
const API = 'apiBase';
const ME = 'athena.me';

export type Person = { id?: string; name: string; colour?: string | null };
export type Me = { clientId?: string; deviceName?: string; person: Person | null; isAdmin?: boolean };

export type Session =
  | { status: 'loading' }
  | { status: 'unpaired'; reason?: 'revoked' }
  | { status: 'paired'; token: string; me: Me | null };

let state: Session = { status: 'loading' };
let loading: Promise<Session> | null = null;
const listeners = new Set<() => void>();
const signOutHooks = new Set<() => Promise<void> | void>();

function set(next: Session) {
  state = next;
  listeners.forEach((l) => l());
}

export function getSession(): Session {
  return state;
}

export function useSession(): Session {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => state,
  );
}

/** Loads the token once per JS runtime (the app, or a background task run). */
export function loadSession(): Promise<Session> {
  if (state.status !== 'loading') return Promise.resolve(state);
  loading ??= (async () => {
    const token = await SecureStore.getItemAsync(TOKEN, STORE);
    if (!token) {
      set({ status: 'unpaired' });
      return state;
    }
    const cached = await AsyncStorage.getItem(ME);
    // Keep the extension's copy of the hub URL in step with this build
    if ((await SecureStore.getItemAsync(API, STORE)) !== API_BASE) await SecureStore.setItemAsync(API, API_BASE, STORE);
    set({ status: 'paired', token, me: cached ? (JSON.parse(cached) as Me) : null });
    return state;
  })().finally(() => {
    loading = null;
  });
  return loading;
}

export async function savePairing(token: string, me: Me): Promise<void> {
  await SecureStore.setItemAsync(API, API_BASE, STORE);
  await SecureStore.setItemAsync(TOKEN, token, STORE);
  await AsyncStorage.setItem(ME, JSON.stringify(me));
  set({ status: 'paired', token, me });
}

export async function updateMe(me: Me): Promise<void> {
  if (state.status !== 'paired') return;
  await AsyncStorage.setItem(ME, JSON.stringify(me));
  set({ ...state, me });
}

/** Other modules register cleanup (queue, calendars, background task) so this file stays dependency-free. */
export function onSignOut(hook: () => Promise<void> | void): void {
  signOutHooks.add(hook);
}

/** Forgets this device locally. Called after DELETE /v1/me, or when the hub says the token is gone. */
export async function signOut(reason?: 'revoked'): Promise<void> {
  if (state.status === 'unpaired') return;
  await SecureStore.deleteItemAsync(TOKEN, STORE);
  await AsyncStorage.removeItem(ME);
  for (const hook of signOutHooks) {
    try {
      await hook();
    } catch {
      // Cleanup is best effort; the token is already gone
    }
  }
  set({ status: 'unpaired', reason });
}
