/**
 * Reader for the persistent Gold historical snapshot published as a static same-origin file.
 * It never calls the Render API or Databricks. Historical aggregates only: the freshness
 * thresholds below never apply to operational scoring (whose 7200 s gate is unchanged).
 */
import { parseObserved, type AnalyticsView, type ObservedAnalytics } from './analytics';

export type GoldSnapshotErrorCode = 'GOLD_SNAPSHOT_MISSING' | 'GOLD_SNAPSHOT_HTTP' | 'GOLD_SNAPSHOT_NETWORK' |
  'GOLD_SNAPSHOT_TIMEOUT' | 'GOLD_SNAPSHOT_TOO_LARGE' | 'GOLD_SNAPSHOT_CHECKSUM' | 'GOLD_SNAPSHOT_INVALID';
export class GoldSnapshotError extends Error {
  constructor(readonly code: GoldSnapshotErrorCode) { super(code); }
}
export type SnapshotStatus = 'FRESH' | 'DELAYED' | 'OBSOLETE' | 'UNVERIFIABLE';
export type FreshnessIssue = 'CLOCK_SKEW' | 'INVALID_TIME';
export const FRESH_SECONDS = 6 * 3600;
export const DELAYED_SECONDS = 24 * 3600;
/** Tolerated difference between the device clock and a snapshot timestamp in the future. */
export const CLOCK_SKEW_TOLERANCE_SECONDS = 300;
export const MAX_SNAPSHOT_BYTES = 1_000_000;
const VIEWS: AnalyticsView[] = ['overview', 'routes', 'stops', 'temporal'];
const SOURCE_TABLE = 'rome_transport.silver.realtime_enriched_observations';
const SHA256 = /^[0-9a-f]{64}$/;
const SEGMENT = /^[A-Za-z0-9._-]+$/;
const POSITIVE_RUN_ID = /^(?!0+$)[0-9]{1,20}$/;  // the publisher refuses run id 0
const CHECKSUM_LINE = /^([0-9a-f]{64}) {2}observed\.json\n?$/;
// ISO-8601 instant with an explicit offset, as serialised by the Python contract.
const INSTANT = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,6})?(?:Z|[+-](\d{2}):(\d{2}))$/;
const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;
/** Real calendar day (Date.parse silently rolls 2026-02-30 over to March). */
const calendarDay = (y: string, m: string, d: string) => {
  const day = new Date(Date.UTC(+y, +m - 1, +d));
  return day.getUTCFullYear() === +y && day.getUTCMonth() === +m - 1 && day.getUTCDate() === +d;
};
const MAX_TEMPORAL_ROWS = 1488;
const TEMPORAL_COLUMNS = ['key', 'service_date', 'weekday', 'hour', 'total', 'known', 'missing', 'major', 'mean_seconds',
  'median_seconds', 'p90_seconds', 'first_feed', 'last_feed', 'ops_release_id', 'ops_source_version', 'ops_metric_definition'];
// Closed key sets of the Python contract (app/contracts/gold_snapshot.py, app/contracts/analytics.py).
const ROOT_KEYS = ['schema_version', 'kind', 'refresh_id', 'refreshed_at', 'source_watermark', 'source_table', 'source_version',
  'scoring_version', 'gold_versions', 'quality_status', 'dashboard_ready', 'ops_status', 'generated_at', 'producer_job_run_id',
  'payload_sha256', 'attribution', 'views', 'temporal_source'];
const VIEW_KEYS = ['coverage', 'view', 'release_id', 'source_table', 'source_version', 'scoring_version', 'gold_versions',
  'refreshed_at', 'source_watermark', 'query_generated_at', 'metric_definition', 'weighting', 'timezone', 'period_from',
  'period_to', 'items', 'daily', 'hourly', 'heatmap'];
const ITEM_KEYS = ['key', 'name', 'total', 'known', 'missing', 'major', 'major_rate', 'mean_seconds', 'median_seconds',
  'p90_seconds', 'first_feed', 'last_feed', 'service_date', 'weekday', 'hour'];
const BUCKET_KEYS = ['key', 'total', 'known', 'major', 'major_rate'];

