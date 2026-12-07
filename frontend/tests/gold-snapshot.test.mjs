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
      }).outputText.replaceAll('import.meta.env', "({DEV:false,BASE_URL:globalThis.__BASE_URL__??'/',VITE_GOLD_SOURCE:globalThis.__GOLD_SOURCE__??'live'})");
      code = code.replace(/(from\s+['"])(\.[^'"]+)(['"])/g, (_, prefix, file, quote) => prefix + file + (file.endsWith('.js') ? '' : '.js') + quote);
      const target = join(temporary, name.replace(/\.tsx?$/, '.js'));
      mkdirSync(dirname(target), {recursive:true}); writeFileSync(target, code);
    }
  }
}
compile('');
for (const rel of ['api/snapshotSchema.js','data/snapshot.json']) { const src=join(root,'src',rel); const dst=join(temporary,rel); mkdirSync(dirname(dst),{recursive:true}); writeFileSync(dst,readFileSync(src)); }
// Leaflet needs a browser; the map is irrelevant to these semantic checks.
writeFileSync(join(temporary,'components/RouteMap.js'),"export const RouteMap=()=>null;");

const React = await import('react');
const {renderToStaticMarkup} = await import('react-dom/server');
const load = (file, instance = '') => import(pathToFileURL(join(temporary,file)).href + instance);
const gold = await load('api/goldSnapshot.js');
// Like production, the component defaults to the live source (VITE_GOLD_SOURCE unset); the
// snapshot build is a second module instance evaluated with VITE_GOLD_SOURCE=snapshot.
const liveModule = await load('components/HistoricalAnalytics.js', '?source=live');
globalThis.__GOLD_SOURCE__ = 'snapshot';
const {SnapshotStatusBanner, ObservedAnalyticsContent, HistoricalAnalytics} = await load('components/HistoricalAnalytics.js', '?source=snapshot');
delete globalThis.__GOLD_SOURCE__;
after(() => rmSync(temporary, {recursive:true, force:true}));
const fx = name => readFileSync(join(root, 'tests/fixtures/gold', name));
const ab = buf => buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
const json = fx('observed.json'), sum = fx('observed.json.sha256').toString('utf8');
const watermark = Date.parse('2026-12-03T12:29:37Z');
// Test double with the production interface: the body is only reachable as a ReadableStream
// (no arrayBuffer()), exactly like the bounded reader expects.
const streamOf = (bytes, chunk = 65536) => new ReadableStream({start(c) {
  for (let i = 0; i < bytes.length; i += chunk) c.enqueue(new Uint8Array(bytes.subarray(i, i + chunk)));
  c.close(); }});
const response = (body, status = 200) => ({ok: status < 200 || status > 299 ? false : true, status,
  headers: {get: () => null}, body: streamOf(Buffer.from(body))});
const serve = (files, seen = []) => async (url) => { seen.push(url); const name = url.split('?')[0].split('/').pop();
  if (!(name in files)) return response('', 404); return files[name] instanceof Error ? Promise.reject(files[name]) : response(files[name]); };
const expectCode = async (promise, code) => { await assert.rejects(promise, e => e.code === code); };
const noWait = {sleep: async () => {}};

test('python-built fixture verifies in the browser reader and keeps provenance', async () => {
  const seen = [];
  const loaded = await gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}, seen), watermark + 3600e3);
  assert.equal(loaded.status, 'FRESH');
  assert.equal(loaded.snapshot.refresh_id, '3d9edaf0-69d4-4316-86f3-e759fde9af25');
  assert.equal(loaded.snapshot.views.overview.items[0].total, 5000);
  assert.equal(loaded.snapshot.views.temporal.daily.length, 14);
  assert.deepEqual(seen.sort(), ['/data/gold/observed.json', '/data/gold/observed.json.sha256']);
  assert.ok(seen.every(url => url.startsWith('/') && !url.includes('onrender.com') && !url.includes('/public/')));
});

test('freshness thresholds are 6h / 24h on the historical watermark only', () => {
  const at = h => gold.snapshotStatus('2026-12-03T12:29:37Z', watermark + h * 3600e3);
  assert.equal(at(6).status, 'FRESH'); assert.equal(at(6.01).status, 'DELAYED');
  assert.equal(at(24).status, 'DELAYED'); assert.equal(at(24.01).status, 'OBSOLETE');
  // within the 300 s clock-skew tolerance a slightly future watermark counts as age 0
  assert.deepEqual(at(-299 / 3600), {status: 'FRESH', ageSeconds: 0});
});

