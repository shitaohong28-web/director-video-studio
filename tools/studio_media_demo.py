"""Offline synthetic media smoke test and real caption-reflow verification.

Invoked by studio_local.py inside a networkless Windows AppContainer.
No project, input media, user decisions or production history are imported.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
for subdir in ("tools", "modules/video-director-agent", "modules/video-reviewer-agent"):
    sys.path.insert(0, str(ROOT / subdir))

import media_policy

CAPTION = "第一段字幕的字数超过单行限制，现在要检查自动换行的效果。"
SECOND = "第二段保留原画面和声音。"


def need(condition, message):
    if not condition:
        raise RuntimeError(message)


def pcm(path):
    data = subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
         "-map", "0:a:0", "-f", "s16le", "-acodec", "pcm_s16le", "-"],
        env=media_policy.offline_environment())
    need(len(data) >= 48000 * 7 * 2, "Missing decoded audio")
    return hashlib.sha256(data).hexdigest()


def check_review(director):
    report = director.qa()
    failed = {k: v for k, v in report["checks"].items() if v not in {"PASS", "NOT_REQUIRED"}}
    need(report["automated_pass"] is True and not failed, f"Technical QA blocked: {failed}")
    need(director.m["state"] == "WAITING_HUMAN_REVIEW", "Wrong review state")
    need(report["frame_comparison"]["compared_primary_frames"] == 192, "Incomplete picture comparison")
    need(report["checks"]["segment_content_sync"] == "PASS", "Missing audio window checks")
    return report


def main():
    guard = media_policy.require_isolated()
    need(len(sys.argv) == 1, "media-demo takes no arguments")
    folder = Path(os.environ["VIDEO_STUDIO_OUTPUT_ROOT"]).resolve()
    jobs = Path(os.environ["VIDEO_DIRECTOR_JOBS"]).resolve()
    need(jobs == folder / "director-jobs" and not any(jobs.iterdir()), "Use an empty demo output folder")
    work = folder / "demo"
    work.mkdir()
    # Only the newly created synthetic directory is searched. A fresh demo
    # has no production history index, and must never consult a user's works.
    os.environ.pop("VIDEO_DIRECTOR_INDEX_ONLY", None)
    os.environ.pop("VIDEO_DIRECTOR_ENVIRONMENT_CONFIG", None)
    os.environ["VIDEO_DIRECTOR_HISTORY_ROOTS"] = str(jobs)
    os.environ["VIDEO_DIRECTOR_WORK_INDEX"] = str(work / "works_index.json")
    import cinematic
    import director as vd
    import plan_drafter
    import studio_workbench_export as swe
    import video_workflow as p0
    import subtitle_recheck
    import chunk_cache
    from studio_profiles import context as profile_context

    source = work / "test-pattern.mp4"
    subprocess.check_call([
        "ffmpeg", "-nostdin", "-v", "error", "-n",
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=12",
        "-f", "lavfi", "-i", "anoisesrc=color=pink:seed=713:duration=12:sample_rate=48000:amplitude=0.28",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "1", str(source)],
        env=media_policy.offline_environment())
    source_hash = p0.sha256_file(source)
    url = f"local://sha256/{source_hash}"
    job = vd.intake(url, jobs=jobs, selection={
        "subject": "Synthetic fixture", "topic": "Local caption reflow", "intent": "new"})
    job_src = job / "sources/source.mp4"
    job_src.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, job_src)
    info = chunk_cache.probe(job_src)
    need(info["has_audio"] and info["fps"] == 24 and info["duration"] == 12, "Invalid fixture")
    vd.write(job / "source_manifest.json", {
        "schema_version": 1, "status": "READY", "source_url": url,
        "sha256": source_hash, "media_path": str(job_src), "path": str(job_src),
        "rights": {"editable": True, "scope": "isolated_test", "basis": "synthetic pattern and noise"},
        "timebase": {"kind": "local_master", "verified": True, "fps_rational": "24",
                     "offset_seconds": 0, "evidence": "generated locally"},
        "probe": info,
    })
    research = work / "synthetic.json"
    vd.write(research, {
        "schema_version": 1,
        "meta": {"source_url": url, "title": "合成测试图和粉红噪声", "duration_seconds": 12},
        "analysis": {"overview": "合成测试，字幕为排版示例，无人声。",
                     "coverage": [{"start": 0, "end": 12, "summary": "全片测试图"}]},
        "transcript": {"language": "zh", "segments": [
            {"start": 0, "end": 4, "speaker": "UNKNOWN_SPEAKER", "text": CAPTION},
            {"start": 4, "end": 8, "speaker": "UNKNOWN_SPEAKER", "text": "中间测试段。"},
            {"start": 8, "end": 12, "speaker": "UNKNOWN_SPEAKER", "text": SECOND},
        ]},
    })
    with vd.lock(job):
        d = vd.Director(job)
        d.m["test_only"] = True
        d.save()
        d.research(str(research))
    plan = plan_drafter.draft_plan(job, {
        "content_profile": "interview",
        "story": {"one_big_question": "字幕换行会影响第二段吗？", "one_big_answer": "用缓存记录和音轨比对验证。"},
        "keeps": [
            {"id": "K1", "in_sec": 0, "out_sec": 4, "protect": [[0, 4]], "purpose": "字幕布局",
             "semantic_basis": "第一段测试图", "cut_why": "检查过宽字幕"},
            {"id": "K2", "in_sec": 8, "out_sec": 12, "protect": [[8, 12]], "purpose": "对照",
             "semantic_basis": "最后一段测试图", "cut_why": "检查分块复用"},
        ],
        "deletes": [{"id": "D1", "in_sec": 4, "out_sec": 8, "reason": "检查非连续剪口"}],
    })
    plan["chunk_cache"] = {"enabled": True, "render_settings": {
        "fps": 24, "fps_rational": "24", "width": 1280, "height": 720}}
    plan["readiness"] = {"human_material_preview": {
        "pass": True, "origin": "test_fixture", "evidence": "generated test pattern only, no user approval"}}
    plan["entities"] = [
        {"id": "SUB_1", "type": "SUBTITLE", "lane": "ZH", "start": 0, "end": 4, "text": CAPTION},
        {"id": "SUB_2", "type": "SUBTITLE", "lane": "ZH", "start": 4, "end": 8, "text": SECOND},
    ]
    draft_path = work / "draft_plan.json"
    vd.write(draft_path, plan)
    with vd.lock(job):
        d = vd.Director(job)
        prof = profile_context(mode="documentary", role="director", phase="edit")
        res_saved = vd.read(job / "research/run.json")
        proposal = {
            "schema_version": 3,
            "profile_context_sha256": prof["context_sha256"],
            "research_sha256": cinematic.digest(res_saved),
            "plan_creative_sha256": cinematic.plan_fingerprint(plan),
            "evidence": [
                {"id": "E1", "timeline": "source", "segment_id": "K1", "start": 0, "end": 4, "quote": CAPTION, "interpretation": "K1"},
                {"id": "E2", "timeline": "source", "segment_id": "K2", "start": 8, "end": 12, "quote": SECOND, "interpretation": "K2"},
            ],
            "director_statement": {
                "core_question": plan["story"]["one_big_question"], "theme": "离线字幕复核",
                "intended_audience": "验收", "form_rationale": "双段合成",
                "statement": "通过实际解码核对分块渲染结果。", "evidence_ids": ["E1", "E2"],
            },
            "character_journey": [
                {"dimension": dim, "status": "UNKNOWN", "statement": "合成测试", "evidence_ids": [], "limitation": "技术验证"}
                for dim in sorted(cinematic.JOURNEY)
            ],
            "chapters": [{
                "id": "C1", "title": "验证段", "dramatic_question": "能否出片？",
                "keep_reason": "覆盖全片", "audience_orientation": "测试", "intended_emotion": "中性",
                "evidence_ids": ["E1", "E2"], "segment_ids": ["K1", "K2"],
                "relationship": {"kind": "opening", "previous": None, "statement": "完整测试", "evidence_ids": ["E1"]},
            }],
            "source_decisions": [
                {"evidence_id": "E1", "decision": "PROTECT", "reason": "K1"},
                {"evidence_id": "E2", "decision": "PROTECT", "reason": "K2"},
            ],
            "emotional_pivots": [{"statement": "锚点", "evidence_ids": ["E1"], "preserve": "保留原声"}],
            "visual_design": {
                "composition": "保持原画幅", "interview_treatment": "无推拉", "archive_layout": "不适用",
                "continuity": "一致边距", "subtitle_rationale": "核对断行和安全区", "music_voice_policy": "保留原声",
                "transition_rationale": "硬切", "dialogue_priority": True,
                "target": {"width": 1280, "height": 720}, "font_px": 40, "line_height": 1.25, "max_lines": 2,
                "safe_margin_fraction": 0.06, "reading_chars_per_second": 15, "palette": ["#F5F5F5", "#171717"],
                "source_resolution_limitation": {
                    "reason": "合成测试源为 1280×720，保持源尺寸",
                    "source_metadata_sha256": cinematic.digest(vd.read(job / "source_manifest.json")),
                },
                "broll_relations": [],
            },
            "method_choices": [],
            "context_tags": ["interview"],
        }
        cinematic.record(d, proposal, plan)
        d.import_plan(str(draft_path))
        need(d.preparation(), "Preparation blocked")
        need(p0.command_stop_check(argparse.Namespace(project=str(job)))["stop"] is True, "Initial gate blocked")
        d.render()
        before = check_review(d)

    media = job / "REVIEW_MASTER.mp4"
    pcm_before = pcm(media)
    vd.write(work / "before.json", before)
    shutil.copyfile(media, work / "before.mp4")
    issue = next(row for row in before["auto_review"]["raw_issues"]
                 if row["code"] == "SUBTITLE_LINE_WIDTH_EXCEEDED" and row.get("target_id") == "SUB_1")
    expected = before["plan_hash"]
    comment = swe.record_review_comment(job, {
        "expected_plan_hash": expected, "frame_in": 0, "frame_out": 95, "target_id": "SUB_1",
        "note": "合成示例，采用审片建议换行", "proposed_patch": issue["suggested_action"]["proposed_patch"],
    })
    swe.apply_review_comment(job, comment["comment_id"], expected_plan_hash=expected)
    changed = p0.load_master(job)
    with vd.lock(job):
        d = vd.Director(job)
        proposal["plan_creative_sha256"] = cinematic.plan_fingerprint(changed)
        cinematic.record(d, proposal, changed)
        need(d.preparation(), "Rework preparation blocked")
        delta = subtitle_recheck.measure(d)
        need(delta, "Missing measured reflow results")
        gate = p0.command_stop_check(argparse.Namespace(project=str(job)))
        need(gate["stop"] is True, f"Recheck blocked: {gate}")
        d.render()
        after = check_review(d)

    pcm_after = pcm(media)
    need(pcm_before == pcm_after, "Decoded audio changed")
    need(before["review_sha256"] != after["review_sha256"] == p0.sha256_file(media), "Stale media")
    logs = delta["cache_logs"]
    need(any("CHUNK_0001 DIRTY" in line for line in logs)
         and any("CHUNK_0002 HIT" in line for line in logs), "Expected one rebuilt chunk and one hit")
    resolution = after["auto_review"]["resolution_diff"]
    need(any(r["code"] == issue["code"] for r in resolution["resolved"])
         and not resolution["new_count"] and not resolution["unverified_count"], "Unverified result")
    html = work / "review.html"
    swe.export_static_workbench(job, out_path=html)
    snap = swe.build_job_snapshot(job, static_bundle=True)
    need(snap["auto_review"]["resolution_diff"] == resolution, "Workbench disagrees with QA")
    need(html.stat().st_size > 50000 and not (job / "FINAL_MASTER.mp4").exists(), "Invalid demo outputs")
    summary = {
        "schema_version": 1, "status": "PASS", "scope": "SYNTHETIC_ONLY",
        "appcontainer": guard["token"]["is_appcontainer"],
        "network_capabilities": guard["token"]["standard_network_capabilities"],
        "automated_pass": after["automated_pass"], "checks": after["checks"],
        "before_sha256": before["review_sha256"], "review_sha256": after["review_sha256"],
        "pcm_unchanged": True, "pcm_sha256": pcm_after,
        "cache_logs": logs, "resolved": resolution["resolved"],
        "decoded_chunks": delta["chunk_observations"], "review": str(media), "workbench": str(html),
        "human_review": "NOT_RUN", "final": False,
    }
    vd.write(work / "result.json", summary)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
