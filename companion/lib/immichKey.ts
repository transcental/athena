// Pure (no React Native imports) so it runs under `node --test`.
import type { ImmichKeyState } from './restore';

/** Shown when the hub takes personal keys, and to anyone with a key saved, so they can always remove it. */
export function showImmichKey(key: ImmichKeyState | undefined): boolean {
  return !!key && (key.available || key.set);
}

/** What the settings screen says about the person's own Immich key. `problem` means show it as an error. */
export function immichKeyNote(key: ImmichKeyState | undefined): { text: string; problem: boolean } {
  if (!key?.set) return { text: "No key set: your photos are saved with the household's account.", problem: false };
  if (!key.available) return { text: 'Your Immich key stopped working: remove it.', problem: true };
  if ((key.status ?? 'ok') !== 'ok') return { text: 'Your Immich key stopped working: set a new one or remove it.', problem: true };
  return { text: 'Your key is set.', problem: false };
}
