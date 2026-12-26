import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs';
import { dirname, resolve, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';
const root = resolve('.');
const temporary = mkdtempSync(join(root, 'tests/.compiled-'));
function compile(folder) {
  for (const entry of readdirSync(join(root, 'src', folder), {withFileTypes:true})) {
    const name = join(folder, entry.name);
    if (entry.isDirectory()) compile(name);
    else if (/\.tsx?$/.test(entry.name) && !entry.name.endsWith('.d.ts')) {
      let code = ts.transpileModule(readFileSync(join(root, 'src', name), 'utf8'), {
        compilerOptions: {module:ts.ModuleKind.ESNext, target:ts.ScriptTarget.ES2020, jsx:ts.JsxEmit.ReactJSX},
      }).outputText.replaceAll('import.meta.env', '({DEV:false})');
      code = code.replace(/(from\s+['"])(\.[^'"]+)(['"])/g, (_, prefix, file, quote) => prefix + file + (file.endsWith('.js') ? '' : '.js') + quote);
      const target = join(temporary, name.replace(/\.tsx?$/, '.js'));
      mkdirSync(dirname(target), {recursive:true}); writeFileSync(target, code);
    }
  }
}
compile('');
for (const rel of ['api/snapshotSchema.js','api/freshness.js','data/snapshot.json']) { const src=join(root,'src',rel); const dst=join(temporary,rel); mkdirSync(dirname(dst),{recursive:true}); writeFileSync(dst,readFileSync(src)); }
// Leaflet needs a browser; the map is irrelevant to these semantic checks.
writeFileSync(join(temporary,'components/RouteMap.js'),"export const RouteMap=()=>null;");
const React = await import('react');
const {renderToStaticMarkup} = await import('react-dom/server');
const load = file => import(pathToFileURL(join(temporary,file)));
const {api, parseAggregate, PublicApiError} = await load('api/client.js');
const {translations} = await load('i18n/translations.js');

test('freshness view labels API and LKG separately with full source and acquisition timestamps in IT/EN', async () => {
  const {DataFreshness}=await load('components/DataFreshness.js');
  const {Header}=await load('components/Header.js');
  const watermark='2026-10-30T07:47:16Z', receivedAt='2026-10-30T09:58:53.212Z';
  for (const language of ['it','en']) {
    for (const [status,source] of [['LIVE','API'],['DELAYED','API'],['STALE','API'],['STALE','LKG']]) {
      const dom=new (await import('jsdom')).JSDOM(el(DataFreshness,{freshness:{status,ageSeconds:900},source,
        sourceWatermark:watermark,receivedAt,language}));
      try {
        assert.match(dom.window.document.body.textContent,new RegExp(translations[language].status.freshnessLabels[status]));
        assert.match(dom.window.document.body.textContent,new RegExp(source));
        const times=[...dom.window.document.querySelectorAll('time')];
        assert.deepEqual(times.map(t=>t.dateTime),[watermark,receivedAt]);
        assert.ok(times.every(t=>t.textContent.includes('2026')));
        assert.match(times[0].textContent,/08:47:16/);
        if(source==='LKG')assert.match(dom.window.document.body.textContent,/LKG/);
      } finally {dom.window.close();}
    }
    const unavailable=el(DataFreshness,{freshness:{status:'UNAVAILABLE',ageSeconds:NaN},source:null,
      sourceWatermark:'',receivedAt:null,language});
    assert.match(unavailable,new RegExp(translations[language].status.freshnessLabels.UNAVAILABLE));assert.doesNotMatch(unavailable,/<time/);
    const header=el(Header,{language,t:translations[language],backendOnline:true,dataStatus:'STALE',
      isFallback:false,isWaking:false,unavailable:false,setLanguage(){},onNavigate(){},onRefresh(){}});
    assert.match(header,language==='it'?/Servizio connesso/:/Service connected/);
    assert.match(header,new RegExp(translations[language].status.freshnessLabels.STALE));assert.doesNotMatch(header,/>LIVE</);
  }
});
after(() => rmSync(temporary, {recursive:true, force:true}));
const el = (component, props) => renderToStaticMarkup(React.createElement(component, props));
const bins = counts => { const total=counts.reduce((a,b)=>a+b,0); return counts.map((count,i)=>({lower:i/10,upper:(i+1)/10,count,percentage:total?count/total*100:0})); };
const kpi = (html, label) => html.split(label)[1]?.match(/<span[^>]*>([^<]*)<\/span>/)?.[1];
const row = i => ({route_id:'907',trip_id:`trip-${i%6}`,vehicle_id:null,stop_id:`s${i}`,feed_timestamp:1,
  current_arrival_delay_seconds:30,major_delay_probability:.1,predicted_major_delay:false,threshold:.35,route_type:3,stop_sequence:i});
const page = Array.from({length:20},(_,i)=>row(i));
const line907 = {coverage:'current_scoring_population',total:120,major_count:24,observed_delay_count:118,
  average_probability:.2347,max_observed_delay_seconds:1260,probability_bins:bins([40,30,20,10,5,5,4,3,2,1]),hourly:[]};

test('907-like line: KPIs describe the 120 observations of the line, not the 20-row page', async () => {
  const {LineDetailView}=await load('components/LineDetailView.js');
  const html=el(LineDetailView,{routeId:'907',predictions:page,aggregate:line907,aggregateLoading:false,onBack(){},t:translations.it,language:'it'});
  assert.match(html,/120 osservazioni correnti/);
  assert.match(html,/20 di 120 osservazioni/);
  assert.equal(kpi(html,'Rischio medio ritardo:'),'23.5%');   // server average, not the page's 10.0%
  assert.equal(kpi(html,'Ritardo massimo:'),'+21m 0s');        // server maximum delay
  assert.doesNotMatch(html,/ 20 osservazioni correnti|>20 osservazioni correnti/);
});

test('line with fewer observations than a page and line without observations', async () => {
  const {LineDetailView}=await load('components/LineDetailView.js');
  const few={...line907,total:3,major_count:0,average_probability:.1,max_observed_delay_seconds:30};
  const some=el(LineDetailView,{routeId:'907',predictions:page.slice(0,3),aggregate:few,aggregateLoading:false,onBack(){},t:translations.en,language:'en'});
  assert.match(some,/3 current observations/);assert.match(some,/3 of 3 observations/);
  const empty={...line907,total:0,major_count:0,observed_delay_count:0,average_probability:null,max_observed_delay_seconds:null,probability_bins:bins(Array(10).fill(0))};
  const html=el(LineDetailView,{routeId:'058F',catalogRouteType:3,predictions:[],aggregate:empty,aggregateLoading:false,onBack(){},t:translations.it,language:'it'});
  assert.match(html,/Nessun dato corrente/);
  assert.match(html,/Autobus/);
  assert.equal(kpi(html,'Rischio medio ritardo:'),'—');
  assert.equal(kpi(html,'Ritardo massimo:'),'—');
  assert.doesNotMatch(html,/Modalità non disponibile|>0 osservazioni correnti/);
});

test('line KPIs show a dash while the aggregate is loading or unavailable', async () => {
  const {LineDetailView}=await load('components/LineDetailView.js');
  for (const language of ['it','en']) {
    const html=el(LineDetailView,{routeId:'907',predictions:page,aggregate:null,aggregateLoading:true,onBack(){},t:translations[language],language});
    const labels=translations[language].lineDetail;
    assert.equal(kpi(html,labels.averageRisk+':'),'—');
    assert.equal(kpi(html,labels.maxDelay+':'),'—');
    assert.doesNotMatch(html,/20 di|20 of|\+0s/);
  }
});

test('model histogram uses server bins over the whole population (sum != page size)', async () => {
  const {TechnologySection}=await load('components/TechnologySection.js');
  const {DOCUMENTED_MODEL_INFO}=await load('api/modelInfo.js');
  const counts=[9000,4000,3000,2500,1700,1200,800,300,150,50];
  const aggregate={...line907,total:22700,probability_bins:bins(counts)};
  const html=el(TechnologySection,{modelInfo:DOCUMENTED_MODEL_INFO,aggregate,threshold:.35,t:translations.it,language:'it'});
  assert.equal(counts.reduce((a,b)=>a+b,0),22700);
  assert.match(html,/0%–10%: 9000 osservazioni \(39\.6%\)/);
  assert.doesNotMatch(html,/ trips\)|: 20 trips/);
  const missing=el(TechnologySection,{modelInfo:DOCUMENTED_MODEL_INFO,aggregate:null,threshold:.35,t:translations.it,language:'it'});
  assert.match(missing,/Dati temporaneamente non disponibili/);
});

