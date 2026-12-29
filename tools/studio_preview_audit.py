"""Offline, reproducible technical screening of material previews only.

Keep numeric observations local. No decoded frames or PCM enter a report,
and no result here can grant material approval, a native review or FINAL.
"""
from __future__ import annotations

from fractions import Fraction as F
import math

import cut_continuity
import editorial_auto_review as engine
import video_workflow as wf

LEGACY = "material-preview-v2"
VERSION = "material-preview-v3"
WIDTH, HEIGHT, TOP = 32, 18, 13
RATE, STEP = 8000, 2000


def frame_trace(raw, frames):
    """Reduce each decoded frame to mean upper luma and three frame differences."""
    size, split = WIDTH * HEIGHT, WIDTH * TOP
    if len(raw) != frames * size:
        raise ValueError("预览画面逐帧解码不完整。")
    def delta(a, b):
        return round(1000 * sum(abs(x-y) for x,y in zip(a,b)) / len(a))

    buf, prev, older, rows = memoryview(raw), None, None, []
    for i in range(frames):
        current = buf[i*size:(i+1)*size]
        rows.append([round(1000 * sum(current[:split]) / split),
                     delta(current[:split], prev[:split]) if prev is not None else None,
                     delta(current[split:], prev[split:]) if prev is not None else None,
                     delta(current[:split], older[:split]) if older is not None else None])
        older, prev = prev, current
    return dict(width=WIDTH, height=HEIGHT, top_rows=TOP, units="luma_x1000", rows=rows)


def _continuity(trace, runs, plan, fps, frames, identity):
    rows = trace["rows"]
    if (trace != dict(width=WIDTH, height=HEIGHT, top_rows=TOP, units="luma_x1000", rows=rows)
            or len(rows) != frames):
        raise ValueError("逐帧亮度证据不完整。")
    changes, dark = [], []
    for i, row in enumerate(rows):
        if (len(row) != 4 or any((type(x) is not int or not 0 <= x <= 255000) if i >= first else x is not None
                                for x, first in zip(row, (0,1,1,2)))):
            raise ValueError("逐帧亮度数值无效。")
        if row[0] <= 8000:
            if dark and dark[-1][1] == i:
                dark[-1][1] += 1
            else:
                dark.append([i,i+1])
        if i:
            diff = dict(f=i, top=row[1]/1000, low=row[2]/1000)
            if i >= 2:
                diff["skip"] = row[3]/1000
            changes.append(diff)
    cues = sorted((dict(start=F(str(e["start"])), end=min(frames/fps,F(str(e["end"]))))
                   for e in plan["entities"] if e["type"] == "SUBTITLE"), key=lambda c:c["start"])
    screen = cut_continuity.evaluate(frames, fps, [r["program_frame"] for r in runs[1:]], changes, cues)
    # Low thumbnail luma alone is not proof of an accidental blackout. Source
    # substitutions and lost motion are independently checked at 128 x 44.
    for a,b in dark:
        screen["findings"].append(dict(code="LOW_PREVIEW_LUMA", start_frame=a, end_frame=b, frames=b-a,
                                       basis="上部缩略图平均亮度不高于 8/255，核对原片是否也有暗场。"))
    if screen["findings"]:
        screen["status"] = "REVIEW_REQUIRED"
    return {**screen, **identity, "compared_frames":frames}


def _audio_spans(runs, fps):
    """Contiguous program sample clock, split at each independent source seek."""
    for r in runs:
        p = r["program_frame"]
        first = round(p * RATE / fps)
        stop = round((p + r["out_frame"] - r["in_frame"]) * RATE / fps)
        yield first, stop, round(r["in_frame"] * RATE / fps)


def _level(block):
    if not block:
        return None
    if any(not math.isfinite(x) for x in block):
        raise ValueError("音量测量含非有限数值。")
    return round(10 * math.log10(max(1e-12, sum(x*x for x in block) / len(block))), 2)


