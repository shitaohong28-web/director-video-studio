"""Read-only, hash-bound material preview review. Never register a REVIEW master."""
from __future__ import annotations

import json
import os
from fractions import Fraction as F
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
for name in ("tools", "modules/video-director-agent", "modules/video-reviewer-agent"):
    sys.path.insert(0, str(ROOT / name))


def attachments(movie):
    path = Path(movie).absolute()
    folder = path.parent.parent
    if path.name != "preview.mp4" or path.parent.name != "material-preview":
        raise ValueError("请选择导入目录下的 material-preview/preview.mp4。")
    paths = [path.with_suffix(".srt"), path.parent / "report.json",
             folder / "draft_plan.json", folder / "imported_research.json"]
    if any(not p.is_file() or p != p.resolve() or p.is_symlink() for p in [path, *paths]):
        raise ValueError("草稿、登记的转录或素材预览不完整。")
    return paths


def validate_measurements(measured, runs, count, fps, *, strict=False):
    from studio_material_preview import pcm_windows
    from t19_content_sync import summarize_segment_sync_evidence
    import math
    picture = measured["picture"]
    audio = measured["audio"]
    if measured["fps_rational"] != str(fps) or picture.get("findings"):
        raise ValueError("画面对照存在异常或预览帧率不符。")
    if strict and picture.get("status") == "UNKNOWN":
        # The engine emits an explicit reason, never a partial PASS.
        if (not picture.get("reason") or picture.get("compared_primary_frames", 0) != 0
                or picture.get("findings") != []):
            raise ValueError("画面未测原因或范围不明。")
    elif (picture.get("fps") != str(fps) or type(picture.get("total_frames")) is not int
            or type(picture.get("compared_primary_frames")) is not int
            or picture["total_frames"] != count or picture["compared_primary_frames"] != count
            or picture.get("status") != "PASS"):
        raise ValueError("画面检测或帧率与预览不符。")
    elif strict and (picture.get("schema_version") != 1 or picture.get("findings") != []
                     or picture.get("excluded_overlay_frames") != 0
                     or type(picture.get("top_max_mae")) not in (int,float)
                     or not 0 <= picture["top_max_mae"] <= 5):
        raise ValueError("缺少可信的预览画面对照结果。")
    expected = pcm_windows(runs, fps)
    windows = audio["windows"]
    if not isinstance(windows,list) or not expected or len(windows)!=len(expected):
        raise ValueError("缺少预览声音检测窗口。")
    for row, target in zip(windows,expected):
        if (any(row.get(k)!=v or isinstance(row.get(k),bool) for k,v in target.items())
                or (strict and not {"lag_ms","corr"} <= row.keys())
                or any(row.get(k) is not None and (type(row[k]) not in (int,float)
                                                    or not math.isfinite(row[k])) for k in ("lag_ms","corr"))):
            raise ValueError("声音窗口与原片映射不一致。")
    summary = summarize_segment_sync_evidence(audio_check={"windows":windows})
    if (audio != dict(summary, windows=windows) or summary["audio_event_sync"]["status"] == "FAIL"):
        raise ValueError("声音证据不一致或检测失败。")
    return summary["audio_event_sync"]["status"]


def _cut_measurements(measured, runs, fps, joins):
    """Only numeric reductions from the verified preview. Never attach raw traces or draft notes."""
    from studio_preview_audit import RATE, locate
    edges = measured.get("audio_trace", {}).get("join_edges")
    samples = measured["caption_pixels"]["samples"]
    turns = measured.get("short_turns", {}).get("items", [])
    count = measured["frame_count"]
    result = []
    for join in joins:
        index = join["join"]
        frame = runs[index]["program_frame"]
        at = join["program_sec"]
        window = locate({"program_range_sec": [at, at]}, runs, fps, count)
        left, right = window["listening_range_sec"]
        # R19/R20 never measured a 30 ms boundary. Silence cannot be inferred.
        levels = edges[index-1] if edges is not None else None
        if levels is not None and levels[0] != round(frame * RATE / fps):
            raise ValueError("剪口采样位置与声轨时间不符。")
        nearby = sorted((r for r in turns if r["start"] < right and r["end"] > left),
                        key=lambda r: abs((r["start"] + r["end"]) / 2 - at))
        result.append(dict(
            join=index, program_frame=frame, listening_range_sec=[left, right],
            adjacent_frames=[runs[index-1]["program_frame"],
                             runs[index+1]["program_frame"] if index+1 < len(runs) else count],
            source_ranges_sec=window["source_ranges_sec"], edge_samples=levels,
            caption_sample_frames=sorted({s["frame"] for s in samples
                                          if left <= s["frame"] / fps < right})[:6],
            short_turns=[{k: r[k] for k in ("start", "end", "dbfs", "neighbor_dbfs")}
                         for r in nearby[:2]]))
    return {"version": 1, "fps": str(fps), "sample_rate": RATE, "cuts": result}


