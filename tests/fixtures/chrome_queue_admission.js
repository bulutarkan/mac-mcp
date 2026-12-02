const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[2],'utf8');
const q=src.slice(src.indexOf('const tabQueues = new Map();'),src.indexOf('function debuggerAttach'));
const handler=src.slice(src.indexOf('async function handleExecuteJs('),src.indexOf('async function handleDialog('));
function deferred(){let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject};}
const flush=()=>new Promise(setImmediate);
function fixture(){
 let wall=10000,mono=1000,seq=0,current=true;const timers=new Map(),sent=[],calls=[];
 const st={attach:async()=>{},detach:async()=>{},frame:async()=>({evalTarget:{tabId:1},contextId:2,url:'synthetic',process:'same_process'}),evaluate:async()=>({result:{value:'OK'}}),dialog:deferred()};
 const ctx={Map,Set,Promise,Date:{now:()=>wall},performance:{now:()=>mono},Number,String,Error,Math,
 setTimeout:(fn,delay)=>{const id=++seq;timers.set(id,{at:mono+delay,fn});return id;},clearTimeout:id=>timers.delete(id),
 chrome:{tabs:{get:async()=>({active:false})}},openDialogs:new Map(),DIALOG_PROBE_MS:700,
 debuggerAttach:async()=>{calls.push('attach');return st.attach();},
 enablePage:async()=>{calls.push('enable');},releaseSession:()=>calls.push('release'),holdSession:()=>calls.push('hold'),
 dialogResult:(id,tab,params)=>({request_id:id,error:'browser_dialog_open',dialog:params}),
 dialogWatcher:()=>({promise:st.dialog.promise,stop:()=>calls.push('watcher_stop')}),
 resolveFrame:async()=>st.frame(),
 debuggerCommand:(_t,method,p)=>{if(method==='Runtime.evaluate')calls.push('eval:'+p.expression);return st.evaluate(p);},
 debuggerDetach:async()=>{calls.push('detach');return st.detach();},send:x=>sent.push(x)};
 vm.createContext(ctx);vm.runInContext(q+'\n'+handler+'\nglobalThis.queueState=tabQueues;',ctx);
 const advance=(ms,runTimers=true,wallStep=ms)=>{wall+=wallStep;mono+=ms;if(runTimers)for(const [id,t] of [...timers])if(t.at<=mono){timers.delete(id);t.fn();}};
 function enqueue(id,tab,fn,ms=500){const message={request_id:id,chrome_tab_id:tab};if(ms!==null)message.deadline_unix_ms=wall+ms;
  const admission=ctx.makeTabAdmission(message,()=>current);return ctx.withTab(tab,fn,admission);}
 function execute(id,tab,js,ms=500,extra={}){const m={request_id:id,chrome_tab_id:tab,js,deadline_unix_ms:wall+ms,...extra};
  const admission=ctx.makeTabAdmission(m,()=>current);return ctx.withTab(tab,()=>ctx.handleExecuteJs(m,admission),admission);}
 return {ctx,st,sent,calls,advance,enqueue,execute,disconnect:()=>{current=false;},lookup:id=>sent.filter(x=>x.request_id===id)};
}
async function test(name,fn){await fn();console.log('PASS '+name);}
(async()=>{
 await test('expired waiter removed while active work never settles; other tab independent',async()=>{
  const f=fixture(),lead=deferred();const p=f.enqueue('lead',1,()=>lead.promise,30);await flush();
  let ran=0;const q=f.enqueue('queued',1,()=>{ran++},20);const other=f.enqueue('other',2,()=>{ran++});
  await flush();await other;f.advance(25);await q;assert.equal(ran,1);assert.equal(f.lookup('queued').length,1);assert.equal(f.lookup('queued')[0].outcome_unknown,false);
  assert.equal(f.ctx.queueState.get(1).waiting.length,0);assert.equal(f.ctx.queueState.get(1).running,true);
  lead.resolve();await p;await flush();assert.equal(ran,1);assert.equal(f.ctx.queueState.has(1),false);
 });
 await test('started operation not cancelled or released by expiry',async()=>{
  const f=fixture(),lead=deferred();let ran=0;const p=f.enqueue('lead',1,()=>lead.promise,10);await flush();f.advance(20);
  assert.equal(f.lookup('lead').length,0);const q=f.enqueue('fresh',1,()=>{ran++},100);await flush();assert.equal(ran,0);
  lead.resolve();await p;await q;assert.equal(ran,1);
 });
 await test('stale socket waiter cannot execute or send to replacement',async()=>{
  const f=fixture(),lead=deferred();const p=f.enqueue('lead',1,()=>lead.promise);await flush();let ran=false;const q=f.enqueue('old',1,()=>{ran=true});f.disconnect();lead.resolve();await p;await q;assert.equal(ran,false);assert.equal(f.lookup('old').length,0);
 });
 await test('dispatch check catches expired deadline even when timers did not fire',async()=>{
  const f=fixture(),lead=deferred();const p=f.enqueue('lead',1,()=>lead.promise);await flush();let ran=false;const q=f.enqueue('old',1,()=>{ran=true},10);f.advance(20,false);lead.resolve();await p;await q;assert.equal(ran,false);assert.equal(f.lookup('old')[0].error,'chrome_tab_queue_deadline_expired');
 });
 await test('monotonic check catches backward wall clock jump',async()=>{
  const f=fixture(),lead=deferred();const p=f.enqueue('lead',1,()=>lead.promise);await flush();let ran=false;const q=f.enqueue('old',1,()=>{ran=true},10);f.advance(20,false,-10000);lead.resolve();await p;await q;assert.equal(ran,false);
 });
 await test('legacy request without deadline retains serial semantics and cleans after rejection',async()=>{
  const f=fixture(),lead=deferred(),order=[];const p=f.enqueue('lead',1,()=>lead.promise,null);await flush();
  const q=f.enqueue('legacy',1,()=>{order.push('legacy');throw Error('synthetic')},null);
  const next=f.enqueue('next',1,()=>order.push('next'),null);f.advance(10000);assert.deepEqual(order,[]);
  lead.resolve();await p;await assert.rejects(q);await next;await flush();assert.deepEqual(order,['legacy','next']);assert.equal(f.ctx.queueState.has(1),false);
 });
 await test('attach expires before user JS dispatch; no premature detach or release',async()=>{
  const f=fixture(),a=deferred(),d=deferred();f.st.attach=()=>a.promise;f.st.detach=()=>d.promise;
  const p=f.execute('attach',1,'must_not_run',20);await flush();assert.ok(f.calls.includes('attach'));f.advance(25);
  let ran=false;const q=f.enqueue('next',1,()=>{ran=true},100);a.resolve();await flush();
  assert.ok(!f.calls.includes('eval:must_not_run'));assert.equal(f.lookup('attach')[0].error,'chrome_execute_js_deadline_before_dispatch');assert.equal(f.calls.filter(x=>x==='detach').length,1);assert.equal(ran,false);
  d.resolve();await p;await q;assert.equal(ran,true);
 });
 await test('frame resolution expires before user evaluation',async()=>{
  const f=fixture(),a=deferred();f.st.frame=()=>a.promise;const p=f.execute('frame',1,'must_not_run',20,{frame:'synthetic'});
  await flush();f.advance(25);a.resolve({evalTarget:{tabId:1},contextId:2,url:'synthetic',process:'same_process'});await p;
  assert.ok(!f.calls.includes('eval:must_not_run'));assert.equal(f.lookup('frame')[0].error,'chrome_execute_js_deadline_before_dispatch');
 });
 await test('in-flight evaluation keeps queue until it actually returns, no false cancellation',async()=>{
  const f=fixture(),a=deferred();f.st.evaluate=()=>a.promise;const p=f.execute('eval',1,'synthetic',20);await flush();
  assert.ok(f.calls.includes('eval:synthetic'));f.advance(25);assert.equal(f.lookup('eval').length,0);assert.ok(!f.calls.includes('detach'));
  let ran=false;const q=f.enqueue('blocked',1,()=>{ran=true},10);f.advance(15);await q;assert.equal(ran,false);
  a.resolve({result:{value:'OK'}});await p;assert.equal(f.lookup('eval')[0].ok,true);assert.ok(f.calls.includes('detach'));
 });
 await test('native dialog semantics preserved; no automatic dialog decision',async()=>{
  const f=fixture(),a=deferred();f.st.evaluate=()=>a.promise;const p=f.execute('dialog',1,'synthetic',100);await flush();
  f.st.dialog.resolve({type:'confirm',message:'synthetic'});await p;assert.equal(f.lookup('dialog')[0].error,'browser_dialog_open');assert.ok(f.calls.includes('hold'));assert.ok(!f.calls.includes('detach'));a.resolve({result:{value:'OK'}});
 });
 await test('already expired request does not attach or dispatch',async()=>{
  const f=fixture();await f.execute('expired',1,'must_not_run',0);assert.deepEqual(f.calls,[]);assert.equal(f.lookup('expired')[0].error,'chrome_tab_queue_deadline_expired');
 });
 console.log('11/11 synthetic queue/evaluate tests PASS');
})().catch(e=>{console.error(e.stack);process.exitCode=1;});