test('history chart uses server hourly buckets whose total differs from the page size', async () => {
  const {HistorySection}=await load('components/HistorySection.js');
  const hourly=[{hour:'2026-10-29T08:00:00Z',count:300,major_count:60},{hour:'2026-10-29T09:00:00Z',count:200,major_count:100}];
  const aggregate={coverage:'persisted_prediction_history',total:500,major_count:160,observed_delay_count:null,average_probability:null,max_observed_delay_seconds:null,probability_bins:[],hourly};
  const html=el(HistorySection,{records:[],aggregate,loading:false,onFilterChange(){},t:translations.it,language:'it'});
  assert.match(html,/300 osservazioni/);assert.match(html,/200 osservazioni/);
  assert.match(html,/20%/);assert.match(html,/50%/);
  assert.doesNotMatch(html,/corse|trips/);
  const none=el(HistorySection,{records:[],aggregate:null,loading:false,onFilterChange(){},t:translations.it,language:'it'});
  assert.doesNotMatch(none,/0 osservazioni/);
});

test('cold start renders dashes and a neutral unavailable panel, never zeros', async () => {
  const {HeroOverview}=await load('components/HeroOverview.js');
  const {UnavailablePanel}=await load('components/UnavailablePanel.js');
  const {rangeLabel}=await load('components/PaginationControls.js');
  for (const language of ['it','en']) {
    const hero=el(HeroOverview,{sourceWatermark:'',sourceAgeSeconds:NaN,predictionCount:null,majorCount:null,
      medianDelaySeconds:NaN,p90DelaySeconds:NaN,isFallback:false,isWaking:true,wakingMessage:'',t:translations[language],language});
    assert.doesNotMatch(hero,/>0</);assert.doesNotMatch(hero,/\+0s|0%/);
    assert.ok((hero.match(/—/g)||[]).length>=4);
    const panel=el(UnavailablePanel,{title:'x',loading:true,t:translations[language]});
    assert.ok(panel.includes(translations[language].states.unavailable));assert.match(panel,/animate-pulse/);assert.doesNotMatch(panel,/n=0|0 osservazioni|0 observations/);
    assert.match(rangeLabel({unknown:true,total:0,page:1,page_size:20,total_pages:1},language),/—/);
  }
});

