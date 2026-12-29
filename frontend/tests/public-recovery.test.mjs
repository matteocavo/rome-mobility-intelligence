// Recovery of the public scoring reads: one bounded retry, Retry-After, browser
// timeout before the backend finishes, cancellation, progress counter, and
// sanitized failure classes. Deterministic: no real timers or network.
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs';
import { dirname, resolve, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

const root = resolve('.');
const temporary = mkdtempSync(join(root, 'tests/.compiled-recovery-'));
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
const client = await import(pathToFileURL(join(temporary,'api/client.js')));
const {publicGet, PublicApiError, parseRetryAfter, retryPlan, isCacheOnlyResult} = client;
after(() => rmSync(temporary, {recursive:true, force:true}));

const REQUEST_TIMEOUTS = [15000, 45000, 50000]; // 15 s is also the cache-only re-read timeout
// Fake clock: retry waits fire on the microtask queue; request timeouts fire
// only when `fireTimeouts` says so. Every scheduled delay is recorded.
function harness({fireTimeouts = () => false, fireWaits = () => true} = {}) {
  const saved = {setTimeout:globalThis.setTimeout, clearTimeout:globalThis.clearTimeout, fetch:globalThis.fetch,
    setInterval:globalThis.setInterval, clearInterval:globalThis.clearInterval};
  const delays = [], cleared = new Set(), fired = new Set(), urls = []; let next = 1;
  globalThis.setTimeout = (fn, ms) => {
    const id = next++; delays.push(ms);
    const fire = REQUEST_TIMEOUTS.includes(ms) ? fireTimeouts(ms) : fireWaits(ms);
    if (fire) queueMicrotask(() => { if (!cleared.has(id)) { fired.add(id); fn(); } });
    return id;
  };
  globalThis.clearTimeout = id => { cleared.add(id); };
  // Every timer created was either cleared or already fired: nothing left behind.
  const pending = () => Array.from({length: next - 1}, (_, i) => i + 1).filter(id => !cleared.has(id) && !fired.has(id));
  return {delays, urls, pending, restore() { Object.assign(globalThis, saved); }};
}
// A fetch that only settles when aborted, like a request the backend has not answered yet.
const hanging = (_url, {signal}) => new Promise((_, reject) =>
  signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), {once:true}));
const status = (code, headers = {}) => new Response('PRIVATE BODY detail', {status:code, headers});

test('Retry-After parsing accepts only delta-seconds and keeps over-budget values visible', () => {
  assert.equal(parseRetryAfter('7'), 7000);
  assert.equal(parseRetryAfter(' 12 '), 12000);
  assert.equal(parseRetryAfter('999'), 999000, 'not silently shortened');
  for (const bad of [null, '', '0', '-5', '1.5', 'abc', '12s', 'Wed, 21 Oct 2026 07:28:00 GMT', '99999']) {
    assert.equal(parseRetryAfter(bad), null, String(bad));
  }
});

test('retry plan: valid header within budget, fallback, over budget, gateway, timeout and history', () => {
  const err = (failure, retryAfterMs = null, transient = true) => new PublicApiError('unavailable', transient, failure, retryAfterMs);
  for (const path of ['/public/summary', '/public/predictions/current']) {
    assert.deepEqual(retryPlan(path, err('unavailable', 7000)), {delay:7000, cacheOnly:true});
    assert.deepEqual(retryPlan(path, err('unavailable', 60000)), {delay:30000, cacheOnly:true}, 'budget is inclusive, wait capped at 30 s');
    assert.deepEqual(retryPlan(path, err('unavailable', 61000)), {delay:10000, cacheOnly:true, pollUntilMs:61000}, 'over budget: build in progress, bounded cache-only polling');
    assert.deepEqual(retryPlan(path, err('dependency_timeout', 150000)), {delay:10000, cacheOnly:true, pollUntilMs:150000});
    assert.deepEqual(retryPlan(path, err('unavailable', 900000)), {delay:10000, cacheOnly:true, pollUntilMs:150000}, 'capped at the 150 s refresh budget');
    assert.deepEqual(retryPlan(path, err('unavailable')), {delay:30000, cacheOnly:true}, 'missing/invalid header');
    assert.deepEqual(retryPlan(path, err('dependency_timeout')), {delay:30000, cacheOnly:true});
    assert.deepEqual(retryPlan(path, err('gateway')), {delay:10000, cacheOnly:true});
    assert.deepEqual(retryPlan(path, err('timeout', null, false)), {delay:10000, cacheOnly:true});
    for (const failure of ['network', 'aborted', 'rate_limited']) assert.equal(retryPlan(path, err(failure, 5000, false)), null);
  }
  for (const path of ['/public/predictions/history', '/public/predictions/history/aggregate']) {
    assert.deepEqual(retryPlan(path, err('unavailable', 40000)), {delay:1500, cacheOnly:false}, 'history ignores the header');
    assert.deepEqual(retryPlan(path, err('gateway')), {delay:1500, cacheOnly:false});
    assert.equal(retryPlan(path, err('timeout', null, false)), null);
  }
  for (const path of ['/public/routes', '/public/status', '/public/predictions/current/aggregate']) assert.equal(retryPlan(path, err('unavailable', 5000)), null);
});

