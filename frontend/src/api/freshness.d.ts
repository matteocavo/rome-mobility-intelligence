export type DataSource = 'API' | 'LKG' | null;
export type FreshnessState = 'LIVE' | 'DELAYED' | 'STALE' | 'UNAVAILABLE';
export interface Freshness {
  status: FreshnessState;
  ageSeconds: number;
}
export function classifyFreshness(input: {
  watermark?: string | null;
  source: DataSource;
  receivedAt?: string | null;
  now?: number;
}): Freshness;
export function nextFreshnessCheck(watermark?: string | null, now?: number): number;
export type AgeTone = 'operational' | 'aging' | 'expired' | 'unavailable';
export const AGE_OPERATIONAL_MAX_SECONDS: number;
export const AGE_RETAINED_MAX_SECONDS: number;
export function ageTone(ageSeconds: number): AgeTone;
export function formatSourceAge(ageSeconds: number, language?: 'it' | 'en'): string;