test('aggregate client uses allowlisted GETs without paging parameters and rejects malformed payloads', async () => {
  const requests=[];const previous=globalThis.fetch;
  globalThis.fetch=async url=>{requests.push(url);return Response.json(url.includes('history')
    ?{...line907,coverage:'persisted_prediction_history',probability_bins:[],hourly:[{hour:'2026-10-29T08:00:00Z',count:5,major_count:1}]}:line907);};
  try {
    const current=await api.getCurrentAggregate({route:'907',page:3,page_size:50,sort:'risk_desc'});
    const history=await api.getHistoryAggregate({route:'907',from:'2026-10-29T00:00:00Z'});
    assert.equal(current.total,120);assert.equal(history.hourly[0].count,5);
    assert.match(requests[0],/\/public\/predictions\/current\/aggregate\?route=907$/);
    assert.match(requests[1],/\/public\/predictions\/history\/aggregate\?route=907&from=/);
    assert.doesNotMatch(requests.join(' '),/page|sort/);
  } finally {globalThis.fetch=previous;}
  for (const patch of [{total:-1},{major_count:999},{probability_bins:Array(11).fill(bins([1])[0])},{coverage:'other'},{average_probability:2}])
    assert.throws(()=>parseAggregate({...line907,...patch},'current_scoring_population'),PublicApiError);
});

