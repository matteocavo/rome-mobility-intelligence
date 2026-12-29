/** Anonymous read-only browser boundary. No operational endpoints or mock fallback. */
import type { CurrentPrediction, CurrentPredictionsResponse, HistoryRecord, HistoryResponse,
  HistoryQueryParams, ModelInfoResponse, PageParams, PageInfo, CatalogRoute, PredictionAggregate } from '../types/api';
import { DOCUMENTED_MODEL_INFO } from './modelInfo';

const APPROVED_ORIGIN = 'https://rome-mobility-intelligence-matteocavo.onrender.com';
const configuredOrigin = import.meta.env?.VITE_PUBLIC_API_URL || APPROVED_ORIGIN;
if (configuredOrigin.replace(/\/$/, '') !== APPROVED_ORIGIN) throw new Error('Invalid public API origin');
const BASE_URL = import.meta.env?.DEV ? '' : APPROVED_ORIGIN;
const ROUTES = new Set(['/public/analytics/observed','/public/route-map', '/public/routes', '/public/status', '/public/summary', '/public/predictions/current', '/public/predictions/history', '/public/predictions/current/aggregate', '/public/predictions/history/aggregate']);
const MAX_RESPONSE_BYTES = 256000;
// Sanitized failure classes: fixed labels only, never bodies, URLs or network messages.
export type PublicFailure = 'timeout' | 'network' | 'aborted' | 'rate_limited' | 'gateway' |
  'unavailable' | 'dependency_timeout' | 'http_error' | 'invalid_response' | 'query' | 'inconsistent';
export class PublicApiError extends Error {
  constructor(readonly kind: 'unavailable' | 'response' | 'query', readonly transient = false,
    readonly failure: PublicFailure = kind === 'query' ? 'query' : kind === 'response' ? 'invalid_response' : 'unavailable',
    readonly retryAfterMs: number | null = null,
    // A 503 whose body is the application's own scoring-unavailable detail (not a proxy page).
    readonly appUnavailable = false) { super(kind); }
}
// Exact `detail` of the application's 503 on the scoring routes (app/api/routes/public.py).
// A proxy error page carries neither this body nor the CORS headers the browser needs to read it.
const APP_UNAVAILABLE_DETAILS = new Set(['Current scoring summary temporarily unavailable', 'Public data temporarily unavailable']);
async function isAppUnavailable(response: Response): Promise<boolean> {
  try {
    if (!response.headers.get('content-type')?.includes('application/json')) return false;
    const reader = response.body?.getReader(); if (!reader) return false;
    const chunks: Uint8Array[] = []; let size = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > 1024) { await reader.cancel(); return false; }
      chunks.push(value);
    }
    const raw = new Uint8Array(size); let offset = 0;
    for (const chunk of chunks) { raw.set(chunk, offset); offset += chunk.byteLength; }
    const body = JSON.parse(new TextDecoder().decode(raw));
    return body !== null && typeof body === 'object' && Object.keys(body).length === 1 && APP_UNAVAILABLE_DETAILS.has(body.detail);
  } catch { return false; }
}
// cacheOnly: the read follows an automatic cache-only recovery. It is sent with
// `cache=only` from the start and never retried, so the reads that depend on a
// recovered summary (current page, aggregates) cannot start a new build either.
// prefer: the first scoring read of a visit is sent with `cache=prefer`. The backend
// answers at once from a valid retained snapshot (declared `snapshot_state=retained`)
// and otherwise reads normally. An older backend rejects it (422): the read is then
// repeated once without the parameter, so the page behaves as before.
export interface ReadOptions { signal?: AbortSignal; cacheOnly?: boolean; prefer?: boolean }
const CACHE_ONLY_PATHS = new Set(['/public/summary', '/public/predictions/current', '/public/predictions/current/aggregate']);
// Responses obtained through a cache-only read (recovery or dependent read).
const cacheOnlyResults = new WeakSet<object>();
export const isCacheOnlyResult = (value: unknown) => typeof value === 'object' && value !== null && cacheOnlyResults.has(value);
// Coalesce identical reads across widgets. A caller-owned signal opts out, so
// cancelling one caller never cancels a read shared with another widget.
const inFlight = new Map<string, Promise<any>>();
export function publicGet(path: string, query = new URLSearchParams(),
  progress?: (message: string, seconds: number) => void, noRetry = false, options: ReadOptions = {}): Promise<any> {
  if (options.cacheOnly) {
    if (!CACHE_ONLY_PATHS.has(path)) return Promise.reject(new PublicApiError('query'));
    const cacheQuery = new URLSearchParams(query); cacheQuery.set('cache', 'only');
    return readWithSingleRetry(path, cacheQuery, progress, true, options.signal, CACHE_ONLY_TIMEOUT_MS);
  }
  if (options.prefer && CACHE_ONLY_PATHS.has(path)) {
    const preferQuery = new URLSearchParams(query); preferQuery.set('cache', 'prefer');
    return readWithSingleRetry(path, preferQuery, progress, noRetry, options.signal).catch(error => {
      if (error instanceof PublicApiError && error.failure === 'http_error' && !options.signal?.aborted)
        return publicGet(path, query, progress, noRetry, {signal: options.signal});
      throw error;
    });
  }
  const key = path + '?' + query.toString();
  if (options.signal) return readWithSingleRetry(path, query, progress, noRetry, options.signal);
  const existing = inFlight.get(key);
  if (existing) return existing;
  const request = readWithSingleRetry(path, query, progress, noRetry).finally(() => inFlight.delete(key));
  inFlight.set(key, request);
  return request;
}

