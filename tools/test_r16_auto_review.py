"""R16 自动审片引擎、版本绑定、去重优先级与返工闭环测试（公开安全，零外部媒体依赖）。"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
DIRECTOR = ROOT / "modules/video-director-agent"
REVIEWER = ROOT / "modules/video-reviewer-agent"
for _p in (TOOLS, DIRECTOR, REVIEWER):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import editorial_auto_review as ear
import studio_workbench_export as swe
import text_packet
import director as vd
import video_workflow as p0


def _sample_plan() -> dict:
    return {
        "schema_version": 1,
        "patch_revision": 0,
        "source_hash": hashlib.sha256(b"r16-sample-src").hexdigest(),
        "segments": [
            {
                "id": "K1",
                "layer": "primary",
                "decision": "KEEP",
                "program_in_sec": "0",
                "target_sec": "6",
                "spec": {"in_sec": "10", "out_sec": "16"},
                "purpose": "开场观点",
            },
            {
                "id": "K2",
                "layer": "primary",
                "decision": "KEEP",
                "program_in_sec": "6",
                "target_sec": "6",
                "spec": {"in_sec": "30", "out_sec": "36"},
                "purpose": "核心案例",
            },
        ],
        "entities": [
            {
                "id": "SUB_01",
                "type": "SUBTITLE",
                "lane": "ZH",
                "start": 0.2,
                "end": 3.0,
                "text": "这是一条故意写得很长很长并且超过单行宽度阈值用于验证自动审片生成可执行断行建议的中文测试字幕",
            },
            {
                "id": "SUB_02",
                "type": "SUBTITLE",
                "lane": "ZH",
                "start": 6.2,
                "end": 8.0,
                "text": "第二段简洁字幕",
            },
        ],
        "chunk_cache": {"render_settings": {"fps": 24, "fps_rational": "24", "width": 1280, "height": 720}},
    }


class AutoReviewEngineTests(unittest.TestCase):
    def test_fault_localization_source_mapping_and_four_honest_dimensions(self) -> None:
        plan = _sample_plan()
        media_sha = hashlib.sha256(b"candidate-v1").hexdigest()
        plan_hash = p0.sha256_json(plan)

        cc_doc = {
            "fps": "24",
            "media_sha256": media_sha,
            "total_frames": 288,
            "findings": [
                {"code": "SINGLE_FRAME_RETURN", "start_frame": 144, "end_frame": 145, "frames": 1, "skip": 3},
                {"code": "SHORT_SHOT", "start_frame": 145, "end_frame": 151, "frames": 6},
                {"code": "SUBTITLE_GAP", "start_frame": 72, "end_frame": 73, "frames": 1},
                {"code": "SHORT_MUSIC_CUE", "start_frame": 144, "end_frame": 145, "id": "M1"},
                {"code": "SHORT_MUSIC_CUE", "start_frame": 144, "end_frame": 145, "id": "M2"},
            ],
            "continuous_motion_observations": [
                {"start_frame": 20, "end_frame": 28, "source_frame_start": 260, "source_frame_end": 268}
            ],
            "deliberate_transitions": [{"code": "FADE_IN", "start_frame": 0, "end_frame": 12}],
        }
        frame_cmp = {
            "fps": "24",
            "status": "FAIL",
            "findings": [
                {"code": "SOURCE_PROGRAM_FRAME_MISMATCH", "start_frame": 24, "end_frame": 26, "frames": 2, "source_frame_range": [264, 265], "max_mae": 31.4, "threshold": 5.0},
                {"code": "DUPLICATE_OR_DROPPED_FRAME", "start_frame": 168, "end_frame": 176, "frames": 8},
            ],
            "fade_transitions_detected": [{"start_frame": 0, "end_frame": 10}],
        }
        seg_sync = {
            "gate": "FAIL",
            "candidate_sha256": media_sha,
            "audio_event_sync": {
                "status": "FAIL",
                "failures": [{"id": "K2", "program_sec": 6.5, "duration": 2.0, "lag_ms": 145.0, "correlation": 0.91}],
            },
        }
        cut_audit = {
            "checks": [{"segment_id": "K2", "program_sec": 6.0, "inside_spoken_word": True, "word": "所以"}]
        }

        report = ear.build_auto_review_report(
            None,
            plan,
            media_sha256=media_sha,
            automated_qa={"plan_hash": plan_hash, "review_sha256": media_sha},
            cut_continuity_doc=cc_doc,
            segment_sync=seg_sync,
            frame_comparison=frame_cmp,
            cut_audit=cut_audit,
            top_n=6,
        )

        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["stale_evidence_errors"], [])
        self.assertEqual(report["dimensions"]["dialogue_audio_sync"]["status"], "FAIL")
        self.assertEqual(report["dimensions"]["transition_logic"]["status"], "FAIL")
        self.assertEqual(report["dimensions"]["human_lipsync"]["status"], "HUMAN_REQUIRED")
        self.assertEqual(report["dimensions"]["subjective_audio_aesthetics"]["status"], "HUMAN_REQUIRED")

        # 相邻同因重复（M1/M2）被聚合，同时 raw_issues 100% 保留
        self.assertLess(report["counts"]["grouped_total"], report["counts"]["raw_total"])
        short_music_groups = [g for g in report["grouped_issues"] if g["code"] == "SHORT_MUSIC_CUE"]
        self.assertEqual(len(short_music_groups), 1)
        self.assertEqual(short_music_groups[0]["merged_count"], 2)

        # SUBTITLE_GAP 归类到 subtitle_readability，且不混同画面闪帧
        gap_items = [r for r in report["raw_issues"] if r["code"] == "SUBTITLE_GAP"]
        self.assertEqual(len(gap_items), 1)
        self.assertEqual(gap_items[0]["category"], "subtitle_readability")
        self.assertIn("不等于画面闪帧", gap_items[0]["confidence_basis"])

        # 原片区间反查准确：节目 1.0..1.083s 落在 K1 (source 10..16s) -> source 11.0..11.083s
        mismatch = next(r for r in report["raw_issues"] if r["code"] == "SOURCE_PROGRAM_FRAME_MISMATCH")
        self.assertEqual(mismatch["source_range_sec"], [11.0, 11.083])

        # 超宽字幕带可执行 replace_subtitle 补丁建议
        width_issue = next(r for r in report["raw_issues"] if r["code"] == "SUBTITLE_LINE_WIDTH_EXCEEDED")
        patch = width_issue["suggested_action"].get("proposed_patch")
        self.assertIsInstance(patch, dict)
        self.assertEqual(patch["op"], "replace_subtitle")
        self.assertEqual(patch["subtitle_id"], "SUB_01")
        self.assertIn("\n", patch["text"])

        # 正常对照计数保留
        self.assertEqual(report["normal_controls_preserved"]["continuous_source_motion_count"], 1)
        self.assertEqual(report["normal_controls_preserved"]["fade_transitions_count"], 1)

    def test_stale_evidence_rejected_never_false_pass(self) -> None:
        plan = _sample_plan()
        stale_report = ear.build_auto_review_report(
            None,
            plan,
            media_sha256="a" * 64,
            automated_qa={"plan_hash": "0" * 64, "review_sha256": "b" * 64},
            cut_continuity_doc={"fps": "24", "media_sha256": "b" * 64, "findings": []},
            segment_sync={"gate": "PASS", "candidate_sha256": "b" * 64},
        )
        self.assertEqual(stale_report["status"], "FAIL")
        self.assertGreaterEqual(len(stale_report["stale_evidence_errors"]), 3)
        self.assertTrue(any(r["code"] == "STALE_EVIDENCE_REJECTED" for r in stale_report["raw_issues"]))
        # 过期证据不得让同步维度显示 PASS
        self.assertEqual(stale_report["dimensions"]["dialogue_audio_sync"]["status"], "UNKNOWN")

    def test_rework_resolution_diff_and_unmapped_source_stays_none(self) -> None:
        plan_v1 = _sample_plan()
        rep_v1 = ear.build_auto_review_report(None, plan_v1)
        width_issue = next(r for r in rep_v1["raw_issues"] if r["code"] == "SUBTITLE_LINE_WIDTH_EXCEEDED")
        patch = width_issue["suggested_action"]["proposed_patch"]

        # 模拟局部返工：应用 suggested_action 中的 replace_subtitle
        plan_v2 = copy.deepcopy(plan_v1)
        plan_v2["entities"][0]["text"] = patch["text"]
        plan_v2["patch_revision"] = 1
        # 增加一条跨越剪口边界的字幕，确认 source_range_sec 保持 None（绝不补造）
        plan_v2["entities"].append({
            "id": "SUB_CROSS",
            "type": "SUBTITLE",
            "lane": "ZH",
            "start": 5.5,
            "end": 6.8,
            "text": "跨剪口字幕验证未映射保持空",
        })
        rep_v2 = ear.build_auto_review_report(None, plan_v2, previous_report=rep_v1)
        diff = rep_v2["resolution_diff"]
        self.assertIsNotNone(diff)
        self.assertGreaterEqual(diff["resolved_count"], 1)
        self.assertTrue(any(x["code"] == "SUBTITLE_LINE_WIDTH_EXCEEDED" and x["target"] == "SUB_01" for x in diff["resolved"]))
        cross = next(r for r in rep_v2["raw_issues"] if r.get("target_id") == "SUB_CROSS")
        self.assertIsNone(cross["source_range_sec"])

    def test_reviewer_text_packet_blind_isolation_and_source_check_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            job = root / "job"
            pkg_dir = root / "pkg"
            out_dir = root / "packets"
            job.mkdir()
            pkg_dir.mkdir()
            media_sha = hashlib.sha256(b"review-mp4").hexdigest()
            plan = _sample_plan()
            plan_hash = p0.sha256_json(plan)
            vd.write(job / "job_manifest.json", {
                "job_id": "job-r16-test",
                "state": "REVIEW_READY",
                "source_url": "local://sha256/" + plan["source_hash"],
                "review": {"sha256": media_sha, "plan_hash": plan_hash},
            })
            vd.write(job / "QA.json", {"checks": {"loudness": "PASS"}, "pending_human": ["完整观看"]})
            auto_rev = ear.build_auto_review_report(job, plan, media_sha256=media_sha)
            (job / "qa").mkdir()
            vd.write(job / "qa/automated.json", {
                "plan_hash": plan_hash,
                "review_sha256": media_sha,
                "auto_review": auto_rev,
            })

            sub_path = pkg_dir / "subtitles.json"
            map_path = pkg_dir / "mapping.json"
            vd.write(sub_path, [{"id": "C1", "start": 0.2, "end": 3.0, "zh": "示例字幕"}])
            vd.write(map_path, [{"id": "K1", "start": 0.0, "end": 6.0, "source_range": {"in_sec": 10, "out_sec": 16}}])
            pkg_path = pkg_dir / "package.json"
            vd.write(pkg_path, {
                "identity": {"media_sha256": media_sha},
                "duration": 12.0,
                "base_evidence": str(pkg_dir),
                "director_job": str(job),
                "chapters": [{"id": "CH1", "start": 0.0, "end": 12.0, "title": "Chapter 1"}],
                "focus_ranges": [],
                "artifact_hashes": {
                    str(sub_path.resolve()): p0.sha256_file(sub_path),
                    str(map_path.resolve()): p0.sha256_file(map_path),
                },
            })

            # 1. independent 盲审阶段绝不能泄露 auto_review 或 later_technical_qa
            indep_path = text_packet.export(pkg_path, out_dir, phase="independent")
            indep_doc = json.loads(indep_path.read_text(encoding="utf-8"))
            self.assertNotIn("later_technical_qa", indep_doc)
            self.assertNotIn("auto_review", indep_doc)

            # 2. source_check 后期核对阶段携带当前版本绑定的 auto_review_summary
            src_path = text_packet.export(pkg_path, out_dir, phase="source_check")
            src_doc = json.loads(src_path.read_text(encoding="utf-8"))
            summary = src_doc["later_technical_qa"].get("auto_review_summary")
            self.assertIsInstance(summary, dict)
            self.assertEqual(summary["counts"]["raw_total"], auto_rev["counts"]["raw_total"])
            self.assertEqual(summary["dimensions"]["human_lipsync"]["status"], "HUMAN_REQUIRED")

    def test_workbench_snapshot_exposes_auto_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs_root = root / "jobs"
            job = vd.intake(
                "local://sha256/" + hashlib.sha256(b"wb-ar").hexdigest(),
                jobs=jobs_root,
                selection={"subject": "Guest", "topic": "Workbench AutoReview", "intent": "new"},
                strict_selection=True,
            )
            plan = _sample_plan()
            vd.write(job / p0.PLAN_NAME, plan)
            snap = swe.build_job_snapshot(job, static_bundle=True)
            self.assertIsInstance(snap.get("auto_review"), dict)
            self.assertGreaterEqual(snap["auto_review"]["counts"]["raw_total"], 1)
            self.assertEqual(snap["auto_review"]["dimensions"]["human_lipsync"]["status"], "HUMAN_REQUIRED")


if __name__ == "__main__":
    unittest.main()