def bound_inputs(source, movie):
    from media import read, sha
    from studio_material_preview import captions, timeline, verify_join_scan
    import plan_drafter
    import video_workflow as wf

    sub, report, draft, transcript = attachments(movie)
    data, plan, script = read(report), read(draft), read(transcript)
    meta = script["meta"]
    measured = data["measurements"]
    origin, candidate = sha(source), sha(movie)
    if (data.get("kind") != "material_preview" or data.get("status") != "HUMAN_REVIEW_REQUIRED"
            or data.get("final") is not False or data.get("human_approval") is not False
            or not (origin == data.get("source_sha256") == plan.get("source_hash")
                    == measured["source_clock"]["sha256"])
            or not (candidate == data.get("video_sha256") == measured["preview_clock"]["sha256"])
            or Path(plan["source"]).resolve() != source or Path(meta["imported_media"]).resolve() != source
            or meta["source_url"] != "local://sha256/" + origin
            or meta.get("timing_basis") != "transcript" or meta.get("origin") != "local_user_import"
            or data["draft_sha256"] != sha(draft) or plan["research_hash"] != sha(transcript)
            or data["srt_sha256"] != sha(sub) or wf.validate_plan(plan)):
        raise ValueError("预览或其原片、字幕、转录、草稿已变化，请勿沿用旧审片任务。")
    fps = F(plan["chunk_cache"]["render_settings"]["fps_rational"])
    runs, count = timeline(plan, fps)
    if (data["runs"] != runs or measured["frame_count"] != count or measured["full_decode"] is not True
            or measured["picture"]["status"] != "PASS"
            or measured["preview_clock"]["frame_count"] != count
            or measured["source_clock"]["grid"]["status"] != "PASS"
            or measured["preview_clock"]["grid"]["status"] != "PASS"
            or sub.read_text("utf-8-sig") != captions(plan, count / fps)):
        raise ValueError("预览时间轴或字幕内容与草稿不符。")
    if ("preview_version" in data or "technical_review" in data
            or any(k in measured for k in ("frame_trace", "audio_trace", "identity"))):
        from studio_preview_audit import verify
        verify(plan,data)
        audio_status = measured["audio"]["audio_event_sync"]["status"]
    else:
        # R19 is read-only. No new screening claims may be inferred from old observations.
        verify_join_scan(measured.get("join_scan"), runs, fps, count)
        from studio_material_preview import verify_preview_pixels
        verify_preview_pixels(measured, plan, candidate, fps, count)
        audio_status = validate_measurements(measured, runs, count, fps)
    # The registered timed transcript is an input. It is not a fresh ASR measurement.
    rows = [r for r in plan_drafter._normalize_transcript_rows(script)
            if plan_drafter._infer_row_attribution(r, None) != "editorial_inference"]
    words = plan_drafter._lexical_words(script)
    windows = measured["audio"]["windows"]
    anchors, edges = [], []
    for run in runs:
        for side, point in (("in", run["in_frame"]), ("out", run["out_frame"])):
            pos = run["program_frame"] + (point - run["in_frame"])
            source_at = float(point / fps)
            program_at = float(pos / fps)
            edges.append(program_at)
            indices = [i for i, row in enumerate(rows) if
                       row["start"] < source_at + 2.5 and row["end"] > source_at - 2.5]
            excerpts = [{"source_start": float(rows[i]["start"]), "source_end": float(rows[i]["end"]),
                         "text_excerpt": rows[i]["text"][:128]} for i in indices[:5]]
            anchors.append({"side": side, "source_sec": source_at,
                            "program_sec": program_at, "registered_transcript": excerpts})
    def limited(items, n):
        return items if len(items) <= n else [items[round(i * (len(items)-1) / (n-1))] for i in range(n)]
    # Minimise the handoff. No paths, complete transcript, option names, scores or author notes.
    from interview_review import join_context
    facts = {"kind": "REGISTERED_MATERIAL_PREVIEW", "candidate_sha256": candidate,
             "draft_sha256": data["draft_sha256"], "source_sha256": origin,
             "transcript_sha256": plan["research_hash"], "preview_report_sha256": sha(report),
             "source_rows": len(rows), "timed_words_in_input": len(words),
             "source_context": limited(anchors, 20), "run_count": len(runs),
             "source_join_sample": join_context(runs, fps, rows, limit=12),
             "source_join_scope": "Input timeline only. Missing registered text does not imply silence. "
                                  "A backward jump does not describe omitted speech.",
             "program_boundaries": limited(sorted(set(edges)), 14),
             "measured_frames": int(measured["picture"].get("compared_primary_frames", 0)),
             "audio_event_status": audio_status,
             "pcm_windows": [{key: float(row[key]) if row.get(key) is not None else None
                              for key in ("source_in", "program_in", "duration", "lag_ms", "corr")}
                             for row in limited(windows, 30)],
             "scope": "Registered transcript excerpts, not a fresh source ASR, listening or approval. "
                      "Frame measurements refer to the upper area only. Unmeasured sync remains unknown."}
    facts["cut_measurements"] = _cut_measurements(measured, runs, fps, facts["source_join_sample"])
    # Project exact, forward, unit-rate runs without private draft annotations.
    # Never hand review_segments() a draft or include the editor's creative notes.
    projection = {"segments": [
        {"id": f"run-{i+1}", "decision": "KEEP", "program_in_sec": float(row["program_frame"] / fps),
         "target_sec": float((row["out_frame"] - row["in_frame"]) / fps),
         "spec": {"in_sec": float(row["in_frame"] / fps), "out_sec": float(row["out_frame"] / fps)}}
        for i, row in enumerate(runs)]}
    return projection, facts