// At most one retry per read, except the bounded build wait below. No wait between two
// attempts exceeds 30 s (issue #106: the page must notice a recovered backend within
// 30-40 s). Nominal worst case for one read: 50 s first attempt + 10 s wait + 15 s
// cache-only re-read = 75 s (502 path: 50 + 10 + 15 = 75 s; build wait: 150 s of 10 s
// cache-only polls). Further re-reads are decided by the page (api/liveRetry.js).
// - Scoring routes (summary/current), 503/504: wait for the backend's Retry-After
//   (whole seconds), at most 30 s: the re-read is cache-only, so the backend's 30 s
//   failure cooldown does not apply to it. Above the 60 s budget the backend is
//   building: cache-only re-reads every 10 s until that Retry-After (max 150 s) has
//   elapsed. Missing or invalid header: 30 s.
// - Scoring routes, browser timeout (50 s): the backend may still be building; a
//   dropped connection does not stop a synchronous build. Wait 10 s, then cache-only.
// - Both re-reads are cache-only (`cache=only`): the backend answers from memory or
//   its retained snapshot and never starts a refresh, so an automatic retry cannot
//   cause a warehouse query. A backend without this path rejects it (422): final.
// - Scoring routes, gateway 502: one cache-only re-read after 10 s. Until #106 this was
//   a plain re-read, the one exception to the cache-only guarantee; a first read that
//   never reached the app is now re-read by the page under its own limits.
// - History routes: unchanged, one plain re-read after 1.5 s on 502/503/504.
// - 429, plain network errors and caller cancellation are never retried.
export const GATEWAY_RETRY_DELAY_MS = 10000;
export const BACKEND_COOLDOWN_RETRY_DELAY_MS = 30000;
export const TIMEOUT_RETRY_DELAY_MS = 10000;
export const MAX_RETRY_INTERVAL_MS = 30000;
export const SCORING_TIMEOUT_MS = 50000;
export const HISTORY_RETRY_DELAY_MS = 1500;
export const MAX_RETRY_WAIT_MS = 60000;
// A Retry-After above MAX_RETRY_WAIT_MS means the backend is building the population.
// Instead of giving up, the client re-reads cache-only every BUILD_POLL_DELAY_MS until
// that Retry-After (capped at the backend's 150 s refresh budget) has elapsed. Cache-only
// reads never start a refresh, so waiting cannot cause a warehouse query.
export const BUILD_POLL_DELAY_MS = 10000;
export const BUILD_WAIT_CAP_MS = 150000;
export const CACHE_ONLY_TIMEOUT_MS = 15000;
const HISTORY_PATHS = new Set(['/public/predictions/history', '/public/predictions/history/aggregate']);
const SCORING_RETRY_PATHS = new Set(['/public/summary', '/public/predictions/current']);
export function parseRetryAfter(value: string | null): number | null {
  // Only delta-seconds; HTTP-dates, fractions, signs and zero are invalid (null).
  // Values above the budget are kept as-is so the caller can decline them.
  if (value === null || !/^\d{1,4}$/.test(value.trim())) return null;
  const seconds = Number(value.trim());
  return seconds >= 1 ? seconds * 1000 : null;
}
export interface RetryPlan { delay: number; cacheOnly: boolean; pollUntilMs?: number }
export function retryPlan(path: string, error: PublicApiError): RetryPlan | null {
  if (HISTORY_PATHS.has(path)) return error.transient ? {delay: HISTORY_RETRY_DELAY_MS, cacheOnly: false} : null;
  if (!SCORING_RETRY_PATHS.has(path)) return null;
  if (error.failure === 'timeout') return {delay: TIMEOUT_RETRY_DELAY_MS, cacheOnly: true};
  if (!error.transient) return null;
  // 502: cache-only too since #106; a lost first read is handled by the page (api/liveRetry.js).
  if (error.failure === 'gateway') return {delay: GATEWAY_RETRY_DELAY_MS, cacheOnly: true};
  if (error.retryAfterMs === null) return {delay: BACKEND_COOLDOWN_RETRY_DELAY_MS, cacheOnly: true};
  if (error.retryAfterMs <= MAX_RETRY_WAIT_MS) return {delay: Math.min(error.retryAfterMs, MAX_RETRY_INTERVAL_MS), cacheOnly: true};
  return {delay: BUILD_POLL_DELAY_MS, cacheOnly: true, pollUntilMs: Math.min(error.retryAfterMs, BUILD_WAIT_CAP_MS)};
}
function wait(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(new PublicApiError('unavailable', false, 'aborted')); return; }
    const onAbort = () => { clearTimeout(timer); reject(new PublicApiError('unavailable', false, 'aborted')); };
    const timer = setTimeout(() => { signal?.removeEventListener('abort', onAbort); resolve(); }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}
