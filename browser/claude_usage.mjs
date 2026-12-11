/** Optional read-only collector. Attach only to an operator-owned existing browser. */
import {readFile} from 'node:fs/promises';
import {homedir} from 'node:os';
import {resolve} from 'node:path';
import {pathToFileURL} from 'node:url';

export const validOrg = value => typeof value==='string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
export function loopbackBase(value){
  const u=new URL(value);
  if(u.protocol!=='http:' || !['127.0.0.1','[::1]'].includes(u.hostname) || u.username || u.password || u.pathname!=='/' || u.search || u.hash)throw new Error('Loopback CDP origin required');
  return u.origin;
}
export function validateConfig(value){
  if(!value || !validOrg(value.organisation_uuid))throw new Error('Explicit organisation UUID required');
  return {organisation_uuid:value.organisation_uuid, cdp_base:loopbackBase(value.cdp_base??'http://127.0.0.1:9222')};
}
export async function loadConfig(path){
  const buffer=await readFile(path);
  if(buffer.byteLength>16384)throw new Error('Configuration too large');
  return validateConfig(JSON.parse(buffer.toString('utf8')));
}
export async function boundedText(response, maximum){
  const reader=response.body.getReader();
  const decoder=new TextDecoder('utf-8',{fatal:true});let text='',size=0;
  while(true){
    const {done,value}=await reader.read();if(done)break;
    size+=value.byteLength;if(size>maximum){await reader.cancel();throw new Error('Body too large');}
    text+=decoder.decode(value,{stream:true});
  }
  return text+decoder.decode();
}
export function approvedPage(page){
  try {const u=new URL(page.url);return page.type==='page' && u.href==='https://claude.ai/robots.txt';}catch{return false;}
}
const fail=()=>({ok:false,reason:'claude_data_invalid'});
const money=n=>typeof n==='number' && Number.isFinite(n) && n>=0 && n<=1e9;
const date=s=>{
  if(typeof s!=='string'||s.length>40||!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?(?:Z|[+-]\d{2}:\d{2})$/.test(s)||!Number.isFinite(Date.parse(s)))return false;
  const [y,m,d]=s.slice(0,10).split('-').map(Number);
  return m>=1 && m<=12 && d>=1 && d<=new Date(Date.UTC(y,m,0)).getUTCDate();
};
export function sanitizeDuet(value, expectedOrg){
  const reasons=new Set(['claude_api_error','claude_sign_in_required','claude_cloudflare_challenge','claude_data_invalid']);
  if(!validOrg(expectedOrg))return fail();
  if(value?.ok!==true)return {ok:false,reason:reasons.has(value?.reason)?value.reason:'claude_api_error'};
  if(value.source!=='claude_ai_web'||value.org!==expectedOrg||!Number.isSafeInteger(value.fetched_at_ms)||value.fetched_at_ms<=0||value.fetched_at_ms>8640000000000000)return fail();
  const d=value.duet;
  if(!d||!money(d.limit_dollars)||d.limit_dollars<=0||!money(d.used_dollars)||!money(d.remaining_dollars)||d.remaining_dollars>d.limit_dollars||d.used_dollars>d.limit_dollars||Math.abs(d.used_dollars+d.remaining_dollars-d.limit_dollars)>0.02)return fail();
  if(!money(d.utilization)||d.utilization>100||Math.abs(d.utilization-100*d.used_dollars/d.limit_dollars)>0.02)return fail();
  if(!date(d.resets_at)||!date(d.ends_at)||!(d.available_again_at===null||date(d.available_again_at)))return fail();
  if(!['available','exhausted','paused','ended','unavailable'].includes(d.state)||typeof d.started!=='boolean'||typeof d.listed_only!=='boolean'||typeof d.daily_limit_unsure!=='boolean')return fail();
  if(!money(d.total_used_dollars)||!money(d.total_limit_dollars)||d.total_limit_dollars<=0||d.total_used_dollars>d.total_limit_dollars)return fail();
  let daily_status;
  if(d.daily_limit_dollars===null){
    if(d.daily_remaining_dollars!==null||d.daily_resets_at!==null)return fail();
    daily_status=d.daily_limit_unsure?'unknown':'not_applicable';
  }else{
    if(!money(d.daily_limit_dollars)||d.daily_limit_dollars<=0||!money(d.daily_remaining_dollars)||d.daily_remaining_dollars>d.daily_limit_dollars||!date(d.daily_resets_at))return fail();
    daily_status=d.daily_limit_unsure?'unknown':'metered';
  }
  const keys=['utilization','resets_at','limit_dollars','used_dollars','remaining_dollars','state','available_again_at','ends_at','started','total_used_dollars','total_limit_dollars','daily_limit_dollars','daily_limit_unsure','daily_remaining_dollars','daily_resets_at','listed_only'];
  const duet=Object.fromEntries(keys.map(k=>[k,d[k]]));
  return {ok:true,source:'claude_ai_web',org:expectedOrg,fetched_at_ms:value.fetched_at_ms,duet:{...duet,daily_status,
    remaining_cents:Math.floor(d.remaining_dollars*100),used_cents:Math.ceil(d.used_dollars*100)}};
}
export function readExpression(org){
  if(!validOrg(org))throw new Error('Invalid organisation configuration');
  return `(async()=>{
  try{
    if(location.origin!=='https://claude.ai'||location.pathname!=='/robots.txt'||location.search||location.hash)return {ok:false,reason:'claude_api_error'};
    const response=await fetch('https://claude.ai/api/organizations/${org}/usage?cedar_ember=1&skip_spend=1',{
      method:'GET',credentials:'include',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(12000)});
    if(response.status===401||response.status===403)return {ok:false,reason:'claude_sign_in_required'};
    if(response.status!==200||response.redirected)return {ok:false,reason:'claude_api_error'};
    const reader=response.body.getReader();let text='',size=0;const decoder=new TextDecoder();
    while(true){const {done,value}=await reader.read();if(done)break;size+=value.byteLength;if(size>262144){await reader.cancel();return {ok:false,reason:'claude_data_invalid'};}text+=decoder.decode(value,{stream:true});}
    text+=decoder.decode();const data=JSON.parse(text);
    return {ok:true,source:'claude_ai_web',org:'${org}',fetched_at_ms:Date.now(),duet:data.maple_sundial};
  }catch{return {ok:false,reason:'claude_api_error'};}
})()`;
}