def _read_preview_draft(path, expected):
    from hashlib import sha256
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected:
        raise ValueError("Draft changed while checking the material review")
    return json.loads(raw.decode("utf-8-sig"))


def _material_digest(plan):
    """Bind picture, dialogue and captions. Labels and cut measurements are annotations."""
    from video_workflow import sha256_json
    import copy
    data = copy.deepcopy(plan)
    for name in ("title", "goal", "story", "draft_provenance", "readiness", "research_hash",
                 "structural_options", "patch_revision"):
        data.pop(name, None)
    for row in data["segments"]:
        for name in ("purpose", "semantic_basis", "cut_why", "reason"):
            row.pop(name, None)
        evidence = row.get("evidence")
        if isinstance(evidence, dict):
            evidence.pop("cut_basis", None)
            if not evidence:
                row.pop("evidence")
    return sha256_json(data)


# Positive choices offered by the Director. An arbitrary comment in the same
# question (for example, a missing-caption report) is never affirmative.
MATERIAL_CHOICES = (
    "已完整看听，双语字幕、画面和原声可用于本次隔离试剪",
    "已完整看听，字幕、画面和原声可用于本次隔离试剪",
    "I checked the whole preview, captions, picture and sound for this isolated test only.",
)


def _check_reply(d, event, facts, statement):
    """Check the Director's captured, scoped reply. This is never a FINAL decision."""
    item = event.get("observed_item") or {}
    runtime = d.m.get("director_runtime") or {}
    permissions = event.get("permissions") or {}
    if (not d.is_local_test() or runtime.get("agent_id") != "/root" or not runtime.get("thread_id")
            or event.get("source_thread_id") != runtime["thread_id"] or event.get("origin") != "human_user"
            or not item.get("id") or item.get("id") != event.get("message_id")
            or item.get("type") not in ("UserMessage", "userMessage")
            or statement not in MATERIAL_CHOICES or statement != event.get("statement")
            or permissions.get("material_approval", True) is not True
            or not facts.get("candidate_sha256") or facts["candidate_sha256"] != event.get("sha256")
            or not facts.get("draft_sha256") or facts["draft_sha256"] != event.get("plan_sha256")
            or permissions.get("scope") != "isolated_test"
            or permissions.get("distribute") is not False or permissions.get("final_approved") is not False):
        raise ValueError("Material confirmation is not bound to this local preview and Director")
    parts = item.get("content", [])
    if len(parts) != 1 or parts[0].get("type") != "text":
        raise ValueError("A single material response is required")
    body = parts[0].get("text", "").strip()
    start, end = "<send_user_message_question_reply>", "</send_user_message_question_reply>"
    if not body.startswith(start) or not body.endswith(end):
        raise ValueError("Missing material question reply")
    replies = json.loads(body[len(start):-len(end)])
    if (not isinstance(replies, list) or len(replies) != 1 or not isinstance(replies[0], dict)
            or not replies[0].get("questionItemId") or replies[0].get("answer") != statement
            or not all(event[k][:12] in replies[0].get("question", "") for k in ("sha256","plan_sha256"))):
        raise ValueError("Material response does not match both preview identities")


