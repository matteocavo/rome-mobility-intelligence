/** Anonymous read-only browser boundary. No operational endpoints or mock fallback. */
import type { CurrentPrediction, CurrentPredictionsResponse, HistoryRecord, HistoryResponse,
  HistoryQueryParams, ModelInfoResponse, PageParams, PageInfo, CatalogRoute, PredictionAggregate } from '../types/api';
import { DOCUMENTED_MODEL_INFO } from './modelInfo';

const APPROVED_ORIGIN = 'https://rome-mobility-intelligence-matteocavo.onrender.com';
const configuredOrigin = import.meta.env?.VITE_PUBLIC_API_URL || APPROVED_ORIGIN;
if (configuredOrigin.replace(/\/$/, '') !== APPROVED_ORIGIN) throw new Error('Invalid public API origin');
const BASE_URL = import.meta.env?.DEV ? '' : APPROVED_ORIGIN;
const ROUTES = new Set(['/public/analytics/observed','/public/route-map', '/public/routes', '/public/status', '/public/summary', '/public/predictions/current', '/public/predictions/history', '/public/predictions/current/aggregate', '/public/predictions/history/aggregate','/public/realtime/vehicles','/public/realtime/status']);
const MAX_RESPONSE_BYTES = 256000;
export class PublicApiError extends Error {
  constructor(readonly kind: 'unavailable' | 'response' | 'query', readonly transient = false) { super(kind); }
}
// Coalesce identical reads across widgets. No retry loop: one bounded SQL refresh
// may outlive a short browser timeout, so never launch another automatically.
const inFlight = new Map<string, Promise<any>>();
export function publicGet(path: string, query = new URLSearchParams(),
  progress?: (message: string, seconds: number) => void, noRetry = false): Promise<any> {
  const key = path + '?' + query.toString();
  const existing = inFlight.get(key);
  if (existing) return existing;
  const request = readWithSingleRetry(path, query, progress, noRetry).finally(() => inFlight.delete(key));
  inFlight.set(key, request);
  return request;
}

// One delayed retry, only for a gateway-transient 502/503/504 while the Free
// instance spins up, and only on the two scoring-owned routes. 429 and network
// errors/timeouts are never retried: a timed-out refresh may still be running.
const RETRY_DELAY_MS = 10000;
const HISTORY_RETRY_DELAY_MS = 1500;
const RETRY_PATHS = new Set(['/public/summary', '/public/predictions/current', '/public/predictions/history', '/public/predictions/history/aggregate']);
async function readWithSingleRetry(path: string, query: URLSearchParams,
  progress?: (message: string, seconds: number) => void, noRetry = false): Promise<any> {
  try { return await publicRead(path, query, progress, noRetry); }
  catch (error) {
    if (noRetry || !(error instanceof PublicApiError) || !error.transient ||
        !RETRY_PATHS.has(path)) throw error;
    // History routes share a single server-side read slot: a short pause lets the
    // colliding read finish, so 1.5 s is enough there.
    await new Promise(resolve => setTimeout(resolve, path.includes('/history') ? HISTORY_RETRY_DELAY_MS : RETRY_DELAY_MS));
    return publicRead(path, query, progress, true);
  }
}

