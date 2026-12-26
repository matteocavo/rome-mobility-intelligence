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
  useEffect(()=>{void api.getRoutes().then(routes=>{setCatalog(routes);setRoutesOk(true);}).catch(()=>{setCatalogError(true);setRoutesOk(false);});},[]);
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
  const [wakingMessage, setWakingMessage] = useState<string>('');
  // Elapsed seconds of the loading state shown instead of archived data (UI only).
  const [freshWaitSeconds, setFreshWaitSeconds] = useState(0);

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
  const loadDataRef=useRef<((refresh?:boolean,background?:boolean)=>Promise<void>)|null>(null);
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
  const loadData=useCallback(async(refresh=false, background=false)=>{
    if(scoringBusy.current)return;
    scoringBusy.current=true;
    // First read of a visit: `cache=prefer` lets the backend answer at once from its
    // retained snapshot. A retained answer is followed by one normal background read,
    // which brings live data (and filters) without a reload. Refreshes never prefer.
    const prefer=!refresh;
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
      let summary=await api.getSummary((message,seconds)=>{if(active())setWakingMessage(
        language==='it'?`Connessione agli ultimi dati disponibili… (${seconds}s)`:`${message} (${seconds}s)`
      );},{signal:controller.signal,prefer});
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
      setPageLoaded(true);setCurrentError(false);setBackendOnline(true);setLastFailure(null);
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
      if(active()){setLastFailure(failureClass(failure));setBackendOnline(false);setError(true);setSnapshotOrigin(previous=>previous==='API'?'memory':previous);setDataSource(previous=>previous ? 'LKG' : null);}
    } finally {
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
  // Only a real unmount cancels the live read; a language change keeps it running.
  useEffect(()=>()=>{liveAbort.current?.abort();},[]);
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
  const degraded = liveScoringFailed && serviceReachable;
  // Data older than the backend's 24 h retained window that did not come from the
  // backend (bundled, browser or page copy). While the live read is still running
  // (service start, retained snapshot check, build wait) they are not shown at all:
  // the page shows a loading state instead. Only when the read really fails are
  // they shown, as an explicit archive, never as current data.
  const outsideWindow = dataSource === 'LKG' && snapshotOrigin !== 'backend' && snapshotOrigin !== 'API' &&
    !!networkSummary?.source_watermark && computeSourceAge(networkSummary.source_watermark, freshnessNow) > 86400;
  const awaitingFresh = outsideWindow && !liveScoringFailed && (loading || isRefreshing || isWaking || currentLoading);
  // Shown whenever such data are on screen (after a failed read), and not dismissible.
  const archived = outsideWindow && !awaitingFresh;
  useEffect(()=>{
    if(!awaitingFresh){setFreshWaitSeconds(0);return;}
    const started=Date.now();
    setFreshWaitSeconds(0);
    const timer=setInterval(()=>setFreshWaitSeconds(Math.floor((Date.now()-started)/1000)),1000);
    return ()=>clearInterval(timer);
  },[awaitingFresh]);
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
        apiReachable={serviceReachable ? true : routesOk===false && historyOk===false ? false : null}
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
      <main className="flex-1 max-w-7xl w-full mx-auto px-4 sm:px-6 lg:px-8 space-y-6" data-last-failure={lastFailure ?? undefined}>
        {awaitingFresh && <div role="status" aria-live="polite" data-fresh-loading="true" className="rounded-xl border border-[#E5E7EB] bg-white p-6 text-[#111827]">
          <p className="text-lg font-semibold">{language==='it' ? 'Sto caricando i dati più recenti…' : 'Loading the most recent data…'}</p>
          <p className="mt-1 text-sm text-[#4B5563]">{language==='it'
            ? 'Il servizio dati si sta avviando o sta preparando lo snapshot corrente. Di solito serve meno di un minuto; la pagina si aggiorna da sola.'
            : 'The data service is starting or preparing the current snapshot. This usually takes less than a minute; the page updates by itself.'}</p>
          {/* Indeterminate: no aria-valuenow, the build duration is not known in advance. */}
          <div role="progressbar" aria-label={language==='it' ? 'Caricamento in corso' : 'Loading in progress'}
            className="mt-4 h-2 w-full overflow-hidden rounded-full bg-[#F3F4F6]"><div className="rmi-indeterminate h-full rounded-full bg-[#8E001C]"/></div>
          <p className="mt-2 text-xs text-[#6B7280]" data-fresh-elapsed={freshWaitSeconds}>{language==='it' ? `${freshWaitSeconds} s trascorsi` : `${freshWaitSeconds} s elapsed`}</p>
        </div>}
        {!awaitingFresh && networkSummary && dismissedInfoBanner !== `${snapshotOrigin}|${error}` && <div role="status" className="relative rounded-xl border border-[#E5E7EB] bg-white p-3 pr-10 text-sm text-[#4B5563]">
          <button type="button" onClick={() => setDismissedInfoBanner(`${snapshotOrigin}|${error}`)}
            aria-label={language==='it' ? 'Chiudi banner informativo' : 'Close information banner'}
            className="absolute right-2 top-2 flex h-6 w-6 items-center justify-center rounded text-[#6B7280] hover:text-[#111827] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#8E001C]"><span aria-hidden="true">×</span></button>
          {language==='it' ? ({API:'Dati API validati',memory:'Snapshot conservato in questa pagina',browser:'Snapshot conservato nel browser',backend:'Snapshot conservato dal backend',bundled:'Snapshot LKG distribuito'}[snapshotOrigin]) : ({API:'Validated API data',memory:'Snapshot retained in this page',browser:'Browser-retained snapshot',backend:'Backend-retained snapshot',bundled:'Bundled LKG snapshot'}[snapshotOrigin])}
          {' · '}{language==='it' ? (currentLoading || isRefreshing ? 'Consultabile subito; aggiornamento scoring in corso. I timestamp del feed restano invariati.' : 'Freschezza riferita al feed sorgente, non alla connessione API.') : (currentLoading || isRefreshing ? 'Available now; scoring update in progress. Source timestamps remain unchanged.' : 'Freshness refers to the source feed, not API connectivity.')}
          {error && <p>{language==='it' ? 'Aggiornamento non riuscito. Il pulsante Aggiorna esegue un solo nuovo tentativo; nessun retry automatico.' : 'Update failed. The Refresh button makes one new attempt; there is no automatic retry.'}</p>}
        </div>}

        {error && !initialSnapshot && <div role="alert" className="bg-white border border-[#8E001C] rounded-xl p-4">
          <p>{t.states.unavailable}. {language === 'it' ? 'Nessun dato dimostrativo viene mostrato.' : 'No synthetic data is shown.'}</p>
          <button type="button" onClick={() => loadData(true, false)} className="underline">{language === 'it' ? 'Riprova' : 'Retry'}</button>
        </div>}
        {(degraded || archived) && dataSource === 'LKG' && lastValidatedAt && (archived || dismissedLkgBanner !== `${snapshotOrigin}|${error}|${currentError}|${lastValidatedAt}`) && <div role={archived ? 'alert' : 'status'} data-archive={archived ? 'true' : undefined} className={`relative bg-white border border-[#FFB300] rounded-xl p-3 text-sm text-[#4B5563] ${archived ? '' : 'pr-10'}`}>
          {!archived && <button type="button" onClick={() => setDismissedLkgBanner(`${snapshotOrigin}|${error}|${currentError}|${lastValidatedAt}`)}
            aria-label={language==='it' ? 'Chiudi avviso snapshot' : 'Close snapshot notice'}
            className="absolute right-2 top-2 flex h-6 w-6 items-center justify-center rounded text-[#6B7280] hover:text-[#111827] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#8E001C]"><span aria-hidden="true">×</span></button>}
          {archived ? (language === 'it'
            ? `Dati recenti non disponibili in questo momento. Quello che vedi è un archivio${networkSummary?.source_watermark ? ` del feed sorgente delle ${new Date(networkSummary.source_watermark).toLocaleString('it-IT',{timeZone:'Europe/Rome'})}` : ''}: non descrive la situazione attuale. Riprova tra qualche minuto con il pulsante Aggiorna.`
            : `Recent data are not available right now. What you see is an archive${networkSummary?.source_watermark ? ` of the source feed as of ${new Date(networkSummary.source_watermark).toLocaleString('en-GB',{timeZone:'Europe/Rome'})}` : ''}: it does not describe the current situation. Try again in a few minutes with the Refresh button.`)
          : language === 'it'
            ? `Le previsioni correnti non sono al momento disponibili: sono mostrati i dati dell'ultimo snapshot validato. Snapshot acquisito il ${new Date(lastValidatedAt).toLocaleString('it-IT',{timeZone:'Europe/Rome'})}${networkSummary?.source_watermark ? `; i dati si riferiscono al feed sorgente delle ${new Date(networkSummary.source_watermark).toLocaleString('it-IT',{timeZone:'Europe/Rome'})}` : ''}. L'ora di acquisizione non coincide con l'ora dei dati. Non sono dati in tempo reale.`
            : `Current predictions are temporarily unavailable: the last validated snapshot is shown. Snapshot captured on ${new Date(lastValidatedAt).toLocaleString('en-GB',{timeZone:'Europe/Rome'})}${networkSummary?.source_watermark ? `; the data refer to the source feed as of ${new Date(networkSummary.source_watermark).toLocaleString('en-GB',{timeZone:'Europe/Rome'})}` : ''}. The capture time is not the time of the data. This is not real-time data.`}
        </div>}
        {!currentLoading && !currentError && !loading && !error && currentPredictions.length === 0 && <p role="status">{t.states.noCurrentData}</p>}
        {!awaitingFresh && <>
        <HeroOverview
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
