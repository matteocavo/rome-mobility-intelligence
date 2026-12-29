/** Freshness describes source data independently of API reachability. */
const LIVE_MAX_AGE_SECONDS = 120;
const DELAYED_MAX_AGE_SECONDS = 16200;

export function classifyFreshness({ watermark, source, receivedAt, now = Date.now() }) {
  const sourceTime = typeof watermark === 'string' ? Date.parse(watermark) : NaN;
  const receivedTime = typeof receivedAt === 'string' ? Date.parse(receivedAt) : NaN;
  const skew = source === 'LKG' ? 300000 : 0;
  const invalidReceipt = receivedAt != null && (!Number.isFinite(receivedTime) || receivedTime > now + skew);
  if (!Number.isFinite(now) || !['API', 'LKG'].includes(source) || !Number.isFinite(sourceTime) || sourceTime > now + skew ||
      invalidReceipt || (Number.isFinite(receivedTime) && sourceTime > receivedTime + skew)) {
    return { status: 'UNAVAILABLE', ageSeconds: NaN };
  }
  const ageSeconds = Math.max(0, (now - sourceTime) / 1000);
  if (source === 'LKG' || ageSeconds > DELAYED_MAX_AGE_SECONDS) return { status: 'STALE', ageSeconds };
  return { status: ageSeconds <= LIVE_MAX_AGE_SECONDS ? 'LIVE' : 'DELAYED', ageSeconds };
}

// Colour band of the source-feed age counter. It is presentation only and does
// not change the freshness status: green marks the normal operational refresh
// window (not realtime), orange up to the 24 h retained window, red beyond it.
// Boundaries are inclusive in the lower band.
export const AGE_OPERATIONAL_MAX_SECONDS = DELAYED_MAX_AGE_SECONDS;
export const AGE_RETAINED_MAX_SECONDS = 86400;

export function ageTone(ageSeconds) {
  if (typeof ageSeconds !== 'number' || !Number.isFinite(ageSeconds) || ageSeconds < 0) return 'unavailable';
  if (ageSeconds <= AGE_OPERATIONAL_MAX_SECONDS) return 'operational';
  if (ageSeconds <= AGE_RETAINED_MAX_SECONDS) return 'aging';
  return 'expired';
}

// Wake at a state boundary as well as on the regular local age update.
// This timer performs no network request.
export function nextFreshnessCheck(watermark, now = Date.now()) {
  const sourceTime = typeof watermark === 'string' ? Date.parse(watermark) : NaN;
  const boundaries = [LIVE_MAX_AGE_SECONDS, DELAYED_MAX_AGE_SECONDS]
    .map(seconds => sourceTime + seconds * 1000 + 1 - now)
    .filter(delay => delay > 0);
  return Math.min(30000, ...boundaries);
}

/**
 * Source age for the "data update" counter, by duration (issue #106: "86537m 48s" is not
 * readable): minutes and seconds under 1 h, hours and minutes under 24 h, then days and hours.
 */
export function formatSourceAge(ageSeconds, language = 'it') {
  if (!Number.isFinite(ageSeconds)) return '—';
  const seconds = Math.max(0, Math.floor(ageSeconds));
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
  const days = Math.floor(seconds / 86400), hours = Math.floor((seconds % 86400) / 3600);
  return language === 'it' ? `${days} g ${hours} h` : `${days} d ${hours} h`;
}
