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
      }).outputText.replaceAll('import.meta.env', "({DEV:false,VITE_GOLD_SOURCE:globalThis.__GOLD_SOURCE__??'snapshot'})");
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
const load = file => import(pathToFileURL(join(temporary,file)));
const gold = await load('api/goldSnapshot.js');
const {SnapshotStatusBanner, ObservedAnalyticsContent, HistoricalAnalytics} = await load('components/HistoricalAnalytics.js');
after(() => rmSync(temporary, {recursive:true, force:true}));
const fx = name => readFileSync(join(root, 'tests/fixtures/gold', name));
const ab = buf => buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
const json = fx('observed.json'), sum = fx('observed.json.sha256').toString('utf8');
const watermark = Date.parse('2026-12-03T12:29:37Z');
const response = (body, status = 200) => ({ok: status < 200 || status > 299 ? false : true, status,
  headers: {get: () => null}, arrayBuffer: async () => ab(Buffer.from(body))});
const serve = (files, seen = []) => async (url) => { seen.push(url); const name = url.split('/').pop();
  if (!(name in files)) return response('', 404); return files[name] instanceof Error ? Promise.reject(files[name]) : response(files[name]); };
const expectCode = async (promise, code) => { await assert.rejects(promise, e => e.code === code); };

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
  assert.equal(at(-5).ageSeconds, 0);
});

test('missing, network and invalid snapshots map to distinct structured codes', async () => {
  await expectCode(gold.loadGoldSnapshot(serve({})), 'GOLD_SNAPSHOT_MISSING');
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': new Error('offline'), 'observed.json.sha256': sum})), 'GOLD_SNAPSHOT_NETWORK');
  await expectCode(gold.loadGoldSnapshot(async () => response('', 500)), 'GOLD_SNAPSHOT_NETWORK');
  const tampered = Buffer.from(json.toString('utf8').replace('Line', 'Lina'));
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': tampered, 'observed.json.sha256': sum})), 'GOLD_SNAPSHOT_INVALID');
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': json, 'observed.json.sha256': 'zz'})), 'GOLD_SNAPSHOT_INVALID');
  await expectCode(gold.loadGoldSnapshot(serve({'observed.json': Buffer.alloc(1_000_001, 32), 'observed.json.sha256': sum})), 'GOLD_SNAPSHOT_INVALID');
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

test('component defaults to the static snapshot and keeps custom dates visibly disabled', () => {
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
