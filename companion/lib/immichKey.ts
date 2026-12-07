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

/** How to add a key; nothing when the only thing left to do is remove one. */
export function immichKeyIntro(key: ImmichKeyState | undefined): string | null {
  if (!key?.available) return null;
  return 'Add your own Immich API key and the photos you send go to your Immich account, and still to the household album. The household album has to be shared with your Immich account first, as an editor.';
}

/** The Immich API key permissions the hub uses (athena_hub/immich.py): two to send photos, two to check the key. */
export const IMMICH_KEY_SCOPES =
  'Make the key in Immich under Account settings → API keys, with asset.upload and albumAsset.create (to send your photos to the album) and user.read and album.read (so the hub can check it when you save it).';

/** The unpair confirmation. Unpairing a person's last device removes their key (pairing again makes a new person). */
export function unpairMessage(key: ImmichKeyState | undefined): string {
  const text = "It stops sending photos and calendars. Photos you've already sent stay on the frame.";
  if (!key?.set) return text;
  return `${text} If it's your only device, your Immich key is removed too, and photos still waiting for your own Immich account go to the household's instead.`;
}