const progressMessage = (seconds: number) => seconds < 30 ? 'Waking data service…' : 'Connecting to the latest mobility data…';
async function readWithSingleRetry(path: string, query: URLSearchParams,
  progress?: (message: string, seconds: number) => void, noRetry = false, signal?: AbortSignal,
  firstTimeoutMs?: number): Promise<any> {
  // One counter for the whole read (both attempts and the wait), ticking every second.
  const started = Date.now();
  const tick = () => { const seconds = Math.max(0, Math.floor((Date.now() - started) / 1000)); progress?.(progressMessage(seconds), seconds); };
  tick();
  const ticker = progress ? setInterval(tick, 1000) : undefined;
  try {
    try {
      const value = await publicRead(path, query, noRetry, signal, firstTimeoutMs);
      if (query.get('cache') === 'only' && typeof value === 'object' && value !== null) cacheOnlyResults.add(value);
      return value;
    } catch (error) {
      if (noRetry || !(error instanceof PublicApiError)) throw error;
      const plan = retryPlan(path, error);
      if (plan === null) throw error;
      const retryQuery = new URLSearchParams(query);
      if (plan.cacheOnly) retryQuery.set('cache', 'only');
      // Build in progress: bounded cache-only polling (see BUILD_POLL_DELAY_MS).
      let waited = 0;
      while (true) {
        await wait(plan.delay, signal);
        waited += plan.delay;
        try {
          const value = await publicRead(path, retryQuery, true, signal, plan.cacheOnly ? CACHE_ONLY_TIMEOUT_MS : undefined);
          if (plan.cacheOnly && typeof value === 'object' && value !== null) cacheOnlyResults.add(value);
          return value;
        } catch (retryError) {
          const building = plan.pollUntilMs !== undefined && retryError instanceof PublicApiError &&
            retryError.transient && ['unavailable', 'dependency_timeout'].includes(retryError.failure);
          if (!building || waited + plan.delay > plan.pollUntilMs!) throw retryError;
        }
      }
    }
  } finally { if (ticker !== undefined) clearInterval(ticker); }
}

