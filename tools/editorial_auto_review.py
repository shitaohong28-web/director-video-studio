"""通用可定位、可解释、去重汇总的自动审片引擎。

设计原则：
- 零硬编码：不含任何固定片名、路径、固定哈希、固定帧率或固定时间点假设；
- 严格版本绑定：缺输入、证据过期或新旧候选混用不得误判通过；
- 诚实分层：把对白原声同步、转场逻辑、口型同步(HUMAN_REQUIRED)和主观听感(HUMAN_REQUIRED)分别表述，缺失上游映射保留 UNKNOWN/None，绝不补造；
- 聚合不隐藏：合并相邻重复提示并给出 Top-N 优先处理列表，同时 100% 保留 raw_issues 原始明细，绝不靠抬高阈值掩盖问题。
"""
from __future__ import annotations

from fractions import Fraction
import hashlib
import math
from pathlib import Path
import subprocess
from typing import Any

import subtitle_guard
import video_workflow as p0


VERSION = "r17-auto-review-v4"

SEVERITY_RANK = {"FAIL": 3, "WARN": 2, "INFO": 1}


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(p0.parse_rational(value))
    except Exception:
        return default


def _program_duration(plan: dict[str, Any]) -> float:
    total = 0.0
    for seg in p0.active_keep_segments(plan):
        p_in = _safe_float(seg.get("program_in_sec", total))
        dur = _safe_float(seg.get("target_sec", 0))
        if dur <= 0:
            spec = seg.get("spec") or {}
            dur = max(0.0, _safe_float(spec.get("out_sec", 0)) - _safe_float(spec.get("in_sec", 0)))
        total = max(total, p_in + dur)
    return round(total, 6)


def _map_program_span_to_source(plan: dict[str, Any], p_start: float, p_end: float) -> list[float] | None:
    """按 Plan KEEP 段把节目时间区间反查到原片区间；跨越多个非连续段或未映射时返回 None（绝不补造）。"""
    keeps = list(p0.active_keep_segments(plan))
    if not keeps:
        return None
    tol = 0.02
    for seg in keeps:
        spec = seg.get("spec") or {}
        if "in_sec" not in spec or "out_sec" not in spec:
            continue
        seg_p_in = _safe_float(seg.get("program_in_sec", 0))
        s_in = _safe_float(spec["in_sec"])
        s_out = _safe_float(spec["out_sec"])
        seg_p_out = seg_p_in + max(0.0, s_out - s_in)
        if p_start >= seg_p_in - tol and p_end <= seg_p_out + tol:
            off_s = max(0.0, p_start - seg_p_in)
            off_e = max(off_s, min(seg_p_out - seg_p_in, p_end - seg_p_in))
            return [round(s_in + off_s, 3), round(s_in + off_e, 3)]
    return None


def _listening_window(p_start: float, p_end: float, duration: float, pad: float = 1.5) -> list[float]:
    left = max(0.0, p_start - pad)
    right = min(duration, p_end + pad) if duration > 0 else (p_end + pad)
    return [round(left, 3), round(max(left, right), 3)]


def _issue_id(code: str, target_id: str | None, p_start: float, p_end: float) -> str:
    key = f"{code}|{target_id or ''}|{round(p_start, 2)}|{round(p_end, 2)}"
    return f"{code}-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:8].upper()}"