def audio_trace(source, movie, runs, fps):
    """Read both signals in bounded slices. Never bridge discontinuous source edits."""
    from media_policy import require_isolated
    from t19_content_sync import _decode_mono_f32_pcm
    require_isolated()
    rows = []
    joins = []
    width = RATE * 30 // 1000
    previous = None
    for first, stop, origin in _audio_spans(runs, fps):
        tails = ([], [])
        for pos in range(first, stop, RATE*30):
            n = min(RATE*30, stop-pos)
            # Extra samples protect against seek rounding and resampler delay.
            # Trim on the integer sample clock. Never pad missing decoded data.
            def decode(path, start):
                # Allow for AAC priming and a full codec frame before slicing.
                return _decode_mono_f32_pcm(path, start/RATE, (n+RATE//4)/RATE, rate=RATE)[:n]
            src = decode(source, origin+pos-first)
            out = decode(movie, pos)
            edge = (src, out)
            if pos == first and previous is not None:
                joins.append([first, *previous, *(_level(x[:width]) if len(x) >= width else None for x in edge)])
            tails = tuple((prior + list(chunk[-width:]))[-width:] if len(chunk) == n else []
                          for prior, chunk in zip(tails, edge))
            for off in range(0, n, STEP):
                a, b = src[off:off+STEP], out[off:off+STEP]
                rows.append([pos+off, len(a), len(b), _level(a), _level(b),
                             sum(abs(x) >= .9999 for x in b)])
        previous = [_level(x) if len(x) == width else None for x in tails]
    return dict(rate=RATE, step=STEP, units="mono_rms_dbfs", rows=rows, join_edges=joins)


def _level_issues(trace, runs, fps, cues):
    """Reconstruct the exact sample schedule, then group only adjacent equal risks."""
    if trace.get("rate") != RATE or trace.get("step") != STEP or trace.get("units") != "mono_rms_dbfs":
        raise ValueError("音量证据采样参数不符。")
    rows = iter(trace["rows"])
    groups, compared = [], 0
    for first, stop, _ in _audio_spans(runs, fps):
        for pos in range(first, stop, STEP):
            n = min(STEP, stop-pos)
            row = next(rows, None)
            if not isinstance(row, list) or len(row) != 6:
                raise ValueError("缺少原声或预览的连续音量窗口。")
            at, a, b, src, out, peaks = row
            if (any(type(x) is not int for x in (at,a,b,peaks)) or at != pos or not 0 <= peaks <= b
                    or any(not 0 <= length <= n or
                           ((type(v) not in (int,float) or not math.isfinite(v) or not -120 <= v <= 120)
                            if length else v is not None) for length,v in ((a,src),(b,out)))):
                raise ValueError("音量窗口数值或时间轴无效。")
            compared += min(a,b)
            code = None
            if min(a,b) != n:
                code = "LEVEL_UNMEASURED"
            elif src >= -36 and out <= -62:
                code = "POSSIBLE_DROPOUT"
            elif src >= -40 and src-out >= 15:
                code = "LEVEL_DROP"
            elif peaks >= 3:
                code = "PEAK_RISK"
            elif out <= -48 and any(start < (pos+n)/RATE and end > pos/RATE for start,end in cues):
                code = "QUIET_CAPTION"
            if not code:
                continue
            if pos != first and groups and groups[-1]["end"] == pos and groups[-1]["code"] == code:
                groups[-1]["end"] += n
            else:
                groups.append(dict(code=code, start=pos, end=pos+n, source_dbfs=src, preview_dbfs=out))
    if any(True for _ in rows):
        raise ValueError("多余的音量窗口。")
    issues = []
    for row in groups:
        code = row["code"]
        length = row["end"] - row["start"]
        if code == "QUIET_CAPTION" and length < RATE:
            continue
        if code == "POSSIBLE_DROPOUT" and length >= RATE//2:
            code = "SOURCE_AUDIO_LOST"
        severity = "FAIL" if code == "SOURCE_AUDIO_LOST" else "UNKNOWN" if code == "LEVEL_UNMEASURED" else "WARN"
        issues.append(dict(code=code, severity=severity, kind="sound",
                           program_range_sec=[row["start"]/RATE, row["end"]/RATE],
                           source_dbfs=row["source_dbfs"], preview_dbfs=row["preview_dbfs"]))
    return issues, compared


def source_ranges(runs, fps, left, right):
    """Map a playback window to all actual source intervals, preserving edit order."""
    spans = []
    for r in runs:
        start = r["program_frame"]/fps
        stop = start+(r["out_frame"]-r["in_frame"])/fps
        a,b = max(start,F(str(left))), min(stop,F(str(right)))
        if a < b:
            offset = r["in_frame"]/fps-start
            spans.append([round(float(a+offset), 6), round(float(b+offset), 6)])
    return spans


def locate(issue, runs, fps, frames):
    duration = float(frames/fps)
    a,b = issue["program_range_sec"]
    a,b = max(0,min(a,duration)), max(0,min(b,duration))
    if b < a:
        raise ValueError("审片区间无效。")
    left, right = engine._listening_window(a,b,duration)
    return {**issue, "program_range_sec":[a,b], "listening_range_sec":[left,right],
            "source_ranges_sec":source_ranges(runs,fps,left,right)}


def _check_clocks(measured, runs, fps, frames, source, media):
    for key, digest in (("source_clock",source), ("preview_clock",media)):
        clock = measured[key]
        grid = clock["grid"]
        n = clock["frame_count"]
        if (clock["sha256"] != digest or type(n) is not int
                or (n != frames if key == "preview_clock" else n < max(r["out_frame"] for r in runs))
                or grid.get("status") != "PASS" or grid.get("rate") != str(fps)
                or grid.get("mismatch_intervals") != [] or grid.get("tolerance_ticks") != "1/2"
                or F(grid["nominal_ticks_per_frame"]) <= 0 or not 0 <= F(grid["max_abs_delta_ticks"]) <= F(1,2)):
            raise ValueError("预览帧时钟与原片或草稿不一致。")


def _brief_turns(plan, observations, runs, fps):
    from studio_preview_view import short_spans
    eligible, expected = short_spans(plan,runs,fps)
    items = observations["items"]
    if (observations["eligible"] != eligible or observations["measured"] != len(expected)
            or not isinstance(items,list) or len(items) != len(expected)):
        raise ValueError("短句测量窗口与草稿不一致。")
    for (a,b,_), row in zip(expected,items):
        db, neighbor = row["dbfs"], row["neighbor_dbfs"]
        if (row["start"] != float(a) or row["end"] != float(b) or db is None
                or any(v is not None and (type(v) not in (float,int) or not -120 <= v <= 120)
                       for v in (db,neighbor,row.get("source_dbfs")))):
            raise ValueError("短句原声音量证据不完整。")
        quiet = db <= -46 and (neighbor is None or neighbor-db >= 14)
        if (row["status"] != ("CHECK_LOW_LEVEL" if quiet else "MEASURED")
                or (quiet and row.get("source_dbfs") is None)):
            raise ValueError("短句原声复核结论不一致。")
        if quiet:
            yield dict(code="QUIET_TURN",severity="WARN",kind="sound",source_dbfs=row["source_dbfs"],
                       preview_dbfs=db,program_range_sec=[row["start"],row["end"]])


def _text_issue(issue, times):
    # The editorial engine indexes single subtitle IDs. Resolve paired cue IDs
    # and ASR turn IDs here rather than aiming every such warning at 00:00.
    target = issue.get("target_id") or ""
    spans = [times[k] for k in target.replace("<->","->").split("->") if k in times]
    if not spans:
        return issue["program_range_sec"]
    if len(spans) == 2 and "<->" in target:
        a,b = max(s[0] for s in spans), min(s[1] for s in spans)
        if a < b:
            return [a,b]
    return [min(s[0] for s in spans),max(s[1] for s in spans)]


def build(plan, report):
    """Derive the report from evidence. This also runs on readback, without media I/O."""
    from studio_material_preview import timeline, verify_join_scan, verify_preview_pixels
    from studio_preview_evidence import validate_measurements
    from studio_preview_view import subtitle_audit
    from t19_content_sync import _segment_receipt
    fps = F(plan["chunk_cache"]["render_settings"]["fps_rational"])
    runs, frames = timeline(plan, fps)
    measured = report["measurements"]
    identity = dict(media_sha256=report["video_sha256"], source_sha256=plan["source_hash"],
                    plan_hash=wf.sha256_json(plan))
    movie = identity["media_sha256"]
    version = report.get("preview_version")
    if (version not in (LEGACY, VERSION) or report["runs"] != runs
            or report.get("kind") != "material_preview" or report.get("status") != "HUMAN_REVIEW_REQUIRED"
            or report.get("human_approval") is not False or report.get("final") is not False
            or plan.get("draft_provenance",{}).get("material_preview_only") is not True
            or report["source_sha256"] != plan["source_hash"] or measured["frame_count"] != frames
            or measured["full_decode"] is not True or measured.get("identity") != identity):
        raise ValueError("审片数据与原片、计划或预览不符。")
    _check_clocks(measured,runs,fps,frames,plan["source_hash"],movie)
    verify_join_scan(measured["join_scan"],runs,fps,frames)
    verify_preview_pixels(measured,plan,movie,fps,frames)
    audio = validate_measurements(measured,runs,frames,fps,strict=True)
    continuity = _continuity(measured["frame_trace"], runs, plan, fps, frames, identity)
    windows = measured["audio"]["windows"]
    binding = dict(version=version, candidate_sha256=movie, source_sha256=plan["source_hash"],
                   plan_sha256=report["draft_sha256"], plan_hash=identity["plan_hash"],
                   sample_rate=RATE, search_ms=350, intentional_silence=False)
    sync = _segment_receipt(binding, windows)
    picture = measured["picture"]
    audit = subtitle_audit(plan, fps)
    editorial = engine.build_auto_review_report(
        None, plan, media_sha256=movie, frame_comparison={**identity, **picture},
        automated_qa={"plan_file_sha256":report["draft_sha256"]},
        segment_sync=sync, cut_continuity_doc=continuity, subtitle_audit=audit)
    if editorial["stale_evidence_errors"]:
        raise ValueError("审片证据与本次预览不匹配。")
    times = {str(c["id"]):(float(F(str(c["start"]))),float(F(str(c["end"])))) for c in plan["entities"]
             if c["type"] == "SUBTITLE"}
    cues = list(times.values())
    for index,turn in enumerate(plan.get("dialogue_turns",[])):
        times.setdefault(str(turn.get("id") or f"TURN_{index+1}"),
                         (float(F(str(turn["start"]))),float(F(str(turn["end"])))))
    issues, compared = _level_issues(measured["audio_trace"], runs, fps, cues)
    for issue in editorial["raw_issues"]:
        is_text = issue["category"] == "subtitle_readability"
        issues.append(dict(code=issue["code"], severity=issue["severity"],
                           kind="text" if is_text else "cut",
                           detail=str(issue["evidence"].get("detail") or issue["confidence_basis"])[:200],
                           program_range_sec=_text_issue(issue,times) if is_text else issue["program_range_sec"]))
    for a,b in sorted(set(cues)):
        if b-a < 1-1e-6:
            issues.append(dict(code="BRIEF_CAPTION",severity="WARN",kind="text",program_range_sec=[a,b]))
    issues.extend(_brief_turns(plan,measured["short_turns"],runs,fps))
    if version == VERSION:
        import interview_review
        issues.extend(interview_review.inspect(plan, runs, fps, measured["audio_trace"], cues, RATE))
        interview_review.annotate_reading(issues, plan, audit)
    elif "join_edges" in measured["audio_trace"]:
        raise ValueError("新版剪口证据不能降级为旧版。")
    for row in measured["join_scan"]["advisories"]:
        interval = [round(float(row[k]/fps),3) for k in ("start_frame","end_frame")]
        if not any(i["code"] == row["code"] and i["program_range_sec"] == interval for i in issues):
            issues.append(dict(code=row["code"],severity="WARN",kind="cut",program_range_sec=interval))
    for row in windows:
        if row["lag_ms"] is None or row["corr"] is None or not -1 <= row["corr"] <= 1:
            start = row["program_in"]
            issues.append(dict(code="SYNC_UNMEASURED",severity="UNKNOWN",kind="sound",
                               program_range_sec=[start,start+row["duration"]]))
    if picture["status"] != "PASS":
        issues.append(dict(code="PICTURE_UNMEASURED",severity="UNKNOWN",kind="cut",
                           program_range_sec=[0,float(frames/fps)]))
    issues = [locate(item,runs,fps,frames) for item in issues]
    issues.sort(key=lambda item:item["program_range_sec"][0])
    warnings = sum(i["severity"] in ("INFO","WARN") for i in issues)
    unknown = sum(i["severity"] == "UNKNOWN" for i in issues)
    if editorial["status"] == "FAIL" or any(i["severity"] == "FAIL" for i in issues):
        status = "FAIL"
    elif unknown or editorial["status"] not in ("PASS", "REVIEW_ADVISORIES") or audio != "PASS":
        status = "UNKNOWN"
    else:
        status = "REVIEW_ADVISORIES" if warnings else "PASS"
    return dict(version=version, scope="material_preview_only", status=status, **identity,
                draft_sha256=report["draft_sha256"], srt_sha256=report["srt_sha256"],
                measurements_sha256=wf.sha256_json(measured), engine_version=engine.VERSION,
                engine_status=editorial["status"], dimensions=editorial["dimensions"],
                picture_frames=picture.get("compared_primary_frames",0), total_frames=frames,
                continuity_frames=continuity["compared_frames"], joins=len(runs)-1,
                join_status="PASS" if len(runs)>1 else "NOT_REQUIRED",
                caption_samples=len(measured["caption_pixels"]["samples"]), subtitle_warnings=audit["warning_count"],
                audio_windows=len(windows), audio_seconds=round(compared/RATE,6), audio_event_sync=audio,
                audio_outside_sync_windows="UNKNOWN", continuous_listening="HUMAN_REQUIRED",
                human_review_required=True, native_reviewer="NOT_RUN", human_approval=False, final=False,
                warning_count=warnings, unknown_count=unknown, issue_count=len(issues), issues=issues)


def summary(review):
    """Whitelist only aggregate values from the recomputed result for clients."""
    return {k:review[k] for k in ("status","picture_frames","total_frames","caption_samples",
                                   "audio_windows","audio_seconds","warning_count","unknown_count",
                                   "issue_count","human_review_required")}


def failure_advice(measured, review=None):
    """Only a bounded position and a local message may reach an external client."""
    fps = F(str(measured["fps_rational"]))
    frames = measured["frame_count"]
    if not 0 < fps <= 240 or type(frames) is not int or frames <= 0:
        return None
    def at(frame, advice):
        if type(frame) is not int or not 0 <= frame < frames:
            return None
        cc = round(frame * 100 / fps)
        return f"试剪 {cc//6000:02}:{cc//100%60:02}.{cc%100:02}（第 {frame} 帧，起点为 0）{advice}"
    ink = measured.get("caption_pixels") or {}
    if ink.get("status") in ("FAIL", "UNKNOWN"):
        for sample in ink.get("samples", []):
            if sample.get("status") != "PASS":
                return at(sample.get("frame"), "未检出完整字幕。请检查字体、字幕时间和画面下方。")
    picture = measured.get("picture") or {}
    if picture.get("status") == "FAIL":
        for item in picture.get("findings", []):
            kind = item.get("code")
            if kind == "SINGLE_FRAME_RETURN":
                return at(item["start_frame"], "检出单帧闪回。请对照原片核对这一帧和相邻两帧。")
        if picture.get("findings"):
            return at(picture["findings"][0]["start_frame"], "画面与原片不一致。请核对剪口和原片。")
    blocked = (measured.get("join_scan") or {}).get("blocking")
    if blocked:
        return at(blocked[0]["start_frame"], "剪口附近出现残镜。请把选段移到镜头边界。")
    for issue in (review or {}).get("issues", []):
        if issue.get("severity") == "FAIL":
            start = F(str(issue["program_range_sec"][0]))
            if 0 <= start < frames / fps:
                if issue.get("code") == "SOURCE_AUDIO_LOST":
                    return at(int(start*fps), "原片有声，预览持续缺声。请核对这个位置的音轨和剪口。")
                return at(int(start*fps), "未通过技术检查。请对照原片核对剪口和声音。")
    return None


def verify(plan, report):
    try:
        result = build(plan, report)
    except (KeyError, TypeError, ArithmeticError, AttributeError, IndexError) as exc:
        raise ValueError("缺少预览技术审片证据。") from exc
    if result["status"] == "FAIL" or wf.sha256_json(result) != wf.sha256_json(report.get("technical_review")):
        raise ValueError("自动审片报告缺失、已变化或仍有阻断。")
    return summary(result)
