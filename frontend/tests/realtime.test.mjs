import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs';
import { dirname, resolve, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';
const root = resolve('.');
const temporary = mkdtempSync(join(root, 'tests/.compiled-rt-'));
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
for (const rel of ['api/snapshotSchema.js','data/snapshot.json']) { const src=join(root,'src',rel); const dst=join(temporary,rel); mkdirSync(dirname(dst),{recursive:true}); writeFileSync(dst,readFileSync(src)); }
const {api, parseRealtime, PublicApiError} = await import(pathToFileURL(join(temporary,'api/client.js')));
const {realtimeText, REALTIME_ATTRIBUTION} = await import(pathToFileURL(join(temporary,'realtime/strings.js')));
after(() => rmSync(temporary, {recursive:true, force:true}));
const payload = (over = {}) => ({source_kind:'gtfs-realtime-vehicle-positions', state:'fresh', stale:false,
  fetched_at:'2026-01-01T10:00:00Z', feed_timestamp:'2026-01-01T09:59:40Z', age_seconds:20, total_vehicles:2,
  returned_vehicles:2, route_ids:['64','8'], vehicles:[
    {id:'a', route_id:'64', trip_id:'t1', lat:41.9, lon:12.5, bearing:90, speed_mps:5, timestamp:'2026-01-01T09:59:40Z'},
    {id:'b', route_id:null, trip_id:null, lat:41.8, lon:12.4, bearing:null, speed_mps:null, timestamp:null}], ...over});
test('parses a valid realtime snapshot', () => {
  const s = parseRealtime(payload());
  assert.equal(s.state, 'fresh'); assert.equal(s.vehicles.length, 2);
  assert.equal(s.vehicles[1].route_id, null); assert.equal(s.fetched_at, Date.parse('2026-01-01T10:00:00Z') / 1000);
});
test('rejects malformed realtime payloads', () => {
  for (const bad of [payload({source_kind:'other'}), payload({state:'weird'}), payload({vehicles:'x'}),
    payload({vehicles:[{id:'a', lat:999, lon:12}]}), payload({fetched_at:'nope'}), payload({total_vehicles:1.5})])
    assert.throws(() => parseRealtime(bad), PublicApiError);
});
test('route filter is validated before any request', async () => {
  await assert.rejects(api.getRealtimeVehicles('a b&x=1'), PublicApiError);
});
test('attribution and non-licence disclaimer are present in both languages', () => {
  assert.equal(REALTIME_ATTRIBUTION, 'Roma Servizi per la Mobilità');
  for (const l of ['it', 'en']) assert.match(realtimeText(l).disclaimer, /non verificata|not verified/);
});