export interface GoldSnapshot {
  schema_version: 1;
  kind: 'gold_observed_history_snapshot';
  refresh_id: string;
  refreshed_at: string;
  source_watermark: string;
  source_table: string;
  source_version: number;
  scoring_version: number;
  gold_versions: Record<string, number>;
  quality_status: 'PASSED';
  dashboard_ready: 'YES';
  ops_status: 'PINNED_INPUT_ALIGNED';
  generated_at: string;
  producer_job_run_id: string;
  payload_sha256: string;
  attribution: Record<string, unknown>;
  views: Record<AnalyticsView, ObservedAnalytics>;
  temporal_source: { columns: string[]; period_from: string | null; period_to: string | null; rows: unknown[][] };
}
export interface LoadedGoldSnapshot {
  snapshot: GoldSnapshot;
  checksum: string;
  status: SnapshotStatus;
  /** null when freshness cannot be verified (never an artificial age). */
  ageSeconds: number | null;
  issue?: FreshnessIssue;
}
export interface FreshnessResult { status: SnapshotStatus; ageSeconds: number | null; issue?: FreshnessIssue }

/**
 * Freshness of the historical watermark against the device clock.
 * - Invalid or non-finite instants: UNVERIFIABLE / INVALID_TIME.
 * - A watermark (or Gold refresh) more than CLOCK_SKEW_TOLERANCE_SECONDS in the future means the
 *   device clock and the data disagree: UNVERIFIABLE / CLOCK_SKEW, never FRESH. The snapshot is
 *   not discarded: its effective timestamps stay visible.
 * - Within the tolerance a slightly future watermark counts as age 0.
 */
export function snapshotStatus(sourceWatermark: string, now: number, refreshedAt?: string): FreshnessResult {
  const watermark = Date.parse(sourceWatermark);
  const refreshed = refreshedAt === undefined ? watermark : Date.parse(refreshedAt);
  if (!Number.isFinite(now) || !Number.isFinite(watermark) || !Number.isFinite(refreshed))
    return { status: 'UNVERIFIABLE', ageSeconds: null, issue: 'INVALID_TIME' };
  const tolerance = CLOCK_SKEW_TOLERANCE_SECONDS * 1000;
  if (watermark - now > tolerance || refreshed - now > tolerance)
    return { status: 'UNVERIFIABLE', ageSeconds: null, issue: 'CLOCK_SKEW' };
  const ageSeconds = Math.max(0, Math.floor((now - watermark) / 1000));
  return { ageSeconds, status: ageSeconds <= FRESH_SECONDS ? 'FRESH' : ageSeconds <= DELAYED_SECONDS ? 'DELAYED' : 'OBSOLETE' };
}

async function sha256Hex(bytes: ArrayBuffer): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
  return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, '0')).join('');
}
const invalid = () => new GoldSnapshotError('GOLD_SNAPSHOT_INVALID');
/** Same instants as the Python contract: real date, hour < 24, offset < 24:00 with minutes < 60. */
const time = (v: unknown): boolean => {
  const m = typeof v === 'string' ? INSTANT.exec(v) : null;
  if (!m || !calendarDay(m[1], m[2], m[3]) || +m[4] > 23 || +m[5] > 59 || +m[6] > 59) return false;
  if (m[8] !== undefined && (+m[8] > 23 || +m[9] > 59)) return false;
  return Number.isFinite(Date.parse(v as string));
};
const nullableTime = (v: unknown) => v === null || time(v);
const smallInt = (v: unknown, min: number, max: number) => typeof v === 'number' && Number.isInteger(v) && v >= min && v <= max;
const count = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0;
const isObject = (v: unknown): v is Record<string, any> => typeof v === 'object' && v !== null && !Array.isArray(v);
const sameKeys = (v: Record<string, unknown>, keys: string[]) => {
  const own = Object.keys(v);
  return own.length === keys.length && keys.every(k => Object.prototype.hasOwnProperty.call(v, k));
};
const isoDate = (v: unknown): boolean => {
  const m = typeof v === 'string' ? ISO_DATE.exec(v) : null;
  return !!m && calendarDay(m[1], m[2], m[3]);
};
/** Item fields the shared live parser does not check strictly (it is left unchanged). */
const itemFields = (i: Record<string, any>) => text(i.key, 128) && (i.name === null || text(i.name, 512)) &&
  nullableTime(i.first_feed) && nullableTime(i.last_feed) && (i.service_date === null || isoDate(i.service_date)) &&
  (i.weekday === null || smallInt(i.weekday, 1, 7)) && (i.hour === null || smallInt(i.hour, 0, 23));
