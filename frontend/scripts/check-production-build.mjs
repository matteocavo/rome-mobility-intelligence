/** Validate the actual Pages artifact, not just the source Vite config. */
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFileSync,readdirSync,existsSync,statSync} from 'node:fs';
import {resolve,join} from 'node:path';
import {fileURLToPath} from 'node:url';

/**
 * Gold assets in the artifact must match the configured source:
 * - VITE_GOLD_SOURCE=snapshot: observed.json + observed.json.sha256 present, canonical and matching;
 * - any other value (live): no Gold asset at all. This is what makes revocation effective: a
 *   live build must never ship a snapshot left in the build tree.
 */
export function checkGoldAssets(dist, source) {
  const dir = join(dist, 'data', 'gold');
  const files = ['observed.json', 'observed.json.sha256'];
  if (source === 'snapshot') {
    for (const file of files) assert.ok(existsSync(join(dir, file)) && statSync(join(dir, file)).isFile(), `Missing Gold asset: ${file}`);
    const data = readFileSync(join(dir, 'observed.json'));
    const line = /^([0-9a-f]{64}) {2}observed\.json\n?$/.exec(readFileSync(join(dir, 'observed.json.sha256'), 'utf8'));
    assert.ok(line, 'Non-canonical Gold checksum file');
    assert.equal(createHash('sha256').update(data).digest('hex'), line[1], 'Gold checksum does not match observed.json');
    assert.ok(data.byteLength <= 1_000_000, 'Gold snapshot over 1 MB');
    return 'snapshot';
  }
  const leaked = [];
  const walk = folder => { for (const entry of readdirSync(folder, {withFileTypes: true})) {
    const path = join(folder, entry.name);
    if (entry.isDirectory()) walk(path); else if (/^observed\.json(\.sha256)?$/.test(entry.name)) leaked.push(path);
  } };
  walk(dist);
  assert.ok(!existsSync(dir) && leaked.length === 0, `Gold assets in a live build: ${leaked.join(', ') || dir}`);
  return 'live';
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main();

function main() {
const root=resolve('dist');
const base='/rome-mobility-intelligence/';
const html=readFileSync(join(root,'index.html'),'utf8');
const urls=[...html.matchAll(/(?:src|href)="([^"#]+)"/g)].map(match=>match[1]);
const local=urls.filter(url=>!url.startsWith('https://')&&!url.startsWith('data:'));
assert.ok(local.length>=2,'Missing production JS/CSS');
for(const url of local){
  assert.ok(url.startsWith(base),`Invalid asset base: ${url}`);
  assert.ok(existsSync(join(root,url.slice(base.length))),'Missing local asset');
}
const files=readdirSync(join(root,'assets'));
for(const file of files.filter(name=>name.endsWith('.css'))){
  const css=readFileSync(join(root,'assets',file),'utf8');
  for(const match of css.matchAll(/url\(["']?([^"')]+)["']?\)/g)){
    const url=match[1];
    if(url.startsWith('data:')||url.startsWith('https://')||url.startsWith('#'))continue;
    const resolved=new URL(url,`https://matteocavo.github.io${base}assets/${file}`).pathname;
    assert.ok(resolved.startsWith(base),'CSS asset escapes Pages base');
    assert.ok(existsSync(join(root,decodeURIComponent(resolved.slice(base.length)))),'Missing CSS/Leaflet asset');
  }
}
assert.ok(!files.some(file=>file.endsWith('.map')),'Source maps must not be published');
const js=files.filter(file=>file.endsWith('.js')).map(file=>readFileSync(join(root,'assets',file),'utf8')).join('\n');
assert.ok(js.includes('https://rome-mobility-intelligence-matteocavo.onrender.com'));
for(const forbidden of ['RMI_SERVICE_API_KEY','DATABRICKS_CLIENT_SECRET','DATABASE_URL',
  'pipeline.joblib','/predictions/current/persist'])assert.ok(!js.includes(forbidden),`Forbidden production reference: ${forbidden}`);
assert.ok(!/gh[pousr]_[A-Za-z0-9]{30,}|dapi[a-f0-9]{32,}|-----BEGIN [A-Z ]*PRIVATE KEY-----/.test(js),'Potential secret in artifact');
assert.ok(!html.includes('/src/main.tsx'),'Uncompiled entry point');
const gold=checkGoldAssets(root,process.env.VITE_GOLD_SOURCE);
console.log(`Pages artifact PASS: ${base}; ${files.length} assets; fixed public API origin; no source maps/mocks/private routes; Gold source ${gold}`);
}
