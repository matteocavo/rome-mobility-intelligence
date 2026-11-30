import React, { useEffect, useState } from 'react';
import type { RealtimeSnapshot } from '../api/client';
import type { Language } from '../i18n/translations';
import { REALTIME_ATTRIBUTION, realtimeText } from './strings';
import type { RealtimeStatus } from './useRealtimeVehicles';

interface Props {
  language: Language; enabled: boolean; onToggle: (value: boolean) => void;
  line: string; onLine: (value: string) => void;
  snapshot: RealtimeSnapshot | null; status: RealtimeStatus; onRefresh: () => void;
}
const BADGE: Record<RealtimeStatus, string> = {
  idle: 'bg-[#F3F4F6] text-[#4B5563]', loading: 'bg-[#EFF6FF] text-[#1D4ED8]', fresh: 'bg-[#ECFDF5] text-[#047857]',
  stale: 'bg-[#FFFBEB] text-[#B45309]', unavailable: 'bg-[#FEF2F2] text-[#B91C1C]', error: 'bg-[#FEF2F2] text-[#B91C1C]',
};

export const RealtimePanel: React.FC<Props> = ({ language, enabled, onToggle, line, onLine, snapshot, status, onRefresh }) => {
  const x = realtimeText(language);
  const [lines, setLines] = useState<string[]>([]);
  useEffect(() => { if (snapshot && !line) setLines(snapshot.route_ids); }, [snapshot, line]);
  const locale = language === 'it' ? 'it-IT' : 'en-US';
  const time = (seconds: number | null) => seconds === null ? '—' : new Date(seconds * 1000).toLocaleTimeString(locale);
  const shown = enabled ? status : 'idle';
  return (
    <section aria-label={x.title} className="mt-3 bg-white rounded-xl border border-[#E5E7EB] p-3 text-xs text-[#374151]">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <h3 className="font-extrabold text-[#111827]">{x.title}</h3>
        <label className="inline-flex items-center gap-1.5 cursor-pointer">
          <input type="checkbox" checked={enabled} onChange={e => onToggle(e.target.checked)} />
          <span>{x.toggle}</span>
        </label>
        <label className="inline-flex items-center gap-1.5">
          <span>{x.line}</span>
          <select value={line} onChange={e => onLine(e.target.value)} disabled={!enabled}
            className="border border-[#D1D5DB] rounded px-1.5 py-0.5 max-w-[10rem] bg-white">
            <option value="">{x.allLines}</option>
            {(line && !lines.includes(line) ? [line, ...lines] : lines).map(r => <option key={r} value={r}>{r}</option>)}
          </select>
        </label>
        <span role="status" aria-live="polite" className={`px-2 py-0.5 rounded-full font-bold ${BADGE[shown]}`}>{x.status[shown]}</span>
        {enabled && snapshot && (
          <span className="font-mono">
            {x.updated} {time(snapshot.fetched_at)} · {x.feedTime} {time(snapshot.feed_timestamp)} · {snapshot.returned_vehicles}/{snapshot.total_vehicles} {x.vehicles}
          </span>
        )}
        {enabled && (status === 'unavailable' || status === 'error') && (
          <button type="button" onClick={onRefresh} className="underline text-[#8E001C] cursor-pointer">↻</button>
        )}
      </div>
      <p className="mt-2 text-[11px] text-[#6B7280]">{x.refreshNote} {x.source}: {REALTIME_ATTRIBUTION}. {x.disclaimer}</p>
    </section>
  );
};
