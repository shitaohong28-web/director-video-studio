"""Offline, advisory cut screening on supplied frame statistics only.

Frame f is the first frame after the boundary f.  All reported ranges are
zero-based [start_frame, end_frame).  A cue covers the frames whose presentation
timestamps lie in [start, end).  This is independent of edit-plan rounding.
"""
from bisect import bisect_left, bisect_right
from fractions import Fraction
from math import ceil, isfinite
import re


_HIGH = 24
_SIMILAR = 8
_PEAK_RATIO = 2
_SHORT = Fraction(1, 2)
_RAPID_STEP = Fraction(1, 10)
_MAX_GAP = 3


def _rate(fps):
    if isinstance(fps, str) and re.fullmatch(r"[0-9]+(?:/[0-9]+)?", fps):
        try:
            fps = Fraction(fps)
        except ZeroDivisionError as exc:
            raise ValueError("fps denominator must be positive") from exc
    if not isinstance(fps, Fraction) or fps <= 0:
        raise ValueError("fps must be a positive Fraction or rational string")
    return fps


def _number(value, field):
    if (type(value) not in (int, float, Fraction) or value < 0
            or (type(value) is float and not isfinite(value))):
        raise ValueError(f"{field} must be a finite nonnegative number")
    return value


def _delta(row, field):
    value = _number(row.get(field), field)
    if value > 255:
        raise ValueError(f"{field} exceeds the RGB range")
    return float(value)


def _validate(total, joins, changes, cues):
    if type(total) is not int or total < 1:
        raise ValueError("total_frames must be a positive integer")
    for name, rows in (("joins", joins), ("changes", changes), ("cues", cues)):
        if not isinstance(rows, (tuple, list)):
            raise ValueError(f"{name} must be a list or tuple")
    previous = 0
    for f in joins:
        if type(f) is not int or not previous < f < total:
            raise ValueError("joins must be increasing interior frame indices")
        previous = f
    if len(changes) != total - 1:
        raise ValueError("changes must cover every boundary from 1 to N-1")
    top = [0.0]
    for f, row in enumerate(changes, 1):
        if not isinstance(row, dict) or type(row.get("f")) is not int or row["f"] != f:
            raise ValueError(f"expected change for frame {f}")
        top.append(_delta(row, "top"))
        _delta(row, "low")
        if "skip" in row:
            _delta(row, "skip")
    return top


def _visual_events(top, changes, rate):
    """Separate isolated peaks from runs, preserving measured A-B-A returns."""
    hits = [f for f, value in enumerate(top) if value >= _HIGH]
    cuts, bursts = set(), []
    step = max(1, int(rate * _RAPID_STEP))
    # Check isolated two-hit runs before clustering nearby peaks. A real
    # edit two frames away must not swallow an otherwise measured return.
    # skip at f+1 compares frame f+1 with f-1. A long alternating sequence
    # stays one ambiguous burst even when each skip is small.
    returns = [f for f in hits if f + 1 < len(top) and top[f + 1] >= _HIGH
               and top[f - 1] < _HIGH and (f + 2 == len(top) or top[f + 2] < _HIGH)
               and changes[f].get("skip", 256) <= _SIMILAR]
    return_set = set(returns)
    i = 0
    while i < len(hits):
        if hits[i] in return_set:
            cuts.update(hits[i:i + 2])
            i += 2
            continue
        j = i + 1
        while j < len(hits) and hits[j] not in return_set and hits[j] - hits[j - 1] <= step:
            j += 1
        group = hits[i:j]
        i = j
        if len(group) >= 3 or (len(group) == 2 and group[1] == group[0] + 1):
            bursts.append((group[0], group[-1] + 1, len(group)))
        else:
            for f in group:
                neighbor = max(top[f - 1], top[f + 1] if f + 1 < len(top) else 0)
                if top[f] >= _PEAK_RATIO * neighbor:
                    cuts.add(f)
    return sorted(cuts), bursts, returns