const text = (v: unknown, max: number) => typeof v === 'string' && v.length <= max;

/** Snapshot-only structural checks on one view; the shared live parser stays unchanged. */
function viewShape(name: AnalyticsView, v: unknown): boolean {
  if (!isObject(v) || !sameKeys(v, VIEW_KEYS) || !isObject(v.gold_versions)) return false;
  const lists = [v.items, v.daily, v.hourly, v.heatmap];
  if (!lists.every(Array.isArray)) return false;
  if (![v.refreshed_at, v.source_watermark, v.query_generated_at].every(time)) return false;
  if (!v.items.every((i: unknown) => isObject(i) && sameKeys(i, ITEM_KEYS) && itemFields(i))) return false;
  if (![v.daily, v.hourly, v.heatmap].every((list: unknown[]) => list.every(b => isObject(b) && sameKeys(b, BUCKET_KEYS)))) return false;
  if (name === 'temporal')  // buckets over a service-date period, no per-row items
    return v.items.length === 0 && isoDate(v.period_from) && isoDate(v.period_to);
  if (v.daily.length || v.hourly.length || v.heatmap.length || v.period_from !== null || v.period_to !== null) return false;
  return name !== 'overview' || v.items.length === 1;  // overview is exactly one network row
}

function temporalSourceShape(t: unknown): boolean {
  if (!isObject(t) || !sameKeys(t, ['period_from', 'period_to', 'columns', 'rows'])) return false;
  if (!Array.isArray(t.columns) || t.columns.length !== TEMPORAL_COLUMNS.length || t.columns.some((c, i) => c !== TEMPORAL_COLUMNS[i])) return false;
  if (!Array.isArray(t.rows) || t.rows.length > MAX_TEMPORAL_ROWS || t.rows.some(r => !Array.isArray(r) || r.length !== TEMPORAL_COLUMNS.length)) return false;
  return (t.period_from === null && t.period_to === null) || (isoDate(t.period_from) && isoDate(t.period_to));
}

/** Verify bytes + checksum text, then the closed snapshot contract. Throws CHECKSUM (digest mismatch) or INVALID. */
export async function verifyGoldSnapshot(bytes: ArrayBuffer, checksumText: string): Promise<{ snapshot: GoldSnapshot; checksum: string }> {
  if (bytes.byteLength === 0 || bytes.byteLength > MAX_SNAPSHOT_BYTES) throw new GoldSnapshotError(bytes.byteLength === 0 ? 'GOLD_SNAPSHOT_INVALID' : 'GOLD_SNAPSHOT_TOO_LARGE');
  const match = typeof checksumText === 'string' ? CHECKSUM_LINE.exec(checksumText) : null;
  if (!match || !SHA256.test(match[1])) throw invalid();
  const actual = await sha256Hex(bytes);
  if (actual !== match[1]) throw new GoldSnapshotError('GOLD_SNAPSHOT_CHECKSUM');
  let raw: any;
  try { raw = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)); } catch { throw invalid(); }
  if (!isObject(raw) || !sameKeys(raw, ROOT_KEYS) || !isObject(raw.attribution) ||
      !sameKeys(raw.attribution, ['source', 'licence_note']) || !text(raw.attribution.source, 256) ||
      !text(raw.attribution.licence_note, 256) || !temporalSourceShape(raw.temporal_source) ||
      !isObject(raw.gold_versions) || Object.keys(raw.gold_versions).length > 16 ||
      !Object.keys(raw.gold_versions).every(k => k.startsWith('rome_transport.gold.')) ||
      !isObject(raw.views) || !sameKeys(raw.views, VIEWS) || !VIEWS.every(v => viewShape(v, raw.views[v])) ||
      typeof raw.producer_job_run_id !== 'string' || !POSITIVE_RUN_ID.test(raw.producer_job_run_id)) throw invalid();
  if (raw.schema_version !== 1 || raw.kind !== 'gold_observed_history_snapshot' || raw.quality_status !== 'PASSED' ||
      raw.dashboard_ready !== 'YES' || raw.ops_status !== 'PINNED_INPUT_ALIGNED' || raw.source_table !== SOURCE_TABLE ||
      typeof raw.refresh_id !== 'string' || !SEGMENT.test(raw.refresh_id) || !SHA256.test(raw.payload_sha256 ?? '') ||
      typeof raw.producer_job_run_id !== 'string' || ![raw.refreshed_at, raw.source_watermark, raw.generated_at].every(time) ||
      !count(raw.source_version) || !count(raw.scoring_version) || !raw.gold_versions ||
      !Object.values(raw.gold_versions).every(count) || !raw.views || !raw.temporal_source) throw invalid();
  const views = {} as Record<AnalyticsView, ObservedAnalytics>;
  try {
    for (const view of VIEWS) {
      const parsed = parseObserved(raw.views[view]);
      if (parsed.view !== view || parsed.release_id !== raw.refresh_id || parsed.source_version !== raw.source_version ||
          parsed.scoring_version !== raw.scoring_version || parsed.source_watermark !== raw.source_watermark ||
          parsed.refreshed_at !== raw.refreshed_at) throw invalid();
      views[view] = parsed;
    }
  } catch { throw invalid(); }
  return { snapshot: { ...raw, views } as GoldSnapshot, checksum: actual };
}

