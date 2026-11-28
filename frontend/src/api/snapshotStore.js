import { validateSnapshot } from './snapshotSchema.js';
export const SNAPSHOT_KEY = 'rmi.public.snapshot.v1';
export const MAX_SNAPSHOT_BYTES = 256000;
export const MAX_SNAPSHOT_AGE_MS = 86400000;
export const CLOCK_SKEW_MS = 300000;
const pick = (value, keys) => Object.fromEntries(keys.filter(k => value[k] !== undefined).map(k => [k, value[k]]));
const rowKeys = 'observation_id route_id route_type route_short_name stop_id stop_name stop_sequence target_next_stop_id trip_id vehicle_id stop_lat stop_lon vehicle_lat vehicle_lon observed_current_delay_seconds major_delay_probability predicted_major_delay threshold source_watermark prediction_generated_at'.split(' ');
const summaryKeys = 'status coverage query_generated_at source_watermark source_age_seconds scored_count route_count observed_delay_count median_observed_delay_seconds p90_observed_delay_seconds observed_delay_distribution critical_routes major_delay_count major_delay_rate risk_status snapshot_state'.split(' ');
export function safeSnapshot(summary, current, capturedAt = new Date().toISOString()) {
  try {
    if (!current.items.every(r => typeof r.observation_id==='string' && r.observation_id.length>0 && r.observation_id.length<=512) ||
        new Set(current.items.map(r=>r.observation_id)).size!==current.items.length) return null;
    const count = v => Number.isInteger(v) && v>=0;
    if (summary.scored_count>50000 || !count(summary.observed_delay_count) || summary.observed_delay_count>summary.scored_count ||
        !count(summary.major_delay_count) || summary.major_delay_count>summary.scored_count ||
        (summary.major_delay_rate!==null && (!Number.isFinite(summary.major_delay_rate) || summary.major_delay_rate<0 || summary.major_delay_rate>1)) ||
        ['median_observed_delay_seconds','p90_observed_delay_seconds'].some(k=>summary[k]!==null && !Number.isFinite(summary[k])) ||
        current.items.some(r=>!Number.isInteger(r.stop_sequence) || r.stop_sequence<0 || r.threshold!==.35 ||
          (r.observed_current_delay_seconds!==null && !Number.isFinite(r.observed_current_delay_seconds))) ||
        (summary.critical_routes && (!Array.isArray(summary.critical_routes) || summary.critical_routes.length>5 ||
          summary.critical_routes.some(r=>typeof r.route_id!=='string' || r.route_id.length>512 || !count(r.scored_count) || r.scored_count===0 || !count(r.major_delay_count) || r.major_delay_count>r.scored_count || !Number.isFinite(r.major_delay_rate) || r.major_delay_rate<0 || r.major_delay_rate>1)))) return null;
    if (Object.values(pick(summary.observed_delay_distribution,['early','minor','moderate','major','critical'])).reduce((a,b)=>a+b,0)!==summary.observed_delay_count) return null;
    const cleanSummary = pick(summary, summaryKeys);
    cleanSummary.observed_delay_distribution = pick(summary.observed_delay_distribution, ['early','minor','moderate','major','critical']);
    if (summary.critical_routes) cleanSummary.critical_routes = summary.critical_routes.map(r => pick(r, ['route_id','route_type','scored_count','major_delay_count','major_delay_rate']));
    const cleanCurrent = pick(current, ['coverage','total','page','page_size','total_pages','source_watermark','population_generated_at','query_generated_at','snapshot_state']);
    cleanCurrent.items = current.items.map(r => pick(r, rowKeys));
    const raw = {version:1,capturedAt,summary:cleanSummary,current:cleanCurrent};
    const valid = validateSnapshot(raw);
    if (!valid || Date.parse(capturedAt) + CLOCK_SKEW_MS < Date.parse(summary.query_generated_at) ||
        Date.parse(capturedAt) + CLOCK_SKEW_MS < Date.parse(summary.source_watermark)) return null;
    return valid;
  } catch { return null; }
}
export function readSnapshot(storage, now = Date.now()) {
  try {
    const text = storage?.getItem(SNAPSHOT_KEY);
    if (!text || new TextEncoder().encode(text).length > MAX_SNAPSHOT_BYTES) return null;
    const raw = JSON.parse(text);
    const valid = safeSnapshot(raw.summary, raw.current, raw.capturedAt);
    if (!valid || ![valid.capturedAt, valid.summary.source_watermark].every(t => {
      const age = now - Date.parse(t); return age >= -CLOCK_SKEW_MS && age <= MAX_SNAPSHOT_AGE_MS;
    })) return null;
    return valid;
  } catch { return null; }
}
export function writeSnapshot(storage, summary, current, capturedAt) {
  try {
    const snapshot = safeSnapshot(summary,current,capturedAt);
    if (!snapshot) return false;
    const text = JSON.stringify(snapshot);
    if (new TextEncoder().encode(text).length > MAX_SNAPSHOT_BYTES || !readSnapshot({getItem:()=>text})) return false;
    storage?.setItem(SNAPSHOT_KEY,text);
    return !!storage;
  } catch { return false; }
}
export function browserSnapshot() {
  try { return readSnapshot(window.localStorage); } catch { return null; }
}
export function rememberSnapshot(summary,current,capturedAt) {
  try { return writeSnapshot(window.localStorage,summary,current,capturedAt); } catch { return false; }
}

export function chooseSnapshot(saved, bundled) {
  if (!saved) return {snapshot:bundled,origin:'bundled'};
  if (!bundled || Date.parse(saved.summary.source_watermark)>Date.parse(bundled.summary.source_watermark) ||
      (saved.summary.source_watermark===bundled.summary.source_watermark &&
       Date.parse(saved.summary.query_generated_at)>=Date.parse(bundled.summary.query_generated_at))) return {snapshot:saved,origin:'browser'};
  return {snapshot:bundled,origin:'bundled'};
}