test('model and claim copy matches the audited methodology and the data model', () => {
  const it=JSON.stringify(translations.it),en=JSON.stringify(translations.en);
  assert.match(it,/soglia 0,35 selezionata sul validation set per massimizzare l'F1/);
  assert.match(en,/threshold 0\.35 (was )?selected on the validation set to maximize F1/);
  assert.match(it,/holdout temporale separato, valutato una sola volta/);
  assert.match(en,/separate temporal holdout, evaluated once/);
  for (const text of [it,en]) {
    assert.doesNotMatch(text,/massimizza il richiamo|maximize recall|indipendente fuori dal campione|independent out-of-time/);
    assert.doesNotMatch(text,/posizioni in tempo reale|ogni corsa in circolazione|each vehicle in service|live vehicle position|Modalità non disponibile|Mode unavailable|saranno collegati/);
  }
  assert.equal(translations.it.status.preRelease,'v1.0.1');
  assert.equal(translations.en.status.preRelease,'v1.0.1');
  assert.equal(translations.it.states.noCurrentData,'Nessun dato corrente');
  assert.equal(translations.en.states.noCurrentData,'No current data');
});


test('risk thresholds and observed NULL are distinct in both languages', async () => {
  const {riskClass,riskLabel,observedDelay}=await load('api/presentation.js');
  for(const [p,expected] of [[0,'regular'],[.19999,'regular'],[.2,'moderate'],[.34999,'moderate'],[.35,'major'],[1,'major']])assert.equal(riskClass(p),expected);
  assert.equal(observedDelay(0,'it'),'+0m 0s');
  for(const language of ['it','en']) {
    assert.match(observedDelay(null,language),language==='it'?/Non disponibile/:/Unavailable/);
    assert.match(riskLabel(.2,.35,language),language==='it'?/moderato/:/Moderate/);
    const {HeroOverview}=await load('components/HeroOverview.js');
    const html=el(HeroOverview,{predictionCount:100,majorCount:0,medianDelaySeconds:0,p90DelaySeconds:0,sourceWatermark:'',sourceAgeSeconds:0,t:translations[language],language});
    assert.match(html,/>0%/);assert.doesNotMatch(html,/>ELEVATO<|>HIGH</);
    const {LivePredictions}=await load('components/LivePredictions.js');
    const live=el(LivePredictions,{predictions:[{...row(1),major_delay_probability:.2,current_arrival_delay_seconds:null}],threshold:.35,loading:false,selectedLine:null,onSelectLine(){},t:translations[language],language});
    assert.match(live,language==='it'?/Rischio moderato/:/Moderate risk/);
    assert.doesNotMatch(live,/\+0m 0s/);
    const {HistorySection}=await load('components/HistorySection.js');
    const history=el(HistorySection,{records:[{...row(1),id:1,prediction_generated_at:'2026-11-01T12:00:00Z',created_at:'2026-11-01T12:00:00Z',current_arrival_delay_seconds:null}],loading:false,onFilterChange(){},t:translations[language],language});
    assert.match(history,language==='it'?/Non disponibile/:/Unavailable/);assert.doesNotMatch(history,/\+0m 0s/);
  }
});

test('map distinguishes page stops from risk and uses whole-network ranking', async () => {
  const {JSDOM}=await import('jsdom');const dom=new JSDOM('<div></div>');
  const oldWindow=globalThis.window,oldDocument=globalThis.document;
  globalThis.window=dom.window;globalThis.document=dom.window.document;
  try {
    const {CentralMobilityMap}=await load('components/CentralMobilityMap.js');
    for(const language of ['it','en']) {
      const html=el(CentralMobilityMap,{predictions:page.map(r=>({...r,stop_lat:41.9,stop_lon:12.5,major_delay_probability:.9})),totalObservations:1000,criticalRoutes:[{route_id:'907',route_type:3,scored_count:100,major_delay_count:2,major_delay_rate:.02}],hasActiveFilters:false,selectedLine:null,onSelectLine(){},selectedVehicle:null,onSelectVehicle(){},modeFilter:'all',onSetModeFilter(){},t:translations[language],language});
      assert.match(html,/20 GTFS stops|20 fermate GTFS/);assert.match(html,/non cluster|not cluster/);
      assert.match(html,/2\/100/);assert.match(html,/>2%/);assert.doesNotMatch(html,/20\/20|>100%/);
      assert.match(html,/pagina|page/);
    }
  } finally {globalThis.window=oldWindow;globalThis.document=oldDocument;dom.window.close();}
});


const observedFixture = (view='overview')=>({coverage:'gold_observed_history',view,release_id:'release-1',source_table:'rome_transport.silver.realtime_enriched_observations',source_version:263,scoring_version:300,gold_versions:{'rome_transport.gold.executive_overview':12},refreshed_at:'2026-11-28T10:00:00Z',source_watermark:'2026-11-28T09:29:37Z',query_generated_at:'2026-11-28T10:01:00Z',metric_definition:'reported_current_stop_arrival_delay_seconds',weighting:'trip_stop_snapshot_observations',timezone:'Europe/Rome',period_from:null,period_to:null,items:[{key:'network',name:null,total:100000000,known:90000000,missing:10000000,major:9000000,major_rate:.1,mean_seconds:5,median_seconds:0,p90_seconds:300,first_feed:'2026-11-01T00:00:00Z',last_feed:'2026-11-28T09:29:37Z',service_date:null,weekday:null,hour:null}],daily:[],hourly:[],heatmap:[]});

test('Gold client validates coverage/counts/NULL and performs one GET without retry', async()=>{
  const {parseObserved,getObserved}=await load('api/analytics.js');
  const value=observedFixture();assert.equal(parseObserved(value).items[0].total,100000000);
  for(const patch of [{coverage:'persisted_prediction_history'},{timezone:'UTC'},{items:[{...value.items[0],known:0}]},{daily:[{key:'day',total:1,known:0,major:1,major_rate:1}]}])assert.throws(()=>parseObserved({...value,...patch}));
  const previous=globalThis.fetch;let calls=0;
  try {
    globalThis.fetch=async(url,options)=>{calls++;assert.match(String(url),/\/public\/analytics\/observed\?view=overview/);assert.equal(options.method,'GET');return new Response('{}',{status:503});};
    await assert.rejects(()=>getObserved('overview'));assert.equal(calls,1);
  } finally {globalThis.fetch=previous;}
});

test('Observed analytics IT/EN exposes actual denominators and separate Gold lineage',async()=>{
  const {ObservedAnalyticsContent,HistoricalAnalytics}=await load('components/HistoricalAnalytics.js');
  for(const language of ['it','en']) {
    const data=observedFixture();
    const html=el(ObservedAnalyticsContent,{data,language});
    assert.match(html,/100[.,]000[.,]000/);assert.match(html,/10.0%/);assert.match(html,/9000000\/90000000/);
    assert.match(html,/Europe\/Rome/);assert.match(html,/v263/);assert.match(html,/300/);
    assert.doesNotMatch(html,/0\.45|Rischio elevato/);
    const nulls=observedFixture();Object.assign(nulls.items[0],{known:0,missing:100000000,major:0,major_rate:null,mean_seconds:null,median_seconds:null,p90_seconds:null});
    assert.match(el(ObservedAnalyticsContent,{data:nulls,language}),language==='it'?/Non disponibile/:/Unavailable/);
    const empty={...data,view:'routes',items:[]};assert.match(el(ObservedAnalyticsContent,{data:empty,language}),language==='it'?/Nessun aggregato/:/No aggregates/);
    const idle=el(HistoricalAnalytics,{language});assert.match(idle,/id="history"/);assert.match(idle,language==='it'?/non ancora richiesti/:/not been requested/);
  }
});

test('Europe/Rome local inputs are browser-independent and fail on DST gaps/folds',async()=>{
  const {romeInputToUtc}=await load('api/presentation.js');
  assert.equal(romeInputToUtc('2026-11-28T12:00'),'2026-11-28T11:00:00.000Z');
  assert.equal(romeInputToUtc('2026-07-28T12:00'),'2026-07-28T10:00:00.000Z');
  assert.equal(romeInputToUtc('2026-03-29T02:30'),null);
  assert.equal(romeInputToUtc('2026-10-25T02:30'),null);
  assert.equal(romeInputToUtc('2026-02-30T12:00'),null);
});

test('Gold unavailable remains isolated and never loads automatically',async()=>{
  const {JSDOM}=await import('jsdom');const {act}=await import('react');const {createRoot}=await import('react-dom/client');
  const {HistoricalAnalytics}=await load('components/HistoricalAnalytics.js');
  const dom=new JSDOM('<div id="app"></div>');globalThis.window=dom.window;globalThis.document=dom.window.document;globalThis.IS_REACT_ACT_ENVIRONMENT=true;
  const previous=globalThis.fetch;let calls=0;globalThis.fetch=async()=>{calls++;return new Response('{}',{status:503});};
  const root=createRoot(document.getElementById('app'));
  try {
    await act(async()=>root.render(React.createElement(HistoricalAnalytics,{language:'it'})));assert.equal(calls,0);
    const button=[...document.querySelectorAll('button')].find(b=>b.textContent==='Carica aggregati Gold');
    await act(async()=>{button.click();await new Promise(resolve=>setTimeout(resolve,30));});
    assert.equal(calls,1);assert.match(document.querySelector('[role="alert"]').textContent,/altre sezioni restano utilizzabili/);
    assert.equal(document.querySelector('[aria-busy]').getAttribute('aria-busy'),'false');
  } finally {await act(async()=>root.unmount());globalThis.fetch=previous;dom.window.close();delete globalThis.window;delete globalThis.document;delete globalThis.IS_REACT_ACT_ENVIRONMENT;}
});


test('Gold temporal view preserves missing heatmap cells and scrolls tables within the panel',async()=>{
  const {ObservedAnalyticsContent}=await load('components/HistoricalAnalytics.js');
  const data={...observedFixture('temporal'),items:[],period_from:'2026-11-28',period_to:'2026-11-28',daily:[{key:'2026-11-28',total:100,known:90,major:9,major_rate:.1}],hourly:[{key:'01',total:100,known:90,major:9,major_rate:.1}],heatmap:[{key:'6-01',total:100,known:90,major:9,major_rate:.1}]};
  const {JSDOM}=await import('jsdom');
  for(const language of ['it','en']) {
    const dom=new JSDOM(el(ObservedAnalyticsContent,{data,language}));
    try {
      assert.match(dom.window.document.body.textContent,/10.0%/);
      assert.equal(dom.window.document.querySelectorAll('td').length,7*24);
      assert.equal([...dom.window.document.querySelectorAll('td')].filter(v=>v.textContent==='\u2014').length,167);
      assert.ok(dom.window.document.querySelector('.overflow-x-auto table'));
      assert.ok(dom.window.document.querySelector('caption'));
      assert.match(dom.window.document.body.textContent,/Europe\/Rome/);
      assert.doesNotMatch(dom.window.document.body.textContent,/Nessun aggregato|No aggregates/);
    } finally {dom.window.close();}
  }
});

test('Historical analytics description names the live source when no snapshot is configured',async()=>{
  const {HistoricalAnalytics}=await load('components/HistoricalAnalytics.js');
  for(const [language,live,snap] of [['it',/endpoint live/,/snapshot statico/],['en',/live endpoint/,/static snapshot/]]) {
    const html=el(HistoricalAnalytics,{language});assert.match(html,live);assert.doesNotMatch(html,snap);
  }
});
