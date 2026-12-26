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
 const app=await mount(bundle,api({getHistory:async()=>{if(++calls===1)throw new Error('503');return ok;}}));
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
  assert.match(document.body.textContent,/Update failed|Aggiornamento non riuscito/);
  assert.ok(close());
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

test('service starting: archived bundle is hidden behind a loading state with progress, in Italian and English',async()=>{
 const pending=deferred();
 const app=await mount(octoberBundle,api({getSummary:()=>pending.promise,getRoutes:()=>new Promise(()=>{}),getHistory:()=>new Promise(()=>{})}));
 try {
  const panel=freshLoading();
  assert.ok(panel,'loading state');
  assert.match(panel.textContent,/Sto caricando i dati più recenti/);
  // Indeterminate bar (no fake percentage) plus an elapsed-seconds counter.
  const bar=panel.querySelector('[role="progressbar"]');
  assert.equal(bar.hasAttribute('aria-valuenow'),false);
  assert.ok(bar.querySelector('.rmi-indeterminate'));
  assert.match(panel.textContent,/\d+ s trascorsi/);
  // No October numbers and no archive notice while loading.
  assert.equal(app.views.HeroOverview,undefined);assert.equal(app.views.LivePredictions,undefined);
  assert.equal(document.querySelector('[data-archive="true"]'),null);
  assert.doesNotMatch(document.body.textContent,/Snapshot LKG distribuito|30\/10\/2026/);
  await act(async()=>{app.views.Header.setLanguage('en');});
  assert.match(freshLoading().textContent,/Loading the most recent data/);
  assert.equal(freshLoading().querySelector('[role="progressbar"]').getAttribute('aria-label'),'Loading in progress');
  assert.match(freshLoading().textContent,/\d+ s elapsed/);
 } finally {await app.close();}
});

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
