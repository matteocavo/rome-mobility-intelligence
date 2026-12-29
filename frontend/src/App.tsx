import { HistoricalAnalytics } from './components/HistoricalAnalytics';
import React, { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { Header } from './components/Header';
import { HeroOverview } from './components/HeroOverview';
import { LineSearch } from './components/LineSearch';
import { LineDetailView } from './components/LineDetailView';
import { CentralMobilityMap } from './components/CentralMobilityMap';
import { LivePredictions } from './components/LivePredictions';
import { ProbabilityVisualizations } from './components/ProbabilityVisualizations';
import { HistorySection } from './components/HistorySection';
import { TechnologySection } from './components/TechnologySection';
import { AboutSection } from './components/AboutSection';
import { Footer } from './components/Footer';
import { UnavailablePanel } from './components/UnavailablePanel';

import {
  CurrentPrediction,
  HistoryRecord,
  ModelInfoResponse, PageInfo, PageParams, CatalogRoute, PredictionAggregate,
} from './types/api';
import { api, parseRows } from './api/client';
import type { PublicFailure } from './api/client';
// @ts-ignore
import { validateSnapshot, sourceAgeSeconds as computeSourceAge } from './api/snapshotSchema.js';
import { classifyFreshness, nextFreshnessCheck, type DataSource } from './api/freshness.js';
import { AUTO_RETRY_BUDGET_MS, RETURN_READ_BUDGET_MS, VISIBLE_WAIT_MS, autoRetryPlan, backendIdle, isTransient, mayHaveReachedBackend, rereadMode } from './api/liveRetry.js';
import { RefreshCw } from 'lucide-react';
import { DOCUMENTED_MODEL_INFO } from './api/modelInfo';
// @ts-ignore
import { browserSnapshot, rememberSnapshot, chooseSnapshot } from './api/snapshotStore.js';
import bundledSnapshotRaw from './data/snapshot.json';
import { Language, translations } from './i18n/translations';

// Sanitized failure class of the live read: the client's fixed label, or the
// App's own contract checks. Anything else collapses to a generic label.
const PUBLIC_FAILURES = new Set<PublicFailure>(['timeout','network','aborted','rate_limited','gateway',
  'unavailable','dependency_timeout','http_error','invalid_response','query','inconsistent']);
function failureClass(error: unknown): PublicFailure {
  const failure = (error as {failure?: unknown} | null)?.failure;
  if (typeof failure === 'string' && PUBLIC_FAILURES.has(failure as PublicFailure)) return failure as PublicFailure;
  return error instanceof Error && error.message === 'Inconsistent current population' ? 'inconsistent' : 'invalid_response';
}
const bootSnapshot = chooseSnapshot(browserSnapshot(), validateSnapshot(bundledSnapshotRaw));
const initialSnapshot = bootSnapshot.snapshot;

function initialCurrentPredictions(): CurrentPrediction[] {
  if (!initialSnapshot) return [];
  try { return parseRows({ ...initialSnapshot.current, predictions: initialSnapshot.current.items }); }
  catch { return []; }
}
function initialHistoryRecords(): HistoryRecord[] {
  if (!initialSnapshot || !initialSnapshot.history) return [];
  try { const parsed = parseRows({ ...initialSnapshot.history, predictions: initialSnapshot.history.items }); return parsed.map((row: any, index: number) => ({ ...row, id: initialSnapshot.history.items[index].observation_id, entity_id: '', trip_id: row.trip_id!, stop_id: row.stop_id!, stop_sequence: row.stop_sequence ?? 0, target_next_stop_id: initialSnapshot.history.items[index].target_next_stop_id, created_at: initialSnapshot.history.items[index].prediction_generated_at, prediction_generated_at: initialSnapshot.history.items[index].prediction_generated_at, source_feed_timestamp: row.feed_timestamp, source_silver_version: null, feature_preparation_batch_id: null, model_version: '', feature_contract_hash: '' })); }
  catch { return []; }
}

export function App() {
  const [language, setLanguage] = useState<Language>('it');
  const [freshnessNow, setFreshnessNow] = useState(Date.now());
  const t = translations[language];

  const [activeSection, setActiveSection] = useState<string>('overview');
  const [catalog,setCatalog]=useState<CatalogRoute[]>([]);
  const [catalogError,setCatalogError]=useState(false);
  const loadRoutes=useCallback(()=>{void api.getRoutes().then(routes=>{setCatalog(routes);setCatalogError(false);setRoutesOk(true);}).catch(()=>{setCatalogError(true);setRoutesOk(false);});},[]);
  useEffect(()=>{loadRoutes();},[loadRoutes]);
  const [selectedLine, setSelectedLine] = useState<string | null>(null);
  const [selectedVehicle, setSelectedVehicle] = useState<CurrentPrediction | null>(null);
  const [modeFilter, setModeFilter] = useState<'all' | 'bus' | 'tram'>('all');

  // API Data states
  const [currentPredictions, setCurrentPredictions] = useState<CurrentPrediction[]>(initialCurrentPredictions());
  const [historySource,setHistorySource]=useState<'API'|'LKG'|null>(initialSnapshot?.history?'LKG':null);
  const [historyRecords, setHistoryRecords] = useState<HistoryRecord[]>(initialHistoryRecords());
  const [modelInfo, setModelInfo] = useState<ModelInfoResponse>(DOCUMENTED_MODEL_INFO);

  const [sourceWatermark, setSourceWatermark] = useState<string>(initialSnapshot?.summary?.source_watermark ?? '');
  const [sourceAgeSeconds, setSourceAgeSeconds] = useState<number>(initialSnapshot?.summary?.source_age_seconds ?? NaN);
  const [error, setError] = useState(false);
  const [dismissedInfoBanner, setDismissedInfoBanner] = useState<string | null>(null);
  const [dismissedLkgBanner, setDismissedLkgBanner] = useState<string | null>(null);
  const [networkSummary, setNetworkSummary] = useState<any>(initialSnapshot?.summary ?? null);
  const [snapshotOrigin, setSnapshotOrigin] = useState<'API'|'browser'|'backend'|'bundled'|'memory'>(bootSnapshot.origin);
  const scoringBusy = useRef(false);
  // Bounded automatic re-reads of the live read after a transient failure (issue #106).
  const autoRetries = useRef(0);
  // Background recovery cycle (api/liveRetry.js). reached: a failure of this cycle may
  // have reached the backend. idlePreferUsed: the one prefer re-read a visit may spend. cycleStart/cycleEnded/deadline: the wall-clock budget, request time included.
  // returnRetry: the single re-read on tab return / network back after the cycle ended;
  // returnRetryUsed keeps it from being armed again until a read succeeds.
  const retryReached = useRef(false), retryIdlePreferUsed = useRef(false);
  const cycleStart = useRef<number|null>(null), cycleEnded = useRef(false), autoReadRunning = useRef(false);
  const cycleDeadline = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const lastReturnMode = useRef<'idle-prefer'|'cache-only'>('cache-only');
  const returnRetry = useRef<{mode:'idle-prefer'|'cache-only';background:boolean}|null>(null), returnRetryUsed = useRef(false);
  const autoRetryTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const mounted = useRef(false);
  // Cancels the scoring read and its single retry wait when the page unmounts.
  const liveAbort = useRef<AbortController | null>(null);
  // Last sanitized failure class of the live read (diagnostics only, never payloads).
  const [lastFailure, setLastFailure] = useState<PublicFailure | null>(null);
  const [dataSource, setDataSource] = useState<DataSource>(initialSnapshot ? 'LKG' : null);
  const [lastValidatedAt, setLastValidatedAt] = useState<string | null>(initialSnapshot?.capturedAt ?? null);
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = () => {
      clearTimeout(timer);
      const now = Date.now();
      setFreshnessNow(now);
      timer = setTimeout(tick, nextFreshnessCheck(networkSummary?.source_watermark, now));
    };
    document.addEventListener('visibilitychange', tick);
    window.addEventListener('focus', tick);
    tick();
    return () => {
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', tick);
      window.removeEventListener('focus', tick);
    };
  }, [networkSummary?.source_watermark]);
  const [networkAggregate, setNetworkAggregate] = useState<PredictionAggregate | null>(initialSnapshot?.networkAggregate ?? null);
  const [currentAggregate, setCurrentAggregate] = useState<PredictionAggregate | null>(initialSnapshot?.currentAggregate ?? null);
  const [currentAggregateLoading, setCurrentAggregateLoading] = useState<boolean>(!initialSnapshot);
  const [historyAggregate, setHistoryAggregate] = useState<PredictionAggregate | null>(initialSnapshot?.historyAggregate ?? null);
  const [pageLoaded, setPageLoaded] = useState<boolean>(!!initialSnapshot);
  const [threshold, setThreshold] = useState<number>(initialSnapshot?.current?.items?.[0]?.threshold ?? 0.35);
  const [backendOnline, setBackendOnline] = useState<boolean>(false);
  // Outcome of the latest read of each public non-live source (null = not answered yet). Each source only ever
  // writes its own flag, so the result does not depend on the order in which the requests complete.
  const [routesOk, setRoutesOk] = useState<boolean | null>(null);
  const [historyOk, setHistoryOk] = useState<boolean | null>(null);
  // Derived: the service is reachable when at least one of those sources answered on its latest attempt; it is
  // fully unreachable only when no source answers. It means "the public service answers", not "live scoring
  // works", and it never makes data fresher.
  const serviceReachable = routesOk === true || historyOk === true || backendOnline;

  const [loading, setLoading] = useState<boolean>(!initialSnapshot);
  // With a snapshot the first live read starts in background at mount: start in the
  // refreshing state, so the first frame never renders archived data as current.
  const [isRefreshing, setIsRefreshing] = useState<boolean>(!!initialSnapshot);
  const [isFallback, setIsFallback] = useState<boolean>(false);
  const [isWaking, setIsWaking] = useState<boolean>(false);
  const [autoRetryPending, setAutoRetryPending] = useState<boolean>(false);
  const [wakingMessage, setWakingMessage] = useState<string>('');
  // Elapsed seconds of the loading state shown instead of archived data (UI only).
  // Visible wait: at most VISIBLE_WAIT_MS from page start, then the page shows what it has.
  const [visibleWaitOver, setVisibleWaitOver] = useState(false);

  const emptyPage: PageInfo = {unknown:true,total:0,page:1,page_size:20,total_pages:1};
  const [currentPageInfo,setCurrentPageInfo]=useState<PageInfo>(initialSnapshot ? {source_route_count: initialSnapshot.current.source_route_count, total: initialSnapshot.current.total, page: initialSnapshot.current.page, page_size: initialSnapshot.current.page_size, total_pages: initialSnapshot.current.total_pages} : emptyPage);
  const [historyPageInfo,setHistoryPageInfo]=useState<PageInfo>(initialSnapshot?.history ? {source_route_count: initialSnapshot.history.source_route_count, total: initialSnapshot.history.total, page: initialSnapshot.history.page, page_size: initialSnapshot.history.page_size, total_pages: initialSnapshot.history.total_pages} : emptyPage);
  const [currentLoading,setCurrentLoading]=useState<boolean>(!initialSnapshot), [historyLoading,setHistoryLoading]=useState<boolean>(!initialSnapshot);
  const [currentError,setCurrentError]=useState(false), [historyError,setHistoryError]=useState(false);
  const currentParams=useRef<PageParams>({page:1,page_size:20,sort:'risk_desc'});
  const pendingCurrent=useRef<PageParams|null>(null);
  const historyParams=useRef<PageParams>({page:1,page_size:20,sort:'time_desc'});
  const currentGeneration=useRef(0),historyGeneration=useRef(0);
  const liveGeneration=useRef(0);
  // One live follow-up per page after a retained first answer (never a loop).
  const retainedFollowUp=useRef(false);
  const loadDataRef=useRef<((refresh?:boolean,background?:boolean,cacheOnly?:boolean)=>Promise<void>)|null>(null);
  const networkWatermark=useRef<string|null>(initialSnapshot?.summary?.source_watermark ?? null);
  const networkGenerated=useRef<string|null>(initialSnapshot?.summary?.query_generated_at ?? null);
  const fetchCurrent=useCallback(async(params:PageParams, background=false, hydrationAttempt?:number):Promise<boolean>=>{
    if (scoringBusy.current) return false;
    scoringBusy.current=true;
    const generation=++currentGeneration.current;
    if (hydrationAttempt !== undefined && hydrationAttempt !== liveGeneration.current) {scoringBusy.current=false;return false;}
    if (!background) { setCurrentLoading(true); setCurrentError(false); setCurrentPredictions([]); setSelectedVehicle(null); }
    else { setCurrentLoading(true); }
    if (!background) { setCurrentAggregate(null); }
    setCurrentAggregateLoading(true);
    try {
      const response=await api.getCurrentPredictions(params.page_size??20,false,undefined,params);
      if(generation!==currentGeneration.current)return false;
      const acquiredAt = new Date().toISOString();
      if ((response.pagination.total > 0 || (response.data.source_watermark ?? '') !== '') && classifyFreshness({ watermark: response.data.source_watermark,
        source: 'API', receivedAt: acquiredAt }).status === 'UNAVAILABLE') throw new Error('Invalid source timestamp');
      if(response.data.source_watermark!==networkWatermark.current || response.data.prediction_generated_at!==networkGenerated.current){
        const summary=response.summary ?? await api.getSummary();
        if(generation!==currentGeneration.current)return false;
        if(response.data.source_watermark!==summary.source_watermark || response.data.prediction_generated_at!==summary.query_generated_at)throw new Error('Inconsistent current population');
        networkWatermark.current=summary.source_watermark;networkGenerated.current=summary.query_generated_at;
        setNetworkSummary(summary);
        void api.getCurrentAggregate({}).then(value=>{if(generation===currentGeneration.current)setNetworkAggregate(value);},()=>{});
      }
      setCurrentPredictions(response.data.predictions);setCurrentPageInfo(response.pagination);setPageLoaded(true);setBackendOnline(true);setError(false);
      const retained=response.data.snapshot_state==='retained';
      setSnapshotOrigin(retained?'backend':'API');setDataSource(retained?'LKG':'API');setLastValidatedAt(acquiredAt);setFreshnessNow(Date.now());
      if(response.data.threshold)setThreshold(response.data.threshold);
    await api.getCurrentAggregate(params).then(
      value=>{if(generation===currentGeneration.current)setCurrentAggregate(value);},()=>{},
    );
    return true;
  } catch { if(generation===currentGeneration.current){ setBackendOnline(false); setSnapshotOrigin(previous=>previous==='API'?'memory':previous); setDataSource(previous=>previous ? 'LKG' : null); if(!background){setCurrentPredictions([]);setCurrentPageInfo(emptyPage);setCurrentError(true);} else {setCurrentError(false);} } return false; }
  finally {
    scoringBusy.current=false;
    if(generation===currentGeneration.current){setCurrentLoading(false);setCurrentAggregateLoading(false);}
    const pending=pendingCurrent.current;pendingCurrent.current=null;
    if(pending && mounted.current)void fetchCurrent(pending,false);
  }
  },[]);
  const fetchHistory=useCallback(async(params:PageParams, background=false)=>{
    const generation=++historyGeneration.current;
    if (!background) { setHistoryLoading(true); setHistoryError(false); setHistoryAggregate(null); }

    // Sequential on purpose: the backend serves one history read at a time, so a
    // parallel aggregate would make one of the two calls collide with a 503.
    let pageOk=false;
    try {
      const response=await api.getHistory(params);
      if(generation!==historyGeneration.current)return;
      setHistorySource('API');setHistoryRecords(response.data.predictions);setHistoryPageInfo(response.pagination);setHistoryOk(true);setHistoryError(false);pageOk=true;
    } catch {
      if(generation===historyGeneration.current){
        // A failed page is never rendered as an empty archive, also in background mode.
        setHistoryError(true);
        if(!background){setHistoryRecords([]);setHistoryPageInfo(emptyPage);}
        setHistorySource(previous=>previous?'LKG':null);setHistoryOk(false);
      }
    }
    if(generation!==historyGeneration.current)return;
    try {
      const value=await api.getHistoryAggregate(params);
      if(generation===historyGeneration.current)setHistoryAggregate(value);
    } catch {
      // Partial success: rows stay visible; only the timeline is dropped.
      if(generation===historyGeneration.current&&(!background||!pageOk))setHistoryAggregate(null);
    } finally { if(generation===historyGeneration.current)setHistoryLoading(false); }
  },[]);
  const changeCurrent=useCallback((patch:PageParams)=>{
    currentParams.current={...currentParams.current,...patch};
    if(scoringBusy.current){pendingCurrent.current=currentParams.current;return;}
    void fetchCurrent(currentParams.current, false);
  },[fetchCurrent]);
  const changeHistory=useCallback((patch:PageParams)=>{
    historyParams.current={...historyParams.current,...patch};
    void fetchHistory(historyParams.current, false);
  },[fetchHistory]);
  const spendPrefer=(mode:'idle-prefer'|'cache-only')=>{
    if(mode==='idle-prefer')retryIdlePreferUsed.current=true;
  };
  // Wall-clock end of the background cycle: no new re-read, and an automatic read still
  // running is cancelled (its catch arms the return re-read).
  const endCycleRef=useRef<(()=>void)|null>(null);
  endCycleRef.current=()=>{
    if(!mounted.current)return;
    cycleEnded.current=true;
    if(autoRetryTimer.current!==undefined){
      clearTimeout(autoRetryTimer.current);autoRetryTimer.current=undefined;setAutoRetryPending(false);
      if(!returnRetryUsed.current)returnRetry.current={mode:lastReturnMode.current,background:false};
    } else if(autoReadRunning.current)liveAbort.current?.abort();
  };
  // cacheOnly: an automatic re-read that must not start a build (see api/liveRetry.js).
  const loadData=useCallback(async(refresh=false, background=false, cacheOnly=false)=>{
    if(scoringBusy.current)return;
    scoringBusy.current=true;
    // Any read, manual or automatic, replaces a scheduled automatic re-read.
    if(autoRetryTimer.current!==undefined){clearTimeout(autoRetryTimer.current);autoRetryTimer.current=undefined;}
    setAutoRetryPending(false);returnRetry.current=null;
    if(refresh){
      // A manual refresh (or the retained follow-up) ends any background cycle.
      if(cycleDeadline.current!==undefined){clearTimeout(cycleDeadline.current);cycleDeadline.current=undefined;}
      cycleStart.current=null;cycleEnded.current=false;
    } else if(cycleStart.current===null && !returnRetryUsed.current){
      cycleStart.current=Date.now();cycleEnded.current=false;
      cycleDeadline.current=setTimeout(()=>{cycleDeadline.current=undefined;endCycleRef.current?.();},AUTO_RETRY_BUDGET_MS);
    }
    autoReadRunning.current=!refresh;
    // First read of a visit: `cache=prefer` lets the backend answer at once from its
    // retained snapshot. A retained answer is followed by one normal background read,
    // which brings live data (and filters) without a reload. Refreshes never prefer.
    const prefer=!refresh && !cacheOnly;
    let followUp=false;
    const params={...currentParams.current};
    const attempt=++liveGeneration.current;
    const generation=++currentGeneration.current;
    const active=()=>mounted.current && attempt===liveGeneration.current && generation===currentGeneration.current;
    setIsRefreshing(refresh || background);setError(false);
    if(!background){setLoading(true);setIsWaking(true);setCurrentLoading(true);}
    setWakingMessage(language==='it'?'Avvio del servizio dati…':'Waking data service…');
    const controller=new AbortController();liveAbort.current=controller;
    try {
      // Summary owns the refresh; request the page after it to avoid competing
      // refreshes and transient 503s on an initially empty population.
      // No elapsed-seconds counter: the wait has no known length (issue #106).
      let summary=await api.getSummary(()=>{if(active())setWakingMessage(
        language==='it'?'Connessione agli ultimi dati disponibili…':'Connecting to the latest data…'
      );},{signal:controller.signal,prefer,cacheOnly});
      // After an automatic cache-only recovery of the summary, the dependent reads stay
      // cache-only too: they must not start the build the recovery avoided. Organic
      // loads (summary read normally) are unchanged.
      const recovered=api.isCacheOnly?.(summary)===true;
      const preferDependent=prefer && !recovered && summary.snapshot_state==='retained';
      const response=await api.getCurrentPredictions(params.page_size??20,false,undefined,params,{signal:controller.signal,cacheOnly:recovered,prefer:preferDependent});
      if(!active())return;
      summary=response.summary ?? summary;
      if(response.data.source_watermark!==summary.source_watermark ||
        response.data.prediction_generated_at!==summary.query_generated_at)throw new Error('Inconsistent current population');
      const acquiredAt = new Date().toISOString();
      if ((response.pagination.total > 0 || (summary.source_watermark ?? '') !== '') && classifyFreshness({ watermark: summary.source_watermark,
        source: 'API', receivedAt: acquiredAt }).status === 'UNAVAILABLE') throw new Error('Invalid source timestamp');
      // React batches this synchronous promotion: summary and rows share one population.
      setNetworkSummary(summary);networkWatermark.current=summary.source_watermark;networkGenerated.current=summary.query_generated_at;
      setCurrentPredictions(response.data.predictions);setCurrentPageInfo(response.pagination);
      setPageLoaded(true);setCurrentError(false);setBackendOnline(true);setLastFailure(null);autoRetries.current=0;retryReached.current=false;retryIdlePreferUsed.current=false;
      cycleStart.current=null;cycleEnded.current=false;returnRetryUsed.current=false;lastReturnMode.current='cache-only';
      if(cycleDeadline.current!==undefined){clearTimeout(cycleDeadline.current);cycleDeadline.current=undefined;}
      const retained=summary.snapshot_state==='retained' || response.data.snapshot_state==='retained';
      setSnapshotOrigin(retained?'backend':'API');setDataSource(retained?'LKG':'API');setLastValidatedAt(acquiredAt);setFreshnessNow(Date.now());
      if(response.data.threshold)setThreshold(response.data.threshold);
      if(retained && prefer && !recovered && !retainedFollowUp.current){retainedFollowUp.current=true;followUp=true;}
      const sameScope = !['route','stop','query','risk_class','mode','from','to'].some(k=>{
        const v=(params as any)[k];return v && v!=='all';
      });
      if(sameScope && params.page===1 && params.sort==='risk_desc')rememberSnapshot(summary,response.raw,acquiredAt);
      void api.getCurrentAggregate({},{cacheOnly:recovered,prefer:preferDependent}).then(value=>{if(active()){setNetworkAggregate(value);if(sameScope)setCurrentAggregate(value);}},()=>{});
      if(!sameScope)void api.getCurrentAggregate(params,{cacheOnly:recovered,prefer:preferDependent}).then(value=>{if(active())setCurrentAggregate(value);},()=>{});
    } catch (failure) {
      if(active()){
        const failed=failureClass(failure);
        setLastFailure(failed);setBackendOnline(false);setError(true);setSnapshotOrigin(previous=>previous==='API'?'memory':previous);setDataSource(previous=>previous ? 'LKG' : null);
        // Automatic reads only: a manual refresh or the retained follow-up is not repeated.
        if(mayHaveReachedBackend(failed))retryReached.current=true;
        const idle=backendIdle(failure);
        const state={reached:retryReached.current,idle,idlePreferUsed:retryIdlePreferUsed.current,
          elapsedMs:cycleStart.current===null ? 0 : Date.now()-cycleStart.current};
        if(isTransient(failed))lastReturnMode.current=rereadMode(failed,state);
        const plan=refresh || cycleEnded.current ? null : autoRetryPlan(failed, autoRetries.current, state);
        if(plan!==null){
          spendPrefer(plan.mode);
          autoRetries.current+=1;setAutoRetryPending(true);
          autoRetryTimer.current=setTimeout(()=>{autoRetryTimer.current=undefined;
            if(!mounted.current)return;
            // Another read is already running: it settles the state, nothing waits forever.
            if(scoringBusy.current){setAutoRetryPending(false);return;}
            void loadDataRef.current?.(false,background,plan.cacheOnly);},plan.delay);
        } else if(!refresh && (isTransient(failed) || (failed==='aborted' && cycleEnded.current))){
          // Cycle over (budget, attempts or deadline): explicit state now; at most one more
          // re-read if the tab returns or the network comes back.
          cycleEnded.current=true;
          if(cycleDeadline.current!==undefined){clearTimeout(cycleDeadline.current);cycleDeadline.current=undefined;}
          if(!returnRetryUsed.current)returnRetry.current={mode:lastReturnMode.current,background};
        }
      }
    } finally {
      autoReadRunning.current=false;
      if(liveAbort.current===controller)liveAbort.current=null;
      scoringBusy.current=false;
      if(attempt===liveGeneration.current){setLoading(false);setIsRefreshing(false);setIsWaking(false);}
      if(active()){setCurrentLoading(false);setCurrentAggregateLoading(false);}
      const pending=pendingCurrent.current;pendingCurrent.current=null;
      if(pending && mounted.current)void fetchCurrent(pending,false);
      else if(followUp && mounted.current)queueMicrotask(()=>{if(mounted.current)void loadDataRef.current?.(true,true);});
    }

  },[language,fetchCurrent]);
  loadDataRef.current=loadData;
  useEffect(()=>{void fetchHistory(historyParams.current,!!initialSnapshot);},[fetchHistory]);
  // Issue #106: after a spin-down the catalog and history reads time out (15 s) while the
  // container starts, and nothing read them again. When the live read proves the service
  // answers, each read that failed is repeated once. Neither touches the warehouse, and
  // nothing polls: a new attempt needs another offline-to-online transition.
  const routesOkRef=useRef(routesOk);routesOkRef.current=routesOk;
  const historyOkRef=useRef(historyOk);historyOkRef.current=historyOk;
  useEffect(()=>{
    if(!backendOnline)return;
    if(routesOkRef.current===false)loadRoutes();
    if(historyOkRef.current===false)void fetchHistory(historyParams.current,true);
  },[backendOnline,loadRoutes,fetchHistory]);
  // Only a real unmount cancels the live read; a language change keeps it running.
  useEffect(()=>()=>{liveAbort.current?.abort();if(autoRetryTimer.current!==undefined)clearTimeout(autoRetryTimer.current);if(cycleDeadline.current!==undefined)clearTimeout(cycleDeadline.current);},[]);
  useEffect(()=>{const timer=setTimeout(()=>setVisibleWaitOver(true),VISIBLE_WAIT_MS);return ()=>clearTimeout(timer);},[]);
  // One re-read when the tab becomes visible or the network comes back, only after the
  // automatic re-reads are exhausted and only once: no polling.
  useEffect(()=>{
    const onReturn=()=>{
      if(document.visibilityState==='hidden')return;
      const pending=returnRetry.current;if(!pending||scoringBusy.current||returnRetryUsed.current)return;
      returnRetry.current=null;returnRetryUsed.current=true;
      // A prefer allowance already spent in this visit is never spent twice.
      const spent=pending.mode==='idle-prefer' && retryIdlePreferUsed.current;
      const mode=spent ? 'cache-only' : pending.mode;spendPrefer(mode);
      if(cycleDeadline.current!==undefined)clearTimeout(cycleDeadline.current);
      cycleDeadline.current=setTimeout(()=>{cycleDeadline.current=undefined;endCycleRef.current?.();},RETURN_READ_BUDGET_MS);
      void loadDataRef.current?.(false,pending.background,mode==='cache-only');
    };
    document.addEventListener('visibilitychange',onReturn);window.addEventListener('online',onReturn);
    return ()=>{document.removeEventListener('visibilitychange',onReturn);window.removeEventListener('online',onReturn);};
  },[]);
  useEffect(()=>{
    mounted.current=true;
    document.documentElement.lang=language;void loadData(false,!!initialSnapshot);
    return ()=>{mounted.current=false;};
  },[loadData,language]);
  const handleNavigate=(sectionId:string)=>{
    setActiveSection(sectionId);
    if(sectionId==='overview')window.scrollTo({top:0,behavior:'smooth'});
    else document.getElementById(sectionId)?.scrollIntoView({behavior:'smooth'});
  };
  const searchCurrent=useCallback((value:string)=>{setSelectedVehicle(null);setSelectedLine(null);changeCurrent({query:value,route:undefined,page:1});},[changeCurrent]);
  const handleSelectLine=(routeId:string|null)=>{
    setSelectedLine(routeId);setSelectedVehicle(null);
    changeCurrent({route:routeId??undefined,query:undefined,page:1});
  };
  const handleHistoryFilterChange=(route?:string,majorOnly?:boolean)=>{
    changeHistory({route,risk_class:majorOnly?'major':'all',page:1});
  };

  const liveScoringFailed = error || currentError;
  // While the live read is still waiting (service starting), short catalog/history
  // timeouts do not prove the service is down: the header stays "not yet checked".
  const scoringPending = loading || isWaking || isRefreshing || currentLoading || autoRetryPending;
  const degraded = liveScoringFailed && serviceReachable;
  // Data older than the backend's 24 h retained window that did not come from the
  // backend (bundled, browser or page copy). While the live read is still running
  // (service start, retained snapshot check, build wait) they are not shown at all:
  // the page shows a loading state instead. Only when the read really fails are
  // they shown, as an explicit archive, never as current data.
  const outsideWindow = dataSource === 'LKG' && snapshotOrigin !== 'backend' && snapshotOrigin !== 'API' &&
    !!networkSummary?.source_watermark && computeSourceAge(networkSummary.source_watermark, freshnessNow) > 86400;
  // A scheduled automatic re-read keeps the loading state: the archive appears only once
  // the bounded re-reads are exhausted.
  const recovering = outsideWindow && (!liveScoringFailed || autoRetryPending) && (loading || isRefreshing || isWaking || currentLoading || autoRetryPending);
  // The compact "updating" state lasts at most VISIBLE_WAIT_MS from page start; after it the
  // page shows the archive, labelled as such, while recovery continues in the background.
  const awaitingFresh = recovering && !visibleWaitOver;
  // Shown whenever such data are on screen, and not dismissible.
  const archived = outsideWindow && !awaitingFresh;
  // Any origin, backend and API included: data older than 24 h are a historical snapshot,
  // and no wording on the page may present them as the current situation.
  const historical = !awaitingFresh && !!networkSummary?.source_watermark &&
    computeSourceAge(networkSummary.source_watermark, freshnessNow) > 86400;
  const freshness = classifyFreshness({ watermark: networkSummary?.source_watermark,
    source: dataSource, receivedAt: lastValidatedAt, now: freshnessNow });
  return (
    <div className="min-h-screen bg-[#F8F9FA] flex flex-col font-sans selection:bg-[#8E001C] selection:text-white">
      <Header
        language={language}
        setLanguage={setLanguage}
        t={t}
        activeSection={activeSection}
        onNavigate={handleNavigate}
        isFallback={isFallback}
        backendOnline={backendOnline}
        apiReachable={serviceReachable ? true : routesOk===false && historyOk===false && !scoringPending ? false : null}
        scoringState={currentLoading || isRefreshing ? 'updating' : backendOnline && dataSource==='API' ? 'available' : 'unavailable'}
        dataStatus={freshness.status}
        unavailable={(liveScoringFailed && !serviceReachable) || loading}
        degraded={degraded}
        isChecking={currentLoading}
        isWaking={isWaking || loading}
        wakingMessage={wakingMessage}
        onRefresh={() => {void loadData(true, true);void fetchHistory(historyParams.current,true);}}
        isRefreshing={isRefreshing}
      />
      <main className="flex-1 max-w-7xl w-full mx-auto px-4 sm:px-6 lg:px-8 pt-4 space-y-6" data-last-failure={lastFailure ?? undefined}>
        {awaitingFresh && <div role="status" aria-live="polite" data-fresh-loading="true" className="flex items-start gap-3 rounded-xl border border-[#E5E7EB] bg-white px-4 py-3 text-sm text-[#4B5563]">
          <RefreshCw aria-hidden="true" className="mt-0.5 h-4 w-4 shrink-0 text-[#8E001C] motion-safe:animate-spin"/>
          <p><span className="font-semibold text-[#111827]">{language==='it' ? 'Aggiornamento dei dati in corso.' : 'Updating the data.'}</span>{' '}
            {language==='it'
              ? 'L\'avvio del servizio può richiedere alcuni minuti; la pagina si aggiorna da sola.'
              : 'Starting the service can take a few minutes; the page updates by itself.'}</p>
        </div>}
        {/* The archive notice carries the message while archive data are shown. */}
        {!awaitingFresh && !archived && networkSummary && dismissedInfoBanner !== `${snapshotOrigin}|${error}` && <div role="status" className="relative rounded-xl border border-[#E5E7EB] bg-white p-3 pr-10 text-sm text-[#4B5563]">
          <button type="button" onClick={() => setDismissedInfoBanner(`${snapshotOrigin}|${error}`)}
            aria-label={language==='it' ? 'Chiudi banner informativo' : 'Close information banner'}
            className="absolute right-2 top-2 flex h-6 w-6 items-center justify-center rounded text-[#6B7280] hover:text-[#111827] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#8E001C]"><span aria-hidden="true">×</span></button>
          {language==='it' ? ({API:'Dati API validati',memory:'Snapshot conservato in questa pagina',browser:'Snapshot conservato nel browser',backend:'Snapshot conservato dal backend',bundled:'Snapshot LKG distribuito'}[snapshotOrigin]) : ({API:'Validated API data',memory:'Snapshot retained in this page',browser:'Browser-retained snapshot',backend:'Backend-retained snapshot',bundled:'Bundled LKG snapshot'}[snapshotOrigin])}
          {' · '}{language==='it' ? (currentLoading || isRefreshing ? 'Consultabile subito; aggiornamento scoring in corso. I timestamp del feed restano invariati.' : 'Freschezza riferita al feed sorgente, non alla connessione API.') : (currentLoading || isRefreshing ? 'Available now; scoring update in progress. Source timestamps remain unchanged.' : 'Freshness refers to the source feed, not API connectivity.')}
          {error && <p>{autoRetryPending
            ? (language==='it' ? 'Aggiornamento non riuscito; la pagina riprova in automatico.' : 'Update failed; the page retries automatically.')
            : (language==='it' ? 'Aggiornamento non riuscito. Il pulsante Aggiorna esegue un nuovo tentativo.' : 'Update failed. The Refresh button makes a new attempt.')}</p>}
        </div>}

        {error && !initialSnapshot && <div role="alert" className="bg-white border border-[#8E001C] rounded-xl p-4">
          <p>{t.states.unavailable}. {language === 'it' ? 'Nessun dato dimostrativo viene mostrato.' : 'No synthetic data is shown.'}</p>
          <button type="button" onClick={() => loadData(true, false)} className="underline">{language === 'it' ? 'Riprova' : 'Retry'}</button>
        </div>}
        {(degraded || archived) && dataSource === 'LKG' && lastValidatedAt && (archived || dismissedLkgBanner !== `${snapshotOrigin}|${error}|${currentError}|${lastValidatedAt}`) && <div role={archived ? 'alert' : 'status'} data-archive={archived ? 'true' : undefined} className={`relative bg-white border border-[#FFB300] rounded-xl p-3 text-sm text-[#4B5563] ${archived ? '' : 'pr-10'}`}>
          {!archived && <button type="button" onClick={() => setDismissedLkgBanner(`${snapshotOrigin}|${error}|${currentError}|${lastValidatedAt}`)}
            aria-label={language==='it' ? 'Chiudi avviso snapshot' : 'Close snapshot notice'}
            className="absolute right-2 top-2 flex h-6 w-6 items-center justify-center rounded text-[#6B7280] hover:text-[#111827] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#8E001C]"><span aria-hidden="true">×</span></button>}
          {archived ? <span className="flex items-start gap-2" data-recovering={recovering ? 'true' : undefined}>
            {recovering && <RefreshCw aria-hidden="true" className="mt-0.5 h-4 w-4 shrink-0 text-[#9A3412] motion-safe:animate-spin"/>}
            <span>{language === 'it'
            ? `${recovering ? 'Dati recenti non ancora disponibili.' : 'Dati recenti non disponibili in questo momento.'} Quello che vedi è un archivio${networkSummary?.source_watermark ? ` del feed sorgente delle ${new Date(networkSummary.source_watermark).toLocaleString('it-IT',{timeZone:'Europe/Rome'})}` : ''}: non descrive la situazione attuale. ${recovering ? 'Il servizio si sta avviando: la pagina riprova in automatico e si aggiorna da sola appena i dati sono pronti.' : 'Riprova tra qualche minuto con il pulsante Aggiorna.'}`
            : `${recovering ? 'Recent data are not available yet.' : 'Recent data are not available right now.'} What you see is an archive${networkSummary?.source_watermark ? ` of the source feed as of ${new Date(networkSummary.source_watermark).toLocaleString('en-GB',{timeZone:'Europe/Rome'})}` : ''}: it does not describe the current situation. ${recovering ? 'The service is starting: the page retries automatically and updates by itself as soon as the data are ready.' : 'Try again in a few minutes with the Refresh button.'}`}</span></span>
          : language === 'it'
            ? `Le previsioni correnti non sono al momento disponibili: sono mostrati i dati dell'ultimo snapshot validato. Snapshot acquisito il ${new Date(lastValidatedAt).toLocaleString('it-IT',{timeZone:'Europe/Rome'})}${networkSummary?.source_watermark ? `; i dati si riferiscono al feed sorgente delle ${new Date(networkSummary.source_watermark).toLocaleString('it-IT',{timeZone:'Europe/Rome'})}` : ''}. L'ora di acquisizione non coincide con l'ora dei dati. Non sono dati in tempo reale.`
            : `Current predictions are temporarily unavailable: the last validated snapshot is shown. Snapshot captured on ${new Date(lastValidatedAt).toLocaleString('en-GB',{timeZone:'Europe/Rome'})}${networkSummary?.source_watermark ? `; the data refer to the source feed as of ${new Date(networkSummary.source_watermark).toLocaleString('en-GB',{timeZone:'Europe/Rome'})}` : ''}. The capture time is not the time of the data. This is not real-time data.`}
        </div>}
        {historical && !archived && <div role="status" data-historical="true" className="bg-white border border-[#FFB300] rounded-xl p-3 text-sm text-[#4B5563]">
          {language==='it'
            ? `Snapshot storico: i dati più recenti disponibili si riferiscono al feed sorgente delle ${new Date(networkSummary!.source_watermark).toLocaleString('it-IT',{timeZone:'Europe/Rome'})} e non descrivono la situazione attuale.`
            : `Historical snapshot: the most recent data available refer to the source feed as of ${new Date(networkSummary!.source_watermark).toLocaleString('en-GB',{timeZone:'Europe/Rome'})} and do not describe the current situation.`}
        </div>}
        {!currentLoading && !currentError && !loading && !error && currentPredictions.length === 0 && <p role="status">{t.states.noCurrentData}</p>}
        {!awaitingFresh && <>
        <HeroOverview
          historical={historical}
          freshness={freshness}
          dataSource={dataSource}
          lastValidatedAt={lastValidatedAt}
          sourceWatermark={networkSummary?.source_watermark ?? ''}
          sourceAgeSeconds={networkSummary?.source_watermark ? computeSourceAge(networkSummary.source_watermark, freshnessNow) : NaN}
          predictionCount={networkSummary?.scored_count ?? null}
          majorCount={networkSummary?.major_delay_count ?? null}
          medianDelaySeconds={networkSummary?.median_observed_delay_seconds ?? NaN}
          p90DelaySeconds={networkSummary?.p90_observed_delay_seconds ?? NaN}
          isFallback={isFallback}
          isWaking={isWaking || loading}
          wakingMessage={wakingMessage}
          t={t}
          language={language}
        />
        {networkSummary ? (
          <ProbabilityVisualizations
          historical={historical}
            networkSummary={networkSummary}
            predictions={currentPredictions}
            threshold={threshold}
            onSelectLine={handleSelectLine}
            t={t}
            language={language}
          />
        ) : null}
        <LineSearch
          catalog={catalog}
          catalogError={catalogError}
          currentRouteCount={networkSummary?.route_count}
          historyRouteCount={historyPageInfo.source_route_count}
          predictions={currentPredictions}
          onSelectLine={handleSelectLine}
          selectedLine={selectedLine}
          onSearch={searchCurrent}
          t={t}
          language={language}
        />
        {selectedLine ? (
          <LineDetailView
            routeId={selectedLine}
            catalogRouteType={catalog.find(route => route.route_id === selectedLine)?.route_type}
            predictions={currentPredictions}
            aggregate={currentAggregate}
            aggregateLoading={currentAggregateLoading}
            onBack={() => handleSelectLine(null)}
            onInspectVehicle={(veh) => setSelectedVehicle(veh)}
            t={t}
            language={language}
          />
        ) : (
          <CentralMobilityMap
            criticalRoutes={networkSummary?.critical_routes ?? []}
            predictions={currentPredictions}
            totalObservations={pageLoaded ? currentPageInfo.total : null}
            hasActiveFilters={Boolean(currentParams.current.route || currentParams.current.stop ||
              currentParams.current.query || (currentParams.current.risk_class && currentParams.current.risk_class !== 'all') ||
              (currentParams.current.mode && currentParams.current.mode !== 'all'))}
            selectedLine={selectedLine}
            onSelectLine={handleSelectLine}
            selectedVehicle={selectedVehicle}
            onSelectVehicle={setSelectedVehicle}
            modeFilter={modeFilter}
            onSetModeFilter={setModeFilter}
            t={t}
            language={language}
          />
        )}
        <LivePredictions
          historical={historical}
          catalog={catalog}
          predictions={currentPredictions}
          loading={currentLoading}
          pageInfo={currentPageInfo}
          onParametersChange={changeCurrent}
          error={currentError}
          threshold={threshold}
          onSelectLine={handleSelectLine}
          selectedLine={selectedLine}
          t={t}
          language={language}
        />
        </>}
        <HistoricalAnalytics language={language}/>
        <HistorySection
          source={historySource}
          catalog={catalog}
          records={historyRecords}
          aggregate={historyAggregate}
          loading={historyLoading}
          pageInfo={historyPageInfo}
          onParametersChange={changeHistory}
          error={historyError}
          onFilterChange={handleHistoryFilterChange}
          t={t}
          language={language}
        />
        <TechnologySection
          modelInfo={modelInfo}
          aggregate={networkAggregate}
          threshold={threshold}
          t={t}
          language={language}
        />
        <AboutSection t={t} language={language} />
      </main>
      <Footer t={t} />
    </div>
  );
}

export default App;