test('timestamps beyond the 300 s clock-skew tolerance are UNVERIFIABLE, never FRESH', () => {
  const at = (seconds, refreshed) => gold.snapshotStatus('2026-12-03T12:29:37Z', watermark - seconds * 1000, refreshed);
  assert.equal(gold.CLOCK_SKEW_TOLERANCE_SECONDS, 300);
  assert.equal(at(300).status, 'FRESH');
  assert.deepEqual(at(301), {status: 'UNVERIFIABLE', ageSeconds: null, issue: 'CLOCK_SKEW'});
  assert.deepEqual(at(5 * 3600), {status: 'UNVERIFIABLE', ageSeconds: null, issue: 'CLOCK_SKEW'});
  // a Gold refresh far in the future of the device clock is just as unverifiable
  assert.equal(gold.snapshotStatus('2026-12-03T12:29:37Z', watermark + 60e3, '2026-12-03T13:29:37Z').issue, 'CLOCK_SKEW');
  for (const [value, now] of [['not a date', watermark], ['2026-12-03T12:29:37Z', NaN], ['2026-12-03T12:29:37Z', Infinity]])
    assert.deepEqual(gold.snapshotStatus(value, now), {status: 'UNVERIFIABLE', ageSeconds: null, issue: 'INVALID_TIME'});
});

test('a valid snapshot read with a skewed clock stays readable and shows its real dates', async () => {
  const loaded = await gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}), watermark - 3600e3);
  assert.equal(loaded.status, 'UNVERIFIABLE'); assert.equal(loaded.ageSeconds, null);
  assert.equal(loaded.snapshot.views.overview.items[0].total, 5000);
  for (const [language, label] of [['it', /FRESCHEZZA NON VERIFICABILE/], ['en', /FRESHNESS NOT VERIFIABLE/]]) {
    const html = renderToStaticMarkup(React.createElement(SnapshotStatusBanner, {loaded, language, now: watermark - 3600e3}));
    assert.match(html, label); assert.match(html, /data-freshness-issue="CLOCK_SKEW"/);
    assert.doesNotMatch(html, /AGGIORNATO|UP TO DATE/);
    assert.match(html, /2026/); assert.match(html, /3d9edaf0-69d4-4316-86f3-e759fde9af25/);
  }
});

test('missing, network and invalid snapshots map to distinct structured codes', async () => {
  await expectCode(gold.loadGoldSnapshot(serve({})), 'GOLD_SNAPSHOT_MISSING');
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': new Error('offline'), 'observed.json.sha256': sum})), 'GOLD_SNAPSHOT_NETWORK');
  await expectCode(gold.loadGoldSnapshot(async () => response('', 500)), 'GOLD_SNAPSHOT_HTTP');
  const tampered = Buffer.from(json.toString('utf8').replace('Line', 'Lina'));
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': tampered, 'observed.json.sha256': sum}), watermark, noWait), 'GOLD_SNAPSHOT_CHECKSUM');
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': 'zz'})), 'GOLD_SNAPSHOT_INVALID');
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': Buffer.alloc(1_000_001, 32), 'observed.json.sha256': sum})), 'GOLD_SNAPSHOT_TOO_LARGE');
});

test('a self-consistent checksum cannot bless a contract-violating snapshot', async () => {
  const { createHash } = await import('node:crypto');
  const forge = mutate => { const doc = JSON.parse(json.toString('utf8')); mutate(doc); const text = JSON.stringify(doc);
    return {'observed.json': text, 'observed.json.sha256': `${createHash('sha256').update(text).digest('hex')}  observed.json\n`}; };
  for (const mutate of [d => { d.quality_status = 'FAILED'; }, d => { d.views.routes.release_id = 'other'; },
    d => { d.views.stops.items[0].known = 1; }, d => { d.schema_version = 2; }, d => { delete d.views.temporal; }])
    await expectCode(gold.loadGoldSnapshot(serve(forge(mutate))), 'GOLD_SNAPSHOT_INVALID');
});

test('banner always shows effective dates, status, refresh id and checksum in IT/EN', async () => {
  const loaded = await gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}), watermark + 30 * 3600e3);
  const it = renderToStaticMarkup(React.createElement(SnapshotStatusBanner, {loaded, language: 'it'}));
  const en = renderToStaticMarkup(React.createElement(SnapshotStatusBanner, {loaded, language: 'en'}));
  assert.match(it, /OBSOLETO/); assert.match(en, /OBSOLETE/);
  for (const html of [it, en]) {
    assert.match(html, /3d9edaf0-69d4-4316-86f3-e759fde9af25/); assert.match(html, /90339994387009/);
    assert.match(html, /12\/03\/2026|03\/12\/2026|3\/12\/2026|3\.12\.2026|2026/);
    assert.ok(html.includes(loaded.checksum.slice(0, 16)));
  }
  assert.match(it, /non per lo scoring operativo/); assert.match(en, /not to operational scoring/);
});

