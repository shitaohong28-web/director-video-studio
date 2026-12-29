"""Build a local-only viewing checklist for an unapproved interview preview."""
from __future__ import annotations
from fractions import Fraction as F
import json
import math
from pathlib import Path

from subtitle_guard import audit_subtitles

RATE = 8000


def _rms(pcm):
    if not pcm or any(not math.isfinite(x) for x in pcm):
        raise ValueError("无法量取短句音量。")
    return round(10*math.log10(max(1e-12,sum(x*x for x in pcm)/len(pcm))), 2)


def short_spans(plan, runs, fps):
    spans = [(F(r["program_frame"])/fps, F(r["program_frame"]+r["out_frame"]-r["in_frame"])/fps,
              F(r["in_frame"]-r["program_frame"])/fps) for r in runs]
    eligible = []
    for turn in plan.get("dialogue_turns", []):
        a,b = (F(str(turn[k])) for k in ("start","end"))
        if F(1,4) <= b-a <= 1:
            eligible.append((a,b))
    windows = []
    for start,stop in sorted(eligible, key=lambda x:x[1]-x[0])[:48]:
        row = next((s for s in spans if s[0]<=start and stop<=s[1]), None)
        if not row:
            continue
        windows.append((start,stop,row))
    return len(eligible), windows