async function publicRead(path: string, query = new URLSearchParams(),
  progress?: (message: string, seconds: number) => void, noRetry = false): Promise<any> {
  if (!ROUTES.has(path)) throw new PublicApiError('query');
  const start = Date.now();
  const elapsed = Math.round((Date.now() - start) / 1000);
  progress?.(elapsed < 30 ? 'Waking data service…' : 'Connecting to the latest mobility data…', elapsed);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), noRetry ? 45000 : path.includes('/current') || path === '/public/summary' ? 135000 : 15000);
  try {
    const response = await fetch(`${BASE_URL}${path}${query.size ? '?' + query : ''}`, {
      method: 'GET', credentials: 'omit', redirect: 'error', signal: controller.signal,
      headers: { Accept: 'application/json' },
    });
    if (!response.ok) {
      if (![429, 502, 503, 504].includes(response.status)) throw new PublicApiError('response');
      if (response.status !== 429) throw new PublicApiError('unavailable', true);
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
  } finally { clearTimeout(timeout); }

  throw new PublicApiError('unavailable');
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
export interface RealtimeVehicle { id:string; route_id:string|null; trip_id:string|null; lat:number; lon:number; bearing:number|null; speed_mps:number|null; timestamp:number|null }
export interface RealtimeSnapshot { state:'fresh'|'stale'; fetched_at:number; feed_timestamp:number|null; age_seconds:number; total_vehicles:number; returned_vehicles:number; route_ids:string[]; vehicles:RealtimeVehicle[] }
const rtText=(v:unknown)=>typeof v==='string'&&v.length<=64?v:null;
const rtNum=(v:unknown)=>typeof v==='number'&&Number.isFinite(v)?v:null;
const rtTime=(v:unknown)=>typeof v==='string'?Date.parse(v)/1000:typeof v==='number'?v:NaN;
export function parseRealtime(raw:any):RealtimeSnapshot {
  if(raw?.source_kind!=='gtfs-realtime-vehicle-positions'||!['fresh','stale'].includes(raw.state)||!Array.isArray(raw.vehicles)||raw.vehicles.length>5000||
     !Array.isArray(raw.route_ids)||raw.route_ids.length>5000||!Number.isFinite(raw.age_seconds)||!Number.isInteger(raw.total_vehicles)) throw new PublicApiError('response');
  const fetched=rtTime(raw.fetched_at);
  if(!Number.isFinite(fetched)) throw new PublicApiError('response');
  const vehicles=raw.vehicles.map((v:any)=>{
    if(typeof v?.id!=='string'||v.id.length>64||!Number.isFinite(v.lat)||Math.abs(v.lat)>90||!Number.isFinite(v.lon)||Math.abs(v.lon)>180) throw new PublicApiError('response');
    return {id:v.id,route_id:rtText(v.route_id),trip_id:rtText(v.trip_id),lat:v.lat,lon:v.lon,bearing:rtNum(v.bearing),speed_mps:rtNum(v.speed_mps),timestamp:rtNum(rtTime(v.timestamp))};
  });
  const feed=raw.feed_timestamp==null?null:rtTime(raw.feed_timestamp);
  return {state:raw.state,fetched_at:fetched,feed_timestamp:Number.isFinite(feed as number)?feed:null,age_seconds:raw.age_seconds,total_vehicles:raw.total_vehicles,
    returned_vehicles:vehicles.length,route_ids:raw.route_ids.filter((r:unknown)=>typeof r==='string'&&r.length<=32),vehicles};
}
export const api = {
  async getRealtimeVehicles(route?:string):Promise<RealtimeSnapshot> {
    if(route!==undefined&&!/^[A-Za-z0-9._-]{1,32}$/.test(route)) throw new PublicApiError('query');
    return parseRealtime(await publicGet('/public/realtime/vehicles',route?new URLSearchParams({route_id:route}):undefined,undefined,true));
  },
  getBaseUrl: () => APPROVED_ORIGIN,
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
  async getSummary(progress?: (message:string,seconds:number)=>void) {
    return parseSummary(await publicGet('/public/summary',undefined,progress));
  },
  async getCurrentPredictions(limit = 20, _forceMock = false,
    progress?: (message: string, seconds: number) => void, params: PageParams = {})
    : Promise<{data: CurrentPredictionsResponse; raw: any; summary?: any; isFallback: boolean; pagination: PageInfo}> {
    if (![10,20,50].includes(limit)) throw new PublicApiError('query');
    const raw=await publicGet('/public/predictions/current',queryFor({page_size:limit as 10|20|50,...params}),progress);
    if(raw.snapshot_state!==undefined && !['available','retained'].includes(raw.snapshot_state))throw new PublicApiError('response');
    const page=pagination(raw);
    const predictions=parseRows({...raw,predictions:raw.items});
    return {raw,summary:raw.population_summary == null ? undefined : parseSummary(raw.population_summary),isFallback:false,pagination:page,data:{
      snapshot_state:raw.snapshot_state ?? 'available',model_version:'',feature_contract_hash:'',threshold:predictions[0]?.threshold ?? .35,
      source_watermark:raw.source_watermark ?? '',prediction_generated_at:raw.population_generated_at ?? raw.query_generated_at,
      source_age_seconds:optionalNumber(raw.source_age_seconds) ?? NaN,rows:predictions.length,predictions,
    }};
  },
  async getCurrentAggregate(params: PageParams = {}): Promise<PredictionAggregate> {
    const q = queryFor(params); q.delete('page'); q.delete('page_size'); q.delete('sort');
    return parseAggregate(await publicGet('/public/predictions/current/aggregate', q), 'current_scoring_population');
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