def compare_source_and_program_frames(
    source_media: Path | str,
    program_media: Path | str,
    plan: dict[str, Any],
    *,
    fps_rational: str | Fraction,
    total_frames: int,
    ffmpeg_path: str = "ffmpeg",
    top_crop_ratio: float = 0.62,
    width: int = 128,
    height: int = 44,
    max_mae_threshold: float = 5.0,
    freeze_delta_max: float = 0.35,
    freeze_min_frames: int = 6,
    timeout: int = 180,
) -> dict[str, Any]:
    """通用来源-节目上部画面亮度逐帧对照（无任何片名/路径/帧率/时间点硬编码）。

    可检出：来源错帧/错位、单帧闪回、重复卡顿/意外冻结（排除 Plan 中明确声明的 freeze/BROLL/淡入淡出）。
    """
    from media_policy import offline_environment, require_isolated
    require_isolated()

    rate = Fraction(str(fps_rational))
    if rate <= 0 or total_frames < 1:
        raise ValueError("invalid fps_rational or total_frames")

    # Bound memory before allocating the maps. Decode only the retained
    # source frames, even for a short programme cut from a very long source.
    if width <= 0 or height <= 0 or width * height * total_frames > 384 * 1024 * 1024:
        return {"status":"UNKNOWN","reason":"picture_budget_exceeded","findings":[]}
    # B-roll obscures the primary picture, including holds and dissolves.
    frame_map: list[dict[str, Any]] = [{"role": "unmapped", "source_f": None} for _ in range(total_frames)]
    keeps = list(p0.active_keep_segments(plan))
    join_frames: set[int] = set()
    for idx, seg in enumerate(keeps):
        spec = seg.get("spec") or {}
        if "in_sec" not in spec or "out_sec" not in spec:
            continue
        p_in_f = round(p0.parse_rational(seg.get("program_in_sec", 0)) * rate)
        s_in_f = round(p0.parse_rational(spec["in_sec"]) * rate)
        s_out_f = round(p0.parse_rational(spec["out_sec"]) * rate)
        if idx > 0 and 0 < p_in_f < total_frames:
            join_frames.add(p_in_f)
        if s_in_f < 0 or p_in_f < 0 or s_out_f <= s_in_f or p_in_f + s_out_f - s_in_f > total_frames:
            return {"status":"UNKNOWN","reason":"invalid_primary_extent","findings":[]}
        for off in range(s_out_f - s_in_f):
            pf = p_in_f + off
            if frame_map[pf]["role"] != "unmapped":
                return {"status":"UNKNOWN","reason":"overlapping_primary_map","findings":[]}
            if 0 <= pf < total_frames:
                frame_map[pf] = {"role": "primary", "source_f": s_in_f + off, "segment_id": seg.get("id")}

    for ent in plan.get("entities", []):
        if not isinstance(ent, dict) or ent.get("type") != "BROLL":
            continue
        placed = p0.item_placement(ent)
        if not placed:
            continue
        sf = max(0, min(total_frames, round(placed[0] * rate)))
        ef = max(sf, min(total_frames, round(placed[1] * rate)))
        role = "overlay"
        for pf in range(sf, ef):
            frame_map[pf] = {"role": role, "source_f": None, "entity_id": ent.get("id")}

    primary_source_indices = [row["source_f"] for row in frame_map if row["role"] == "primary" and row["source_f"] is not None]
    if not primary_source_indices:
        return {"status": "UNKNOWN", "reason": "no_primary_source_frames_mapped", "findings": []}

    vf = f"crop=iw:floor(ih*{top_crop_ratio:.3f}):0:0,scale={width}:{height}:flags=area,format=gray"
    frame_bytes = width * height

    if any(row["role"] == "unmapped" for row in frame_map):
        return {"status":"UNKNOWN","reason":"incomplete_primary_map","findings":[]}

    def decode_gray(media: Path | str, limit: int, select="") -> bytes:
        cmd = [
            ffmpeg_path, "-loglevel", "error", "-hide_banner", "-nostdin", "-xerror",
            "-protocol_whitelist", "file,pipe", "-i", str(media), "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", select + vf, "-frames:v", str(limit), "-fps_mode", "passthrough",
            "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
        ]
        return subprocess.check_output(cmd, env=offline_environment(), timeout=timeout)

    indices = sorted(set(primary_source_indices))
    index = {n: k for k, n in enumerate(indices)}
    spans = []
    for n in indices:
        if not spans or spans[-1][1] + 1 != n:
            spans.append([n, n])
        else:
            spans[-1][1] = n
    if len(spans) > 512:
        return {"status":"UNKNOWN","reason":"picture_span_budget_exceeded","findings":[]}
    selected = "+".join(f"between(n,{left},{right})" for left, right in spans)
    src_buf = decode_gray(source_media, len(indices), f"select='{selected}',")
    if len(src_buf) != len(indices) * frame_bytes:
        return {"status":"UNKNOWN","reason":"incomplete_source_decode","findings":[]}
    for row in frame_map:
        if row["role"] == "primary":
            row["buffer_index"] = index[row["source_f"]]
    prg_buf = decode_gray(program_media, total_frames)
    if len(prg_buf) < total_frames * frame_bytes:
        raise ValueError(f"incomplete program decode: got {len(prg_buf) // frame_bytes}/{total_frames} frames")

    def mae(buf_a: bytes, idx_a: int, buf_b: bytes, idx_b: int) -> float:
        off_a = idx_a * frame_bytes
        off_b = idx_b * frame_bytes
        mv_a = memoryview(buf_a)[off_a:off_a + frame_bytes]
        mv_b = memoryview(buf_b)[off_b:off_b + frame_bytes]
        return sum(abs(x - y) for x, y in zip(mv_a, mv_b)) / frame_bytes

    def mean_luma(buf: bytes, idx: int) -> float:
        off = idx * frame_bytes
        mv = memoryview(buf)[off:off + frame_bytes]
        return sum(mv) / frame_bytes

    maes: list[float | None] = [None] * total_frames
    prev_deltas: list[float] = [0.0] * total_frames
    lumas: list[float] = [0.0] * total_frames
    mismatch_frames: list[dict[str, Any]] = []
    duplicate_runs: list[tuple[int, int]] = []
    fade_runs: list[tuple[int, int]] = []

    run_dup_start: int | None = None
    fade_start: int | None = None
    fade_sign = 0

    for f in range(total_frames):
        lumas[f] = round(mean_luma(prg_buf, f), 3)
        if f > 0:
            prev_deltas[f] = round(mae(prg_buf, f, prg_buf, f - 1), 3)
            # 检测平滑淡入/淡出（连续 >= 4 帧单调亮度变化且帧差不大，供正常对照不误报）
            dl = lumas[f] - lumas[f - 1]
            cur_sign = 1 if dl > 1.5 else (-1 if dl < -1.5 else 0)
            if cur_sign != 0 and prev_deltas[f] < 24.0:
                if fade_start is None:
                    fade_start, fade_sign = f - 1, cur_sign
                elif cur_sign != fade_sign:
                    if f - 1 - fade_start >= 4:
                        fade_runs.append((fade_start, f))
                    fade_start, fade_sign = f - 1, cur_sign
            else:
                if fade_start is not None and f - fade_start >= 4:
                    fade_runs.append((fade_start, f))
                fade_start, fade_sign = None, 0

        meta = frame_map[f]
        if meta["role"] == "primary" and meta["source_f"] is not None:
            sf = meta["source_f"]
            if meta["buffer_index"] >= 0:
                m_val = round(mae(src_buf, meta["buffer_index"], prg_buf, f), 3)
                maes[f] = m_val
                if m_val > max_mae_threshold:
                    mismatch_frames.append({"program_frame": f, "source_frame": sf, "mae": m_val})

            # 收集成片自身连续静止窗口（排除剪点与 B-roll/非主源），窗口结束后再与源片首尾帧差比对，避免缓动镜头单帧步长过小漏检
            if f > 0 and frame_map[f-1]["role"] == "primary" and f not in join_frames and prev_deltas[f] <= freeze_delta_max:
                if run_dup_start is None:
                    run_dup_start = f - 1
            else:
                if run_dup_start is not None and (f - run_dup_start) >= freeze_min_frames:
                    duplicate_runs.append((run_dup_start, f))
                run_dup_start = None
        elif run_dup_start is not None:
            if f - run_dup_start >= freeze_min_frames:
                duplicate_runs.append((run_dup_start, f))
            run_dup_start = None

    if run_dup_start is not None and (total_frames - run_dup_start) >= freeze_min_frames:
        duplicate_runs.append((run_dup_start, total_frames))

    # Consecutive low frame-to-frame differences also occur on slow camera
    # moves. Compare both clocks over the same span. Check sub-runs as a
    # real freeze can be embedded between two very slow moves.
    verified_duplicate_runs = []
    retained_motion = []

    def span_motion(start, end):
        middle, last = (start + end - 1) // 2, end - 1
        src_delta = max(mae(src_buf, frame_map[start]["buffer_index"],
                            src_buf, frame_map[f]["buffer_index"]) for f in (middle, last))
        out_delta = max(mae(prg_buf, start, prg_buf, f) for f in (middle, last))
        return src_delta, out_delta

    def lost_local_motion(start, end):
        # A moving hand or a small object may occupy only a fraction of the
        # crop. Require evidence of motion loss in the *same* spatial tile.
        # An overall smooth pan moves the matching tile on both clocks.
        anchor = frame_map[start]["buffer_index"] * frame_bytes
        tile_w, tile_h = max(1, width // 8), max(1, height // 4)
        best = None
        for t in ((start + end - 1) // 2, end - 1):
            offset = frame_map[t]["buffer_index"] * frame_bytes
            for y in range(0, height - tile_h + 1, tile_h):
                for x in range(0, width - tile_w + 1, tile_w):
                    positions = [r * width + col for r in range(y, y + tile_h)
                                 for col in range(x, x + tile_w)]
                    source_delta = sum(abs(src_buf[anchor + i] - src_buf[offset + i])
                                       for i in positions) / len(positions)
                    if source_delta < max_mae_threshold or best and source_delta <= best["source_delta"]:
                        continue
                    program_delta = sum(abs(prg_buf[start * frame_bytes + i] - prg_buf[t * frame_bytes + i])
                                        for i in positions) / len(positions)
                    if program_delta <= freeze_delta_max:
                        best = {"tile_xywh":[x,y,tile_w,tile_h], "thumbnail_wh":[width,height],
                                "compared_frame":t, "source_delta":round(source_delta,3),
                                "program_delta":round(program_delta,3)}
        return best

    for start, end in duplicate_runs:
        src_span, out_span = span_motion(start, end)
        if src_span >= 2.0 and out_span > freeze_delta_max:
            retained_motion.append({"start_frame":start, "end_frame":end,
                                    "source_span_delta":round(src_span,3),
                                    "program_span_delta":round(out_span,3)})
        anchor = start
        for f in range(start + 1, end + 1):
            if f != end and mae(prg_buf, anchor, prg_buf, f) <= freeze_delta_max:
                continue
            if f - anchor >= freeze_min_frames:
                src_delta, out_delta = span_motion(anchor, f)
                region = lost_local_motion(anchor, f) if src_delta < 2.0 else None
                if (src_delta >= 2.0 or region) and out_delta <= freeze_delta_max:
                    verified_duplicate_runs.append((anchor, f, round(src_delta,3), round(out_delta,3), region))
            anchor = f

    findings: list[dict[str, Any]] = []
    # 合并连续错帧区间；对于孤立单帧错帧且前后帧跳变显著者，精准归类为 SINGLE_FRAME_RETURN（单帧闪回/残帧）
    if mismatch_frames:
        grp_s = grp_e = mismatch_frames[0]["program_frame"]
        peak = mismatch_frames[0]["mae"]
        src_s = src_e = mismatch_frames[0]["source_frame"]
        for row in mismatch_frames[1:] + [None]:
            if row is not None and row["program_frame"] == grp_e + 1:
                grp_e = row["program_frame"]
                src_e = row["source_frame"]
                peak = max(peak, row["mae"])
            else:
                span_len = grp_e - grp_s + 1
                is_single_flash = False
                if span_len == 1 and 0 < grp_s < total_frames - 1:
                    prev_ok = maes[grp_s - 1] is not None and maes[grp_s - 1] <= max_mae_threshold
                    next_ok = maes[grp_s + 1] is not None and maes[grp_s + 1] <= max_mae_threshold
                    next_delta = mae(prg_buf, grp_s, prg_buf, grp_s + 1)
                    if prev_ok and next_ok and prev_deltas[grp_s] >= 10.0 and next_delta >= 10.0:
                        is_single_flash = True
                findings.append({
                    "code": "SINGLE_FRAME_RETURN" if is_single_flash else "SOURCE_PROGRAM_FRAME_MISMATCH",
                    "start_frame": grp_s,
                    "end_frame": grp_e + 1,
                    "frames": span_len,
                    "source_frame_range": [src_s, src_e],
                    "max_mae": round(peak, 3),
                    "threshold": max_mae_threshold,
                    "basis": (
                        f"第 {grp_s} 帧为孤立异常单帧（源对比 MAE={round(peak, 2)}，前后帧连续而当前帧跳变），确认为单帧闪回/错切残帧。"
                        if is_single_flash else "节目帧与声明来源帧上部画面亮度 MAE 超出阈值。"
                    ),
                })
                if row is not None:
                    grp_s = grp_e = row["program_frame"]
                    src_s = src_e = row["source_frame"]
                    peak = row["mae"]

    for s_f, e_f, src_delta, out_delta, region in verified_duplicate_runs:
        findings.append({
            "code": "DUPLICATE_OR_DROPPED_FRAME",
            "start_frame": s_f,
            "end_frame": e_f,
            "frames": e_f - s_f,
            "source_span_delta": src_delta,
            "program_span_delta": out_delta,
            "motion_loss_tile": region,
            "basis": f"第 {s_f} 到 {e_f-1} 帧相对起点的变化不超过 {freeze_delta_max}，同段原片变化为 {src_delta}，请检查意外冻结。",
        })

    valid_maes = [m for m in maes if m is not None]
    return {
        "schema_version": 1,
        "status": "FAIL" if findings else "PASS",
        "fps": str(rate),
        "total_frames": total_frames,
        "compared_primary_frames": len(valid_maes),
        "excluded_overlay_frames": sum(row["role"] == "overlay" for row in frame_map),
        "top_max_mae": max(valid_maes) if valid_maes else None,
        "slow_motion_windows": retained_motion,
        "fade_transitions_detected": [{"start_frame": a, "end_frame": b} for a, b in fade_runs],
        "findings": findings,
        "limitations": [
            "上部缩放亮度 MAE 可检出错帧、跳帧与相对源静止卡顿，但不等同于逐像素无损校验或人类口型感知。",
        ],
    }


def _severity_and_priority(code: str, evidence: dict[str, Any]) -> tuple[str, str, int]:
    """返回 (severity, status, priority_score)，用于排序而不隐藏任何原始明细。"""
    if code in {
        "SINGLE_FRAME_RETURN", "BLACK_FRAME", "SOURCE_PROGRAM_FRAME_MISMATCH",
        "DUPLICATE_OR_DROPPED_FRAME", "SEGMENT_CONTENT_SYNC_FAILED", "CUT_AV_DESYNC",
        "WORD_SPLIT_CUT", "DIALOGUE_DROWNED_BY_BGM", "DIALOGUE_DROWNED_BY_NARRATION",
        "UNVERIFIED_SPEAKER_NAME_GUESSED", "SUBTITLE_EMPTY_TEXT", "SUBTITLE_OUT_OF_PROGRAM_RANGE",
        "SUBTITLE_INVALID_RANGE", "STALE_EVIDENCE_REJECTED",
    }:
        return "FAIL", "MEASURED_FAIL", 100
    if code == "SHORT_SHOT":
        frames = int(evidence.get("frames") or 12)
        return "FAIL" if frames <= 8 else "WARN", "MEASURED_FAIL" if frames <= 8 else "ADVISORY_WARN", 92 if frames <= 8 else 78
    if code == "SUBTITLE_FLASH_FRAME":
        return "FAIL", "MEASURED_FAIL", 88
    if code == "SUBTITLE_CPS_EXCEEDED":
        cps = float(evidence.get("cps") or 20.0)
        return ("WARN", "ADVISORY_WARN", 82 if cps >= 22.0 else 62)
    if code == "SUBTITLE_LINE_WIDTH_EXCEEDED":
        units = float(evidence.get("max_line_units") or 21.0)
        return ("WARN", "ADVISORY_WARN", 74 if units >= 25.0 else 48)
    if code in {"RAPID_CHANGE", "UNEXPLAINED_FREEZE", "REPEATED_BROLL", "OVERLAPPING_SPEECH", "SUBTITLE_OVERLAP"}:
        return "WARN", "ADVISORY_WARN", 70
    if code in {"SUBTITLE_GAP", "SHORT_MUSIC_CUE", "MISSING_CUT_WHY", "SUBTITLE_CROSSES_CUT_BOUNDARY", "SUBTITLE_TRUNCATED_TRAILING", "SUBTITLE_DUPLICATE_ADJACENT", "SUBTITLE_SAFE_ZONE_COLLISION", "LOW_CONFIDENCE_HOMOPHONE"}:
        return "INFO" if code in {"SUBTITLE_GAP", "SHORT_MUSIC_CUE"} else "WARN", "ADVISORY_WARN", 38 if code in {"SUBTITLE_GAP", "SHORT_MUSIC_CUE"} else 58
    return "INFO", "ADVISORY_WARN", 40


def _merge_adjacent_issues(raw_issues: list[dict[str, Any]], *, merge_window_sec: float = 0.25) -> list[dict[str, Any]]:
    """合并同一位置/相邻同因重复提示，同时完整保留 member_issue_ids 与原始计数。"""
    if not raw_issues:
        return []
    ordered = sorted(raw_issues, key=lambda r: (r["code"], r["program_range_sec"][0], r["program_range_sec"][1]))
    grouped: list[dict[str, Any]] = []
    for item in ordered:
        if (
            grouped
            and grouped[-1]["code"] == item["code"]
            and grouped[-1]["severity"] == item["severity"]
            and item["program_range_sec"][0] <= grouped[-1]["program_range_sec"][1] + merge_window_sec
            and not item.get("suggested_action", {}).get("proposed_patch")
            and not grouped[-1].get("suggested_action", {}).get("proposed_patch")
        ):
            cur = grouped[-1]
            cur["program_range_sec"][1] = max(cur["program_range_sec"][1], item["program_range_sec"][1])
            cur["listening_range_sec"][1] = max(cur["listening_range_sec"][1], item["listening_range_sec"][1])
            cur["merged_count"] += 1
            cur["member_issue_ids"].append(item["issue_id"])
            cur["priority_score"] = max(cur["priority_score"], item["priority_score"])
        else:
            grouped.append({
                **item,
                "program_range_sec": list(item["program_range_sec"]),
                "listening_range_sec": list(item["listening_range_sec"]),
                "merged_count": 1,
                "member_issue_ids": [item["issue_id"]],
            })
    grouped.sort(key=lambda r: (-SEVERITY_RANK.get(r["severity"], 0), -r["priority_score"], r["program_range_sec"][0]))
    return grouped


def measure_picture(job, plan, media, info, candidate_sha256, frame_count):
    """Measure the unaltered primary picture only, on an identical source clock."""
    import chunk_cache
    import json
    from revision_transaction import require_local
    from media_policy import require_isolated
    require_isolated()
    manifest = json.loads(require_local(job.resolve(), "source_manifest.json").read_bytes())
    binding = dict(media_sha256=candidate_sha256, plan_hash=p0.sha256_json(plan), source_sha256=plan["source_hash"])

    def unknown(reason):
        return {**binding, "status":"UNKNOWN", "reason":reason, "findings":[],
                "compared_primary_frames":0, "total_frames":frame_count}

    if manifest.get("sha256") != plan["source_hash"]:
        return unknown("SOURCE_IDENTITY_CHANGED")
    source = chunk_cache.source_path(job, plan)
    rate = Fraction(info["fps_rational"])
    source_rate = (manifest.get("probe") or {}).get("fps_rational")
    if not source_rate or Fraction(source_rate) != rate:
        return unknown("SOURCE_RATE_MAPPING_REQUIRED")
    for row in p0.active_keep_segments(plan):
        spec = row["spec"]
        if (row.get("source") not in (None, "edit", "primary", plan.get("source"))
                or p0.parse_rational(row["target_sec"]) !=
                   p0.parse_rational(spec["out_sec"]) - p0.parse_rational(spec["in_sec"])):
            return unknown("PRIMARY_TRANSFORM_MAPPING_REQUIRED")
    result = compare_source_and_program_frames(
        source, media, plan, fps_rational=rate, total_frames=frame_count,
        timeout=max(90, min(900, int(_program_duration(plan) * 2))))
    if p0.sha256_file(media) != candidate_sha256 or p0.sha256_file(source) != plan["source_hash"]:
        raise ValueError("Source or candidate changed during picture comparison")
    return {**result, **binding}


def _boundaries(plan):
    """Consume the actual evidence stored by command_audit_cuts, in program time."""
    for row in p0.active_keep_segments(plan):
        basis = (row.get("evidence") or {}).get("cut_basis") or {}
        for side, point in (basis.get("boundaries") or {}).items():
            if side not in {"in", "out"} or not isinstance(point, dict):
                continue
            at = _safe_float(row.get("program_in_sec"))
            if side == "out":
                at += _safe_float(row.get("target_sec"))
            yield {**point, "segment_id":row["id"], "side":side, "program_sec":at}


def _binding_errors(label, doc, plan, plan_hash, media_sha256, qa):
    from t19_content_sync import _segment_receipt
    invalid = []
    if not isinstance(doc, dict):
        return invalid
    binding = doc.get("binding") or {}
    if not isinstance(binding, dict):
        return [f"{label}.invalid_binding"]
    for identity in (doc, binding):
        for key in ("candidate_sha256", "media_sha256", "review_sha256"):
            if media_sha256 and identity.get(key) and identity[key] != media_sha256:
                invalid.append(f"{label}.{key} mismatch")
        for key, value in (("source_sha256",plan.get("source_hash")), ("plan_hash",plan_hash),
                           ("plan_sha256", qa.get("plan_file_sha256")),
                           ("source_manifest_sha256", qa.get("source_manifest_sha256"))):
            if value and identity.get(key) and identity[key] != value:
                invalid.append(f"{label}.{key} mismatch")
    if label == "segment_sync" and (binding or doc.get("evidence_sha256")):
        try:
            if doc != _segment_receipt(binding, doc["windows"]):
                invalid.append("segment_sync.invalid_receipt")
        except (KeyError, ValueError, TypeError, AttributeError):
            invalid.append("segment_sync.incomplete_receipt")
    return invalid


def _has_frame_coverage(frame, media_sha256, plan_hash, continuity):
    if not isinstance(frame, dict) or not media_sha256 or frame.get("status") not in {"PASS", "FAIL"}:
        return False
    total = frame.get("total_frames")
    measured = frame.get("compared_primary_frames")
    covered = frame.get("excluded_overlay_frames", 0)
    return (type(total) is int and total > 0 and type(measured) is int and measured > 0
            and type(covered) is int and covered >= 0 and measured + covered == total
            and (continuity or {}).get("total_frames", total) == total
            and frame.get("media_sha256") == media_sha256 and frame.get("plan_hash") == plan_hash)


def _rechecked(item, *, frames, continuity, audio, subtitles, cuts):
    """Missing evidence does not establish recovery."""
    category = item.get("category")
    if category == "audio_sync":
        return audio
    if category == "cut_boundary":
        return cuts
    if category == "visual_continuity":
        return frames
    if category == "transition_logic" or item.get("code") == "SUBTITLE_GAP":
        return continuity
    if category == "subtitle_readability":
        return bool(item.get("target_id") and item["target_id"] in subtitles)
    return False


def _verify_interview_measurements(qa):
    import chunk_cache
    import interview_signals
    from t19_content_sync import SEGMENT_SYNC_VERSION, _segment_receipt

    report = qa["auto_review"]
    sync = qa["segment_content_sync"]
    binding, windows = sync["binding"], sync["windows"]
    spans = [{key: row[key] for key in ("id", "source_in", "program_in", "duration")} for row in windows]
    coverage = report["measurement_coverage"]
    source = report.get("source_sha256")
    if (qa.get("automated_pass") is not True or qa.get("scope") != "complete_candidate"
            or not source or report.get("failed_checks") or report.get("unmeasured_checks")
            or any(v not in {"PASS", "NOT_REQUIRED"} for v in qa["checks"].values())
            or qa["frame_comparison"].get("source_sha256") != source
            or qa["cut_continuity"]["status"] not in {"CLEAR", "REVIEW_REQUIRED"}
            or coverage.get("frames") is not True or coverage.get("continuity") is not True
            or qa["interview_screen_version"] != interview_signals.implementation()
            or qa["subtitle_audit_sha256"] != p0.sha256_file(Path(subtitle_guard.__file__))
            or qa["subtitle_dialogue_audit"]["error_count"] != 0
            or qa["segment_sync_version"] != SEGMENT_SYNC_VERSION or binding["version"] != SEGMENT_SYNC_VERSION
            or binding["candidate_sha256"] != qa["review_sha256"]
            or binding["source_sha256"] != source or binding["plan_sha256"] != qa["plan_file_sha256"]
            or binding["source_manifest_sha256"] != qa["source_manifest_sha256"]
            or type(binding["intentional_silence"]) is not bool
            or (binding["intentional_silence"] and windows)
            or (not binding["intentional_silence"] and
                (not spans or chunk_cache.digest_json(spans) != binding["windows_sha256"]))
            or sync != _segment_receipt(binding, windows) or sync["gate"] != qa["checks"]["segment_content_sync"]
            or report["dimensions"]["dialogue_audio_sync"]["status"] != sync["gate"]):
        raise ValueError("INTERVIEW_EVIDENCE_INCOMPLETE: inconsistent measurements")


def verify_job_editorial_pass(job, qa, *, registered=True):
    """Validate stored technical decisions without decoding media in a text-only process."""
    import json
    from revision_transaction import require_local
    job = Path(job).resolve()
    try:
        plan_file = require_local(job, p0.PLAN_NAME)
        if not plan_file.is_file():
            if qa.get("auto_review") or qa.get("editorial_engine_sha256"):
                raise ValueError("INTERVIEW_EVIDENCE_INCOMPLETE: missing plan")
            return
        plan_bytes = plan_file.read_bytes()
        plan = json.loads(plan_bytes)
        if ((plan.get("workflow") or {}).get("content_profile") != "interview"
                and "auto_review" not in qa and "editorial_engine_sha256" not in qa):
            return
        verify_editorial_pass(qa)
        from interview_signals import verify_burned_captions
        verify_burned_captions(plan, qa)
        manifest = json.loads(require_local(job, "job_manifest.json").read_bytes())
        silent = (manifest.get("studio_task") or {}).get("brief", {}).get("audio_policy") == "intentional_silence"
        source_bytes = require_local(job, "source_manifest.json").read_bytes()
        if (qa["plan_hash"] != p0.sha256_json(plan)
                or qa["plan_file_sha256"] != hashlib.sha256(plan_bytes).hexdigest()
                or qa["source_manifest_sha256"] != hashlib.sha256(source_bytes).hexdigest()
                or qa["auto_review"]["source_sha256"] != plan["source_hash"]
                or json.loads(source_bytes)["sha256"] != plan["source_hash"]
                or qa["segment_content_sync"]["binding"]["intentional_silence"] != silent):
            raise ValueError("INTERVIEW_EVIDENCE_INCOMPLETE: plan, source or scope changed")
        if registered:
            path = require_local(job, "qa/automated.json")
            stage = manifest["stages"]["qa"]
            raw = path.read_bytes()
            if (stage.get("status") != "DONE" or stage["output_hashes"].get(str(path)) != hashlib.sha256(raw).hexdigest()
                    or json.loads(raw) != qa):
                raise ValueError("INTERVIEW_EVIDENCE_INCOMPLETE: unregistered review")
    except (KeyError, TypeError, AttributeError, OSError, RuntimeError) as exc:
        raise ValueError("INTERVIEW_EVIDENCE_INCOMPLETE: cannot verify edition") from exc


def verify_editorial_pass(qa):
    """Reject stale, partial and internally inconsistent positive QA receipts."""
    try:
        _verify_interview_measurements(qa)
    except (KeyError, TypeError, AttributeError, ArithmeticError, OSError) as exc:
        raise ValueError("INTERVIEW_EVIDENCE_INCOMPLETE: measurements missing") from exc
    report = qa.get("auto_review") or {}
    picture = qa.get("frame_comparison") or {}
    cut = qa.get("cut_continuity") or {}
    checks = qa.get("checks") or {}
    media, plan = qa.get("review_sha256"), qa.get("plan_hash")
    if (not media or not plan or report.get("engine_version") != VERSION
            or qa.get("editorial_engine_sha256") != p0.sha256_file(Path(__file__))
            or report.get("status") not in {"PASS", "REVIEW_ADVISORIES"}
            or report.get("media_sha256") != media or report.get("plan_hash") != plan
            or report.get("stale_evidence_errors") or (report.get("counts") or {}).get("fail") != 0
            or cut.get("media_sha256") != media or cut.get("compared_frames") != cut.get("total_frames")
            or any(checks.get(k) != "PASS" for k in ("source_picture","editorial_review","subtitle_dialogue_errors"))
            or checks.get("segment_content_sync") not in {"PASS","NOT_REQUIRED"}
            or picture.get("status") != "PASS" or picture.get("findings")
            or not _has_frame_coverage(picture, media, plan, cut)):
        raise ValueError("INTERVIEW_EVIDENCE_INCOMPLETE: current picture and editorial checks required")


def build_auto_review_report(
    job: Path | None,
    plan: dict[str, Any],
    *,
    media_sha256: str | None = None,
    automated_qa: dict[str, Any] | None = None,
    cut_continuity_doc: dict[str, Any] | None = None,
    subtitle_audit: dict[str, Any] | None = None,
    segment_sync: dict[str, Any] | None = None,
    frame_comparison: dict[str, Any] | None = None,
    cut_audit: dict[str, Any] | None = None,
    previous_report: dict[str, Any] | None = None,
    top_n: int = 8,
) -> dict[str, Any]:
    """汇总并标准化所有自动审片信号，输出带精确时间点、来源区间、依据、建议与防陈旧校验的完整审片报告。"""
    plan_hash = p0.sha256_json(plan)
    duration = _program_duration(plan)
    raw_issues: list[dict[str, Any]] = []
    stale_errors: list[str] = []

    qa = automated_qa if isinstance(automated_qa, dict) else {}
    cc_doc = cut_continuity_doc if isinstance(cut_continuity_doc, dict) else qa.get("cut_continuity")
    sync_doc = segment_sync if isinstance(segment_sync, dict) else qa.get("segment_content_sync")
    if frame_comparison is None:
        frame_comparison = qa.get("frame_comparison")
    for label, doc in (("automated_qa",qa), ("cut_continuity",cc_doc), ("segment_sync",sync_doc),
                       ("picture",frame_comparison), ("cut_audit",cut_audit), ("subtitle",subtitle_audit)):
        stale_errors.extend(_binding_errors(label, doc, plan, plan_hash, media_sha256, qa))
    if job is not None and media_sha256 and isinstance(sync_doc, dict) and sync_doc.get("binding"):
        from t19_content_sync import validate_job_segment_sync, ContentSyncError
        try:
            validate_job_segment_sync(job, plan, media_sha256, sync_doc)
        except (ContentSyncError, ValueError, TypeError, OSError, KeyError, RuntimeError) as exc:
            stale_errors.append("segment_sync.invalid_current_identity: " + type(exc).__name__)
    frames_measured = not stale_errors and _has_frame_coverage(frame_comparison, media_sha256, plan_hash, cc_doc)
    continuity_measured = bool(
        not stale_errors and media_sha256 and isinstance(cc_doc, dict)
        and cc_doc.get("media_sha256") == media_sha256 and cc_doc.get("status") in {"CLEAR","REVIEW_REQUIRED"}
        and type(cc_doc.get("total_frames")) is int and cc_doc["total_frames"] > 0
        and cc_doc.get("compared_frames") == cc_doc["total_frames"])

    for msg in stale_errors:
        sev, st, score = _severity_and_priority("STALE_EVIDENCE_REJECTED", {})
        raw_issues.append({
            "issue_id": _issue_id("STALE_EVIDENCE_REJECTED", msg[:24], 0.0, duration),
            "code": "STALE_EVIDENCE_REJECTED",
            "category": "version_binding",
            "severity": sev,
            "status": st,
            "priority_score": score,
            "program_range_sec": [0.0, duration],
            "source_range_sec": None,
            "listening_range_sec": [0.0, min(duration, 5.0)],
            "evidence": {"mismatch": msg},
            "confidence_basis": "候选媒体或计划哈希不匹配，旧版本证据自动失效，禁止误判通过。",
            "suggested_action": {"action": "rerun_qa_for_current_edition", "detail": "请对当前计划和候选重新渲染并执行技术 QA。"},
        })

    # 2. 剪口与画面连续性（cut_continuity）
    if isinstance(cc_doc, dict) and not stale_errors:
        rate = Fraction(str(cc_doc.get("fps") or "24"))
        for f in cc_doc.get("findings") or []:
            code = str(f.get("code") or "VISUAL_RISK")
            sf = int(f.get("start_frame", 0))
            ef = int(f.get("end_frame", sf + 1))
            t_range = f.get("time_range_sec") or [round(float(Fraction(sf, 1) / rate), 3), round(float(Fraction(ef, 1) / rate), 3)]
            p0_s, p0_e = float(t_range[0]), float(t_range[1])
            src_span = _map_program_span_to_source(plan, p0_s, p0_e)
            sev, st, score = _severity_and_priority(code, f)
            basis = str(f.get("basis") or "")
            if code == "SUBTITLE_GAP":
                basis = basis or f"相邻字幕在帧 [{sf}..{ef}) 存在 {ef - sf} 帧间隔；此为字幕时间边界间隔，不等于画面闪帧。"
            elif code == "SINGLE_FRAME_RETURN":
                basis = basis or f"第 {sf} 帧与前后帧呈 A-B-A 单帧闪回（skip={f.get('skip')}），高度疑似错切残帧。"
            elif code == "SHORT_SHOT":
                basis = basis or f"剪点附近残留 {ef - sf} 帧短镜头（约 {(ef - sf) / float(rate):.3f}s），易造成跳切感。"
            raw_issues.append({
                "issue_id": _issue_id(code, str(f.get("id") or sf), p0_s, p0_e),
                "code": code,
                "category": "subtitle_readability" if code == "SUBTITLE_GAP" else "transition_logic",
                "severity": sev,
                "status": st,
                "priority_score": score,
                "program_range_sec": [round(p0_s, 3), round(p0_e, 3)],
                "source_range_sec": src_span,
                "listening_range_sec": f.get("listening_range_sec") or _listening_window(p0_s, p0_e, duration),
                "evidence": {k: f[k] for k in ("start_frame", "end_frame", "frames", "joins", "skip", "top_deltas", "source_frame_range") if k in f},
                "confidence_basis": basis or "基于解码画面差值与剪点邻域规则实测。",
                "suggested_action": f.get("suggested_fix") or {"action": "inspect_cut_range", "detail": "请结合前后听音区间复核该处剪口。"},
            })

    # 3. 来源-节目逐帧对照（frame_comparison）
    if isinstance(frame_comparison, dict) and not stale_errors:
        rate = Fraction(str(frame_comparison.get("fps") or "24"))
        for f in frame_comparison.get("findings") or []:
            code = str(f.get("code") or "SOURCE_PROGRAM_FRAME_MISMATCH")
            sf = int(f.get("start_frame", 0))
            ef = int(f.get("end_frame", sf + 1))
            p0_s = round(float(Fraction(sf, 1) / rate), 3)
            p0_e = round(float(Fraction(ef, 1) / rate), 3)
            src_span = _map_program_span_to_source(plan, p0_s, p0_e)
            sev, st, score = _severity_and_priority(code, f)
            raw_issues.append({
                "issue_id": _issue_id(code, f"F{sf}", p0_s, p0_e),
                "code": code,
                "category": "visual_continuity",
                "severity": sev,
                "status": st,
                "priority_score": score,
                "program_range_sec": [p0_s, p0_e],
                "source_range_sec": src_span,
                "listening_range_sec": _listening_window(p0_s, p0_e, duration),
                "evidence": {k: f[k] for k in ("start_frame", "end_frame", "frames", "source_frame_range", "max_mae", "threshold") if k in f},
                "confidence_basis": str(f.get("basis") or "节目帧与声明来源帧上部画面亮度 MAE 超出阈值。"),
                "suggested_action": {"action": "rerender_affected_chunk", "detail": "核对对应分块起止帧与来源映射，重新渲染受影响分块。"},
            })

    # 4. 字幕与对白可读性审计（自动附带可执行 replace_subtitle 局部修订建议！）
    sub_doc = subtitle_audit if isinstance(subtitle_audit, dict) else (
        automated_qa.get("subtitle_dialogue_audit") if isinstance(automated_qa, dict) and isinstance(automated_qa.get("subtitle_dialogue_audit"), dict)
        else subtitle_guard.audit_subtitles(job, plan)
    )
    sub_by_id = {
        str(e.get("id")): e for e in plan.get("entities", [])
        if isinstance(e, dict) and e.get("type") == "SUBTITLE" and e.get("id")
    }
    if isinstance(sub_doc, dict):
        for bucket, default_sev in (("errors", "FAIL"), ("warnings", "WARN")):
            for item in sub_doc.get(bucket) or []:
                code = str(item.get("code") or "SUBTITLE_ISSUE")
                sid = str(item.get("id") or "")
                ent = sub_by_id.get(sid)
                p0_s = _safe_float(ent.get("start"), 0.0) if ent else 0.0
                p0_e = _safe_float(ent.get("end"), p0_s) if ent else duration
                dur_sub = max(0.001, p0_e - p0_s)
                ev: dict[str, Any] = {"target_id": sid, "detail": item.get("detail")}
                if ent:
                    txt = str(ent.get("text", ""))
                    ev["cps"] = round(subtitle_guard.effective_char_count(txt) / dur_sub, 2)
                    ev["max_line_units"] = max((subtitle_guard.display_units(ln) for ln in txt.splitlines()), default=0.0)
                    ev["text"] = txt
                sev, st, score = _severity_and_priority(code, ev)
                if default_sev == "FAIL":
                    sev, st, score = "FAIL", "MEASURED_FAIL", max(score, 90)
                action: dict[str, Any] = {"action": "edit_subtitle", "detail": str(item.get("detail") or "核对字幕文本与时间")}
                if ent and item.get("suggested_text") and item["suggested_text"] != ent.get("text"):
                    action = {
                        "action": "reflow_subtitle",
                        "detail": f"对 {sid} 执行确定性双行断行以降低单行阅读宽度",
                        "proposed_patch": {
                            "op": "replace_subtitle",
                            "subtitle_id": sid,
                            "text": item["suggested_text"],
                        },
                    }
                elif ent and code == "SUBTITLE_CPS_EXCEEDED":
                    action["detail"] = f"字幕 {sid} 阅读速度达 {ev.get('cps')} 字/秒，建议精简措辞或微调显示时长（不超剪口）。"
                raw_issues.append({
                    "issue_id": _issue_id(code, sid, p0_s, p0_e),
                    "code": code,
                    "category": "subtitle_readability",
                    "severity": sev,
                    "status": st,
                    "priority_score": score,
                    "target_id": sid or None,
                    "program_range_sec": [round(p0_s, 3), round(p0_e, 3)],
                    "source_range_sec": _map_program_span_to_source(plan, p0_s, p0_e) if ent else None,
                    "listening_range_sec": _listening_window(p0_s, p0_e, duration),
                    "evidence": ev,
                    "confidence_basis": "基于字幕文本字符数、视觉行宽和显示时长确定性计算；实际观感字号与遮挡需人工观看确认。",
                    "suggested_action": action,
                })

    # 5. 分段音画同步（segment_sync）
    dialogue_sync_status = "UNKNOWN"
    if isinstance(sync_doc, dict) and not stale_errors:
        gate = sync_doc.get("gate") or sync_doc.get("status")
        aud_block = sync_doc.get("audio_event_sync") or {}
        from t19_content_sync import summarize_segment_sync_evidence
        observed = summarize_segment_sync_evidence({"windows":sync_doc.get("windows") or []})["audio_event_sync"]
        failures = aud_block.get("failures") or observed.get("failures") or []
        if "FAIL" in (gate, aud_block.get("status"), observed["status"]) or failures:
            dialogue_sync_status = "FAIL"
            for fail_row in (failures or [{"reason":"segment check failed, exact range unknown", "duration":duration}]):
                p0_s = _safe_float(fail_row.get("program_sec", fail_row.get("program_in")))
                match = next((w for w in sync_doc.get("windows", [])
                              if w.get("id") == fail_row.get("id") and _safe_float(w.get("program_in")) == p0_s), {})
                dur_w = _safe_float(fail_row.get("duration", match.get("duration")), 2.0)
                p0_e = round(p0_s + dur_w, 3)
                sev, st, score = _severity_and_priority("CUT_AV_DESYNC", fail_row)
                raw_issues.append({
                    "issue_id": _issue_id("CUT_AV_DESYNC", str(fail_row.get("id") or p0_s), p0_s, p0_e),
                    "code": "CUT_AV_DESYNC",
                    "category": "audio_sync",
                    "severity": sev,
                    "status": st,
                    "priority_score": score,
                    "program_range_sec": [round(p0_s, 3), p0_e],
                    "source_range_sec": _map_program_span_to_source(plan, p0_s, p0_e),
                    "listening_range_sec": _listening_window(p0_s, p0_e, duration),
                    "evidence": {k: fail_row[k] for k in ("id", "lag_ms", "correlation", "corr", "reason") if k in fail_row},
                    "confidence_basis": "基于原片与成片对应窗口的音频互相关实测偏移。",
                    "suggested_action": {"action": "rebuild_audio_master_and_remux", "detail": "重新核对音频采样边界并重封装对应候选，严禁放行偏移成片。"},
                })

        elif (gate == "PASS" and observed["status"] == "PASS" and aud_block.get("status") == "PASS"
              and media_sha256 and (sync_doc.get("binding") or {}).get("candidate_sha256") == media_sha256):
            dialogue_sync_status = "PASS"
        elif gate == "NOT_REQUIRED" and (sync_doc.get("binding") or {}).get("intentional_silence") is True:
            dialogue_sync_status = "NOT_REQUIRED"

    cuts = list(_boundaries(plan))
    if not cuts and isinstance(cut_audit, dict):
        cuts = [c for c in cut_audit.get("checks", []) if isinstance(c, dict)]
    if not stale_errors:
        for chk in cuts:
            if not chk.get("continuous_source") and (chk.get("inside_spoken_word") or chk.get("safe") is False):
                p0_s = _safe_float(chk.get("program_sec", chk.get("at", 0.0)))
                sev, st, score = _severity_and_priority("WORD_SPLIT_CUT", chk)
                raw_issues.append({
                    "issue_id": _issue_id("WORD_SPLIT_CUT", str(chk.get("segment_id") or p0_s), p0_s, p0_s + 0.1),
                    "code": "WORD_SPLIT_CUT",
                    "category": "cut_boundary",
                    "severity": sev,
                    "status": st,
                    "priority_score": score,
                    "target_id": chk.get("segment_id"),
                    "program_range_sec": [round(p0_s, 3), round(p0_s + 0.1, 3)],
                    "source_range_sec": _map_program_span_to_source(plan, p0_s, p0_s + 0.1),
                    "listening_range_sec": _listening_window(p0_s, p0_s + 0.1, duration),
                    "evidence": chk,
                    "confidence_basis": "逐词时间边界显示剪口落在正在发音的词语内部。",
                    "suggested_action": {"action": "shift_cut_boundary", "detail": "将剪口前移或后移到词间气口/停顿处，避免截断发言。"},
                })

    grouped = _merge_adjacent_issues(raw_issues)
    top_priority = grouped[:top_n]
    fail_count = sum(1 for r in raw_issues if r["severity"] == "FAIL")
    warn_count = sum(1 for r in raw_issues if r["severity"] == "WARN")
    info_count = sum(1 for r in raw_issues if r["severity"] == "INFO")

    # 7. 若传入返工前报告，自动生成解决/仍待办闭环对照
    resolution_diff = None
    if isinstance(previous_report, dict) and isinstance(previous_report.get("raw_issues"), list):
        def _sig(item: dict[str, Any]) -> tuple[str, str]:
            tid = str(item.get("target_id") or "")
            if tid:
                return (str(item.get("code")), tid)
            rng = item.get("program_range_sec") or [0.0, 0.0]
            return (str(item.get("code")), f"{round(float(rng[0]), 1)}..{round(float(rng[1]), 1)}")

        prev_map = {_sig(x): x for x in previous_report["raw_issues"]}
        cur_map = {_sig(x): x for x in raw_issues}
        def rechecked(issue):
            return not stale_errors and _rechecked(
                issue, frames=frames_measured, continuity=continuity_measured,
                audio=dialogue_sync_status in {"PASS","FAIL"},
                subtitles=set(sub_by_id) if isinstance(sub_doc,dict) and "errors" in sub_doc and "warnings" in sub_doc else set(),
                cuts=bool(cuts) and all("safe" in ch for ch in cuts))
        absent = sorted(set(prev_map) - set(cur_map))
        resolved = [
            {"issue_id": prev_map[k]["issue_id"], "code": k[0], "target": k[1], "status": "RESOLVED"}
            for k in absent if rechecked(prev_map[k])
        ]
        unverified = [
            {"issue_id": prev_map[k]["issue_id"], "code": k[0], "target": k[1], "status": "NOT_RECHECKED"}
            for k in absent if not rechecked(prev_map[k])
        ]
        remaining = [
            {"issue_id": cur_map[k]["issue_id"], "code": k[0], "target": k[1], "severity": cur_map[k]["severity"], "status": "OPEN"}
            for k in sorted(set(prev_map) & set(cur_map))
        ]
        introduced = [
            {"issue_id": cur_map[k]["issue_id"], "code": k[0], "target": k[1], "severity": cur_map[k]["severity"], "status": "NEW"}
            for k in sorted(set(cur_map) - set(prev_map))
        ]
        resolution_diff = {
            "previous_plan_hash": previous_report.get("plan_hash"),
            "current_plan_hash": plan_hash,
            "resolved_count": len(resolved),
            "remaining_count": len(remaining),
            "new_count": len(introduced),
            "resolved": resolved,
            "unverified_count":len(unverified),
            "unverified":unverified,
            "remaining": remaining,
            "new": introduced,
        }

    visual_fail = any(r["category"] in {"transition_logic","visual_continuity","cut_boundary"}
                      and r["severity"] == "FAIL" for r in raw_issues)
    visual_note = any(r["category"] in {"transition_logic","visual_continuity"} for r in raw_issues)
    trans_status = ("FAIL" if visual_fail else "UNKNOWN" if not continuity_measured or not frames_measured
                    else "PASS_WITH_ADVISORIES" if visual_note else "PASS")
    technical = qa.get("checks") or {}
    failed_checks = [k for k, value in technical.items() if value == "FAIL"]
    unmeasured = [k for k, value in technical.items() if value not in ("PASS","FAIL","NOT_REQUIRED")]
    failed = (fail_count > 0 or failed_checks or qa.get("automated_pass") is False
              or (frame_comparison or {}).get("status") == "FAIL")
    incomplete = (trans_status == "UNKNOWN" or dialogue_sync_status == "UNKNOWN"
                  or unmeasured or (resolution_diff or {}).get("unverified_count"))
    if failed:
        status = "FAIL"
    elif incomplete:
        status = "PARTIAL_TEXT_ONLY" if not (cc_doc or sync_doc or frame_comparison or media_sha256) else "UNKNOWN"
    else:
        status = "REVIEW_ADVISORIES" if warn_count + info_count else "PASS"

    return {
        "schema_version": 1,
        "engine_version": VERSION,
        "plan_hash": plan_hash,
        "media_sha256": media_sha256,
        "program_duration_sec": duration,
        "source_sha256":plan.get("source_hash"),
        "status": status,
        "failed_checks": failed_checks,
        "unmeasured_checks": unmeasured,
        "measurement_coverage": {"frames":frames_measured, "continuity":continuity_measured, "word_edges":len(cuts)},
        "stale_evidence_errors": stale_errors,
        "counts": {
            "raw_total": len(raw_issues),
            "grouped_total": len(grouped),
            "fail": fail_count,
            "warn": warn_count,
            "info": info_count,
        },
        "dimensions": {
            "dialogue_audio_sync": {
                "status": dialogue_sync_status,
                "basis": "仅依据声明区间内原片与成片音频互相关测量；缺失实测保持 UNKNOWN。",
            },
            "transition_logic": {
                "status": trans_status,
                "basis": "综合剪口画面差值、来源-节目帧对照与词边界检查；1 帧字幕空洞单独归类不混同画面闪帧。",
            },
            "human_lipsync": {
                "status": "HUMAN_REQUIRED",
                "basis": "自动信号相关不替代真实人类唇形与口型自然度确认。",
            },
            "subjective_audio_aesthetics": {
                "status": "HUMAN_REQUIRED",
                "basis": "对白情绪张力、音乐留白美感与剪辑节奏自然度须人工连续看听。",
            },
        },
        "top_priority_issues": top_priority,
        "grouped_issues": grouped,
        "raw_issues": raw_issues,
        "resolution_diff": resolution_diff,
        "normal_controls_preserved": {
            "continuous_source_motion_count": len((cc_doc or {}).get("continuous_motion_observations") or []),
            "deliberate_transitions_count": len((cc_doc or {}).get("deliberate_transitions") or []),
            "fade_transitions_count": len((frame_comparison or {}).get("fade_transitions_detected") or []),
        },
    }
