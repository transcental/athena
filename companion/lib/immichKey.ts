// Pure (no React Native imports) so it runs under `node --test`.
import type { ImmichKeyState } from './restore';

/** What the settings screen says about the person's own Immich key. `problem` means show it as an error. */
export function immichKeyNote(key: ImmichKeyState | undefined): { text: string; problem: boolean } {
  if (key?.set && key.status === 'rejected') return { text: 'Your Immich key stopped working: set a new one or remove it.', problem: true };
  if (key?.set) return { text: 'Your key is set.', problem: false };
  return { text: "No key set: your photos are saved with the household's account.", problem: false };
}