def bind_material_preview(d, plan, source, movie, confirmation, accepted_statement):
    """Director-only bridge for an already confirmed, exact local audition.

    The caller must obtain the user event and the accepted answer from the native
    interaction. This verifies consistency. It never approves, edits or promotes a draft.
    """
    import director
    from video_workflow import sha256_json
    director.require_local_media_isolation()
    _, facts = bound_inputs(source, movie)
    draft = _read_preview_draft(attachments(movie)[2], facts["draft_sha256"])
    _check_reply(d, confirmation, facts, accepted_statement)
    signature = _material_digest(draft)
    if (draft.get("draft_provenance", {}).get("material_preview_only") is not True
            or plan.get("draft_provenance", {}).get("material_preview_only")
            or plan.get("draft_provenance", {}).get("auditioned_material") is not True
            or plan.get("story", {}).get("full_source_understood") is not True
            or facts["source_sha256"] != plan.get("source_hash") or signature != _material_digest(plan)):
        raise ValueError("Director must author a separate plan with identical auditioned material")
    bound = {k:facts[k] for k in ("source_sha256","candidate_sha256","draft_sha256","preview_report_sha256")}
    bound.update(material_sha256=signature, event_sha256=sha256_json(confirmation))
    # Keep an independent commitment in the job manifest. Import persists
    # it with the authored plan. A plan cannot replace it on validation.
    d.m["material_audition"] = sha256_json(bound)
    return {"origin":"human_user", "pass":True, "evidence":confirmation, "audition":bound}


def requires_material_binding(d, plan):
    """Keep ordinary historical listening notes separate from interactive auditions."""
    provenance = plan.get("draft_provenance") or {}
    preview = (plan.get("readiness") or {}).get("human_material_preview") or {}
    if ("material_audition" in d.m or "audition" in preview or "auditioned_material" in provenance
            or (("caption_layout" in plan or "caption_layout" in provenance)
                and provenance.get("material_preview_only") is not True)):
        return True
    event = preview.get("evidence")
    # These user interaction fields require the full registered binding even
    # when a broken import omitted either digest. Never infer it from prose.
    return isinstance(event, dict) and any(k in event for k in (
        "observed_item", "source_thread_id", "message_id", "plan_sha256", "permissions"))


def check_material_if_present(d, plan):
    if requires_material_binding(d, plan):
        verify_material_binding(d, plan)


