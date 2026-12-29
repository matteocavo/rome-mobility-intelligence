import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, mkdtempSync, writeFileSync, rmSync, mkdirSync } from 'node:fs';
import { resolve, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';
import React from 'react';
import { createRoot } from 'react-dom/client';
import { act } from 'react';
import { JSDOM } from 'jsdom';
import { ageTone, classifyFreshness, formatSourceAge, AGE_OPERATIONAL_MAX_SECONDS, AGE_RETAINED_MAX_SECONDS }
  from '../src/api/freshness.js';

// Issue #106: the colour of the "Aggiornamento dati" counter follows the real
// source-feed age, whatever the origin (API or LKG). Badges are unchanged.
const COLORS = { operational: '#065F46', aging: '#9A3412', expired: '#8E001C', unavailable: '#6B7280' };

test('age bands: 4.5 h and 24 h boundaries belong to the lower band', () => {
  assert.equal(AGE_OPERATIONAL_MAX_SECONDS, 16200);
  assert.equal(AGE_RETAINED_MAX_SECONDS, 86400);
  for (const [age, tone] of [[0, 'operational'], [5280, 'operational'], [16200, 'operational'],
    [16200.001, 'aging'], [16201, 'aging'], [86400, 'aging'], [86400.001, 'expired'], [5e6, 'expired']]) {
    assert.equal(ageTone(age), tone, `age ${age}`);
  }
});

test('missing or invalid age is neutral', () => {
  for (const value of [NaN, Infinity, -Infinity, -1, undefined, null, '120']) {
    assert.equal(ageTone(value), 'unavailable', String(value));
  }
});

test('the same source age gives the same tone with API and LKG origin', () => {
  const watermark = '2026-12-26T05:49:14Z';
  const start = Date.parse(watermark);
  for (const age of [60, 5280, 16200, 16201, 86400, 86401]) {
    const api = classifyFreshness({ watermark, source: 'API', now: start + age * 1000 });
    const lkg = classifyFreshness({ watermark, source: 'LKG', now: start + age * 1000 });
    assert.equal(ageTone(api.ageSeconds), ageTone(lkg.ageSeconds), `age ${age}`);
  }
});

// Render the real HeroOverview (and DataFreshness, translations) from an isolated compiled copy.
async function renderHero(props) {
  const root = resolve('.');
  const dir = mkdtempSync(join(root, 'tests/.compiled-hero-'));
  mkdirSync(join(dir, 'components')); mkdirSync(join(dir, 'i18n'));
  const freshnessUrl = pathToFileURL(join(root, 'src/api/freshness.js')).href;
  const compile = (source, target) => {
    let code = ts.transpileModule(readFileSync(join(root, source), 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    code = code.replace(/from ['"]([^'"]+)['"]/g, (statement, specifier) => {
      if (specifier === '../api/freshness.js') return `from '${freshnessUrl}'`;
      if (specifier === '../i18n/translations') return `from '../i18n/translations.js'`;
      if (specifier === './DataFreshness') return `from './DataFreshness.js'`;
      if (specifier.startsWith('.')) throw new Error(`Unexpected dependency: ${specifier}`);
      return statement;
    });
    writeFileSync(join(dir, target), code);
  };
  compile('src/i18n/translations.ts', 'i18n/translations.js');
  compile('src/components/DataFreshness.tsx', 'components/DataFreshness.js');
  compile('src/components/HeroOverview.tsx', 'components/HeroOverview.js');
  const dom = new JSDOM('<div id="root"></div>', { url: 'https://rmi.test/' });
  globalThis.window = dom.window; globalThis.document = dom.window.document;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const { HeroOverview } = await import(pathToFileURL(join(dir, 'components/HeroOverview.js')).href);
  const { translations } = await import(pathToFileURL(join(dir, 'i18n/translations.js')).href);
  const reactRoot = createRoot(document.getElementById('root'));
  try {
    await act(async () => { reactRoot.render(React.createElement(HeroOverview, {
      predictionCount: 3937, majorCount: 10, medianDelaySeconds: 60, p90DelaySeconds: 300,
      sourceAgeSeconds: NaN, isFallback: false, isWaking: false, wakingMessage: '',
      t: translations.it, language: 'it', ...props })); });
    const counters = [...document.querySelectorAll('[data-age-tone]')];
    const badge = [...document.querySelectorAll('span')].find(node =>
      ['LIVE', 'DELAYED', 'STALE', 'UNAVAILABLE'].includes(node.textContent) && node.className.includes('text-[10px]'));
    return { counters: counters.map(node => ({ tone: node.dataset.ageTone, className: node.className, text: node.textContent })),
      badge: badge && { text: badge.textContent, className: badge.className }, text: document.body.textContent };
  } finally {
    await act(async () => reactRoot.unmount());
    dom.window.close(); delete globalThis.window; delete globalThis.document; delete globalThis.IS_REACT_ACT_ENVIRONMENT;
    rmSync(dir, { recursive: true, force: true });
  }
}

test('only the data-update counter is coloured, with the band colour and unchanged badge', async () => {
  const watermark = '2026-12-26T05:49:14Z';
  const start = Date.parse(watermark);
  const cases = [
    [5280, 'API', 'operational', 'DELAYED'],
    [5280, 'LKG', 'operational', 'STALE'],
    [16200, 'API', 'operational', 'DELAYED'],
    [16201, 'API', 'aging', 'STALE'],
    [86400, 'LKG', 'aging', 'STALE'],
    [86401, 'API', 'expired', 'STALE'],
    [86401, 'LKG', 'expired', 'STALE'],
  ];
  for (const [age, source, tone, status] of cases) {
    const freshness = classifyFreshness({ watermark, source, now: start + age * 1000 });
    assert.equal(freshness.status, status, `classification unchanged at ${age} s ${source}`);
    const view = await renderHero({ freshness, dataSource: source, sourceWatermark: watermark });
    assert.equal(view.counters.length, 1);
    assert.equal(view.counters[0].tone, tone, `${age} s ${source}`);
    assert.ok(view.counters[0].className.includes(`text-[${COLORS[tone]}]`), view.counters[0].className);
    assert.ok(!view.counters[0].className.includes('text-[#111827]'));
    assert.equal(view.badge.text, status);
  }
});

test('unavailable age shows a neutral dash and the UNAVAILABLE badge', async () => {
  const view = await renderHero({ freshness: { status: 'UNAVAILABLE', ageSeconds: NaN }, dataSource: null });
  assert.deepEqual(view.counters.map(c => [c.tone, c.text]), [['unavailable', '—']]);
  assert.ok(view.counters[0].className.includes(`text-[${COLORS.unavailable}]`));
  assert.equal(view.badge.text, 'UNAVAILABLE');
});

test('source age by duration: minutes, hours, then days (IT/EN)', () => {
  assert.equal(formatSourceAge(0,'it'),'0m 0s');
  assert.equal(formatSourceAge(3599,'it'),'59m 59s');
  assert.equal(formatSourceAge(3600,'it'),'1h 0m');
  assert.equal(formatSourceAge(5280.9,'it'),'1h 28m');
  assert.equal(formatSourceAge(86399,'en'),'23h 59m');
  assert.equal(formatSourceAge(86400,'it'),'1 g 0 h');
  assert.equal(formatSourceAge(86537*60+48,'it'),'60 g 2 h');
  assert.equal(formatSourceAge(86537*60+48,'en'),'60 d 2 h');
  for (const value of [NaN, Infinity, undefined]) assert.equal(formatSourceAge(value,'it'),'—');
});

test('archive data: the hero never calls them current and the counter uses days', async () => {
  const watermark = '2026-10-30T07:47:16Z';
  const freshness = classifyFreshness({ watermark, source: 'LKG', now: Date.parse(watermark) + (86537*60+48) * 1000 });
  const archived = await renderHero({ freshness, dataSource: 'LKG', sourceWatermark: watermark, historical: true });
  assert.equal(archived.counters[0].text, '60 g 2 h');
  assert.match(archived.text, /Snapshot storico dei dati di mobilità analizzati dal sistema: non descrive la situazione attuale\./);
  assert.match(archived.text, /Popolazione dello snapshot storico/);
  assert.doesNotMatch(archived.text, /Stato corrente|Popolazione dello snapshot(?! storico)/);
  const live = await renderHero({ freshness: classifyFreshness({ watermark, source: 'API', now: Date.parse(watermark) + 600e3 }), dataSource: 'API', sourceWatermark: watermark });
  assert.match(live.text, /Stato corrente dei dati di mobilità/);assert.equal(live.counters[0].text, '10m 0s');
});
