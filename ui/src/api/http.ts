export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly endpoint: string,
    /** How long the server asked to wait before asking again (Retry-After), in milliseconds. */
    readonly retryAfterMs?: number,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

/**
 * The server answered, but does not implement the endpoint (404/405/501).
 * Screens render this as "not available on this server" instead of a failure.
 */
export class NotAvailableError extends ApiError {
  constructor(endpoint: string, status: number) {
    super(`${endpoint} is not available on this server`, status, endpoint);
    this.name = 'NotAvailableError';
  }
}

/** The orchestrator answered 401: single sign-on is on and the session is missing or over. */
export class UnauthenticatedError extends ApiError {
  constructor(endpoint: string) {
    super('sign in required', 401, endpoint);
    this.name = 'UnauthenticatedError';
  }
}

let onUnauthenticated: (() => void) | null = null;

/** Called once per 401, so the app can send the user to the sign-in page. */
export function setUnauthenticatedHandler(handler: (() => void) | null): void {
  onUnauthenticated = handler;
}

// Since when the orchestrator says what it shows was not checked against its Redis (the answer carries `stale`), or null.
// A page answers from what the API process holds while Redis does not answer; the shell says so.
let stale: string | null = null;
const staleListeners = new Set<() => void>();

export function staleSince(): string | null {
  return stale;
}

export function subscribeStale(listener: () => void): () => void {
  staleListeners.add(listener);
  return () => {
    staleListeners.delete(listener);
  };
}

/** Takes the `stale` an answer of the UI's reads carries; an answer of those reads without it says Redis is back. */
function noteStale(body: unknown): void {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return;
  const b = body as Record<string, unknown>;
  const reads = ['rules', 'tasks', 'events'].some(key => Array.isArray(b[key]));
  const next = typeof b.stale === 'string' ? b.stale : reads ? null : stale;
  if (next === stale) return;
  stale = next;
  staleListeners.forEach(listener => listener());
}

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'DELETE';
  body?: unknown;
  token?: string;
  tenant?: string;
  timeoutMs?: number;
  /** Return the parsed body for these non-2xx statuses instead of throwing. */
  acceptStatus?: number[];
}

export interface JsonResponse<T> {
  status: number;
  body: T;
}

/** The longest a refused read waits before it asks once more. */
const MAX_RETRY_WAIT_MS = 5000;

/**
 * One request; a read the server refused with 503 and a Retry-After (the orchestrator answering as many requests as it may)
 * is asked once more after that wait, and then fails as it does today. A write is never asked twice.
 */
export async function requestJson<T>(url: string, opts: RequestOptions = {}): Promise<JsonResponse<T>> {
  try {
    return await requestOnce<T>(url, opts);
  } catch (err) {
    const wait = err instanceof ApiError ? err.retryAfterMs : undefined;
    if (err instanceof ApiError && err.status === 503 && wait !== undefined && (opts.method ?? 'GET') === 'GET') {
      await new Promise(resolve => setTimeout(resolve, Math.min(wait, MAX_RETRY_WAIT_MS)));
      return requestOnce<T>(url, opts);
    }
    throw err;
  }
}

/** Seconds in a Retry-After header as milliseconds; undefined when it has none or says a date. */
function retryAfter(res: Response): number | undefined {
  const seconds = Number(res.headers.get('Retry-After'));
  return res.headers.get('Retry-After') && Number.isFinite(seconds) && seconds >= 0 ? seconds * 1000 : undefined;
}

async function requestOnce<T>(url: string, opts: RequestOptions): Promise<JsonResponse<T>> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), opts.timeoutMs ?? 15000);
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
  if (opts.token) headers.Authorization = `Bearer ${opts.token}`;
  if (opts.tenant) headers['X-Tenant-ID'] = opts.tenant;

  let res: Response;
  try {
    res = await fetch(url, {
      method: opts.method ?? 'GET',
      headers,
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
      signal: controller.signal,
    });
  } catch (err) {
    const reason = controller.signal.aborted ? 'request timed out' : 'service unreachable';
    throw new ApiError(`${reason} (${url})`, 0, url);
  } finally {
    clearTimeout(timer);
  }

  const text = await res.text();
  let body: unknown = text;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    // Plain-text bodies (e.g. "OK" from a liveness probe) are passed through.
  }

  if (res.ok || opts.acceptStatus?.includes(res.status)) {
    if (url.includes('/v1/ui/')) noteStale(body);
    return { status: res.status, body: body as T };
  }
  if (res.status === 404 || res.status === 405 || res.status === 501) {
    // A route the server does not have answers 404 {"detail": "Not Found"} (or nothing at all). A 404 that says what
    // is missing ("no rule gitea/redis-hash") is the route answering: a rule that is not there, or not the viewer's.
    const detail = errorMessage(body);
    if (res.status === 404 && detail && detail !== 'Not Found') throw new ApiError(detail, 404, url);
    throw new NotAvailableError(url, res.status);
  }
  if (res.status === 401 && errorMessage(body) === 'sign in required') {
    // The orchestrator's single sign-on; a gateway 401 is about the bearer token instead.
    onUnauthenticated?.();
    throw new UnauthenticatedError(url);
  }
  const detail = errorMessage(body);
  if (!detail && res.status >= 500) {
    // A proxy in front of a stopped service answers 5xx with no body.
    throw new ApiError(`no usable response from ${url} (HTTP ${res.status}) — is the service running?`, res.status, url, retryAfter(res));
  }
  throw new ApiError(detail || `HTTP ${res.status}`, res.status, url, retryAfter(res));
}

function errorMessage(body: unknown): string {
  if (typeof body === 'string') return body.trim();
  if (body && typeof body === 'object') {
    const b = body as Record<string, unknown>;
    if (typeof b.detail === 'string') return b.detail;
    if (Array.isArray(b.detail)) return b.detail.map(d => (d as { msg?: string }).msg ?? String(d)).join('; ');
    if (typeof b.message === 'string') return b.message;
  }
  return '';
}

export function isNotAvailable(err: unknown): err is NotAvailableError {
  return err instanceof NotAvailableError;
}