def verify_material_binding(d, plan):
    """Reject a changed timeline on import and resume. No media reads here."""
    from video_workflow import sha256_json
    preview = (plan.get("readiness") or {}).get("human_material_preview") or {}
    binding = preview.get("audition")
    event = preview.get("evidence")
    if (not isinstance(binding, dict) or not isinstance(event, dict)
            or d.m.get("material_audition") != sha256_json(binding)
            or (plan.get("draft_provenance") or {}).get("auditioned_material") is not True
            or (plan.get("draft_provenance") or {}).get("material_preview_only")
            or plan.get("story", {}).get("full_source_understood") is not True
            or preview.get("origin") != "human_user" or preview.get("pass") is not True
            or binding.get("source_sha256") != plan.get("source_hash")
            or binding.get("material_sha256") != _material_digest(plan)
            or binding.get("event_sha256") != sha256_json(event)):
        raise ValueError("Material or its confirmation changed. A new audition is required")
    _check_reply(d, event, binding, event.get("statement"))


def caption_summary(cues, boundaries):
    """Supply neutral text around joins plus whole-program statistics, not a source transcript."""
    from subtitle_guard import display_units
    lengths, rapid, short, nearby = [], 0, 0, []
    for i, cue in enumerate(cues):
        length = float(cue["end"]) - float(cue["start"])
        if length <= 0:
            raise ValueError("Invalid subtitle duration")
        text = str(cue.get("text") or "")
        lengths.append(length)
        short += int(length < 1.0)
        rapid += int(display_units("".join(text.split())) / length > 10)
        distance = min((min(abs(cue[k]-at) for k in ("start", "end")) for at in boundaries), default=1e9)
        if distance < 2.5 or length < .8:
            nearby.append((distance, i))
    sample = sorted(i for _, i in sorted(nearby)[:min(28, len(cues)//2)])
    return {"total_measured_cues": len(cues), "under_one_second": short, "over_10_display_units_per_second": rapid,
            "minimum_sec": round(min(lengths), 3) if lengths else None,
            "additional_excerpt_cues": [{"id": str(cues[i]["id"]), "start": cues[i]["start"],
                                         "end": cues[i]["end"], "text": cues[i]["text"][:128]} for i in sample],
            "limits": "All cue times measured locally. Samples near joins and brief cues only. No listening."}


def main():
    import media_policy
    media_policy.require_isolated()
    import media
    import reviewer
    import workflow_orchestrator as flow

    root = Path(os.environ["VIDEO_STUDIO_OUTPUT_ROOT"]).resolve()
    movie, original = (Path(os.environ[k]).resolve() for k in ("VIDEO_PREVIEW_FILE", "VIDEO_PREVIEW_ORIGINAL"))
    thread = os.environ.get("CODEX_THREAD_ID", "")
    if not thread:
        raise ValueError("请在原生 Codex Director 会话中发起独立审片。")
    folder = root / "reviewer-jobs/pilot"
    base = folder / "round-00/evidence"
    sub = movie.with_suffix(".srt")
    packet = media.prepare(movie, base, subtitles=sub, material_source=original)
    reviewer.start(movie, folder, package=base / "package.json",
                   director_runtime={"agent_id": "/root", "thread_id": thread})
    state = media.read(folder / "workflow.json")
    if not state["pilot"] or state["allow_revisions"] or state.get("director_job"):
        raise ValueError("必须是独立的只读预览审片。")
    identity = packet["identity"]
    media.write(root / "handoff.json", {"kind": "UNAPPROVED_MATERIAL_PREVIEW", "scope": "PILOT_ONLY",
                "folder": str(folder), "media": str(movie), "media_sha256": identity["media_sha256"],
                "plan_sha256": identity["plan_sha256"]})
    result = flow.advance(folder)
    if not result.get("task") or not result["task"].get("requires_fresh_context"):
        raise ValueError("未生成独立审片任务，请检查工作流状态。")
    print(json.dumps({"status": "PILOT_TASK_READY", "workflow": str(folder),
                      "task_id": result["task"]["task_id"], "human_approval": False,
                      "independent_review_completed": False}, ensure_ascii=False))


if __name__ == "__main__":
    main()
