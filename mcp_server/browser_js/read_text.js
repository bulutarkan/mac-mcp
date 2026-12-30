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
// The bridge is synchronous, including Safari Apple Events; WebCrypto promises cannot
// be awaited here. SHA-256 over UTF-16BE code units fingerprints exactly the string
// used for offsets (including surrogate pairs). It is evaluated only for pagination.
function readDigest(value){
  var K=[0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
  var H=[0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
  var size=value.length*2,bits=size*8,blocks=Math.ceil((size+9)/64),w=new Int32Array(64);
  function rot(x,n){return (x>>>n)|(x<<(32-n));}
  function byteAt(i){
    if(i<size){var c=value.charCodeAt(i>>>1);return i%2?c&255:c>>>8;}
    if(i===size)return 128;
    var left=blocks*64-1-i;return left>=0&&left<8?Math.floor(bits/Math.pow(256,left))%256:0;
  }
  for(var block=0;block<blocks;block++){
    for(var j=0;j<16;j++){var i=block*64+j*4;w[j]=(byteAt(i)<<24)|(byteAt(i+1)<<16)|(byteAt(i+2)<<8)|byteAt(i+3);}
    for(var j=16;j<64;j++){var x=w[j-15],y=w[j-2];w[j]=(w[j-16]+(rot(x,7)^rot(x,18)^(x>>>3))+w[j-7]+(rot(y,17)^rot(y,19)^(y>>>10)))|0;}
    var a=H[0],b=H[1],c=H[2],d=H[3],e=H[4],f=H[5],g=H[6],h=H[7];
    for(var j=0;j<64;j++){var t1=(h+(rot(e,6)^rot(e,11)^rot(e,25))+((e&f)^(~e&g))+K[j]+w[j])|0;
      var t2=((rot(a,2)^rot(a,13)^rot(a,22))+((a&b)^(a&c)^(b&c)))|0;
      h=g;g=f;f=e;e=(d+t1)|0;d=c;c=b;b=a;a=(t1+t2)|0;}
    var v=[a,b,c,d,e,f,g,h];for(var j=0;j<8;j++)H[j]=(H[j]+v[j])|0;
  }
  return H.map(function(n){return ('00000000'+(n>>>0).toString(16)).slice(-8);}).join('');
}
// Version is internal: the client sees only an owner- and position-scoped cursor.
var version,docKey;
if(end<total||Number(opts.offset)>0){
  version=readDigest(text);
  // Some browsers reduce time precision. The per-document marker also survives
  // a bridge switch, but not a reload of the same URL in the same tab.
  docKey=[__mcpPageToken(), String(performance.timeOrigin||'')];
}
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
  headings:headings,links:links.length?links:undefined,_read_version:version,_read_document:docKey,coverage:'rendered_page_text'});
})()
