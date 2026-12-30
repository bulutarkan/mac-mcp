(function(){
/* mcp-read-scroll: one document-local scroll target for one read, never the page contents. */
function __mcpB64(obj){return btoa(unescape(encodeURIComponent(JSON.stringify(obj))));}
var opts=__READ_OPTIONS__;
var key=Symbol.for('mac-mcp.read.scroll.v1'), state=document[key], doc=document.scrollingElement||document.documentElement;
var finished=Symbol.for('mac-mcp.read.finished.v1'), scans=0, visited=0;
function markFinished(){document[finished]={id:opts.id,href:location.href};}
function fail(error){return __mcpB64({ok:false,error:error});}
function release(){
  if(document[key]===state){clearTimeout(state.timer);delete document[key];}
}
function intact(s){
  return s.href===location.href && s.box.isConnected && s.box.ownerDocument===document &&
    (s.root ? s.box===doc : s.box.clientHeight>0 && /^(auto|scroll|overlay)$/.test(getComputedStyle(s.box).overflowY));
}
if(opts.phase==='start'){
  if(state){
    // Do not let a second reader move or restore a panel owned by the first.
    if(intact(state) && performance.now()<state.expires)return fail('read_scroll_in_use');
    release();
  }
  delete document[finished];
  var box=doc;
  if(doc.scrollHeight<=(innerHeight||doc.clientHeight||800)+2 && document.body){
    // TreeWalker bounds traversal itself, not just the number of candidates inspected.
    scans++;
    var walk=document.createTreeWalker(document.body,NodeFilter.SHOW_ELEMENT), el,best=0;
    for(var i=0;i<5000 && (el=walk.nextNode());i++){
      visited++;
      if(el.clientHeight>100 && el.scrollHeight>el.clientHeight+50 && el.scrollHeight>best &&
          /^(auto|scroll|overlay)$/.test(getComputedStyle(el).overflowY)){
        box=el;best=el.scrollHeight;
      }
    }
  }
  state={id:opts.id,box:box,root:box===doc,href:location.href,
         origin:box.scrollTop,last:box.scrollTop,moved:false,expires:performance.now()+60000};
  document[key]=state;
  // An unreachable bridge must not leave an enduring reference or a late scroll.
  state.timer=setTimeout(release,60000);
}else{
  if(!state || state.id!==opts.id)return fail('read_scroll_stale');
  if(performance.now()>=state.expires || !intact(state)){release();return fail('read_scroll_stale');}
  if(Math.abs(state.box.scrollTop-state.last)>0.01){release();return fail('read_scroll_interrupted');}
}
var target=state.box, view=state.root?(innerHeight||doc.clientHeight||800):target.clientHeight;
function move(top){
  // Explicit instant scrolling ignores CSS scroll-behavior:smooth. No focus/selection or horizontal move.
  target.scrollTo({top:top,left:target.scrollLeft,behavior:'instant'});
}
if(opts.phase==='restore'){
  try{
    if(state.moved)move(state.origin);
    var restored=Math.abs(target.scrollTop-state.origin)<1;
    if(restored)markFinished();
    return restored?__mcpB64({ok:true,restored:true}):fail('read_scroll_restore_clamped');
  }finally{release();}
}
if(opts.phase==='step'){
  move(target.scrollTop+Math.round(view*opts.factor));
  state.last=target.scrollTop;
  state.moved=state.moved || Math.abs(state.last-state.origin)>0.01;
}
// Loading placeholders must be measured live even when the scroll target stays the same.
var onScreen=0,anywhere=0,marks=[];
try{marks=document.querySelectorAll('[aria-busy="true"],.animate-pulse,[class*="skeleton"],[class*="Skeleton"],[class*="shimmer"],[class*="placeholder-glow"]');}catch(e){}
for(var m=0;m<marks.length&&m<400;m++){
  var r=marks[m].getBoundingClientRect();if(r.width<8||r.height<8)continue;
  var cs=null;try{cs=getComputedStyle(marks[m]);}catch(e){}
  if(cs&&(cs.display==='none'||cs.visibility==='hidden'))continue;
  anywhere++;if(r.bottom>0&&r.top<innerHeight)onScreen++;
}
var top=target.scrollTop,height=target.scrollHeight,end=top+view>=height-2;
// Cheap whole-page reads do not need an extra round trip just to discard the handle.
var released=end&&!anywhere&&(opts.settled===true || (opts.check_height!=null && height<=opts.check_height));
if(released){markFinished();release();}
return __mcpB64({ok:true,top:top,height:height,view:view,at_end:end,busy:onScreen,busy_total:anywhere,released:released,
  panel_searches:scans,candidates_examined:visited,target_kind:state.root?'document':'panel'});
})()
