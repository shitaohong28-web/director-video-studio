"""公开交互演示台生成器：100% 使用虚构且明确原创授权访谈素材，实时驱动真实引擎生成单文件离线交互 HTML。

安全与诚实边界：
- 零真实私人素材、零外链 CDN、零遥测、零凭据；
- 演示数据由真实 plan_drafter / editorial_auto_review / review_capabilities 引擎实时计算；
- 明确标注虚构示例性质、审片模式边界（Standard vs GPT-6.3 Astra opt-in）及人工审批红线。
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
DIRECTOR = ROOT / "modules/video-director-agent"
for _p in (TOOLS, DIRECTOR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import editorial_auto_review as ear
import plan_drafter as pd
import review_capabilities as rcap
import subtitle_guard
import video_workflow as p0


FICTIONAL_LICENSE_NOTICE = (
    "本演示台全部人物、对白与时间码均为项目原创虚构素材（Synthetic Public Demo Script），"
    "仅用于展示 Director Video Studio 多 Agent 剪辑、自动审片与局部返工流程，不含任何真实人物或第三方受版权保护素材。"
)


def _fictional_interview_research() -> dict[str, Any]:
    src_sha = hashlib.sha256(b"director-video-studio-fictional-public-showcase-v1").hexdigest()
    return {
        "schema_version": 1,
        "meta": {
            "source_url": f"local://sha256/{src_sha}",
            "title": "本地优先：为什么我们坚持可核验的剪辑工作流（虚构公开示例）",
            "duration_seconds": 36.0,
            "chapters": [
                {"start": 0.0, "end": 18.0, "title": "问题与代价"},
                {"start": 18.0, "end": 36.0, "title": "转折、边界与理念"},
            ],
        },
        "analysis": {
            "overview": "原创虚构短访谈，覆盖提问、因果、转折、反例限定与收束结论，用于演示公开交互台。",
            "coverage": [{"start": 0.0, "end": 36.0, "summary": "全片 6 段原创虚构对白"}],
        },
        "transcript": {
            "language": "zh",
            "segments": [
                {"start": 0.0, "end": 5.0, "speaker": "INTERVIEWER", "text": "为什么在大家都在追求一键黑盒出片的时候，你们还坚持做本地可核验工具？"},
                {"start": 5.0, "end": 11.0, "speaker": "GUEST", "text": "因为创作者最怕改一句字幕整片重渲，所以第一天我们就把分块缓存和版本哈希摆在明面上。"},
                {"start": 11.0, "end": 17.0, "speaker": "GUEST", "text": "但是直到一次真实长访谈返工，我们不得不把旧流程推倒重来，只为让陌生用户三分钟就能跑起来。"},
                {"start": 17.0, "end": 23.0, "speaker": "GUEST", "text": "并不是说自动化越多越好，相反如果不保留人工连续看听门槛，系统反而更容易误判。"},
                {"start": 23.0, "end": 29.0, "speaker": "INTERVIEWER", "text": "那加上可选原生音视频理解模型之后，还需要人工最终审批吗？"},
                {"start": 29.0, "end": 36.0, "speaker": "GUEST", "text": "归根结底，模型只是帮创作者更快定位风险，真正把时间还给内容本身，终审权永远属于人。"},
            ],
        },
    }


def build_showcase_payload() -> dict[str, Any]:
    """实时调用真实核心模块生成完整交互演示数据（双方案、7 类连贯性审计、v1→v2 局部返工对照、审片能力矩阵）。"""
    research = _fictional_interview_research()
    src_sha = research["meta"]["source_url"].split("/")[-1]
    dual = pd.suggest_dual_structural_options(research, target_duration_sec=24.0)

    # 构造选中方案（方案 A）对应的 v1 计划（故意保留 1 条超宽字幕 SUB_01 以演示真实自动审片定位 + 局部返工闭环）
    opt_a = dual["options"][0]
    segs: list[dict[str, Any]] = []
    subs_v1: list[dict[str, Any]] = []
    cursor = 0.0
    for idx, k in enumerate(opt_a["keeps"], 1):
        dur = round(float(k["out_sec"]) - float(k["in_sec"]), 3)
        segs.append({
            "id": k["id"],
            "layer": "primary",
            "decision": "KEEP",
            "program_in_sec": str(round(cursor, 3)),
            "target_sec": str(dur),
            "spec": {"in_sec": str(k["in_sec"]), "out_sec": str(k["out_sec"])},
            "purpose": k["purpose"],
            "cut_why": k.get("cut_why") or "开篇立题",
            "original_quote": k["semantic_basis"],
        })
        txt = k["semantic_basis"].split("：", 1)[-1]
        if idx == 1:
            txt = "为什么在大家都在追求一键黑盒出片的时候你们还坚持做本地可核验的开源剪辑工作台并公开全部中间证据"
        subs_v1.append({
            "id": f"SUB_{idx:02d}",
            "type": "SUBTITLE",
            "lane": "ZH",
            "start": round(cursor + 0.1, 3),
            "end": round(max(cursor + 0.6, cursor + dur - 0.1), 3),
            "text": txt,
        })
        cursor += dur

    plan_v1 = {
        "schema_version": 1,
        "patch_revision": 0,
        "source_hash": src_sha,
        "story": opt_a["story"],
        "segments": segs,
        "entities": subs_v1,
        "chunk_cache": {"render_settings": {"fps": 24, "fps_rational": "24", "width": 1280, "height": 720}},
    }
    media_v1_sha = hashlib.sha256(b"showcase-review-master-v1").hexdigest()
    auto_v1 = ear.build_auto_review_report(None, plan_v1, media_sha256=media_v1_sha)
    width_issue = next(
        (r for r in auto_v1["raw_issues"] if r["code"] == "SUBTITLE_LINE_WIDTH_EXCEEDED" and r.get("target_id") == "SUB_01"),
        auto_v1["raw_issues"][0] if auto_v1["raw_issues"] else None,
    )
    proposed_patch = (width_issue or {}).get("suggested_action", {}).get("proposed_patch") or {
        "op": "replace_subtitle",
        "subtitle_id": "SUB_01",
        "text": "为什么在追求一键黑盒出片时\n仍坚持做本地可核验剪辑工作台",
    }

    # 应用局部返工生成 v2 计划与 resolution_diff（仅模拟缓存状态）
    plan_v2 = copy.deepcopy(plan_v1)
    plan_v2["patch_revision"] = 1
    for ent in plan_v2["entities"]:
        if ent["id"] == proposed_patch["subtitle_id"]:
            ent["text"] = proposed_patch["text"]
    media_v2_sha = hashlib.sha256(b"showcase-review-master-v2").hexdigest()
    auto_v2 = ear.build_auto_review_report(None, plan_v2, media_sha256=media_v2_sha, previous_report=auto_v1)

    # 三种审片能力场景实时测算
    cap_standard = rcap.detect_review_capabilities(
        model_name="standard-text-reviewer",
        enable_native_av=False,
        privacy_policy="LOCAL_MEDIA_ONLY",
        media_sha256=media_v2_sha,
        plan_hash=auto_v2["plan_hash"],
    )
    cap_astra_downgraded = rcap.detect_review_capabilities(
        model_name="gpt-6.3-astra",
        enable_native_av=True,
        privacy_policy="LOCAL_MEDIA_ONLY",
        media_sha256=media_v2_sha,
        plan_hash=auto_v2["plan_hash"],
    )
    cap_astra_active = rcap.detect_review_capabilities(
        model_name="gpt-6.3-astra",
        enable_native_av=True,
        privacy_policy="USER_AUTHORIZED_NATIVE_AV",
        media_consent={
            "granted": True,
            "authorized_by": "demo_creator_account",
            "scope": "fictional_public_showcase_review",
            "account_boundary": "user_owned_account",
            "media_sha256": media_v2_sha,
        },
        media_sha256=media_v2_sha,
        plan_hash=auto_v2["plan_hash"],
    )

    audio_pcm_sha = None  # No media is rendered by the interactive illustration.
    return {
        "schema_version": 1,
        "fictional_notice": FICTIONAL_LICENSE_NOTICE + " 画面、缓存与媒体编号均为示意。实际媒体检测请运行 media-demo。",
        "media_measurements": "NOT_RUN", "illustrative_cache_only": True,
        "project_title": research["meta"]["title"],
        "source_duration_sec": research["meta"]["duration_seconds"],
        "program_duration_sec": round(cursor, 3),
        "dual_options": {
            "recommended_option_id": dual["recommended_option_id"],
            "recommendation_reason": dual["recommendation_reason"],
            "structural_difference": dual["structural_difference"],
            "options": dual["options"],
            "coherence_audits": dual["coherence_audits"],
            "option_comparison": dual["option_comparison"],
            "deep_narrative_graph": {
                "primary_guest_speaker": dual["deep_narrative_graph"]["primary_guest_speaker"],
                "qa_pair_count": len(dual["deep_narrative_graph"]["qa_pairs"]),
                "causal_chain_count": len(dual["deep_narrative_graph"]["causal_chains"]),
                "turning_point_count": len(dual["deep_narrative_graph"]["turning_points"]),
                "counterexample_count": len(dual["deep_narrative_graph"]["counterexamples"]),
                "conclusion_count": len(dual["deep_narrative_graph"]["conclusions"]),
            },
        },
        "revisions": {
            "v1": {
                "label": "v1 初剪候选（自动审片发现 SUB_01 超宽）",
                "plan_hash": auto_v1["plan_hash"],
                "media_sha256": media_v1_sha,
                "audio_pcm_sha256": audio_pcm_sha,
                "chunks": [{"id": f"CHUNK_{i:04d}", "status": "RENDERED"} for i in range(1, len(segs) + 1)],
                "segments": segs,
                "subtitles": subs_v1,
                "auto_review": auto_v1,
                "proposed_patch": proposed_patch,
            },
            "v2": {
                "label": "v2 局部返工后（分块示意，未渲染）",
                "plan_hash": auto_v2["plan_hash"],
                "media_sha256": media_v2_sha,
                "audio_pcm_sha256": audio_pcm_sha,
                "chunks": [
                    {"id": "CHUNK_0001", "status": "REBUILT"},
                    *[{"id": f"CHUNK_{i:04d}", "status": "REUSED_CACHE"} for i in range(2, len(segs) + 1)],
                ],
                "segments": segs,
                "subtitles": plan_v2["entities"],
                "auto_review": auto_v2,
            },
        },
        "review_capability_scenarios": {
            "standard": cap_standard,
            "astra_privacy_downgraded": cap_astra_downgraded,
            "astra_authorized": cap_astra_active,
        },
        "workflow_stages": [
            {"id": "import", "agent": "Director", "title": "1. 导入虚构授权素材", "status": "DONE", "progress": 20, "desc": "读取本地转录与元数据，建立独立任务目录，绝不上传原始文件。"},
            {"id": "plan", "agent": "Director", "title": "2. 双结构方案与 7 类连贯性审计", "status": "DONE", "progress": 45, "desc": "生成顺叙递进版 vs 转折倒叙版，检出问答/指代/反例丢失风险并供用户择一。"},
            {"id": "render_v1", "agent": "Editor", "title": "3. 隔离分块渲染与自动审片 (v1)", "status": "DONE", "progress": 70, "desc": "在零外网隔离环境分块渲染候选，自动审片精准定位 SUB_01 超宽并给出可执行补丁。"},
            {"id": "rework_v2", "agent": "Editor + Reviewer", "title": "4. 局部返工与返工对照 (v2)", "status": "DONE", "progress": 90, "desc": "模拟首段重建及其余分块复用，已复算字幕排版，未解码音频。"},
            {"id": "human_gate", "agent": "Human Gate", "title": "5. 最终人工审批边界", "status": "PENDING_HUMAN_APPROVAL", "progress": 100, "desc": "工作台与 AI 绝不代签 FINAL_MASTER.mp4；须真人连续看听后在主对话发送精确批准原话。"},
        ],
    }


def render_showcase_html(payload: dict[str, Any]) -> str:
    data_json = json.dumps(payload, ensure_ascii=False, sort_keys=True).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Director Video Studio · 公开交互演示台（原创虚构素材）</title>
<style>
  :root {{
    --bg: #0b0f17; --panel: #121826; --card: #182032; --line: rgba(148,163,184,0.18);
    --text: #e2e8f0; --muted: #94a3b8; --amber: #f59e0b; --emerald: #10b981; --red: #ef4444; --cyan: #38bdf8;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif; background: var(--bg); color: var(--text); line-height: 1.5; }}
  .wrap {{ max-width: 1260px; margin: 0 auto; padding: 18px; display: flex; flex-direction: column; gap: 14px; }}
  .banner {{ background: linear-gradient(135deg, #172033, #0f172a); border: 1px solid rgba(245,158,11,0.35); border-radius: 10px; padding: 14px 18px; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px; align-items: center; }}
  .banner h1 {{ margin: 0; font-size: 18px; letter-spacing: 0.3px; }}
  .banner .sub {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}
  .pill {{ display: inline-flex; align-items: center; padding: 3px 9px; border-radius: 999px; font-family: var(--mono); font-size: 11px; border: 1px solid var(--line); background: rgba(15,23,42,0.8); color: var(--amber); }}
  .pill.ok {{ color: var(--emerald); border-color: rgba(16,185,129,0.4); }}
  .pill.err {{ color: var(--red); border-color: rgba(239,68,68,0.45); }}
  .pill.cyan {{ color: var(--cyan); border-color: rgba(56,189,248,0.45); }}
  .grid-2 {{ display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr); gap: 14px; }}
  .grid-4 {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }}
  .panel {{ min-width: 0; overflow-wrap: anywhere; background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 14px; }}
  .panel h2 {{ gap: 6px; flex-wrap: wrap; margin: 0 0 10px; font-size: 14px; display: flex; justify-content: space-between; align-items: center; }}
  .stage-bar {{ display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px; }}
  .stage-btn {{ text-align: left; background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 9px 10px; color: var(--text); cursor: pointer; transition: 140ms; }}
  .stage-btn:hover, .stage-btn.active {{ border-color: var(--amber); background: #1e293b; }}
  .stage-btn .ag {{ font-family: var(--mono); font-size: 10px; color: var(--amber); }}
  .stage-btn .st {{ font-size: 12px; font-weight: 700; margin-top: 3px; }}
  .monitor {{ position: relative; min-height: 330px; background: radial-gradient(circle at 30% 25%, #1e293b, #060911); border-radius: 8px; border: 1px solid var(--line); overflow: hidden; display: flex; flex-direction: column; justify-content: space-between; padding: 14px; }}
  .safe-box {{ position: absolute; inset: 10% 10%; border: 1px dashed rgba(245,158,11,0.35); pointer-events: none; }}
  .safe-box.hidden {{ display: none; }}
  .mon-top {{ display: flex; justify-content: space-between; align-items: center; z-index: 2; font-family: var(--mono); font-size: 11px; color: var(--muted); }}
  .mon-mid {{ text-align: center; z-index: 2; padding: 10px 18px; }}
  .mon-mid .seg-tag {{ font-family: var(--mono); font-size: 11px; color: var(--cyan); }}
  .mon-mid .quote {{ font-size: 16px; font-weight: 600; margin-top: 6px; }}
  .sub-box {{ align-self: center; z-index: 2; background: rgba(2,6,23,0.85); border: 1px solid rgba(255,255,255,0.16); padding: 8px 14px; border-radius: 6px; font-size: 15px; text-align: center; white-space: pre-line; max-width: 90%; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 10px; }}
  button.btn {{ background: var(--card); color: var(--text); border: 1px solid var(--line); border-radius: 6px; padding: 6px 11px; font-size: 12px; cursor: pointer; }}
  button.btn:hover {{ border-color: var(--amber); }}
  button.btn.primary {{ background: rgba(245,158,11,0.16); border-color: var(--amber); color: #fde68a; }}
  button.btn.danger {{ background: rgba(239,68,68,0.14); border-color: var(--red); color: #fecaca; }}
  input[type=range] {{ flex: 1; min-width: 140px; accent-color: var(--amber); }}
  .kv {{ background: var(--card); border: 1px solid var(--line); border-radius: 7px; padding: 9px 11px; font-size: 12px; margin-bottom: 8px; }}
  .kv .k {{ font-family: var(--mono); font-size: 11px; color: var(--amber); margin-bottom: 3px; }}
  .notice {{ font-size: 11px; color: var(--muted); background: rgba(15,23,42,0.7); border: 1px dashed var(--line); border-radius: 7px; padding: 8px 10px; }}
  .chunk-row {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }}
  summary {{ cursor: pointer; color: var(--muted); }}
  button:focus-visible, summary:focus-visible {{ outline: 2px solid var(--cyan); outline-offset: 3px; }}
  @media (max-width: 960px) {{ .grid-2, .grid-4, .stage-bar {{ grid-template-columns: minmax(0,1fr); }} }}
  @media (max-width: 540px) {{
    .wrap {{ padding: 9px; gap: 10px; }} .panel {{ padding: 11px; }}
    .banner {{ padding: 14px; }} .banner h1 {{font-size: 16px}}
    .mon-mid {{padding: 10px 2px;}} .mon-top {{ flex-wrap:wrap; gap:6px; }}
    .monitor {{ gap:14px; padding:10px; }} .sub-box {{font-size:14px;}}
    button.btn {{min-height:40px;}} .stage-btn {{min-height:55px;}}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header class="banner">
    <div>
      <h1>DIRECTOR VIDEO STUDIO · 公开交互演示台</h1>
      <div class="sub" id="projectSub">虚构示例 · 未渲染媒体、未调用模型</div>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <span class="pill ok">FICTIONAL AUTHORIZED DEMO</span>
      <span class="pill cyan">LOCAL_MEDIA_ONLY DEFAULT</span>
      <span class="pill err">HUMAN APPROVAL REQUIRED</span>
    </div>
  </header>

  <section class="panel">
    <h2><span>制作流程 · 选择阶段查看示例</span><span class="pill" id="stagePct">阶段 4 / 5</span></h2>
    <div class="stage-bar" id="stageBar"></div>
    <div class="notice" id="stageDesc" style="margin-top:10px;"></div>
  </section>

  <div class="grid-2">
    <section class="panel">
      <h2>
        <span>字幕与剪辑对照</span>
        <span class="pill" id="revPill">v1 初剪</span>
      </h2>
      <div class="monitor">
        <div class="safe-box" id="safeBox"></div>
        <div class="mon-top">
          <span>SYNTHETIC PREVIEW · 非真实人物录像</span>
          <span id="tcDisplay">00:00.00 / 00:00.00</span>
        </div>
        <div class="mon-mid">
          <div class="seg-tag" id="segTag">K1</div>
          <div class="quote" id="segQuote">点击播放或拖动进度条</div>
        </div>
        <div class="sub-box" id="subDisplay">--</div>
      </div>
      <div class="controls">
        <button class="btn primary" id="btnPlay" type="button">▶ 播放模拟巡检</button>
        <input id="scrubber" type="range" min="0" max="24" step="0.1" value="0">
        <button class="btn" id="btnSafe" type="button">切换安全框</button>
        <button class="btn" id="btnRevV1" type="button">看 v1 返工前</button>
        <button class="btn primary" id="btnRevV2" type="button">看 v2 局部返工后</button>
      </div>
      <div class="kv" style="margin-top:10px;">
        <div class="k">分块复用示意（v1 → v2）</div>
        <div id="chunkProof"></div>
        <div class="chunk-row" id="chunkBadges"></div>
      </div>
    </section>

    <section class="panel">
      <h2><span>审片意见、返工对照与最终人工审批</span><span class="pill cyan" id="diffBadge">示例对照</span></h2>
      <div class="kv" id="reworkCard"></div>
      <div class="kv">
        <div class="k">模型授权规则示例 · 无服务接入，未执行看听</div>
        <div class="controls" style="margin:6px 0;">
          <button class="btn primary" id="btnCapStd" type="button">默认模型 (Standard)</button>
          <button class="btn" id="btnCapDown" type="button">本地隔离</button>
          <button class="btn" id="btnCapAstra" type="button">假设已授权（仅示意）</button>
        </div>
        <div id="capDetail"></div>
      </div>
      <div class="kv">
        <div class="k">最终人工审批红线（Human Approval Gate）</div>
        <div>AI 审片与工作台仅辅助定位风险，<strong>绝不可自动签发 FINAL_MASTER.mp4</strong>。</div>
        <div class="controls">
          <button class="btn danger" id="btnTryAutoApprove" type="button">测试自动签发拦截</button>
        </div>
        <div class="notice" id="approvalGuardMsg" style="margin-top:6px;">正式交付前，需本人完整看听并确认这版成片。</div>
      </div>
    </section>
  </div>

  <section class="panel">
    <h2>
      <span>长访谈双结构方案对比与 7 类连贯性缺陷审计</span>
      <span class="pill cyan" id="jaccardBadge">Jaccard --</span>
    </h2>
    <div class="controls" style="margin-top:0;margin-bottom:10px;">
      <button class="btn primary" id="btnOptA" type="button">方案 A · 顺叙问答递进版</button>
      <button class="btn" id="btnOptB" type="button">方案 B · 转折冲突倒叙版</button>
    </div>
    <div class="grid-2">
      <div class="kv" id="optDetail"></div>
      <div class="kv" id="coherenceDetail"></div>
    </div>
  </section>

  <footer class="notice" id="licenseNotice"></footer>
</div>

<script>
const SHOWCASE = {data_json};
(function () {{
  const $ = (id) => document.getElementById(id);
  let curRev = "v2";
  let curOptIdx = 0;
  let curTime = 0;
  let playing = false;
  let timer = null;

  $("licenseNotice").textContent = SHOWCASE.fictional_notice;
  $("projectSub").textContent = SHOWCASE.project_title + " · 文字分析与模拟进度 · 未渲染媒体、未调用模型";
  $("scrubber").max = SHOWCASE.program_duration_sec;

  const stageBar = $("stageBar");
  SHOWCASE.workflow_stages.forEach((s, idx) => {{
    const btn = document.createElement("button");
    btn.className = "stage-btn" + (idx === 3 ? " active" : "");
    btn.innerHTML = `<div class="ag">${{s.agent}} · ${{s.status}}</div><div class="st">${{s.title}}</div>`;
    btn.onclick = () => {{
      document.querySelectorAll(".stage-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      $("stagePct").textContent = `阶段 ${{idx+1}} / ${{SHOWCASE.workflow_stages.length}}`;
      $("stageDesc").textContent = `[${{s.agent}}] ${{s.desc}}`;
      if (s.id === "render_v1") setRev("v1");
      if (s.id === "rework_v2" || s.id === "human_gate") setRev("v2");
    }};
    stageBar.appendChild(btn);
  }});
  $("stageDesc").textContent = `[${{SHOWCASE.workflow_stages[3].agent}}] ${{SHOWCASE.workflow_stages[3].desc}}`;

  function updateFrame(t) {{
    curTime = Math.max(0, Math.min(SHOWCASE.program_duration_sec, Number(t) || 0));
    $("scrubber").value = curTime.toFixed(1);
    $("tcDisplay").textContent = `${{curTime.toFixed(2)}}s / ${{SHOWCASE.program_duration_sec.toFixed(2)}}s`;
    const rev = SHOWCASE.revisions[curRev];
    const seg = rev.segments.find((s) => {{
      const p0 = Number(s.program_in_sec);
      return curTime >= p0 && curTime < p0 + Number(s.target_sec);
    }}) || rev.segments[rev.segments.length - 1];
    $("segTag").textContent = `${{seg.id}} · 原片 ${{seg.spec.in_sec}}s..${{seg.spec.out_sec}}s · ${{seg.purpose}}`;
    $("segQuote").textContent = seg.original_quote;
    const sub = rev.subtitles.find((s) => curTime >= s.start && curTime < s.end);
    $("subDisplay").textContent = sub ? sub.text : "（当前帧无字幕 / 气口留白）";
  }}

  function setRev(key) {{
    curRev = key;
    const rev = SHOWCASE.revisions[key];
    $("revPill").textContent = rev.label;
    $("btnRevV1").className = key === "v1" ? "btn primary" : "btn";
    $("btnRevV2").className = key === "v2" ? "btn primary" : "btn";
    const ar = rev.auto_review;
    const rd = ar.resolution_diff;
    $("chunkProof").textContent =
      `计划编号 ${{rev.plan_hash.slice(0, 12)}} · 未执行音频或视频解码`;
    const cb = $("chunkBadges");
    cb.innerHTML = "";
    rev.chunks.forEach((c) => {{
      const sp = document.createElement("span");
      sp.className = "pill " + (c.status === "REUSED_CACHE" ? "ok" : "cyan");
      sp.textContent = `${{c.id}}: ${{c.status}}`;
      cb.appendChild(sp);
    }});
    if (rd) {{
      $("diffBadge").textContent = `文字复算 ${{rd.resolved_count}} 项已消除 · 待处理 ${{rd.remaining_count}} · 新增 ${{rd.new_count}}`;
      $("reworkCard").innerHTML = `<div class="k">局部返工对照结果（v1 → v2）</div>`
        + `<div>已关闭项：${{rd.resolved.map((x) => `${{x.code}}@${{x.target}} (RESOLVED)`).join("、") || "无"}}</div>`
        + `<div>仅展示预期复用范围。实测结果以独立 media-demo 报告为准。</div>`;
    }} else {{
      const top = ar.top_priority_issues[0];
      $("diffBadge").textContent = `待处理 ${{ar.counts.raw_total}} 条`;
      $("reworkCard").innerHTML = `<div class="k">v1 自动审片定位与可执行修复建议</div>`
        + `<div>${{top ? `[${{top.severity}}][${{top.code}}] @ ${{top.target_id || top.program_range_sec}} · ${{(top.suggested_action||{{}}).detail||""}}` : "无问题"}}</div>`
        + `<div style="margin-top:4px;color:var(--emerald);">可执行补丁：<code>${{JSON.stringify(rev.proposed_patch)}}</code></div>`;
    }}
    updateFrame(curTime);
  }}

  function setCap(key) {{
    const cap = SHOWCASE.review_capability_scenarios[key];
    const active = cap.active_review_mode === "gpt_6_3_astra_native_av";
    ["standard","astra_privacy_downgraded","astra_authorized"].forEach((name,i)=>{{
      const button = $(["btnCapStd","btnCapDown","btnCapAstra"][i]);
      button.classList.toggle("primary",name===key);
      button.setAttribute("aria-pressed", String(name===key));
    }});
    $("capDetail").innerHTML =
      '<div>此页只演示权限判断，未向模型发送任何素材。</div>'
      + '<details style="margin-top:6px;"><summary>查看模式和限制</summary>'
      +
      `<div>模拟配置 <span class="pill ${{active ? "ok" : "cyan"}}">${{cap.active_review_mode}}</span> · 模型：<code>${{cap.declared_model}}</code> · 隐私策略：<code>${{cap.privacy_policy}}</code></div>`
      + `<div style="margin-top:4px;">${{cap.claim_boundary}}</div>`
      + (cap.downgrade_reasons.length ? `<div style="margin-top:4px;color:var(--amber);">降级/拦截原因：${{cap.downgrade_reasons.join("；")}}</div>` : "") + "</details>";
  }}

  function setOpt(idx) {{
    curOptIdx = idx;
    const dual = SHOWCASE.dual_options;
    const opt = dual.options[idx];
    const aud = dual.coherence_audits[opt.option_id];
    $("btnOptA").className = idx === 0 ? "btn primary" : "btn";
    $("btnOptB").className = idx === 1 ? "btn primary" : "btn";
    $("jaccardBadge").textContent = `重叠度 Jaccard=${{dual.structural_difference.source_overlap_jaccard}} · 顺序重排=${{dual.structural_difference.order_differs}}`;
    $("optDetail").innerHTML =
      `<div class="k">${{opt.option_id}} · ${{opt.title}}</div>`
      + `<div>开篇钩子：${{opt.opening_hook}}</div>`
      + `<div>核心论点：${{opt.narrative_thesis}}</div>`
      + `<div>预计时长：${{opt.estimated_duration_sec}}s · 受访者原声占比：${{Number.isFinite(dual.option_comparison.interviewee_voice_ratio[opt.option_id]) ? (dual.option_comparison.interviewee_voice_ratio[opt.option_id] * 100).toFixed(1) + "%" : "未知"}}</div>`;
    const defs = (aud.defects || []).map((d) => `<li>[${{d.severity}}] ${{d.code}} @ ${{d.at_keep_id}}：${{d.detail}}</li>`).join("");
    $("coherenceDetail").innerHTML =
      `<div class="k">7 类内容连贯性审计：${{aud.status}}（缺陷 ${{aud.defect_count}} 处）</div>`
      + (defs ? `<ul style="margin:4px 0 0 18px;padding:0;">${{defs}}</ul>` : "<div>未发现问答断层、指代悬空、反例丢失或结尾悬空。</div>")
      + `<div style="margin-top:6px;color:var(--muted);">全片图谱：${{dual.deep_narrative_graph.qa_pair_count}} 问答对 / ${{dual.deep_narrative_graph.turning_point_count}} 转折 / ${{dual.deep_narrative_graph.counterexample_count}} 反例限定 / ${{dual.deep_narrative_graph.conclusion_count}} 结论</div>`;
  }}

  $("btnPlay").onclick = () => {{
    playing = !playing;
    $("btnPlay").textContent = playing ? "⏸ 暂停巡检" : "▶ 播放模拟巡检";
    if (playing) {{
      timer = setInterval(() => {{
        let nxt = curTime + 0.2;
        if (nxt > SHOWCASE.program_duration_sec) nxt = 0;
        updateFrame(nxt);
      }}, 200);
    }} else if (timer) {{
      clearInterval(timer);
    }}
  }};
  $("scrubber").oninput = (e) => updateFrame(e.target.value);
  $("btnSafe").onclick = () => $("safeBox").classList.toggle("hidden");
  $("btnRevV1").onclick = () => setRev("v1");
  $("btnRevV2").onclick = () => setRev("v2");
  $("btnCapStd").onclick = () => setCap("standard");
  $("btnCapDown").onclick = () => setCap("astra_privacy_downgraded");
  $("btnCapAstra").onclick = () => setCap("astra_authorized");
  $("btnOptA").onclick = () => setOpt(0);
  $("btnOptB").onclick = () => setOpt(1);
  $("btnTryAutoApprove").onclick = () => {{
    $("approvalGuardMsg").textContent =
      "已拦截（UI_APPROVAL_FORBIDDEN）：系统禁止通过网页按钮或 AI 模型自动签发 FINAL_MASTER.mp4。请完整看听真实成片后由真人在主对话发送精确批准原话。";
  }};

  setRev("v2");
  setCap("standard");
  setOpt(0);
}})();
</script>
</body>
</html>
"""


