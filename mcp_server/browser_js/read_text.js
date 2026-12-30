(function(){
__BOOTSTRAP__
/* mcp-read-text: the page's readable text as the browser lays it out, in one piece or in parts. */
function __mcpB64(obj){return btoa(unescape(encodeURIComponent(JSON.stringify(obj))));}
var opts=__READ_OPTIONS__;
if(opts.scroll_id){
  // Final text extraction and validation execute together, not in two bridge calls.
  var finished=Symbol.for('mac-mcp.read.finished.v1'), mark=document[finished];
  if(!mark || mark.id!==opts.scroll_id || mark.href!==location.href)
    return __mcpB64({ok:false,type:'read',error:'read_scroll_stale',complete:false});
  delete document[finished];
}
try{__mcpVisual('Reading',null,'',1200);}catch(e){}
var root=document.body||document.documentElement, raw='';
// innerText follows CSS: no script, style, template or hidden content, and block breaks as lines.
try{raw=String(root.innerText||'');}catch(e){raw=String(root.textContent||'');}
try{var host=document.getElementById('mac-mcp-visual-companion-root');var own=host?String(host.innerText||''):'';if(own.trim())raw=raw.split(own).join('');}catch(e){}
var lines=raw.replace(/\r/g,'').split('\n'),out=[],prev=null,blank=false;
for(var i=0;i<lines.length;i++){
  var t=lines[i].replace(/[ \t ​]+/g,' ').trim();
  if(!t){if(out.length&&!blank){out.push('');blank=true;}continue;}
  if(t===prev)continue;
  out.push(t);prev=t;blank=false;
}
var text=out.join('\n').trim(),total=text.length;
var offset=Math.max(0,Math.min(Number(opts.offset)||0,total)),cap=Math.max(1,Number(opts.max_chars)||40000);
var end=Math.min(total,offset+cap);
if(end<total){
  // End at a line, else a word, so no word is split between two parts.
  var cut=text.lastIndexOf('\n',end);
  if(cut<=offset+cap/2)cut=text.lastIndexOf(' ',end);
  if(cut>offset)end=cut;
  var code=text.charCodeAt(end-1);if(code>=0xD800&&code<=0xDBFF)end--;
}
var headings=[];
try{var hs=document.querySelectorAll('h1,h2,h3');for(var h=0;h<hs.length&&headings.length<40;h++){var ht=String(hs[h].innerText||'').replace(/\s+/g,' ').trim();if(ht)headings.push(ht.slice(0,200));}}catch(e){}
var piece=text.slice(offset,end);
/* Where this page leads: enough to click on from here instead of opening an address in another tab. */
function readLinks(){
  var body=[],around=[],seen=Object.create(null),nodes=document.querySelectorAll('a[href],button,[role=button],[role=tab]');
  for(var n=0;n<nodes.length&&n<1500&&body.length<60;n++){
    var el=nodes[n];if(el.closest('#mac-mcp-visual-companion-root')||!el.getClientRects().length||el.disabled)continue;
    var name=String(el.innerText||el.getAttribute('aria-label')||'').replace(/\s+/g,' ').trim().slice(0,60);
    if(name.length<2||/^\[[^\]]{1,3}\]$/.test(name))continue;
    var href=el.tagName==='A'?String(el.getAttribute('href')||''):'',row=name+' [button]';
    if(href){
      var u;try{u=new URL(href,location.href);}catch(e){continue;}
      if(!/^https?:$/.test(u.protocol)||(u.pathname===location.pathname&&u.search===location.search&&u.origin===location.origin))continue;
      row=name+' -> '+(u.origin===location.origin?'':u.origin)+u.pathname.slice(0,90)+(u.search.length<=40?u.search:'');
    }
    if(seen[row])continue;seen[row]=1;
    (el.closest('main,article,[role=main]')&&!el.closest('nav')?body:around).push(row);
  }
  var picked=body.slice(0,Math.max(12,18-around.length)).concat(around).slice(0,18),kept=[],size=0;
  for(var k=0;k<picked.length&&size+picked[k].length<=900;k++){kept.push(picked[k]);size+=picked[k].length;}
  return kept;
}
var links=[];if(opts.links&&offset===0)try{links=readLinks();}catch(e){}
return __mcpB64({ok:true,type:'read',url:location.href,title:document.title,text:piece,offset:offset,
  returned_chars:piece.length,total_chars:total,next_offset:end<total?end:null,complete:end>=total,
  headings:headings,links:links.length?links:undefined,coverage:'rendered_page_text'});
})()
