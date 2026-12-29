"""Generate an offline, path-free ASR proofreader. All edits are exported to a new SRT."""
from __future__ import annotations

import json
import re

LABELS = {"QUIET": "低声", "CHECK_READING_TIME": "读速", "CHECK_NUMBER": "数字",
          "MULTIPLE_SENTENCES": "断句", "REPEATED": "重复", "LOW_TOKEN_PROBABILITY": "识别存疑"}


def page(raw, result, size):
    flags = {p["cue"]: [LABELS[name] for name in p["checks"]] for p in result["check_points"]}
    rows = []
    for block in re.split(r"\r?\n\r?\n", raw.decode("utf-8-sig").strip()):
        n, timing, phrase = block.split("\n", 2)
        rows.append([timing.strip(), phrase.strip(), flags.get(int(n), [])])
    if len(rows) != result["cues"]:
        raise ValueError("SPEECH_BAD_TIMING")
    config = {"rows": rows, "bytes": size, "sha": result["source_sha256"], "duration": result["duration_ms"]}
    # Escape even the closing script sequence in untrusted dialogue.
    values = json.dumps(config, ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
    return TEMPLATE.replace("__DATA__", values).encode("utf-8")


TEMPLATE = r"""<!doctype html>
<html lang="zh-Hans"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; media-src blob:; base-uri 'none'; form-action 'none'">
<title>校对自动字幕 · Director</title>
<style>
:root{--paper:#f6f5ed;--ink:#0e3936;--mid:#48645e;--line:#c5d5cb;--dark:#0d3432;--lime:#d4f97c}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.55 "Microsoft YaHei UI","Segoe UI",sans-serif}
header{background:var(--dark);color:#fffde9}.wrap{width:min(94%,1370px);margin:auto}.bar,.tools,.head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
header .bar{padding:15px 0}.logo{font:700 25px "Segoe UI",sans-serif;letter-spacing:-1px}.logo i{background:var(--lime);display:inline-block;width:27px;height:17px;clip-path:polygon(0 0,48% 50%,0 100%,0 0,49% 0,100% 50%,49% 100%,63% 50%,49% 0);margin-right:9px}
.stamp{font:600 14px monospace;letter-spacing:.07em;color:var(--lime)}h1{margin:25px 0 5px;font-size:clamp(26px,3.6vw,42px);line-height:1.3;letter-spacing:-.03em}
p{margin:0}main>p{color:var(--mid)}button,.pick{font-family:inherit;font-size:15px;font-weight:600;line-height:1.5;border:1px solid var(--line);color:var(--ink);background:#fffef9;cursor:pointer;padding:9px 15px;min-height:42px;border-radius:7px}
button:focus-visible,textarea:focus-visible,input:focus-visible,.pick:focus-within{outline:3px solid #dc7d36;outline-offset:2px}.primary,.pick{background:var(--lime);font-weight:700;color:#103835;border-color:transparent}button:disabled{opacity:.5;cursor:default}
.layout{display:grid;grid-template-columns:minmax(300px,.97fr) minmax(360px,1.12fr);gap:30px;align-items:start;margin:24px 0 50px}
aside{position:sticky;top:18px}.monitor{background:var(--dark);color:#fffdf4;border-radius:14px;overflow:hidden}
.movie{position:relative;background:#071f1e;display:grid;place-items:center;aspect-ratio:16 / 9;overflow:hidden}
video{display:block;width:100%;max-height:100%;height:100%;object-fit:contain}.empty{padding:7%;background:radial-gradient(ellipse at 90% 100%,#205b4c,#0a302f);position:absolute;inset:0;display:flex;gap:12px;flex-direction:column;justify-content:center}
.empty b{font-size:clamp(20px,2vw,30px)}.empty span{color:#cfe1d4}.toolbar{padding:17px 20px;display:flex;flex-wrap:wrap;gap:13px;align-items:center}.pick{position:relative;display:inline-flex;gap:6px;align-items:center;overflow:hidden}.pick input{position:absolute;inset:0;opacity:0;width:100%;cursor:pointer}
#status{flex:1 1 160px;font-size:14px;color:#dfebe1}.tips{margin:18px 0;background:#e5efe4;border-radius:10px;padding:17px 20px;font-size:15px}.tips p{margin-top:7px}
.head{margin-bottom:12px}.head strong{font-size:22px}.head span{font-size:14px;color:var(--mid)}.tools{justify-content:flex-start;margin-bottom:15px}.tools button.active{background:#184f47;color:white;border-color:#184f47}.row{padding:14px 16px;border-radius:10px;border:1px solid var(--line);background:#fffef9;margin-bottom:12px}.row.focus{border-color:#247063;box-shadow:inset 4px 0 #247063}
.meta{display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin-bottom:10px}.clock{font:600 14px/1.4 Consolas,monospace;padding:6px 10px;min-height:36px;background:#e5f0e9;border-color:transparent}
.chip{padding:4px 9px;background:#ffe8b6;color:#744405;font-weight:600;font-size:13px;border-radius:5px}.id{font:14px Consolas,monospace;color:var(--mid)}
textarea{resize:vertical;display:block;font:18px/1.52 "Microsoft YaHei UI","Segoe UI",sans-serif;width:100%;border:1px solid transparent;background:transparent;min-height:59px;color:var(--ink);padding:4px 6px;border-radius:4px;overflow-wrap:anywhere}textarea:hover,textarea:focus,textarea.edited{background:#f3f6ee;border-color:var(--line)}
.small{color:var(--mid);font-size:14px}.reset{font-weight:500;margin-left:auto;padding:4px 8px;min-height:34px;font-size:14px;border:0;background:transparent;text-decoration:underline}.saved{border-top:1px solid var(--line);padding-top:14px;color:var(--mid);font-size:14px}
.reading{font-size:clamp(17px,1.7vw,25px);line-height:1.5;padding:16px 20px;overflow-wrap:anywhere;color:#fffde9;background:#134640}.reading small{display:block;font:600 13px Consolas,monospace;color:var(--lime);margin-bottom:8px}.movie.sound{aspect-ratio:auto}.movie.sound video{height:61px;order:2}.movie.sound .reading{width:100%;min-height:110px;padding:25px 20px;align-self:center;background:#0c3732}.movie.sound .reading span{display:block}.row.playing{box-shadow:inset 4px 0 #388271;border-color:#347765;background:#f6ffe8}.nav{display:flex;gap:6px;flex-wrap:wrap;margin-left:auto}.nav button{font-size:14px;padding:8px 10px}.nav button[disabled]{opacity:.44}.reading mark{background:none;color:inherit}
@media(max-width:515px){.stamp{display:none}.nav{margin-left:0}header .bar{padding:10px 0}h1{margin-top:18px}}
[hidden]{display:none!important} @media(max-width:810px){.layout{display:flex;flex-direction:column;gap:12px}.layout>*{width:100%}aside{position:static}.wrap{width:92%}.stamp{font-size:12px}.tips{padding:12px}header .bar{gap:13px}.row{padding:12px}.toolbar{padding:12px}.empty{padding:6%}.empty span{font-size:14px}.clock{font-size:13px}.logo{font-size:21px}.head strong{font-size:20px}}
.hint{background:#e7effc;color:#234268;padding:10px 12px;font-size:14px;overflow-wrap:anywhere;border-radius:7px;margin:0 0 8px}.reference{margin:16px 0 6px;border-top:1px solid var(--line);padding-top:12px}.reference summary{cursor:pointer;font-weight:600}.reference .tools{margin:10px 0}.reference .pick{background:#fffef9;border-color:var(--line)}.reference p{font-size:14px;color:var(--mid)}
</style></head><body>
<header><div class="wrap bar"><div class="logo"><i></i>Director</div><div class="stamp">R21　/　本机校对</div><button class="primary" id="save">另存修订稿 ↓</button></div></header>
<main class="wrap"><h1>校对自动字幕</h1><p>先核对黄色标记，再通读全稿。点击时间会多播放前后各一秒。</p>
<div class="layout"><aside><div class="monitor">
<div class="movie" id="screen"><video controls preload="metadata" playsinline id="media"></video><div id="empty" class="empty"><b>对着原声改字</b><span>选取转录时使用的原片或录音。素材只在当前浏览器里播放。</span></div><div class="reading" id="audioCue" hidden></div></div>
<div class="reading" id="videoCue" hidden></div>
<div class="toolbar"><label class="pick">选择原片<input id="pick" type="file" accept="video/*,audio/*" aria-label="选择要复听的同一份原片"></label><span id="status" role="status">可先改字，再选择素材核听。</span></div></div>
<details class="reference"><summary>有原稿？对照用词</summary><div class="tools"><label class="pick">选择对照稿<input id="reference" type="file" accept=".txt,.srt" aria-label="选择本机对照稿"></label><button id="again" hidden>重新比较</button><button id="clear" hidden>移除</button></div><p id="refnote" role="status">选择同一段的 UTF-8 TXT 或 SRT。在本机比较用词，忽略大小写和常见标点。只标疑点，不自动替换。</p></details>
<div class="tips"><b>修订后怎么继续？</b><p>点「另存修订稿」保留新的 SRT，回工作室的「访谈选段」导入它，重新生成两版。起止时间保持不变。</p></div><p class="saved" id="note" role="status">原始识别稿保留在本机。建议核对姓名、数字、断句和口音。</p></aside>
<section aria-label="识别原稿"><div class="head"><strong id="count"></strong><span id="changed">尚未修改</span></div>
<div class="tools"><button id="all" class="active" aria-pressed="true">完整字幕</button><button id="flag" aria-pressed="false">优先核听</button><button id="diff" aria-pressed="false" hidden>稿件差异</button><div class="nav" id="jumps"><button id="back" aria-label="上一条优先核听">上一处</button><button id="forward" aria-label="下一条优先核听">下一处</button></div></div><div id="rows"></div><p id="none" hidden>没有被自动标记的句子，请再听一遍完整素材。</p></section>
</div></main>
<script>
'use strict'
const doc=__DATA__,items=doc.rows,$=id=>document.getElementById(id),v=$('media'),statusLine=$('status')
const controls=[],edited=new Set(),saved=items.map(row=>row[1]),unsaved=new Set()
let src='',end=null,prior=null,loaded=false,pickId=0,dirty=false
function toSec(t){const a=t.replace(',','.').split(':');return Number(a[0])*3600+Number(a[1])*60+Number(a[2])}
function tag(name,value,css){const t=document.createElement(name);t.textContent=value;if(css)t.className=css;return t}
let active=-1,screen=null
function showCue(force=false){
 if(!loaded||!screen)return
 let lo=0,hi=controls.length-1,idx=-1
 while(lo<=hi){const mid=(lo+hi)>>1,row=controls[mid]
  if(v.currentTime<row.start)hi=mid-1
  else if(v.currentTime>=row.stop)lo=mid+1
  else{idx=mid;break}}
 if(!force&&idx===active)return
 if(active!==-1)controls[active].node.classList.remove('playing')
 active=idx
 if(idx!==-1)controls[idx].node.classList.add('playing')
 const at=new Date(Math.round(v.currentTime*1000)).toISOString().slice(11,19)
 screen.replaceChildren(tag('small',idx<0?'原声 · '+at:('第 '+(idx+1)+' / '+items.length+' 句 · '+items[idx][0].split(' --> ')[0].replace(',','.'))),
   tag('span',idx<0?'这段没有字幕':controls[idx].text.value))
}
let queue=[]
function filter(f){
 const diff=f==='diff'
 queue=controls.filter((row,i)=>diff?!row.hint.hidden:items[i][2].length)
 for(const [i,row] of controls.entries())row.node.hidden=diff?row.hint.hidden:!!f&&!items[i][2].length
 for(const key of ['all','flag','diff']){
  const selected=key===(diff?'diff':(f?'flag':'all'))
  $(key).classList.toggle('active',selected);$(key).setAttribute('aria-pressed',String(selected))
 }
 $('jumps').hidden=queue.length<2
 $('none').hidden=!(f&&queue.length===0)
}
function edit(index){const field=controls[index].text
 if(field.value!==items[index][1])edited.add(index);else edited.delete(index)
 field.classList.toggle('edited',edited.has(index));controls[index].undo.hidden=!edited.has(index)
 $('changed').textContent=edited.size?'已修改 '+edited.size+' 句':'尚未修改'
 if(field.value===saved[index])unsaved.delete(index);else unsaved.add(index)
 dirty=unsaved.size>0;showCue(true)
 if(ref.length)$('refnote').textContent='字幕已更改。点击「重新比较」更新差异。'
 $('note').textContent=edited.size?'请另存修订稿。原始识别稿保持不变。':'已恢复原始识别稿。'}
function listen(node,times){if(!loaded){statusLine.textContent='请先选择本次使用的原片或录音。';$('pick').focus();return}
 if(prior)prior.classList.remove('focus');prior=node;node.classList.add('focus')
 end=Math.min(v.duration,toSec(times[1])+1);v.currentTime=Math.max(0,toSec(times[0])-1)
 v.play().catch(e=>{if(e.name==='AbortError')return;statusLine.textContent='请在播放器上点击播放。'})}
v.onseeked=()=>showCue(true)
v.ontimeupdate=()=>{showCue();if(end!==null&&v.currentTime>=end){end=null;v.pause()}}
$('pick').onchange=async e=>{
 const f=e.target.files[0];if(!f)return
 const id=++pickId;v.pause();end=null;loaded=false
 v.onloadedmetadata=null;v.onerror=null;screen=null
 if(active!==-1)controls[active].node.classList.remove('playing')
 if(prior)prior.classList.remove('focus')
 active=-1;prior=null;$('screen').classList.remove('sound');$('audioCue').hidden=true;$('videoCue').hidden=true
 v.removeAttribute('src');v.load();if(src)URL.revokeObjectURL(src);$('empty').hidden=false
 if(f.size!==doc.bytes){statusLine.textContent='文件大小不同，请选择转录时使用的原片。';return}
 const strong=f.size<=96*1024*1024&&window.crypto&&window.crypto.subtle
 if(strong){
  statusLine.textContent='正在本机核对文件…'
  try{const sum=await crypto.subtle.digest('SHA-256',await f.arrayBuffer())
   if(id!==pickId)return
   if(Array.from(new Uint8Array(sum),n=>n.toString(16).padStart(2,'0')).join('')!==doc.sha){statusLine.textContent='内容与原片不同，请重新选择。';return}
  }catch{statusLine.textContent='文件未能核验，请重试。';return}
 }
 src=URL.createObjectURL(f);v.onloadedmetadata=()=>{if(id!==pickId)return
   const audio=!v.videoWidth&&/^audio\//.test(f.type)
   $('screen').classList.toggle('sound',audio);screen=$(audio?'audioCue':'videoCue');screen.hidden=false
   loaded=true;$('empty').hidden=true;showCue(true);statusLine.textContent=strong?'文件已核对，点击时间复听。':'只核对了文件大小，请本人确认原片。'}
 v.onerror=()=>{if(id!==pickId)return;loaded=false;if(screen)screen.hidden=true;statusLine.textContent='此格式无法在浏览器播放，可在本机播放器核对。'}
 v.src=src
}
const flagged=items.filter(r=>r[2].length).length
$('count').textContent=items.length+' 句字幕';$('flag').textContent='优先核听　'+flagged
items.forEach(([time,caption,flags],idx)=>{
 const times=time.split(' --> '),node=tag('article','','row'),bar=tag('div','','meta'),stamp=tag('button','▶ '+times[0].replace(/^00:/,'').slice(0,-1)+' – '+times[1].replace(/^00:/,'').slice(0,-1),'clock')
 stamp.onclick=()=>listen(node,times);bar.append(tag('span',String(idx+1).padStart(2,'0'),'id'),stamp)
 flags.forEach(x=>bar.append(tag('span',x,'chip')))
 const text=tag('textarea',''),undo=tag('button','还原','reset')
 text.value=caption;text.rows=Math.max(2,Math.ceil(caption.length/28));text.setAttribute('aria-label','第 '+(idx+1)+' 句');text.oninput=()=>edit(idx)
 undo.hidden=true;undo.onclick=()=>{text.value=caption;edit(idx)}
 const hint=tag('p','','hint');hint.hidden=true
 bar.append(undo);node.append(bar,hint,text);$('rows').append(node);controls.push({node,text,undo,stamp,hint,start:toSec(times[0]),stop:toSec(times[1])})
})
filter(false)
$('diff').onclick=()=>filter('diff')
// Compare a deliberately chosen local script. This never rewrites text or timings.
function words(s){
 return s.normalize('NFKC').replace(/[’‘]/g,"'").match(/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]|(?:(?![\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}])[\p{L}\p{M}\p{N}])+(?:'[\p{Script=Latin}\p{N}]+)*/gu)||[]
}
function align(left,right){
 const n=left.length,m=right.length
 if(!n||!m)throw Error('没有可比较的文字，请检查文本编码或换成完整的同语种稿件。')
 if(n>4096||m>4096||n*m>6250000)throw Error('稿件太长。请选用较短的同段原稿，或直接逐句校对。')
 const L=left.map(x=>x.word.toLowerCase()),R=right.map(x=>x.toLowerCase())
 // Unit-cost edits. Bound both the backtrace and temporary rows.
 const trace=new Uint8Array(n*m),d=Uint16Array.from({length:m+1},(_,i)=>i)
 for(let i=1;i<=n;i++){
  let diagonal=d[0];d[0]=i
  for(let j=1;j<=m;j++){
   const top=d[j],sub=diagonal+Number(L[i-1]!==R[j-1]),del=top+1,ins=d[j-1]+1
   diagonal=top;d[j]=Math.min(sub,del,ins)
   trace[(i-1)*m+j-1]=d[j]===sub?0:(d[j]===del?1:2)
  }
 }
 if(d[m]>Math.max(n,m)*.58)throw Error('差异过大，无法可靠对齐。请选择同一段、同一语言的稿件。')
 const diff=new Map()
 let block=null
 for(let i=n,j=m;i||j;){
  const op=!i?2:(!j?1:trace[(i-1)*m+j-1])
  if(op===0&&L[i-1]===R[j-1]){i--;j--;block=null;continue}
  const k=left[Math.max(0,i-1)].index,h=diff.get(k)||[]
  if(!diff.has(k))diff.set(k,h)
  const a=op===2?'':left[--i].word,b=op===1?'':right[--j]
  if(!block||block.k!==k){block={k,a:[],b:[]};h.unshift(block)}
  if(a)block.a.unshift(a)
  if(b)block.b.unshift(b)
 }
 for(const [key,list] of diff){
  diff.set(key,list.slice(0,8).map(part=>{
   const a=part.a.join(' '),b=part.b.join(' ')
   return a&&b?a+' → '+b:(a?'只在字幕中有 '+a:'对照稿多出 '+b)
  }))
 }
 return diff
}
let ref=[],refId=0
function resetRef(label){
 ref=[];$('refnote').textContent=label;$('diff').hidden=true;$('again').hidden=true;$('clear').hidden=true
 for(const row of controls){row.hint.hidden=true;row.hint.textContent=''}
 filter(false)
}
function compare(){
 let diff
 try{
  const left=controls.flatMap((el,i)=>words(el.text.value).map(word=>({word,index:i})))
  diff=align(left,ref)
 }catch(e){resetRef(e.message);return}
 for(const [i,row] of controls.entries()){
  const parts=diff.get(i)
  row.hint.hidden=!parts;row.hint.textContent=parts?'字幕与对照稿　'+parts.join('　·　').slice(0,320):''
 }
 $('diff').hidden=!diff.size;$('diff').textContent='稿件差异　'+diff.size
 $('again').hidden=false;$('clear').hidden=false
 $('refnote').textContent=diff.size?'有 '+diff.size+' 句附近存在用词差异。箭头右侧是对照稿，请听原声后手动改字。':'用词对照未发现差异。标点、时间、语义仍需核对。'
 filter(diff.size?'diff':false)
}
$('clear').onclick=()=>{refId++;resetRef('对照稿已移除，字幕编辑保留。')}
$('again').onclick=compare
$('reference').onchange=async e=>{
 const f=e.target.files[0];if(!f)return
 e.target.value='';const id=++refId;resetRef('正在本机比较…')
 if(f.size>1024*1024){resetRef('文件超过 1 MiB，请使用更小的对照稿。');return}
 try{
  let t=new TextDecoder('utf-8',{fatal:true}).decode(await f.arrayBuffer())
  if(id!==refId)return
  if(/\.srt$/i.test(f.name)){
   const blocks=t.trim().split(/\r?\n\s*\r?\n/)
   const matches=blocks.map(block=>block.match(/^(?:\d+\s+)?\d{2}:\d\d:\d\d[,.]\d{3}\s+-->\s+\d{2}:\d\d:\d\d[,.]\d{3}[^\r\n]*\r?\n([\s\S]+)$/))
   if(matches.some(m=>!m))throw Error()
   t=matches.map(m=>m[1]).join(' ')
  }else if(!/\.txt$/i.test(f.name))throw Error()
  if(t.length>80000){resetRef('文本太长，请选择较短的同段稿件。');return}
  ref=words(t);compare()
 }catch{if(id===refId)resetRef('没有读到有效的 UTF-8 TXT 或 SRT，请检查文件与格式。')}
}
function step(delta){
 const pos=queue.findIndex(row=>row.node===prior)
 const row=queue[(pos<0?(delta>0?0:queue.length-1):(pos+delta+queue.length)%queue.length)]
 if(row){row.node.scrollIntoView({block:'center'});row.stamp.focus({preventScroll:true});row.stamp.click()}
}
$('back').onclick=()=>step(-1);$('forward').onclick=()=>step(1)
$('all').onclick=()=>filter(false);$('flag').onclick=()=>filter(true)
$('save').onclick=()=>{
 const rows=[]
 for(const [i,el] of controls.entries()){
  const text=el.text.value.trim()
  if(!text||/[\x00-\x1f{}\\]|-->/.test(text)){filter(false);el.text.focus();$('note').textContent='请检查第 '+(i+1)+' 句。字幕须为非空单行纯文本。';return}
  rows.push((i+1)+'\n'+items[i][0]+'\n'+text+'\n')
 }
 const b=new Blob([rows.join('\n')],{type:'text/plain;charset=utf-8'})
 if(b.size>1024*1024){$('note').textContent='字幕超过 1 MiB，请缩短文字后再试。';return}
 const a=document.createElement('a');a.href=URL.createObjectURL(b);a.download='字幕修订-'+new Date().toISOString().replace(/\D/g,'').slice(0,14)+'.srt'
 a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000);dirty=false
 controls.forEach((row,i)=>saved[i]=row.text.value);unsaved.clear()
 $('note').textContent='已请求另存 SRT。请在浏览器下载记录中确认，再导回工作室。'
}
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue=''}})
</script></body></html>"""
