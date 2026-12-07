import { API_BASE } from './config';
import { ApiError, parseError } from './errors';
import type { JoinResponse, LinkResponse } from './linking';
import { getSession, signOut, type ImmichKeyState, type Me, type Person } from './session';

export { ApiError };

type Options = { method?: string; json?: unknown; form?: FormData; auth?: boolean; timeoutMs?: number };

export function authHeader(): Record<string, string> {
  const s = getSession();
  return s.status === 'paired' ? { Authorization: `Bearer ${s.token}` } : {};
}

/** parseError, plus signing out when the hub says the token is gone. */
export async function errorFrom(status: number, body: string, headers?: Record<string, string> | Headers): Promise<ApiError> {
  const error = parseError(status, body, headers);
  if (status === 401) await signOut('revoked');
  return error;
}

export async function request<T>(path: string, opts: Options = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json', ...(opts.auth === false ? {} : authHeader()) };
  let body: BodyInit | undefined;
  if (opts.json !== undefined) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(opts.json);
  } else if (opts.form) {
    body = opts.form;
  }
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), opts.timeoutMs ?? 30_000);
  let res: Response;
  try {
    res = await fetch(API_BASE + path, { method: opts.method ?? 'GET', headers, body, signal: abort.signal });
  } catch (e) {
    // Shown to the user as a connection problem; logcat/Console keeps the real reason
    console.log(`request ${opts.method ?? 'GET'} ${path} failed before a response: ${e instanceof Error ? e.message : String(e)}`);
    throw new ApiError(0, 'network');
  } finally {
    clearTimeout(timer);
  }
  const text = await res.text();
  if (!res.ok) throw await errorFrom(res.status, text, res.headers);
  return (text ? JSON.parse(text) : undefined) as T;
}

// ---- Typed calls (backend/API.md) ---------------------------------------------------

export type PairResponse = { token: string; clientId: string; person: Person; isAdmin?: boolean };
export type MyPhoto = {
  id: string;
  seq: number;
  receivedAt: string;
  immich: 'pending' | 'uploaded' | 'failed';
  hidden: boolean;
  thumbUrl: string;
};
export type FeedbackStatus = 'received' | 'triaged' | 'building' | 'shipped' | 'declined';
export type FeedbackItem = {
  id: string;
  receivedAt: string;
  category: 'idea' | 'bug' | 'other';
  text: string;
  status: FeedbackStatus;
  statusNote: string | null;
  statusUpdatedAt: string | null;
};

export const api = {
  pair: (body: { code: string; deviceName: string; personName: string; platform: 'ios' | 'android'; appVersion: string }) =>
    request<PairResponse>('/v1/pair', { method: 'POST', json: body, auth: false }),
  // Linking devices to one person: a code from one device, then a new phone uses it (link) or a paired one (join)
  link: (body: { code: string; deviceName: string; platform: 'ios' | 'android'; appVersion: string }) =>
    request<LinkResponse>('/v1/link', { method: 'POST', json: body, auth: false }),
  linkCode: () => request<{ code: string; expiresInS: number }>('/v1/me/link-code', { method: 'POST' }),
  join: (code: string) => request<JoinResponse>('/v1/me/join', { method: 'POST', json: { code } }),
  me: () => request<Me>('/v1/me'),
  updateMe: (body: { deviceName?: string; personName?: string }) => request<Me>('/v1/me', { method: 'PATCH', json: body }),
  unpair: () => request<void>('/v1/me', { method: 'DELETE' }),
  myPhotos: (limit = 50) => request<{ items: MyPhoto[] }>(`/v1/me/photos?limit=${limit}`),
  hidePhoto: (id: string) => request<void>(`/v1/me/photos/${encodeURIComponent(id)}/hide`, { method: 'POST' }),
  putSnapshot: (snapshot: unknown) => request<void>('/v1/me/calendar-snapshot', { method: 'PUT', json: snapshot }),
  deleteSnapshot: () => request<void>('/v1/me/calendar-snapshot', { method: 'DELETE' }),
  sendFeedback: (form: FormData) => request<{ id: string }>('/v1/feedback', { method: 'POST', form, timeoutMs: 120_000 }),
  myFeedback: () => request<{ items: FeedbackItem[] }>('/v1/me/feedback'),
  // The hub checks the key with Immich before saving it, so allow for a slow Immich
  setImmichKey: (key: string) =>
    request<{ immichKey: ImmichKeyState }>('/v1/me/immich-key', { method: 'PUT', json: { key }, timeoutMs: 45_000 }),
  removeImmichKey: () => request<void>('/v1/me/immich-key', { method: 'DELETE' }),
};

const MESSAGES: Record<string, string> = {
  network: "Couldn't reach the frame's server. Check your connection.",
  invalid_code: "That code didn't work. Codes last 10 minutes and work once: ask the frame for a new one.",
  rate_limited: 'Too many tries. Wait a few minutes and try again.',
  daily_limit: "You've hit today's limit. Try again tomorrow.",
  one_at_a_time: 'Another upload from this phone is still going.',
  too_large: 'That file is too big.',
  unsupported_type: "That isn't a photo the frame can show (JPEG, HEIC, PNG, WebP or AVIF).",
  unreadable_image: "The server couldn't read that photo.",
  too_many_pixels: 'That photo has too many pixels.',
  low_disk: 'The server is low on space. Try again later.',
  unauthorized: 'This phone was unpaired.',
  invalid_key: "Immich didn't accept that key. Check you copied all of it.",
  album_not_shared: "That key works, but your Immich account can't see the household album. Ask Amber to share it with you.",
  album_not_shared_as_editor:
    "Your Immich account can see the household album but can't add to it. Ask Amber to make you an editor of it.",
  immich_unreachable: "The server couldn't reach Immich to check the key. Try again in a bit.",
  not_configured: "The server isn't set up for personal Immich keys.",
  no_person: "This phone isn't linked to a person. Unpair and pair it again.",
  invalid_request: "That wasn't accepted. Check it and try again.",
  same_person: 'This phone is already linked to the device that made that code.',
};

/** `overrides` swaps wording for one screen, e.g. LINK_MESSAGES so a bad link code doesn't say to ask the frame. */
export function describeError(e: unknown, overrides?: Record<string, string>): string {
  if (e instanceof ApiError) return overrides?.[e.code] ?? MESSAGES[e.code] ?? `Something went wrong (${e.code}).`;
  return 'Something went wrong.';
}
