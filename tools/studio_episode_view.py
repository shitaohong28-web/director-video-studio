"""Optional whole-episode SRT comparison for the offline review page.

Keep the controller in a Python view module so the same source seal that
covers preview generation also covers the code embedded in the HTML.
An operator-selected document is never part of signed media evidence.
"""

PANEL = """<details id="episode" hidden><summary>对照整期字幕 · 本地素材由多段拼成时使用</summary>
<p>选择完整访谈的 UTF-8 SRT（最多 2 MiB），再点「剪口」。按原话查找整期时间和前后文，只在当前页读取。定位结果供核听参考，不写入工程或审片结论。</p>
<div class="row"><input aria-label="整期字幕" type="file" id="episodeFile" accept=".srt">
<button type="button" id="clearEpisode">清除对照稿</button></div>
<small id="episodeStatus" role="status"></small><div id="episodeLines" aria-live="polite"></div>
</details>"""

STYLE = """#episode{margin:12px 0;padding:12px;border:1px solid #cfd7d0;background:white;border-radius:9px;overflow-wrap:anywhere}
#episode summary{cursor:pointer}#episode input{max-width:100%}#episode p{font-size:14px;margin:.4em 0}
#episodeLines section{margin:9px 0;padding:10px;border-left:3px solid #10765e;background:#f2f6f2}
#episodeLines details{max-height:36vh;overflow:auto}#episodeLines strong{color:#006453}"""