def _subtitle_gaps(cues, rate, total):
    # Merge overlapping visible intervals. A positive time gap can cover zero
    # presentation timestamps. A zero-frame cue cannot fill an existing hole.
    previous_start = covered = None
    for index, cue in enumerate(cues):
        if not isinstance(cue, dict):
            raise ValueError(f"cue {index} must be a dictionary")
        start, end = (Fraction(str(_number(cue.get(key), key))) for key in ("start", "end"))
        if end <= start or end * rate > total:
            raise ValueError(f"cue {index} must have positive duration inside the timeline")
        if previous_start is not None and start < previous_start:
            raise ValueError("cues must be in start-time order")
        previous_start = start
        first, stop = ceil(start * rate), ceil(end * rate)
        if first == stop:
            continue
        if covered is not None and 1 <= first - covered <= _MAX_GAP:
            yield {"code": "SUBTITLE_GAP", "start_frame": covered, "end_frame": first,
                   "frames": first - covered}
        covered = max(covered or 0, stop)


def _normalize_source_frame(entry):
    if isinstance(entry, int):
        return {"source_id": "primary", "source_frame": entry, "role": "primary"}
    if isinstance(entry, dict) and isinstance(entry.get("source_frame"), int):
        return {
            "source_id": str(entry.get("source_id") or "primary"),
            "source_frame": entry["source_frame"],
            "role": str(entry.get("role") or "primary"),
        }
    return None


def _is_continuous_same_source(source_frames, first, stop, affected_joins):
    """若 [first-1, stop) 全程落在同一主源连续递增帧且无内部剪点，则证明属于单镜头内连续运动而非误切。"""
    if not source_frames or len(source_frames) < stop or first < 1:
        return None
    if any(first <= j < stop for j in affected_joins):
        return None
    span = [_normalize_source_frame(source_frames[i]) for i in range(first - 1, stop)]
    if any(item is None for item in span):
        return None
    src_id = span[0]["source_id"]
    if any(item["source_id"] != src_id or item["role"] != "primary" for item in span):
        return None
    for a, b in zip(span, span[1:]):
        if b["source_frame"] != a["source_frame"] + 1:
            return None
    return {
        "source_id": src_id,
        "source_frame_start": span[0]["source_frame"],
        "source_frame_end": span[-1]["source_frame"],
    }


def _enrich_finding(finding, rate, total_frames, source_frames=None):
    """补充时间范围、前后听音复核区间、源帧参考与可行修改建议，不删改原有字段。"""
    s_f = int(finding["start_frame"])
    e_f = int(finding["end_frame"])
    s_sec = round(float(Fraction(s_f, 1) / rate), 3)
    e_sec = round(float(Fraction(e_f, 1) / rate), 3)
    dur_sec = round(float(Fraction(total_frames, 1) / rate), 3)
    finding.setdefault("time_range_sec", [s_sec, e_sec])
    finding.setdefault("listening_range_sec", [round(max(0.0, s_sec - 1.5), 3), round(min(dur_sec, e_sec + 1.5), 3)])
    if source_frames and 0 <= s_f < len(source_frames):
        sf0 = _normalize_source_frame(source_frames[s_f])
        sf1 = _normalize_source_frame(source_frames[min(e_f - 1, len(source_frames) - 1)]) if e_f > s_f else sf0
        if sf0 and sf1:
            finding.setdefault("source_frame_range", [sf0["source_frame"], sf1["source_frame"]])
    code = finding.get("code")
    if "suggested_fix" not in finding:
        if code == "SHORT_SHOT":
            finding["suggested_fix"] = {"action": "trim_residual_shot", "detail": f"检查并裁除 [{s_f}..{e_f}) 共 {e_f - s_f} 帧的过短残留镜头，或将其并入相邻镜次"}
        elif code == "SINGLE_FRAME_RETURN":
            finding["suggested_fix"] = {"action": "remove_single_frame_flash", "detail": f"裁除第 {s_f} 帧单帧闪回/错切，或后移/前移 1 帧对齐真实镜头边界"}
        elif code == "RAPID_CHANGE":
            finding["suggested_fix"] = {"action": "inspect_rapid_cut_or_motion", "detail": f"核对 [{s_f}..{e_f}) 附近是否为意外闪切/跳帧；若为单镜头快速运动请提供来源帧映射"}
        elif code == "SUBTITLE_GAP":
            finding["suggested_fix"] = {"action": "extend_subtitle_boundary", "detail": f"将相邻字幕边界微调对齐以消除 [{s_f}..{e_f}) 间的 {e_f - s_f} 帧闪烁空洞"}
        elif code == "BLACK_FRAME":
            finding["suggested_fix"] = {"action": "trim_or_replace_black_frames", "detail": f"检查 [{s_f}..{e_f}) 意外黑场/黑帧，裁除黑帧或补齐有效画面"}
        elif code == "REPEATED_BROLL":
            finding["suggested_fix"] = {"action": "replace_repeated_broll", "detail": "替换为未复用过的补充镜头区间，避免同画面机械重复"}
        elif code == "UNEXPLAINED_FREEZE":
            finding["suggested_fix"] = {"action": "document_or_trim_freeze", "detail": "为定格镜头补充明确叙事/视觉理由(cut_why)，否则移除无意义定格"}
        elif code == "MISSING_CUT_WHY":
            finding["suggested_fix"] = {"action": "document_cut_why", "detail": "补充该剪点的叙事或视觉切换理由(cut_why)"}
        elif code == "SHORT_MUSIC_CUE":
            finding["suggested_fix"] = {"action": "smooth_music_transition", "detail": "检查过短纯音乐/环境声切片，考虑平滑淡入淡出或并入前后语义段"}
    return finding