test('without VITE_GOLD_SOURCE the component uses the live source, as in production', () => {
  const html = renderToStaticMarkup(React.createElement(liveModule.HistoricalAnalytics, {language: 'it'}));
  assert.match(html, /endpoint live/); assert.doesNotMatch(html, /snapshot statico verificato/);
});

test('snapshot build keeps custom dates visibly disabled and never calls the API', () => {
  const html = renderToStaticMarkup(React.createElement(HistoricalAnalytics, {language: 'it'}));
  assert.match(html, /Carica aggregati Gold/); assert.match(html, /nessuna richiesta a Databricks/i);
  assert.ok(!/onrender|\/public\/analytics/.test(html));
});

test('content renders snapshot views for all four sections', async () => {
  const loaded = await gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}), watermark);
  for (const view of ['overview', 'routes', 'stops', 'temporal']) {
    const html = renderToStaticMarkup(React.createElement(ObservedAnalyticsContent, {data: loaded.snapshot.views[view], language: 'en'}));
    assert.ok(html.length > 200); assert.match(html, /Release 3d9edaf0/);
  }
});

test('E2E (local): files staged by the Python publisher verify in the browser reader',
  {skip: !process.env.GOLD_E2E_DIR}, async () => {
    const dir = process.env.GOLD_E2E_DIR;
    const files = {'observed.json': readFileSync(join(dir, 'observed.json')),
                   'observed.json.sha256': readFileSync(join(dir, 'observed.json.sha256'))};
    const loaded = await gold.loadGoldSnapshot(serve(files), Date.parse(process.env.GOLD_E2E_NOW));
    assert.equal(loaded.snapshot.refresh_id, process.env.GOLD_E2E_REFRESH_ID);
    assert.equal(loaded.status, 'FRESH');
    assert.equal(loaded.checksum, process.env.GOLD_E2E_SHA256);
  });

test('banner status follows the clock while the page stays open', async () => {
  const loaded = await gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}), watermark);
  const status = (hours, language = 'it') => {
    const html = renderToStaticMarkup(React.createElement(SnapshotStatusBanner,
      {loaded, language, now: watermark + hours * 3600e3}));
    return /data-snapshot-status="(\w+)"/.exec(html)[1] + '|' + /Stato snapshot: ([A-ZÀ ]+)|Snapshot status: ([A-Z ]+)/.exec(html).slice(1).find(Boolean);
  };
  assert.equal(status(1), 'FRESH|AGGIORNATO');
  assert.equal(status(7), 'DELAYED|IN RITARDO');
  assert.equal(status(25), 'OBSOLETE|OBSOLETO');
  assert.match(status(25, 'en'), /OBSOLETE\|OBSOLETE/);
});

test('mounted component re-evaluates freshness on a timer (no reload needed)', async () => {
  const {JSDOM} = await import('jsdom'); const {act} = await import('react'); const {createRoot} = await import('react-dom/client');
  const dom = new JSDOM('<div id="app"></div>');
  globalThis.window = dom.window; globalThis.document = dom.window.document; globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const realNow = Date.now, realFetch = globalThis.fetch, realSet = globalThis.setInterval, realClear = globalThis.clearInterval;
  const timers = []; let clock = watermark + 3600e3;
  Date.now = () => clock;
  globalThis.setInterval = (fn, ms) => { timers.push({fn, ms}); return timers.length; };
  globalThis.clearInterval = () => {};
  globalThis.fetch = async (url) => response(String(url).endsWith('.sha256') ? sum : json);
  const root = createRoot(document.getElementById('app'));
  try {
    await act(async () => root.render(React.createElement(HistoricalAnalytics, {language: 'it'})));
    const button = [...document.querySelectorAll('button')].find(b => b.textContent === 'Carica aggregati Gold');
    await act(async () => { button.click(); await new Promise(resolve => setTimeout(resolve, 30)); });
    assert.equal(document.querySelector('[data-snapshot-status]').getAttribute('data-snapshot-status'), 'FRESH');
    const tick = timers.find(t => t.ms === 60000);
    assert.ok(tick, 'a 60 s freshness timer is registered after loading');
    clock = watermark + 25 * 3600e3;
    await act(async () => tick.fn());
    assert.equal(document.querySelector('[data-snapshot-status]').getAttribute('data-snapshot-status'), 'OBSOLETE');
  } finally {
    await act(async () => root.unmount()); Date.now = realNow; globalThis.fetch = realFetch;
    globalThis.setInterval = realSet; globalThis.clearInterval = realClear; dom.window.close();
    delete globalThis.window; delete globalThis.document; delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  }
});

test('description reflects the configured source (snapshot build)', () => {
  const html = renderToStaticMarkup(React.createElement(HistoricalAnalytics, {language: 'it'}));
  assert.match(html, /snapshot statico verificato/); assert.doesNotMatch(html, /endpoint live/);
  const en = renderToStaticMarkup(React.createElement(HistoricalAnalytics, {language: 'en'}));
  assert.match(en, /verified static snapshot/);
});

