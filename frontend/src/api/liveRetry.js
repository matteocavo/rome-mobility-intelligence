/**
 * Issue #106: bounded automatic re-reads of the live scoring read.
 *
 * After a spin-down the first read can fail before the backend ever sees it (network
 * error or browser timeout while the container starts), or end with a cache-only
 * re-read that cannot succeed yet. The page then re-runs the live read in the
 * background, spaced out, within a fixed wall-clock budget, and stops: no polling, no
 * keep-alive.
 *
 * Two separate limits:
 * - VISIBLE_WAIT_MS (40 s from page start): the only time the page shows its compact
 *   "updating" state instead of archive data. After it the page is usable and labels
 *   what it shows; recovery continues in the background.
 * - AUTO_RETRY_BUDGET_MS (240 s from the first read of the cycle): request durations
 *   included. No re-read starts after it and an automatic read still running at that
 *   moment is cancelled, so the cycle always ends by then.
 *
 * Warehouse safety (app/api/routes/public.py, app/services/public_population.py):
 * - `cache=only` never starts a build: memory cache or retained snapshot, else 503.
 * - `cache=prefer` (a normal first read) starts a build only with no cache, outside the
 *   30 s failure cooldown and with the build lock free; the lock never runs two builds.
 * - Every failure of a build reaches the browser as a 503/504 with CORS headers and a
 *   Retry-After (cooldown or remaining build budget), never as a network error.
 * Re-reads are cache-only, except at most one per visit that uses `cache=prefer`: after
 * the application's own 503 without Retry-After (exact JSON detail, CORS-readable; a
 * proxy error page has neither, and reaches the page as a network error). That answer
 * proves the backend is alive, has no data, is not building and is not cooling down after
 * a failure, so nobody will build unless asked: this covers a first read lost while the
 * container starts. A network error never earns a prefer re-read: the next cache-only
 * re-read either succeeds or produces that idle answer.
 * So automatic re-reads start at most one build per visit, and only when the organic
 * read's build never started or failed. The return re-read uses the same allowance.
 */
export const VISIBLE_WAIT_MS = 40000;
export const AUTO_RETRY_BUDGET_MS = 240000;
// The single return re-read (tab visible again / network back) is cancelled after 75 s.
export const RETURN_READ_BUDGET_MS = 75000;
// Never more than 30 s between attempts, so a recovered backend is noticed within 30 s
// plus one read. The wall-clock budget, not this list, normally ends the cycle.
export const AUTO_RETRY_DELAYS_MS = [10000, 15000, 20000, 30000, 30000, 30000, 30000, 30000, 30000, 30000];
const TRANSIENT = new Set(['network', 'timeout', 'gateway', 'unavailable', 'dependency_timeout']);

export function isTransient(failure) {
  return TRANSIENT.has(failure);
}

/** Failures after which the backend may have received the read (build running or failed). */
export function mayHaveReachedBackend(failure) {
  return TRANSIENT.has(failure) && failure !== 'network';
}

/** The application's own 503 without Retry-After: alive, no data, not building, not cooling down. */
export function backendIdle(error) {
  return error?.failure === 'unavailable' && error?.appUnavailable === true &&
    (error?.retryAfterMs === null || error?.retryAfterMs === undefined);
}

/**
 * Mode of the next re-read: 'idle-prefer' or 'cache-only'.
 * `idle`: this failure is the application's 503 without Retry-After (backendIdle);
 * `idlePreferUsed`: the one prefer re-read of the visit was already spent.
 */
export function rereadMode(_failure, { idle = false, idlePreferUsed = false } = {}) {
  return idle && !idlePreferUsed ? 'idle-prefer' : 'cache-only';
}

// Nobody is building: the idle prefer re-read goes out quickly instead of after the
// planned delay.
export const IDLE_PREFER_DELAY_MS = 2000;

/**
 * Next automatic re-read after a failed automatic read, or null when the cycle ends.
 * `elapsedMs`: time since the first read of the cycle.
 */
export function autoRetryPlan(failure, attemptsDone, state = {}) {
  if (!TRANSIENT.has(failure)) return null;
  if (!Number.isInteger(attemptsDone) || attemptsDone < 0 || attemptsDone >= AUTO_RETRY_DELAYS_MS.length) return null;
  const delay = AUTO_RETRY_DELAYS_MS[attemptsDone];
  if ((state.elapsedMs ?? 0) + delay >= AUTO_RETRY_BUDGET_MS) return null;
  const mode = rereadMode(failure, state);
  return { delay: mode === 'idle-prefer' ? Math.min(delay, IDLE_PREFER_DELAY_MS) : delay, cacheOnly: mode === 'cache-only', mode };
}