def evaluate(
    total_frames,
    fps,
    joins,
    changes,
    cues=(),
    *,
    source_frames=None,
    black_frames=None,
    cut_context=None,
    broll_items=None,
    music_spans=None,
    include_advisory_details=None,
):
    """Return a JSON-safe screening report without changing any approval state.

    fps is a Fraction or exact integer/ratio string. joins are strictly
    increasing interior frame indices. Each changes row contains f, top and
    low (mean RGB differences from f-1), optionally skip (difference from
    f-2). Subtitle start/end values are seconds, ordered by start time.
    Optional source_frames / black_frames / cut_context / broll_items / music_spans
    enable source-aware false-positive suppression and richer editorial screening.
    """
    rate = _rate(fps)
    top = _validate(total_frames, joins, changes, cues)
    extended_mode = (
        bool(include_advisory_details)
        if include_advisory_details is not None
        else any(x is not None for x in (source_frames, black_frames, cut_context, broll_items, music_spans))
    )
    cuts, bursts, returns = _visual_events(top, changes, rate)
    findings = list(_subtitle_gaps(cues, rate, total_frames))
    window = int(_SHORT * rate)
    join_set = set(joins)
    burst_joins = set()
    continuous_motion_observations = []
    deliberate_transitions = []

    def nearby(first, last):
        return list(joins[bisect_left(joins, first - window):bisect_right(joins, last + window)])

    for first, stop, count in bursts:
        affected = nearby(first, stop - 1)
        if affected:
            cont = _is_continuous_same_source(source_frames, first, stop, affected)
            if cont is not None:
                # 来源帧严格连续且无内部剪点：保留全部像素实测证据，不再误报 RAPID_CHANGE
                continuous_motion_observations.append({
                    "code": "CONTINUOUS_SOURCE_MOTION",
                    "start_frame": first,
                    "end_frame": stop,
                    "high_deltas": count,
                    "joins": affected,
                    "top_deltas": [round(float(top[f]), 3) for f in range(first, min(stop, len(top)))],
                    "time_range_sec": [round(float(Fraction(first, 1) / rate), 3), round(float(Fraction(stop, 1) / rate), 3)],
                    **cont,
                    "basis": "来源帧严格逐帧连续且区间内无剪点，判定为单镜头内真实运动，保留像素差值证据并消除 RAPID_CHANGE 误报",
                })
                continue
            burst_joins.update(f for f in affected if first <= f < stop)
            item = {"code": "RAPID_CHANGE", "start_frame": first,
                    "end_frame": stop, "high_deltas": count, "joins": affected}
            if extended_mode:
                item["top_deltas"] = [round(float(top[f]), 3) for f in range(first, min(stop, len(top)))]
            findings.append(item)
    for f in returns:
        affected = nearby(f, f + 1)
        if affected:
            findings.append({"code": "SINGLE_FRAME_RETURN", "start_frame": f,
                             "end_frame": f + 1, "frames": 1, "joins": affected,
                             "skip": float(changes[f]["skip"])})

    # Program edges alone do not prove a residual shot. Report each short
    # interval only once, even when both of its edges are external joins.
    return_set = set(returns)
    for left, right in zip(cuts, cuts[1:]):
        affected = [f for f in (left, right) if f in join_set]
        if affected and right - left <= window and left not in return_set:
            findings.append({"code": "SHORT_SHOT", "start_frame": left,
                             "end_frame": right, "frames": right - left, "joins": affected})

    # 意外黑帧检测（来自显式 black_frames 参数或 changes 中的 luma_mean/is_black）
    detected_black = set()
    if black_frames:
        for bf in black_frames:
            if isinstance(bf, int) and 0 <= bf < total_frames:
                detected_black.add(bf)
    for row in changes:
        if row.get("is_black") is True or (isinstance(row.get("luma_mean"), (int, float)) and float(row["luma_mean"]) <= 8.0):
            detected_black.add(int(row["f"]))
    if detected_black:
        sorted_black = sorted(detected_black)
        run_s = run_e = sorted_black[0]
        for bf in sorted_black[1:] + [None]:
            if bf is not None and bf == run_e + 1:
                run_e = bf
            else:
                findings.append({
                    "code": "BLACK_FRAME",
                    "start_frame": run_s,
                    "end_frame": run_e + 1,
                    "frames": run_e - run_s + 1,
                    "joins": nearby(run_s, run_e),
                    "basis": "平均亮度 <= 8.0/255 或显式标记黑帧",
                })
                if bf is not None:
                    run_s = run_e = bf

    # B-roll 重复使用、有意定格/叠化与无理由定格筛查
    if isinstance(broll_items, (list, tuple)):
        seen_ranges = []
        for idx, item in enumerate(broll_items):
            if not isinstance(item, dict):
                continue
            bid = str(item.get("id") or f"BROLL_{idx + 1}")
            eff = str(item.get("effect") or "").lower()
            s_sec = float(Fraction(str(item.get("start", 0))))
            e_sec = float(Fraction(str(item.get("end", s_sec))))
            s_f = max(0, min(total_frames - 1, int(round(s_sec * float(rate)))))
            e_f = max(s_f + 1, min(total_frames, int(round(e_sec * float(rate)))))
            why = str(item.get("cut_why") or item.get("reason") or "").strip()
            if eff == "freeze":
                if why:
                    deliberate_transitions.append({"id": bid, "effect": "freeze", "start_frame": s_f, "end_frame": e_f, "cut_why": why})
                else:
                    findings.append({"code": "UNEXPLAINED_FREEZE", "id": bid, "start_frame": s_f, "end_frame": e_f, "frames": e_f - s_f, "basis": "定格画面缺少叙事或节奏理由(cut_why)"})
            elif eff == "dissolve":
                deliberate_transitions.append({"id": bid, "effect": "dissolve", "start_frame": s_f, "end_frame": e_f, "cut_why": why or "declared dissolve transition"})
            src_key = str(item.get("source") or "").strip()
            if src_key and eff not in {"freeze", "dissolve"}:
                in_s = float(item.get("in_sec", 0.0))
                out_s = float(item.get("out_sec", in_s + max(0.0, e_sec - s_sec)))
                for prev_id, prev_src, p_in, p_out in seen_ranges:
                    if prev_src == src_key and min(out_s, p_out) - max(in_s, p_in) > 0.25:
                        findings.append({
                            "code": "REPEATED_BROLL",
                            "id": f"{prev_id}<->{bid}",
                            "start_frame": s_f,
                            "end_frame": e_f,
                            "frames": e_f - s_f,
                            "source": src_key,
                            "basis": f"补充画面 {bid} 与 {prev_id} 复用了同一素材的重叠区间 [{max(in_s, p_in):.2f}..{min(out_s, p_out):.2f}]s",
                        })
                        break
                seen_ranges.append((bid, src_key, in_s, out_s))

    # 剪辑理由完整性检查（当调用方传入 cut_context 时）
    if isinstance(cut_context, (list, tuple)):
        for row in cut_context:
            if not isinstance(row, dict):
                continue
            f_idx = row.get("frame")
            if isinstance(f_idx, int) and 0 < f_idx < total_frames and not str(row.get("cut_why") or "").strip():
                findings.append({
                    "code": "MISSING_CUT_WHY",
                    "start_frame": f_idx,
                    "end_frame": min(total_frames, f_idx + 1),
                    "frames": 1,
                    "joins": [f_idx] if f_idx in join_set else [],
                    "basis": "剪点缺少 cut_why 叙事或视觉理由声明",
                })

    # 纯音乐短切片检查
    if isinstance(music_spans, (list, tuple)):
        for idx, span in enumerate(music_spans):
            if not isinstance(span, dict):
                continue
            ms = float(Fraction(str(span.get("start", 0))))
            me = float(Fraction(str(span.get("end", ms))))
            if 0 < me - ms < 1.0:
                s_f = max(0, min(total_frames - 1, int(round(ms * float(rate)))))
                e_f = max(s_f + 1, min(total_frames, int(round(me * float(rate)))))
                findings.append({
                    "code": "SHORT_MUSIC_CUE",
                    "id": f"MUSIC_{idx + 1}",
                    "start_frame": s_f,
                    "end_frame": e_f,
                    "frames": e_f - s_f,
                    "basis": f"过短纯音乐片段 ({me - ms:.2f}s < 1.0s)，可能造成听感突兀",
                })

    if extended_mode:
        for finding in findings:
            _enrich_finding(finding, rate, total_frames, source_frames=source_frames)

    summaries = []
    for f in joins:
        before, after = bisect_left(cuts, f), bisect_right(cuts, f)
        left = cuts[before - 1] if before else 0
        right = cuts[after] if after < len(cuts) else total_frames
        if f in burst_joins:
            kind = "RAPID_CHANGE"
        elif before < after:
            kind = "HARD_CUT"
        elif top[f] <= _SIMILAR:
            kind = "NO_VISUAL_CUT"
        else:
            kind = "UNCERTAIN"
        entry = {"f": f, "kind": kind, "top": top[f],
                 "low": float(changes[f - 1]["low"]),
                 "before_frames": f - left, "after_frames": right - f}
        if extended_mode:
            entry["time_sec"] = round(float(Fraction(f, 1) / rate), 3)
            if source_frames and 0 <= f < len(source_frames):
                sf_prev = _normalize_source_frame(source_frames[f - 1])
                sf_cur = _normalize_source_frame(source_frames[f])
                if sf_prev and sf_cur:
                    entry["source_frame_before"] = sf_prev["source_frame"]
                    entry["source_frame_after"] = sf_cur["source_frame"]
        summaries.append(entry)

    findings.sort(key=lambda row: (row["start_frame"], row["code"]))
    return {
        "status": "REVIEW_REQUIRED" if findings else "CLEAR",
        "total_frames": total_frames, "fps": str(rate), "joins": summaries, "findings": findings,
        "continuous_motion_observations": continuous_motion_observations,
        "deliberate_transitions": deliberate_transitions,
        "thresholds": {"high_top": _HIGH, "similar_max": _SIMILAR, "peak_ratio": _PEAK_RATIO,
                       "short_and_nearby_frames": window,
                       "rapid_step_frames": max(1, int(rate * _RAPID_STEP)),
                       "subtitle_gap_frames": [1, _MAX_GAP],
                       "black_frame_luma_max": 8.0},
        "scope": "零基帧，区间左闭右开。画面提示限剪点附近，字幕按全片各帧起始时刻计算；已提供来源帧时区分单镜头内连续运动与异源闪切。",
        "limitations": [
            "前后帧数按最近识别出的硬切或片头片尾估算。连续大差值可能源于运动，不能逐帧认定换镜。",
            "仅上部画面差值用于判断切换，下部差值仅供参考。字幕仅检查给定时间段间的短空洞。",
            "CLEAR 仅表示未触发这些提示，不能替代独立审片、人工连续观看、音画同步核验或最终批准。",
        ],
        "human_perception_limits": [
            "自动筛查无法判断人物微表情、眼神情绪、构图审美平衡与音乐情绪张力，仍需人工连续观看确认。"
        ],
    }