const recorder = (h, responder) => { let calls = 0;
  globalThis.fetch = (url, options) => { h.urls.push(url); return responder(++calls, url, options); };
  return () => calls; };

test('503 with Retry-After waits exactly that long, re-reads once cache-only, and recovers', async () => {
  const h = harness();
  const calls = recorder(h, n => Promise.resolve(n === 1 ? status(503, {'Retry-After':'7'}) : Response.json({ok:true})));
  try {
    assert.deepEqual(await publicGet('/public/summary'), {ok:true});
    assert.equal(calls(), 2); assert.ok(h.delays.includes(7000)); assert.ok(!h.delays.includes(30000));
    assert.doesNotMatch(h.urls[0], /cache=/); assert.match(h.urls[1], /\/public\/summary\?cache=only$/);
    assert.ok(h.delays.includes(15000), 'cache-only re-read has the short timeout');
    assert.deepEqual(h.pending(), [], 'no residual timers');
  } finally { h.restore(); }
});

test('current re-read keeps page and filters and only adds cache=only', async () => {
  const h = harness();
  recorder(h, n => Promise.resolve(n === 1 ? status(504, {'Retry-After':'3'}) : Response.json({ok:true})));
  try {
    await publicGet('/public/predictions/current', new URLSearchParams({page:'2', page_size:'20', route:'64'}));
    assert.match(h.urls[1], /page=2&page_size=20&route=64&cache=only$/);
  } finally { h.restore(); }
});

test('missing or invalid Retry-After falls back to 31 s, cache-only', async () => {
  for (const headers of [{}, {'Retry-After':'abc'}, {'Retry-After':'0'}, {'Retry-After':'Wed, 21 Oct 2026 07:28:00 GMT'}]) {
    const h = harness();
    const calls = recorder(h, n => Promise.resolve(n === 1 ? status(504, headers) : Response.json({ok:true})));
    try {
      assert.deepEqual(await publicGet('/public/predictions/current'), {ok:true});
      assert.equal(calls(), 2); assert.ok(h.delays.includes(30000), JSON.stringify(headers));
      assert.match(h.urls[1], /cache=only/);
    } finally { h.restore(); }
  }
});

test('Retry-After above the 60 s budget: cache-only polls every 10 s until the build is ready', async () => {
  const h = harness();
  const calls = recorder(h, n => Promise.resolve(n < 4 ? status(503, {'Retry-After': String(120 - n * 10)}) : Response.json({ok:'built'})));
  try {
    assert.deepEqual(await publicGet('/public/summary'), {ok:'built'});
    assert.equal(calls(), 4);
    assert.doesNotMatch(h.urls[0], /cache=/);
    for (const url of h.urls.slice(1)) assert.match(url, /\/public\/summary\?cache=only$/, 'every poll is cache-only');
    assert.equal(h.delays.filter(ms => ms === 10000).length, 3);
    assert.deepEqual(h.pending(), [], 'no residual timers');
  } finally { h.restore(); }
});

test('build polling stops at the Retry-After budget (max 150 s) and never on a non-transient error', async () => {
  for (const [value, polls] of [['61', 6], ['150', 15], ['900', 15]]) {
    const h = harness();
    const calls = recorder(h, () => Promise.resolve(status(503, {'Retry-After':value})));
    try {
      await assert.rejects(publicGet('/public/summary'), e => e.failure === 'unavailable');
      assert.equal(calls(), 1 + polls, value);
      assert.deepEqual(h.pending(), []);
    } finally { h.restore(); }
  }
  const h = harness();
  const calls = recorder(h, n => Promise.resolve(n === 1 ? status(503, {'Retry-After':'120'}) : status(422)));
  try {
    await assert.rejects(publicGet('/public/summary'), e => e.failure === 'http_error');
    assert.equal(calls(), 2, 'an older backend ends the wait at once');
  } finally { h.restore(); }
});