test('checksum file must be canonical (cases shared with the Python verifier)', async () => {
  const { createHash } = await import('node:crypto');
  const digest = createHash('sha256').update(json).digest('hex');
  const {cases} = JSON.parse(fx('checksum-cases.json').toString('utf8'));
  assert.ok(cases.length >= 10);
  for (const c of cases) {
    const text = c.text.replaceAll('{H}', digest).replaceAll('{U}', digest.toUpperCase());
    const run = gold.verifyGoldSnapshot(ab(json), text);
    if (c.valid) assert.equal((await run).checksum, digest, c.name);
    else await assert.rejects(run, e => e.code === 'GOLD_SNAPSHOT_INVALID', c.name);
  }
});

const forgeCanonical = async mutate => {
  const { createHash } = await import('node:crypto');
  const doc = JSON.parse(json.toString('utf8')); mutate(doc); const text = JSON.stringify(doc);
  return {'observed.json': text, 'observed.json.sha256': `${createHash('sha256').update(text).digest('hex')}  observed.json\n`};
};

test('closed snapshot contract: root, attribution, temporal_source, provenance and view semantics', async () => {
  const mutations = {
    'extra root key': d => { d.extra = 1; },
    'missing root key': d => { delete d.attribution; },
    'attribution primitive': d => { d.attribution = 'x'; },
    'attribution array': d => { d.attribution = []; },
    'attribution extra key': d => { d.attribution.other = 'x'; },
    'attribution too long': d => { d.attribution.source = 'x'.repeat(257); },
    'temporal_source array': d => { d.temporal_source = []; },
    'temporal columns': d => { d.temporal_source.columns = d.temporal_source.columns.slice(1); },
    'temporal row shape': d => { d.temporal_source.rows[0] = d.temporal_source.rows[0].slice(1); },
    'temporal row object': d => { d.temporal_source.rows[0] = {}; },
    'temporal half period': d => { d.temporal_source.period_to = null; },
    'temporal bad date': d => { d.temporal_source.period_from = '2026-13-45T00:00'; },
    'run id not numeric': d => { d.producer_job_run_id = 'abc'; },
    'run id empty': d => { d.producer_job_run_id = ''; },
    'gold_versions array': d => { d.gold_versions = [1]; },
    'gold_versions foreign key': d => { d.gold_versions['other.table'] = 1; },
    'views array': d => { d.views = [d.views.overview]; },
    'views extra': d => { d.views.extra = d.views.routes; },
    'view primitive': d => { d.views.routes = 1; },
    'view extra key': d => { d.views.routes.extra = 1; },
    'view missing key': d => { delete d.views.routes.heatmap; },
    'item array': d => { d.views.routes.items[0] = [1, 2]; },
    'item extra key': d => { d.views.routes.items[0].extra = 1; },
    'bucket extra key': d => { d.views.temporal.daily[0].extra = 1; },
    'overview empty': d => { d.views.overview.items = []; },
    'overview two rows': d => { d.views.overview.items.push(d.views.overview.items[0]); },
    'routes with buckets': d => { d.views.routes.daily = d.views.temporal.daily; },
    'stops with period': d => { d.views.stops.period_from = '2026-11-20'; },
    'temporal with items': d => { d.views.temporal.items = d.views.routes.items; },
    'temporal without period': d => { d.views.temporal.period_from = null; },
    'instant without offset': d => { d.generated_at = '2026-12-03T12:53:00'; },
    'instant loose format': d => { d.refreshed_at = 'December 3, 2026'; },
  };
  for (const [name, mutate] of Object.entries(mutations))
    await assert.rejects(gold.loadGoldSnapshot(serve(await forgeCanonical(mutate)), watermark), e => e.code === 'GOLD_SNAPSHOT_INVALID', name);
  const { createHash } = await import('node:crypto');
  for (const body of ['[]', '1', 'null', '"x"', JSON.stringify([JSON.parse(json.toString('utf8'))])]) {
    const files = {'observed.json': body, 'observed.json.sha256': `${createHash('sha256').update(body).digest('hex')}  observed.json\n`};
    await assert.rejects(gold.loadGoldSnapshot(serve(files), watermark), e => e.code === 'GOLD_SNAPSHOT_INVALID', body.slice(0, 10));
  }
  // a structurally valid re-serialisation is still accepted (no over-restriction)
  const same = await gold.loadGoldSnapshot(serve(await forgeCanonical(() => {})), watermark);
  assert.equal(same.snapshot.refresh_id, '3d9edaf0-69d4-4316-86f3-e759fde9af25');
});