type FetchLike = (url: string, init?: RequestInit) => Promise<Response>;
export interface LoadOptions {
  /**
   * Deadline of one attempt (both assets, then the asynchronous SHA-256 step), in ms. It bounds
   * every asynchronous wait; the synchronous JSON parse and contract check of at most 1,000,000
   * bytes cannot be pre-empted and run after the last wait, so they are not counted in it.
   */
  timeoutMs?: number;
  /** Delay before the single retry that follows a checksum mismatch. */
  retryDelayMs?: number;
  sleep?: (ms: number) => Promise<void>;
}
export const FETCH_TIMEOUT_MS = 15_000;
export const CHECKSUM_RETRY_DELAY_MS = 1_000;
const MAX_CHECKSUM_BYTES = 1_024;  // the canonical checksum line is 79 bytes
function assetUrl(name: string, attempt: number): string {
  const base = (import.meta as any).env?.BASE_URL ?? '/';
  // the retry bypasses a CDN edge that may still hold the other asset of an older publication
  return `${base}data/gold/${name}${attempt > 0 ? `?retry=${Date.now()}` : ''}`;
}
/** Rejects as soon as the attempt is aborted, even if the underlying promise ignores the signal. */
function guarded<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason);
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(v => { signal.removeEventListener('abort', onAbort); resolve(v); },
      e => { signal.removeEventListener('abort', onAbort); reject(e); });
  });
}
class Timeout extends Error {}
const failure = (error: unknown) => error instanceof GoldSnapshotError ? error
  : new GoldSnapshotError(error instanceof Timeout ? 'GOLD_SNAPSHOT_TIMEOUT' : 'GOLD_SNAPSHOT_NETWORK');

/**
 * Bounded streaming read: stops (and cancels the body) as soon as `limit` bytes are exceeded.
 * There is deliberately no fallback to `response.arrayBuffer()`: a body that is not exposed as a
 * readable stream could only be read without a size bound, so it is refused (NETWORK). A null
 * body (no content at all) is an empty read. On any failure (size, abort/timeout, stream error)
 * the reader is cancelled; on success its lock is released.
 */
