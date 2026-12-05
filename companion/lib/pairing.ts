// Pure helpers (no React Native imports) so they run under `node --test`.

// The hub's alphabet (backend/athena_hub/auth.py): no 0, 1, I, L or O
export const CODE_ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ';
export const CODE_LENGTH = 8;

/** Uppercases and drops anything outside the alphabet, like the hub does. */
export function normaliseCode(input: string): string {
  return [...input.toUpperCase()].filter((ch) => CODE_ALPHABET.includes(ch)).join('');
}

export function isValidCode(code: string): boolean {
  return code.length === CODE_LENGTH && normaliseCode(code) === code;
}

/**
 * Pulls the pairing code out of a scanned QR or opened link.
 *
 * Only `athena://pair?c=CODE` and `https://<this build's hub>/p#CODE` are accepted. The hub URL is fixed
 * at build time and never taken from the QR, so a planted code can't point the app at another server.
 */
export function codeFromScan(data: string, hubHost: string | null): string | null {
  let url: URL;
  try {
    url = new URL(data.trim());
  } catch {
    return null;
  }
  let raw: string | null = null;
  if (url.protocol === 'athena:') {
    // athena://pair?c=… parses with "pair" as the host
    if (url.host === 'pair' || url.pathname.replace(/^\/+/, '') === 'pair') raw = url.searchParams.get('c');
  } else if (url.protocol === 'https:' && hubHost && url.host === hubHost && /^\/p\/?$/.test(url.pathname)) {
    raw = url.hash.replace(/^#/, '');
  }
  if (!raw) return null;
  const code = normaliseCode(raw);
  return code.length === CODE_LENGTH && raw.trim().length === CODE_LENGTH ? code : null;
}
