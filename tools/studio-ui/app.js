/* Director Studio Workbench V3.3 前端引擎（零外部依赖、纯 DOM 节点构建防 XSS、双模复用） */
(function () {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";

  const state = {
    staticMode: Boolean(window.__STUDIO_STATIC_SNAPSHOT__),
    health: null,
    jobs: [],
    currentJobId: null,
    snapshot: null,
    zoom: 1.0,
    frameIndex: 0,
    playheadSec: 0,
    selectedItem: null,
    safeGuidesVisible: true,
    showStructuralOverlay: false,
    filterMode: "all",
    playing: false,
    rafId: null,
    lastTickTs: 0,
    scrubbing: false,
    loadedMediaUrl: null,
  };

  const $ = (id) => document.getElementById(id);

  function clearEl(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "className") node.className = v;
        else if (k === "dataset") {
          for (const [dk, dv] of Object.entries(v)) node.dataset[dk] = dv;
        } else if (v !== undefined && v !== null) {
          node.setAttribute(k, String(v));
        }
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs, text) {
    const node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v !== undefined && v !== null) node.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function getClock(tl) {
    const num = Math.max(1, Number((tl && tl.fps_num) || Math.round(Number(tl && tl.fps) || 24)));
    const den = Math.max(1, Number((tl && tl.fps_den) || 1));
    const fps = num / den;
    const totalFrames = Number.isInteger(tl && tl.total_frames)
      ? Math.max(0, tl.total_frames)
      : Math.max(0, Math.round((Number(tl && tl.duration_sec) || 0) * fps));
    const lastFrame = Number.isInteger(tl && tl.last_frame_index)
      ? Math.max(0, tl.last_frame_index)
      : Math.max(0, totalFrames - 1);
    return { num, den, fps, totalFrames, lastFrame };
  }

  function frameToSec(frameIdx, tl) {
    const { num, den } = getClock(tl);
    return (Math.max(0, Math.trunc(frameIdx)) * den) / num;
  }

  function secToFrame(sec, tl) {
    const { num, den, totalFrames, lastFrame } = getClock(tl);
    if (totalFrames <= 0) return 0;
    const raw = Math.floor((Math.max(0, Number(sec) || 0) * num) / den + 1e-9);
    return Math.min(lastFrame, Math.max(0, raw));
  }

  function itemFrameRange(item, tl, startKey, endKey) {
    if (Number.isInteger(item.start_frame) && Number.isInteger(item.end_frame)) {
      return [item.start_frame, item.end_frame];
    }
    const { num, den } = getClock(tl);
    const sf = Math.floor((Number(item[startKey]) || 0) * (num / den) + 0.5);
    const ef = Math.floor((Number(item[endKey]) || 0) * (num / den) + 0.5);
    return [sf, Math.max(sf + ((Number(item[endKey]) > Number(item[startKey])) ? 1 : 0), ef)];
  }

  function frameInHalfOpen(frameIdx, item, tl, startKey, endKey) {
    const [sf, ef] = itemFrameRange(item, tl, startKey, endKey);
    return frameIdx >= sf && frameIdx < ef;
  }

  function formatFrameTc(frameIdx, tl) {
    const { num, den } = getClock(tl);
    const nominalRate = Math.max(1, Math.round(num / den));
    const safeFrame = Math.max(0, Math.trunc(frameIdx));
    const frames = safeFrame % nominalRate;
    const wholeSec = Math.floor(safeFrame / nominalRate);
    const hours = Math.floor(wholeSec / 3600);
    const mins = Math.floor((wholeSec % 3600) / 60);
    const remSec = wholeSec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return hours > 0 ? `${pad(hours)}:${pad(mins)}:${pad(remSec)}:${pad(frames)}` : `${pad(mins)}:${pad(remSec)}:${pad(frames)}`;
  }

  function formatFpsLabel(tl) {
    const { num, den, fps } = getClock(tl);
    return den === 1 ? `${num} fps` : `${num}/${den} (${fps.toFixed(3)}) fps`;
  }

  function isLiveVideoReady() {
    const snap = state.snapshot;
    return Boolean(!state.staticMode && snap && snap.media_playback && snap.media_playback.playable && snap.media_playback.url);
  }

  function syncVideoToFrame(frameIdx) {
    if (!isLiveVideoReady()) return;
    const video = $("candidateVideo");
    if (!video || !video.src) return;
    const tl = state.snapshot.timeline;
    const targetSec = frameToSec(frameIdx, tl) + 0.0005;
    try {
      if (Math.abs((video.currentTime || 0) - targetSec) > 0.002) {
        video.currentTime = Math.max(0, targetSec);
      }
    } catch (_) {}
  }

  function setPlayheadFrame(frameIdx, { syncVideo = true } = {}) {
    if (!state.snapshot) return;
    const tl = state.snapshot.timeline;
    const { lastFrame, totalFrames } = getClock(tl);
    const clamped = totalFrames > 0 ? Math.min(lastFrame, Math.max(0, Math.trunc(frameIdx))) : 0;
    state.frameIndex = clamped;
    state.playheadSec = frameToSec(clamped, tl);
    if (syncVideo) syncVideoToFrame(clamped);
    updatePlayheadUI();
  }

  function statusTone(status) {
    const s = String(status || "").toUpperCase();
    if (["PASS", "DONE", "HEALTHY", "CERTIFIED", "APPROVED", "FINALIZED", "COMPLETE"].includes(s)) return "ok";
    if (["FAIL", "ERROR", "BLOCKED", "CORRUPT", "RECOVERY_REQUIRED", "TECHNICAL_BLOCKED", "FAIL_OR_PENDING"].includes(s)) return "err";
    if (["PENDING", "REVISING", "WAITING_HUMAN_REVIEW", "HUMAN_REQUIRED", "PENDING_HUMAN_APPROVAL", "NEEDS_ATTENTION", "REVISE"].includes(s)) return "warn";
    return "info";
  }

  function toneColor(tone) {
    if (tone === "ok") return "#10b981";
    if (tone === "err") return "#ef4444";
    if (tone === "warn") return "#f5a524";
    return "#38bdf8";
  }

  async function apiJson(url, options) {
    const resp = await fetch(url, options);
    const data = await resp.json().catch(() => ({ error: `HTTP ${resp.status}` }));
    return { ok: resp.ok, status: resp.status, data };
  }

  function clientReflow(text, maxUnits) {
    const cleaned = String(text || "").replace(/[ \t]*\r?\n[ \t]*/g, " ").trim();
    if (!cleaned) return { text: "", lines: [], line_count: 0 };
    const units = (s) => {
      let t = 0;
      for (const ch of s) t += /[\u3000-\u9fff\uff00-\uffef]/.test(ch) ? 1.0 : 0.55;
      return t;
    };
    const tokens = cleaned.match(/[A-Za-z0-9_]+(?:['’.-][A-Za-z0-9_]+)*|\s+|./g) || [];
    const lines = [];
    let buf = [];
    let cur = 0;
    for (const tok of tokens) {
      if (!buf.length && /^\s+$/.test(tok)) continue;
      const u = units(tok);
      if (buf.length && cur + u > maxUnits) {
        lines.push(buf.join("").trim());
        buf = [];
        cur = 0;
        if (/^\s+$/.test(tok)) continue;
      }
      buf.push(tok);
      cur += u;
    }
    if (buf.length) lines.push(buf.join("").trim());
    return { text: lines.join("\n"), lines, line_count: lines.length };
  }

  function stopPlayback() {
    state.playing = false;
    if (state.rafId !== null) {
      cancelAnimationFrame(state.rafId);
      state.rafId = null;
    }
    const video = $("candidateVideo");
    if (video && !video.paused) {
      try { video.pause(); } catch (_) {}
    }
    const btn = $("btnPlayToggle");
    if (btn) {
      btn.textContent = isLiveVideoReady() ? "▶ 播放" : "▶ 巡检";
      btn.classList.remove("playing");
    }
  }

  function togglePlayback() {
    if (!state.snapshot) return;
    if (state.playing) {
      stopPlayback();
      return;
    }
    const tl = state.snapshot.timeline;
    const { totalFrames, lastFrame } = getClock(tl);
    if (totalFrames <= 0) return;
    if (state.frameIndex >= lastFrame) {
      setPlayheadFrame(0, { syncVideo: true });
    }
    state.playing = true;
    const btn = $("btnPlayToggle");
    btn.textContent = "⏸ 暂停";
    btn.classList.add("playing");

    if (isLiveVideoReady()) {
      const video = $("candidateVideo");
      syncVideoToFrame(state.frameIndex);
      const p = video.play();
      if (p && typeof p.catch === "function") p.catch(() => {});
      const stepVideo = () => {
        if (!state.playing) return;
        const curF = secToFrame(video.currentTime || 0, tl);
        state.frameIndex = curF;
        state.playheadSec = frameToSec(curF, tl);
        updatePlayheadUI();
        if (video.ended || curF >= lastFrame) {
          stopPlayback();
          return;
        }
        state.rafId = requestAnimationFrame(stepVideo);
      };
      state.rafId = requestAnimationFrame(stepVideo);
      return;
    }

    const startWall = performance.now();
    const startSec = frameToSec(state.frameIndex, tl);
    const step = (ts) => {
      if (!state.playing) return;
      const elapsedSec = (ts - startWall) / 1000;
      const nextFrame = secToFrame(startSec + elapsedSec, tl);
      state.frameIndex = nextFrame;
      state.playheadSec = frameToSec(nextFrame, tl);
      updatePlayheadUI();
      if (nextFrame >= lastFrame) {
        stopPlayback();
        return;
      }
      state.rafId = requestAnimationFrame(step);
    };
    state.rafId = requestAnimationFrame(step);
  }

  function stepFrames(delta) {
    if (!state.snapshot) return;
    stopPlayback();
    setPlayheadFrame(state.frameIndex + delta, { syncVideo: true });
  }

  function jumpCut(direction) {
    if (!state.snapshot) return;
    stopPlayback();
    const tl = state.snapshot.timeline;
    const { lastFrame } = getClock(tl);
    const rawCuts = Array.isArray(tl.cut_frames)
      ? tl.cut_frames
      : (tl.cut_points || []).map((sec) => secToFrame(sec, tl));
    const points = Array.from(new Set([0, ...rawCuts, lastFrame])).sort((a, b) => a - b);
    if (direction > 0) {
      const next = points.find((p) => p > state.frameIndex);
      setPlayheadFrame(next !== undefined ? next : lastFrame, { syncVideo: true });
    } else {
      const prevs = points.filter((p) => p < state.frameIndex);
      setPlayheadFrame(prevs.length ? prevs[prevs.length - 1] : 0, { syncVideo: true });
    }
  }

  // Playback comments describe a particular local cut, never an approval.
  function playbackNote(snap) {
    const note = snap?.playback_feedback;
    const media = snap?.media_playback;
    if (!note || state.staticMode || !snap.read_only || snap.delivery?.isolated_test !== true ||
        media?.mode !== "LIVE_CANDIDATE" || !media.playable || media.sha256 !== note.media_sha256 ||
        media.plan_hash !== note.plan_hash || snap.delivery.plan_hash !== note.plan_hash ||
        !Array.isArray(note.summary) || !note.summary.length) return "";
    return "已收完整看听反馈。“" + note.summary.join("”，“") + "”。仅限这版试剪，未批准冻结或发布。";
  }

  function renderTopbar() {
    const snap = state.snapshot;
    const pills = $("topStatusPills");
    clearEl(pills);
    if (!snap) return;

    if (playbackNote(snap)) pills.appendChild(el("span", { className: "pill pill-info" }, "试剪已反馈"));
    const health = snap.doctor ? snap.doctor.health : "UNKNOWN";
    pills.appendChild(el("span", { className: `pill pill-${statusTone(health)}` }, `DOCTOR: ${health}`));

    const modeText = state.staticMode
      ? "OFFLINE_BUNDLE"
      : snap.mutation_guard.can_mutate
        ? "CONTROLLED_PATCH"
        : "READ_ONLY";
    pills.appendChild(el("span", { className: `pill ${snap.mutation_guard.can_mutate ? "pill-warn" : "pill-info"}` }, modeText));

    const dirty = (snap.doctor && snap.doctor.dirty_scopes) || [];
    pills.appendChild(
      el("span", { className: `pill ${dirty.length ? "pill-warn" : "pill-ok"}` }, dirty.length ? `DIRTY: ${dirty.length}` : "DIRTY: 0")
    );

    const revVerdict = snap.delivery.dimensions.perception_and_independent_review.reviewer_verdict;
    pills.appendChild(el("span", { className: `pill pill-${statusTone(revVerdict)}` }, `REVIEWER: ${revVerdict}`));

    $("stateBadge").textContent = snap.state === "FINALIZED" && snap.delivery?.delivery_status !== "FINALIZED"
      ? "已冻结 · 交付校验未通过" : snap.state || "--";
    $("revBadge").textContent = `rev ${snap.delivery && snap.delivery.plan_revision !== null ? snap.delivery.plan_revision : 0}`;
    const subModeText = state.staticMode
      ? "离线单文件审片交付包 · 零外部请求"
      : `本地回环工作台 · ${snap.job_path}`;
    $("subtitleMode").textContent = subModeText;
    $("subtitleMode").title = subModeText;

    const exportLink = $("exportLink");
    if (state.staticMode) {
      exportLink.classList.add("hidden");
      $("refreshBtn").classList.add("hidden");
    } else {
      exportLink.href = `/api/jobs/${encodeURIComponent(snap.job_id)}/export.html`;
    }
  }

  function renderPipeline() {
    const snap = state.snapshot;
    const list = $("stageList");
    clearEl(list);
    if (!snap) return;
    for (const st of snap.pipeline || []) {
      const li = el("li", { className: "stage-item" });
      li.appendChild(el("span", { className: `stage-dot ${statusTone(st.status)}` }));
      const mid = el("div");
      mid.appendChild(el("div", { className: "stage-name" }, st.label));
      mid.appendChild(el("div", { className: "stage-detail", title: st.detail }, st.detail));
      li.appendChild(mid);
      li.appendChild(el("span", { className: "stage-role" }, st.role));
      list.appendChild(li);
    }

    const feed = $("patchFeed");
    clearEl(feed);
    const patches = ((snap.delivery && snap.delivery.recent_patches) || []).slice().reverse();
    if (!patches.length) {
      feed.appendChild(el("div", { className: "kv-row" }, "尚无 Patch 改动记录"));
      return;
    }
    for (const row of patches) {
      const card = el("div", { className: "patch-card" });
      const top = el("div", { className: "patch-card-top" });
      const p = row.patch || {};
      top.appendChild(el("span", null, `rev ${row.revision ?? "?"} · ${p.op || "patch"}`));
      top.appendChild(el("span", null, p.segment_id || p.subtitle_id || p.id || ""));
      card.appendChild(top);
      card.appendChild(
        el("div", { className: "patch-card-sub" }, `${String(row.before || "").slice(0, 8)} → ${String(row.after || "").slice(0, 8)} · [${(row.qa_scopes || []).join(", ")}]`)
      );
      feed.appendChild(card);
    }
  }

  function renderMonitor() {
    const snap = state.snapshot;
    if (!snap) return;
    const story = snap.story || {};
    $("storyQuestion").textContent = story.one_big_question || "（未填写叙事核心问题）";
    $("storyAnswer").textContent = story.one_big_answer || "（未填写叙事核心回答）";
    const deliv = snap.delivery || {};
    const token = deliv.candidate_token;
    const dStatus = deliv.delivery_status || "NOT_READY";
    const sealedPreview = deliv.certification?.status === "SEALED_BYTES_ONLY";
    $("candidateToken").textContent = dStatus === "FINALIZED"
      ? `已冻结 · 成片 ${String(deliv.freeze?.sha256 || "").slice(0, 12)} · 已核对文件与计划`
      : dStatus === "APPROVED" ? "已记录本版批准"
      : sealedPreview
      ? `只读审片 · 文件 ${String(deliv.review?.sha256 || "").slice(0, 12)} · 当前依赖未复核`
      : token
      ? `${token} · ${dStatus}`
      : `未就绪 (${dStatus}) · 尚无认证候选`;
    $("safeGuides").classList.toggle("off", !state.safeGuidesVisible);
    $("btnToggleSafe").classList.toggle("tbtn-active", state.safeGuidesVisible);

    const mp = snap.media_playback || { playable: false, mode: "STRUCTURAL_PREVIEW_ONLY", reason: "结构预览模式" };
    const video = $("candidateVideo");
    const mon = $("cinemaMonitor");
    const structLayer = $("monitorStructuralLayer");
    const dot = $("monitorModeDot");
    const label = $("monitorModeLabel");
    const toggleViewBtn = $("btnToggleMonitorView");
    const muteBtn = $("btnMuteToggle");
    const playBtn = $("btnPlayToggle");

    dot.classList.remove("live", "err");
    if (isLiveVideoReady()) {
      mon.classList.add("live-video-active");
      video.classList.remove("hidden");
      toggleViewBtn.classList.remove("hidden");
      muteBtn.classList.remove("hidden");
      if (state.loadedMediaUrl !== mp.url) {
        video.src = mp.url;
        state.loadedMediaUrl = mp.url;
      }
      structLayer.classList.toggle("overlay-hidden", !state.showStructuralOverlay);
      toggleViewBtn.classList.toggle("tbtn-active", state.showStructuralOverlay);
      dot.classList.add("live");
      label.textContent = `LIVE CANDIDATE · 真实候选视频 (${String(mp.sha256 || "").slice(0, 8)})`;
      $("mediaStatusNote").textContent = snap.delivery?.isolated_test
        ? `${playbackNote(snap) || "本机隔离试剪 · 请核对剪口、口型与字幕，仅记录反馈。"} ${mp.reason || ""}`
        : token ? "请完整看听本机视频，然后在原对话确认具体版本。" : mp.reason;
      if (!state.playing) playBtn.textContent = "▶ 播放";
    } else {
      mon.classList.remove("live-video-active");
      video.classList.add("hidden");
      toggleViewBtn.classList.add("hidden");
      muteBtn.classList.add("hidden");
      if (state.loadedMediaUrl) {
        try { video.pause(); } catch (_) {}
        video.removeAttribute("src");
        video.load();
        state.loadedMediaUrl = null;
      }
      structLayer.classList.remove("overlay-hidden");
      const isErrMode = mp.mode === "STALE_CANDIDATE_BLOCKED" || mp.mode === "CANDIDATE_HASH_MISMATCH";
      if (isErrMode) dot.classList.add("err");
      label.textContent = isErrMode
        ? `${mp.mode} · 错版/篡改已拦截`
        : "STRUCTURAL MONITOR · 非实片画面";
      $("mediaStatusNote").textContent = mp.local_path
        ? `${mp.reason}｜本机文件：${mp.local_path}`
        : `${mp.reason}（看听验收边界：HUMAN_REQUIRED）`;
      if (!state.playing) playBtn.textContent = "▶ 巡检";
    }
    updatePlayheadUI();
  }

  function updatePlayheadUI() {
    const snap = state.snapshot;
    if (!snap) return;
    const tl = snap.timeline;
    const { totalFrames, lastFrame } = getClock(tl);
    const f = totalFrames > 0 ? Math.min(lastFrame, Math.max(0, Math.trunc(state.frameIndex))) : 0;
    state.frameIndex = f;
    const t = frameToSec(f, tl);
    state.playheadSec = t;
    const dur = Math.max(0.001, Number(tl.duration_sec) || 0.001);

    $("playheadTc").textContent = formatFrameTc(f, tl);
    const endLabel = Number(tl.duration_sec || 0).toFixed(3);
    $("playheadMeta").textContent = `F ${f} / ${totalFrames} · ${t.toFixed(3)}s (片尾边界 ${endLabel}s) · ${formatFpsLabel(tl)}`;

    const laneWidth = $("rulerLane").clientWidth || 680;
    const ratio = totalFrames > 0 ? (f / totalFrames) : (t / dur);
    $("playheadLine").style.left = `${88 + ratio * laneWidth}px`;

    // N84：严格按整数帧左闭右开 [start_frame, end_frame) 匹配全部轨道元素
    const activeKeep = (tl.keeps || []).find((k) => frameInHalfOpen(f, k, tl, "program_in", "program_out"));
    const inProtect = activeKeep && (activeKeep.protects || []).some((pr) => frameInHalfOpen(f, pr, tl, "program_in", "program_out"));
    const activeSubs = (tl.subtitles || []).filter((s) => frameInHalfOpen(f, s, tl, "start", "end"));
    const activeBroll = (tl.brolls || []).find((b) => frameInHalfOpen(f, b, tl, "start", "end"));
    const activeNar = (tl.narrations || []).find((n) => frameInHalfOpen(f, n, tl, "start", "end"));

    const hud = $("monitorHudBadges");
    clearEl(hud);
    if (inProtect) hud.appendChild(el("span", { className: "hud-chip protect" }, "PROTECT · 禁切语音区"));
    if (activeBroll) hud.appendChild(el("span", { className: "hud-chip broll" }, `B-ROLL · ${String(activeBroll.effect).toUpperCase()}`));
    if (activeNar && activeNar.conflict_with && activeNar.conflict_with.length && !activeNar.allow_dialogue_overlap) {
      hud.appendChild(el("span", { className: "hud-chip err" }, "DIALOGUE CONFLICT"));
    }

    const keepLabel = activeKeep
      ? `${activeKeep.id} · 源 ${activeKeep.source_in}..${activeKeep.source_out}s (F ${activeKeep.start_frame}..${activeKeep.end_frame})`
      : "GAP / NO ACTIVE KEEP";
    $("monitorKeepBadge").textContent = keepLabel;
    $("sidebarActiveSeg").textContent = activeKeep
      ? `当前：${activeKeep.id}${activeBroll ? " + " + activeBroll.id : ""}${inProtect ? " [保护区]" : ""}`
      : "当前：无活跃片段";
    $("liveKeepText").textContent = activeKeep
      ? (activeKeep.original_quote || activeKeep.purpose)
      : "当前帧无活跃 KEEP 段";

    $("liveBrollText").textContent = activeBroll
      ? `[${activeBroll.id}] ${activeBroll.source} (${activeBroll.effect}) · ${activeBroll.semantic_review_status}`
      : "主访谈画面";

    const srcName = activeKeep && activeKeep.source_media
      ? String(activeKeep.source_media).split(/[\\/]/).pop()
      : (snap.source_url || "未知来源");
    $("liveSourceBar").textContent = activeKeep
      ? `素材来源：${srcName} · 源区间 [${activeKeep.source_in}..${activeKeep.source_out}s]`
      : `素材来源：${srcName}`;

    const subBox = $("liveSubtitleBox");
    subBox.classList.remove("has-warn", "has-err");
    if (activeSubs.length) {
      $("liveSubtitleText").textContent = activeSubs.map((s) => s.text).join("\n");
      const allIssues = activeSubs.flatMap((s) => s.issues || []);
      const hasErr = allIssues.some((i) => i.severity === "ERROR");
      const hasWarn = allIssues.some((i) => i.severity === "WARN");
      if (hasErr) subBox.classList.add("has-err");
      else if (hasWarn) subBox.classList.add("has-warn");
      $("liveSubtitleMeta").textContent = activeSubs
        .map((s) => `${s.id} · ${s.cps}字/秒 · 宽${s.max_line_units}${allIssues.length ? " · ⚠ " + allIssues.map((i) => i.code).join(",") : ""}`)
        .join(" | ");
    } else {
      $("liveSubtitleText").textContent = "（当前帧无字幕）";
      $("liveSubtitleMeta").textContent = "";
    }
  }

  function makeDecorativeEnvelopeSvg(seed) {
    const svg = svgEl("svg", { class: "clip-wave-svg", viewBox: "0 0 200 16", preserveAspectRatio: "none" });
    let d = "M 0 16 ";
    for (let x = 0; x <= 200; x += 5) {
      const h = 4 + ((Math.sin((x + seed * 17) * 0.27) + 1) * 4.5) + ((Math.cos((x + seed * 9) * 0.61) + 1) * 1.5);
      d += `L ${x} ${(16 - Math.min(14, h)).toFixed(1)} `;
    }
    d += "L 200 16 Z";
    svg.appendChild(svgEl("path", { d, fill: "rgba(147, 197, 253, 0.35)" }));
    return svg;
  }

  function renderTimeline() {
    const snap = state.snapshot;
    if (!snap) return;
    const tl = snap.timeline;
    const dur = Math.max(0.5, Number(tl.duration_sec) || 1);
    const canvas = $("timelineCanvas");
    const lanePx = Math.max(700, Math.round(dur * 145 * state.zoom));
    canvas.style.width = `${88 + lanePx}px`;

    const ruler = $("rulerLane");
    clearEl(ruler);
    const step = dur <= 4 ? 0.5 : dur <= 20 ? 1 : dur <= 60 ? 5 : 10;
    for (let s = 0; s <= dur + 1e-6; s += step) {
      const tick = el("div", { className: "ruler-tick" }, `${s.toFixed(step < 1 ? 1 : 0)}s`);
      tick.style.left = `${(s / dur) * 100}%`;
      ruler.appendChild(tick);
    }

    const { totalFrames } = getClock(tl);
    const cutFrames = Array.isArray(tl.cut_frames)
      ? tl.cut_frames
      : (tl.cut_points || []).map((sec) => secToFrame(sec, tl));
    for (const cutF of cutFrames) {
      const cutSec = frameToSec(cutF, tl);
      const marker = el("div", { className: "cut-marker", title: `剪口切点 F ${cutF} (${cutSec.toFixed(3)}s，点击跳转)` });
      marker.style.left = `${(totalFrames > 0 ? (cutF / totalFrames) : (cutSec / dur)) * 100}%`;
      marker.onpointerdown = (e) => {
        e.stopPropagation();
        stopPlayback();
        setPlayheadFrame(cutF, { syncVideo: true });
      };
      ruler.appendChild(marker);
    }

    const scrubFromClientX = (clientX) => {
      const rect = ruler.getBoundingClientRect();
      const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / Math.max(1, rect.width)));
      const targetF = totalFrames > 0 ? Math.min(totalFrames - 1, Math.floor(ratio * totalFrames)) : 0;
      setPlayheadFrame(targetF, { syncVideo: true });
    };
    ruler.onpointerdown = (e) => {
      stopPlayback();
      state.scrubbing = true;
      ruler.setPointerCapture(e.pointerId);
      scrubFromClientX(e.clientX);
    };
    ruler.onpointermove = (e) => {
      if (state.scrubbing) scrubFromClientX(e.clientX);
    };
    ruler.onpointerup = (e) => {
      state.scrubbing = false;
      try { ruler.releasePointerCapture(e.pointerId); } catch (_) {}
    };

    const place = (laneEl, start, end, cls, title, subtitle, payload, dimmed, rowBox) => {
      const leftPct = (Math.max(0, start) / dur) * 100;
      const widthPct = Math.max(0.7, ((Math.max(end, start + 0.02) - Math.max(0, start)) / dur) * 100);
      const block = el("div", { className: `clip-block ${cls}${dimmed ? " dimmed" : ""}` });
      block.style.left = `${leftPct}%`;
      block.style.width = `${Math.min(100 - leftPct, widthPct)}%`;
      if (rowBox) {
        block.style.top = `${rowBox.top}px`;
        block.style.bottom = "auto";
        block.style.height = `${rowBox.height}px`;
      }
      block.appendChild(el("div", { className: "clip-title" }, title));
      if (subtitle) block.appendChild(el("div", { className: "clip-sub" }, subtitle));
      if (state.selectedItem && state.selectedItem.uid === payload.uid) block.classList.add("selected");
      block.onclick = (e) => {
        e.stopPropagation();
        stopPlayback();
        const scrollEl = $("timelineScroll");
        const prevScrollLeft = scrollEl ? scrollEl.scrollLeft : 0;
        state.selectedItem = payload;
        const targetF = Number.isInteger(payload.data && payload.data.start_frame)
          ? payload.data.start_frame
          : secToFrame(start, tl);
        setPlayheadFrame(targetF, { syncVideo: true });
        renderTimeline();
        if (scrollEl) scrollEl.scrollLeft = prevScrollLeft;
        renderInspector(payload);
      };
      laneEl.appendChild(block);
      return block;
    };

    const laneBroll = $("laneBroll");
    const laneKeep = $("laneKeep");
    const laneNar = $("laneNarration");
    const laneSub = $("laneSubtitle");
    [laneBroll, laneKeep, laneNar, laneSub].forEach(clearEl);

    const fMode = state.filterMode;

    for (const br of tl.brolls || []) {
      const pendingSem = br.semantic_review_status === "PENDING_SEMANTIC_REVIEW";
      const dimmed = (fMode === "issues" && !pendingSem) || fMode === "protect";
      place(
        laneBroll, br.start, br.end, `clip-broll ${pendingSem ? "pending-sem" : ""}`,
        `${br.id} · ${br.effect}${pendingSem ? " · 待核" : ""}`, br.source,
        { uid: `broll:${br.id}`, kind: "BROLL", data: br }, dimmed
      );
    }

    (tl.keeps || []).forEach((k, idx) => {
      const hasProt = (k.protects || []).length > 0;
      const dimmed = (fMode === "issues") || (fMode === "protect" && !hasProt);
      const block = place(
        laneKeep, k.program_in, k.program_out, "clip-keep",
        `${k.id} (${k.source_in}..${k.source_out}s)`,
        k.original_quote || k.purpose,
        { uid: `keep:${k.id}`, kind: "KEEP", data: k }, dimmed
      );
      block.appendChild(makeDecorativeEnvelopeSvg(idx + 1));
      const segDur = Math.max(0.001, k.program_out - k.program_in);
      for (const pr of k.protects || []) {
        const pEl = el("div", { className: "clip-protect", title: `语音保护区 PROTECT [${pr.source_in}..${pr.source_out}s]` });
        pEl.style.left = `${((pr.program_in - k.program_in) / segDur) * 100}%`;
        pEl.style.width = `${((pr.program_out - pr.program_in) / segDur) * 100}%`;
        block.appendChild(pEl);
      }
    });

    for (const nar of tl.narrations || []) {
      const hasConflict = Boolean(nar.conflict_with && nar.conflict_with.length && !nar.allow_dialogue_overlap);
      const dimmed = (fMode === "issues" && !hasConflict) || fMode === "protect";
      place(
        laneNar, nar.start, nar.end, `clip-narration ${hasConflict ? "conflict" : ""}`,
        `${nar.id}${hasConflict ? " · 轨冲突" : ""}`,
        nar.produced_path || "旁白轨",
        { uid: `nar:${nar.id}`, kind: "NARRATION", data: nar }, dimmed
      );
    }

    // 字幕轨自动多层防重叠排布（ASS 与 SUB 并发时不叠压）
    const sortedSubs = (tl.subtitles || []).slice().sort((a, b) => (a.start - b.start) || (a.end - b.end));
    const rowEnds = [];
    const subRows = [];
    for (const sub of sortedSubs) {
      let rowIdx = rowEnds.findIndex((endT) => endT <= sub.start + 1e-4);
      if (rowIdx === -1) {
        rowIdx = rowEnds.length;
        rowEnds.push(sub.end);
      } else {
        rowEnds[rowIdx] = Math.max(rowEnds[rowIdx], sub.end);
      }
      subRows.push({ sub, rowIdx });
    }
    const totalSubRows = Math.max(1, rowEnds.length);
    const subRowHeight = 36;
    laneSub.style.height = `${Math.max(46, totalSubRows * subRowHeight + 10)}px`;

    for (const { sub, rowIdx } of subRows) {
      const hasErr = (sub.issues || []).some((i) => i.severity === "ERROR");
      const hasWarn = (sub.issues || []).some((i) => i.severity === "WARN");
      const dimmed = (fMode === "issues" && !hasErr && !hasWarn) || fMode === "protect";
      place(
        laneSub, sub.start, sub.end, `clip-subtitle ${hasErr ? "has-err" : hasWarn ? "has-warn" : ""}`,
        `${sub.id} · ${sub.cps}字/秒`,
        sub.text.replace(/\n/g, " / "),
        { uid: `sub:${sub.id}`, kind: "SUBTITLE", data: sub }, dimmed,
        totalSubRows > 1 ? { top: 5 + rowIdx * subRowHeight, height: subRowHeight - 4 } : null,
      );
    }

    updatePlayheadUI();
  }

  function renderTopologyPane() {
    const snap = state.snapshot;
    const wrap = $("topoCanvasWrap");
    clearEl(wrap);
    if (!snap || !snap.agent_topology) return;

    const topo = snap.agent_topology;
    const svg = svgEl("svg", { class: "topo-svg", viewBox: "0 0 1190 315", preserveAspectRatio: "xMidYMid meet" });

    // 定义箭头 marker
    const defs = svgEl("defs");
    for (const [id, color] of [["arr-normal", "#64748b"], ["arr-iso", "#38bdf8"], ["arr-rework", "#f5a524"], ["arr-human", "#10b981"]]) {
      const mk = svgEl("marker", { id, markerWidth: 8, markerHeight: 8, refX: 7, refY: 3.5, orient: "auto" });
      mk.appendChild(svgEl("polygon", { points: "0 0, 8 3.5, 0 7", fill: color }));
      defs.appendChild(mk);
    }
    svg.appendChild(defs);

    // 独立盲审零泄漏隔离虚线防护框
    svg.appendChild(svgEl("rect", {
      x: 742, y: 40, width: 200, height: 214, rx: 11,
      fill: "rgba(56, 189, 248, 0.045)", stroke: "#38bdf8", "stroke-width": 1.3, "stroke-dasharray": "6 4",
    }));
    svg.appendChild(svgEl("text", {
      x: 842, y: 60, "text-anchor": "middle", fill: "#38bdf8", "font-size": 10, "font-weight": 700, "font-family": "var(--font-mono)",
    }, "ISOLATED BLIND REVIEW"));

    // 人工终审锁防护框
    svg.appendChild(svgEl("rect", {
      x: 984, y: 40, width: 196, height: 214, rx: 11,
      fill: "rgba(245, 165, 36, 0.05)", stroke: "#f5a524", "stroke-width": 1.5,
    }));
    svg.appendChild(svgEl("text", {
      x: 1082, y: 60, "text-anchor": "middle", fill: "#f5a524", "font-size": 10, "font-weight": 700, "font-family": "var(--font-mono)",
    }, snap.delivery?.isolated_test ? "HUMAN REVIEW ONLY" : "HUMAN FINAL GATE"));

    const byId = Object.fromEntries((topo.nodes || []).map((n) => [n.id, n]));
    const NODE_HALF_W = 87;
    const NODE_HALF_H = 38;

    const edgeLabels = [];

    // 先绘制所有连接路径
    for (const edge of topo.edges || []) {
      const a = byId[edge.from];
      const b = byId[edge.to];
      if (!a || !b) continue;
      let pathD = "";
      let stroke = "#475569";
      let dash = null;
      let marker = "url(#arr-normal)";
      let lx = (a.x + b.x) / 2;
      let ly = (a.y + b.y) / 2;

      if (edge.kind === "rework") {
        // 底部平滑回流至 Director
        pathD = `M ${a.x} ${a.y + NODE_HALF_H + 2} C ${a.x} 296, ${b.x} 296, ${b.x} ${b.y + NODE_HALF_H + 4}`;
        stroke = "#f5a524";
        dash = "5 4";
        marker = "url(#arr-rework)";
        lx = (a.x + b.x) / 2;
        ly = 290;
      } else if (a.x === b.x) {
        // 垂直上下连接（Research -> Planner）
        pathD = `M ${a.x} ${a.y + NODE_HALF_H + 1} L ${b.x} ${b.y - NODE_HALF_H - 3}`;
        lx = a.x;
        ly = (a.y + b.y) / 2;
      } else {
        const x1 = a.x + NODE_HALF_W + 2;
        const x2 = b.x - NODE_HALF_W - 4;
        const midX = (x1 + x2) / 2;
        pathD = `M ${x1} ${a.y} C ${midX} ${a.y}, ${midX} ${b.y}, ${x2} ${b.y}`;
        lx = midX;
        ly = (a.y + b.y) / 2;
        if (edge.kind === "isolated") { stroke = "#38bdf8"; dash = "5 3"; marker = "url(#arr-iso)"; }
        if (edge.kind === "human_gate") { stroke = "#10b981"; marker = "url(#arr-human)"; }
        // 特殊长斜边标签微调避让
        if (edge.from === "editorial" && edge.to === "media_engine") { ly = (a.y + b.y) / 2 + 12; }
        if (edge.from === "media_engine" && edge.to === "reviewer") { ly = a.y - 22; }
        if (edge.from === "reviewer" && edge.to === "human") { ly = a.y - 22; }
      }
      svg.appendChild(svgEl("path", {
        d: pathD, fill: "none", stroke, "stroke-width": 1.7,
        "stroke-dasharray": dash, "marker-end": marker,
      }));
      edgeLabels.push({ x: lx, y: ly, text: edge.label, stroke });
    }

    // 绘制节点（压在连线之上）
    for (const node of topo.nodes || []) {
      const tone = statusTone(node.status);
      const color = toneColor(tone);
      const isSelected = state.selectedItem && state.selectedItem.uid === `agent:${node.id}`;
      const g = svgEl("g", { class: "topo-node" });
      if (isSelected) {
        g.appendChild(svgEl("rect", {
          x: node.x - NODE_HALF_W - 4, y: node.y - NODE_HALF_H - 4,
          width: NODE_HALF_W * 2 + 8, height: NODE_HALF_H * 2 + 8, rx: 11,
          fill: "none", stroke: "#f5a524", "stroke-width": 1.6, opacity: 0.9,
        }));
      }
      g.appendChild(svgEl("rect", {
        x: node.x - NODE_HALF_W, y: node.y - NODE_HALF_H,
        width: NODE_HALF_W * 2, height: NODE_HALF_H * 2, rx: 9,
        fill: "#131924", stroke: color, "stroke-width": node.human_lock ? 2 : 1.4,
      }));
      g.appendChild(svgEl("circle", { cx: node.x - NODE_HALF_W + 14, cy: node.y - 18, r: 4.2, fill: color }));
      g.appendChild(svgEl("text", {
        x: node.x - NODE_HALF_W + 25, y: node.y - 14, fill: "#f1f5f9", "font-size": 11.5, "font-weight": 700,
      }, node.title));
      g.appendChild(svgEl("text", {
        x: node.x - NODE_HALF_W + 12, y: node.y + 5, fill: "#94a3b8", "font-size": 10,
      }, node.subtitle));
      g.appendChild(svgEl("text", {
        x: node.x - NODE_HALF_W + 12, y: node.y + 24, fill: color, "font-size": 10, "font-family": "var(--font-mono)",
      }, node.metric));
      g.onclick = () => {
        const payload = { uid: `agent:${node.id}`, kind: "AGENT_NODE", data: node };
        state.selectedItem = payload;
        renderTopologyPane();
        renderInspector(payload);
      };
      svg.appendChild(g);
    }

    // 最后绘制带深色药丸底托的边标签，确保 100% 不压线、不被节点遮挡
    for (const lb of edgeLabels) {
      const approxW = Math.max(54, lb.text.length * 9.5 + 16);
      const pillG = svgEl("g");
      pillG.appendChild(svgEl("rect", {
        x: lb.x - approxW / 2, y: lb.y - 10, width: approxW, height: 19, rx: 9.5,
        fill: "#0b0f17", stroke: lb.stroke, "stroke-width": 0.9, opacity: 0.96,
      }));
      pillG.appendChild(svgEl("text", {
        x: lb.x, y: lb.y + 3, "text-anchor": "middle", fill: "#cbd5e1", "font-size": 9.8, "font-family": "var(--font-sans)",
      }, lb.text));
      svg.appendChild(pillG);
    }

    wrap.appendChild(svg);

    // 真实执行态明细卡片矩阵（区分真实执行 / 模拟夹具 / 过期 / 等待 / 未执行）
    const matrix = el("div", { className: "agent-role-grid" });
    for (const node of topo.nodes || []) {
      const tone = statusTone(node.status);
      const card = el("div", { className: `agent-role-card tone-${tone}` });
      const top = el("div", { className: "agent-role-head" });
      top.appendChild(el("span", { className: "agent-role-title" }, node.title));
      top.appendChild(el("span", { className: `pill pill-${tone}` }, node.execution_mode || node.status));
      card.appendChild(top);
      card.appendChild(el("div", { className: "agent-role-line" }, `输入: ${node.inputs_summary || "-"}`));
      card.appendChild(el("div", { className: "agent-role-line" }, `输出: ${node.outputs_summary || "-"}`));
      card.appendChild(el("div", { className: "agent-role-line" }, `依据: ${node.evidence_basis || "-"}`));
      if (node.unsealed_draft && node.unsealed_draft.present) {
        const ud = node.unsealed_draft;
        card.appendChild(el(
          "div",
          { className: "agent-role-line" },
          `⚠ 未封存草稿(绝不视作完成): phase=${ud.phase} · schema=${ud.schema_valid ? "VALID" : "INVALID"} · log=${ud.log_exists ? "有" : "缺"} · sha=${String(ud.result_sha256 || "-").slice(0, 12)}`
        ));
      }
      card.appendChild(el("div", { className: "agent-role-wait" }, `等待: ${node.waiting_for || "NONE"}`));
      card.onclick = () => {
        const payload = { uid: `agent:${node.id}`, kind: "AGENT_NODE", data: node };
        state.selectedItem = payload;
        renderTopologyPane();
        renderInspector(payload);
      };
      matrix.appendChild(card);
    }
    wrap.appendChild(matrix);
  }

  function renderDiffPane() {
    const snap = state.snapshot;
    const box = $("diffContainer");
    clearEl(box);
    if (!snap) return;
    const diffs = snap.revision_diffs || [];
    $("diffCountBadge").textContent = `${diffs.length} 次版本变更`;
    if (!diffs.length) {
      box.appendChild(el("div", { className: "kv-row" }, "当前尚无历史 Patch 版本差异（提交修改后将在此双栏呈现帧数、字幕与 B-roll 精确对比）"));
      return;
    }

    for (const d of diffs) {
      const card = el("div", { className: "diff-card" });
      const head = el("div", { className: "diff-head" });
      head.appendChild(el("span", { className: "kv-code" }, `rev ${d.revision} · ${d.op} · 目标 ${d.target}`));
      const badges = el("div", { className: "pill-group" });
      badges.appendChild(el("span", { className: `pill ${d.audio_changed ? "pill-warn" : "pill-ok"}` }, d.audio_changed ? "音频变更" : "原声未动"));
      if (d.preview_cleared) badges.appendChild(el("span", { className: "pill pill-err" }, "旧试听已清"));
      if (d.warning) badges.appendChild(el("span", { className: "pill pill-err" }, "完整性告警"));
      badges.appendChild(el("span", { className: "pill pill-info" }, `${String(d.before_hash || "").slice(0, 8)} → ${String(d.after_hash || "").slice(0, 8)}`));
      head.appendChild(badges);
      card.appendChild(head);
      if (d.warning) {
        card.appendChild(el("div", { className: "kv-row err" }, `⚠ ${d.warning}`));
      }

      const cols = el("div", { className: "diff-columns" });
      const beforeLines = [];
      const afterLines = [];
      for (const sc of d.segment_changes || []) {
        beforeLines.push(`[KEEP ${sc.id}] 源 ${JSON.stringify(sc.before_range)} · program_in=${sc.before_program_in}`);
        afterLines.push(`[KEEP ${sc.id}] 源 ${JSON.stringify(sc.after_range)} · program_in=${sc.after_program_in} (Δ ${sc.delta_sec}s / ${sc.delta_frames >= 0 ? "+" : ""}${sc.delta_frames}f)`);
      }
      for (const sub of d.subtitle_changes || []) {
        const bRng = sub.before_range ? ` @${JSON.stringify(sub.before_range)}` : "";
        const aRng = sub.after_range ? ` @${JSON.stringify(sub.after_range)}` : "";
        beforeLines.push(`[SUB ${sub.id}${bRng}] ${sub.before_text ?? "(无)"}`);
        afterLines.push(`[SUB ${sub.id}${aRng}] ${sub.after_text ?? "(删除)"}`);
      }
      for (const br of d.broll_changes || []) {
        const bRng = br.before_range ? ` @${JSON.stringify(br.before_range)}` : "";
        const aRng = br.after_range ? ` @${JSON.stringify(br.after_range)}` : "";
        beforeLines.push(`[BROLL ${br.id}${bRng}] ${br.before_source} (${br.before_effect}) · ${br.before_semantic || "-"}`);
        afterLines.push(`[BROLL ${br.id}${aRng}] ${br.after_source} (${br.after_effect}) · ${br.after_semantic || "-"}`);
      }
      if (!beforeLines.length && !afterLines.length) {
        beforeLines.push(`旧 Plan Hash: ${d.before_hash || "-"}`);
        afterLines.push(`Patch 负载: ${JSON.stringify(d.patch, null, 2)}`);
      }
      cols.appendChild(el("div", { className: "diff-side diff-before" }, `修改前 (Before)\n${beforeLines.join("\n")}`));
      cols.appendChild(el("div", { className: "diff-side diff-after" }, `修改后 (After)\n${afterLines.join("\n")}`));
      card.appendChild(cols);
      box.appendChild(card);
    }
  }

  function renderGatesPane() {
    const snap = state.snapshot;
    if (!snap) return;
    const dims = snap.delivery.dimensions;
    const grid = $("fourDimGrid");
    clearEl(grid);

    const cards = [
      {
        label: "1. 技术检查 (Technical QA)",
        status: dims.technical_qa.status,
        note: `dirty=${dims.technical_qa.dirty_scopes.length} · blockers=${dims.technical_qa.blockers.length}`,
      },
      {
        label: "2. 文本与证据阅读",
        status: dims.text_evidence.full_transcript_understood ? "DONE" : "NOT_RECORDED",
        note: `creative_contract=${dims.text_evidence.creative_contract_bound ? "已绑定" : "未绑定"}`,
      },
      {
        label: "3. 独立审查原判与看听",
        status: dims.perception_and_independent_review.reviewer_verdict,
        note: playbackNote(snap) ? "独立审查保留原判。本人已另行看听。" : `delivery=${dims.perception_and_independent_review.delivery_state} · 连续看听=HUMAN_REQUIRED`,
      },
      {
        label: snap.delivery.isolated_test ? "4. 隔离试剪" : "4. 人工批准 (Human)",
        status: dims.human_approval.status,
        note: snap.delivery.isolated_test ? (playbackNote(snap) || "仅供看听和反馈，禁止冻结") :
          dims.human_approval.approved_at ? `批准时间 ${dims.human_approval.approved_at}` :
          snap.state === "FINALIZED" ? "工程已冻结。当前视图未确认原批准记录。" : "本版尚无已核验的人工批准。",
      },
    ];
    for (const c of cards) {
      const box = el("div", { className: "dim-card" });
      box.appendChild(el("span", { className: "micro-label" }, c.label));
      box.appendChild(el("div", { className: `dim-status ${statusTone(c.status)}` }, c.status));
      box.appendChild(el("div", { className: "dim-note" }, c.note));
      grid.appendChild(box);
    }

    const qaList = $("qaDetailList");
    clearEl(qaList);
    const ud = snap.reviewer_execution && snap.reviewer_execution.unsealed_draft;
    if (ud && ud.present) {
      const row = el("div", { className: "kv-row warn" });
      row.appendChild(el("span", { className: "kv-code" }, "UNSEALED_DRAFT"));
      row.appendChild(document.createTextNode(
        `检测到未封存独立审片草稿（${ud.state_note} · phase=${ud.phase} · status=${ud.dispatch_status} · schema=${ud.schema_valid ? "合法" : "残缺/非法"} · sha=${String(ud.result_sha256 || "-").slice(0, 12)}）。绝不视作已完成，须由原执行者核实封存或退回重派。`
      ));
      qaList.appendChild(row);
    }
    const revExec = snap.reviewer_execution || {};
    if (revExec.technical_dependency_status === "RECOVERED" && revExec.recovered_historical_error) {
      const rec = revExec.recovered_historical_error;
      const row = el("div", { className: "kv-row ok" });
      row.appendChild(el("span", { className: "kv-code" }, "DEPENDENCY_RECOVERED"));
      row.appendChild(document.createTextNode(
        `历史依赖异常已恢复（recovered_at=${rec.recovered_at || "-"} · delivery=${rec.delivery_state || "-"}；非当前阻断）。原错误: ${(rec.previous_error && rec.previous_error.message) || "-"}`
      ));
      qaList.appendChild(row);
    } else if (revExec.technical_dependency_status === "ERROR_ACTIVE" && revExec.active_error) {
      const row = el("div", { className: "kv-row err" });
      row.appendChild(el("span", { className: "kv-code" }, "DEPENDENCY_ERROR"));
      row.appendChild(document.createTextNode(
        `当前存在未恢复依赖错误: ${revExec.active_error.message || "-"}`
      ));
      qaList.appendChild(row);
    }
    if (snap.structural_options && snap.structural_options.selected_option_id) {
      const so = snap.structural_options;
      const row = el("div", { className: "kv-row" });
      row.appendChild(el("span", { className: "kv-code" }, "DUAL_STRUCTURE"));
      row.appendChild(document.createTextNode(
        `当前物化方案: ${so.selected_option_id} · 未渲染备选: ${(so.unrendered_alternatives || []).join(", ") || "无"}`
      ));
      qaList.appendChild(row);
    }
    const narrativePct = n => Number.isFinite(n) ? (100 * n).toFixed(1) + "%" : "未知";
    const appendTiming = (label, fit, speech, detail) => {
      if (!fit || !Number.isFinite(fit.actual_sec)) return;
      const line = el("div", { className: "kv-row" });
      line.appendChild(el("span", { className: "kv-code" }, label));
      const parts = ["节目 " + fit.actual_sec + " 秒"];
      if (Number.isFinite(fit.speech_sec)) parts.push("对白 " + fit.speech_sec + " 秒");
      if (Number.isFinite(fit.target_sec)) parts.push("目标 " + fit.target_sec + " 秒" +
        (fit.status === "ON_TARGET" ? "（达到）" : "（未达到）"));
      if (speech) parts.push("估算受访者占比 " + narrativePct(speech.interviewee_voice_ratio),
        "说话人未知 " + narrativePct(speech.unknown_speaker_ratio));
      if (detail) parts.push(detail);
      line.appendChild(document.createTextNode(parts.join(" · ")));
      qaList.appendChild(line);
    };
    const proposed = snap.structural_options || {};
    const comparison = proposed.option_comparison || {};
    (proposed.options || []).forEach((opt, i) => {
      const id = opt.option_id;
      const opening = (comparison.opening_diff || {})[id] || opt.opening_hook || "";
      const ending = (comparison.ending_diff || {})[id] || "";
      const notes = (comparison.relisten_ranges || {})[id] || [];
      appendTiming("原方案 " + (i === 0 ? "A" : "B"), (comparison.duration_fit || {})[id],
        (comparison.speech_metrics || {})[id],
        "开场「" + opening + "」 结尾「" + ending + "」 · 建议复听 " + notes.length + " 处");
    });
    if (snap.narrative_coherence && snap.narrative_coherence.audit) {
      const nc = snap.narrative_coherence;
      const aud = nc.audit;
      const gs = nc.graph_summary || {};
      appendTiming("当前剪辑", aud.duration_fit, aud.speech_metrics, "依据转录和节目时间，仍需复听");
      const ncRow = el("div", { className: `kv-row ${aud.status === "FAIL" ? "err" : (aud.status === "WARN" ? "warn" : "ok")}` });
      ncRow.appendChild(el("span", { className: "kv-code" }, `叙事连贯性 ${aud.status}`));
      ncRow.appendChild(document.createTextNode(
        `当前文字与时间线检查 ${aud.defect_count} 处（FAIL ${aud.fail_count} / WARN ${aud.warn_count}）· 图谱: ${gs.qa_pair_count || 0} 问答对 / ${gs.turning_point_count || 0} 转折 / ${gs.counterexample_count || 0} 反例限定 / ${gs.conclusion_count || 0} 结论`
      ));
      qaList.appendChild(ncRow);
      for (const df of (aud.defects || []).slice(0, 6)) {
        const dRow = el("div", { className: `kv-row ${df.severity === "FAIL" ? "err" : (df.severity === "WARN" ? "warn" : "")}` });
        dRow.appendChild(el("span", { className: "kv-code" }, `${df.code} @ ${df.at_keep_id}`));
        const restoreTxt = df.restore_segment
          ? ` · 建议补回原片 [${df.restore_segment.start}..${df.restore_segment.end}s] (+${df.added_seconds}s): ${df.why_restore}`
          : ` · ${df.why_restore}`;
        dRow.appendChild(document.createTextNode(`${df.detail}${restoreTxt}`));
        qaList.appendChild(dRow);
      }
    }
    const retimes = (snap.timeline && snap.timeline.retime_mappings) || [];
    for (const rm of retimes) {
      const row = el("div", { className: "kv-row" });
      row.appendChild(el("span", { className: "kv-code" }, `RETIME ${rm.rate || "?"}x`));
      row.appendChild(document.createTextNode(
        `${rm.asset_id || "asset"}: Raw ${JSON.stringify(rm.raw_range)} → Pool ${JSON.stringify(rm.pool_range)} · 音频 ${rm.audio_treatment}（逐采样映射=${rm.audio_sample_mapping || "UNKNOWN"}）`
      ));
      qaList.appendChild(row);
    }
    const transitions = (snap.timeline && snap.timeline.transitions) || [];
    for (const tr of transitions) {
      const row = el("div", { className: "kv-row" });
      const f = Number.isInteger(tr.cut_frame) ? tr.cut_frame : ((tr.program_frames && tr.program_frames[0]) || 0);
      const go = el("button", { className: "btn btn-ghost", type: "button" }, `叠化 F ${f}`);
      go.onclick = () => { stopPlayback(); setPlayheadFrame(f, { syncVideo: true }); };
      row.appendChild(go);
      row.appendChild(document.createTextNode(
        `${tr.id} (${tr.left_id}→${tr.right_id}): ${tr.frames} 帧 ${tr.effect} · 区间 F ${JSON.stringify(tr.program_frames)} · 音频 ${tr.audio}`
      ));
      qaList.appendChild(row);
    }
    const autoRev = snap.auto_review;
    if (autoRev && autoRev.counts) {
      const counts = autoRev.counts;
      const arTone = autoRev.status === "FAIL" ? "err" : (counts.warn ? "warn" : "ok");
      const summaryRow = el("div", { className: `kv-row ${arTone}` });
      summaryRow.appendChild(el("span", { className: "kv-code" }, `自动审片 ${autoRev.status}`));
      summaryRow.appendChild(document.createTextNode(
        `优先汇总 ${counts.grouped_total} 组（原始保留 ${counts.raw_total} 条 · FAIL ${counts.fail} / WARN ${counts.warn} / INFO ${counts.info}）`
      ));
      qaList.appendChild(summaryRow);

      if (autoRev.dimensions) {
        const dimNames = {
          dialogue_audio_sync: "对白原声同步",
          transition_logic: "剪口与转场逻辑",
          human_lipsync: "真人唇形口型",
          subjective_audio_aesthetics: "主观听感与节奏",
        };
        for (const [dk, dv] of Object.entries(autoRev.dimensions)) {
          const dRow = el("div", { className: `kv-row ${statusTone(dv.status)}` });
          dRow.appendChild(el("span", { className: "kv-code" }, `${dimNames[dk] || dk}: ${dv.status}`));
          dRow.appendChild(document.createTextNode(dv.basis || ""));
          qaList.appendChild(dRow);
        }
      }

      if (autoRev.resolution_diff) {
        const rd = autoRev.resolution_diff;
        const rdRow = el("div", { className: `kv-row ${rd.resolved_count > 0 && !rd.new_count && !rd.remaining_count && !rd.unverified_count ? "ok" : "warn"}` });
        rdRow.appendChild(el("span", { className: "kv-code" }, "返工复核"));
        rdRow.appendChild(document.createTextNode(
          `已解决 ${rd.resolved_count} 项 · 仍待处理 ${rd.remaining_count} 项 · 未复核 ${rd.unverified_count || 0} 项 · 新增 ${rd.new_count} 项`
        ));
        qaList.appendChild(rdRow);
      }

      const topItems = autoRev.top_priority_issues || [];
      for (const issue of topItems) {
        const row = el("div", { className: `kv-row ${issue.severity === "FAIL" ? "err" : (issue.severity === "WARN" ? "warn" : "")}` });
        const pStart = Number((issue.program_range_sec && issue.program_range_sec[0]) || 0);
        const go = el("button", { className: "btn btn-ghost", type: "button" }, `${pStart.toFixed(2)}s`);
        go.onclick = () => {
          stopPlayback();
          const fps = (snap.timeline && snap.timeline.fps) || 24;
          setPlayheadFrame(Math.round(pStart * fps), { syncVideo: true });
        };
        row.appendChild(go);
        const srcText = issue.source_range_sec ? `源 ${issue.source_range_sec[0]}..${issue.source_range_sec[1]}s` : "源未映射";
        const mergedText = issue.merged_count > 1 ? ` ×${issue.merged_count}` : "";
        const actionDetail = (issue.suggested_action && issue.suggested_action.detail) || "";
        row.appendChild(document.createTextNode(
          ` [${issue.severity}] ${issue.code}${mergedText} · ${srcText} · ${issue.confidence_basis || ""} ${actionDetail ? `· 建议: ${actionDetail}` : ""}`
        ));
        const patch = issue.suggested_action && issue.suggested_action.proposed_patch;
        if (patch && patch.op === "replace_subtitle" && $("patchOp")) {
          const fillBtn = el("button", { className: "btn btn-ghost", type: "button" }, "预填局部修复");
          fillBtn.onclick = () => {
            $("patchOp").value = "replace_subtitle";
            if ($("patchTargetId")) $("patchTargetId").value = patch.subtitle_id || "";
            if ($("patchValue")) $("patchValue").value = patch.text || "";
            if ($("commentOp")) $("commentOp").value = "replace_subtitle";
            if ($("commentTargetId")) $("commentTargetId").value = patch.subtitle_id || "";
            if ($("commentValue")) $("commentValue").value = patch.text || "";
          };
          row.appendChild(fillBtn);
        }
        qaList.appendChild(row);
      }
    }
    const edit = snap.cut_continuity;
    if (edit && snap.media_playback && edit.media_sha256 === snap.media_playback.sha256) {
      const labels = { SHORT_SHOT: "短残镜", SUBTITLE_GAP: "字幕短暂空档",
        RAPID_CHANGE: "画面快速变化", SINGLE_FRAME_RETURN: "疑似单帧闪画",
        BLACK_FRAME: "意外黑帧", REPEATED_BROLL: "重复 B-roll",
        UNEXPLAINED_FREEZE: "无理由定格", MISSING_CUT_WHY: "缺少剪辑理由",
        SHORT_MUSIC_CUE: "过短纯音乐片段" };
      const count = edit.findings.length;
      const contObs = edit.continuous_motion_observations || [];
      qaList.appendChild(el("div", { className: "kv-row" },
        `已检查 ${edit.total_frames} 帧，${count ? `建议复看 ${count} 处` : "未触发剪口或字幕短空档提示"}${contObs.length ? `（另记录 ${contObs.length} 处单镜头连续运动，已排除误报）` : ""}。${playbackNote(snap) ? "已收看听反馈，未逐字验收字幕。" : "仍需完整看听。"}`));
      const jump = (frame, text) => {
        const row = el("div", { className: "kv-row" });
        const go = el("button", { className: "btn btn-ghost", type: "button" },
          `${frameToSec(frame, snap.timeline).toFixed(2)} 秒 · F ${frame}`);
        go.onclick = () => { stopPlayback(); setPlayheadFrame(frame, { syncVideo: true }); };
        row.appendChild(go);
        row.appendChild(document.createTextNode(text));
        qaList.appendChild(row);
      };
      for (const item of edit.findings) {
        const fix = item.suggested_fix && item.suggested_fix.detail ? ` · 建议: ${item.suggested_fix.detail}` : "";
        jump(item.start_frame, `${labels[item.code] || "待复看"} · ${item.end_frame - item.start_frame} 帧${fix}`);
      }
      for (const obs of contObs) {
        jump(obs.start_frame, `连续运动（非误切）· 源帧 ${obs.source_frame_start}..${obs.source_frame_end} · Δ=${JSON.stringify(obs.top_deltas || [])}`);
      }
      for (const cut of edit.joins) {
        jump(cut.f, `剪口 · 前 ${cut.before_frames} 帧，后 ${cut.after_frames} 帧`);
      }
    }
    const blockers = dims.technical_qa.blockers || [];
    const checks = (snap.qa && snap.qa.checks) || {};
    for (const b of blockers) {
      const row = el("div", { className: "kv-row err" });
      row.appendChild(el("span", { className: "kv-code" }, "BLOCKER"));
      row.appendChild(document.createTextNode(b));
      qaList.appendChild(row);
    }
    const checkEntries = Object.entries(checks);
    if (!checkEntries.length && !blockers.length) {
      qaList.appendChild(el("div", { className: "kv-row" }, "当前尚无 QA.json 记录"));
    } else {
      for (const [k, v] of checkEntries) {
        const row = el("div", { className: `kv-row ${statusTone(v)}` });
        row.appendChild(el("span", { className: "kv-code" }, k));
        row.appendChild(document.createTextNode(String(v)));
        qaList.appendChild(row);
      }
    }

    const delList = $("deleteList");
    clearEl(delList);
    const dels = snap.timeline.deletes || [];
    if (!dels.length) {
      delList.appendChild(el("div", { className: "kv-row" }, "当前计划无 DELETE 删段记录"));
    } else {
      for (const d of dels) {
        const row = el("div", { className: "kv-row" });
        row.appendChild(el("span", { className: "kv-code" }, `${d.id} [${d.source_in}..${d.source_out}s]`));
        row.appendChild(document.createTextNode(d.reason || "（未填理由）"));
        delList.appendChild(row);
      }
    }
  }

  function renderDoctorPane() {
    const snap = state.snapshot;
    if (!snap) return;
    const doc = snap.doctor;
    const sum = $("doctorSummary");
    clearEl(sum);
    sum.appendChild(
      el(
        "div",
        { className: `kv-row ${statusTone(doc.health)}` },
        `健康状态: ${doc.health} · 哨兵: ${doc.sentinel_present ? "存在 (阻断中)" : "无"} · Plan Hash: ${doc.plan_hash ? doc.plan_hash.slice(0, 16) : "无"} · Journal 条数: ${doc.journal_entries}`
      )
    );

    const issuesEl = $("doctorIssues");
    clearEl(issuesEl);
    if (!doc.issues || !doc.issues.length) {
      issuesEl.appendChild(el("div", { className: "kv-row ok" }, "五方哈希对齐、无哨兵阻断、无结构异常"));
    } else {
      for (const item of doc.issues) {
        const cls = item.severity === "CRITICAL" || item.severity === "ERROR" ? "err" : item.severity === "WARN" ? "warn" : "";
        const row = el("div", { className: `kv-row ${cls}` });
        row.appendChild(el("span", { className: "kv-code" }, `[${item.severity}] ${item.code}`));
        row.appendChild(document.createTextNode(item.detail));
        issuesEl.appendChild(row);
      }
    }

    const stepsEl = $("nextActionSteps");
    clearEl(stepsEl);
    if (playbackNote(snap) && snap.delivery.next_action?.kind === "HUMAN_REVIEW") {
      stepsEl.appendChild(el("div", { className: "step-card" }, playbackNote(snap)));
      return;
    }
    const na = (snap.delivery && snap.delivery.next_action) || doc.recommended_action;
    if (!na) {
      stepsEl.appendChild(el("div", { className: "kv-row" }, "暂无下一步提示"));
      return;
    }
    const header = el("div", { className: "step-card" });
    header.appendChild(el("div", { className: "kv-code" }, `${na.kind || "ACTION"}${na.phase ? " · " + na.phase : ""}`));
    if (Array.isArray(na.command)) {
      header.appendChild(el("div", { className: "step-cmd" }, na.command.join(" ")));
    }
    stepsEl.appendChild(header);

    for (const s of na.steps || []) {
      const card = el("div", { className: "step-card" });
      card.appendChild(el("div", { className: "kv-code" }, `${s.step} [${s.status}]`));
      card.appendChild(el("div", { className: "dim-note" }, s.description || ""));
      if (Array.isArray(s.command)) {
        card.appendChild(el("div", { className: "step-cmd" }, s.command.join(" ")));
      }
      stepsEl.appendChild(card);
    }
  }

  function renderSubtitlesPane() {
    const snap = state.snapshot;
    if (!snap) return;
    const audit = snap.delivery.subtitle_audit || snap.doctor.subtitle_audit;
    const wordGaps = snap.asr_word_timing_gaps || { gap_count: 0, gaps: [], zero_duration_word_count: 0 };
    const list = $("subtitleIssuesList");
    clearEl(list);
    if (!audit && !wordGaps.gap_count && !wordGaps.zero_duration_word_count) {
      $("subAuditSummary").textContent = "无字幕轨道";
      list.appendChild(el("div", { className: "kv-row" }, "当前计划不包含字幕实体或 ASS 字幕轨"));
      return;
    }
    const errCnt = audit ? audit.error_count : 0;
    const warnCnt = audit ? audit.warning_count : 0;
    const tracksLbl = audit ? (audit.tracks_checked.join(", ") || "无") : "ASR 逐词对齐";
    const gapTotal = (wordGaps.gap_count || 0) || (wordGaps.zero_duration_word_count || 0);
    $("subAuditSummary").textContent = `错误 ${errCnt} · 告警 ${warnCnt} · ASR 逐词缺口 ${gapTotal} · 范围: ${tracksLbl}`;
    const all = audit
      ? [
          ...(audit.errors || []).map((x) => ({ ...x, sev: "ERROR" })),
          ...(audit.warnings || []).map((x) => ({ ...x, sev: "WARN" })),
        ]
      : [];
    if (!all.length && !(wordGaps.gaps || []).length && !(wordGaps.zero_duration_words || []).length) {
      list.appendChild(el("div", { className: "kv-row ok" }, "全部字幕起止、宽度、CPS 与轨道衔接均未检出异常（实际观感仍须人工复核）"));
      return;
    }
    for (const row of all) {
      const item = el("div", { className: `kv-row ${row.sev === "ERROR" ? "err" : "warn"}` });
      item.appendChild(el("span", { className: "kv-code" }, `[${row.sev}] ${row.id} · ${row.code}`));
      item.appendChild(document.createTextNode(row.detail));
      if (row.suggested_text) {
        item.appendChild(el("div", { className: "step-cmd" }, `建议无损断行:\n${row.suggested_text}`));
      }
      list.appendChild(item);
    }
    for (const g of wordGaps.gaps || []) {
      const item = el("div", { className: "kv-row warn" });
      const jump = el("button", { className: "btn btn-ghost", type: "button" }, `F ${g.program_frame} · ${g.program_range[0]}s`);
      jump.onclick = () => { stopPlayback(); setPlayheadFrame(g.program_frame, { syncVideo: true }); };
      item.appendChild(jump);
      item.appendChild(el("span", { className: "kv-code" }, `[ASR_WORD_GAP] ${g.keep_id} 源 ${g.source_range[0]}..${g.source_range[1]}s`));
      item.appendChild(document.createTextNode(` ${g.detail}｜原句: ${g.segment_text}`));
      list.appendChild(item);
    }
    if (!(wordGaps.gaps || []).length && (wordGaps.zero_duration_words || []).length) {
      for (const zw of wordGaps.zero_duration_words) {
        const item = el("div", { className: "kv-row warn" });
        const jump = el("button", { className: "btn btn-ghost", type: "button" }, `F ${zw.program_frame} · ${zw.program_sec}s`);
        jump.onclick = () => { stopPlayback(); setPlayheadFrame(zw.program_frame, { syncVideo: true }); };
        item.appendChild(jump);
        item.appendChild(el("span", { className: "kv-code" }, `[ASR_ZERO_DUR_WORD] ${zw.keep_id} 源 ${zw.source_sec}s`));
        item.appendChild(document.createTextNode(` 词 "${zw.word}" 为 Whisper 原生零时长 token（绝不补造时间戳，请人工听音核对）`));
        list.appendChild(item);
      }
    }
  }

  function renderPatchAndApprovalPanes() {
    const snap = state.snapshot;
    if (!snap) return;
    const g = snap.mutation_guard;
    const banner = $("patchGuardBanner");
    if (state.staticMode) {
      banner.textContent = "当前为离线单文件审片包，仅支持只读审阅；需运行本地工作台服务以执行 Dry-Run 或受控提交。";
      $("dryRunBtn").disabled = true;
      $("applyPatchBtn").disabled = true;
    } else if (g.can_mutate) {
      banner.textContent = "已启用受控补丁提交模式：提交自动携带 X-Studio-Token 与当前 expected_plan_hash，提交后强制重新打开受影响范围增量 QA。";
      $("dryRunBtn").disabled = false;
      $("applyPatchBtn").disabled = false;
    } else {
      const reasons = [];
      if (!g.server_allow_patch) reasons.push("服务处于默认只读模式 (--allow-patch 未开启)");
      if (g.is_frozen) reasons.push("工程已冻结 FINAL");
      if (g.is_managed_revision) reasons.push("受管返工目录写围栏保护");
      if (g.sentinel_present) reasons.push("存在未恢复补丁哨兵");
      banner.textContent = `只读保护中：可自由执行「零写入预检 (Dry-Run)」，禁止写入提交（原因：${reasons.join("；")}）。`;
      $("dryRunBtn").disabled = false;
      $("applyPatchBtn").disabled = true;
    }

    const isolated = snap.delivery?.isolated_test === true;
    document.querySelector('[data-tab="approval"]').textContent = isolated ? "试剪看听" : "终审状态";
    $("productionApproval").classList.toggle("hidden", isolated);
    $("isolatedReviewNotice").classList.toggle("hidden", !isolated);
    if (isolated) {
      $("isolatedReviewNotice").textContent = playbackNote(snap)
        ? playbackNote(snap) + " 本次反馈未逐字确认字幕。独立审查原判保留。"
        : "请连续看听当前试剪，记录有问题的时间点。本工程不接受批准口令，也不能冻结或发布。";
    }
    const phrases = snap.delivery?.exact_approval_phrases || [];
    const canCheck = !isolated && phrases.length > 0 && snap.delivery?.delivery_status === "READY_FOR_HUMAN_REVIEW";
    $("approvalChecks").classList.toggle("hidden", !canCheck);
    $("copyPhraseBtn").classList.toggle("hidden", !canCheck);
    $("verifyApprovalBtn").disabled = !canCheck;
    $("approvalInput").disabled = !canCheck;
    $("copyPhraseBtn").disabled = !canCheck;
    if (!canCheck) {
      $("approvalInput").value = "";
      $("approvalResultBox").textContent = "";
      $("exactPhraseText").textContent = isolated ? ""
        : snap.delivery?.delivery_status === "FINALIZED" ? "已核对冻结文件，无需再次批准。"
        : snap.state === "FINALIZED" ? "冻结文件或收据未通过核对，交付仍保持只读。"
        : snap.delivery?.dimensions?.human_approval?.status === "APPROVED" ? "已记录本版批准。"
        : snap.delivery?.delivery_blockers?.includes("OPERATOR_HOLD") ? "用户已暂停制作，暂不接受批准。"
        : snap.delivery?.certification?.status === "SEALED_BYTES_ONLY" ? "已核对封存文件。当前视图只供看听，不提供批准口令。"
        : "当前候选尚未通过交付检查。";
      return;
    }
    $("exactPhraseText").textContent = phrases[0];
  }

  function renderInspector(item) {
    const body = $("inspectorBody");
    clearEl(body);
    const snap = state.snapshot;
    if (!item) {
      $("inspectorType").textContent = "OVERVIEW";
      if (!snap) return;
      const fields = [
        ["Job ID", snap.job_id, true],
        ["工程状态", snap.state, true],
        ["交付状态", snap.delivery.delivery_status || "NOT_READY", true],
        ["Plan Revision", String(snap.delivery.plan_revision ?? 0), true],
        ["Plan Hash", snap.delivery.plan_hash || "无", true],
        ["来源 URL", snap.source_url || "本地素材", true],
        ["总时长", `${snap.timeline.duration_sec}s (${snap.timeline.fps} fps)`, true],
        ["保留段 / 删段", `${snap.timeline.keeps.length} KEEP / ${snap.timeline.deletes.length} DELETE`, true],
        ["B-roll / 字幕", `${snap.timeline.brolls.length} B-roll / ${snap.timeline.subtitles.length} 字幕`, true],
        ["变速 / 叠化", `${(snap.timeline.retime_mappings || []).length} 变速 / ${(snap.timeline.transitions || []).length} 叠化`, true],
        ["ASR 逐词缺口", `${(snap.asr_word_timing_gaps && snap.asr_word_timing_gaps.gap_count) || 0} 处（绝不补造时间戳）`, true],
        ["未封存草稿", (snap.reviewer_execution && snap.reviewer_execution.unsealed_draft && snap.reviewer_execution.unsealed_draft.present) ? snap.reviewer_execution.unsealed_draft.state_note : "无", true],
        ["依赖恢复态", (snap.reviewer_execution && snap.reviewer_execution.technical_dependency_status) || "CLEAN", true],
        ["版本变更次数", `${(snap.revision_diffs || []).length} 次`, true],
      ];
      for (const [label, val, mono] of fields) {
        const f = el("div", { className: "insp-field" });
        f.appendChild(el("span", { className: "micro-label" }, label));
        f.appendChild(el("div", { className: `insp-val ${mono ? "mono" : ""}` }, val));
        body.appendChild(f);
      }
      return;
    }

    $("inspectorType").textContent = item.kind;
    for (const [k, v] of Object.entries(item.data || {})) {
      const f = el("div", { className: "insp-field" });
      f.appendChild(el("span", { className: "micro-label" }, k));
      const isEmpty = v === null || v === undefined || v === "";
      const formatted = isEmpty
        ? "—（未设置）"
        : typeof v === "object"
          ? JSON.stringify(v, null, 2)
          : String(v);
      f.appendChild(el("div", { className: `insp-val ${isEmpty ? "empty" : typeof v === "object" ? "mono" : ""}` }, formatted));
      body.appendChild(f);
    }

    if (item.kind === "SUBTITLE" && item.data.track === "entities:SUBTITLE") {
      $("patchOp").value = "replace_subtitle";
      $("patchTargetId").value = item.data.id;
      $("patchValue").value = item.data.text;
    } else if (item.kind === "KEEP") {
      $("patchOp").value = "update_cut_boundary";
      $("patchTargetId").value = item.data.id;
      $("patchValue").value = String(item.data.source_out_raw ?? item.data.source_out);
    } else if (item.kind === "BROLL") {
      $("patchOp").value = "replace_broll";
      $("patchTargetId").value = item.data.id;
      $("patchValue").value = item.data.source;
      $("patchReason").value = item.data.reason || "";
    }
  }

  function renderCommentsPane() {
    const snap = state.snapshot;
    if (!snap) return;
    const g = snap.mutation_guard || {};
    const submitBtn = $("commentSubmitBtn");
    const previewBtn = $("commentPreviewBtn");
    const banner = $("commentGuardBanner");
    if (state.staticMode) {
      banner.textContent = "离线审片包模式：仅展示已记录的人工审片意见（origin=human_review_note），禁止离线提交修改。";
      submitBtn.disabled = true;
      previewBtn.disabled = true;
    } else if (g.can_mutate) {
      banner.textContent = "已启用受控审片返工模式：每条人工意见绑定精确 plan_hash，错版意见禁止套用，执行与撤回均走原子补丁与增量 QA（绝不代签批准）。";
      submitBtn.disabled = false;
      previewBtn.disabled = false;
    } else {
      banner.textContent = "只读模式：可「预检修改影响 (Dry-Run)」，如需记录或执行单条意见返工，请以 --allow-patch 启动本地工作台。";
      submitBtn.disabled = true;
      previewBtn.disabled = false;
    }

    const listEl = $("commentList");
    clearEl(listEl);
    const comments = snap.review_comments || [];
    if (!comments.length) {
      listEl.appendChild(el("div", { className: "kv-row" }, playbackNote(snap)
        ? "整体看听反馈已收录，暂无逐帧批注。"
        : "当前尚无人工审片意见（点击播控条「+ 当前帧提意见」即可针对具体画面记录可复查意见）"));
      return;
    }
    for (const c of comments) {
      const card = el("div", { className: `comment-card${c.stale_for_current_plan ? " stale" : ""}` });
      const head = el("div", { className: "comment-head" });
      head.appendChild(el("span", { className: "kv-code" }, `${c.comment_id} · F ${c.frame_in}..${c.frame_out} · ${c.target_id || c.target_kind}`));
      const badges = el("div", { className: "pill-group" });
      badges.appendChild(el("span", { className: "pill pill-info" }, c.origin || "human_review_note"));
      badges.appendChild(el("span", { className: `pill pill-${statusTone(c.status === "APPLIED" ? "PASS" : c.status === "REVERTED" ? "INFO" : "PENDING")}` }, c.status));
      if (c.stale_for_current_plan) {
        badges.appendChild(el("span", { className: "pill pill-err" }, "STALE_VERSION"));
      }
      head.appendChild(badges);
      card.appendChild(head);
      card.appendChild(el("div", { className: "comment-note" }, c.note));
      const pText = c.proposed_patch ? JSON.stringify(c.proposed_patch) : "（仅文字备注，无自动补丁）";
      card.appendChild(el("div", { className: "comment-meta" }, `绑定 rev ${c.plan_revision ?? "?"} (${String(c.plan_hash || "").slice(0, 10)}) · 方案: ${pText}`));
      if (c.overlapping_open_comments && c.overlapping_open_comments.length) {
        card.appendChild(el("div", { className: "comment-meta" }, `⚠ 与现有未结意见存在重叠/同目标：${c.overlapping_open_comments.join(", ")}`));
      }
      const acts = el("div", { className: "comment-actions" });
      const jumpBtn = el("button", { className: "btn btn-ghost", type: "button" }, `定位至 F ${c.frame_in}`);
      jumpBtn.onclick = () => { stopPlayback(); setPlayheadFrame(c.frame_in, { syncVideo: true }); };
      acts.appendChild(jumpBtn);

      if (c.status === "OPEN" && c.proposed_patch && !c.stale_for_current_plan && g.can_mutate && !state.staticMode) {
        const applyBtn = el("button", { className: "btn btn-primary", type: "button" }, "执行局部返工");
        applyBtn.onclick = async () => {
          const resp = await apiJson(`/api/jobs/${encodeURIComponent(state.currentJobId)}/comments/${encodeURIComponent(c.comment_id)}/apply`, {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Studio-Token": state.health.csrf_token },
            body: JSON.stringify({ expected_plan_hash: snap.delivery.plan_hash }),
          });
          const box = $("commentResultBox");
          box.classList.remove("hidden");
          box.textContent = JSON.stringify(resp.data, null, 2);
          if (resp.ok && resp.data.snapshot) {
            state.snapshot = resp.data.snapshot;
            renderAll();
          }
        };
        acts.appendChild(applyBtn);
      }
      if (c.status === "APPLIED" && !c.stale_for_current_plan && c.undo_patch && g.can_mutate && !state.staticMode) {
        const revBtn = el("button", { className: "btn btn-danger", type: "button" }, "安全撤回此返工");
        revBtn.onclick = async () => {
          const resp = await apiJson(`/api/jobs/${encodeURIComponent(state.currentJobId)}/comments/${encodeURIComponent(c.comment_id)}/revert`, {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Studio-Token": state.health.csrf_token },
            body: JSON.stringify({ expected_plan_hash: snap.delivery.plan_hash }),
          });
          const box = $("commentResultBox");
          box.classList.remove("hidden");
          box.textContent = JSON.stringify(resp.data, null, 2);
          if (resp.ok && resp.data.snapshot) {
            state.snapshot = resp.data.snapshot;
            renderAll();
          }
        };
        acts.appendChild(revBtn);
      }
      card.appendChild(acts);
      listEl.appendChild(card);
    }
  }

  function renderAgentHandoffStrip() {
    const snap = state.snapshot;
    const strip = $("agentHandoffStrip");
    if (!snap || !strip) return;
    const board = snap.agent_handoff_board;
    const cap = snap.review_capabilities;
    if ($("workflowProgressBadge") && board) {
      $("workflowProgressBadge").textContent = `流程进度 ${board.overall_progress_pct || 0}% (${board.done_stages || 0}/${board.total_stages || 0})`;
    }
    if ($("workflowProgressFill") && board) {
      $("workflowProgressFill").style.width = `${Math.max(0, Math.min(100, Number(board.overall_progress_pct || 0)))}%`;
    }
    if ($("reviewCapabilityBadge") && cap) {
      const declared = cap.active_review_mode === "gpt_6_3_astra_native_av";
      $("reviewCapabilityBadge").textContent = declared
        ? "仅声明可选模型 · 未连接服务，未执行原生音视频审片 · 仍须人工终审"
        : "本地转录与信号检查 · 未执行原生模型看听 · 须人工终审";
    }
    clearEl(strip);
    const roles = (board && board.roles) || [];
    for (const r of roles) {
      const st = String(r.status || "PENDING");
      const tone = /^(PASS|READY|DONE|FINALIZED|APPROVED)$/i.test(st)
        ? "tone-ok"
        : (/FAIL|BLOCKED|ERROR/i.test(st) ? "tone-err" : "tone-warn");
      const card = el("div", { className: `handoff-card ${tone}` });
      const head = el("div", { className: "handoff-card-head" });
      head.appendChild(el("span", { className: "handoff-role-name" }, r.role));
      head.appendChild(el("span", { className: "mono-badge" }, st));
      card.appendChild(head);
      card.appendChild(el("div", { className: "handoff-card-sub" }, r.title || ""));
      card.appendChild(el("div", { className: "handoff-card-detail" }, r.detail || ""));
      if (r.artifact_hash) {
        card.appendChild(el("div", { className: "agent-role-wait" }, `hash: ${r.artifact_hash}`));
      } else if (r.claim_boundary) {
        card.appendChild(el("div", { className: "agent-role-wait" }, r.claim_boundary));
      }
      strip.appendChild(card);
    }
    const reworkBox = $("reworkCompareSummary");
    if (reworkBox && board && board.rework_comparison) {
      const rc = board.rework_comparison;
      if (rc.has_resolution_diff) {
        reworkBox.textContent =
          `返工对照：共 ${rc.revision_count} 次计划修订 · 自动审片已解决 ${rc.resolved_count} 项 / 仍待处理 ${rc.remaining_count} 项 / 未复核 ${rc.unverified_count || 0} 项 / 新增 ${rc.new_count} 项 · 审片意见已执行 ${board.applied_comment_count} 条 / 待处理 ${board.open_comment_count} 条`;
      } else {
        reworkBox.textContent =
          `返工对照：当前计划修订 ${rc.revision_count} 次 · 保留段 ${board.keep_count} / 字幕 ${board.subtitle_count} · 审片意见待处理 ${board.open_comment_count} 条（局部返工并重跑 QA 后将自动显示已解决对照）`;
      }
    }
  }

  function renderAll() {
    renderTopbar();
    renderAgentHandoffStrip();
    renderPipeline();
    renderMonitor();
    renderTimeline();
    renderGatesPane();
    renderCommentsPane();
    renderTopologyPane();
    renderDiffPane();
    renderDoctorPane();
    renderSubtitlesPane();
    renderPatchAndApprovalPanes();
    renderInspector(state.selectedItem);
  }

  function buildPatchPayload() {
    const op = $("patchOp").value;
    const tid = $("patchTargetId").value.trim();
    const val = $("patchValue").value.trim();
    const expected = state.snapshot && state.snapshot.delivery ? state.snapshot.delivery.plan_hash : null;
    if (op === "replace_subtitle") return { op, subtitle_id: tid, text: val, expected_plan_hash: expected };
    if (op === "update_cut_boundary") return { op, segment_id: tid, new_end: val, expected_plan_hash: expected };
    const payload = { op, segment_id: tid, source: val, expected_plan_hash: expected };
    const reason = $("patchReason").value.trim();
    if (reason) {
      payload.reason = reason;
      payload.semantic_relation = "editorial_cutaway";
    }
    return payload;
  }

  async function loadJob(jobId) {
    stopPlayback();
    state.currentJobId = jobId;
    state.selectedItem = null;
    state.frameIndex = 0;
    state.playheadSec = 0;
    const resp = await apiJson(`/api/jobs/${encodeURIComponent(jobId)}/snapshot`);
    if (!resp.ok) {
      $("patchResultBox").textContent = JSON.stringify(resp.data, null, 2);
      return;
    }
    state.snapshot = resp.data;
    renderAll();
  }

  function switchTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `pane-${tabName}`));
  }

  function buildCommentPatch() {
    const op = $("commentOp").value;
    const tid = $("commentTargetId").value.trim();
    const val = $("commentValue").value.trim();
    if (!tid || !val) return null;
    if (op === "replace_subtitle") return { op, subtitle_id: tid, text: val };
    if (op === "update_cut_boundary") return { op, segment_id: tid, new_end: val };
    return { op, segment_id: tid, source: val };
  }

  function bindEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.onclick = () => switchTab(btn.dataset.tab);
    });

    document.querySelectorAll(".fpill").forEach((btn) => {
      btn.onclick = () => {
        document.querySelectorAll(".fpill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.filterMode = btn.dataset.filter || "all";
        renderTimeline();
      };
    });

    $("btnFirstFrame").onclick = () => { stopPlayback(); setPlayheadFrame(0, { syncVideo: true }); };
    $("btnLastFrame").onclick = () => {
      stopPlayback();
      const { lastFrame } = getClock(state.snapshot && state.snapshot.timeline);
      setPlayheadFrame(lastFrame, { syncVideo: true });
    };
    $("btnPrevFrame").onclick = () => stepFrames(-1);
    $("btnNextFrame").onclick = () => stepFrames(1);
    $("btnPrevCut").onclick = () => jumpCut(-1);
    $("btnNextCut").onclick = () => jumpCut(1);
    $("btnPlayToggle").onclick = togglePlayback;
    $("btnToggleSafe").onclick = () => {
      state.safeGuidesVisible = !state.safeGuidesVisible;
      renderMonitor();
    };
    $("btnToggleMonitorView").onclick = () => {
      state.showStructuralOverlay = !state.showStructuralOverlay;
      renderMonitor();
    };
    $("btnMuteToggle").onclick = () => {
      const video = $("candidateVideo");
      video.muted = !video.muted;
      $("btnMuteToggle").textContent = video.muted ? "🔇 已静音" : "🔊 原声";
    };
    $("btnQuickComment").onclick = () => {
      if (!state.snapshot) return;
      const tl = state.snapshot.timeline;
      const f = state.frameIndex;
      const { totalFrames } = getClock(tl);
      const activeSub = (tl.subtitles || []).find((s) => s.track === "entities:SUBTITLE" && frameInHalfOpen(f, s, tl, "start", "end"));
      const activeKeep = (tl.keeps || []).find((k) => frameInHalfOpen(f, k, tl, "program_in", "program_out"));
      const activeBroll = (tl.brolls || []).find((b) => frameInHalfOpen(f, b, tl, "start", "end"));
      $("commentFrameIn").value = String(f);
      $("commentFrameOut").value = String(Math.min(totalFrames || f + 1, f + Math.max(1, Math.round(getClock(tl).fps))));
      if (activeSub) {
        $("commentOp").value = "replace_subtitle";
        $("commentTargetId").value = activeSub.id;
        $("commentValue").value = activeSub.text;
      } else if (activeBroll) {
        $("commentOp").value = "replace_broll";
        $("commentTargetId").value = activeBroll.id;
        $("commentValue").value = activeBroll.source;
      } else if (activeKeep) {
        $("commentOp").value = "update_cut_boundary";
        $("commentTargetId").value = activeKeep.id;
        $("commentValue").value = String(activeKeep.source_out_raw ?? activeKeep.source_out);
      }
      switchTab("comments");
      $("commentNote").focus();
    };

    $("commentPreviewBtn").onclick = async () => {
      if (state.staticMode || !state.currentJobId) return;
      const p = buildCommentPatch();
      const box = $("commentResultBox");
      box.classList.remove("hidden");
      if (!p) {
        box.textContent = "请先填写目标 ID 与建议修改值后再执行影响预检。";
        return;
      }
      p.expected_plan_hash = state.snapshot.delivery.plan_hash;
      const resp = await apiJson(`/api/jobs/${encodeURIComponent(state.currentJobId)}/patch-dry-run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ patch: p }),
      });
      box.textContent = JSON.stringify(resp.data, null, 2);
    };

    $("commentSubmitBtn").onclick = async () => {
      if (state.staticMode || !state.currentJobId || !state.health || !state.health.csrf_token) return;
      const tl = state.snapshot.timeline;
      const fIn = Number($("commentFrameIn").value) || 0;
      const fOut = Math.max(fIn + 1, Number($("commentFrameOut").value) || (fIn + 1));
      const payload = {
        expected_plan_hash: state.snapshot.delivery.plan_hash,
        frame_in: fIn,
        frame_out: fOut,
        time_in: Number(frameToSec(fIn, tl).toFixed(6)),
        time_out: Number(frameToSec(fOut, tl).toFixed(6)),
        target_kind: $("commentOp").value,
        target_id: $("commentTargetId").value.trim(),
        note: $("commentNote").value.trim(),
        proposed_patch: buildCommentPatch(),
      };
      const resp = await apiJson(`/api/jobs/${encodeURIComponent(state.currentJobId)}/comments`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Studio-Token": state.health.csrf_token },
        body: JSON.stringify(payload),
      });
      const box = $("commentResultBox");
      box.classList.remove("hidden");
      box.textContent = JSON.stringify(resp.data, null, 2);
      if (resp.ok && resp.data.snapshot) {
        state.snapshot = resp.data.snapshot;
        $("commentNote").value = "";
        renderAll();
      }
    };

    const toggleModal = (force) => {
      const m = $("shortcutsModal");
      if (force === undefined) m.classList.toggle("hidden");
      else m.classList.toggle("hidden", !force);
    };
    $("shortcutsBtn").onclick = () => toggleModal();
    $("closeShortcutsBtn").onclick = () => toggleModal(false);
    $("shortcutsModal").onclick = (e) => { if (e.target === $("shortcutsModal")) toggleModal(false); };

    $("zoomSlider").oninput = (e) => {
      state.zoom = Number(e.target.value) || 1.5;
      $("zoomLabel").textContent = `${state.zoom.toFixed(1)}x`;
      renderTimeline();
    };

    $("refreshBtn").onclick = () => { if (!state.staticMode && state.currentJobId) loadJob(state.currentJobId); };

    $("reflowBtn").onclick = async () => {
      const text = $("reflowInput").value;
      const box = $("reflowOutput");
      box.classList.remove("hidden");
      if (state.staticMode) {
        box.textContent = JSON.stringify(clientReflow(text, 18.0), null, 2);
        return;
      }
      const resp = await apiJson(`/api/jobs/${encodeURIComponent(state.currentJobId)}/subtitle-reflow`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, max_units_per_line: 18.0, max_lines: 2 }),
      });
      box.textContent = JSON.stringify(resp.data, null, 2);
    };

    $("dryRunBtn").onclick = async () => {
      if (state.staticMode || !state.currentJobId) return;
      const resp = await apiJson(`/api/jobs/${encodeURIComponent(state.currentJobId)}/patch-dry-run`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ patch: buildPatchPayload() }),
      });
      $("patchResultBox").textContent = JSON.stringify(resp.data, null, 2);
    };

    $("applyPatchBtn").onclick = async () => {
      if (state.staticMode || !state.currentJobId || !state.health || !state.health.csrf_token) return;
      const resp = await apiJson(`/api/jobs/${encodeURIComponent(state.currentJobId)}/patch-apply`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Studio-Token": state.health.csrf_token },
        body: JSON.stringify({ patch: buildPatchPayload() }),
      });
      $("patchResultBox").textContent = JSON.stringify(resp.data, null, 2);
      if (resp.ok && resp.data.snapshot) {
        state.snapshot = resp.data.snapshot;
        renderAll();
      }
    };

    $("copyPhraseBtn").onclick = async () => {
      const txt = $("exactPhraseText").textContent;
      if (navigator.clipboard && txt) await navigator.clipboard.writeText(txt).catch(() => {});
    };

    $("verifyApprovalBtn").onclick = async () => {
      const snap = state.snapshot;
      if (!snap || snap.delivery?.isolated_test) return;
      const typed = $("approvalInput").value.trim();
      const phrases = (snap.delivery && snap.delivery.exact_approval_phrases) || [];
      if (state.staticMode) {
        const matched = phrases.includes(typed);
        $("approvalResultBox").textContent = JSON.stringify({
          eligible: matched && snap.state === "WAITING_HUMAN_REVIEW" && !(snap.doctor.dirty_scopes || []).length,
          exact_phrase_matched: matched,
          expected_phrases: phrases,
          read_only: true,
          note: "离线审片包本地口令核对；实际批准须在原对话发送上述原话。",
        }, null, 2);
        return;
      }
      const approval = {
        review_sha256: snap.delivery.review ? snap.delivery.review.sha256 : null,
        plan_hash: snap.delivery.plan_hash,
        origin: "human_user",
        decision: "approve",
        watched_full: true,
        statement: typed,
      };
      const resp = await apiJson(`/api/jobs/${encodeURIComponent(state.currentJobId)}/verify-approval`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ approval, user_text: typed }),
      });
      $("approvalResultBox").textContent = JSON.stringify(resp.data, null, 2);
    };

    // 非编键盘快捷键（输入控件聚焦时自动静默）
    window.addEventListener("keydown", (e) => {
      const tag = (e.target && e.target.tagName) ? e.target.tagName.toUpperCase() : "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.key === " ") { e.preventDefault(); togglePlayback(); }
      else if (e.key === "ArrowLeft" || e.key === ",") { e.preventDefault(); stepFrames(-1); }
      else if (e.key === "ArrowRight" || e.key === ".") { e.preventDefault(); stepFrames(1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); jumpCut(-1); }
      else if (e.key === "ArrowDown") { e.preventDefault(); jumpCut(1); }
      else if (e.key === "Home") { e.preventDefault(); stopPlayback(); setPlayheadFrame(0, { syncVideo: true }); }
      else if (e.key === "End") { e.preventDefault(); stopPlayback(); setPlayheadFrame(getClock(state.snapshot && state.snapshot.timeline).lastFrame, { syncVideo: true }); }
      else if (e.key === "+" || e.key === "=") {
        state.zoom = Math.min(10, state.zoom + 0.5);
        $("zoomSlider").value = String(state.zoom);
        $("zoomLabel").textContent = `${state.zoom.toFixed(1)}x`;
        renderTimeline();
      } else if (e.key === "-") {
        state.zoom = Math.max(1, state.zoom - 0.5);
        $("zoomSlider").value = String(state.zoom);
        $("zoomLabel").textContent = `${state.zoom.toFixed(1)}x`;
        renderTimeline();
      } else if (e.key === "s" || e.key === "S") {
        state.safeGuidesVisible = !state.safeGuidesVisible;
        renderMonitor();
      } else if (e.key === "?") {
        toggleModal();
      } else if (e.key === "Escape") {
        toggleModal(false);
      }
    });
  }

  async function init() {
    bindEvents();
    if (state.staticMode) {
      state.snapshot = window.__STUDIO_STATIC_SNAPSHOT__;
      const sel = $("jobSelect");
      clearEl(sel);
      sel.appendChild(el("option", { value: state.snapshot.job_id }, state.snapshot.job_id));
      sel.disabled = true;
      renderAll();
      return;
    }

    const healthResp = await apiJson("/api/health");
    state.health = healthResp.data;
    const jobsResp = await apiJson("/api/jobs");
    state.jobs = (jobsResp.data && jobsResp.data.jobs) || [];
    const sel = $("jobSelect");
    clearEl(sel);
    for (const item of state.jobs) {
      sel.appendChild(el("option", { value: item.job_id }, `${item.job_id} (${item.state || "?"})`));
    }
    sel.onchange = () => loadJob(sel.value);
    if (state.jobs.length) {
      await loadJob(state.jobs[0].job_id);
    }
  }

  window.addEventListener("DOMContentLoaded", init);
})();
