import { useCallback, useEffect, useRef, useState } from 'react';
import { api, PublicApiError, type RealtimeSnapshot } from '../api/client';

export const REALTIME_REFRESH_MS = 60_000;
export type RealtimeStatus = 'idle' | 'loading' | 'fresh' | 'stale' | 'unavailable' | 'error';

/** Poll only while enabled, the element is on screen and the tab is visible. */
export function useRealtimeVehicles(enabled: boolean, mapVisible: boolean, route?: string) {
  const [snapshot, setSnapshot] = useState<RealtimeSnapshot | null>(null);
  const [status, setStatus] = useState<RealtimeStatus>('idle');
  const [pageVisible, setPageVisible] = useState(() => typeof document === 'undefined' || document.visibilityState === 'visible');
  const generation = useRef(0);

  useEffect(() => {
    const onChange = () => setPageVisible(document.visibilityState === 'visible');
    document.addEventListener('visibilitychange', onChange);
    return () => document.removeEventListener('visibilitychange', onChange);
  }, []);

  const load = useCallback(async () => {
    const id = ++generation.current;
    setStatus(s => (s === 'fresh' || s === 'stale' ? s : 'loading'));
    try {
      const next = await api.getRealtimeVehicles(route);
      if (id !== generation.current) return;
      setSnapshot(next);
      setStatus(next.state);
    } catch (error) {
      if (id !== generation.current) return;
      // Keep the last snapshot on screen; classify only.
      setStatus(error instanceof PublicApiError && error.kind === 'unavailable' ? 'unavailable' : 'error');
    }
  }, [route]);

  const active = enabled && mapVisible && pageVisible;
  useEffect(() => {
    if (!active) return;
    void load();
    const timer = setInterval(() => void load(), REALTIME_REFRESH_MS);
    return () => { clearInterval(timer); generation.current++; };
  }, [active, load]);

  return { snapshot, status, refresh: load, active };
}
