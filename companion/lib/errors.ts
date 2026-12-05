// Pure (no React Native imports) so the upload queue can be tested under `node --test`.

/** A failed call. `code` is the hub's `detail` (e.g. `daily_limit`), or `network` / `http_<status>`. */
export class ApiError extends Error {
  // Plain fields, not parameter properties: Node's type stripping doesn't support those
  status: number;
  code: string;
  retryAfter?: number;

  constructor(status: number, code: string, retryAfter?: number) {
    super(code);
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

type HeaderBag = Record<string, string> | { get(name: string): string | null };

function header(headers: HeaderBag | undefined, name: string): string | undefined {
  if (!headers) return undefined;
  if (typeof (headers as { get?: unknown }).get === 'function') return (headers as { get(n: string): string | null }).get(name) ?? undefined;
  const bag = headers as Record<string, string>;
  const wanted = name.toLowerCase();
  for (const key of Object.keys(bag)) if (key.toLowerCase() === wanted) return bag[key];
  return undefined;
}

/** Turns an error response into an ApiError. No side effects: callers decide what a 401 means. */
export function parseError(status: number, body: string, headers?: HeaderBag): ApiError {
  let code = `http_${status}`;
  try {
    const detail = (JSON.parse(body) as { detail?: unknown }).detail;
    if (typeof detail === 'string') code = detail;
  } catch {
    // Not JSON (a proxy error page, say)
  }
  const raw = header(headers, 'retry-after');
  const retryAfter = raw ? Number(raw) : undefined;
  return new ApiError(status, code, retryAfter !== undefined && Number.isFinite(retryAfter) ? retryAfter : undefined);
}
