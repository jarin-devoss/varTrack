import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, isNotAvailable, requestJson, staleSince, subscribeStale } from './http';

/** What the orchestrator answers is what the UI makes of it: a 404 that carries an answer is not a missing route. */
function answer(status: number, body: unknown) {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })));
}

afterEach(() => vi.unstubAllGlobals());

describe('a 404', () => {
  it('that FastAPI gives a route it does not have is "not available on this server"', async () => {
    answer(404, { detail: 'Not Found' });
    const error = await requestJson('/api/orchestrator/v1/ui/rules/x').catch(e => e);
    expect(isNotAvailable(error)).toBe(true);
  });

  it('that says what is missing is that answer, so the page can say "no rule named …"', async () => {
    answer(404, { detail: 'no rule gitea/redis-hash' });
    const error = await requestJson('/api/orchestrator/v1/ui/rules/gitea/redis-hash').catch(e => e);
    expect(isNotAvailable(error)).toBe(false);
    expect(error).toBeInstanceOf(ApiError);
    expect(error.status).toBe(404);
    expect(error.message).toBe('no rule gitea/redis-hash');
  });

  it('with no body at all stays "not available" (a proxy in front of an older server)', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 404 })));
    expect(isNotAvailable(await requestJson('/x').catch(e => e))).toBe(true);
  });

  it('is still accepted when the caller asks for it', async () => {
    answer(404, { detail: 'no such task' });
    const { status } = await requestJson('/x', { acceptStatus: [404] });
    expect(status).toBe(404);
  });
});

describe('other statuses', () => {
  it('405 and 501 stay "not available"', async () => {
    for (const status of [405, 501]) {
      answer(status, { detail: 'nope' });
      expect(isNotAvailable(await requestJson('/x').catch(e => e))).toBe(true);
    }
  });

  it('a 403 carries its reason', async () => {
    answer(403, { detail: 'permission denied: wes may not push to main' });
    const error = await requestJson('/x').catch(e => e);
    expect(error.status).toBe(403);
    expect(error.message).toBe('permission denied: wes may not push to main');
  });
});

describe('a read the server refused for want of room', () => {
  const busy = () => new Response(JSON.stringify({ detail: 'this process is answering as many requests as it may' }), {
    status: 503, headers: { 'Content-Type': 'application/json', 'Retry-After': '1' } });

  afterEach(() => vi.useRealTimers());

  it('is asked once more after the wait the server named', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn().mockResolvedValueOnce(busy()).mockResolvedValueOnce(new Response('{"ok":true}', { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const result = requestJson<{ ok: boolean }>('/x');
    await vi.advanceTimersByTimeAsync(999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(2);
    expect((await result).body.ok).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('fails as it did when the second ask is refused too', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn().mockImplementation(async () => busy());
    vi.stubGlobal('fetch', fetchMock);
    const result = requestJson('/x').catch(e => e);
    await vi.advanceTimersByTimeAsync(1500);
    const error = await result;
    expect(error).toBeInstanceOf(ApiError);
    expect(error.status).toBe(503);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('is never asked twice when it is a write', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => busy());
    vi.stubGlobal('fetch', fetchMock);
    const error = await requestJson('/x', { method: 'POST', body: {} }).catch(e => e);
    expect(error.status).toBe(503);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('is not asked again when the 503 names no wait (a service that is down)', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => new Response(JSON.stringify({ detail: 'permissions are unavailable' }), { status: 503 }));
    vi.stubGlobal('fetch', fetchMock);
    const error = await requestJson('/x').catch(e => e);
    expect(error.status).toBe(503);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('a page answered from what the orchestrator holds', () => {
  it('says since when, and stops saying so when an answer comes without it', async () => {
    const seen: Array<string | null> = [];
    const stop = subscribeStale(() => seen.push(staleSince()));

    answer(200, { tasks: [], stale: '2026-12-27T10:00:00Z' });
    await requestJson('http://orchestrator/v1/ui/tasks');
    expect(staleSince()).toBe('2026-12-27T10:00:00Z');

    answer(200, { events: [] });
    await requestJson('http://orchestrator/v1/ui/events');
    expect(staleSince()).toBeNull();
    expect(seen).toEqual(['2026-12-27T10:00:00Z', null]);
    stop();
  });

  it('is not cleared by an answer that could not have carried it', async () => {
    answer(200, { rules: [], stale: '2026-12-27T10:00:00Z' });
    await requestJson('http://orchestrator/v1/ui/rules');
    answer(200, { enabled: true, authenticated: true });
    await requestJson('http://orchestrator/v1/ui/auth/session');
    expect(staleSince()).toBe('2026-12-27T10:00:00Z');

    answer(200, { rules: [] });
    await requestJson('http://orchestrator/v1/ui/rules');
    expect(staleSince()).toBeNull();
  });
});
