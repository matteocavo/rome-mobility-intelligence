/**
 * Reader for the persistent Gold historical snapshot published as a static same-origin file.
 * It never calls the Render API or Databricks. Historical aggregates only: the freshness
 * thresholds below never apply to operational scoring (whose 7200 s gate is unchanged).
 */
import { parseObserved, type AnalyticsView, type ObservedAnalytics } from './analytics';

export type GoldSnapshotErrorCode = 'GOLD_SNAPSHOT_MISSING' | 'GOLD_SNAPSHOT_INVALID' | 'GOLD_SNAPSHOT_NETWORK';
export class GoldSnapshotError extends Error {
  constructor(readonly code: GoldSnapshotErrorCode) { super(code); }
}
export type SnapshotStatus = 'FRESH' | 'DELAYED' | 'OBSOLETE';
export const FRESH_SECONDS = 6 * 3600;
export const DELAYED_SECONDS = 24 * 3600;
export const MAX_SNAPSHOT_BYTES = 1_000_000;
const VIEWS: AnalyticsView[] = ['overview', 'routes', 'stops', 'temporal'];
const SOURCE_TABLE = 'rome_transport.silver.realtime_enriched_observations';
const SHA256 = /^[0-9a-f]{64}$/;
const SEGMENT = /^[A-Za-z0-9._-]+$/;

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
  temporal_source: { columns: string[]; period_from: string; period_to: string; rows: unknown[][] };
}
export interface LoadedGoldSnapshot {
  snapshot: GoldSnapshot;
  checksum: string;
  status: SnapshotStatus;
  ageSeconds: number;
}

export function snapshotStatus(sourceWatermark: string, now: number): { status: SnapshotStatus; ageSeconds: number } {
  const ageSeconds = Math.max(0, Math.floor((now - Date.parse(sourceWatermark)) / 1000));
  return { ageSeconds, status: ageSeconds <= FRESH_SECONDS ? 'FRESH' : ageSeconds <= DELAYED_SECONDS ? 'DELAYED' : 'OBSOLETE' };
}

async function sha256Hex(bytes: ArrayBuffer): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
  return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, '0')).join('');
}
const invalid = () => new GoldSnapshotError('GOLD_SNAPSHOT_INVALID');
const time = (v: unknown) => typeof v === 'string' && Number.isFinite(Date.parse(v));
const count = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0;

/** Verify bytes + checksum text, then the closed snapshot contract. Throws only INVALID. */
export async function verifyGoldSnapshot(bytes: ArrayBuffer, checksumText: string): Promise<{ snapshot: GoldSnapshot; checksum: string }> {
  if (bytes.byteLength === 0 || bytes.byteLength > MAX_SNAPSHOT_BYTES) throw invalid();
  const match = /^([0-9a-f]{64}) {2}observed\.json\n?$/.exec(checksumText);
  if (!match || !SHA256.test(match[1])) throw invalid();
  const actual = await sha256Hex(bytes);
  if (actual !== match[1]) throw invalid();
  let raw: any;
  try { raw = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)); } catch { throw invalid(); }
  if (raw?.schema_version !== 1 || raw.kind !== 'gold_observed_history_snapshot' || raw.quality_status !== 'PASSED' ||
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
function assetUrl(name: string): string {
  const base = (import.meta as any).env?.BASE_URL ?? '/';
  return `${base}data/gold/${name}`;
}
async function readAsset(name: string, fetchImpl: FetchLike): Promise<ArrayBuffer> {
  let response: Response;
  try { response = await fetchImpl(assetUrl(name), { cache: 'no-cache', credentials: 'omit' }); }
  catch { throw new GoldSnapshotError('GOLD_SNAPSHOT_NETWORK'); }
  if (response.status === 404) throw new GoldSnapshotError('GOLD_SNAPSHOT_MISSING');
  if (!response.ok) throw new GoldSnapshotError('GOLD_SNAPSHOT_NETWORK');
  const declared = Number(response.headers?.get?.('content-length') ?? 0);
  if (declared > MAX_SNAPSHOT_BYTES) throw invalid();
  let bytes: ArrayBuffer;
  try { bytes = await response.arrayBuffer(); } catch { throw new GoldSnapshotError('GOLD_SNAPSHOT_NETWORK'); }
  if (bytes.byteLength > MAX_SNAPSHOT_BYTES) throw invalid();
  return bytes;
}

/** Load, verify and classify the snapshot. An obsolete snapshot is still returned (explicit status). */
export async function loadGoldSnapshot(fetchImpl: FetchLike = (u, i) => fetch(u, i), now: number = Date.now()): Promise<LoadedGoldSnapshot> {
  const [data, sum] = await Promise.all([readAsset('observed.json', fetchImpl), readAsset('observed.json.sha256', fetchImpl)]);
  let text: string;
  try { text = new TextDecoder('utf-8', { fatal: true }).decode(sum); } catch { throw invalid(); }
  const { snapshot, checksum } = await verifyGoldSnapshot(data, text);
  return { snapshot, checksum, ...snapshotStatus(snapshot.source_watermark, now) };
}