export async function readDuet(config,{fetchImpl=fetch,Socket=WebSocket,timeoutMs=20000}={}){
  try{
    const {organisation_uuid:org,cdp_base:base}=validateConfig(config);
    const response=await fetchImpl(base+'/json/list',{method:'GET',redirect:'error',signal:AbortSignal.timeout(2000)});
    if(response.status!==200 || response.redirected)return {ok:false,reason:'claude_browser_unavailable'};
    const pages=JSON.parse(await boundedText(response,262144));
    if(!Array.isArray(pages))return fail();
    const approved=pages.filter(approvedPage);
    if(approved.length!==1)return {ok:false,reason:'claude_page_not_open'};
    const page=approved[0], u=new URL(page.webSocketDebuggerUrl);
    if(typeof page.id!=='string' || !/^[A-Za-z0-9_-]{1,128}$/.test(page.id) ||
       u.origin!==base.replace('http:','ws:') || u.username || u.password || u.search || u.hash || u.pathname!=='/devtools/page/'+page.id)return {ok:false,reason:'unexpected_browser_endpoint'};
    return await new Promise(resolve=>{
      let socket,done=false;
      const finish=value=>{if(done)return;done=true;clearTimeout(timer);try{socket?.close();}catch{}resolve(value);};
      const timer=setTimeout(()=>finish({ok:false,reason:'claude_browser_unavailable'}),timeoutMs);
      try{
        socket=new Socket(u.href);
        socket.addEventListener('open',()=>{
          try{socket.send(JSON.stringify({id:1,method:'Runtime.evaluate',params:{expression:readExpression(org),awaitPromise:true,returnByValue:true,timeout:15000}}));}
          catch{finish(fail());}
        });
        socket.addEventListener('message',event=>{
          try{
            if(typeof event.data!=='string'||event.data.length>524288)return finish(fail());
            const message=JSON.parse(event.data);
            if(message.id===1)finish(sanitizeDuet(message.result?.result?.value,org));
          }catch{finish(fail());}
        });
        socket.addEventListener('error',()=>finish({ok:false,reason:'claude_browser_unavailable'}));
        socket.addEventListener('close',()=>finish({ok:false,reason:'claude_browser_unavailable'}));
      }catch{finish(fail());}
    });
  }catch{return {ok:false,reason:'claude_browser_unavailable'};}
}
if(process.argv[1] && import.meta.url===pathToFileURL(resolve(process.argv[1])).href){
  let result;
  try{
    const args=process.argv.slice(2);
    if(args.length && (args.length!==2 || args[0]!=='--config'))throw new Error('Invalid arguments');
    const config=await loadConfig(args[1]??resolve(homedir(),'.config/claude-duet-hermes/config.json'));
    result=await readDuet(config);
  }catch{result={ok:false,reason:'configuration_or_browser_unavailable'};}
  process.stdout.write(JSON.stringify(result)+'\n');
  process.exitCode=result.ok?0:1;
}