test('cancellation during build polling sends no further request', async () => {
  const h = harness({fireWaits: ms => ms !== 10000 || h.delays.filter(d => d === 10000).length < 2});
  const controller = new AbortController();
  const calls = recorder(h, () => Promise.resolve(status(503, {'Retry-After':'120'})));
  try {
    const read = publicGet('/public/summary', undefined, undefined, false, {signal: controller.signal});
    await new Promise(r => globalThis.queueMicrotask ? setImmediate(r) : r());
    controller.abort();
    await assert.rejects(read, e => e.failure === 'aborted');
    assert.equal(calls(), 2);
  } finally { h.restore(); }
});

test('prefer: first read sends cache=prefer and an older backend (422) is read again normally', async () => {
  let h = harness();
  recorder(h, () => Promise.resolve(Response.json({ok:'retained'})));
  try {
    assert.deepEqual(await publicGet('/public/summary', undefined, undefined, false, {prefer:true}), {ok:'retained'});
    assert.match(h.urls[0], /\/public\/summary\?cache=prefer$/);
  } finally { h.restore(); }
  h = harness();
  const calls = recorder(h, n => Promise.resolve(n === 1 ? status(422) : Response.json({ok:'live'})));
  try {
    assert.deepEqual(await publicGet('/public/predictions/current', new URLSearchParams({page:'1'}), undefined, false, {prefer:true}), {ok:'live'});
    assert.equal(calls(), 2); assert.match(h.urls[0], /page=1&cache=prefer$/); assert.doesNotMatch(h.urls[1], /cache=/);
  } finally { h.restore(); }
  h = harness();
  recorder(h, () => Promise.resolve(Response.json({ok:true})));
  try {
    await publicGet('/public/routes', undefined, undefined, false, {prefer:true});
    assert.doesNotMatch(h.urls[0], /cache=/, 'non-scoring routes never carry the parameter');
  } finally { h.restore(); }
});

test('a second failure is never retried again, even with a valid Retry-After', async () => {
  const h = harness();
  const calls = recorder(h, () => Promise.resolve(status(503, {'Retry-After':'5'})));
  try {
    await assert.rejects(publicGet('/public/summary'), e => e.kind === 'unavailable');
    assert.equal(calls(), 2);
  } finally { h.restore(); }
});

test('an older backend that rejects cache=only (422) ends the read: no further request', async () => {
  const h = harness();
  const calls = recorder(h, n => Promise.resolve(n === 1 ? status(503) : status(422)));
  try {
    await assert.rejects(publicGet('/public/summary'), e => e.failure === 'http_error');
    assert.equal(calls(), 2);
  } finally { h.restore(); }
});

test('gateway 502 gets one cache-only re-read; history keeps 1.5 s and ignores Retry-After', async () => {
  let h = harness();
  recorder(h, n => Promise.resolve(n === 1 ? status(502) : Response.json({ok:true})));
  try {
    await publicGet('/public/summary');
    assert.ok(h.delays.includes(10000)); assert.match(h.urls[1], /cache=only/); assert.ok(h.delays.includes(15000));
  } finally { h.restore(); }
  h = harness();
  recorder(h, n => Promise.resolve(n === 1 ? status(503, {'Retry-After':'40'}) : Response.json({ok:true})));
  try {
    await publicGet('/public/predictions/history');
    assert.ok(h.delays.includes(1500)); assert.ok(!h.delays.includes(40000)); assert.doesNotMatch(h.urls[1], /cache=/);
  } finally { h.restore(); }
});

test('browser timeout before the backend finishes: one cache-only re-read gets the completed cache', async () => {
  const h = harness({fireTimeouts: ms => ms === 50000});
  const calls = recorder(h, (n, url, options) => n === 1 ? hanging(url, options) : Promise.resolve(Response.json({ok:'cached'})));
  try {
    assert.deepEqual(await publicGet('/public/summary'), {ok:'cached'});
    assert.equal(calls(), 2); assert.ok(h.delays.includes(10000)); assert.match(h.urls[1], /cache=only/);
    assert.ok(h.delays.includes(15000)); assert.ok(!h.delays.includes(45000));
  } finally { h.restore(); }
});