def short_turns(source, movie, plan, runs, fps):
    """Inspect brief original turns even when a subtitle has since been regrouped."""
    from t19_content_sync import _decode_mono_f32_pcm, _cross_correlate_lag_ms
    from media_policy import require_isolated
    require_isolated()
    eligible, windows = short_spans(plan,runs,fps)
    observations = []
    for start,stop,row in windows:
        a,b = max(start-1,row[0]), min(stop+1,row[1])
        block = _decode_mono_f32_pcm(movie, float(a), float(b-a), rate=RATE)
        i,j = round((start-a)*RATE), round((stop-a)*RATE)
        if len(block)<j-8:
            raise ValueError("短句声轨窗口不完整，请重新核对音频时间轴。")
        level = _rms(block[i:j])
        surrounding = [x for x in [block[:i],block[j:]] if len(x)>=RATE//4]
        context = max((_rms(x) for x in surrounding),default=None)
        quiet = level <= -46 and (context is None or context - level >= 14)
        result = {"start":float(start), "end":float(stop), "dbfs":level, "neighbor_dbfs":context,
                  "status":"CHECK_LOW_LEVEL" if quiet else "MEASURED"}
        if quiet:
            reference = _decode_mono_f32_pcm(source, float(start+row[2]), float(stop-start), rate=RATE)
            lag, corr = _cross_correlate_lag_ms(reference,block[i:j],rate=RATE)
            result.update(source_dbfs=_rms(reference), lag_ms=lag, corr=corr)
        observations.append(result)
    return {"eligible":eligible,"measured":len(observations),"items":observations,
            "limit":"At most 48 shortest continuous 0.25–1 s turns. Level is not speech recognition."}


def subtitle_audit(plan, fps):
    settings = (plan.get("chunk_cache") or {}).get("render_settings") or {}
    wide = settings.get("width",0) > 0 and settings["width"]*9 == settings.get("height",0)*16
    limit = 24 if plan.get("caption_layout")=="zh_above_en_v1" else 19 if wide else 18
    return audit_subtitles(None, plan, max_units_per_line=limit, fps=float(fps))


_LABELS = {
    "CUT_OPEN_CLAUSE":"句尾可能未完", "CUT_SPANS_TURN":"对白跨剪口", "CUT_NEEDS_SETUP":"核对前提",
    "CUT_ACTIVE_AUDIO":"剪口两端有声", "CUT_EDGE_UNKNOWN":"剪口缺样本",
    "CUT_LEVEL_STEP":"接话音量起伏",
    "TRANSLATION_NEGATION":"核对否定语气", "TRANSLATION_CONDITION":"核对翻译条件",
    "BILINGUAL_UNPAIRED":"核对双语配对",
    "LEVEL_UNMEASURED":"音量样本不完整", "POSSIBLE_DROPOUT":"短暂缺声风险",
    "LEVEL_DROP":"音量明显降低", "PEAK_RISK":"峰值偏高", "QUIET_CAPTION":"有字幕的低声段",
    "QUIET_TURN":"低声短句", "SYNC_UNMEASURED":"声音对照待复核", "PICTURE_UNMEASURED":"画面对照待复核",
    "LOW_PREVIEW_LUMA":"画面较暗", "RAPID_CHANGE":"画面变化较快", "SUBTITLE_GAP":"短暂字幕空隙",
    "SUBTITLE_TRUNCATED_TRAILING":"核对句尾", "BRIEF_CAPTION":"短字幕", "SUBTITLE_LINE_COUNT_EXCEEDED":"字幕行数",
    "SUBTITLE_LINE_WIDTH_EXCEEDED":"字幕宽度", "SUBTITLE_CPS_EXCEEDED":"阅读速度",
    "SUBTITLE_CROSSES_CUT_BOUNDARY":"跨剪口字幕", "SHORT_SHOT":"短镜头",
}


def _review_checks(report, fps):
    from studio_preview_audit import locate
    from interview_review import join_context
    review = report["technical_review"]
    checks = []
    for join in join_context(report["runs"], fps):
        t = join["program_sec"]
        row = locate(dict(program_range_sec=[t,t]),report["runs"],fps,review["total_frames"])
        a, b = join["source_out"], join["next_source_in"]
        note, gap = "核对剪口两侧的问答、画面和气口。", None
        if b > a:
            note = (f"本地原片从 {a:.2f} 秒接至 {b:.2f} 秒，跳过 {b-a:.2f} 秒。"
                    "若素材由多段拼成，请另对照整期时间。"
                    "回看中间内容，确认没有省掉关键问题、否定或限制条件。")
            gap = [a, b]
        elif b < a:
            note = f"从原片 {a:.2f} 秒回到 {b:.2f} 秒。请核对重排后的时间顺序和回应对象。"
        checks.append(dict(at=t,kind="cut",label="原片跳剪",join=True,note=note,source_gap=gap,
                           window=row["listening_range_sec"],sources=row["source_ranges_sec"]))
    for item in review["issues"]:
        code = item["code"]
        a,b = item["program_range_sec"]
        label = _LABELS.get(code, "字幕复核" if item["kind"]=="text" else "画面复核")
        note = item.get("detail") or f"核对预览第 {a:.2f} 至 {b:.2f} 秒。"
        if item["severity"] == "UNKNOWN":
            note = "技术检查未能确认。" + note
        elif item.get("preview_dbfs") is not None and item.get("source_dbfs") is not None:
            note += f"起始窗口预览 {item['preview_dbfs']:.1f} dBFS，原片 {item['source_dbfs']:.1f} dBFS。"
        checks.append(dict(at=a,kind=item["kind"],label=label,note=note,
                           priority=item.get("priority")=="HIGH" or item["severity"] in ("UNKNOWN","FAIL"),
                           window=item["listening_range_sec"],sources=item["source_ranges_sec"]))
    return sorted(checks,key=lambda c:c["at"])


def _listening_groups(checks, runs, fps):
    """Retain every finding. Combine only overlapping short playback windows."""
    from studio_preview_audit import source_ranges
    groups = []
    for index, item in sorted(enumerate(checks), key=lambda pair: (pair[1]["window"][0], pair[0])):
        start, stop = item["window"]
        if (groups and start <= groups[-1]["window"][1]
                and max(stop,groups[-1]["window"][1])-groups[-1]["window"][0] <= 8):
            group = groups[-1]
            group["window"][1] = max(group["window"][1],stop)
        else:
            group = {"window":[start,stop],"members":[]}
            groups.append(group)
        group["members"].append(index)
    for group in groups:
        parts = [checks[i] for i in sorted(group["members"])]
        labels = list(dict.fromkeys(part["label"] for part in parts))
        group.update(at=parts[0]["at"],kind="group",label=" · ".join(labels),
                     note=parts[0]["note"] if len(parts)==1 else f"这段包含 {len(parts)} 项，查看播放器下的明细或按分类单独核对。",
                     sources=source_ranges(runs,fps,*group["window"]))
    return sorted(groups,key=lambda g:g["at"])


def checklist(plan, report):
    metrics = report["measurements"]
    fps = F(metrics["fps_rational"])
    cues = [{"id": c["id"], "start":float(F(str(c["start"]))),"end":float(F(str(c["end"]))),
             "text":c["text"]} for c in plan["entities"] if c["type"]=="SUBTITLE"]
    cues.sort(key=lambda c:c["start"])
    if "technical_review" in report:
        review = report["technical_review"]
        checks = _review_checks(report,fps)
        return dict(cues=cues, checks=checks, groups=_listening_groups(checks,report["runs"],fps),
                    sha=report["video_sha256"],
                    source_sha=report["source_sha256"],source_bytes=report.get("source_bytes"),
                    status=review["status"],unknown=review["unknown_count"],
                    frames=review["picture_frames"],total=review["total_frames"],windows=review["audio_windows"],
                    seconds=review["audio_seconds"],samples=review["caption_samples"],
                    quiet_checks=metrics["short_turns"]["measured"],caption_warning_count=review["subtitle_warnings"])
    indexed = {c["id"]:c for c in cues}
    audit = subtitle_audit(plan, fps)
    if audit["error_count"]:
        raise ValueError("字幕时间、文字或对话审计失败。")
    checks = []
    def add(at, kind, label, note):
        checks.append(dict(at=round(float(at),3),kind=kind,label=label,note=note))

    for run in report["runs"][1:]:
        add(run["program_frame"]/fps, "cut", "原片跳剪",
            f"接至原片第 {float(run['in_frame']/fps):.2f} 秒，核对问答、画面和气口。")
    for issue in (metrics.get("join_scan") or {}).get("advisories", []):
        if issue.get("code") == "RAPID_CHANGE":
            add(issue["start_frame"]/fps, "cut", "画面变化较快", "请核对这是动作还是短促换镜，尤其注意剪口两侧。")
    names = {"SUBTITLE_LINE_COUNT_EXCEEDED":"字幕行数", "SUBTITLE_LINE_WIDTH_EXCEEDED":"字幕宽度",
             "SUBTITLE_CPS_EXCEEDED":"阅读速度", "SUBTITLE_CROSSES_CUT_BOUNDARY":"跨剪口字幕"}
    for warning in audit["warnings"]:
        cue = indexed.get(warning.get("id")) or {}
        add(cue.get("start", warning.get("start",0)), "text", names.get(warning["code"],"字幕复核"),
            str(warning["detail"])[:180])
    for c in cues:
        length = c["end"]-c["start"]
        if length < 1-1e-6:
            add(c["start"], "text", "短字幕", f"停留 {length:.2f} 秒，请核对是否能读完。")
    for item in metrics["short_turns"]["items"]:
        if item["status"]=="CHECK_LOW_LEVEL":
            add(item["start"], "sound", "低声段",
                f"预览 {item['dbfs']:.1f} dBFS，原片 {item['source_dbfs']:.1f} dBFS。核对听写和断句。")
    for tag, value in (("画面对照", metrics["picture"]["status"]),
                       ("声音对照", metrics["audio"]["audio_event_sync"]["status"])):
        if value != "PASS":
            add(0,"check",tag+"待复核","技术检查未能确认，需全片人工检查。")
    return dict(cues=cues,checks=sorted(checks,key=lambda x:x["at"]),sha=report["video_sha256"],
                frames=metrics["picture"].get("compared_primary_frames",0),
                total=metrics["frame_count"], windows=len(metrics["audio"]["windows"]),
                quiet_checks=metrics["short_turns"]["measured"], caption_warning_count=audit["warning_count"])


def write_view(path, plan, report):
    import studio_episode_view as episode
    data = checklist(plan,report)
    # Untrusted input goes through a non-executable JSON element and textContent.
    payload = json.dumps(data,ensure_ascii=False,allow_nan=False).replace("<","\\u003c").replace(">","\\u003e")
    template = (_TEMPLATE.replace("__EPISODE_PANEL__", episode.PANEL)
                .replace("__EPISODE_STYLE__", episode.STYLE)
                .replace("__EPISODE_SCRIPT__", episode.SCRIPT))
    Path(path).write_text(template.replace("__VIEW_DATA__",payload),encoding="utf-8")
    return {"items":len(data["checks"]),"listening_groups":len(data.get("groups",data["checks"])),
            "subtitle_warnings":data["caption_warning_count"],
            "brief_cues":sum(row["label"]=="短字幕" for row in data["checks"]),
            "quiet_turns":sum(row["label"] in ("低声段","低声短句") for row in data["checks"])}


_TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; media-src 'self' file: blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>本地试剪 · 核听清单</title>
<style>
*{box-sizing:border-box}body{margin:auto;max-width:1350px;padding:26px;background:#f5f4ef;color:#18312d;font:16px/1.6 system-ui,"Microsoft Yahei",sans-serif}
header,nav,aside h2,.row{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
header{border-bottom:1px solid #cfd7d0;padding:0 0 18px}strong,time,code{font-variant-numeric:tabular-nums}
header span{color:#7b5216;background:#ffedc6;padding:3px 12px;border-radius:24px;font-size:14px}
main{display:grid;grid-template-columns:minmax(0,1.8fr) minmax(325px,1fr);gap:24px;margin-top:25px}
h1{font-size:clamp(22px,2.6vw,32px);line-height:1.28;margin:0 0 8px}
h2{font-size:20px;margin:0 0 11px}p{margin:6px 0 16px}small,code{color:#4d625b;font-size:13px}
.frame{background:#071a18;border-radius:15px;overflow:hidden}video{display:block;width:100%;aspect-ratio:16/9;max-height:54vh;background:black}
#caption{color:#fff;white-space:pre-line;overflow-wrap:anywhere;font-size:clamp(16px,1.6vw,21px);text-align:center;min-height:4.35em;padding:.48em .8em}
.row{margin:14px 0}button,select{cursor:pointer;font:inherit;color:inherit;background:white;border:1px solid #c6d1ca;border-radius:9px;padding:7px 11px}
button:hover,button:focus-visible,select:focus-visible{border-color:#087459;outline:2px solid #087459;outline-offset:0}
aside{background:#fff;border:1px solid #d8ded8;border-radius:14px;padding:15px;align-self:start}
nav{justify-content:start;gap:6px;font-size:14px}nav button[aria-pressed=true]{background:#006453;color:white;border-color:#006453}
#list{max-height:65vh;overflow:auto;margin-top:10px;padding:3px}
#list button{display:grid;grid-template-columns:73px 1fr;align-items:baseline;width:100%;text-align:left;border:1px solid transparent;border-top-color:#e3e9e3;border-radius:4px;margin:3px 0;padding:12px 7px}
#list button:hover,#list button[aria-current=true]{background:#e6f3ea}#list small{display:block;grid-column:2;font-size:14px;overflow-wrap:anywhere}
time{color:#006453;font-family:monospace}#help{font-size:14px;color:#994713}code{word-break:break-all}
#compare{margin:12px 0;border:1px solid #cfd7d0;padding:12px;background:#fff;border-radius:9px}
#compare summary{cursor:pointer}#compare input{max-width:100%}#original{max-height:40vh;background:#071a18}
#original[hidden],#compare[hidden]{display:none}#links{display:flex;gap:6px;flex-wrap:wrap}
#links button{font-size:14px}.transport{justify-content:start;gap:7px;font-size:14px;margin:12px 0}
.transport button:last-child{background:#134740;color:white}button:disabled{opacity:.45;cursor:default}
#part{margin-left:auto;min-width:3.5em}#detail{padding:9px 13px;background:#e3efe6;border-radius:8px;overflow-wrap:anywhere;font-size:14px}
#detail p{margin:4px 0}#detail b{color:#006453;margin-right:8px}#list button.seen time:after{content:' ·';font-weight:900}#compare small{display:block;margin-top:5px}#stats{margin-bottom:4px}
@media(max-width:820px){body{padding:14px}main{grid-template-columns:minmax(0,1fr);gap:16px}#list{max-height:none}#caption{font-size:16px}}
__EPISODE_STYLE__
</style></head>
<body><header><strong>Director Video Studio　/　本机审片</strong><span>素材预览 · 等待本人看听</span></header>
<main><section><h1>先完整看一遍，再复查剪口</h1>
<p>点击复查项回放前后语境，再对照对应的原片片段。字幕来自登记的转录，请核对原声与画面。</p>
<div class="frame"><video id="player" controls preload="none" playsinline src="preview.mp4"></video>
<div id="caption">播放时显示对白文本</div></div>
<div class="row"><button type="button" id="back">回看 5 秒</button>
<label>速度 <select id="speed"><option value="1">正常</option><option value=".75">0.75×</option><option value=".5">0.5×</option></select></label>
<button type="button" id="sub">隐藏下方文本</button></div>
<div class="row transport"><button type="button" id="prev">上一处</button><button type="button" id="next">下一处</button>
<small id="part" role="status"></small><button type="button" id="replay">重听本段</button></div>
<div id="detail" aria-live="polite" hidden></div>
<p id="help" role="status"></p>
__EPISODE_PANEL__
<details id="compare" hidden><summary>对照原片</summary>
<label>在本机选择原片 <input id="openSource" type="file" accept="video/*"></label>
<small id="sourceStatus" role="status">仅在本机播放。选择复查项后，这里会列出对应的原片区间。</small>
<div id="links" class="row"></div><video id="original" controls playsinline hidden></video>
</details>
<p id="stats"></p><small>画面只对照上部区域，压制字幕逐条抽查中间帧。音量对照无法证明对白完整，同步仅检查所列窗口。口型、听写、语义与听感仍需本人确认。未自动批准或发布。</small>
<p><small>字幕已压入画面，可直接打开同目录的 preview.mp4。下方文本可单独隐藏。报告记录的媒体 SHA256</small><br><code id="sha"></code></p>
</section><aside><h2>建议复查 <small id="count"></small></h2><nav aria-label="筛选检查项" id="filters"></nav><div id="list"></div></aside></main>
<script id="viewData" type="application/json">__VIEW_DATA__</script>
<script>
"use strict";
const el = id => document.getElementById(id);
const data = JSON.parse(el("viewData").textContent), video = el("player"), original = el("original");
__EPISODE_SCRIPT__
el("sha").textContent = data.sha;
const verdict={PASS:"已完成所列技术检查",REVIEW_ADVISORIES:"有待复查的提示",UNKNOWN:"部分项目未能确认"};
el("stats").textContent = (data.status?verdict[data.status]+"　·　":"")+"画面对照 "+data.frames+" / "+data.total+" 帧　·　声音同步 "+data.windows+" 个窗口　·　短句音量 "+data.quiet_checks+" 处"
   +(data.status?"　·　音量对照 "+data.seconds.toFixed(2)+" 秒　·　字幕抽查 "+data.samples+" 条　·　未确认 "+data.unknown+" 项":"");
const format = t => Math.floor(t/60).toString().padStart(2,"0")+":"+(Math.floor(t)%60).toString().padStart(2,"0")+"."+Math.floor(t*10)%10;
function showSubs(){
 const t=video.currentTime;
 const lines=data.cues.filter(c => c.start<=t && t<c.end);
 el("caption").textContent=lines.map(c=>c.text).join("\\n");
}
let timer;
function show(){showSubs(); if(!video.paused&&!video.ended) timer=requestAnimationFrame(show)}
video.onplay=()=>{cancelAnimationFrame(timer);show()};
video.onseeked=showSubs;video.onpause=showSubs;
video.onerror=()=>{el("help").textContent="无法读取预览视频，请检查同目录的 MP4，或使用本地播放器。"};
function jump(time,player=video,stop=null){
 const at=Math.max(0,time);
 (player===video?original:video).pause();
 player.ontimeupdate=stop===null?null:()=>{
   if(player.currentTime>=stop){player.pause();player.ontimeupdate=null}
 };
 if(player.readyState>0) player.currentTime=at;
 else player.onloadedmetadata=()=>{player.currentTime=at;player.onloadedmetadata=null};
 player.play().catch(e=>{if(e.name!=="AbortError")el("help").textContent="请在播放器中点击播放，或使用本地播放器。"});
}
let pick=0, sourceURL=null, selected=[], skipped=[];
function sources(){
 el("links").replaceChildren();
 for(const [left,right,description] of [...selected,...skipped]){
   const b=document.createElement("button");
   b.textContent=(description||"原片")+" "+format(left)+" – "+format(right);
   b.disabled=!sourceURL;
   b.onclick=()=>jump(left,original,right);
   el("links").appendChild(b);
 }
}
el("compare").hidden=!data.source_sha;
el("openSource").onchange=async event=>{
 const id=++pick, file=event.target.files[0], status=el("sourceStatus");
 original.pause();original.removeAttribute("src");original.load();original.hidden=true;
 if(sourceURL)URL.revokeObjectURL(sourceURL);
 sourceURL=null;sources();
 if(!file)return;
 if(data.source_bytes&&file.size!==data.source_bytes){status.textContent="文件大小与原片不符，请重新选择。";return}
 if(file.size<=256*1024*1024&&globalThis.crypto?.subtle){
    status.textContent="正在本机核对原片 SHA256…";
    try{
      const hash=new Uint8Array(await crypto.subtle.digest("SHA-256",await file.arrayBuffer()));
      if(id!==pick)return;
      if(Array.from(hash,x=>x.toString(16).padStart(2,"0")).join("")!==data.source_sha){
        status.textContent="文件与原片 SHA256 不符，请重新选择。";return
      }
      status.textContent="原片 SHA256 已核对。选中复查项后可分别播放剪口两侧。";
    }catch{if(id===pick)status.textContent="无法核对原片，请使用本地播放器。";return}
 }else status.textContent="浏览器未核实完整文件摘要。请本人确认选中了对应版本的原片。";
 if(id!==pick)return;
 sourceURL=URL.createObjectURL(file);original.src=sourceURL;original.hidden=false;sources();
};
original.onplay=()=>video.pause();
video.addEventListener("play",()=>original.pause());
original.onerror=()=>el("sourceStatus").textContent="浏览器无法播放所选原片，请使用本地播放器核对时间。";
let pos=-1,picks=[];
function stepper(){
 el("part").textContent=picks.length?(pos<0?"选择一处开始":(pos+1)+" / "+picks.length):"";
 el("prev").disabled=pos<=0;el("next").disabled=pos+1>=picks.length;el("replay").disabled=pos<0;
}
function move(index){
 const b=picks[index];if(!b)return;
 b.click();
 const panel=el("list");
 if(panel.scrollHeight>panel.clientHeight) panel.scrollTop+=b.getBoundingClientRect().top-panel.getBoundingClientRect().top-8;
}
el("prev").onclick=()=>move(pos-1);el("next").onclick=()=>move(pos+1);el("replay").onclick=()=>move(pos);
function list(kind){
 selectEpisode([]);
 pos=-1;picks=[];selected=[];skipped=[];sources();el("detail").hidden=true;
 el("list").replaceChildren();
 for(const b of el("filters").children)b.setAttribute("aria-pressed",String(b.dataset.kind===kind));
 const rows=kind==="group"?data.groups:data.checks.filter(c=>kind==="all"||kind===c.kind||(kind==="priority"&&c.priority));
 el("count").textContent=kind==="group"?data.checks.length+" 项，合并为 "+rows.length+" 段":rows.length+" 项";
 for (const row of rows){
   const b=document.createElement("button"), time=document.createElement("time");
   const msg=document.createElement("small"), h=document.createElement("strong");
    time.textContent=format(row.at); h.textContent=row.label; msg.textContent=row.note;
    if(row.sources?.length)msg.textContent+=" 原片 "+row.sources.map(([a,b])=>format(a)+"–"+format(b)).join("、");
   b.append(time,h,msg);
   b.onclick=()=>{for(const e of el("list").children)e.removeAttribute("aria-current");
       b.setAttribute("aria-current","true");b.classList.add("seen");pos=picks.indexOf(b);stepper();
       const detail=el("detail");detail.replaceChildren();
       const parts=row.members?row.members.map(i=>data.checks[i]):[row];detail.hidden=false;
       selectEpisode(parts);
       for(const point of parts){
         const p=document.createElement("p"),stamp=document.createElement("b");
         stamp.textContent=format(point.at)+"　"+point.label;p.append(stamp,document.createTextNode(point.note));detail.appendChild(p);
       }
       selected=row.sources||[];
       skipped=parts.filter(p=>p.source_gap).map(p=>[...p.source_gap,"回看跳过的原片"]);
       sources();
       if(sourceURL)el("compare").open=true;
       if(row.window)jump(row.window[0],video,row.window[1]);else jump(row.at-2)};
   picks.push(b);el("list").appendChild(b);
 }
 stepper();
 if(!rows.length)el("list").textContent="本类没有自动标记，请按原片完整核对。";
}
const tabs=[["all","逐项"],["cut","剪口"],["text","字幕"],["sound","声音"]];
if(data.checks.some(c=>c.priority))tabs.unshift(["priority","优先核听"]);
if(data.groups?.length)tabs.unshift(["group","按段"]);
for(const [key,title] of tabs){
 const b=document.createElement("button");b.textContent=title;b.dataset.kind=key;
 b.onclick=()=>list(key);el("filters").appendChild(b);
}
el("speed").onchange=()=>video.playbackRate=Number(el("speed").value);
el("sub").onclick=()=>{const c=el("caption");c.hidden=!c.hidden;el("sub").textContent=c.hidden?"显示下方文本":"隐藏下方文本"};
el("back").onclick=()=>jump(video.currentTime-5);list(data.groups?.length?"group":"all");
</script></body></html>"""
