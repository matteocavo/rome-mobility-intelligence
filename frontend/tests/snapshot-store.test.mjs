import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {readSnapshot,writeSnapshot,SNAPSHOT_KEY,MAX_SNAPSHOT_BYTES,chooseSnapshot,CLOCK_SKEW_MS} from '../src/api/snapshotStore.js';
const bundled=JSON.parse(readFileSync('src/data/snapshot.json','utf8'));
function fixture() {
 const raw=structuredClone(bundled), now=new Date().toISOString(), feed=new Date(Date.now()-3600000).toISOString();
 raw.summary.source_watermark=raw.current.source_watermark=feed;
 raw.summary.query_generated_at=raw.current.population_generated_at=now;
 raw.current.query_generated_at=now;
 raw.current.items.forEach(r=>{r.source_watermark=feed;r.prediction_generated_at=now;});
 return {...raw,capturedAt:now};
}
function storage() { const values=new Map(); return {getItem:k=>values.get(k),setItem:(k,v)=>values.set(k,v)}; }
test('validated public snapshot survives restart without changing source/generation/acquisition',()=>{
 const x=fixture(),s=storage();assert.equal(writeSnapshot(s,x.summary,x.current,x.capturedAt),true);
 const saved=readSnapshot(s);assert.equal(saved.summary.source_watermark,x.summary.source_watermark);
 assert.equal(saved.capturedAt,x.capturedAt);assert.equal(saved.current.population_generated_at,x.current.population_generated_at);
});
test('no credentials, raw features, history or extra metadata are stored',()=>{
 const x=fixture(),s=storage();x.summary.token='SECRET';x.current.connection='SECRET';x.current.items[0].authorization='SECRET';
 writeSnapshot(s,x.summary,x.current,x.capturedAt);assert.ok(!s.getItem(SNAPSHOT_KEY).includes('SECRET'));assert.ok(!readSnapshot(s).history);
});
for (const [name,mutate] of [
 ['watermark mismatch',x=>{x.current.source_watermark='2020-01-01T00:00:00Z';}],
 ['generation mismatch',x=>{x.current.population_generated_at='2020-01-01T00:00:00Z';}],
 ['identity missing',x=>{x.current.items[0].observation_id='';}],
 ['invalid probability',x=>{x.current.items[0].major_delay_probability=2;}],
 ['count mismatch',x=>{x.summary.scored_count++;}],
 ['acquisition before source',x=>{x.capturedAt='2020-01-01T00:00:00Z';}],
]) test(name+' rejected',()=>{const x=fixture();mutate(x);assert.equal(writeSnapshot(storage(),x.summary,x.current,x.capturedAt),false);});
test('expiry, future timestamps, oversized data, malformed JSON fail safely',()=>{
 const x=fixture(),s=storage();writeSnapshot(s,x.summary,x.current,x.capturedAt);
 assert.equal(readSnapshot(s,Date.now()+86400001),null);assert.equal(readSnapshot(s,Date.now()-7200000),null);
 s.setItem(SNAPSHOT_KEY,'x'.repeat(MAX_SNAPSHOT_BYTES+1));assert.equal(readSnapshot(s),null);
 s.setItem(SNAPSHOT_KEY,'{');assert.equal(readSnapshot(s),null);
});
test('storage disabled/quota denied does not prevent API rendering or fallback',()=>{
 const x=fixture(),s={getItem(){throw Error('blocked');},setItem(){throw Error('quota');}};
 assert.equal(readSnapshot(s),null);assert.equal(writeSnapshot(s,x.summary,x.current,x.capturedAt),false);
});


test('a slightly slow client clock permits retained acquisition, never arbitrary future timestamps',()=>{
 const x=fixture(),s=storage();writeSnapshot(s,x.summary,x.current,x.capturedAt);
 const clock=Date.parse(x.capturedAt)-CLOCK_SKEW_MS;
 assert.ok(readSnapshot(s,clock));assert.equal(readSnapshot(s,clock-1),null);
});
test('source watermark decides precedence over acquisition time',()=>{
 const browser=fixture(),bundled=fixture();
 bundled.summary.source_watermark=new Date(Date.parse(browser.summary.source_watermark)+1000).toISOString();
 assert.equal(chooseSnapshot(browser,bundled).origin,'bundled');
 assert.equal(chooseSnapshot(bundled,browser).origin,'browser');
 assert.equal(chooseSnapshot(null,bundled).origin,'bundled');
 assert.equal(chooseSnapshot(browser,null).origin,'browser');
});
