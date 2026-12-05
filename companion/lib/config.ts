import Constants from 'expo-constants';

type Extra = { apiBase?: string; apiHost?: string | null; appGroup?: string; keychainGroup?: string | null };
const extra = (Constants.expoConfig?.extra ?? {}) as Extra;

/** The hub, fixed at build time from EXPO_PUBLIC_ATHENA_API. Empty when the build wasn't given one. */
export const API_BASE = extra.apiBase ?? '';
export const API_HOST = extra.apiHost ?? null;
export const APP_GROUP = extra.appGroup ?? '';
export const KEYCHAIN_GROUP = extra.keychainGroup ?? undefined;