test('an empty or malformed overview never crashes the React tree', async () => {
  const loaded = await gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}), watermark);
  const overview = loaded.snapshot.views.overview;
  for (const language of ['it', 'en']) {
    const empty = renderToStaticMarkup(React.createElement(ObservedAnalyticsContent, {data: {...overview, items: []}, language}));
    assert.match(empty, /Nessun aggregato|No aggregates/);
    const inconsistent = renderToStaticMarkup(React.createElement(ObservedAnalyticsContent,
      {data: {...overview, items: [], daily: loaded.snapshot.views.temporal.daily}, language}));
    assert.match(inconsistent, /Nessun aggregato|No aggregates/);
  }
});

test('contract parity cases (shared with the Python verifier) are rejected', async () => {
  const {cases} = JSON.parse(fx('contract-cases.json').toString('utf8'));
  assert.ok(cases.length >= 20);
  for (const c of cases) {
    const files = await forgeCanonical(doc => {
      let target = doc; for (const key of c.path.slice(0, -1)) target = target[key];
      target[c.path.at(-1)] = c.value;
    });
    await assert.rejects(gold.loadGoldSnapshot(serve(files), watermark), e => e.code === 'GOLD_SNAPSHOT_INVALID', c.name);
  }
});

// ==== H2 (#83) R-03 network robustness ======================================================
const { createHash: hash } = await import('node:crypto');
const v2 = await forgeCanonical(d => { d.attribution.licence_note = 'Reuse conditions: v2'; });
const v2sum = v2['observed.json.sha256'];
const routed = (attempts, seen = [], inits = []) => async (url, init) => {
  seen.push(url); inits.push(init);
  const attempt = url.includes('?retry=') ? 1 : 0;
  const files = attempts[Math.min(attempt, attempts.length - 1)];
  const name = url.split('?')[0].split('/').pop();
  if (!(name in files)) return response('', 404);
  return response(files[name]);
};
const sleeper = () => { const calls = []; return {calls, sleep: async ms => { calls.push(ms); }}; };

test('mixed CDN state (JSON v1 + checksum v2) is recovered by one coherent retry of both assets', async () => {
  const seen = [], inits = [], s = sleeper();
  const loaded = await gold.loadGoldSnapshot(routed([{'observed.json': json, 'observed.json.sha256': v2sum}, v2], seen, inits),
    watermark, {sleep: s.sleep});
  assert.equal(loaded.checksum, v2sum.slice(0, 64));
  assert.equal(loaded.snapshot.attribution.licence_note, 'Reuse conditions: v2');
  assert.deepEqual(s.calls, [gold.CHECKSUM_RETRY_DELAY_MS]); assert.equal(gold.CHECKSUM_RETRY_DELAY_MS, 1000);
  assert.equal(seen.length, 4);
  assert.equal(seen.filter(u => u.includes('?retry=')).length, 2);  // both assets reloaded
  for (const init of inits) { assert.equal(init.redirect, 'error'); assert.equal(init.credentials, 'omit'); assert.ok(init.signal); }
});

test('a persistent checksum mismatch fails after exactly one retry (no loop, no unverified data)', async () => {
  const seen = [], s = sleeper();
  await expectCode(gold.loadGoldSnapshot(routed([{'observed.json': json, 'observed.json.sha256': v2sum}], seen), watermark, {sleep: s.sleep}),
    'GOLD_SNAPSHOT_CHECKSUM');
  assert.equal(seen.length, 4); assert.equal(s.calls.length, 1);
});

test('no retry after 404, HTTP error, invalid schema with a coherent checksum, or a bad checksum line', async () => {
  const forgedInvalid = await forgeCanonical(d => { d.quality_status = 'FAILED'; });
  for (const [fetchImpl, code] of [
    [routed([{'observed.json': json}]), 'GOLD_SNAPSHOT_MISSING'],
    [async () => response('', 503), 'GOLD_SNAPSHOT_HTTP'],
    [routed([forgedInvalid]), 'GOLD_SNAPSHOT_INVALID'],
    [routed([{'observed.json': json, 'observed.json.sha256': 'abc'}]), 'GOLD_SNAPSHOT_INVALID'],
  ]) {
    const s = sleeper(); let calls = 0;
    await expectCode(gold.loadGoldSnapshot(async (u, i) => { calls++; return fetchImpl(u, i); }, watermark, {sleep: s.sleep}), code);
    assert.equal(s.calls.length, 0, code); assert.ok(calls <= 2, code);
  }
});

