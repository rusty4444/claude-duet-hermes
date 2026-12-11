import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {spawnSync} from 'node:child_process';
import {approvedPage,boundedText,loadConfig,loopbackBase,readDuet,readExpression,sanitizeDuet,validateConfig} from '../browser/claude_usage.mjs';
const ORG='11111111-1111-4111-8111-111111111111';
const config={organisation_uuid:ORG,cdp_base:'http://127.0.0.1:9222'};
function fixture(){return {ok:true,source:'claude_ai_web',org:ORG,fetched_at_ms:1800000000000,
  duet:{utilization:40,resets_at:'2027-01-02T00:00:00Z',limit_dollars:500,used_dollars:200,remaining_dollars:300,
    state:'available',available_again_at:null,ends_at:'2027-01-09T00:00:00Z',started:true,total_used_dollars:200,
    total_limit_dollars:3500,daily_limit_dollars:null,daily_limit_unsure:false,daily_remaining_dollars:null,
    daily_resets_at:null,listed_only:false}};}
const page={type:'page',url:'https://claude.ai/robots.txt',id:'fixture',webSocketDebuggerUrl:'ws://127.0.0.1:9222/devtools/page/fixture'};
const response=value=>new Response(JSON.stringify(value),{status:200});
function socket(value,record=[]){return class {
  listeners={};
  constructor(url){record.push(url);queueMicrotask(()=>this.listeners.open?.());}
  addEventListener(name,fn){this.listeners[name]=fn;}
  send(raw){const command=JSON.parse(raw);record.push(command);queueMicrotask(()=>this.listeners.message?.({data:JSON.stringify({id:1,result:{result:{value}}})}));}
  close(){}
};}
test('configuration is mandatory, UUID strict, no first organisation fallback',async()=>{
  for(const value of [undefined,{}, {organisation_uuid:'not-an-id'}, {organisation_uuid:'AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'}, {organisation_uuid:ORG+'?'}]){
    assert.throws(()=>validateConfig(value));
  }
  await assert.rejects(loadConfig(new URL('./does-not-exist.json',import.meta.url)));
  const result=spawnSync(process.execPath,['browser/claude_usage.mjs','--config','does-not-exist.json'],{encoding:'utf8'});
  assert.equal(result.status,1);assert.deepEqual(JSON.parse(result.stdout),{ok:false,reason:'configuration_or_browser_unavailable'});
  let called=false;assert.equal((await readDuet({}, {fetchImpl:()=>{called=true;}})).ok,false);assert.equal(called,false);
});
test('loopback literal origins only; no credentials, paths or queries',()=>{
  for(const value of ['https://127.0.0.1:9222','http://localhost:9222','http://192.0.2.1:9222','http://user:password@127.0.0.1:9222','http://127.0.0.1:9222/path','http://127.0.0.1:9222?x=1','http://127.0.0.1:9222#x'])assert.throws(()=>loopbackBase(value));
  assert.equal(loopbackBase('http://[::1]:9222'),'http://[::1]:9222');
});
test('only exact robots page accepted',()=>{
  assert.equal(approvedPage(page),true);
  for(const url of ['https://claude.ai/robots.txt?x=1','https://claude.ai/','https://example.com/robots.txt'])assert.equal(approvedPage({...page,url}),false);
});
test('sanitiser pins organisation and strips all extras and arbitrary errors',()=>{
  const value=fixture();value.cookie='synthetic-do-not-return';value.duet.extra='synthetic-do-not-return';
  const clean=sanitizeDuet(value,ORG);assert.equal(clean.ok,true);assert.equal(clean.duet.remaining_cents,30000);
  assert.equal(JSON.stringify(clean).includes('synthetic-do-not-return'),false);
  assert.equal(sanitizeDuet({...value,org:'22222222-2222-4222-8222-222222222222'},ORG).ok,false);
  assert.equal(sanitizeDuet(value,undefined).ok,false);
  assert.deepEqual(sanitizeDuet({ok:false,reason:'synthetic-private-error'},ORG),{ok:false,reason:'claude_api_error'});
});
test('invalid numeric/date/state/daily fields block, explicit unknown preserved for adapter denial',()=>{
  for(const changes of [{remaining_dollars:600},{used_dollars:NaN},{utilization:99},{ends_at:'2027-02-30T00:00:00Z'}, {state:'unexpected'},{daily_limit_unsure:null},{daily_remaining_dollars:1}]){
    const value=fixture();Object.assign(value.duet,changes);assert.equal(sanitizeDuet(value,ORG).ok,false);
  }
  const value=fixture();value.duet.daily_limit_unsure=true;assert.equal(sanitizeDuet(value,ORG).duet.daily_status,'unknown');
});
test('streamed bodies bounded before JSON parse',async()=>{
  await assert.rejects(boundedText(new Response('x'.repeat(50)),10));
  assert.equal(await boundedText(new Response('small'),10),'small');
});
test('CDP fetch GET redirect error, rejects redirects and oversize',async()=>{
  let options;
  const result=await readDuet(config,{fetchImpl:async(url,opts)=>{options=opts;return {status:200,redirected:true};}});
  assert.equal(options.method,'GET');assert.equal(options.redirect,'error');assert.equal(result.ok,false);
  assert.equal((await readDuet(config,{fetchImpl:async()=>new Response('x'.repeat(262145))})).ok,false);
});
test('unexpected websocket endpoint never contacted',async()=>{
  let contacts=0;
  for(const webSocketDebuggerUrl of ['ws://192.0.2.1:9222/devtools/page/fixture','ws://127.0.0.1:9223/devtools/page/fixture','ws://user:password@127.0.0.1:9222/devtools/page/fixture','ws://127.0.0.1:9222/devtools/page/other']){
    assert.equal((await readDuet(config,{fetchImpl:async()=>response([{...page,webSocketDebuggerUrl}]),Socket:class{constructor(){contacts++;}}})).ok,false);
  }
  assert.equal(contacts,0);
});
test('slim transport evaluates exactly one read, no navigation, sanitises value',async()=>{
  const record=[];const result=await readDuet(config,{fetchImpl:async()=>response([page]),Socket:socket(fixture(),record)});
  assert.equal(result.ok,true);assert.equal(record.length,2);assert.equal(record[1].method,'Runtime.evaluate');
  assert.equal(record[1].params.awaitPromise,true);
});
test('wrong org, absent page, ambiguous pages, socket timeout fail closed',async()=>{
  const value=fixture();value.org='22222222-2222-4222-8222-222222222222';
  assert.equal((await readDuet(config,{fetchImpl:async()=>response([page]),Socket:socket(value)})).ok,false);
  for(const pages of [[],[page,page]])assert.equal((await readDuet(config,{fetchImpl:async()=>response(pages)})).ok,false);
  assert.equal((await readDuet(config,{fetchImpl:async()=>response([page]),timeoutMs:5,Socket:class{addEventListener(){} close(){}}})).ok,false);
});
async function inPage(fetchImpl,location={origin:'https://claude.ai',pathname:'/robots.txt'}){
  return vm.runInNewContext(readExpression(ORG),{fetch:fetchImpl,location,AbortSignal,TextDecoder,Date});
}
test('in-page fixed same-origin GET with credentials retained in browser only',async()=>{
  let options,url;const result=await inPage(async(u,o)=>{url=u;options=o;return response({maple_sundial:fixture().duet});});
  assert.equal(result.ok,true);assert.equal(url,`https://claude.ai/api/organizations/${ORG}/usage?cedar_ember=1&skip_spend=1`);
  assert.equal(options.method,'GET');assert.equal(options.redirect,'error');assert.equal(options.cache,'no-store');
  assert.equal(options.credentials,'include');assert.equal('headers' in options,false);
});
test('in-page wrong origin, redirects, oversize, sign-in and parse failures return only safe errors',async()=>{
  let contacted=false;
  assert.equal((await inPage(async()=>{contacted=true;}, {origin:'https://example.com',pathname:'/robots.txt'})).ok,false);
  assert.equal(contacted,false);
  for(const fn of [async()=>({status:200,redirected:true}),async()=>{throw new Error('synthetic-private-body');},async()=>new Response('x'.repeat(262145)),async()=>new Response('private',{status:403}),async()=>new Response('not-json')]){
    const result=await inPage(fn);assert.equal(result.ok,false);assert.equal(JSON.stringify(result).includes('private'),false);
  }
});