def generate_showcase(out_dir: Path) -> dict[str, Any]:
    out = Path(out_dir).resolve()
    if out == ROOT or out.is_relative_to(ROOT):
        raise ValueError("OUT_INSIDE_REPO: 公开交互演示台输出目录必须位于源码目录之外")
    out.mkdir(parents=True, exist_ok=True)
    payload = build_showcase_payload()
    html = render_showcase_html(payload)
    html_path = out / "interactive_showcase.html"
    json_path = out / "SHOWCASE_BUNDLE.json"
    readme_path = out / "README.md"
    html_path.write_text(html, encoding="utf-8")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    readme_path.write_text(
        "\n".join([
            "# Director Video Studio · 公开交互演示台",
            "",
            f"- 授权与素材声明：{FICTIONAL_LICENSE_NOTICE}",
            "- 打开方式：直接双击 `interactive_showcase.html`（纯本地单文件、零外链、零网络请求）。",
            "- 数据来源：由真实 `plan_drafter`、`editorial_auto_review` 与 `review_capabilities` 引擎实时生成（完整结构化数据见 `SHOWCASE_BUNDLE.json`）。",
        ]) + "\n",
        encoding="utf-8",
    )
    return {
        "schema_version": 1,
        "status": "SHOWCASE_READY",
        "html_path": str(html_path),
        "html_bytes": html_path.stat().st_size,
        "json_path": str(json_path),
        "readme_path": str(readme_path),
        "fictional_authorized_only": True,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="生成纯本地离线公开交互演示台 HTML（虚构原创授权素材）")
    p.add_argument("--out", required=True, help="源码目录外的输出目录")
    args = p.parse_args(argv)
    res = generate_showcase(Path(args.out))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