test('timeout aborts a stalled request or a stalled body', async () => {
  let signal;
  const hanging = async (url, init) => { signal = init.signal; return new Promise(() => {}); };
  await expectCode(gold.loadGoldSnapshot(hanging, watermark, {timeoutMs: 20, sleep: async () => {}}), 'GOLD_SNAPSHOT_TIMEOUT');
  assert.ok(signal.aborted);
  const stalledBody = async () => ({ok: true, status: 200, headers: {get: () => null},
    body: new ReadableStream({pull() { return new Promise(() => {}); }})});
  await expectCode(gold.loadGoldSnapshot(stalledBody, watermark, {timeoutMs: 20}), 'GOLD_SNAPSHOT_TIMEOUT');
  assert.equal(gold.FETCH_TIMEOUT_MS, 15000);
});

test('streaming read stops at the 1,000,000-byte limit without downloading the rest', async () => {
  let pulled = 0, cancelled = false;
  const endless = async () => ({ok: true, status: 200, headers: {get: () => null},
    body: new ReadableStream({
      pull(controller) { pulled += 65536; controller.enqueue(new Uint8Array(65536)); },
      cancel() { cancelled = true; },
    }, {highWaterMark: 0})});
  await expectCode(gold.loadGoldSnapshot(endless, watermark), 'GOLD_SNAPSHOT_TOO_LARGE');
  assert.ok(pulled <= 1_000_000 + 2 * 65536, `pulled ${pulled}`); assert.ok(cancelled);
  // a declared oversize body is refused before reading
  let declaredPulls = 0, declaredCancelled = 0;
  const declared = async () => ({ok: true, status: 200, headers: {get: () => '1000001'},
    body: new ReadableStream({pull() { declaredPulls++; }, cancel() { declaredCancelled++; }}, {highWaterMark: 0})});
  await expectCode(gold.loadGoldSnapshot(declared, watermark), 'GOLD_SNAPSHOT_TOO_LARGE');
  assert.equal(declaredPulls, 0); assert.ok(declaredCancelled >= 1);  // never read, body released
  // exactly at the limit is not rejected for size (it fails later, on the checksum)
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': Buffer.alloc(1_000_000, 32), 'observed.json.sha256': sum}), watermark, noWait), 'GOLD_SNAPSHOT_CHECKSUM');
});

test('streamed body is verified byte-for-byte like a buffered one', async () => {
  const streamed = async url => { const bytes = new Uint8Array(url.includes('.sha256') ? Buffer.from(sum) : json);
    return {ok: true, status: 200, headers: {get: () => String(bytes.byteLength)},
      body: new ReadableStream({start(c) { for (let i = 0; i < bytes.length; i += 4096) c.enqueue(bytes.slice(i, i + 4096)); c.close(); }})}; };
  const loaded = await gold.loadGoldSnapshot(streamed, watermark);
  assert.equal(loaded.checksum, hash('sha256').update(json).digest('hex'));
});

// ==== H2 refinements: streaming-only reader, reader release, deadline on the digest ==========
test('a body without a readable stream is refused: no unbounded arrayBuffer() fallback', async () => {
  let buffered = 0;
  const legacy = async () => ({ok: true, status: 200, headers: {get: () => null},
    arrayBuffer: async () => { buffered++; return ab(Buffer.from(json)); }});
  await expectCode(gold.loadGoldSnapshot(legacy, watermark), 'GOLD_SNAPSHOT_NETWORK');
  const noReader = async () => ({ok: true, status: 200, headers: {get: () => null}, body: {},
    arrayBuffer: async () => { buffered++; return ab(Buffer.from(json)); }});
  await expectCode(gold.loadGoldSnapshot(noReader, watermark), 'GOLD_SNAPSHOT_NETWORK');
  assert.equal(buffered, 0);
  // a null body is an empty read (bounded), which then fails the contract
  const empty = async () => ({ok: true, status: 200, headers: {get: () => null}, body: null});
  await expectCode(gold.loadGoldSnapshot(empty, watermark), 'GOLD_SNAPSHOT_INVALID');
  // the 1,024-byte checksum bound holds on the streaming path too
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum + ' '.repeat(1024)}), watermark),
    'GOLD_SNAPSHOT_TOO_LARGE');
});

