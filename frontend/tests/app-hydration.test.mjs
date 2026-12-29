import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { resolve, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';
import React from 'react';
import { createRoot } from 'react-dom/client';
import { act } from 'react';
import { JSDOM } from 'jsdom';

// Render the actual App with real React hooks and validator. Only child views
// and API transport are replaced, in an isolated compiled copy; no source data changes.
const root = resolve('.');
const stamp = '2026-10-29T06:00:00Z';
const row = { observation_id: 'obs-1', route_id: '64', stop_id: '70031', threshold: .35,
  major_delay_probability: .6, predicted_major_delay: true, source_watermark: stamp };
const bundle = {
  version: 1,
  summary: { coverage: 'current_scoring_population', scored_count: 1, route_count: 1,
    observed_delay_distribution: { early: 0, minor: 1, moderate: 0, major: 0, critical: 0 },
    source_watermark: stamp, query_generated_at: stamp },
  current: { coverage: 'current_scoring_population', items: [row], total: 1,
    page: 1, page_size: 20, total_pages: 1, source_watermark: stamp, population_generated_at: stamp },
};

async function mount(snapshot, apiMock, options = {}) {
  const directory = mkdtempSync(join(root, 'tests/.compiled-app-'));
  const captured = {};
  globalThis.__rmiBootstrapProbe = (name, props) => { captured[name] = props; return null; };
  const dom = new JSDOM('<div id="root"></div>',{url:'https://rmi.test/'});
  if(options.saved)dom.window.localStorage.setItem('rmi.public.snapshot.v1',JSON.stringify(options.saved));
  globalThis.window = dom.window; globalThis.document = dom.window.document;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  globalThis.__rmiApi = apiMock;
  let reactRoot;
  try {
    let code = ts.transpileModule(readFileSync(join(root, 'src/App.tsx'), 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    code = code.replace(/import ([\s\S]*?) from ['"]([^'"]+)['"];?/g, (statement, bindings, specifier) => {
      if (!specifier.startsWith('.')) return statement;
      if (specifier.startsWith('./components/')) {
        const name = bindings.match(/\{\s*(\w+)/)[1];
        return `const ${name} = props => globalThis.__rmiBootstrapProbe('${name}', props);`;
      }
      if (specifier === './api/client') return `import { parseRows } from '${pathToFileURL(join(root, 'src/api/snapshotSchema.js')).href}'; const api = globalThis.__rmiApi;`;
      if (specifier === './api/snapshotStore.js') return statement.replace(specifier, pathToFileURL(join(root, 'src/api/snapshotStore.js')).href);
      if (specifier === './api/snapshotSchema.js') return statement.replace(specifier, pathToFileURL(join(root, 'src/api/snapshotSchema.js')).href);
      if (specifier === './api/freshness.js') return statement.replace(specifier, pathToFileURL(join(root, 'src/api/freshness.js')).href);
      // Real retry policy; tests may shorten its delays with globalThis.__rmiRetryScale.
      if (specifier === './api/liveRetry.js') return `import * as __lr from '${pathToFileURL(join(root, 'src/api/liveRetry.js')).href}'; const __s = globalThis.__rmiRetryScale ?? 1; const { backendIdle, mayHaveReachedBackend, isTransient, rereadMode } = __lr; const VISIBLE_WAIT_MS = __lr.VISIBLE_WAIT_MS * __s; const AUTO_RETRY_BUDGET_MS = __lr.AUTO_RETRY_BUDGET_MS * __s; const RETURN_READ_BUDGET_MS = __lr.RETURN_READ_BUDGET_MS * __s; const autoRetryPlan = (f, a, st = {}) => { const p = __lr.autoRetryPlan(f, a, {...st, elapsedMs: (st.elapsedMs ?? 0) / __s}); return p === null ? null : {...p, delay: p.delay * __s}; };`;
      if (specifier === './api/modelInfo') return 'const DOCUMENTED_MODEL_INFO = {};';
      if (specifier === './data/snapshot.json') return `const bundledSnapshotRaw = ${JSON.stringify(snapshot)};`;
      if (specifier === './i18n/translations') return `const translations = {it:{states:{unavailable:'Unavailable'}},en:{states:{unavailable:'Unavailable'}}};`;
      throw new Error(`Unexpected App dependency: ${specifier}`);
    });
    const target = join(directory, 'App.js');
    writeFileSync(target, code);
    const { App } = await import(pathToFileURL(target).href);
    reactRoot = createRoot(document.getElementById('root'));
    await act(async () => { reactRoot.render(options.strict ? React.createElement(React.StrictMode,null,React.createElement(App)) : React.createElement(App)); });
    return { views: captured, refresh: () => act(async () => { captured.Header.onRefresh(); }),
      searchCurrent: value => act(async () => { captured.LineSearch.onSearch(value); }),
      close: async () => { await act(async () => reactRoot.unmount()); cleanup(); } };
  } catch (error) { cleanup(); throw error; }
  function cleanup() {
    delete globalThis.__rmiBootstrapProbe; delete globalThis.__rmiApi;
    dom.window.close(); delete globalThis.window; delete globalThis.document; delete globalThis.IS_REACT_ACT_ENVIRONMENT;
    rmSync(directory, { recursive: true, force: true });
  }
}


const deferred = () => { let resolve, reject; const promise = new Promise((a,b) => { resolve=a; reject=b; }); return {promise,resolve,reject}; };
const current = count => ({data:{predictions:Array.from({length:count},()=>({...row})),source_watermark:stamp,prediction_generated_at:stamp,threshold:.35},pagination:{total:count,page:1,page_size:20,total_pages:1}});
const summary = count => ({...bundle.summary,scored_count:count});
// A bundle inside the 24 h window: shown at once while the live read runs (older
// data are covered by the issue #106 loading-state tests at the end of this file).
const recentBundle = () => { const feed=new Date(Date.now()-3600000).toISOString();
  return {...JSON.parse(JSON.stringify(bundle).replaceAll(stamp,feed)),capturedAt:new Date(Date.now()-1800000).toISOString()}; };
const api = overrides => ({ getRoutes:async()=>[],getSummary:async()=>summary(2),getCurrentPredictions:async()=>current(2),
 getCurrentAggregate:async()=>null,getHistoryAggregate:async()=>null,getHistory:async()=>({data:{predictions:[]},pagination:{total:0,page:1,page_size:20,total_pages:1}}),...overrides });

test('summary success and current failure never advertises online or replaces LKG', async()=>{
 const app=await mount(bundle,api({getCurrentPredictions:async()=>{throw new Error('offline');}}));
 try { assert.equal(app.views.Header.backendOnline,false); assert.equal(app.views.HeroOverview.predictionCount,1); assert.equal(app.views.LivePredictions.predictions.length,1);
   assert.equal(app.views.HeroOverview.dataSource,'LKG');assert.equal(app.views.Header.dataStatus,'STALE'); }
 finally {await app.close();}
});
test('refresh keeps latest live rows visible and retains them after failure',async()=>{
 const mock=api(); const app=await mount(bundle,mock);
 try {
  assert.equal(app.views.Header.backendOnline,true); assert.equal(app.views.HeroOverview.predictionCount,2);
  assert.equal(app.views.HeroOverview.dataSource,'API');
  const lastAcquisition=app.views.HeroOverview.lastValidatedAt;
  const pending=deferred(); mock.getCurrentPredictions=()=>pending.promise;
  await app.refresh();
  assert.equal(app.views.Header.isRefreshing,true);
  assert.equal(app.views.LivePredictions.loading,false); assert.equal(app.views.LivePredictions.predictions.length,2);
  await act(async()=>pending.reject(new Error('offline')));
  assert.equal(app.views.Header.isRefreshing,false);
  assert.equal(app.views.Header.backendOnline,false); assert.equal(app.views.HeroOverview.predictionCount,2); assert.equal(app.views.LivePredictions.predictions.length,2);
  assert.equal(app.views.HeroOverview.dataSource,'LKG');assert.equal(app.views.HeroOverview.lastValidatedAt,lastAcquisition);
 } finally {await app.close();}
});
test('summary waits for current before promotion and duplicate refresh cannot overlap SQL',async()=>{
 const mock=api(); const app=await mount(bundle,mock);
 try {
  const old=deferred(); mock.getSummary=async()=>summary(3); mock.getCurrentPredictions=()=>old.promise;
  await app.refresh(); assert.equal(app.views.HeroOverview.predictionCount,2);
  mock.getSummary=async()=>summary(4); mock.getCurrentPredictions=async()=>current(4);
  await app.refresh(); assert.equal(app.views.HeroOverview.predictionCount,2);
  await act(async()=>old.resolve(current(3)));
  assert.equal(app.views.HeroOverview.predictionCount,3); assert.equal(app.views.LivePredictions.predictions.length,3);
 } finally {await app.close();}
});

test('online-first startup without bundle promotes live data',async()=>{
 const app=await mount({},api());
 try {
  assert.equal(app.views.Header.backendOnline,true);
  assert.equal(app.views.HeroOverview.predictionCount,2);
  assert.equal(app.views.LivePredictions.predictions.length,2);
  assert.equal(app.views.LivePredictions.loading,false);
 } finally {await app.close();}
});

test('source freshness crosses LIVE and DELAYED boundaries while API remains reachable without polling', async context => {
 context.mock.timers.enable({apis:['Date','setTimeout'],now:Date.parse(stamp)+119000});
 let calls=0;
 const app=await mount({},api({getSummary:async()=>{calls++;return summary(2);}}));
 try {
  assert.equal(app.views.Header.dataStatus,'LIVE');
  assert.equal(app.views.HeroOverview.dataSource,'API');
  await act(async()=>context.mock.timers.tick(1001));
  assert.equal(app.views.Header.dataStatus,'DELAYED');
  await act(async()=>context.mock.timers.tick(16079999));
  assert.equal(app.views.Header.dataStatus,'DELAYED');
  await act(async()=>context.mock.timers.tick(1));
  assert.equal(app.views.Header.dataStatus,'STALE');
  assert.equal(app.views.Header.backendOnline,true);
  assert.equal(calls,1);
  // A suspended tab reclassifies immediately on focus, using no additional API call.
  context.mock.timers.setTime(Date.parse(stamp)+18000000);
  await act(async()=>window.dispatchEvent(new window.Event('focus')));
  assert.equal(app.views.Header.dataStatus,'STALE');assert.equal(calls,1);
 } finally {await app.close();context.mock.timers.reset();}
});

test('valid empty API response remains an empty population with independent connection status', async()=>{
 const app=await mount({},api({getSummary:async()=>summary(0),getCurrentPredictions:async()=>current(0)}));
 try {
  assert.equal(app.views.Header.backendOnline,true);
  assert.equal(app.views.HeroOverview.dataSource,'API');
  assert.equal(app.views.HeroOverview.predictionCount,0);
  assert.equal(app.views.LivePredictions.predictions.length,0);
 } finally {await app.close();}
});

test('future source timestamp cannot replace valid last-known-good data', async()=>{
 const future=new Date(Date.now()+60000).toISOString();
 for (const count of [0,2]) {
  const response=current(count);response.data.source_watermark=future;response.data.prediction_generated_at=future;
  const app=await mount(bundle,api({getSummary:async()=>({...summary(count),source_watermark:future,query_generated_at:future}),getCurrentPredictions:async()=>response}));
  try {
   assert.equal(app.views.Header.backendOnline,false);
   assert.equal(app.views.Header.dataStatus,'STALE');
   assert.equal(app.views.HeroOverview.predictionCount,1);
   assert.equal(app.views.HeroOverview.dataSource,'LKG');
  } finally {await app.close();}
 }
});

test('current-page failure marks API unreachable and a successful page read clears the connection error',async()=>{
 const mock=api();const app=await mount(bundle,mock);
 try {
  mock.getCurrentPredictions=async()=>{throw new Error('offline');};
  await app.searchCurrent('64');
  assert.equal(app.views.Header.backendOnline,false);
  // Service answers history/routes: live scoring is degraded, not the whole service unavailable.
  assert.equal(app.views.Header.unavailable,false);assert.equal(app.views.Header.degraded,true);
  assert.equal(app.views.HeroOverview.dataSource,'LKG');
  mock.getCurrentPredictions=async()=>current(2);
  await app.searchCurrent('64');
  assert.equal(app.views.Header.backendOnline,true);assert.equal(app.views.Header.unavailable,false);
  assert.equal(app.views.HeroOverview.dataSource,'API');
 } finally {await app.close();}
});

test('startup failure without bundle exposes retry and no fabricated totals',async()=>{
 const app=await mount({},api({getCurrentPredictions:async()=>{throw new Error('offline');}}));
 try {
  assert.equal(app.views.Header.backendOnline,false);
  assert.equal(app.views.Header.unavailable,false);assert.equal(app.views.Header.degraded,true);
  assert.equal(app.views.HeroOverview.predictionCount,null);
  assert.equal(app.views.LivePredictions.predictions.length,0);
  assert.ok(document.querySelector('[role="alert"] button'));
 } finally {await app.close();}
});

test('mismatched source watermarks cannot replace the last-known-good population',async()=>{
 const app=await mount(bundle,api({getCurrentPredictions:async()=>{
  const response=current(2);response.data.source_watermark='2026-10-28T06:00:00Z';return response;
 }}));
 try {
  assert.equal(app.views.Header.backendOnline,false);
  assert.equal(app.views.HeroOverview.predictionCount,1);
  assert.equal(app.views.LivePredictions.predictions.length,1);
 } finally {await app.close();}
});

test('fully unreachable service keeps the unavailable status and shows the snapshot as LKG',async()=>{
 const off=async()=>{throw new Error('offline');};
 const app=await mount(bundle,api({getSummary:off,getCurrentPredictions:off,getHistory:off,getRoutes:off}));
 try {
  assert.equal(app.views.Header.unavailable,true);assert.equal(app.views.Header.degraded,false);
  assert.equal(app.views.HeroOverview.dataSource,'LKG');
 } finally {await app.close();}
});

test('service reachability does not depend on the completion order of routes and history',async()=>{
 for (const order of ['routes-first','history-first']) {
  const routes=deferred(), history=deferred(), off=async()=>{throw new Error('offline');};
  const app=await mount(bundle,api({getCurrentPredictions:off,getSummary:off,getRoutes:()=>routes.promise,getHistory:()=>history.promise}));
  try {
   // Neither public source answered yet and live scoring failed: not reported as reachable.
   assert.equal(app.views.Header.unavailable,true);assert.equal(app.views.Header.degraded,false);
   const settle=[()=>routes.resolve([]),()=>history.reject(new Error('offline'))];
   if (order==='history-first') settle.reverse();
   for (const step of settle) await act(async()=>step());
   // routes answered, history failed (either order): partially reachable.
   assert.equal(app.views.Header.unavailable,false,order);assert.equal(app.views.Header.degraded,true,order);
  } finally {await app.close();}
 }
});

test('failed routes with a successful history is partial; both failing is unreachable; later reads reconnect',async()=>{
 const off=async()=>{throw new Error('offline');};
 const mock=api({getCurrentPredictions:off,getSummary:off,getRoutes:off});
 const app=await mount(bundle,mock);
 try {
  // routes down, history answers: partially reachable.
  assert.equal(app.views.Header.unavailable,false);assert.equal(app.views.Header.degraded,true);
  // history now fails too: nothing answers, so the service is unreachable.
  mock.getHistory=off; await app.refresh();
  assert.equal(app.views.Header.unavailable,true);assert.equal(app.views.Header.degraded,false);
  // reconnection: history answers again.
  mock.getHistory=async()=>({data:{predictions:[]},pagination:{total:0,page:1,page_size:20,total_pages:1}}); await app.refresh();
  assert.equal(app.views.Header.unavailable,false);assert.equal(app.views.Header.degraded,true);
  // flapping: fails then recovers once more, and finally live scoring recovers too.
  mock.getHistory=off; await app.refresh();
  assert.equal(app.views.Header.unavailable,true);
  mock.getHistory=async()=>({data:{predictions:[]},pagination:{total:0,page:1,page_size:20,total_pages:1}});
  mock.getSummary=async()=>summary(2); mock.getCurrentPredictions=async()=>current(2); await app.refresh();
  assert.equal(app.views.Header.unavailable,false);assert.equal(app.views.Header.degraded,false);assert.equal(app.views.HeroOverview.dataSource,'API');
 } finally {await app.close();}
});

test('degraded banner separates snapshot capture time from the source feed watermark',async()=>{
 const off=async()=>{throw new Error('offline');};
 const snapshot={...JSON.parse(JSON.stringify(bundle).replaceAll(stamp,'2026-10-30T07:47:16Z')),capturedAt:'2026-10-30T09:58:53Z'};
 const app=await mount(snapshot,api({getCurrentPredictions:off,getSummary:off}));
 try {
  // Older than the 24 h retained window and not from the backend: an explicit archive.
  const alert=document.querySelector('[role="alert"][data-archive="true"]');
  assert.ok(alert,'archive notice');
  assert.match(alert.textContent,/Dati recenti non disponibili/);
  assert.match(alert.textContent,/archivio del feed sorgente delle 30\/10\/2026, 08:47:16/);
  assert.match(alert.textContent,/non descrive la situazione attuale/);
  assert.doesNotMatch(alert.textContent,/ultimo snapshot validato/);
 } finally {await app.close();}
});

test('degraded banner within 24 h separates snapshot capture time from the source feed watermark',async()=>{
 const off=async()=>{throw new Error('offline');};
 const feed=new Date(Date.now()-3600000), captured=new Date(Date.now()-1800000);
 const snapshot={...JSON.parse(JSON.stringify(bundle).replaceAll(stamp,feed.toISOString())),capturedAt:captured.toISOString()};
 const app=await mount(snapshot,api({getCurrentPredictions:off,getSummary:off}));
 const local=d=>d.toLocaleString('it-IT',{timeZone:'Europe/Rome'});
 try {
  assert.equal(document.querySelector('[data-archive="true"]'),null);
  const text=[...document.querySelectorAll('[role="status"]')].map(x=>x.textContent).join(' ');
  assert.ok(text.includes(`Snapshot acquisito il ${local(captured)}`));
  assert.ok(text.includes(`feed sorgente delle ${local(feed)}`));
  assert.match(text,/non coincide con l'ora dei dati/);
 } finally {await app.close();}
});


test('cold scoring does not block LKG or independent Neon history and reachable API',async()=>{
 const pending=deferred();let historyCalls=0,currentCalls=0;
 const app=await mount(recentBundle(),api({getSummary:()=>pending.promise,getCurrentPredictions:async()=>{currentCalls++;return current(2);},
   getHistory:async()=>{historyCalls++;return {data:{predictions:[]},pagination:{total:0,page:1,page_size:20,total_pages:1}};}}));
 try {
  assert.equal(app.views.HeroOverview.predictionCount,1);assert.equal(app.views.HeroOverview.dataSource,'LKG');
  assert.equal(app.views.Header.apiReachable,true);assert.equal(app.views.Header.scoringState,'updating');
  assert.equal(historyCalls,1);assert.equal(currentCalls,0);
  await app.refresh();assert.equal(currentCalls,0);
  await act(async()=>pending.resolve(summary(2)));
  assert.equal(app.views.HeroOverview.dataSource,'API');assert.equal(currentCalls,1);
 }finally{await app.close();}
});
test('history page and aggregate run sequentially, never in parallel',async()=>{
 const page=deferred();const order=[];let active=0,maxActive=0;
 const app=await mount(bundle,api({
  getHistory:async()=>{order.push('page:start');active++;maxActive=Math.max(maxActive,active);const r=await page.promise;active--;order.push('page:end');return r;},
  getHistoryAggregate:async()=>{order.push('agg:start');active++;maxActive=Math.max(maxActive,active);active--;return null;}}));
 try{
  assert.deepEqual(order,['page:start']);
  await act(async()=>page.resolve({data:{predictions:[{...row}]},pagination:{total:1,page:1,page_size:20,total_pages:1}}));
  assert.deepEqual(order,['page:start','page:end','agg:start']);assert.equal(maxActive,1);
  assert.equal(app.views.HistorySection.error,false);assert.equal(app.views.HistorySection.records.length,1);
 }finally{await app.close();}
});
test('history page failure is explicit (never an empty archive) and recovers on the next read',async()=>{
 let calls=0;
 const ok={data:{predictions:[{...row}]},pagination:{total:1,page:1,page_size:20,total_pages:1}};
 // Live scoring fails too, so the one-shot re-read after the service answers does not apply.
 const app=await mount(bundle,api({getSummary:async()=>{throw new Error('offline');},getHistory:async()=>{if(++calls===1)throw new Error('503');return ok;}}));
 try{
  assert.equal(app.views.HistorySection.error,true);assert.equal(app.views.HistorySection.loading,false);
  assert.equal(app.views.HistorySection.pageInfo.total,0);
  await act(async()=>{app.views.HistorySection.onParametersChange({page:1,page_size:20,sort:'time_desc'});});
  assert.equal(app.views.HistorySection.error,false);assert.equal(app.views.HistorySection.records.length,1);assert.equal(calls,2);
 }finally{await app.close();}
});
test('history partial success: page rows stay visible when only the aggregate fails',async()=>{
 const ok={data:{predictions:[{...row}]},pagination:{total:1,page:1,page_size:20,total_pages:1}};
 const app=await mount(bundle,api({getHistory:async()=>ok,getHistoryAggregate:async()=>{throw new Error('503');}}));
 try{assert.equal(app.views.HistorySection.error,false);assert.equal(app.views.HistorySection.records.length,1);assert.equal(app.views.HistorySection.aggregate,null);assert.equal(app.views.HistorySection.loading,false);}
 finally{await app.close();}
});
test('retained backend responses stay STALE and initial aggregate uses one request',async()=>{
 let aggregateCalls=0;
 const app=await mount(bundle,api({getSummary:async()=>({...summary(2),snapshot_state:'retained'}),
  getCurrentPredictions:async()=>{const r=current(2);r.data.snapshot_state='retained';return r;},
  getCurrentAggregate:async()=>{aggregateCalls++;return null;}}));
 // One aggregate per load: the retained first answer, then its single live follow-up
 // (which here answers retained again, so there is no further read).
 try{await new Promise(r=>setTimeout(r,20));assert.equal(app.views.HeroOverview.dataSource,'LKG');assert.equal(app.views.Header.dataStatus,'STALE');assert.equal(aggregateCalls,2);}
 finally{await app.close();}
});


test('StrictMode restart shares scoring initialization and still promotes API snapshot',async()=>{
 let calls=0;const pending=deferred();
 const app=await mount(bundle,api({getSummary:()=>{calls++;return pending.promise;}}),{strict:true});
 try{assert.equal(calls,1);await act(async()=>pending.resolve(summary(2)));assert.equal(app.views.HeroOverview.dataSource,'API');}
 finally{await app.close();}
});
test('browser snapshot is available before APIs; expired snapshot falls back to bundled LKG',async()=>{
 const saved=JSON.parse(readFileSync('src/data/snapshot.json','utf8'));
 const now=new Date().toISOString(),feed=new Date(Date.now()-3600000).toISOString();
 saved.capturedAt=now;saved.summary.source_watermark=saved.current.source_watermark=feed;
 saved.summary.query_generated_at=saved.current.population_generated_at=now;
 saved.current.items.forEach(r=>{r.source_watermark=feed;r.prediction_generated_at=now;});
 const pending=deferred();
 const first=await mount(bundle,api({getSummary:()=>pending.promise}),{saved});
 try{assert.equal(first.views.HeroOverview.predictionCount,saved.summary.scored_count);assert.equal(first.views.HeroOverview.lastValidatedAt,now);assert.match(document.body.textContent,/Snapshot conservato nel browser/);}
 finally{await first.close();}
 saved.capturedAt=new Date(Date.now()-90000000).toISOString();
 const second=await mount(bundle,api({getSummary:()=>pending.promise}),{saved});
 // The expired browser copy falls back to the bundled snapshot, which is older than 24 h:
 // while the live read runs it is not shown, the page shows the loading state instead.
 try{assert.ok(document.querySelector('[data-fresh-loading="true"]'));assert.equal(second.views.HeroOverview,undefined);assert.doesNotMatch(document.body.textContent,/Snapshot LKG distribuito/);}
 finally{await second.close();}
});


test('filters queued during scoring wait execute once after the active read completes',async()=>{
 const pending=deferred(),queries=[];
 const app=await mount(recentBundle(),api({getSummary:()=>pending.promise,getCurrentPredictions:async(_n,_f,_p,params)=>{queries.push(params.query??'');return current(2);}}));
 try{
  await app.searchCurrent('first');await app.searchCurrent('latest');assert.equal(queries.length,0);
  await act(async()=>pending.resolve(summary(2)));
  assert.deepEqual(queries,['','latest']);assert.equal(app.views.Header.scoringState,'available');
 }finally{await app.close();}
});


test('snapshot change between summary and page uses page-bound summary without a retry',async()=>{
 let summaries=0,pages=0;const next='2026-10-29T07:00:00Z';
 const app=await mount(bundle,api({getSummary:async()=>{summaries++;return summary(2);},getCurrentPredictions:async()=>{
   pages++;const r=current(3);r.data.source_watermark=next;r.data.prediction_generated_at=next;
   r.summary={...summary(3),source_watermark:next,query_generated_at:next};return r;
 }}));
 try{assert.equal(app.views.HeroOverview.predictionCount,3);assert.equal(app.views.HeroOverview.sourceWatermark,next);assert.equal(app.views.HeroOverview.dataSource,'API');assert.equal(summaries,1);assert.equal(pages,1);}
 finally{await app.close();}
});

test('info banner is dismissible, stays closed across sections, reappears on reload, and does not hide new errors',async()=>{
 const mock=api(); const app=await mount(bundle,mock);
 try {
  const banner=()=>document.querySelector('[role="status"]');
  const close=()=>document.querySelector('button[aria-label^="Chiudi banner"],button[aria-label^="Close information"]');
  assert.match(banner().textContent,/Dati API validati/);
  assert.equal(close().getAttribute('aria-label'),'Chiudi banner informativo');
  await act(async()=>{app.views.Header.setLanguage('en');});
  assert.equal(close().getAttribute('aria-label'),'Close information banner');
  await act(async()=>{close().click();});
  assert.equal(close(),null);assert.doesNotMatch(document.body.textContent,/Validated API data/);
  await act(async()=>{app.views.Header.onNavigate('map');});
  assert.equal(close(),null);
  assert.equal(app.views.Header.backendOnline,true);
  mock.getCurrentPredictions=async()=>{throw new Error('offline');};
  await app.refresh();
  // A new error is never hidden: either the banner returns, or (archive data) the archive notice says it.
  assert.match(document.body.textContent,/Update failed|Aggiornamento non riuscito|Recent data are not available|Dati recenti non disponibili/);
  assert.ok(close() || document.querySelector('[role="alert"][data-archive="true"]'));
 } finally {await app.close();}
 const reloaded=await mount(bundle,api());
 try { assert.ok(document.querySelector('button[aria-label^="Chiudi banner"]')); } finally {await reloaded.close();}
});

test('snapshot warning banner is dismissible, persists across sections, returns on reload, keeps navbar indicators, reappears on changed state',async()=>{
 const saved=JSON.parse(readFileSync('src/data/snapshot.json','utf8'));
 const now=new Date().toISOString(),feed=new Date(Date.now()-3600000).toISOString();
 saved.capturedAt=now;saved.summary.source_watermark=saved.current.source_watermark=feed;
 saved.summary.query_generated_at=saved.current.population_generated_at=now;
 saved.current.items.forEach(r=>{r.source_watermark=feed;r.prediction_generated_at=now;});
 const mock=api({getCurrentPredictions:async()=>{throw new Error('offline');}});
 const app=await mount(bundle,mock,{saved});
 const close=()=>document.querySelector('button[aria-label="Chiudi avviso snapshot"],button[aria-label="Close snapshot notice"]');
 const shown=()=>/ultimo snapshot validato|last validated snapshot|archivio|an archive/.test(document.body.textContent);
 try {
  assert.ok(shown());assert.equal(close().getAttribute('aria-label'),'Chiudi avviso snapshot');
  await act(async()=>{app.views.Header.setLanguage('en');});
  assert.equal(close().getAttribute('aria-label'),'Close snapshot notice');
  await act(async()=>{close().click();});
  assert.equal(close(),null);assert.equal(shown(),false);
  await act(async()=>{app.views.Header.onNavigate('map');});
  assert.equal(shown(),false);
  assert.ok(app.views.Header.dataStatus);assert.notEqual(app.views.Header.apiReachable,undefined);
  const okCurrent=mock.getCurrentPredictions;
  // A new validated population inside the 24 h window (older data get the permanent archive notice).
  const recentLive=JSON.parse(JSON.stringify(current(2)).replaceAll(stamp,feed));
  mock.getSummary=async()=>JSON.parse(JSON.stringify(summary(2)).replaceAll(stamp,feed));
  mock.getCurrentPredictions=async()=>JSON.parse(JSON.stringify(recentLive));
  await new Promise(r=>setTimeout(r,20));
  await app.refresh();
  mock.getCurrentPredictions=okCurrent;
  await new Promise(r=>setTimeout(r,20));
  await app.refresh();
  // new validated snapshot = changed operational state: the notice must be visible again
  assert.ok(shown());assert.ok(close());
 } finally {await app.close();}
 const reloaded=await mount(bundle,api({getCurrentPredictions:async()=>{throw new Error('offline');}}),{saved});
 try { assert.ok(close()); assert.ok(shown()); } finally {await reloaded.close();}
});

test('live read records a sanitized failure class, clears it on success, and is cancelled on unmount',async()=>{
 const timeout=Object.assign(new Error('unavailable'),{failure:'timeout'});
 const signals=[];
 const mock=api({getSummary:async(_progress,options)=>{signals.push(options?.signal);throw timeout;}});
 const app=await mount(bundle,mock);
 let closed=false;
 try {
  const main=()=>document.querySelector('main');
  assert.equal(main().getAttribute('data-last-failure'),'timeout');
  assert.ok(signals[0] instanceof window.AbortSignal || typeof signals[0]?.aborted==='boolean');
  mock.getSummary=async()=>{throw Object.assign(new Error('x'),{failure:'<script>PRIVATE'});};
  await app.refresh();
  assert.equal(main().getAttribute('data-last-failure'),'invalid_response','unknown labels collapse');
  mock.getSummary=async()=>summary(2);
  mock.getCurrentPredictions=async()=>{throw new Error('Inconsistent current population');};
  await app.refresh();
  assert.equal(main().getAttribute('data-last-failure'),'inconsistent');
  mock.getCurrentPredictions=async()=>current(2);
  await app.refresh();
  assert.equal(main().hasAttribute('data-last-failure'),false);
  let liveSignal;const pending=deferred();
  mock.getSummary=(_progress,options)=>{liveSignal=options.signal;return pending.promise;};
  await app.refresh();
  assert.equal(liveSignal.aborted,false);
  await app.close();closed=true;
  assert.equal(liveSignal.aborted,true,'unmount cancels the live read and its retry wait');
 } finally {if(!closed)await app.close();}
});

test('language change and section navigation neither cancel nor duplicate the live read',async()=>{
 let liveSignal;const pending=deferred();let summaryCalls=0,currentCalls=0;
 const mock=api({getSummary:(_progress,options)=>{summaryCalls++;liveSignal=options?.signal;return pending.promise;},
   getCurrentPredictions:async(...args)=>{currentCalls++;return current(2);}});
 const app=await mount(bundle,mock);
 try {
  assert.equal(summaryCalls,1);
  await act(async()=>{app.views.Header.setLanguage('en');});
  await act(async()=>{app.views.Header.onNavigate('history');});
  assert.equal(liveSignal.aborted,false,'language change keeps the read');
  assert.equal(summaryCalls,1,'no second summary while the first is in flight');
  await act(async()=>pending.resolve(summary(2)));
  assert.equal(currentCalls,1);assert.equal(app.views.Header.backendOnline,true);
 } finally {await app.close();}
});

test('after a cache-only summary recovery, current and aggregate reads stay cache-only; organic loads do not',async()=>{
 const seen=[];
 const recoveredSummary=summary(2);
 const mock=api({getSummary:async()=>recoveredSummary,isCacheOnly:v=>v===recoveredSummary,
   getCurrentPredictions:async(_l,_f,_p,_params,options)=>{seen.push(['current',options?.cacheOnly]);return current(2);},
   getCurrentAggregate:async(_params,options)=>{seen.push(['aggregate',options?.cacheOnly]);return null;}});
 const app=await mount(bundle,mock);
 try {
  assert.deepEqual(seen,[['current',true],['aggregate',true]]);
  seen.length=0;
  mock.getSummary=async()=>summary(2);
  await app.refresh();
  assert.deepEqual(seen,[['current',false],['aggregate',false]]);
 } finally {await app.close();}
});

test('retained-only backend (summary, default first page, unfiltered aggregate) renders without fabricated filtered data',async()=>{
 // M3-3 part B: after a restart with the Warehouse unavailable the backend can serve only
 // the persisted retained summary, the default first page and the unfiltered network
 // aggregate of the same build. Filtered reads stay 503 and must not be invented.
 const calls=[];
 const retainedAggregate={snapshot_state:'retained',coverage:'current_scoring_population',total:2,major_count:1,
  observed_delay_count:2,average_probability:.4,max_observed_delay_seconds:120,probability_bins:[],hourly:[],
  source_watermark:stamp,query_generated_at:stamp};
 const unavailable=()=>Object.assign(new Error('503'),{kind:'unavailable',transient:true});
 const mock=api({getSummary:async()=>({...summary(2),snapshot_state:'retained'}),
  getCurrentPredictions:async(_l,_f,_p,params)=>{calls.push(['current',params??{}]);
   if(params&&Object.keys(params).some(k=>!['page','page_size','sort'].includes(k)&&params[k]))throw unavailable();
   const r=current(2);r.data.snapshot_state='retained';return r;},
  getCurrentAggregate:async params=>{calls.push(['aggregate',params??{}]);
   if(params&&Object.values(params).some(Boolean))throw unavailable();return retainedAggregate;}});
 const app=await mount(bundle,mock);
 try{
  assert.equal(app.views.HeroOverview.dataSource,'LKG');assert.equal(app.views.Header.dataStatus,'STALE');
  assert.equal(app.views.TechnologySection.aggregate,retainedAggregate);
  assert.equal(app.views.CentralMobilityMap.totalObservations,2);
  const filteredCall=([,params])=>Object.entries(params).some(([k,v])=>!['page','page_size','sort'].includes(k)&&v&&v!=='all');
  assert.equal(calls.filter(filteredCall).length,0,'startup reads only what a retained snapshot can serve');
  await act(async()=>{app.views.CentralMobilityMap.onSelectLine('557');});
  assert.ok(calls.some(filteredCall),'the line view asks for its filtered population');
  assert.equal(app.views.LineDetailView.aggregate,null,'no filtered aggregate is fabricated');
  assert.equal(app.views.TechnologySection.aggregate,retainedAggregate);
 } finally {await app.close();}
});

test('first read prefers the retained snapshot, then one live follow-up replaces it without reload',async()=>{
 const summaryOptions=[],currentOptions=[],aggregateOptions=[];
 const app=await mount(bundle,api({
  getSummary:async(_p,options={})=>{summaryOptions.push(options);return options.prefer?{...summary(2),snapshot_state:'retained'}:summary(2);},
  getCurrentPredictions:async(_l,_f,_p,_params,options={})=>{currentOptions.push(options);const r=current(2);if(options.prefer)r.data.snapshot_state='retained';return r;},
  getCurrentAggregate:async(_params,options={})=>{aggregateOptions.push(options);return null;}}));
 try{
  await new Promise(r=>setTimeout(r,20));
  assert.equal(summaryOptions.length,2,'retained first answer plus exactly one live follow-up');
  assert.equal(summaryOptions[0].prefer,true);assert.ok(!summaryOptions[1].prefer);
  assert.equal(currentOptions[0].prefer,true);assert.ok(!currentOptions[1].prefer);
  assert.equal(aggregateOptions[0].prefer,true);assert.ok(!aggregateOptions[1].prefer);
  assert.equal(app.views.HeroOverview.dataSource,'API');
 }finally{await app.close();}
});
test('a live first answer needs no follow-up read',async()=>{
 let calls=0;
 const app=await mount(bundle,api({getSummary:async()=>{calls++;return summary(2);}}));
 try{await new Promise(r=>setTimeout(r,20));assert.equal(calls,1);assert.equal(app.views.HeroOverview.dataSource,'API');}
 finally{await app.close();}
});
test('a failed live follow-up keeps the retained data visible and declared as retained',async()=>{
 let calls=0;
 const app=await mount(bundle,api({
  getSummary:async(_p,options={})=>{calls++;if(options.prefer)return {...summary(2),snapshot_state:'retained'};throw new Error('503');},
  getCurrentPredictions:async()=>{const r=current(2);r.data.snapshot_state='retained';return r;}}));
 try{
  await new Promise(r=>setTimeout(r,20));
  assert.equal(calls,2);assert.equal(app.views.HeroOverview.dataSource,'LKG');assert.equal(app.views.Header.dataStatus,'STALE');
  assert.equal(document.querySelector('[data-archive="true"]'),null,'backend-retained data are not an archive');
  assert.match(document.body.textContent,/Snapshot conservato dal backend/);
 }finally{await app.close();}
});

// Issue #106: a first visit must never show data older than 24 h as if they were current,
// while the service starts (container wake-up) or builds after an expired retained snapshot.
const octoberBundle={...JSON.parse(JSON.stringify(bundle).replaceAll(stamp,'2026-10-30T07:47:16Z')),capturedAt:'2026-10-30T09:58:53Z'};
const freshLoading=()=>document.querySelector('[role="status"][data-fresh-loading="true"]');

test('service starting: compact updating message, no progress bar or seconds counter, IT and EN; history stays visible',async()=>withRetryScale(async()=>{
 const pending=deferred();
 const app=await mount(octoberBundle,api({getSummary:()=>pending.promise,getRoutes:()=>new Promise(()=>{}),getHistory:()=>new Promise(()=>{})}));
 try {
  const panel=freshLoading();
  assert.ok(panel,'updating state');assert.equal(panel.getAttribute('role'),'status');assert.equal(panel.getAttribute('aria-live'),'polite');
  assert.match(panel.textContent,/Aggiornamento dei dati in corso\. L'avvio del servizio può richiedere alcuni minuti; la pagina si aggiorna da sola\./);
  // No simulated progress: no progress bar, no elapsed counter anywhere.
  assert.equal(document.querySelector('[role="progressbar"]'),null);
  assert.doesNotMatch(document.body.textContent,/\d+ ?s (trascorsi|elapsed)|\(\d+s\)/);
  // The spinning icon honours prefers-reduced-motion.
  assert.match(panel.querySelector('svg').getAttribute('class'),/motion-safe:animate-spin/);
  // No October numbers and no archive notice while updating; other sections stay mounted.
  assert.equal(app.views.HeroOverview,undefined);assert.equal(app.views.LivePredictions,undefined);
  assert.ok(app.views.HistorySection);assert.ok(app.views.TechnologySection);
  assert.equal(document.querySelector('[data-archive="true"]'),null);
  assert.doesNotMatch(document.body.textContent,/Snapshot LKG distribuito|30\/10\/2026/);
  await act(async()=>{app.views.Header.setLanguage('en');});
  assert.match(freshLoading().textContent,/Updating the data\. Starting the service can take a few minutes; the page updates by itself\./);
 } finally {await app.close();}
}, 1));
test('after the visible limit of 40 s the page is usable: archive data with an explicit label, recovery continues, then live data replace it',async()=>withRetryScale(async()=>{
 const { VISIBLE_WAIT_MS } = await import('../src/api/liveRetry.js');
 assert.equal(VISIBLE_WAIT_MS,40000);
 const pending=deferred();
 const app=await mount(octoberBundle,api({getSummary:()=>pending.promise}));
 try {
  assert.ok(freshLoading());
  await settle(60); // 40 s scaled ×0.001
  assert.equal(freshLoading(),null);
  const notice=document.querySelector('[data-archive="true"]');
  assert.ok(notice);assert.equal(notice.getAttribute('role'),'alert');
  assert.match(notice.textContent,/Dati recenti non ancora disponibili\. Quello che vedi è un archivio del feed sorgente delle .*non descrive la situazione attuale\. Il servizio si sta avviando: la pagina riprova in automatico/);
  assert.ok(notice.querySelector('[data-recovering="true"]'));
  assert.ok(app.views.HeroOverview);assert.equal(app.views.HeroOverview.dataSource,'LKG');
  await act(async()=>{app.views.Header.setLanguage('en');});
  assert.match(document.querySelector('[data-archive="true"]').textContent,/Recent data are not available yet\. What you see is an archive .*The service is starting: the page retries automatically/);
  await act(async()=>pending.resolve(summary(2)));await settle(20);
  assert.equal(document.querySelector('[data-archive="true"]'),null);
  assert.equal(app.views.HeroOverview.dataSource,'API');assert.equal(app.views.HeroOverview.predictionCount,2);
 } finally {await app.close();}
}));

test('service active with expired retained snapshot: loading state until the build answers, then live data',async()=>{
 const pending=deferred();
 const app=await mount(octoberBundle,api({getSummary:()=>pending.promise}));
 try {
  // Routes and history answer (service reachable), the summary waits for the build.
  assert.equal(app.views.Header.apiReachable,true);
  assert.ok(freshLoading());assert.equal(app.views.HeroOverview,undefined);
  await act(async()=>pending.resolve(summary(2)));
  assert.equal(freshLoading(),null);
  assert.equal(app.views.HeroOverview.dataSource,'API');assert.equal(app.views.HeroOverview.predictionCount,2);
  assert.equal(document.querySelector('[data-archive="true"]'),null);
 } finally {await app.close();}
});

test('a retained backend answer ends the loading state and is not shown as an archive',async()=>{
 const pending=deferred();
 const app=await mount(octoberBundle,api({getSummary:()=>pending.promise,
   getCurrentPredictions:async()=>{const value=current(2);value.data.snapshot_state='retained';return value;}}));
 try {
  assert.ok(freshLoading());
  await act(async()=>pending.resolve({...summary(2),snapshot_state:'retained'}));
  await act(async()=>{await new Promise(r=>setTimeout(r,10));});
  assert.equal(freshLoading(),null);
  assert.equal(app.views.HeroOverview.dataSource,'LKG');
  assert.equal(document.querySelector('[data-archive="true"]'),null);
 } finally {await app.close();}
});

test('archive with its notice appears only when the live read really fails, also when the service is unreachable',async()=>{
 for (const reachable of [true,false]) {
  const pending=deferred(), off=async()=>{throw new Error('offline');};
  const mock=api(reachable?{getSummary:()=>pending.promise}:{getSummary:()=>pending.promise,getRoutes:off,getHistory:off});
  const app=await mount(octoberBundle,mock);
  try {
   assert.ok(freshLoading(),String(reachable));
   await act(async()=>pending.reject(new Error('offline')));
   assert.equal(freshLoading(),null,String(reachable));
   const alert=document.querySelector('[role="alert"][data-archive="true"]');
   assert.ok(alert,`archive notice (reachable=${reachable})`);
   assert.match(alert.textContent,/Dati recenti non disponibili/);
   assert.equal(app.views.HeroOverview.dataSource,'LKG');
   // Refresh after the failure: loading state again, never the archive numbers as current.
   const again=deferred(); mock.getSummary=()=>again.promise;
   await act(async()=>{app.views.Header.onRefresh();});
   assert.ok(freshLoading(),`loading on refresh (reachable=${reachable})`);
  } finally {await app.close();}
 }
});

test('a snapshot within 24 h is shown at once, without the loading state',async()=>{
 const feed=new Date(Date.now()-3600000), captured=new Date(Date.now()-1800000);
 const recent={...JSON.parse(JSON.stringify(bundle).replaceAll(stamp,feed.toISOString())),capturedAt:captured.toISOString()};
 const pending=deferred();
 const app=await mount(recent,api({getSummary:()=>pending.promise}));
 try {
  assert.equal(freshLoading(),null);
  assert.equal(app.views.HeroOverview.predictionCount,1);assert.equal(app.views.HeroOverview.dataSource,'LKG');
 } finally {await app.close();}
});

test('the archive notice is permanent while data older than 24 h are on screen',async()=>{
 const off=async()=>{throw new Error('offline');};
 const app=await mount(octoberBundle,api({getSummary:off,getCurrentPredictions:off}));
 try {
  const notice=()=>document.querySelector('[role="alert"][data-archive="true"]');
  assert.ok(notice());
  // No close control, in either language, and it survives navigation.
  assert.equal(notice().querySelector('button'),null);
  await act(async()=>{app.views.Header.setLanguage('en');});
  assert.ok(notice());assert.equal(notice().querySelector('button'),null);
  assert.match(notice().textContent,/Recent data are not available right now/);
  await act(async()=>{app.views.Header.onNavigate('map');});
  assert.ok(notice());
 } finally {await app.close();}
});

// Issue #106, cold start on 29/12: catalog and history time out (15 s) while the container
// starts and were never read again; the header said "service unavailable" during the wait.
test('catalog and history that failed during start-up are read again once when the live read succeeds',async()=>{
 const summaryGate=deferred(); let routeCalls=0, historyCalls=0;
 const ok={data:{predictions:[{...row}]},pagination:{total:1,page:1,page_size:20,total_pages:1}};
 const app=await mount(bundle,api({
   getSummary:async()=>{await summaryGate.promise;return summary(2);},
   getRoutes:async()=>{if(++routeCalls===1)throw new Error('timeout');return [{route_id:'64'}];},
   getHistory:async()=>{if(++historyCalls===1)throw new Error('timeout');return ok;},
 }));
 try{
   assert.equal(routeCalls,1);assert.equal(historyCalls,1);
   assert.equal(app.views.HistorySection.error,true);
   // Live read still waiting: short timeouts do not mark the service as down.
   assert.equal(app.views.Header.apiReachable,null);
   await act(async()=>{summaryGate.resolve();});
   await act(async()=>{});
   assert.equal(app.views.Header.backendOnline,true);
   assert.equal(routeCalls,2);assert.equal(historyCalls,2);
   assert.equal(app.views.HistorySection.error,false);assert.equal(app.views.HistorySection.records.length,1);
   assert.equal(app.views.Header.apiReachable,true);
   // No polling: nothing else is read afterwards.
   await act(async()=>{await new Promise(r=>setTimeout(r,50));});
   assert.equal(routeCalls,2);assert.equal(historyCalls,2);
 }finally{await app.close();}
});
test('without a successful live read nothing is read again, and a finished failed read marks the service unavailable',async()=>{
 let routeCalls=0, historyCalls=0;
 const app=await mount(bundle,api({
   getSummary:async()=>{throw new Error('offline');},
   getRoutes:async()=>{routeCalls++;throw new Error('timeout');},
   getHistory:async()=>{historyCalls++;throw new Error('timeout');},
 }));
 try{
   await act(async()=>{await new Promise(r=>setTimeout(r,50));});
   assert.equal(routeCalls,1);assert.equal(historyCalls,1);
   assert.equal(app.views.Header.backendOnline,false);
   assert.equal(app.views.Header.apiReachable,false);
 }finally{await app.close();}
});

// Issue #106: bounded automatic re-reads of the live read after a transient failure.
const transient = failure => Object.assign(new Error(failure), { failure });
const settle = ms => act(async()=>{await new Promise(r=>setTimeout(r,ms));});
async function withRetryScale(run, scale=0.001){ globalThis.__rmiRetryScale=scale; try { await run(); } finally { delete globalThis.__rmiRetryScale; } }
const archiveNotice = () => document.querySelector('[role="alert"][data-archive="true"]');

// Calls in a cycle where every read fails at once: the first read plus every re-read that
// starts before the wall-clock budget.
async function expectedCycleCalls(){
 const { AUTO_RETRY_DELAYS_MS, AUTO_RETRY_BUDGET_MS } = await import('../src/api/liveRetry.js');
 let t=0,n=1; for(const d of AUTO_RETRY_DELAYS_MS){ if(t+d>=AUTO_RETRY_BUDGET_MS)break; t+=d;n++; } return n;
}
const appIdle = () => Object.assign(transient('unavailable'),{retryAfterMs:null,appUnavailable:true});
test('retry policy: visible limit 40 s, wall-clock budget, never more than 30 s apart, at most one prefer re-read',async()=>{
 const { autoRetryPlan, rereadMode, AUTO_RETRY_DELAYS_MS, AUTO_RETRY_BUDGET_MS, VISIBLE_WAIT_MS, IDLE_PREFER_DELAY_MS, mayHaveReachedBackend, backendIdle, isTransient } = await import('../src/api/liveRetry.js');
 assert.equal(VISIBLE_WAIT_MS,40000);assert.equal(AUTO_RETRY_BUDGET_MS,240000);
 assert.ok(AUTO_RETRY_DELAYS_MS.length>0 && AUTO_RETRY_DELAYS_MS.every(d=>d>0 && d<=30000));
 assert.ok(AUTO_RETRY_DELAYS_MS.reduce((a,b)=>a+b,0)>=AUTO_RETRY_BUDGET_MS,'the budget, not the list, ends the cycle');
 for (const failure of ['network','timeout','gateway','unavailable','dependency_timeout']) {
   assert.equal(isTransient(failure),true);
   assert.equal(autoRetryPlan(failure,AUTO_RETRY_DELAYS_MS.length),null);
   assert.equal(autoRetryPlan(failure,0).delay,AUTO_RETRY_DELAYS_MS[0]);
   // Request time counts: no re-read may start at or after the budget.
   assert.equal(autoRetryPlan(failure,0,{elapsedMs:AUTO_RETRY_BUDGET_MS-AUTO_RETRY_DELAYS_MS[0]}),null);
   assert.ok(autoRetryPlan(failure,0,{elapsedMs:AUTO_RETRY_BUDGET_MS-AUTO_RETRY_DELAYS_MS[0]-1}));
   // Warehouse: without the idle proof every re-read is cache-only, network errors included.
   assert.equal(autoRetryPlan(failure,0).cacheOnly,true);
 }
 for (const failure of ['aborted','rate_limited','http_error','invalid_response','query','inconsistent'])
   assert.equal(autoRetryPlan(failure,0),null);
 assert.equal(autoRetryPlan('network',-1),null);
 assert.equal(mayHaveReachedBackend('network'),false);assert.equal(mayHaveReachedBackend('unavailable'),true);
 // Idle proof: only the application's own 503 (exact detail) without Retry-After.
 assert.equal(backendIdle(appIdle()),true);
 assert.equal(backendIdle(Object.assign(transient('unavailable'),{retryAfterMs:null})),false,'proxy or unknown 503 body');
 assert.equal(backendIdle(Object.assign(transient('unavailable'),{retryAfterMs:20000,appUnavailable:true})),false,'cooldown or build running');
 assert.equal(backendIdle(Object.assign(transient('dependency_timeout'),{retryAfterMs:null,appUnavailable:true})),false);
 assert.equal(rereadMode('unavailable',{idle:true}),'idle-prefer');
 assert.equal(rereadMode('unavailable',{idle:true,idlePreferUsed:true}),'cache-only');
 assert.equal(rereadMode('network',{}),'cache-only');
 const idlePlan=autoRetryPlan('unavailable',3,{idle:true});
 assert.equal(idlePlan.cacheOnly,false);assert.equal(idlePlan.delay,IDLE_PREFER_DELAY_MS);
});
test('a network error on the first read is retried automatically and the page recovers without reload',async()=>withRetryScale(async()=>{
 const calls=[];
 const app=await mount(octoberBundle,api({getSummary:async(_p,options)=>{calls.push(options);if(calls.length===1)throw transient('network');return summary(2);}}));
 try{
   assert.equal(calls.length,1);assert.ok(freshLoading());assert.equal(archiveNotice(),null);
   await settle(400);
   assert.equal(calls.length,2);
   // A network error earns no prefer re-read: cache-only, which cannot start a build.
   assert.equal(calls[1].cacheOnly,true);assert.notEqual(calls[1].prefer,true);
   assert.equal(app.views.Header.backendOnline,true);assert.equal(freshLoading(),null);
   assert.equal(app.views.HeroOverview.predictionCount,2);
 }finally{await app.close();}
}, 0.01));
test('after a failure that may have reached the backend, re-reads are cache-only and start no build',async()=>withRetryScale(async()=>{
 const calls=[];
 const app=await mount(octoberBundle,api({getSummary:async(_p,options)=>{calls.push(options);
   if(calls.length===1)throw Object.assign(transient('unavailable'),{retryAfterMs:20000}); // 503 in cooldown or while building
   if(calls.length===2)throw transient('network');          // later network error: still cache-only
   if(options.cacheOnly!==true)throw new Error('a re-read could start a build');
   return Object.assign(summary(2),{});}}));
 try{
   await settle(120);
   assert.ok(calls.length>=3);
   assert.ok(calls.slice(1).every(o=>o.cacheOnly===true && o.prefer!==true));
 }finally{await app.close();}
}));
test('a cache-only recovery that cannot succeed yet keeps the loading state and recovers once the build is ready',async()=>withRetryScale(async()=>{
 let n=0;
 const app=await mount(octoberBundle,api({getSummary:async()=>{n++;if(n<=3)throw transient('unavailable');return summary(2);}}));
 try{ assert.ok(freshLoading()); await settle(150); assert.equal(n,4); assert.equal(app.views.Header.backendOnline,true); assert.equal(archiveNotice(),null); }
 finally{await app.close();}
}));
test('attempts are finite: when they end, the archive notice is explicit, nothing keeps loading and nothing else is read',async()=>withRetryScale(async()=>{
 let n=0;
 const { AUTO_RETRY_DELAYS_MS } = await import('../src/api/liveRetry.js');
 const off=async()=>{throw transient('network');};
 const app=await mount(octoberBundle,api({getSummary:async()=>{n++;throw transient('network');},getRoutes:off,getHistory:off}));
 try{
   await settle(600);
   assert.equal(n,await expectedCycleCalls());
   assert.equal(freshLoading(),null);assert.ok(archiveNotice());
   assert.equal(app.views.Header.backendOnline,false);assert.equal(app.views.Header.apiReachable,false);
   await settle(300); assert.equal(n,await expectedCycleCalls());
 }finally{await app.close();}
}));
test('after the attempts end, the network coming back or the tab returning triggers exactly one more read',async()=>withRetryScale(async()=>{
 let n=0, healthy=false;
 const { AUTO_RETRY_DELAYS_MS } = await import('../src/api/liveRetry.js');
 const app=await mount(octoberBundle,api({getSummary:async()=>{n++;if(!healthy)throw transient('network');return summary(2);}}));
 try{
   await settle(600); const exhausted=await expectedCycleCalls(); assert.equal(n,exhausted);
   healthy=true;
   await act(async()=>{window.dispatchEvent(new window.Event('online'));});
   await act(async()=>{window.dispatchEvent(new window.Event('online'));});
   await settle(50);
   assert.equal(n,exhausted+1);assert.equal(app.views.Header.backendOnline,true);assert.equal(archiveNotice(),null);
 }finally{await app.close();}
}));
test('non-transient failures are not retried automatically',async()=>withRetryScale(async()=>{
 let n=0;
 const app=await mount(octoberBundle,api({getSummary:async()=>{n++;throw transient('http_error');}}));
 try{ await settle(200); assert.equal(n,1); assert.ok(archiveNotice()); }
 finally{await app.close();}
}));
test('a manual refresh replaces the scheduled re-read, and unmount cancels it',async()=>{
 globalThis.__rmiRetryScale=0.02; // first delay 200 ms
 let n=0;
 const app=await mount(octoberBundle,api({getSummary:async()=>{n++;throw transient('http_error_never');}}));
 await app.close(); delete globalThis.__rmiRetryScale;
 globalThis.__rmiRetryScale=0.02;
 let m=0;
 const live=await mount(octoberBundle,api({getSummary:async()=>{m++;throw transient('network');}}));
 try{
   assert.equal(m,1);
   await live.refresh(); assert.equal(m,2);
   await settle(300); assert.equal(m,2);
 }finally{await live.close();delete globalThis.__rmiRetryScale;}
 let k=0;
 globalThis.__rmiRetryScale=0.02;
 const other=await mount(octoberBundle,api({getSummary:async()=>{k++;throw transient('network');}}));
 await other.close();
 await new Promise(r=>setTimeout(r,300)); delete globalThis.__rmiRetryScale;
 assert.equal(k,1); assert.equal(n,1);
});
test('whole page: backend unreachable for a while, then available; every section fills in without reload',async()=>withRetryScale(async()=>{
 let up=false; const counts={summary:0,routes:0,history:0,historyAgg:0,current:0,aggregate:0};
 const down=()=>{if(!up)throw transient('network');};
 const ok={data:{predictions:[{...row}]},pagination:{total:1,page:1,page_size:20,total_pages:1}};
 const agg={coverage:'current_scoring_population'};
 const app=await mount(octoberBundle,api({
   getSummary:async()=>{counts.summary++;down();return summary(2);},
   getCurrentPredictions:async()=>{counts.current++;down();return current(2);},
   getCurrentAggregate:async()=>{counts.aggregate++;down();return null;},
   getRoutes:async()=>{counts.routes++;down();return [{route_id:'64'}];},
   getHistory:async()=>{counts.history++;down();return ok;},
   getHistoryAggregate:async()=>{counts.historyAgg++;down();return null;},
 }));
 try{
   // Start-up: loading state, no false "service unavailable", no archive.
   assert.ok(freshLoading());assert.equal(archiveNotice(),null);assert.equal(app.views.Header.apiReachable,null);
   await settle(20); assert.equal(app.views.Header.apiReachable,null);
   up=true;
   await settle(120);
   assert.equal(freshLoading(),null);assert.equal(archiveNotice(),null);
   assert.equal(app.views.Header.backendOnline,true);assert.equal(app.views.Header.apiReachable,true);
   assert.equal(app.views.HeroOverview.predictionCount,2);assert.equal(app.views.LivePredictions.predictions.length,2);
   assert.equal(app.views.HistorySection.error,false);assert.equal(app.views.HistorySection.records.length,1);
   assert.equal(counts.routes,2);assert.equal(counts.history,2);
   const after={...counts}; await settle(200); assert.deepEqual(counts,after);
 }finally{await app.close();}
}));

test('start-up longer than the browser timeout: a 503 without Retry-After proves nobody is building, so one prefer read starts the build',async()=>withRetryScale(async()=>{
 // The first prefer read times out without reaching the app (container still starting);
 // its client-side cache-only re-read then gets a 503 without Retry-After: alive, idle, no data.
 const calls=[];
 const idle=appIdle;
 const app=await mount(octoberBundle,api({getSummary:async(_p,options)=>{calls.push(options);
   if(calls.length===1)throw idle();
   if(options.cacheOnly===true)throw idle();
   return summary(2);}}));
 try{
   await settle(200);
   assert.equal(app.views.Header.backendOnline,true);assert.equal(freshLoading(),null);assert.equal(archiveNotice(),null);
   assert.equal(calls.length,2);assert.equal(calls[1].prefer,true);assert.notEqual(calls[1].cacheOnly,true);
 }finally{await app.close();}
}));
test('the idle signal allows only one prefer read per cycle: no repeated builds',async()=>withRetryScale(async()=>{
 const calls=[];
 const { AUTO_RETRY_DELAYS_MS } = await import('../src/api/liveRetry.js');
 const app=await mount(octoberBundle,api({getSummary:async(_p,options)=>{calls.push(options);throw appIdle();},
   getRoutes:async()=>{throw transient('network');},getHistory:async()=>{throw transient('network');}}));
 try{
   await settle(600);
   assert.equal(calls.length,await expectedCycleCalls());
   const prefers=calls.slice(1).filter(o=>o.cacheOnly!==true);
   assert.equal(prefers.length,1);assert.ok(archiveNotice());
   await act(async()=>{document.dispatchEvent(new window.Event('visibilitychange'));});await settle(50);
   assert.equal(calls.length,await expectedCycleCalls()+1);assert.equal(calls.at(-1).cacheOnly,true);
   // The return re-read is not armed again after it failed.
   await act(async()=>{document.dispatchEvent(new window.Event('visibilitychange'));window.dispatchEvent(new window.Event('online'));});await settle(50);
   assert.equal(calls.length,await expectedCycleCalls()+1);
 }finally{await app.close();}
}));
test('the request reached the backend but the build outlasts the browser timeout: re-reads stay cache-only until the build is ready',async()=>withRetryScale(async()=>{
 // Build running: the backend answers cache-only reads with 503 + Retry-After (remaining budget).
 const calls=[];let ready=false;
 const app=await mount(octoberBundle,api({getSummary:async(_p,options)=>{calls.push(options);
   if(calls.length===1)throw transient('timeout');
   if(!ready)throw Object.assign(transient('unavailable'),{retryAfterMs:90000});
   return summary(2);}}));
 try{
   await settle(60); ready=true; await settle(120);
   assert.equal(app.views.Header.backendOnline,true);assert.equal(archiveNotice(),null);
   assert.ok(calls.length>=2);assert.ok(calls.slice(1).every(o=>o.cacheOnly===true && o.prefer!==true));
 }finally{await app.close();}
}));
test('wall-clock budget: an automatic read still running at 240 s is cancelled, the final state is explicit, one return re-read remains',async()=>withRetryScale(async()=>{
 const calls=[];
 const hang=signal=>new Promise((_,reject)=>signal.addEventListener('abort',()=>reject(Object.assign(new Error('aborted'),{failure:'aborted'})),{once:true}));
 const app=await mount(octoberBundle,api({getSummary:async(_p,options)=>{calls.push(options);
   if(calls.length===1)throw transient('network');
   if(calls.length===2)return hang(options.signal);   // e.g. a build wait that outlasts the budget
   return summary(2);},
   getRoutes:async()=>{throw transient('network');},getHistory:async()=>{throw transient('network');}}));
 try{
   await settle(150); assert.equal(calls.length,2); assert.ok(archiveNotice()); // visible limit passed, still recovering
   assert.ok(document.querySelector('[data-recovering="true"]'));
   await settle(200); // past the 240 s budget (scaled)
   assert.equal(calls.length,2);assert.equal(freshLoading(),null);
   assert.ok(archiveNotice());assert.equal(document.querySelector('[data-recovering="true"]'),null);
   await act(async()=>{window.dispatchEvent(new window.Event('online'));});await settle(30);
   assert.equal(calls.length,3);assert.equal(calls[1].cacheOnly,true);assert.equal(calls[2].cacheOnly,true,'no idle proof: cache-only');
   assert.equal(app.views.Header.backendOnline,true);assert.equal(archiveNotice(),null);
 }finally{await app.close();}
}));
test('the return re-read is bounded too: cancelled after 75 s, never armed again',async()=>withRetryScale(async()=>{
 const calls=[];
 const hang=signal=>new Promise((_,reject)=>signal.addEventListener('abort',()=>reject(Object.assign(new Error('aborted'),{failure:'aborted'})),{once:true}));
 const { RETURN_READ_BUDGET_MS } = await import('../src/api/liveRetry.js');
 assert.equal(RETURN_READ_BUDGET_MS,75000);
 const app=await mount(octoberBundle,api({getSummary:async(_p,options)=>{calls.push(options);
   if(calls.length<=await expectedCycleCalls())throw transient('network');
   return hang(options.signal);},
   getRoutes:async()=>{throw transient('network');},getHistory:async()=>{throw transient('network');}}));
 try{
   await settle(600); const n=await expectedCycleCalls(); assert.equal(calls.length,n);
   await act(async()=>{window.dispatchEvent(new window.Event('online'));});
   await settle(40); assert.equal(calls.length,n+1); assert.equal(freshLoading(),null);
   await settle(100); // past 75 s (scaled): cancelled
   assert.ok(archiveNotice());assert.equal(document.querySelector('[data-recovering="true"]'),null);
   await act(async()=>{window.dispatchEvent(new window.Event('online'));document.dispatchEvent(new window.Event('visibilitychange'));});await settle(50);
   assert.equal(calls.length,n+1);
 }finally{await app.close();}
}));

test('data older than 24 h are a historical snapshot whatever their origin; recent data are not',async()=>withRetryScale(async()=>{
 const names=['HeroOverview','ProbabilityVisualizations','LivePredictions'];
 const pending=deferred();
 const app=await mount(octoberBundle,api({getSummary:()=>pending.promise}));
 try {
  await settle(60); // past the visible limit: bundled archive shown
  for (const name of names) assert.equal(app.views[name]?.historical,true,name);
  assert.ok(archiveNotice());
  // Live API answer, but its feed is also older than 24 h (pipeline stopped): still historical.
  await act(async()=>pending.resolve(summary(2)));await settle(20);
  assert.equal(app.views.HeroOverview.dataSource,'API');
  for (const name of names) assert.equal(app.views[name].historical,true,name);
  const notice=document.querySelector('[data-historical="true"]');
  assert.ok(notice);assert.match(notice.textContent,/Snapshot storico: i dati più recenti disponibili si riferiscono al feed sorgente delle .* e non descrivono la situazione attuale\./);
  await act(async()=>{app.views.Header.setLanguage('en');});
  assert.match(document.querySelector('[data-historical="true"]').textContent,/Historical snapshot: the most recent data available refer to the source feed as of/);
 } finally {await app.close();}
 const recent=await mount(recentBundle(),api({getSummary:()=>new Promise(()=>{})}));
 try {
  for (const name of names) assert.equal(recent.views[name].historical,false,name);
  assert.equal(document.querySelector('[data-historical="true"]'),null);
 } finally {await recent.close();}
}));