test('browser timeout while the backend is still refreshing: the cache-only 503 ends the read', async () => {
  const h = harness({fireTimeouts: ms => ms === 50000});
  const calls = recorder(h, (n, url, options) => n === 1 ? hanging(url, options) : Promise.resolve(status(503, {'Retry-After':'40'})));
  try {
    await assert.rejects(publicGet('/public/predictions/current'), e => e.failure === 'unavailable' && e.retryAfterMs === 40000);
    assert.equal(calls(), 2);
  } finally { h.restore(); }
});

test('a second timeout, a history timeout and plain network errors are not retried', async () => {
  let h = harness({fireTimeouts: () => true}); let calls = 0;
  globalThis.fetch = (url, options) => { calls++; return hanging(url, options); };
  try {
    await assert.rejects(publicGet('/public/summary'), e => e.failure === 'timeout');
    assert.equal(calls, 2);
    calls = 0;
    await assert.rejects(publicGet('/public/predictions/history'), e => e.failure === 'timeout');
    assert.equal(calls, 1);
  } finally { h.restore(); }
  h = harness(); calls = 0;
  globalThis.fetch = async () => { calls++; throw new TypeError('PRIVATE socket hang up 10.0.0.1'); };
  try {
    await assert.rejects(publicGet('/public/summary'), e => e.failure === 'network' && !/PRIVATE|10\.0/.test(String(e) + e.stack?.split('\n')[0]));
    assert.equal(calls, 1);
  } finally { h.restore(); }
});

test('cancellation during the retry wait sends no second request', async () => {
  const h = harness({fireWaits: () => false}); let calls = 0;
  globalThis.fetch = async () => { calls++; return status(503, {'Retry-After':'20'}); };
  const controller = new AbortController();
  try {
    const read = publicGet('/public/summary', undefined, undefined, false, {signal:controller.signal});
    await new Promise(r => setImmediate(r));
    controller.abort();
    await assert.rejects(read, e => e.failure === 'aborted');
    assert.equal(calls, 1);
    assert.deepEqual(h.pending(), [], 'the cancelled wait timer is cleared');
  } finally { h.restore(); }
});

test('cancellation during the request is classified aborted, not timeout, and never retried', async () => {
  const h = harness(); let calls = 0;
  globalThis.fetch = (url, options) => { calls++; return hanging(url, options); };
  const controller = new AbortController();
  try {
    const read = publicGet('/public/summary', undefined, undefined, false, {signal:controller.signal});
    controller.abort();
    await assert.rejects(read, e => e.failure === 'aborted');
    assert.equal(calls, 1);
    await assert.rejects(publicGet('/public/summary', undefined, undefined, false, {signal:controller.signal}), e => e.failure === 'aborted');
    assert.equal(calls, 1, 'an already-aborted signal sends nothing');
  } finally { h.restore(); }
});

test('a caller signal opts out of coalescing; unsignalled reads still share one request', async () => {
  const h = harness(); let calls = 0; const finish = [];
  globalThis.fetch = () => { calls++; return new Promise(r => finish.push(r)); };
  try {
    const a = publicGet('/public/summary'), b = publicGet('/public/summary');
    const c = publicGet('/public/summary', undefined, undefined, false, {signal:new AbortController().signal});
    assert.equal(calls, 2);
    finish.forEach(r => r(Response.json({ok:true})));
    await Promise.all([a, b, c]);
  } finally { h.restore(); }
});

test('progress counter advances every second across both attempts and stops afterwards', async () => {
  const h = harness({fireWaits: ms => ms !== 1000});
  const savedNow = Date.now; let now = 1_000_000; Date.now = () => now;
  let tick; let intervals = 0, clearedIntervals = 0;
  globalThis.setInterval = (fn, ms) => { assert.equal(ms, 1000); intervals++; tick = fn; return 99; };
  globalThis.clearInterval = id => { if (id === 99) clearedIntervals++; };
  const seen = []; let release;
  globalThis.fetch = () => new Promise(r => { release = r; });
  try {
    const read = publicGet('/public/summary', undefined, (message, seconds) => seen.push([message, seconds]));
    for (const step of [1000, 1000, 29000]) { now += step; tick(); }
    release(Response.json({ok:true}));
    await read;
    assert.deepEqual(seen.map(([, s]) => s), [0, 1, 2, 31]);
    assert.equal(seen[0][0], 'Waking data service…'); assert.equal(seen.at(-1)[0], 'Connecting to the latest mobility data…');
    assert.equal(intervals, 1); assert.equal(clearedIntervals, 1);
  } finally { Date.now = savedNow; h.restore(); }
});

