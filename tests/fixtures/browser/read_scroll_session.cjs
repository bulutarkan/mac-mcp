// Run the shipped page script in a deterministic DOM-shaped fixture. No real tabs or sleeps.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const baseline = process.argv.includes('--baseline');
const code = fs.readFileSync(baseline ? 0 : path.join(__dirname, '../../../mcp_server/browser_js/read_scroll.js'), 'utf8');
function make() {
  const stats = {scans:0, visited:0, placeholders:0};
  const document = {body:{}};
  const node = (name, height, view, top=0) => {
    const inline=new Map();let hasStyle=false;
    const style={overflowY:'auto',
      getPropertyValue:key=>inline.get(key)?.value||'',
      getPropertyPriority:key=>inline.get(key)?.priority||'',
      setProperty(key,value,priority=''){inline.set(key,{value,priority});hasStyle=true;},
      removeProperty(key){const old=inline.get(key)?.value||'';inline.delete(key);return old;}
    };
    return {
      name, scrollHeight:height, clientHeight:view, scrollLeft:21, scrollTop:top, isConnected:true,
      ownerDocument:document, style,
      hasAttribute:attr=>attr==='style'&&hasStyle,
      getAttribute:attr=>attr==='style'&&hasStyle?[...inline].map(([k,v])=>k+': '+v.value+(v.priority?' !'+v.priority:'')).join('; '):null,
      removeAttribute(attr){if(attr==='style'){inline.clear();hasStyle=false;}},
      scrollTo(options) {
        assert.equal(options.behavior, 'instant'); assert.equal(options.left, this.scrollLeft);
        this.scrollTop = Math.max(0, Math.min(options.top, this.scrollHeight-this.clientHeight));
      }
    };
  };
  const doc = document.scrollingElement = node('root', 800, 800);
  const box = node('report', 12000, 600, 87);
  const other = node('another', 2200, 300, 7);
  const nodes = [box, other, ...Array(5100).fill(node('small', 12, 12))];
  document.querySelectorAll = sel => {
    if(sel === 'body *'){
      stats.scans++;
      return new Proxy(nodes,{get(list,key){
        if(typeof key==='string' && /^[0-9]+$/.test(key))stats.visited++;
        return list[key];
      }});
    }
    stats.placeholders++;return [];
  };
  document.createTreeWalker = (body, mask) => {
    assert.equal(body,document.body);assert.equal(mask,1);stats.scans++;
    let i=0;return {nextNode:()=>{stats.visited++;return nodes[i++] || null;}};
  };
  const timers=new Map();
  let nextTimer=0, now=50;
  const world=vm.createContext({document, innerHeight:800, NodeFilter:{SHOW_ELEMENT:1},
    performance:{now:()=>now}, location:{href:'https://app.test/reports'},
    CSS:{supports:(name,value)=>name==='overflow-anchor'&&value==='none'},
    getComputedStyle:el=>({overflowY:el.style.overflowY,getPropertyValue:key=>el.style.getPropertyValue(key)||(key==='overflow-anchor'?'auto':'')}),
    btoa:s=>Buffer.from(s,'binary').toString('base64'),
    setTimeout:fn=>{timers.set(++nextTimer,fn);return nextTimer;}, clearTimeout:id=>timers.delete(id)});
  const call=(phase, extra={}, id='a')=>{
    const input={id,phase,top:87,factor:1,...extra};
    const encoded=vm.runInContext(code.replace('__READ_OPTIONS__',JSON.stringify(input)),world);
    return JSON.parse(Buffer.from(encoded,'base64').toString('utf8'));
  };
  return {call,stats,doc,box,other,world,timers,advance:ms=>{now+=ms;}};
}
{
  const {call,stats,box,timers}=make();
  for(const phase of ['start','check','step','check','step','check','step','restore']){
    assert.equal(call(phase).ok,true);
  }
  assert.equal(box.scrollTop,87);assert.equal(timers.size,0);
  assert.equal(stats.scans,baseline?8:1);assert.equal(stats.visited,baseline?40000:5000);
  console.log(JSON.stringify(stats));
  if (baseline) process.exit(0);
  assert.equal(stats.visited,5000);assert.equal(stats.placeholders,7);
}
{
  const {call,stats,box,other}=make();
  call('start');other.scrollHeight=40000;
  assert.equal(call('start',{},'b').error,'read_scroll_in_use');
  assert.equal(call('restore',{},'b').error,'read_scroll_stale');
  assert.equal(call('step').top,687);assert.equal(other.scrollTop,7);
  box.clientHeight=400;assert.equal(call('step').top,1087);
  call('restore');assert.equal(box.scrollTop,87);assert.equal(stats.scans,1);
  assert.equal(call('restore').error,'read_scroll_stale');
}
for(const change of ['takeover','detached','newDocument','route','nonScrollable','timedOut']){
  const {call,box,other,world,advance}=make();
  call('start');call('step');
  if(change==='takeover')box.scrollTop=333;
  if(change==='detached')box.isConnected=false;
  if(change==='newDocument')world.document={};
  if(change==='route')world.location.href+='?page=2';
  if(change==='nonScrollable')box.style.overflowY='hidden';
  if(change==='timedOut')advance(61000);
  const top=box.scrollTop;
  assert.equal(call('restore').error,change==='takeover'?'read_scroll_interrupted':'read_scroll_stale',change);
  assert.equal(box.scrollTop,top);assert.equal(other.scrollTop,7);
}
{
  const {call,timers,box,doc,stats}=make();
  doc.scrollHeight=2000;doc.scrollTop=31;
  assert.equal(call('start').top,31);assert.equal(call('step').top,831);
  assert.equal(call('restore').ok,true);assert.equal(doc.scrollTop,31);assert.equal(box.scrollTop,87);
  assert.equal(stats.scans,0);
  doc.scrollTop=1200;
  assert.equal(call('start',{settled:true}).released,true);
  assert.equal(timers.size,0);
  call('start');assert.equal(call('check',{check_height:2000}).released,true);
  assert.equal(timers.size,0);
}
{
  const {call,box,timers}=make();
  call('start');call('step');
  // The lease expires without writing an unsolicited scroll after the tool dies.
  [...timers.values()][0]();
  assert.equal(call('restore').error,'read_scroll_stale');
  assert.equal(box.scrollTop,687);
}
{
  const {call,box,other,stats}=make();
  assert.equal(box.hasAttribute('style'),false);
  call('start');call('check');assert.equal(box.style.getPropertyValue('overflow-anchor'),'');
  call('step');assert.equal(box.style.getPropertyValue('overflow-anchor'),'none');
  assert.equal(box.style.getPropertyPriority('overflow-anchor'),'important');
  assert.equal(other.style.getPropertyValue('overflow-anchor'),'');
  call('restore');assert.equal(box.scrollTop,87);assert.equal(box.hasAttribute('style'),false);
  assert.equal(stats.scans,1);
}
{
  const {call,box}=make();
  box.style.setProperty('overflow-anchor','auto','important');
  box.style.setProperty('color','red');
  call('start');call('step');
  box.style.setProperty('background','blue');  // unrelated page style edit while reading
  call('restore');
  assert.equal(box.style.getPropertyValue('overflow-anchor'),'auto');
  assert.equal(box.style.getPropertyPriority('overflow-anchor'),'important');
  assert.equal(box.style.getPropertyValue('color'),'red');
  assert.equal(box.style.getPropertyValue('background'),'blue');
}
for(const exit of ['route','takeover','expired','ownerStyle','unsupported']){
  const {call,box,world,timers,other}=make();
  if(exit==='unsupported')world.CSS.supports=()=>false;
  call('start');call('step');
  if(exit==='route')world.location.href+='?changed';
  if(exit==='takeover')box.scrollTop=333;
  if(exit==='expired')[...timers.values()][0]();
  if(exit==='ownerStyle')box.style.setProperty('overflow-anchor','auto','');
  const top=box.scrollTop;
  const result=call('restore');
  if(exit==='route'||exit==='takeover'||exit==='expired'){
    assert.equal(result.ok,false);assert.equal(box.scrollTop,top);
  }else{
    assert.equal(result.ok,true);assert.equal(box.scrollTop,87);
  }
  assert.equal(box.style.getPropertyValue('overflow-anchor'),exit==='ownerStyle'?'auto':'');
  assert.equal(other.style.getPropertyValue('overflow-anchor'),'');
}
{
  const script=fs.readFileSync(path.join(__dirname,'../../../mcp_server/browser_js/read_text.js'),'utf8');
  for(const change of ['none','newDocument','newRoute','differentRead']){
    const {call,world}=make();
    call('start');call('step');call('restore');
    if(change==='newDocument')world.document={body:{innerText:'DO NOT RETURN'}};
    if(change==='newRoute')world.location.href+='?tab=other';
    if(change==='differentRead')call('start',{},'b');
    const raw=vm.runInContext(script.replace('__BOOTSTRAP__','').replace('__READ_OPTIONS__',
      JSON.stringify({scroll_id:'a',links:false})),world);
    const result=JSON.parse(Buffer.from(raw,'base64').toString('utf8'));
    assert.equal(result.ok,change==='none',change);
    if(!result.ok){assert.equal(result.error,'read_scroll_stale');assert.equal(result.text,undefined);}
  }
}
