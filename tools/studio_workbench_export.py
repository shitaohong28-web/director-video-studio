"""Studio Workbench 数据快照聚合器、补丁 Dry-Run 沙盘与单文件离线审片包导出器（N72/N74）。

安全边界：
- 严格离线：不调用 FFmpeg/FFprobe/Whisper/外网/付费服务；
- 快照构建与 Dry-Run 严格零写入（绝不修改磁盘 Plan/State/Manifest）；
- 导出的单文件 HTML 零外部 CDN/字体请求，内联 JSON 严格防 </script> 注入。
"""
from __future__ import annotations

import copy
from contextlib import ExitStack
import hashlib
from fractions import Fraction
from functools import wraps
import json
from pathlib import Path
import sys
import time
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
CODE_ROOT = TOOLS_DIR.parent
for extra in (TOOLS_DIR, CODE_ROOT / "modules/video-director-agent", CODE_ROOT / "modules/video-reviewer-agent"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import director as vd
from revision_transaction import require_local
from revision_write_fence import has_revision_writer, managed_marker
import subtitle_guard
import video_workflow as p0

UI_DIR = TOOLS_DIR / "studio-ui"

STAGE_PIPELINE_ORDER = [
    ("intake", "需求接入", "Director"),
    ("research", "资料研究", "Research"),
    ("source", "素材核验", "Source"),
    ("creative_plan", "叙事契约", "Cinematic"),
    ("plan", "主剪辑计划", "Planner"),
    ("audio_preview", "音轨预览", "Audio"),
    ("cuts", "剪口审计", "CutAudit"),
    ("render", "分块渲染", "ChunkCache"),
    ("qa", "技术与增量 QA", "QA"),
    ("independent_review", "独立审查", "Reviewer"),
    ("human_approval", "人工观看批准", "Human"),
    ("finalization", "母版冻结", "Freeze"),
]


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(p0.parse_rational(value))
    except Exception:
        return default


def _resolve_fps_rational(plan: dict[str, Any] | None) -> Fraction:
    if not isinstance(plan, dict):
        return Fraction(24, 1)
    chunk_cfg = plan.get("chunk_cache") or {}
    rs = chunk_cfg.get("render_settings") or {}
    tc_fps = (chunk_cfg.get("timing_contract") or {}).get("fps") or {}
    if isinstance(tc_fps, dict) and tc_fps.get("num") and tc_fps.get("den"):
        val = Fraction(int(tc_fps["num"]), int(tc_fps["den"]))
        if val > 0:
            return val
    raw = rs.get("fps_rational") or rs.get("fps") or 24
    try:
        val = p0.parse_rational(raw)
        if val > 0:
            return val
    except Exception:
        pass
    return Fraction(24, 1)


def _time_to_frame(t: Fraction, fps_rat: Fraction) -> int:
    """严格与 chunk_cache.frame_boundary 一致的 nearest_half_up 整数帧量化（N84）。"""
    scaled = max(Fraction(0), t) * fps_rat
    # floor(scaled + 1/2) == nearest_half_up for non-negative rationals
    shifted = scaled + Fraction(1, 2)
    return int(shifted.numerator // shifted.denominator)


def _interval_frames(start: Fraction, end: Fraction, fps_rat: Fraction) -> tuple[int, int]:
    sf = _time_to_frame(start, fps_rat)
    ef = _time_to_frame(end, fps_rat)
    if end > start and ef <= sf:
        ef = sf + 1
    return sf, max(sf, ef)


def _build_timeline_model(job: Path, plan: dict[str, Any] | None, subtitle_audit: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(plan, dict):
        return {
            "duration_sec": 0.0,
            "last_frame_sec": 0.0,
            "fps": 24.0,
            "fps_num": 24,
            "fps_den": 1,
            "total_frames": 0,
            "last_frame_index": 0,
            "keeps": [],
            "deletes": [],
            "brolls": [],
            "narrations": [],
            "subtitles": [],
            "cut_points": [],
            "cut_frames": [],
            "transitions": [],
            "retime_mappings": [],
        }

    fps_rat = _resolve_fps_rational(plan)
    fps = float(fps_rat)
    source_media = str(plan.get("source") or "")

    keeps = []
    cut_points = []
    cut_frames = []
    cursor = Fraction(0)
    max_frame = 0
    for idx, seg in enumerate(p0.active_keep_segments(plan)):
        spec = seg.get("spec") or {}
        s_in = p0.parse_rational(spec.get("in_sec", 0))
        s_out = p0.parse_rational(spec.get("out_sec", s_in))
        dur = max(Fraction(0), s_out - s_in)
        p_in = p0.parse_rational(seg.get("program_in_sec", cursor))
        p_out = p_in + dur
        start_frame, end_frame = _interval_frames(p_in, p_out, fps_rat)
        max_frame = max(max_frame, end_frame)
        if idx > 0:
            cut_frames.append(start_frame)
            cut_points.append(round(float(Fraction(start_frame) / fps_rat), 6))
        protects = []
        for pair in seg.get("protect") or []:
            if isinstance(pair, list) and len(pair) == 2:
                ps = p0.parse_rational(pair[0])
                pe = p0.parse_rational(pair[1])
                pr_in = p_in + (ps - s_in)
                pr_out = p_in + (pe - s_in)
                pr_sf, pr_ef = _interval_frames(pr_in, pr_out, fps_rat)
                protects.append({
                    "source_in": round(float(ps), 6),
                    "source_out": round(float(pe), 6),
                    "program_in": round(float(pr_in), 6),
                    "program_out": round(float(pr_out), 6),
                    "start_frame": pr_sf,
                    "end_frame": pr_ef,
                })
        keeps.append({
            "id": seg.get("id"),
            "order": seg.get("order", idx + 1),
            "program_in": round(float(p_in), 6),
            "program_out": round(float(p_out), 6),
            "start_frame": start_frame,
            "end_frame": end_frame,
            "duration": round(float(dur), 6),
            "source_media": source_media,
            "source_in": round(float(s_in), 6),
            "source_out": round(float(s_out), 6),
            "source_in_raw": spec.get("in_sec"),
            "source_out_raw": spec.get("out_sec"),
            "protects": protects,
            "purpose": seg.get("purpose") or "",
            "semantic_basis": seg.get("semantic_basis") or "",
            "original_quote": seg.get("original_quote") or "",
        })
        cursor = max(cursor, p_out)

    deletes = []
    for seg in plan.get("segments", []):
        if p0.decision_for_segment(seg) == "DELETE":
            spec = seg.get("spec") or {}
            deletes.append({
                "id": seg.get("id"),
                "source_in": _safe_float(spec.get("in_sec", 0)),
                "source_out": _safe_float(spec.get("out_sec", 0)),
                "reason": seg.get("reason") or seg.get("editorial_reason") or "",
            })

    brolls = []
    transitions = []
    narrations = []
    subtitles = []
    job_root = Path(job).resolve()
    sub_issues_by_id: dict[str, list[dict[str, Any]]] = {}
    if isinstance(subtitle_audit, dict):
        for severity, rows in (("ERROR", subtitle_audit.get("errors") or []), ("WARN", subtitle_audit.get("warnings") or [])):
            for row in rows:
                sid = str(row.get("id", ""))
                for part in sid.split("<->"):
                    sub_issues_by_id.setdefault(part, []).append({**row, "severity": severity})

    for ent in plan.get("entities", []):
        if not isinstance(ent, dict):
            continue
        etype = ent.get("type")
        if etype == "BROLL":
            placed = p0.item_placement(ent)
            if placed:
                s_rat, e_rat = placed[0], placed[1]
            else:
                s_rat, e_rat = Fraction(0), Fraction(0)
            sf, ef = _interval_frames(s_rat, e_rat, fps_rat)
            max_frame = max(max_frame, ef)
            eff = ent.get("effect") or ""
            unique_source_pts = None
            sampling_ref = ent.get("prepared_sampling")
            if isinstance(sampling_ref, dict) and sampling_ref.get("path"):
                try:
                    sp_path = Path(str(sampling_ref["path"]))
                    sp_abs = (sp_path if sp_path.is_absolute() else (job_root / sp_path)).resolve()
                    sp_abs.relative_to(job_root)
                    if sp_abs.is_file():
                        sdoc = vd.read(sp_abs)
                        if isinstance(sdoc, dict):
                            if not eff and sdoc.get("effect"):
                                eff = str(sdoc["effect"])
                            parents = sdoc.get("parents") or []
                            if parents and isinstance(parents[0], dict) and isinstance(parents[0].get("selected_pts"), list):
                                unique_source_pts = len(set(parents[0]["selected_pts"]))
                except Exception:
                    pass
            pjoin = ent.get("primary_join") if isinstance(ent.get("primary_join"), dict) else None
            if pjoin:
                transitions.append({
                    "id": pjoin.get("id") or ent.get("id"),
                    "effect": eff or "dissolve",
                    "left_id": pjoin.get("left_id"),
                    "right_id": pjoin.get("right_id"),
                    "cut_frame": pjoin.get("cut_frame"),
                    "program_frames": pjoin.get("program_frames"),
                    "frames": pjoin.get("frames"),
                    "source_frames": pjoin.get("source_frames"),
                    "audio": pjoin.get("audio") or "hard_cut",
                    "version": pjoin.get("version"),
                })
            brolls.append({
                "id": ent.get("id"),
                "start": round(float(s_rat), 6),
                "end": round(float(e_rat), 6),
                "start_frame": sf,
                "end_frame": ef,
                "source": ent.get("source") or "",
                "effect": eff or "normal",
                "unique_source_pts": unique_source_pts,
                "primary_join": pjoin,
                "semantic_review_status": ent.get("semantic_review_status") or "UNREVIEWED",
                "reason": ent.get("reason") or "",
                "semantic_relation": ent.get("semantic_relation") or "",
                "source_basis": ent.get("source_basis") or "",
                "timing_basis": ent.get("timing_basis") or "",
                "has_prepared_sampling": bool(ent.get("prepared_sampling")),
            })
        elif etype == "NARRATION":
            placed = p0.item_placement(ent)
            s_rat, e_rat = (placed[0], placed[1]) if placed else (Fraction(0), Fraction(0))
            sf, ef = _interval_frames(s_rat, e_rat, fps_rat)
            max_frame = max(max_frame, ef)
            conflict_with = []
            for k in keeps:
                for pr in k["protects"]:
                    if sf < pr["end_frame"] and ef > pr["start_frame"]:
                        conflict_with.append(k["id"])
            narrations.append({
                "id": ent.get("id"),
                "start": round(float(s_rat), 6),
                "end": round(float(e_rat), 6),
                "start_frame": sf,
                "end_frame": ef,
                "produced_path": ent.get("produced_path") or "",
                "text": ent.get("text") or "",
                "allow_dialogue_overlap": bool(ent.get("allow_dialogue_overlap") or ent.get("mix_mode") == "ducking_approved"),
                "conflict_with": sorted(set(conflict_with)),
            })
        elif etype == "SUBTITLE" and ("start" in ent or "end" in ent):
            sid = str(ent.get("id", ""))
            s_rat = p0.parse_rational(ent.get("start", 0))
            e_rat = p0.parse_rational(ent.get("end", 0))
            sf, ef = _interval_frames(s_rat, e_rat, fps_rat)
            max_frame = max(max_frame, ef)
            s_val, e_val = float(s_rat), float(e_rat)
            txt = str(ent.get("text", ""))
            dur = max(0.001, e_val - s_val)
            subtitles.append({
                "id": sid,
                "track": "entities:SUBTITLE",
                "start": round(s_val, 6),
                "end": round(e_val, 6),
                "start_frame": sf,
                "end_frame": ef,
                "text": txt,
                "cps": round(subtitle_guard.effective_char_count(txt) / dur, 2),
                "max_line_units": max((subtitle_guard.display_units(ln) for ln in txt.splitlines()), default=0.0),
                "issues": sub_issues_by_id.get(sid, []),
            })

    # 也读取 tracks.narration.segments（兼容两种旁白轨道写法）
    nar_track = (plan.get("tracks") or {}).get("narration")
    seen_nar_ids = {n["id"] for n in narrations}
    if isinstance(nar_track, dict) and isinstance(nar_track.get("segments"), list):
        for idx, nseg in enumerate(nar_track["segments"], 1):
            if not isinstance(nseg, dict):
                continue
            nid = str(nseg.get("id") or f"NAR_T{idx}")
            if nid in seen_nar_ids:
                continue
            s_rat = p0.parse_rational(nseg.get("start", 0))
            e_rat = p0.parse_rational(nseg.get("end", s_rat))
            sf, ef = _interval_frames(s_rat, e_rat, fps_rat)
            max_frame = max(max_frame, ef)
            conflict_with = []
            for k in keeps:
                for pr in k["protects"]:
                    if sf < pr["end_frame"] and ef > pr["start_frame"]:
                        conflict_with.append(k["id"])
            narrations.append({
                "id": nid,
                "start": round(float(s_rat), 6),
                "end": round(float(e_rat), 6),
                "start_frame": sf,
                "end_frame": ef,
                "produced_path": nseg.get("produced_path") or "",
                "text": nseg.get("text") or "",
                "allow_dialogue_overlap": bool(nseg.get("allow_dialogue_overlap") or nseg.get("mix_mode") == "ducking_approved"),
                "conflict_with": sorted(set(conflict_with)),
            })

    # 也把映射后的 ASS 字幕纳入时间轴视图（只读展示）
    captions = (plan.get("tracks") or {}).get("captions")
    if isinstance(captions, dict) and captions.get("source"):
        try:
            import chunk_cache
            import re

            doc = chunk_cache.subtitle_document(job, plan)
            ass_only = [row for row in doc.get("events", []) if not row.get("entity_id")]
            for idx, row in enumerate(ass_only, 1):
                sid = f"ASS_{idx}"
                fields = row.get("fields")
                raw_txt = str(fields[9]) if isinstance(fields, list) and len(fields) >= 10 else str(row.get("text", ""))
                vis_txt = re.sub(r"\{[^}]*\}", "", raw_txt).replace("\\N", "\n").replace("\\n", "\n")
                s_rat = p0.parse_rational(row.get("_exact_start", row.get("start", 0)))
                e_rat = p0.parse_rational(row.get("_exact_end", row.get("end", 0)))
                sf, ef = _interval_frames(s_rat, e_rat, fps_rat)
                max_frame = max(max_frame, ef)
                s_val, e_val = float(s_rat), float(e_rat)
                dur = max(0.001, e_val - s_val)
                subtitles.append({
                    "id": sid,
                    "track": "tracks:captions",
                    "start": round(s_val, 6),
                    "end": round(e_val, 6),
                    "start_frame": sf,
                    "end_frame": ef,
                    "text": vis_txt,
                    "cps": round(subtitle_guard.effective_char_count(vis_txt) / dur, 2),
                    "max_line_units": max((subtitle_guard.display_units(ln) for ln in vis_txt.splitlines()), default=0.0),
                    "issues": sub_issues_by_id.get(sid, []),
                })
        except Exception:
            pass

    retime_mappings = []
    sm_path = job_root / "source_manifest.json"
    if sm_path.is_file():
        try:
            sm_doc = vd.read(sm_path)
            for row in (sm_doc.get("mapping") or []) if isinstance(sm_doc, dict) else []:
                if not isinstance(row, dict):
                    continue
                tt = row.get("time_transform")
                if not isinstance(tt, dict) and row.get("audio_treatment") != "tempo_adjusted":
                    continue
                retime_mappings.append({
                    "asset_id": row.get("asset_id"),
                    "kind": (tt or {}).get("kind") or "SPEED",
                    "rate": (tt or {}).get("rate"),
                    "audio_mode": (tt or {}).get("audio") or row.get("audio_treatment"),
                    "audio_treatment": row.get("audio_treatment") or "tempo_adjusted",
                    "audio_sample_mapping": "UNKNOWN",
                    "raw_range": [row.get("input_in_sec"), row.get("input_out_sec")],
                    "pool_range": [row.get("source_pool_in_sec"), row.get("source_pool_out_sec")],
                    "program_frames": row.get("program_frames"),
                    "program_samples_48000": row.get("program_samples_48000"),
                })
        except Exception:
            pass

    total_frames = max(0, max_frame)
    last_frame_index = max(0, total_frames - 1) if total_frames > 0 else 0
    total_sec = round(float(Fraction(total_frames) / fps_rat), 6) if total_frames > 0 else round(float(cursor), 6)
    last_frame_sec = round(float(Fraction(last_frame_index) / fps_rat), 6) if total_frames > 0 else 0.0

    return {
        "duration_sec": total_sec,
        "last_frame_sec": last_frame_sec,
        "fps": fps,
        "fps_num": fps_rat.numerator,
        "fps_den": fps_rat.denominator,
        "total_frames": total_frames,
        "last_frame_index": last_frame_index,
        "keeps": keeps,
        "deletes": deletes,
        "brolls": brolls,
        "narrations": narrations,
        "subtitles": sorted(subtitles, key=lambda r: (r["start_frame"], r["end_frame"], r["id"])),
        "cut_points": cut_points,
        "cut_frames": cut_frames,
        "transitions": transitions,
        "retime_mappings": retime_mappings,
    }


def _detect_asr_word_timing_gaps(
    job: Path,
    plan: dict[str, Any] | None,
    timeline: dict[str, Any],
) -> dict[str, Any]:
    """只读检测 KEEP 区间内 Whisper ASR 逐词时间戳缺失或零时长词，严禁补造时间戳。"""
    import re as _re

    empty = {
        "checked": False,
        "asr_dir": None,
        "gap_count": 0,
        "zero_duration_word_count": 0,
        "gaps": [],
        "honesty_note": "仅只读核对已有 ASR 逐词与句级对齐；精度不足仅标注范围，绝不插值伪造时间戳。",
    }
    if not isinstance(plan, dict) or not timeline.get("keeps"):
        return empty
    job_root = Path(job).resolve()
    asr_root = job_root / "cache" / "asr"
    if not asr_root.is_dir():
        return empty

    src_hash = str(plan.get("source_hash") or "")
    asr_dir = (asr_root / src_hash) if (src_hash and (asr_root / src_hash).is_dir()) else None
    if asr_dir is None:
        candidates = sorted(p for p in asr_root.iterdir() if p.is_dir() and (p / "words.json").is_file())
        asr_dir = candidates[0] if candidates else None
    if asr_dir is None or not (asr_dir / "words.json").is_file():
        return empty

    try:
        words_raw = vd.read(asr_dir / "words.json")
        segs_raw = vd.read(asr_dir / "segments.json") if (asr_dir / "segments.json").is_file() else []
    except Exception:
        return empty
    if not isinstance(words_raw, list):
        return empty

    def _norm_tokens(text: str) -> list[str]:
        cleaned = _re.sub(r">>+", " ", str(text or ""))
        return [tok.lower() for tok in _re.findall(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?|[\u4e00-\u9fff]", cleaned)]

    fps_rat = Fraction(int(timeline.get("fps_num") or 24), int(timeline.get("fps_den") or 1))
    keeps = timeline.get("keeps") or []
    zero_words_in_keeps: list[dict[str, Any]] = []
    for w in words_raw:
        if not isinstance(w, dict):
            continue
        ws, we = _safe_float(w.get("start"), 0.0), _safe_float(w.get("end"), 0.0)
        if we <= ws:
            for k in keeps:
                if k["source_in"] <= ws <= k["source_out"]:
                    prog_sec = round(k["program_in"] + (ws - k["source_in"]), 6)
                    zero_words_in_keeps.append({
                        "keep_id": k["id"],
                        "word": str(w.get("word") or ""),
                        "source_sec": ws,
                        "program_sec": prog_sec,
                        "program_frame": _time_to_frame(Fraction(str(prog_sec)), fps_rat),
                    })
                    break

    gaps: list[dict[str, Any]] = []
    if isinstance(segs_raw, list):
        for seg in segs_raw:
            if not isinstance(seg, dict):
                continue
            ss, se = _safe_float(seg.get("start"), 0.0), _safe_float(seg.get("end"), 0.0)
            if se <= ss:
                continue
            matched_keeps = [
                k for k in keeps
                if k["source_out"] > k["source_in"]
                and se > k["source_in"] + 0.05
                and ss < k["source_out"] - 0.05
            ]
            if not matched_keeps:
                continue
            seg_toks = _norm_tokens(seg.get("text") or "")
            if not seg_toks:
                continue
            win_words = [
                w for w in words_raw
                if isinstance(w, dict)
                and _safe_float(w.get("end"), 0.0) > _safe_float(w.get("start"), 0.0)
                and ss - 0.15 <= _safe_float(w.get("start"), -1.0) <= se + 0.15
            ]
            win_toks: list[str] = []
            for w in win_words:
                win_toks.extend(_norm_tokens(w.get("word") or ""))
            # 按序贪心匹配，找出原句中存在但逐词表缺失的词元
            missing: list[str] = []
            pos = 0
            for tok in seg_toks:
                try:
                    found = win_toks.index(tok, pos)
                    pos = found + 1
                except ValueError:
                    missing.append(tok)
            if missing:
                for matched_keep in matched_keeps:
                    clamp_s = max(ss, matched_keep["source_in"])
                    clamp_e = min(se, matched_keep["source_out"])
                    p_s = round(matched_keep["program_in"] + (clamp_s - matched_keep["source_in"]), 6)
                    p_e = round(matched_keep["program_in"] + (clamp_e - matched_keep["source_in"]), 6)
                    gaps.append({
                        "keep_id": matched_keep["id"],
                        "source_range": [round(ss, 3), round(se, 3)],
                        "program_range": [round(p_s, 3), round(p_e, 3)],
                        "program_frame": _time_to_frame(Fraction(str(max(0.0, p_s))), fps_rat),
                        "missing_words": missing,
                        "segment_text": str(seg.get("text") or ""),
                        "detail": f"原句含词 {', '.join(missing)} 在 words.json 缺少非零时长时间戳（不补造时间戳，请人工听音核对）",
                    })

    return {
        "checked": True,
        "asr_dir": str(asr_dir.relative_to(job_root)),
        "gap_count": len(gaps),
        "zero_duration_word_count": len(zero_words_in_keeps),
        "zero_duration_words": zero_words_in_keeps,
        "gaps": gaps,
        "honesty_note": "仅只读核对已有 ASR 逐词与句级对齐；精度不足仅标注范围，绝不插值伪造时间戳。",
    }


def _verified_final(manifest, delivery):
    receipt = manifest.get("freeze")
    return (manifest.get("state") == "FINALIZED" and isinstance(receipt, dict)
            and delivery.get("delivery_status") == "FINALIZED" and delivery.get("freeze") == receipt
            and (delivery.get("certification") or {}).get("certified") is True
            and (delivery.get("certification") or {}).get("status") == "FINALIZED")


def _build_stage_pipeline(manifest: dict[str, Any], delivery: dict[str, Any]) -> list[dict[str, Any]]:
    stages = manifest.get("stages") if isinstance(manifest.get("stages"), dict) else {}
    audit = manifest.get("audit") if isinstance(manifest.get("audit"), list) else []
    cache_hit_stages = {e.get("stage") for e in audit if isinstance(e, dict) and e.get("action") == "cache_hit"}
    pipeline = []
    for key, label, role in STAGE_PIPELINE_ORDER:
        if key == "independent_review":
            ind = delivery["dimensions"]["perception_and_independent_review"]
            st = ind.get("delivery_state") or "NOT_RUN"
            detail = f"原判: {ind.get('reviewer_verdict', 'NOT_RUN')} | 看听: HUMAN_REQUIRED"
        elif delivery.get("isolated_test") and key in {"human_approval", "finalization"}:
            if key == "human_approval":
                label, st, detail = "人工看听", "HUMAN_REQUIRED", "仅记录试剪反馈"
            else:
                label, st, detail = "冻结已禁用", "NOT_APPLICABLE", "隔离试剪不生成 FINAL"
        elif key == "human_approval":
            appr = delivery["dimensions"]["human_approval"]
            st = "DONE" if appr.get("status") == "APPROVED" else "HUMAN_REQUIRED"
            detail = appr.get("status", "PENDING_HUMAN_APPROVAL")
        elif key == "finalization":
            if _verified_final(manifest, delivery):
                st, detail = "DONE", delivery["freeze"].get("transaction_id") or "已核对历史冻结文件"
            elif manifest.get("state") == "FINALIZED" or "FINAL_FREEZE_IN_PROGRESS" in delivery.get("delivery_blockers", []):
                st, detail = "BLOCKED", (delivery.get("certification") or {}).get("error") or "冻结事务尚未完成"
            else:
                st, detail = "PENDING", "未冻结"
        else:
            rec = stages.get(key) or {}
            st = rec.get("status") or "PENDING"
            if st == "DONE" and key in cache_hit_stages:
                detail = f"DONE (cache HIT) · key={str(rec.get('cache_key', ''))[:8]}"
            elif rec.get("error"):
                detail = str((rec.get("error") or {}).get("message", rec.get("error")))[:120]
            elif rec.get("checkpoint"):
                detail = str(rec.get("checkpoint"))
            else:
                detail = "尚未运行" if st == "PENDING" else st
        pipeline.append({
            "key": key,
            "label": label,
            "role": role,
            "status": st,
            "cache_hit": key in cache_hit_stages,
            "detail": detail,
        })
    return pipeline


def _index_history_plans(job: Path, current_plan: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    by_hash: dict[str, dict[str, Any]] = {}
    if isinstance(current_plan, dict):
        by_hash[p0.sha256_json(current_plan)] = current_plan
    hist_dir = job / "history"
    if hist_dir.is_dir():
        for p in sorted(hist_dir.glob("plan-*.json")):
            try:
                doc = vd.read(p)
                if isinstance(doc, dict):
                    by_hash[p0.sha256_json(doc)] = doc
            except Exception:
                continue
    return by_hash


def _diff_two_plans(before_plan: dict[str, Any], after_plan: dict[str, Any], fps: float) -> dict[str, Any]:
    seg_changes = []
    b_segs = {s.get("id"): s for s in before_plan.get("segments", []) if isinstance(s, dict)}
    a_segs = {s.get("id"): s for s in after_plan.get("segments", []) if isinstance(s, dict)}
    for sid in sorted(set(b_segs) | set(a_segs)):
        bs = b_segs.get(sid)
        as_ = a_segs.get(sid)
        if bs == as_:
            continue
        b_spec = (bs or {}).get("spec") or {}
        a_spec = (as_ or {}).get("spec") or {}
        b_dur = _safe_float(b_spec.get("out_sec", 0)) - _safe_float(b_spec.get("in_sec", 0)) if bs else 0.0
        a_dur = _safe_float(a_spec.get("out_sec", 0)) - _safe_float(a_spec.get("in_sec", 0)) if as_ else 0.0
        delta_sec = round(a_dur - b_dur, 6)
        delta_frames = int(round(delta_sec * fps))
        if (b_spec != a_spec) or ((bs or {}).get("program_in_sec") != (as_ or {}).get("program_in_sec")) or ((bs or {}).get("decision") != (as_ or {}).get("decision")):
            seg_changes.append({
                "id": sid,
                "before_range": [b_spec.get("in_sec"), b_spec.get("out_sec")] if bs else None,
                "after_range": [a_spec.get("in_sec"), a_spec.get("out_sec")] if as_ else None,
                "before_program_in": (bs or {}).get("program_in_sec"),
                "after_program_in": (as_ or {}).get("program_in_sec"),
                "delta_sec": delta_sec,
                "delta_frames": delta_frames,
            })

    sub_changes = []
    broll_changes = []
    b_ents = {e.get("id"): e for e in before_plan.get("entities", []) if isinstance(e, dict)}
    a_ents = {e.get("id"): e for e in after_plan.get("entities", []) if isinstance(e, dict)}
    for eid in sorted(set(b_ents) | set(a_ents)):
        be = b_ents.get(eid)
        ae = a_ents.get(eid)
        if be == ae:
            continue
        etype = (ae or be or {}).get("type")
        if etype == "SUBTITLE":
            sub_changes.append({
                "id": eid,
                "before_text": (be or {}).get("text"),
                "after_text": (ae or {}).get("text"),
                "before_range": [(be or {}).get("start"), (be or {}).get("end")] if be else None,
                "after_range": [(ae or {}).get("start"), (ae or {}).get("end")] if ae else None,
            })
        elif etype == "BROLL":
            broll_changes.append({
                "id": eid,
                "before_source": (be or {}).get("source"),
                "after_source": (ae or {}).get("source"),
                "before_effect": (be or {}).get("effect") or "normal",
                "after_effect": (ae or {}).get("effect") or "normal",
                "before_semantic": (be or {}).get("semantic_review_status"),
                "after_semantic": (ae or {}).get("semantic_review_status"),
                "before_range": [(be or {}).get("start"), (be or {}).get("end")] if be else None,
                "after_range": [(ae or {}).get("start"), (ae or {}).get("end")] if ae else None,
            })

    audio_changed = p0.audio_plan_hash(before_plan) != p0.audio_plan_hash(after_plan)
    preview_cleared = ("human_material_preview" in (before_plan.get("readiness") or {})) and ("human_material_preview" not in (after_plan.get("readiness") or {}))
    return {
        "snapshot_matched": True,
        "audio_changed": audio_changed,
        "preview_cleared": preview_cleared,
        "segment_changes": seg_changes,
        "subtitle_changes": sub_changes,
        "broll_changes": broll_changes,
    }


def build_revision_diffs(job: Path, current_plan: dict[str, Any] | None, fps: float = 24.0) -> list[dict[str, Any]]:
    """根据 PATCHES.jsonl、history/plan-*.json 以及正式返工 REVISION_DIFF.json 精确计算各版本变更明细（N78/R12a）。"""
    diffs: list[dict[str, Any]] = []
    # 1. 优先聚合正式多 Agent 返工产出的 REVISION_DIFF.json（严格只读 + 前置 Plan SHA-256 绑定校验）
    rev_diff_path = job / "REVISION_DIFF.json"
    if rev_diff_path.is_file():
        try:
            rev_diff = vd.read(rev_diff_path)
            if not isinstance(rev_diff, dict):
                raise ValueError("REVISION_DIFF.json must be a JSON object")
            marker_path = job / "revision_task.receipt.json"
            marker = vd.read(marker_path) if marker_path.is_file() else {}
            hist_job_str = marker.get("historical_job") if isinstance(marker, dict) else None
            old_plan = None
            before_plan_mismatch = False
            expected_before_sha = rev_diff.get("before_plan_sha256")
            if isinstance(hist_job_str, str) and hist_job_str:
                old_plan_path = Path(hist_job_str) / p0.PLAN_NAME
                if old_plan_path.is_file() and not old_plan_path.is_symlink():
                    actual_before_sha = p0.sha256_file(old_plan_path)
                    if expected_before_sha and actual_before_sha != expected_before_sha:
                        before_plan_mismatch = True
                    else:
                        old_plan = vd.read(old_plan_path)
            detail = (
                _diff_two_plans(old_plan, current_plan, fps)
                if (old_plan is not None and current_plan is not None)
                else {
                    "snapshot_matched": False,
                    "audio_changed": False,
                    "preview_cleared": False,
                    "segment_changes": [],
                    "subtitle_changes": [],
                    "broll_changes": [],
                }
            )
            changes = list(rev_diff.get("changes") or [])
            first_ch = changes[0] if changes else {}
            row_entry: dict[str, Any] = {
                "index": 0,
                "revision": (marker.get("authority") or {}).get("revision", 1) if isinstance(marker, dict) else 1,
                "at": marker.get("at") if isinstance(marker, dict) else None,
                "op": first_ch.get("operation") or "director_revision",
                "target": ", ".join(str(c.get("id") or "-") for c in changes) or "-",
                "source": "director_revision",
                "qa_scopes": ["delta_review", "complete_candidate_qa"],
                "before_hash": expected_before_sha,
                "after_hash": rev_diff.get("after_plan_sha256"),
                "before_media_sha256": rev_diff.get("before_media_sha256"),
                "after_media_sha256": rev_diff.get("after_media_sha256"),
                "changes": changes,
                "patch": first_ch,
                **detail,
            }
            if before_plan_mismatch:
                row_entry["warning"] = "BEFORE_PLAN_SHA256_MISMATCH: 历史计划文件摘要与 REVISION_DIFF 不一致，已拒绝生成误导性前后对照"
            diffs.append(row_entry)
        except Exception as exc:
            diffs.append({
                "index": 0,
                "revision": 0,
                "at": None,
                "op": "corrupt_revision_diff",
                "target": "REVISION_DIFF.json",
                "source": "director_revision_error",
                "qa_scopes": [],
                "before_hash": None,
                "after_hash": None,
                "patch": {"error": f"{type(exc).__name__}: {exc}"},
                "snapshot_matched": False,
                "audio_changed": False,
                "preview_cleared": False,
                "segment_changes": [],
                "subtitle_changes": [],
                "broll_changes": [],
                "warning": f"REVISION_DIFF_UNREADABLE: {type(exc).__name__}: {exc}",
            })

    journal_path = job / p0.PATCH_LOG
    if not journal_path.is_file():
        return diffs
    try:
        rows = [json.loads(ln) for ln in journal_path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
    except Exception:
        return diffs
    plans_by_hash = _index_history_plans(job, current_plan)
    patch_diffs: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, 1):
        patch_obj = row.get("patch") or {}
        b_hash = row.get("before")
        a_hash = row.get("after")
        b_plan = plans_by_hash.get(str(b_hash)) if b_hash else None
        a_plan = plans_by_hash.get(str(a_hash)) if a_hash else None
        detail = (
            _diff_two_plans(b_plan, a_plan, fps)
            if (b_plan is not None and a_plan is not None)
            else {
                "snapshot_matched": False,
                "audio_changed": patch_obj.get("op") in {"update_cut_boundary", "set_audio_gain", "move_narration"},
                "preview_cleared": False,
                "segment_changes": [],
                "subtitle_changes": [],
                "broll_changes": [],
            }
        )
        patch_diffs.append({
            "index": idx,
            "revision": row.get("revision", idx),
            "at": row.get("at"),
            "op": patch_obj.get("op"),
            "target": patch_obj.get("segment_id") or patch_obj.get("subtitle_id") or patch_obj.get("id") or patch_obj.get("track") or "-",
            "source": row.get("source") or "workflow",
            "qa_scopes": list(row.get("qa_scopes") or []),
            "before_hash": b_hash,
            "after_hash": a_hash,
            "patch": patch_obj,
            **detail,
        })
    return diffs + list(reversed(patch_diffs))


def _native_review_matches(job, state, manifest, record, folder):
    """Never promote a UI status to evidence. Revalidate sealed inputs under the Reviewer lock."""
    if not job or not folder or not isinstance(state, dict):
        return False
    try:
        from workflow_orchestrator import reviewer_module
        current = state["rounds"][-1]
        ref = manifest["review"]
        plan = job / p0.PLAN_NAME
        media = (job / ref["path"]).resolve()
        bound_job = Path(current.get("director_job") or state["director_job"]).resolve()
        if (bound_job != job.resolve() or not media.is_relative_to(job.resolve())
                or media != Path(current["media"]).resolve()
                or ref["plan_hash"] != p0.sha256_json(vd.read(plan))
                or record["plan_sha256"] != p0.sha256_file(plan)
                or record["source_manifest_sha256"] != p0.sha256_file(job / "source_manifest.json")
                or not (current["media_sha256"] == ref["sha256"] == record["media_sha256"])
                or not record.get("report_sha256") or current.get("report") != record.get("report")):
            return False
        proof = reviewer_module().independent_review_evidence(Path(folder), with_snapshot=True)
        return (proof.get("status") == "INDEPENDENT_REVIEW_COMPLETE"
                and proof["media_sha256"] == ref["sha256"]
                and proof["report_sha256"] == record["report_sha256"]
                and proof["snapshot"]["round"] == current["round"]
                and proof["snapshot"]["report"]["verdict"] == current["status"] == record["status"]
                and proof["snapshot"]["delivery"]["state"] == record["delivery_state"]
                and proof["phases"] == record["execution_evidence"]["phases"]
                and set(proof["phases"]) == {"independent", "source_check"})
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError):
        return False


def _inspect_reviewer_execution(
    job: Path | None,
    manifest: dict[str, Any],
    delivery: dict[str, Any],
) -> dict[str, Any]:
    """核验独立审查真实执行态、版本对齐与模拟夹具隔离（N89）。"""
    ind = delivery["dimensions"]["perception_and_independent_review"]
    ind_raw = manifest.get("independent_review") if isinstance(manifest.get("independent_review"), dict) else {}
    test_only = bool(manifest.get("test_only"))
    current_rev_sha = (manifest.get("review") or {}).get("sha256") if isinstance(manifest.get("review"), dict) else None
    current_plan_file_sha = (
        p0.sha256_file(job / p0.PLAN_NAME)
        if (job is not None and (job / p0.PLAN_NAME).is_file())
        else None
    )

    wf_state: dict[str, Any] | None = None
    wf_path_str = ind_raw.get("workflow") or (manifest.get("next_action") or {}).get("workflow")
    if isinstance(wf_path_str, str) and wf_path_str:
        wf_json = Path(wf_path_str) / "workflow.json"
        if wf_json.is_file():
            try:
                wf_state = vd.read(wf_json)
            except Exception:
                wf_state = None

    exec_ev = ind_raw.get("execution_evidence") if isinstance(ind_raw.get("execution_evidence"), dict) else {}
    ev_status = str(exec_ev.get("status") or "")
    is_synthetic = bool(
        test_only
        or ev_status == "SYNTHETIC_FIXTURE_ONLY"
        or (isinstance(wf_state, dict) and wf_state.get("synthetic_fixture") is True)
    )
    stale_media = bool(ind_raw.get("media_sha256") and current_rev_sha and ind_raw.get("media_sha256") != current_rev_sha)
    stale_plan = bool(ind_raw.get("plan_sha256") and current_plan_file_sha and ind_raw.get("plan_sha256") != current_plan_file_sha)
    stale_no_current = bool(ind_raw and not current_rev_sha)

    coord = (wf_state.get("coordination") if isinstance(wf_state, dict) else None) or {}
    pending_id = coord.get("pending")
    pending_disp = (coord.get("dispatches") or {}).get(pending_id) if pending_id else None
    rounds_count = len(wf_state.get("rounds") or []) if isinstance(wf_state, dict) else 0
    max_rounds = int(wf_state.get("max_rounds", 2)) if isinstance(wf_state, dict) else 2
    # A committed initial review may be waiting for its successor. Expose
    # the Coordinator's progress, without awarding any independent verdict.
    active = (wf_state.get("rounds") or [{}])[-1] if isinstance(wf_state, dict) else {}
    submitted = set()
    if (isinstance(active,dict) and active.get("media_sha256") == current_rev_sha and current_rev_sha
            and active.get("round") is not None):
        for entry in (coord.get("dispatches") or {}).values():
            if not isinstance(entry,dict) or not isinstance(entry.get("task"),dict):
                continue
            task=entry["task"]
            if (task.get("owner")=="video_reviewer" and task.get("version")==str(active["round"])
                    and entry.get("status")=="DONE" and entry.get("receipt")
                    and (entry.get("completion_intent") or {}).get("phase")=="COMMITTED"):
                submitted.add(task.get("phase"))

    if stale_media or stale_plan or stale_no_current:
        mode = "STALE_REVIEW_FOR_PRIOR_VERSION"
        status = "STALE"
        waiting = "NEW_CANDIDATE_AND_NATIVE_REVIEW"
        basis = "历史独立审查绑定旧版本，已作废，绝不沿用到当前版本"
    elif is_synthetic and (ind_raw or wf_state):
        mode = "SYNTHETIC_FIXTURE_ONLY"
        status = f"FIXTURE:{ind['reviewer_verdict']}"
        waiting = "REAL_NATIVE_REVIEW_REQUIRED_FOR_PRODUCTION"
        basis = "仅合成/模拟夹具状态，不提供生产独立审查证明"
    elif (ind_raw.get("independent_review_completed") is True and ev_status == "INDEPENDENT_REVIEW_COMPLETE"
          and _native_review_matches(job, wf_state, manifest, ind_raw, wf_path_str)):
        mode = "NATIVE_ISOLATED_VERIFIED"
        status = ind_raw.get("status") or ind["reviewer_verdict"]
        waiting = "NONE"
        basis = f"原生新鲜上下文盲审已完成（workflow rounds={rounds_count}/{max_rounds}）"
    elif ind_raw.get("independent_review_completed") is True or ev_status == "INDEPENDENT_REVIEW_COMPLETE":
        mode = "RECORDED_PENDING_NATIVE"
        status = "UNVERIFIED"
        waiting = "NATIVE_INDEPENDENCE_PROOF"
        basis = "原生审查记录不完整、已变更或与当前候选不一致，需重新核验"
    elif isinstance(pending_disp, dict):
        p_status = str(pending_disp.get("status") or "READY")
        p_phase = str((pending_disp.get("task") or {}).get("phase") or "independent")
        mode = f"DISPATCH_{p_status}"
        status = p_status
        waiting = f"NATIVE_REVIEWER_{p_phase.upper()}"
        basis = f"已派发独立审查任务 {pending_id}（phase={p_phase}, round={rounds_count}/{max_rounds}），等待原生回执"
    elif "independent" in submitted:
        mode = "DISPATCH_COMMITTED"
        status = "IN_PROGRESS"
        waiting = "COORDINATOR_REPORT" if "source_check" in submitted else "NATIVE_REVIEWER_SOURCE_CHECK"
        basis = ("两次审查均已提交，等待核对完整报告。" if "source_check" in submitted else
                 "初审已提交，等待来源复核。独立审查尚未完成。")
    elif ind["reviewer_verdict"] != "NOT_RUN":
        mode = "RECORDED_PENDING_NATIVE"
        status = ind["reviewer_verdict"]
        waiting = "NATIVE_INDEPENDENCE_PROOF"
        basis = f"存在记录但未获完整原生独立审查封存证明（status={ev_status or 'UNPROVEN'}）"
    else:
        mode = "NOT_DISPATCHED"
        status = "NOT_RUN"
        waiting = "VIDEO_REVIEWER_DISPATCH"
        basis = "尚未派发独立审查，严禁开发者或 Director 自评代签"

    unsealed_draft = None
    if isinstance(pending_disp, dict) and isinstance(wf_path_str, str) and wf_path_str:
        try:
            from workflow_orchestrator import inspect_pending_review_draft
            unsealed_draft = inspect_pending_review_draft(Path(wf_path_str), wf_state, pending_disp)
        except Exception:
            unsealed_draft = None

    # 识别 coordination.last_error 是否已被后续 technical_dependency_recovered 事件恢复（避免将已恢复历史错误误报为当前阻断）
    last_error = coord.get("last_error") if isinstance(coord.get("last_error"), dict) else None
    coord_events = coord.get("events") if isinstance(coord.get("events"), list) else []
    delivery_obj = coord.get("delivery") if isinstance(coord.get("delivery"), dict) else {}
    delivery_state = str(delivery_obj.get("state") or ind_raw.get("delivery_state") or "")
    stages_map = (
        coord.get("phase_contracts")
        if isinstance(coord.get("phase_contracts"), dict)
        else (coord.get("stages") if isinstance(coord.get("stages"), dict) else {})
    )
    human_stage = stages_map.get("H") if isinstance(stages_map.get("H"), dict) else {}
    human_requirements = list(human_stage.get("human_requirements") or [])

    tech_dep_status = "CLEAN"
    active_error = None
    recovered_error = None
    if last_error:
        matched_recovery = None
        # The coordinator snapshots the entire last_error on recovery. A
        # repeated message or timestamp alone does not identify an incident.
        for ev in reversed(coord_events):
            if not isinstance(ev, dict):
                continue
            if ev.get("event") == "technical_blocked":
                break
            if ev.get("event") != "technical_dependency_recovered":
                continue
            if (delivery_state != "TECHNICAL_BLOCKED" and last_error.get("at")
                    and last_error.get("message") and ev.get("previous_error") == last_error):
                matched_recovery = ev
            break
        if matched_recovery is not None:
            tech_dep_status = "RECOVERED"
            recovered_error = {
                "recovered_at": matched_recovery.get("at"),
                "delivery_state": matched_recovery.get("delivery_state") or delivery_state,
                "previous_error": last_error,
                "note": "历史技术依赖错误已修复并恢复，非当前活跃阻断",
            }
        else:
            tech_dep_status = "ERROR_ACTIVE"
            active_error = last_error

    return {
        "execution_mode": mode,
        "status": status,
        "raw_verdict": ind_raw.get("status") or ind["reviewer_verdict"],
        "delivery_state": delivery_state or None,
        "waiting_for": waiting,
        "evidence_basis": basis,
        "is_synthetic": is_synthetic,
        "unsealed_draft": unsealed_draft,
        "rounds_count": rounds_count,
        "max_rounds": max_rounds,
        "technical_dependency_status": tech_dep_status,
        "active_error": active_error,
        "recovered_historical_error": recovered_error,
        "human_requirements": human_requirements,
    }


def build_agent_topology(
    manifest: dict[str, Any],
    delivery: dict[str, Any],
    doctor: dict[str, Any],
    pipeline: list[dict[str, Any]],
    job: Path | None = None,
    reviewer_execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建多 Agent 协同与隔离边界拓扑数据（N79/N89）。"""
    by_key = {row["key"]: row for row in pipeline}
    ind = delivery["dimensions"]["perception_and_independent_review"]
    appr = delivery["dimensions"]["human_approval"]
    tech = delivery["dimensions"]["technical_qa"]
    sealed_preview = delivery["certification"]["status"] == "SEALED_BYTES_ONLY"
    stages = manifest.get("stages") if isinstance(manifest.get("stages"), dict) else {}
    res_stage = stages.get("research") or {}
    plan_stage = stages.get("plan") or {}
    render_stage = stages.get("render") or {}
    qa_stage = stages.get("qa") or {}
    test_only = bool(manifest.get("test_only"))
    rev_exec = reviewer_execution if isinstance(reviewer_execution, dict) else _inspect_reviewer_execution(job, manifest, delivery)
    unsealed = rev_exec.get("unsealed_draft") if isinstance(rev_exec.get("unsealed_draft"), dict) else None
    rev_basis = rev_exec["evidence_basis"]
    if unsealed and unsealed.get("present"):
        rev_basis += f"｜检测到未封存草稿 ({unsealed.get('state_note')})，绝不视作已完成"
    nodes = [
        {
            "id": "director",
            "title": "Director 总控",
            "subtitle": "需求 · 调度 · 版本锁",
            "role": "ORCHESTRATOR",
            "status": doctor["health"],
            "metric": f"rev {delivery.get('plan_revision') or 0} · {manifest.get('state')}",
            "execution_mode": "TEST_FIXTURE" if test_only else "REAL_ORCHESTRATOR",
            "inputs_summary": f"source_url={manifest.get('source_url') or 'local'}",
            "outputs_summary": f"plan_rev={delivery.get('plan_revision') or 0}, delivery={delivery.get('delivery_status')}",
            "evidence_basis": f"plan_hash={str(delivery.get('plan_hash') or '-')[:12]}",
            "waiting_for": (manifest.get("next_action") or {}).get("kind") or "NONE",
            "x": 102, "y": 145,
            "stage_keys": ["intake", "plan"],
        },
        {
            "id": "research",
            "title": "Research 资料",
            "subtitle": "全文覆盖 · 原话出处",
            "role": "RESEARCHER",
            "status": (by_key.get("research") or {}).get("status", "PENDING"),
            "metric": "文本已读 / 未听音" if delivery["dimensions"]["text_evidence"]["full_transcript_understood"] else "待研究",
            "execution_mode": "TEXT_READ_ONLY" if res_stage.get("status") == "DONE" else "NOT_EXECUTED",
            "inputs_summary": str((res_stage.get("input") or {}).get("source_url") or manifest.get("source_url") or "-"),
            "outputs_summary": f"outputs={len(res_stage.get('outputs') or [])}, audio_heard={delivery['dimensions']['perception_and_independent_review']['full_audio_heard']}",
            "evidence_basis": "仅文本全文覆盖，不代表真实听音" if delivery["dimensions"]["text_evidence"]["full_transcript_understood"] else "尚未执行",
            "waiting_for": "NONE" if res_stage.get("status") == "DONE" else "RESEARCH_STAGE",
            "x": 334, "y": 66,
            "stage_keys": ["research", "source"],
        },
        {
            "id": "editorial",
            "title": "Planner & Subtitle",
            "subtitle": "叙事 · 保护区 · 断行",
            "role": "EDITOR",
            "status": "ERROR" if (doctor.get("subtitle_audit") or {}).get("error_count", 0) > 0 else (by_key.get("plan") or {}).get("status", "PENDING"),
            "metric": f"字幕错 {(doctor.get('subtitle_audit') or {}).get('error_count', 0)} / 警 {(doctor.get('subtitle_audit') or {}).get('warning_count', 0)}",
            "execution_mode": "REAL_COMMITTED" if plan_stage.get("status") == "DONE" else "NOT_EXECUTED",
            "inputs_summary": f"creative_contract={delivery['dimensions']['text_evidence']['creative_contract_bound']}",
            "outputs_summary": f"keeps={len(delivery.get('timeline_cuts') or [])}, brolls={len(delivery.get('broll_entities') or [])}",
            "evidence_basis": f"subtitle_errors={(doctor.get('subtitle_audit') or {}).get('error_count', 0)}, warnings={(doctor.get('subtitle_audit') or {}).get('warning_count', 0)}",
            "waiting_for": "FIX_SUBTITLE_ERRORS" if (doctor.get("subtitle_audit") or {}).get("error_count", 0) > 0 else "NONE",
            "x": 334, "y": 218,
            "stage_keys": ["creative_plan", "plan"],
        },
        {
            "id": "media_engine",
            "title": "Audio & ChunkCache",
            "subtitle": "48kHz · 分块 · 技术 QA",
            "role": "MEDIA_ENGINE",
            "status": tech["status"],
            "metric": f"dirty={len(tech['dirty_scopes'])} · blockers={len(tech['blockers'])}",
            "execution_mode": ("SEALED_BYTES_ONLY" if sealed_preview else
                               "ISOLATED_RENDER_VERIFIED" if delivery["certification"]["certified"] else
                               "QA_PENDING" if (render_stage or qa_stage or tech["dirty_scopes"]) else "NOT_EXECUTED"),
            "inputs_summary": f"dirty_scopes={tech['dirty_scopes']}",
            "outputs_summary": f"cert={delivery['certification']['status']}, review={bool(delivery.get('review'))}",
            "evidence_basis": f"blockers={tech['blockers'][:3]}",
            "waiting_for": ("LIVE_DEPENDENCY_CHECK" if sealed_preview else
                            "DELTA_QA_OR_RENDER" if (tech["dirty_scopes"] or not delivery["certification"]["certified"]) else "NONE"),
            "x": 588, "y": 145,
            "stage_keys": ["audio_preview", "cuts", "render", "qa"],
        },
        {
            "id": "reviewer",
            "title": "Independent Reviewer",
            "subtitle": "原生盲审 · 零上下文",
            "role": "ISOLATED_REVIEWER",
            "status": rev_exec["status"],
            "metric": f"{rev_exec['execution_mode']} · {ind['reviewer_verdict']}",
            "execution_mode": rev_exec["execution_mode"],
            "inputs_summary": "仅接收盲审隔离包（零导演预设/零对话历史）",
            "outputs_summary": f"delivery_state={ind['delivery_state']}, raw_verdict={ind['reviewer_verdict']}, rounds={rev_exec['rounds_count']}/{rev_exec['max_rounds']}",
            "evidence_basis": rev_basis,
            "waiting_for": rev_exec["waiting_for"],
            "is_synthetic": rev_exec["is_synthetic"],
            "unsealed_draft": unsealed,
            "isolated": True,
            "x": 842, "y": 145,
            "stage_keys": ["independent_review"],
        },
        {
            "id": "human",
            "title": "Human Approver",
            "subtitle": "看听验收 · 口令终审",
            "role": "HUMAN_GATE",
            "status": appr["status"],
            "metric": "已批准" if appr["status"] == "APPROVED" else "HUMAN_REQUIRED",
            "execution_mode": "HUMAN_APPROVED" if appr["status"] == "APPROVED" else "WAITING_HUMAN",
            "inputs_summary": f"token={delivery.get('candidate_token') or '尚未生成认证候选'}",
            "outputs_summary": f"approval={appr['status']}, freeze={bool(delivery.get('freeze'))}",
            "evidence_basis": "continuous_audiovisual_viewing=HUMAN_REQUIRED（严禁界面或模型代批）",
            "waiting_for": ("NONE" if appr["status"] == "APPROVED" or _verified_final(manifest, delivery) else
                            "HUMAN_FULL_WATCH_AND_EXACT_PHRASE" if delivery.get("exact_approval_phrases") else
                            "REVIEW_GATE_NOT_READY"),
            "human_lock": True,
            "x": 1084, "y": 145,
            "stage_keys": ["human_approval", "finalization"],
        },
    ]
    edges = [
        {"from": "director", "to": "research", "label": "选题/资料", "kind": "normal"},
        {"from": "director", "to": "editorial", "label": "结构化需求", "kind": "normal"},
        {"from": "research", "to": "editorial", "label": "原话/时间轴", "kind": "normal"},
        {"from": "editorial", "to": "media_engine", "label": "MASTER_EDIT_PLAN", "kind": "normal"},
        {"from": "media_engine", "to": "reviewer", "label": "盲审隔离包", "kind": "isolated"},
        {"from": "reviewer", "to": "director", "label": "定向返工 Finding", "kind": "rework"},
        {"from": "reviewer", "to": "human", "label": "待人审交付包", "kind": "human_gate"},
    ]
    if delivery.get("isolated_test"):
        human = next(n for n in nodes if n["id"] == "human")
        human.update(title="人工看听", subtitle="隔离试剪 · 仅反馈", metric="HUMAN_REQUIRED",
                     status="HUMAN_REQUIRED", execution_mode="REVIEW_ONLY",
                     inputs_summary=f"review_sha256={str((manifest.get('review') or {}).get('sha256') or '-')[:12]}",
                     outputs_summary="不生成 FINAL", waiting_for="HUMAN_PLAYBACK_FEEDBACK",
                     evidence_basis="预览确认只适用于素材。当前候选须单独连续看听。")
    return {"nodes": nodes, "edges": edges}


REVIEW_COMMENTS_LOG = "review_comments.jsonl"
ALLOWED_PLAYABLE_EXTS = {".mp4", ".mov", ".m4v", ".webm"}


def resolve_current_candidate_media(
    job: Path,
    manifest: dict[str, Any],
    delivery: dict[str, Any],
    plan_hash: str | None,
    *,
    static_bundle: bool = False,
    open_stream=None,
) -> tuple[dict[str, Any], Path | None]:
    """核验当前 Job 是否存在与当前计划严格绑定的可播放本机候选视频（N87）。"""
    job_root = Path(job).resolve()
    job_id = str(manifest.get("job_id") or job_root.name)
    is_final = manifest.get("state") == "FINALIZED"
    if ((is_final and not _verified_final(manifest, delivery)) or (not is_final and (
            manifest.get("freeze") or "FINAL_FREEZE_IN_PROGRESS" in delivery.get("delivery_blockers", [])))):
        return {
            "playable": False, "mode": "FINAL_FREEZE_BLOCKED",
            "reason": (delivery.get("certification") or {}).get("error") or "冻结证据不完整，无法播放本次交付",
            "url": None, "local_path": None, "sha256": None, "plan_hash": plan_hash,
            "candidate_token": None, "bytes": 0, "is_static_bundle": static_bundle,
        }, None
    raw_ref = manifest.get("freeze") if is_final else manifest.get("review")
    if not isinstance(raw_ref, dict) or not raw_ref.get("path"):
        return {
            "playable": False,
            "mode": "STRUCTURAL_PREVIEW_ONLY" if static_bundle else "NO_CURRENT_CANDIDATE",
            "reason": "当前计划尚未生成绑定候选视频，仅提供结构与时间轴预览",
            "url": None,
            "local_path": None,
            "sha256": None,
            "plan_hash": plan_hash,
            "candidate_token": delivery.get("candidate_token"),
            "bytes": 0,
            "is_static_bundle": static_bundle,
        }, None

    ref_plan_hash = raw_ref.get("plan_hash")
    expected_sha = raw_ref.get("sha256")
    def valid_digest(value):
        return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    if not all(map(valid_digest, (plan_hash, ref_plan_hash, expected_sha))):
        return {
            "playable": False, "mode": "CANDIDATE_BINDING_MISSING",
            "reason": "缺少完整的当前计划、候选计划或媒体哈希，无法确认播放版本",
            "url": None, "local_path": None, "sha256": None, "plan_hash": plan_hash,
            "candidate_token": None, "bytes": 0, "is_static_bundle": static_bundle,
        }, None
    if ref_plan_hash != plan_hash:
        return {
            "playable": False,
            "mode": "STALE_CANDIDATE_BLOCKED",
            "reason": f"候选视频绑定旧计划 {str(ref_plan_hash)[:12]}，与当前计划 {plan_hash[:12]} 不一致，禁止错版播放",
            "url": None,
            "local_path": str(raw_ref.get("path")),
            "sha256": raw_ref.get("sha256"),
            "plan_hash": ref_plan_hash,
            "candidate_token": None,
            "bytes": 0,
            "is_static_bundle": static_bundle,
        }, None

    cand = Path(str(raw_ref["path"]))
    cand = (cand if cand.is_absolute() else (job_root / cand)).resolve()
    try:
        cand.relative_to(job_root)
    except ValueError:
        return {
            "playable": False,
            "mode": "MEDIA_OUT_OF_JOB_SCOPE",
            "reason": "候选文件路径超出当前 Job 目录边界，拒绝提供流式播放",
            "url": None,
            "local_path": str(cand),
            "sha256": raw_ref.get("sha256"),
            "plan_hash": ref_plan_hash or plan_hash,
            "candidate_token": None,
            "bytes": 0,
            "is_static_bundle": static_bundle,
        }, None

    if cand != job_root / ("FINAL_MASTER.mp4" if is_final else "REVIEW_MASTER.mp4"):
        return {
            "playable": False, "mode": "CANDIDATE_BINDING_MISSING",
            "reason": "该路径与本轮登记的审片母带不一致。", "url": None, "local_path": None,
            "sha256": None, "plan_hash": plan_hash, "candidate_token": None,
            "bytes": 0, "is_static_bundle": static_bundle,
        }, None
    if not cand.is_file() or cand.suffix.lower() not in ALLOWED_PLAYABLE_EXTS:
        return {
            "playable": False,
            "mode": "MEDIA_UNAVAILABLE",
            "reason": f"候选视频文件不存在或非浏览器可播格式: {cand.name}",
            "url": None,
            "local_path": str(cand),
            "sha256": raw_ref.get("sha256"),
            "plan_hash": ref_plan_hash or plan_hash,
            "candidate_token": None,
            "bytes": 0,
            "is_static_bundle": static_bundle,
        }, None

    if open_stream is None:
        actual_sha = p0.sha256_file(cand)
    else:
        # The HTTP handler serves this exact open file, even if a later
        # revision replaces the path during a range request.
        actual_sha = hashlib.file_digest(open_stream(cand), 'sha256').hexdigest()
    if actual_sha != expected_sha:
        return {
            "playable": False,
            "mode": "CANDIDATE_HASH_MISMATCH",
            "reason": f"候选文件字节已变更 (expected={expected_sha[:12]} actual={actual_sha[:12]})，禁止播放",
            "url": None,
            "local_path": str(cand),
            "sha256": actual_sha,
            "plan_hash": ref_plan_hash or plan_hash,
            "candidate_token": None,
            "bytes": cand.stat().st_size,
            "is_static_bundle": static_bundle,
        }, None

    if static_bundle:
        return {
            "playable": False,
            "mode": "STRUCTURAL_PREVIEW_ONLY",
            "reason": "离线单文件审片包仅提供结构与字幕预审，不包含实片音视频流；请在本机打开下方候选文件或启动本地工作台完整看听",
            "url": None,
            "local_path": str(cand),
            "sha256": actual_sha,
            "plan_hash": ref_plan_hash or plan_hash,
            "candidate_token": delivery.get("candidate_token"),
            "bytes": cand.stat().st_size,
            "is_static_bundle": True,
        }, None

    ver_tag = f"{actual_sha[:12]}-{(plan_hash or 'none')[:12]}"
    return {
        "playable": True,
        "mode": "LIVE_FINAL" if is_final else "LIVE_CANDIDATE",
        "reason": ("本机视频与剪辑计划和封存收据匹配。当前依赖未复核，仅供播放。"
                   if (delivery.get("certification") or {}).get("status") == "SEALED_BYTES_ONLY" else
                   "本机视频和剪辑计划匹配，当前依赖未通过复核，仅供播放。"
                   if (delivery.get("certification") or {}).get("certified") is False else
                   "本机视频与当前剪辑计划、文件校验值一致。"),
        "url": f"/api/jobs/{job_id}/media/current?v={ver_tag}",
        "local_path": str(cand),
        "sha256": actual_sha,
        "plan_hash": ref_plan_hash or plan_hash,
        "candidate_token": delivery.get("candidate_token"),
        "bytes": cand.stat().st_size,
        "is_static_bundle": False,
    }, cand


def load_review_comments(job: Path, current_plan_hash: str | None) -> list[dict[str, Any]]:
    """只读聚合 review_comments.jsonl 中的人工审片意见及其执行/撤回状态（N88）。"""
    log_path = Path(job) / REVIEW_COMMENTS_LOG
    if not log_path.is_file():
        return []
    comments: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    try:
        lines = log_path.read_text(encoding="utf-8-sig").splitlines()
    except Exception:
        return []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            ev = json.loads(ln)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("event")
        cid = str(ev.get("comment_id") or "")
        if not cid:
            continue
        if ev_type == "create":
            rec = copy.deepcopy(ev)
            rec["status"] = "OPEN"
            rec["history"] = [ev]
            comments[cid] = rec
            if cid not in order:
                order.append(cid)
        elif ev_type == "apply" and cid in comments:
            comments[cid]["status"] = "APPLIED"
            comments[cid]["applied_at"] = ev.get("at")
            comments[cid]["applied_revision"] = ev.get("revision")
            comments[cid]["after_plan_hash"] = ev.get("after_plan_hash")
            comments[cid]["undo_patch"] = ev.get("undo_patch")
            comments[cid]["qa_scopes"] = ev.get("qa_scopes") or []
            comments[cid]["history"].append(ev)
        elif ev_type == "revert" and cid in comments:
            comments[cid]["status"] = "REVERTED"
            comments[cid]["reverted_at"] = ev.get("at")
            comments[cid]["reverted_revision"] = ev.get("revision")
            comments[cid]["reverted_plan_hash"] = ev.get("after_plan_hash")
            comments[cid]["history"].append(ev)
    out: list[dict[str, Any]] = []
    for cid in reversed(order):
        rec = copy.deepcopy(comments[cid])
        rec.pop("history", None)
        bound_hash = rec.get("after_plan_hash") if rec["status"] == "APPLIED" else rec.get("plan_hash")
        rec["stale_for_current_plan"] = bool(current_plan_hash and bound_hash and bound_hash != current_plan_hash)
        out.append(rec)
    return out


def build_undo_patch_for_plan(plan: dict[str, Any], clean_patch: dict[str, Any]) -> dict[str, Any] | None:
    """在提交局部返工前，从当前 Plan 精确提取可安全撤回的反向补丁（N88）。"""
    op = clean_patch.get("op")
    if op == "replace_subtitle":
        sid = str(clean_patch.get("subtitle_id") or "")
        for ent in plan.get("entities", []):
            if isinstance(ent, dict) and str(ent.get("id")) == sid and ent.get("type") == "SUBTITLE":
                return {"op": "replace_subtitle", "subtitle_id": sid, "text": str(ent.get("text", ""))}
    elif op == "update_cut_boundary":
        sid = str(clean_patch.get("segment_id") or "")
        for seg in plan.get("segments", []):
            if isinstance(seg, dict) and str(seg.get("id")) == sid:
                spec = seg.get("spec") or {}
                if "out_sec" in spec:
                    return {"op": "update_cut_boundary", "segment_id": sid, "new_end": spec["out_sec"]}
    elif op == "replace_broll":
        sid = str(clean_patch.get("segment_id") or "")
        for ent in plan.get("entities", []):
            if isinstance(ent, dict) and str(ent.get("id")) == sid and ent.get("type") == "BROLL":
                undo: dict[str, Any] = {
                    "op": "replace_broll",
                    "segment_id": sid,
                    "source": ent.get("source"),
                }
                if ent.get("effect"):
                    undo["effect"] = ent["effect"]
                if ent.get("prepared_sampling"):
                    undo["prepared_sampling"] = copy.deepcopy(ent["prepared_sampling"])
                if ent.get("reason"):
                    undo["reason"] = ent["reason"]
                if ent.get("semantic_relation"):
                    undo["semantic_relation"] = ent["semantic_relation"]
                return undo
    return None


def _check_comment_write(job: Path) -> None:
    p0.require_write(job, require_local(job, ".director.lock"), require_local(job, REVIEW_COMMENTS_LOG))
    p0.require_no_pending_patch_recovery(job)
    vd.Director(job).mutable()


def _serialized_comment_write(mutate):
    """Serialize the Plan check, optional patch and event append across Workbench processes."""
    @wraps(mutate)
    def write(job, *args, **kwargs):
        job = Path(job).resolve()
        # Do not initialize a lock file on a frozen, held or managed Job.
        lock_path = require_local(job, ".director.lock")
        if not lock_path.is_file() or not lock_path.stat().st_size:
            _check_comment_write(job)
        else:
            p0.require_write(job)

        # apply_patch_commit reenters the same Director lock. Retry acquisition
        # only, never replay a mutation after a partial failure.
        deadline = time.monotonic() + 3.0
        with ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(vd.lock(job))
                    break
                except vd.DirectorError as exc:
                    if time.monotonic() >= deadline:
                        raise p0.WorkflowError("COMMENT_JOB_BUSY: 请稍后重试") from exc
                    time.sleep(0.02)
            _check_comment_write(job)
            return mutate(job, *args, **kwargs)

    return write


def _append_comment_event(job: Path, event: dict[str, Any]) -> None:
    log_path = job / REVIEW_COMMENTS_LOG
    prev = log_path.read_text(encoding="utf-8-sig") if log_path.is_file() else ""
    if prev and not prev.endswith("\n"):
        prev += "\n"
    p0._write_bytes_atomic(log_path, (prev + json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))


@_serialized_comment_write
def record_review_comment(job: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """记录一条绑定精确 plan_hash 的人工审片意见，并附零写入影响预览与重叠检测（N88）。"""
    plan = p0.load_master(job)
    current_hash = p0.sha256_json(plan)
    current_rev = int(plan.get("patch_revision", 0))
    expected_hash = payload.get("expected_plan_hash")
    if not expected_hash or str(expected_hash) != current_hash:
        raise p0.WorkflowError(f"PLAN_VERSION_CONFLICT: 审片意见须绑定当前计划 expected={expected_hash} actual={current_hash}")

    note = str(payload.get("note") or "").strip()
    if not note:
        raise p0.WorkflowError("REVIEW_COMMENT_NOTE_REQUIRED: 请填写具体修改意见")

    frame_in = int(payload.get("frame_in", 0))
    frame_out = int(payload.get("frame_out", frame_in + 1))
    if frame_in < 0 or frame_out < frame_in:
        raise p0.WorkflowError("REVIEW_COMMENT_RANGE_INVALID: 帧区间非法")

    proposed = payload.get("proposed_patch")
    dry_preview = None
    if isinstance(proposed, dict) and proposed.get("op"):
        patch_for_check = dict(proposed)
        patch_for_check["expected_plan_hash"] = current_hash
        dry_preview = dry_run_patch(job, patch_for_check)

    # 检测与现有 OPEN 意见的同目标/重叠冲突
    existing = load_review_comments(job, current_hash)
    overlaps = []
    target_id = str(payload.get("target_id") or "")
    for item in existing:
        if item.get("status") != "OPEN" or item.get("stale_for_current_plan"):
            continue
        if target_id and item.get("target_id") == target_id:
            overlaps.append(item["comment_id"])
        elif frame_in < int(item.get("frame_out", 0)) and frame_out > int(item.get("frame_in", 0)):
            overlaps.append(item["comment_id"])

    at_ts = p0.utc_now()
    cid = "CMT-" + p0.sha256_json({
        "at": at_ts, "plan_hash": current_hash, "frame_in": frame_in,
        "frame_out": frame_out, "target_id": target_id, "note": note, "n": len(existing),
    })[:10].upper()

    entry = {
        "event": "create",
        "comment_id": cid,
        "at": at_ts,
        "origin": "human_review_note",
        "distinct_from_independent_review": True,
        "plan_hash": current_hash,
        "plan_revision": current_rev,
        "frame_in": frame_in,
        "frame_out": frame_out,
        "time_in": payload.get("time_in"),
        "time_out": payload.get("time_out"),
        "target_kind": str(payload.get("target_kind") or "TIMELINE"),
        "target_id": target_id,
        "category": str(payload.get("category") or "editorial"),
        "note": note,
        "proposed_patch": p0._canonical_patch_body(proposed) if isinstance(proposed, dict) and proposed.get("op") else None,
        "dry_run_preview": dry_preview,
        "overlapping_open_comments": overlaps,
    }
    _append_comment_event(job, entry)
    return entry


@_serialized_comment_write
def apply_review_comment(job: Path, comment_id: str, *, expected_plan_hash: str) -> dict[str, Any]:
    """将一条绑定当前版本的审片意见转为受控原子返工，错版与重复提交必拒（N88）。"""
    plan = p0.load_master(job)
    current_hash = p0.sha256_json(plan)
    if str(expected_plan_hash) != current_hash:
        raise p0.WorkflowError(f"PLAN_VERSION_CONFLICT: expected={expected_plan_hash} actual={current_hash}")

    comments = {c["comment_id"]: c for c in load_review_comments(job, current_hash)}
    rec = comments.get(comment_id)
    if rec is None:
        raise p0.WorkflowError(f"REVIEW_COMMENT_NOT_FOUND: {comment_id}")
    if rec["status"] == "APPLIED":
        raise p0.WorkflowError(f"COMMENT_ALREADY_APPLIED: 意见 {comment_id} 已执行，禁止重复提交")
    if rec["status"] == "REVERTED":
        raise p0.WorkflowError(f"COMMENT_ALREADY_REVERTED: 意见 {comment_id} 已撤回，请新建绑定当前版本的意见")
    if rec.get("plan_hash") != current_hash:
        raise p0.WorkflowError(
            f"STALE_COMMENT_VERSION: 意见 {comment_id} 绑定旧计划 {str(rec.get('plan_hash'))[:12]}，"
            f"当前计划为 {current_hash[:12]}，严禁跨版本套用"
        )
    proposed = rec.get("proposed_patch")
    if not isinstance(proposed, dict) or not proposed.get("op"):
        raise p0.WorkflowError(f"COMMENT_NO_EXECUTABLE_PATCH: 意见 {comment_id} 未附带可执行修改方案")

    undo_patch = build_undo_patch_for_plan(plan, proposed)
    patch_res = p0.apply_patch_commit(
        job,
        proposed,
        expected_plan_hash=current_hash,
        idempotency_key=f"comment-apply:{comment_id}",
        audit_source="review_comment_rework",
    )
    ev = {
        "event": "apply",
        "comment_id": comment_id,
        "at": p0.utc_now(),
        "before_plan_hash": current_hash,
        "after_plan_hash": patch_res["plan_hash"],
        "revision": patch_res["revision"],
        "qa_scopes": patch_res["qa_scopes"],
        "undo_patch": undo_patch,
    }
    _append_comment_event(job, ev)
    return {"ok": True, "comment_id": comment_id, "patch_result": patch_res, "undo_available": bool(undo_patch)}


@_serialized_comment_write
def revert_review_comment(job: Path, comment_id: str, *, expected_plan_hash: str) -> dict[str, Any]:
    """安全撤回已应用的单条审片意见返工，作废旧交付并重新打开增量 QA（N88）。"""
    plan = p0.load_master(job)
    current_hash = p0.sha256_json(plan)
    if str(expected_plan_hash) != current_hash:
        raise p0.WorkflowError(f"PLAN_VERSION_CONFLICT: expected={expected_plan_hash} actual={current_hash}")

    comments = {c["comment_id"]: c for c in load_review_comments(job, current_hash)}
    rec = comments.get(comment_id)
    if rec is None:
        raise p0.WorkflowError(f"REVIEW_COMMENT_NOT_FOUND: {comment_id}")
    if rec["status"] != "APPLIED":
        raise p0.WorkflowError(f"COMMENT_NOT_APPLIED: 意见 {comment_id} 当前状态为 {rec['status']}，不可撤回")
    if rec.get("after_plan_hash") != current_hash:
        raise p0.WorkflowError(
            f"STALE_COMMENT_REVERT: 意见 {comment_id} 执行后已有新修改 (applied={str(rec.get('after_plan_hash'))[:12]} current={current_hash[:12]})，禁止直接覆写撤回"
        )
    undo_patch = rec.get("undo_patch")
    if not isinstance(undo_patch, dict) or not undo_patch.get("op"):
        raise p0.WorkflowError(f"COMMENT_UNDO_UNAVAILABLE: 意见 {comment_id} 缺少精确撤销补丁")

    patch_res = p0.apply_patch_commit(
        job,
        undo_patch,
        expected_plan_hash=current_hash,
        idempotency_key=f"comment-revert:{comment_id}",
        audit_source="review_comment_revert",
    )
    ev = {
        "event": "revert",
        "comment_id": comment_id,
        "at": p0.utc_now(),
        "before_plan_hash": current_hash,
        "after_plan_hash": patch_res["plan_hash"],
        "revision": patch_res["revision"],
        "qa_scopes": patch_res["qa_scopes"],
    }
    _append_comment_event(job, ev)
    return {"ok": True, "comment_id": comment_id, "patch_result": patch_res}


def has_verified_media(playback):
    """Only modes produced after the on-disk digest check may claim a file."""
    return bool((playback.get("playable") and playback.get("mode") in {"LIVE_FINAL","LIVE_CANDIDATE"})
                or playback.get("mode") == "STRUCTURAL_PREVIEW_ONLY"
                and playback.get("is_static_bundle") and playback.get("local_path")) and bool(
                    playback.get("sha256") and playback.get("bytes", 0) > 0)


def bound_editorial_qa(job, manifest, playback, plan_hash):
    """Only expose a registered, byte-checked candidate and its current QA output."""
    import editorial_auto_review as engine
    if not has_verified_media(playback) or not plan_hash or playback.get("plan_hash") != plan_hash:
        return None
    stage = (manifest.get("stages") or {}).get("qa") or {}
    if stage.get("status") != "DONE":
        return None
    try:
        path = require_local(job, "qa/automated.json")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != stage["output_hashes"][str(path)]:
            return None
        qa = json.loads(raw)
        auto = qa["auto_review"]
        sha = playback["sha256"]
        if (qa["plan_hash"] != plan_hash or qa["review_sha256"] != sha
                or auto["plan_hash"] != plan_hash or auto["media_sha256"] != sha
                or auto["engine_version"] != engine.VERSION
                or qa.get("editorial_engine_sha256") != p0.sha256_file(Path(engine.__file__))):
            return None
        if qa.get("automated_pass") is True:
            engine.verify_job_editorial_pass(job, qa)
        elif auto["status"] != "FAIL":
            return None
        return qa
    except (KeyError, OSError, ValueError, TypeError, RuntimeError):
        return None


def _cut_screen(job, manifest, plan_hash, playback, timeline):
    """Read only the QA bytes registered for this exact playable edition."""
    if not playback.get("playable") or not plan_hash:
        return None
    stage = (manifest.get("stages") or {}).get("qa") or {}
    review = manifest.get("review") or {}
    sha = playback.get("sha256")
    if (not sha or stage.get("status") != "DONE" or review.get("sha256") != sha
            or review.get("plan_hash") != plan_hash):
        return None
    try:
        path = require_local(job, "qa/automated.json")
        expected = stage["output_hashes"][str(path)]
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            return None
        qa = json.loads(raw.decode("utf-8-sig"))
        doc = qa.get("cut_continuity")
        import interview_signals
        if (not isinstance(doc, dict) or qa.get("interview_screen_version") != interview_signals.implementation()
                or qa.get("review_sha256") != sha or qa.get("plan_hash") != plan_hash
                or doc.get("media_sha256") != sha or not isinstance(doc.get("findings"), list)
                or not isinstance(doc.get("joins"), list)
                or doc.get("status") != ("REVIEW_REQUIRED" if doc["findings"] else "CLEAR")
                or type(doc["total_frames"]) is not int or doc["total_frames"] != timeline["total_frames"]
                or type(doc.get("compared_frames")) is not int or doc["compared_frames"] != doc["total_frames"]
                or Fraction(doc["fps"]) != Fraction(timeline["fps_num"],timeline["fps_den"])):
            return None
        total = doc["total_frames"]
        if any(type(item["f"]) is not int or not 0 < item["f"] < total for item in doc["joins"]):
            return None
        if (any(type(f) is not int for f in timeline["cut_frames"])
                or [item["f"] for item in doc["joins"]] != timeline["cut_frames"]):
            return None
        if any(type(item[k]) is not int for item in doc["findings"] for k in ("start_frame", "end_frame")):
            return None
        if any(not 0 <= item["start_frame"] < item["end_frame"] <= total for item in doc["findings"]):
            return None
        out_doc = {k: doc[k] for k in ("status","joins","findings","total_frames","fps","media_sha256")}
        for opt_key in ("continuous_motion_observations", "deliberate_transitions", "human_perception_limits"):
            if opt_key in doc:
                out_doc[opt_key] = doc[opt_key]
        return out_doc
    except (AttributeError, OSError, KeyError, TypeError, RuntimeError, ValueError, ZeroDivisionError):
        return None


def _workbench_qa(qa):
    """Keep the preview decision, never expose the private chat transcript to the UI."""
    if not isinstance(qa, dict) or "material_preview_evidence" not in qa:
        return qa
    preview = qa["material_preview_evidence"]
    result = {k: v for k, v in qa.items() if k != "material_preview_evidence"}
    if isinstance(preview, dict) and type(preview.get("pass")) is bool:
        result["material_preview_evidence"] = {"pass": preview["pass"]}
    return result


def build_job_snapshot(job: Path, *, allow_patch: bool = False, static_bundle: bool = False) -> dict[str, Any]:
    """构建单个 Director Job 的完整只读工作台视图，绝不执行任何写入或媒体解码。"""
    job = Path(job).resolve()
    d = vd.Director(job, read_only=True)
    delivery = d.delivery_manifest(verify_sealed_receipt_only=True)
    doctor = p0.diagnose_project(job)
    plan_path = job / p0.PLAN_NAME
    plan = vd.read(plan_path) if plan_path.is_file() else None
    plan_hash = p0.sha256_json(plan) if isinstance(plan, dict) else None
    qa_path = job / p0.QA_NAME
    qa = vd.read(qa_path) if qa_path.is_file() else None
    state = p0.load_state(job)
    is_managed = bool(managed_marker(job)) and not has_revision_writer(job)
    is_frozen = vd.freeze_started(job, d.m, state)
    can_mutate = bool(allow_patch and not static_bundle and not is_managed and not is_frozen and not doctor["sentinel_present"])
    timeline = _build_timeline_model(job, plan, delivery.get("subtitle_audit") or doctor.get("subtitle_audit"))
    asr_word_timing_gaps = _detect_asr_word_timing_gaps(job, plan, timeline)
    pipeline = _build_stage_pipeline(d.m, delivery)
    revision_diffs = build_revision_diffs(job, plan, fps=timeline["fps"])
    reviewer_execution = _inspect_reviewer_execution(job, d.m, delivery)
    agent_topology = build_agent_topology(d.m, delivery, doctor, pipeline, job=job, reviewer_execution=reviewer_execution)
    media_playback, _ = resolve_current_candidate_media(job, d.m, delivery, plan_hash, static_bundle=static_bundle)
    review_comments = load_review_comments(job, plan_hash)
    cut_screen_doc = _cut_screen(job, d.m, plan_hash, media_playback, timeline)
    has_candidate_media = has_verified_media(media_playback)
    bound_qa = bound_editorial_qa(job, d.m, media_playback, plan_hash)
    auto_review_summary = None
    if isinstance(plan, dict):
        import editorial_auto_review
        if bound_qa:
            auto_review_summary = bound_qa["auto_review"]
        else:
            # Recompute text checks from the current plan. Never promote playback
            # metadata, old QA or an unavailable file to current media evidence.
            try:
                auto_review_summary = editorial_auto_review.build_auto_review_report(job, plan)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
                auto_review_summary = {"status":"UNKNOWN","reason":type(error).__name__}
    cut_traces = None
    narrative_coherence = None
    if isinstance(plan, dict) and (job / "research/run.json").is_file():
        try:
            import plan_drafter
            try:
                cut_traces = plan_drafter.trace_program_cuts(
                    job, plan, fps=Fraction(timeline["fps_num"], timeline["fps_den"])
                )
            except (KeyError, ValueError, TypeError, OSError, ArithmeticError):
                cut_traces = None
            research_doc = vd.read(job / "research/run.json")
            if p0.active_keep_segments(plan):
                coherence_doc = plan_drafter.audit_plan_narrative(
                    research_doc, plan, frame=Fraction(timeline["fps_den"], timeline["fps_num"]), job=job)
                graph_doc = plan_drafter.build_deep_narrative_graph(research_doc)
                narrative_coherence = {
                    "audit": coherence_doc,
                    "graph_summary": {
                        "primary_guest_speaker": graph_doc["primary_guest_speaker"],
                        "speaker_count": len(graph_doc["speakers"]),
                        "qa_pair_count": len(graph_doc["qa_pairs"]),
                        "causal_chain_count": len(graph_doc["causal_chains"]),
                        "turning_point_count": len(graph_doc["turning_points"]),
                        "counterexample_count": len(graph_doc["counterexamples"]),
                        "conclusion_count": len(graph_doc["conclusions"]),
                    },
                }
        except (KeyError, ValueError, TypeError, OSError, AttributeError, ArithmeticError) as exc:
            narrative_coherence = {"status":"UNKNOWN", "reason":type(exc).__name__}

    review_cap = None
    try:
        import review_capabilities as rcap
        rev_cfg = d.m.get("review_capabilities_config") if isinstance(d.m.get("review_capabilities_config"), dict) else {}
        review_cap = rcap.detect_review_capabilities(
            model_name=rev_cfg.get("model_name") or os.environ.get("VIDEO_REVIEW_MODEL") or "standard-text-reviewer",
            enable_native_av=rev_cfg.get("enable_native_av") is True,
            privacy_policy=str(rev_cfg.get("privacy_policy") or "LOCAL_MEDIA_ONLY"),
            media_consent=rev_cfg.get("media_consent"),
            media_sha256=media_playback.get("sha256") if has_candidate_media else None,
            plan_hash=plan_hash,
        )
    except Exception:
        review_cap = None

    pipeline_rows = pipeline if isinstance(pipeline, list) else list((pipeline or {}).get("stages") or [])
    done_stages = sum(1 for st in pipeline_rows if isinstance(st, dict) and st.get("status") == "DONE")
    total_stages = max(1, len(pipeline_rows))
    progress_pct = round(done_stages * 100.0 / total_stages, 1)
    open_comments = sum(1 for c in (review_comments or []) if c.get("status") == "OPEN" and not c.get("stale_for_current_plan"))
    applied_comments = sum(1 for c in (review_comments or []) if c.get("status") == "APPLIED")
    res_diff = (auto_review_summary or {}).get("resolution_diff") if isinstance(auto_review_summary, dict) else None
    dims = (delivery.get("dimensions") or {}) if isinstance(delivery, dict) else {}
    human_state = (dims.get("human_approval") or {}).get("status") or "PENDING_HUMAN_APPROVAL"
    ind_dim = dims.get("perception_and_independent_review") or {}
    rev_verdict = (reviewer_execution.get("status") if isinstance(reviewer_execution, dict) else None) or ind_dim.get("reviewer_verdict") or "NOT_RUN"
    qa_ok = bool(bound_qa and bound_qa.get("automated_pass") is True)
    agent_handoff_board = {
        "schema_version": 1,
        "overall_progress_pct": progress_pct,
        "done_stages": done_stages,
        "total_stages": total_stages,
        "subtitle_count": len(timeline.get("subtitles") or []),
        "keep_count": len(timeline.get("keeps") or []),
        "open_comment_count": open_comments,
        "applied_comment_count": applied_comments,
        "rework_comparison": {
            "revision_count": len(revision_diffs or []),
            "resolved_count": res_diff.get("resolved_count", 0) if isinstance(res_diff, dict) else 0,
            "remaining_count": res_diff.get("remaining_count", 0) if isinstance(res_diff, dict) else 0,
            "new_count": res_diff.get("new_count", 0) if isinstance(res_diff, dict) else 0,
            "unverified_count": (res_diff or {}).get("unverified_count", 0),
            "has_resolution_diff": isinstance(res_diff, dict),
        },
        "roles": [
            {
                "role": "Director",
                "title": "总控与双方案规划",
                "status": ("BLOCKED" if is_frozen and not _verified_final(d.m, delivery)
                           else d.m.get("state") or "INTAKE"),
                "detail": f"计划 rev {int((plan or {}).get('patch_revision', 0))} · {len(timeline.get('keeps') or [])} 段保留 · {len(timeline.get('subtitles') or [])} 条字幕",
                "artifact_hash": (plan_hash or "")[:12] or "NONE",
            },
            {
                "role": "Editor",
                "title": "分块渲染与局部返工",
                "status": ("READY" if qa_ok else ("QA_FAILED" if bound_qa else "QA_REQUIRED")) if has_candidate_media else ("PLANNED" if plan else "IDLE"),
                "detail": (
                    f"候选文件已核对，{('技术检查通过' if qa_ok else ('检查失败，需修复' if bound_qa else '缺少当前检查记录'))} · 已执行局部返工 {applied_comments} 次"
                    if has_candidate_media
                    else f"尚未生成候选 MP4 · 待处理意见 {open_comments} 条"
                ),
                "artifact_hash": media_playback["sha256"][:12] if has_candidate_media else "NOT_RENDERED",
            },
            {
                "role": "Reviewer",
                "title": "独立审片与能力边界",
                "status": rev_verdict,
                "detail": (
                    f"模式: {(review_cap or {}).get('active_review_mode', 'standard_evidence_plus_human')} · 自动初检: {(auto_review_summary or {}).get('status', 'NOT_RUN')}"
                ),
                "review_mode": (review_cap or {}).get("active_review_mode", "standard_evidence_plus_human"),
                "claim_boundary": (review_cap or {}).get("claim_boundary", ""),
            },
            {
                "role": "Human Gate",
                "title": "最终人工审批边界",
                "status": human_state,
                "detail": ("隔离试剪仅供看听和反馈" if delivery.get("isolated_test") else
                           "已冻结，工作台只读" if _verified_final(d.m, delivery) else
                           "冻结证据未通过核对，保留只读状态" if is_frozen else
                           "须在主对话批准当前版本" if delivery.get("exact_approval_phrases") else
                           "当前视图只供看听，不能批准 FINAL"),
                "ui_approval_allowed": False,
            },
        ],
    }

    return {
        "schema_version": 2,
        "generated_at": p0.utc_now(),
        "job_path": str(job),
        "job_id": d.m["job_id"],
        "state": d.m["state"],
        "source_url": d.m.get("source_url", ""),
        "test_only": bool(d.m.get("test_only")),
        "read_only": not can_mutate,
        "mutation_guard": {
            "server_allow_patch": bool(allow_patch),
            "is_managed_revision": is_managed,
            "is_frozen": is_frozen,
            "sentinel_present": doctor["sentinel_present"],
            "can_mutate": can_mutate,
            "human_approval_via_ui_allowed": False,
        },
        "media_playback": media_playback,
        "cut_continuity": cut_screen_doc,
        "auto_review": auto_review_summary,
        "review_capabilities": review_cap,
        "agent_handoff_board": agent_handoff_board,
        "review_comments": review_comments,
        "cut_traces": cut_traces,
        "narrative_coherence": narrative_coherence,
        "delivery": delivery,
        "doctor": doctor,
        "qa": _workbench_qa(qa),
        "state_doc": state,
        "pipeline": pipeline,
        "timeline": timeline,
        "revision_diffs": revision_diffs,
        "reviewer_execution": reviewer_execution,
        "asr_word_timing_gaps": asr_word_timing_gaps,
        "agent_topology": agent_topology,
        "story": (plan.get("story") if isinstance(plan, dict) else None) or {},
        "structural_options": (plan.get("structural_options") if isinstance(plan, dict) else None),
        "draft_provenance": (plan.get("draft_provenance") if isinstance(plan, dict) else None),
    }


def dry_run_patch(job: Path, patch: dict[str, Any]) -> dict[str, Any]:
    """零写入补丁预检：真实执行 apply_patch_to_plan + validate_plan + Director.validate + 音频/字幕影响分析。"""
    job = Path(job).resolve()
    if not isinstance(patch, dict):
        return {"ok": False, "error": "Patch 必须是 JSON 对象"}
    try:
        p0.require_no_pending_patch_recovery(job)
        d = vd.Director(job, read_only=True)
        d.mutable()
        plan = p0.load_master(job)
        before_hash = p0.sha256_json(plan)
        before_audio = p0.audio_plan_hash(plan)
        clean_patch = p0._canonical_patch_body(patch)
        expected_hash = patch.get("expected_plan_hash")
        if expected_hash is not None and str(expected_hash) != before_hash:
            return {
                "ok": False,
                "error": f"PLAN_VERSION_CONFLICT: expected_plan_hash={expected_hash} actual={before_hash}",
                "before_plan_hash": before_hash,
            }
        candidate = copy.deepcopy(plan)
        scopes = p0.apply_patch_to_plan(candidate, clean_patch, project=job)
        audio_changed = p0.audio_plan_hash(candidate) != before_audio
        clears_material_preview = audio_changed and "human_material_preview" in (candidate.get("readiness") or {})
        if clears_material_preview:
            candidate["readiness"].pop("human_material_preview", None)
        plan_errors = p0.validate_plan(candidate)
        if plan_errors:
            return {"ok": False, "error": "Patch 后 Plan 非法: " + "; ".join(plan_errors), "before_plan_hash": before_hash}
        if not d.m.get("studio_task") and (job / "source_manifest.json").is_file() and (job / "research/run.json").is_file():
            d.validate(candidate)
        after_hash = p0.sha256_json(candidate)
        if after_hash == before_hash:
            return {"ok": False, "error": "Patch 未产生实际变化", "before_plan_hash": before_hash}
        sub_audit = subtitle_guard.audit_subtitles(job, candidate)
        return {
            "ok": True,
            "dry_run": True,
            "disk_modified": False,
            "op": clean_patch.get("op"),
            "before_plan_hash": before_hash,
            "after_plan_hash": after_hash,
            "next_revision": int(candidate.get("patch_revision", 0)),
            "qa_scopes": list(scopes),
            "audio_changed": audio_changed,
            "clears_material_preview": clears_material_preview,
            "subtitle_audit": {
                "error_count": sub_audit["error_count"],
                "warning_count": sub_audit["warning_count"],
            },
        }
    except Exception as exc:
        return {"ok": False, "dry_run": True, "disk_modified": False, "error": str(exc)}


def _json_for_html_script(value: Any) -> str:
    """安全内联 JSON 到 <script> 标签，彻底杜绝 </script> / HTML 注释闭合注入。"""
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_static_workbench_html(job: Path) -> str:
    """将 studio-ui 静态资产与当前 Job 只读快照打包为单个零外网依赖离线审片 HTML。"""
    snapshot = build_job_snapshot(job, allow_patch=False, static_bundle=True)
    index_tpl = (UI_DIR / "index.html").read_text(encoding="utf-8")
    css_text = (UI_DIR / "styles.css").read_text(encoding="utf-8")
    js_text = (UI_DIR / "app.js").read_text(encoding="utf-8")

    safe_json = _json_for_html_script(snapshot)
    inlined = index_tpl.replace(
        '<link rel="stylesheet" href="/styles.css">',
        f"<style>\n{css_text}\n</style>",
    ).replace(
        '<script src="/app.js"></script>',
        f"<script>window.__STUDIO_STATIC_SNAPSHOT__ = {safe_json};</script>\n<script>\n{js_text}\n</script>",
    )
    return inlined


def export_static_workbench(job: Path, out_path: Path | None = None) -> dict[str, Any]:
    job = Path(job).resolve()
    target = Path(out_path).resolve() if out_path else (job / "review_workbench.html")
    html = render_static_workbench_html(job)
    p0._write_bytes_atomic(target, html.encode("utf-8"))
    return {
        "exported": str(target),
        "bytes": target.stat().st_size,
        "sha256": p0.sha256_file(target),
        "offline_self_contained": True,
        "external_requests": False,
    }