async function readBody(response: Response, limit: number, signal: AbortSignal): Promise<ArrayBuffer> {
  if (response.body === null) return new ArrayBuffer(0);
  const reader = typeof response.body?.getReader === 'function' ? response.body.getReader() : null;
  if (!reader) throw new GoldSnapshotError('GOLD_SNAPSHOT_NETWORK');
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await guarded(reader.read(), signal);
      if (done) break;
      if (!(value instanceof Uint8Array)) throw new GoldSnapshotError('GOLD_SNAPSHOT_NETWORK');
      total += value.byteLength;
      if (total > limit) throw new GoldSnapshotError('GOLD_SNAPSHOT_TOO_LARGE');
      chunks.push(value);
    }
  } catch (error) {
    void reader.cancel(error).catch(() => undefined);
    throw error;
  }
  reader.releaseLock();
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) { out.set(chunk, offset); offset += chunk.byteLength; }
  return out.buffer;
}
/** Releases a body that will not be read (error status, declared oversize, redirect). */
function discard(response: Response): void {
  try { void response.body?.cancel?.().catch(() => undefined); } catch { /* already locked or consumed */ }
}
async function readAsset(name: string, limit: number, fetchImpl: FetchLike, signal: AbortSignal, attempt: number): Promise<ArrayBuffer> {
  let response: Response;
  try {
    response = await guarded(fetchImpl(assetUrl(name, attempt),
      { cache: 'no-cache', credentials: 'omit', redirect: 'error', signal }), signal);
  } catch (error) { throw failure(error); }
  // redirect: 'error' makes fetch reject; an opaque or followed redirect is refused all the same
  let refusal: GoldSnapshotError | null = null;
  if (response.type === 'opaqueredirect' || response.redirected) refusal = new GoldSnapshotError('GOLD_SNAPSHOT_NETWORK');
  else if (response.status === 404) refusal = new GoldSnapshotError('GOLD_SNAPSHOT_MISSING');
  else if (!response.ok) refusal = new GoldSnapshotError('GOLD_SNAPSHOT_HTTP');
  else if (Number(response.headers?.get?.('content-length') ?? 0) > limit) refusal = new GoldSnapshotError('GOLD_SNAPSHOT_TOO_LARGE');
  if (refusal) { discard(response); throw refusal; }
  try { return await readBody(response, limit, signal); } catch (error) { throw failure(error); }
}
async function attemptLoad(fetchImpl: FetchLike, attempt: number, timeoutMs: number) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Timeout('timeout')), timeoutMs);
  try {
    const [data, sum] = await Promise.all([
      readAsset('observed.json', MAX_SNAPSHOT_BYTES, fetchImpl, controller.signal, attempt),
      readAsset('observed.json.sha256', MAX_CHECKSUM_BYTES, fetchImpl, controller.signal, attempt),
    ]);
    let text: string;
    try { text = new TextDecoder('utf-8', { fatal: true }).decode(sum); } catch { throw invalid(); }
    // The asynchronous SHA-256 step is under the same deadline: a stalled digest ends the attempt.
    try { return await guarded(verifyGoldSnapshot(data, text), controller.signal); } catch (error) { throw failure(error); }
  } finally {
    clearTimeout(timer);
    controller.abort();  // releases the other asset if one failed early
  }
}

/**
 * Load, verify and classify the snapshot. An obsolete snapshot is still returned (explicit status).
 * One retry only, and only after CHECKSUM_MISMATCH (a CDN serving the JSON of one publication with
 * the checksum of another): both assets are fetched again, after a short delay. No retry after a
 * 404, an HTTP/network error, a timeout or a schema error; never a fallback to unverified data.
 * Time bound (asynchronous waits only): at most 2 x timeoutMs + retryDelayMs, i.e. about 31 s
 * with the defaults, plus the synchronous parse/validation time of each attempt. This is not a
 * wall-clock guarantee: timers can fire late on a throttled or suspended tab.
 */
export async function loadGoldSnapshot(fetchImpl: FetchLike = (u, i) => fetch(u, i), now: number = Date.now(),
  options: LoadOptions = {}): Promise<LoadedGoldSnapshot> {
  const timeoutMs = options.timeoutMs ?? FETCH_TIMEOUT_MS;
  const sleep = options.sleep ?? (ms => new Promise<void>(resolve => setTimeout(resolve, ms)));
  let verified: { snapshot: GoldSnapshot; checksum: string };
  try {
    verified = await attemptLoad(fetchImpl, 0, timeoutMs);
  } catch (error) {
    if (!(error instanceof GoldSnapshotError) || error.code !== 'GOLD_SNAPSHOT_CHECKSUM') throw error;
    await sleep(options.retryDelayMs ?? CHECKSUM_RETRY_DELAY_MS);
    verified = await attemptLoad(fetchImpl, 1, timeoutMs);
  }
  const { snapshot, checksum } = verified;
  return { snapshot, checksum, ...snapshotStatus(snapshot.source_watermark, now, snapshot.refreshed_at) };
}