test('the reader is cancelled on timeout and on a stream error, and released after success', async () => {
  const reasons = [];
  const stalled = async () => ({ok: true, status: 200, headers: {get: () => null},
    body: new ReadableStream({pull() { return new Promise(() => {}); }, cancel(r) { reasons.push(r); }})});
  await expectCode(gold.loadGoldSnapshot(stalled, watermark, {timeoutMs: 20}), 'GOLD_SNAPSHOT_TIMEOUT');
  await new Promise(r => setTimeout(r, 5));
  assert.equal(reasons.length, 2);  // both assets' readers cancelled
  let errored = 0;
  const broken = async url => url.includes('.sha256') ? response(sum) : ({ok: true, status: 200, headers: {get: () => null},
    body: new ReadableStream({start(c) { c.enqueue(new Uint8Array(10)); }, pull(c) { errored++; c.error(new Error('reset')); }})});
  await expectCode(gold.loadGoldSnapshot(broken, watermark), 'GOLD_SNAPSHOT_NETWORK');
  assert.equal(errored, 1);
  const bodies = [];
  const tracked = async url => { const r = response(url.includes('.sha256') ? sum : json); bodies.push(r.body); return r; };
  await gold.loadGoldSnapshot(tracked, watermark);
  assert.equal(bodies.length, 2); assert.ok(bodies.every(b => !b.locked));  // releaseLock() after a full read
  // an error status never leaves the body open
  let cancelled = 0;
  const status = async () => ({ok: false, status: 503, headers: {get: () => null},
    body: new ReadableStream({cancel() { cancelled++; }})});
  await expectCode(gold.loadGoldSnapshot(status, watermark), 'GOLD_SNAPSHOT_HTTP');
  assert.equal(cancelled, 2);
});

test('the attempt deadline also covers the asynchronous SHA-256 verification', async () => {
  const subtle = globalThis.crypto.subtle, original = subtle.digest;
  let digests = 0;
  Object.defineProperty(subtle, 'digest', {configurable: true, writable: true,
    value: () => { digests++; return new Promise(() => {}); }});
  try {
    const s = sleeper();
    await expectCode(gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}), watermark,
      {timeoutMs: 30, sleep: s.sleep}), 'GOLD_SNAPSHOT_TIMEOUT');
    assert.equal(digests, 1); assert.equal(s.calls.length, 0);  // a timeout is never retried
  } finally { delete subtle.digest; if (subtle.digest !== original) subtle.digest = original; }
  assert.equal(gold.FETCH_TIMEOUT_MS, 15000); assert.equal(gold.CHECKSUM_RETRY_DELAY_MS, 1000);
});

test('redirects and network errors are NETWORK, distinct from HTTP and schema errors', async () => {
  await expectCode(gold.loadGoldSnapshot(async () => { throw new TypeError('redirect'); }), 'GOLD_SNAPSHOT_NETWORK');
  await expectCode(gold.loadGoldSnapshot(async () => ({...response(json), redirected: true})), 'GOLD_SNAPSHOT_NETWORK');
  await expectCode(gold.loadGoldSnapshot(async () => ({ok: false, status: 0, type: 'opaqueredirect', headers: {get: () => null}})), 'GOLD_SNAPSHOT_NETWORK');
});

test('asset URLs follow the GitHub Pages BASE_URL', async () => {
  globalThis.__BASE_URL__ = '/rome-mobility-intelligence/';
  try {
    const seen = [];
    await gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}, seen), watermark);
    assert.deepEqual(seen.sort(), ['/rome-mobility-intelligence/data/gold/observed.json', '/rome-mobility-intelligence/data/gold/observed.json.sha256']);
  } finally { delete globalThis.__BASE_URL__; }
});

// ==== H2 (#83) R-05 snapshot caching and tab navigation =====================================
async function mounted(fetchImpl, run) {
  const {JSDOM} = await import('jsdom'); const {act} = await import('react'); const {createRoot} = await import('react-dom/client');
  const dom = new JSDOM('<div id="app"></div>');
  globalThis.window = dom.window; globalThis.document = dom.window.document; globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const realFetch = globalThis.fetch, realNow = Date.now;
  globalThis.fetch = fetchImpl; Date.now = () => watermark + 3600e3;
  const root = createRoot(document.getElementById('app'));
  const click = async label => { const b = [...document.querySelectorAll('button')].find(x => x.textContent === label);
    assert.ok(b, `button ${label}`); await act(async () => { b.click(); await new Promise(r => setTimeout(r, 20)); }); };
  try {
    await act(async () => root.render(React.createElement(HistoricalAnalytics, {language: 'it'})));
    await run({click, act, text: () => document.getElementById('app').textContent, q: s => document.querySelector(s)});
  } finally {
    await act(async () => root.unmount()); globalThis.fetch = realFetch; Date.now = realNow; dom.window.close();
    delete globalThis.window; delete globalThis.document; delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  }
}

test('snapshot mode loads and verifies once; tabs reuse the four views in memory', async () => {
  let calls = 0;
  await mounted(async url => { calls++; return response(String(url).includes('.sha256') ? sum : json); }, async ({click, text, q}) => {
    await click('Carica aggregati Gold');
    assert.equal(calls, 2); assert.match(text(), /Osservazioni storiche/);
    assert.equal(q('[data-snapshot-status]').getAttribute('data-snapshot-status'), 'FRESH');
    for (const [tab, marker] of [['Linee', /Primi 20/], ['Fermate', /Primi 20/], ['Tempo', /Periodo per data di servizio/], ['Rete', /Osservazioni storiche/]]) {
      await click(tab);
      assert.match(text(), marker, tab);
      assert.doesNotMatch(text(), /non ancora richiesti/, tab);  // no idle state next to a freshness banner
      assert.ok(q('[data-snapshot-status]'), tab);
    }
    assert.equal(calls, 2);  // no refetch, no rehash
    await click('Ricarica snapshot Gold');  // explicit refresh
    assert.equal(calls, 4); assert.match(text(), /Osservazioni storiche/);
  });
});