async function publicRead(path: string, query = new URLSearchParams(), noRetry = false, signal?: AbortSignal,
  timeoutMs?: number): Promise<any> {
  if (!ROUTES.has(path)) throw new PublicApiError('query');
  if (signal?.aborted) throw new PublicApiError('unavailable', false, 'aborted');
  const controller = new AbortController();
  let timedOut = false;
  const onAbort = () => controller.abort();
  signal?.addEventListener('abort', onAbort, { once: true });
  const timeout = setTimeout(() => { timedOut = true; controller.abort(); },
    timeoutMs ?? (noRetry ? 45000 : path.includes('/current') || path === '/public/summary' ? SCORING_TIMEOUT_MS : 15000));
  try {
    const response = await fetch(`${BASE_URL}${path}${query.size ? '?' + query : ''}`, {
      method: 'GET', credentials: 'omit', redirect: 'error', signal: controller.signal,
      headers: { Accept: 'application/json' },
    });
    if (!response.ok) {
      if (response.status === 429) throw new PublicApiError('unavailable', false, 'rate_limited');
      if (![502, 503, 504].includes(response.status)) throw new PublicApiError('response', false, 'http_error');
      const failure = response.status === 502 ? 'gateway' : response.status === 504 ? 'dependency_timeout' : 'unavailable';
      const appUnavailable = response.status === 503 && await isAppUnavailable(response);
      throw new PublicApiError('unavailable', true, failure, parseRetryAfter(response.headers.get('retry-after')), appUnavailable);
    } else {
      if (!response.headers.get('content-type')?.includes('application/json')) throw new PublicApiError('response');
      const reader = response.body?.getReader();
      if (!reader) throw new PublicApiError('response');
      const chunks: Uint8Array[] = []; let size = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > MAX_RESPONSE_BYTES) { await reader.cancel(); throw new PublicApiError('response'); }
        chunks.push(value);
      }
      const raw = new Uint8Array(size); let offset = 0;
      for (const chunk of chunks) { raw.set(chunk, offset); offset += chunk.byteLength; }
      return JSON.parse(new TextDecoder().decode(raw));
    }
  } catch (error) {
    if (error instanceof PublicApiError) throw error;
    // Fixed classification only; never expose raw body/network diagnostics.
    if (signal?.aborted) throw new PublicApiError('unavailable', false, 'aborted');
    if (timedOut) throw new PublicApiError('unavailable', false, 'timeout');
    if (error instanceof SyntaxError) throw new PublicApiError('unavailable', false, 'invalid_response');
    throw new PublicApiError('unavailable', false, 'network');
  } finally { clearTimeout(timeout); signal?.removeEventListener('abort', onAbort); }
}
const optionalText = (v: unknown) => typeof v === 'string' && v.length <= 512 ? v : undefined;
const optionalNumber = (v: unknown) => typeof v === 'number' && Number.isFinite(v) ? v : undefined;
export function parseRows(data: any): CurrentPrediction[] {
  if (!['current_scoring_population','persisted_prediction_history','persisted_predictions_only'].includes(data?.coverage) || !Array.isArray(data.predictions) || data.predictions.length > 100) throw new PublicApiError('response');
  return data.predictions.map((row: any) => {
    const p = row.major_delay_probability, threshold = row.threshold;
    if (!Number.isFinite(p) || p < 0 || p > 1 || !Number.isFinite(threshold) || threshold <= 0 || threshold >= 1 ||
      typeof row.predicted_major_delay !== 'boolean' || row.predicted_major_delay !== (p >= threshold) ||
      !optionalText(row.stop_id) || !optionalText(row.observation_id) || !Number.isFinite(Date.parse(row.source_watermark))) throw new PublicApiError('response');
    return {
      route_id: optionalText(row.route_id) ?? null, stop_id: row.stop_id,
      trip_id: optionalText(row.trip_id) ?? row.observation_id, vehicle_id: optionalText(row.vehicle_id) ?? null,
      feed_timestamp: Date.parse(row.source_watermark) / 1000,
      current_arrival_delay_seconds: optionalNumber(row.observed_current_delay_seconds) ?? null,
      major_delay_probability: p, predicted_major_delay: row.predicted_major_delay, threshold,
      stop_name: optionalText(row.stop_name), route_short_name: optionalText(row.route_short_name),
      route_type: optionalNumber(row.route_type), stop_sequence: optionalNumber(row.stop_sequence),
      stop_lat: optionalNumber(row.stop_lat), stop_lon: optionalNumber(row.stop_lon),
      vehicle_lat: optionalNumber(row.vehicle_lat), vehicle_lon: optionalNumber(row.vehicle_lon),
    };
  });
}
const queryFor = (params: PageParams = {}) => {
  const page=params.page ?? 1, size=params.page_size ?? 20;
  if (!Number.isInteger(page) || page<1 || ![10,20,50].includes(size)) throw new PublicApiError('query');
  const q=new URLSearchParams({page:String(page),page_size:String(size)});
  for (const key of ['route','stop','query','risk_class','sort','mode','from','to'] as const) {
    if (params[key]) q.set(key,String(params[key]));
  }
  return q;
};
export function parseAggregate(raw: any, coverage: string): PredictionAggregate {
  const count = (v: unknown) => Number.isInteger(v) && (v as number) >= 0;
  if (raw?.coverage !== coverage || !count(raw.total) || !count(raw.major_count) || raw.major_count > raw.total ||
      !Array.isArray(raw.probability_bins) || raw.probability_bins.length > 10 || !Array.isArray(raw.hourly) || raw.hourly.length > 72 ||
      !raw.probability_bins.every((b: any) => Number.isFinite(b.lower) && Number.isFinite(b.upper) && count(b.count) && Number.isFinite(b.percentage) && b.percentage >= 0 && b.percentage <= 100) ||
      !raw.hourly.every((h: any) => Number.isFinite(Date.parse(h.hour)) && count(h.count) && count(h.major_count) && h.major_count <= h.count) ||
      (raw.average_probability != null && !(raw.average_probability >= 0 && raw.average_probability <= 1))) throw new PublicApiError('response');
  return {
    coverage: raw.coverage, total: raw.total, major_count: raw.major_count,
    observed_delay_count: optionalNumber(raw.observed_delay_count) ?? null,
    average_probability: optionalNumber(raw.average_probability) ?? null,
    max_observed_delay_seconds: optionalNumber(raw.max_observed_delay_seconds) ?? null,
    probability_bins: raw.probability_bins.map((b: any) => ({ lower: b.lower, upper: b.upper, count: b.count, percentage: b.percentage })),
    hourly: raw.hourly.map((h: any) => ({ hour: h.hour, count: h.count, major_count: h.major_count })),
  };
}
const pagination = (raw: any): PageInfo => {
  if (!Number.isInteger(raw.total) || raw.total<0 || !Number.isInteger(raw.page) || raw.page<1 ||
      ![10,20,50].includes(raw.page_size) || !Number.isInteger(raw.total_pages) || raw.total_pages<1 ||
      !Array.isArray(raw.items) || raw.items.length>raw.page_size) throw new PublicApiError('response');
  return {source_route_count:optionalNumber(raw.source_route_count),total:raw.total,page:raw.page,page_size:raw.page_size,total_pages:raw.total_pages};
};
export function parseSummary(value: any) {
    if ((value?.snapshot_state!==undefined && !['available','retained'].includes(value.snapshot_state)) || value?.coverage !== 'current_scoring_population' || !Number.isInteger(value.scored_count) || value.scored_count < 0 ||
        !Number.isInteger(value.route_count) || value.route_count < 0 || !value.observed_delay_distribution ||
        ['early','minor','moderate','major','critical'].some(key => !Number.isInteger(value.observed_delay_distribution[key]) || value.observed_delay_distribution[key] < 0)) throw new PublicApiError('response');
    return value;
}
export const api = {
  getBaseUrl: () => APPROVED_ORIGIN,
  isCacheOnly: isCacheOnlyResult,
  async getRouteMap(route:string,trip:string):Promise<[number,number][]> {
    const raw=await publicGet('/public/route-map',new URLSearchParams({route,trip}));
    if(raw.source!=='verified_static_gtfs'||raw.route_id!==route||raw.trip_id!==trip||!Array.isArray(raw.coordinates)||raw.coordinates.length>5000||!raw.coordinates.every((p:any)=>Array.isArray(p)&&p.length===2&&Number.isFinite(p[0])&&Math.abs(p[0])<=90&&Number.isFinite(p[1])&&Math.abs(p[1])<=180)) throw new PublicApiError('response');
    return raw.available?raw.coordinates:[];
  },
  async getRoutes():Promise<CatalogRoute[]> {
    const raw=await publicGet('/public/routes');
    if(!Array.isArray(raw.items)||raw.total!==raw.items.length||raw.total>2000||!raw.items.every((r:any)=>
      typeof r.route_id==='string' && typeof r.route_short_name==='string' && typeof r.route_long_name==='string' && Number.isInteger(r.route_type))) throw new PublicApiError('response');
    return raw.items.map((r:CatalogRoute)=>({route_id:r.route_id,route_short_name:r.route_short_name,route_long_name:r.route_long_name,route_type:r.route_type}));
  },
  async getSummary(progress?: (message:string,seconds:number)=>void, options: ReadOptions = {}) {
    return parseSummary(await publicGet('/public/summary',undefined,progress,false,options));
  },
  async getCurrentPredictions(limit = 20, _forceMock = false,
    progress?: (message: string, seconds: number) => void, params: PageParams = {}, options: ReadOptions = {})
    : Promise<{data: CurrentPredictionsResponse; raw: any; summary?: any; isFallback: boolean; pagination: PageInfo}> {
    if (![10,20,50].includes(limit)) throw new PublicApiError('query');
    const raw=await publicGet('/public/predictions/current',queryFor({page_size:limit as 10|20|50,...params}),progress,false,options);
    if(raw.snapshot_state!==undefined && !['available','retained'].includes(raw.snapshot_state))throw new PublicApiError('response');
    const page=pagination(raw);
    const predictions=parseRows({...raw,predictions:raw.items});
    return {raw,summary:raw.population_summary == null ? undefined : parseSummary(raw.population_summary),isFallback:false,pagination:page,data:{
      snapshot_state:raw.snapshot_state ?? 'available',model_version:'',feature_contract_hash:'',threshold:predictions[0]?.threshold ?? .35,
      source_watermark:raw.source_watermark ?? '',prediction_generated_at:raw.population_generated_at ?? raw.query_generated_at,
      source_age_seconds:optionalNumber(raw.source_age_seconds) ?? NaN,rows:predictions.length,predictions,
    }};
  },
  async getCurrentAggregate(params: PageParams = {}, options: ReadOptions = {}): Promise<PredictionAggregate> {
    const q = queryFor(params); q.delete('page'); q.delete('page_size'); q.delete('sort');
    return parseAggregate(await publicGet('/public/predictions/current/aggregate', q, undefined, false, options), 'current_scoring_population');
  },
  async getHistoryAggregate(params: PageParams = {}): Promise<PredictionAggregate> {
    const q = queryFor(params); q.delete('page'); q.delete('page_size'); q.delete('sort');
    return parseAggregate(await publicGet('/public/predictions/history/aggregate', q), 'persisted_prediction_history');
  },
  async getHistory(params: PageParams = {})
    : Promise<{data: HistoryResponse; isFallback: boolean; pagination: PageInfo}> {
    const raw=await publicGet('/public/predictions/history',queryFor({sort:'time_desc',...params}));
    const page=pagination(raw), parsed=parseRows({...raw,predictions:raw.items});
    const records: HistoryRecord[]=parsed.map((row,index)=>({
      ...row,id:raw.items[index].observation_id,entity_id:'',trip_id:row.trip_id!,
      stop_id:row.stop_id!,stop_sequence:row.stop_sequence ?? 0,target_next_stop_id:raw.items[index].target_next_stop_id,
      created_at:raw.items[index].prediction_generated_at,prediction_generated_at:raw.items[index].prediction_generated_at,
      source_feed_timestamp:row.feed_timestamp,source_silver_version:null,
      feature_preparation_batch_id:null,model_version:'',feature_contract_hash:'',
    }));
    return {isFallback:false,pagination:page,data:{rows:records.length,query_generated_at:raw.query_generated_at,predictions:records}};
  },
  async getModelInfo(): Promise<ModelInfoResponse> { return structuredClone(DOCUMENTED_MODEL_INFO); },
};

// @ts-ignore
export { validateSnapshot, parseSnapshot, parseStaticSnapshot, loadBundledSnapshot, loadStaticSnapshot, sourceAgeSeconds } from './snapshotSchema.js';