test('failure classes are fixed labels: no status text, body, header or network detail', async () => {
  const cases = [
    [() => status(429, {'Retry-After':'5'}), 'rate_limited'],
    [() => status(401), 'http_error'],
    [() => status(502), 'gateway'],
    [() => new Response('PRIVATE', {status:200, headers:{'content-type':'text/html'}}), 'invalid_response'],
  ];
  for (const [make, expected] of cases) {
    const h = harness({fireWaits: () => true}); globalThis.fetch = async () => make();
    try {
      await assert.rejects(publicGet('/public/routes'), e => {
        assert.equal(e.failure, expected); assert.ok(['unavailable', 'response'].includes(e.message));
        assert.doesNotMatch(JSON.stringify({...e, message:e.message}), /PRIVATE|BODY|detail/);
        return true;
      });
    } finally { h.restore(); }
  }
});

test('a recovered response is marked cache-only; an organic one is not', async () => {
  let h = harness();
  recorder(h, n => Promise.resolve(n === 1 ? status(503, {'Retry-After':'2'}) : Response.json({ok:'retained'})));
  try { assert.equal(isCacheOnlyResult(await publicGet('/public/summary')), true); } finally { h.restore(); }
  h = harness();
  recorder(h, () => Promise.resolve(Response.json({ok:'organic'})));
  try { assert.equal(isCacheOnlyResult(await publicGet('/public/summary')), false); } finally { h.restore(); }
  h = harness();
  recorder(h, n => Promise.resolve(n === 1 ? status(502) : Response.json({ok:'gateway'})));
  try { assert.equal(isCacheOnlyResult(await publicGet('/public/summary')), true, '502 re-read is cache-only'); } finally { h.restore(); }
});

test('dependent reads with cacheOnly send cache=only first, use the short timeout and never retry', async () => {
  for (const [path, query] of [['/public/predictions/current', new URLSearchParams({page:'1', page_size:'20', sort:'risk_desc'})],
    ['/public/predictions/current/aggregate', new URLSearchParams()]]) {
    const h = harness(); const calls = recorder(h, () => Promise.resolve(status(503, {'Retry-After':'2'})));
    try {
      await assert.rejects(publicGet(path, query, undefined, false, {cacheOnly:true}), e => e.failure === 'unavailable');
      assert.equal(calls(), 1, path); assert.match(h.urls[0], /cache=only$/);
      assert.ok(h.delays.includes(15000)); assert.ok(!h.delays.includes(50000));
    } finally { h.restore(); }
  }
  const h = harness(); const calls = recorder(h, () => Promise.resolve(Response.json({ok:true})));
  try {
    await assert.rejects(publicGet('/public/predictions/history', undefined, undefined, false, {cacheOnly:true}), e => e.kind === 'query');
    assert.equal(calls(), 0, 'history has no cache-only path');
  } finally { h.restore(); }
});

test('idle proof: only the application 503 body is recognised, never a proxy page or another JSON body', async () => {
  const cases = [
    [Response.json({detail:'Current scoring summary temporarily unavailable'}, {status:503}), true],
    [Response.json({detail:'Public data temporarily unavailable'}, {status:503}), true],
    [Response.json({detail:'Current scoring summary temporarily unavailable'}, {status:503, headers:{'Retry-After':'20'}}), true],
    [new Response('<html>Service Unavailable</html>', {status:503, headers:{'content-type':'text/html'}}), false],
    [Response.json({detail:'Service Unavailable'}, {status:503}), false],
    [Response.json({detail:'Current scoring summary temporarily unavailable', extra:1}, {status:503}), false],
    [new Response('x'.repeat(5000), {status:503, headers:{'content-type':'application/json'}}), false],
    [Response.json({detail:'Current scoring summary temporarily unavailable'}, {status:502}), false],
  ];
  for (const [response, expected] of cases) {
    const h = harness(); recorder(h, () => Promise.resolve(response));
    try {
      await assert.rejects(publicGet('/public/summary', undefined, undefined, false, {cacheOnly:true}),
        e => e instanceof PublicApiError && e.appUnavailable === expected);
    } finally { h.restore(); }
  }
});