SCRIPT = r"""
// Locate phrases on a separate clock. Never turn a textual hint into an edit.
function episodeText(text) {
 const s=text.normalize("NFKC").toLowerCase().replace(/['’]/g,"");
 return [s.match(/[a-z0-9]+/g)||[],s.match(/[\u3400-\u9fff]/g)||[]];
}
function parseEpisode(text) {
 if(text.includes("\u0000")||text.includes("\ufffd")||text.length>2097152)throw Error();
 const rows=[], blocks=text.replace(/^\uFEFF/,"").replace(/\r\n?/g,"\n").trim().split(/\n[ \t]*\n+/);
 if(!blocks.length||blocks.length>20000)throw Error();
 const time=s=>{
   const m=/^(\d{1,3}):([0-5]\d):([0-5]\d)[,.](\d{3})$/.exec(s);
   if(!m)throw Error();
   return +m[1]*3600 + +m[2]*60 + +m[3] + +m[4]/1000;
 };
 for(const block of blocks){
   if(block.length>3000)throw Error();
   const lines=block.trim().split("\n");
   if(/^\d+$/.test(lines[0].trim()))lines.shift();
   if(lines.length<2||lines[0].length>96)throw Error();
   const parts=lines.shift().trim().split(/\s*-->\s*/);
   if(parts.length!==2)throw Error();
   const start=time(parts[0]),end=time(parts[1]),words=lines.join(" ").trim();
   if(!words||words.length>2000||end<=start||end-start>120||
        (rows.length && start<rows[rows.length-1].start))throw Error();
   rows.push({start,end,text:words});
 }
 return rows;
}
function episodeIndex(rows){
 // Unique phrases only. A repeated phrase has no known position.
 const branches=[{n:5,grams:new Map()},{n:7,grams:new Map()}];
 const recent=[[],[]];
 let tokens=0;
 for(let i=0;i<rows.length;i++){
   const channels=episodeText(rows[i].text);
   for(let lang=0;lang<2;lang++){
     const tail=recent[lang],{n,grams}=branches[lang];
     if(!channels[lang].length||(i && rows[i].start-rows[i-1].end>2.5))tail.length=0;
     for(const word of channels[lang]){
       if(++tokens>160000||word.length>96)throw Error();
       tail.push({word,i});
       if(tail.length<n)continue;
       const key=tail.map(v=>v.word).join(" ");
       grams.set(key,grams.has(key)?null:[tail[0].i,i]);
       tail.shift();
     }
   }
 }
 return {rows,branches};
}
function episodeMatch(index,cues,cut,before,otherCut) {
 const left=before?Math.max(otherCut,cut-12):cut;
 const right=before?cut:Math.min(otherCut,cut+12);
 const parts=cues.filter(c=>c.start>=left-.02&&c.end<=right+.02);
 if(!parts.length)return null;
 // Split translation and original into two independent streams. Never
 // concatenate the two languages to manufacture a match across a cut.
 const candidates=[];
 for(let lang=0;lang<2;lang++){
   const words=[], {n,grams}=index.branches[lang], rows=index.rows;
   for(const p of parts){
     for(const word of episodeText(p.text)[lang]){
       if(words.length>=1024||word.length>96)return null;
       words.push({word,start:p.start,end:p.end});
     }
   }
   const hits=[];
   for(let i=0;i<=words.length-n;i++){
     const key=words.slice(i,i+n).map(x=>x.word).join(" "),pair=grams.get(key);
     if(pair)hits.push({i,a:pair[0],b:pair[1]});
   }
   if(!hits.length)continue;
   if(lang===0&&!words.some(w=>/[a-z]/.test(w.word)))continue;
   const first=hits[0],last=hits[hits.length-1];
   // Require disjoint matching phrases and a consistent local order.
   if(last.i-first.i<n)continue;
   if(hits.some((h,i)=>i&&h.a<hits[i-1].a)||rows[last.b].end-rows[first.a].start>35)return null;
   const nearest=before?last.i+n-1:first.i;
   if(before?cut-words[nearest].end>3:words[nearest].start-cut>3)continue;
   if((before?words.length-1-nearest:nearest)>n)continue;
   candidates.push(before?last.b:first.a);
 }
 return candidates.length&&candidates.every(i=>i===candidates[0])?candidates[0]:null;
}
function setupEpisode(el,data){
 const cuts=data.checks.filter(item=>item.join===true);
 if(!cuts.length)return ()=>{};
 const panel=el("episode"), input=el("episodeFile"), lines=el("episodeLines"), status=el("episodeStatus");
 panel.hidden=false;
 const clock=t=>[Math.floor(t/3600),Math.floor(t/60)%60,Math.floor(t)%60].map(x=>String(x).padStart(2,"0")).join(":");
 let version=0,index=null,selectedCuts=[];
 function add(parent,kind,text){
   const node=document.createElement(kind);
   node.textContent=text;parent.appendChild(node);return node;
 }
 function draw(){
   lines.replaceChildren();
   if(!index)return;
   if(!selectedCuts.length){add(lines,"p","选择带有“原片跳剪”的一项，查看整期对应位置。");return}
   const rows=index.rows;
   for(const point of selectedCuts){
     const j=cuts.indexOf(point);
     const a=episodeMatch(index,data.cues,point.at,true,j?cuts[j-1].at:0);
     const b=episodeMatch(index,data.cues,point.at,false,j+1<cuts.length?cuts[j+1].at:Infinity);
     const block=add(lines,"section","");
     add(block,"b","试剪 "+clock(point.at)+" 附近");
     if(a===null||b===null){
       add(block,"p","两侧没有足够且唯一的原话可供定位。请核对版本和原声，或手动查找。");
       continue;
     }
     const show=(parent,i,highlight=false)=>{
       const row=rows[i];add(parent,highlight?"strong":"p",clock(row.start)+"　"+row.text);
     };
     const side=(name,i)=>{
       add(block,"p",name+" · 整期字幕 "+clock(rows[i].start)+" – "+clock(rows[i].end));
       if(i>0)show(block,i-1);
       show(block,i,true);
       if(i+1<rows.length)show(block,i+1);
     };
     side("剪口前",a);side("剪口后",b);
     if(a>=b||rows[b].start<=rows[a].end){
       add(block,"p",b<a?"整期字幕中的顺序相反，请确认重排后仍指向同一话题。":"两段字幕重叠或相邻，无法据此判断剪口长度。");
     }else{
       add(block,"p","两条整期字幕之间约 "+clock(rows[b].start-rows[a].end)+"。这是文本定位，需核对原片和回应对象。");
       if(b>a+1){
         const fold=add(block,"details","");
         add(fold,"summary","查看中间 "+(b-a-1)+" 条字幕");
         let next=a+1;
         const more=add(fold,"button","继续查看");
         more.type="button";
         more.onclick=()=>{
           more.remove();
           const end=Math.min(b,next+80);
           while(next<end)show(fold,next++);
           if(next<b)fold.appendChild(more);
         };
         fold.ontoggle=()=>{if(fold.open&&next===a+1)more.click()};
       }
     }
   }
 }
 function reset(){
   version++;index=null;lines.replaceChildren();status.textContent="";
 }
 el("clearEpisode").onclick=()=>{reset();input.value=""};
 input.onchange=async()=>{
   reset();const id=version, file=input.files[0];if(!file)return;
   try{
     if(!/\.srt$/i.test(file.name)||!file.size||file.size>2097152)throw Error();
     status.textContent="正在本机查找原话…";
     const text=await file.text();if(id!==version)return;
     index=episodeIndex(parseEpisode(text));
     status.textContent="已载入 "+index.rows.length+" 条字幕。时间取自所选文字稿，未核实与原片的同步关系。";
     draw();
   }catch{
     if(id!==version)return;
     reset();input.value="";
     status.textContent="无法读取这份字幕。请使用时间顺序正确的 UTF-8 SRT，最多 2 MiB、2 万条，超长稿可分段选择。";
   }
 };
 return parts=>{
   selectedCuts=parts.filter(p=>p.join===true);
   draw();
 };
}
const selectEpisode=setupEpisode(el,data);
"""