test('changing tab while the snapshot is loading shows the selected tab when it arrives', async () => {
  let release; const gate = new Promise(r => { release = r; }); let calls = 0;
  await mounted(async url => { calls++; await gate; return response(String(url).includes('.sha256') ? sum : json); }, async ({click, act, text, q}) => {
    const {act: reactAct} = await import('react');
    const button = [...document.querySelectorAll('button')].find(b => b.textContent === 'Carica aggregati Gold');
    await reactAct(async () => { button.click(); });
    assert.match(text(), /Caricamento aggregati/); assert.equal(q('[data-snapshot-status]'), null);
    await click('Linee');
    assert.match(text(), /Caricamento aggregati/);
    await reactAct(async () => { release(); await new Promise(r => setTimeout(r, 30)); });
    assert.match(text(), /Primi 20/); assert.equal(calls, 2);
    void act;
  });
});

// ==== H2 (#83) error boundary in a real DOM =================================================
test('a view that throws while rendering is contained by the boundary; the page stays mounted', async () => {
  const {ViewBoundary} = await load('components/HistoricalAnalytics.js', '?source=snapshot');
  const {JSDOM} = await import('jsdom'); const {act} = await import('react'); const {createRoot} = await import('react-dom/client');
  const dom = new JSDOM('<div id="app"></div>');
  globalThis.window = dom.window; globalThis.document = dom.window.document; globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const realError = console.error; console.error = () => {};
  const root = createRoot(document.getElementById('app'));
  try {
    const loaded = await gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': sum}), watermark);
    const malformed = {...loaded.snapshot.views.temporal, heatmap: null};  // .find on null throws
    await act(async () => root.render(React.createElement('div', null,
      React.createElement('p', {id: 'sibling'}, 'other sections'),
      React.createElement(ViewBoundary, {language: 'it'}, React.createElement(ObservedAnalyticsContent, {data: malformed, language: 'it'})))));
    assert.equal(document.querySelector('[data-error-code]').getAttribute('data-error-code'), 'GOLD_VIEW_RENDER');
    assert.equal(document.getElementById('sibling').textContent, 'other sections');
  } finally {
    console.error = realError; await act(async () => root.unmount()); dom.window.close();
    delete globalThis.window; delete globalThis.document; delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  }
});

// ==== H2 (#83) R-06 Pages artifact: Gold assets match the configured source ===================
test('production build check: snapshot builds ship verified assets, live builds ship none', async () => {
  const {checkGoldAssets} = await import(pathToFileURL(join(root, 'scripts/check-production-build.mjs')).href);
  const dist = mkdtempSync(join(temporary, 'dist-'));
  // live build without assets: PASS (also the revocation case)
  assert.equal(checkGoldAssets(dist, undefined), 'live'); assert.equal(checkGoldAssets(dist, 'live'), 'live');
  // snapshot build requires both files, canonical and matching
  assert.throws(() => checkGoldAssets(dist, 'snapshot'), /Missing Gold asset/);
  mkdirSync(join(dist, 'data/gold'), {recursive: true});
  writeFileSync(join(dist, 'data/gold/observed.json'), json);
  assert.throws(() => checkGoldAssets(dist, 'snapshot'), /observed\.json\.sha256/);
  writeFileSync(join(dist, 'data/gold/observed.json.sha256'), sum.trim());
  assert.equal(checkGoldAssets(dist, 'snapshot'), 'snapshot');
  writeFileSync(join(dist, 'data/gold/observed.json.sha256'), sum.split('  ')[0]);
  assert.throws(() => checkGoldAssets(dist, 'snapshot'), /Non-canonical/);
  writeFileSync(join(dist, 'data/gold/observed.json.sha256'), `${'0'.repeat(64)}  observed.json\n`);
  assert.throws(() => checkGoldAssets(dist, 'snapshot'), /does not match/);
  // the same assets in a live build fail it: revocation must not keep serving a snapshot
  assert.throws(() => checkGoldAssets(dist, undefined), /Gold assets in a live build/);
  const stray = mkdtempSync(join(temporary, 'dist-'));
  mkdirSync(join(stray, 'assets/x'), {recursive: true}); writeFileSync(join(stray, 'assets/x/observed.json'), '{}');
  assert.throws(() => checkGoldAssets(stray, 'live'), /Gold assets in a live build/);
});
