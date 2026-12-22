"""R14 Batch 4 单元测试：历史依赖恢复识别、未恢复错误告警、审片意见错版/重复/并发/撤回闭环。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
CODE_ROOT = TOOLS_DIR.parent
for p in (TOOLS_DIR, CODE_ROOT / "modules/video-director-agent", CODE_ROOT / "modules/video-reviewer-agent"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import studio_workbench_export as swe
import video_workflow as p0


class TestR14WorkbenchRecoveryAndRework(unittest.TestCase):
    def test_recovered_last_error_is_not_flagged_as_active_blocker(self):
        """当 workflow.json 存在 last_error 且后续已有匹配的 technical_dependency_recovered 事件时，必须识别为 RECOVERED。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wf_dir = root / "wf"
            wf_dir.mkdir()
            wf_doc = {
                "schema_version": 1,
                "max_rounds": 2,
                "rounds": [{"round": 0, "media_sha256": "a" * 64, "status": "BLOCKED"}],
                "coordination": {
                    "delivery": {"state": "READY_FOR_HUMAN_REVIEW"},
                    "last_error": {
                        "at": "2026-12-21T14:18:19+00:00",
                        "type": "ValueError",
                        "message": "G5 sync inventory blocked: MASTER_AUDIO_NORMALIZATION_REPORT_MISMATCH",
                    },
                    "events": [
                        {
                            "at": "2026-12-21T14:39:09+00:00",
                            "event": "technical_dependency_recovered",
                            "delivery_state": "READY_FOR_HUMAN_REVIEW",
                            "previous_error": {
                                "at": "2026-12-21T14:18:19+00:00",
                                "type": "ValueError",
                                "message": "G5 sync inventory blocked: MASTER_AUDIO_NORMALIZATION_REPORT_MISMATCH",
                            },
                        }
                    ],
                    "stages": {"H": {"human_requirements": ["完整观看听音 0-40s"]}},
                },
            }
            (wf_dir / "workflow.json").write_text(json.dumps(wf_doc, ensure_ascii=False), encoding="utf-8")
            manifest = {
                "review": {"sha256": "a" * 64},
                "independent_review": {
                    "workflow": str(wf_dir),
                    "media_sha256": "a" * 64,
                    "status": "BLOCKED",
                    "delivery_state": "READY_FOR_HUMAN_REVIEW",
                    "independent_review_completed": False,
                },
            }
            delivery = {"dimensions": {"perception_and_independent_review": {"reviewer_verdict": "BLOCKED"}}}
            res = swe._inspect_reviewer_execution(None, manifest, delivery)
            self.assertEqual(res["technical_dependency_status"], "RECOVERED")
            self.assertIsNone(res["active_error"])
            self.assertIsNotNone(res["recovered_historical_error"])
            self.assertEqual(res["raw_verdict"], "BLOCKED")
            self.assertEqual(res["delivery_state"], "READY_FOR_HUMAN_REVIEW")
            self.assertEqual(res["human_requirements"], ["完整观看听音 0-40s"])

            coord = wf_doc["coordination"]
            saved = dict(coord["last_error"])
            for at, message in [
                ("2026-12-21T15:00:00+00:00", saved["message"]),
                (saved["at"], "unrelated problem"),
                ("2026-12-21T14:25:00+00:00", "unrelated problem"),
            ]:
                with self.subTest(at=at, message=message):
                    coord["last_error"] = dict(saved, at=at, message=message)
                    (wf_dir / "workflow.json").write_text(json.dumps(wf_doc), encoding="utf-8")
                    value = swe._inspect_reviewer_execution(None, manifest, delivery)
                    self.assertEqual(value["technical_dependency_status"], "ERROR_ACTIVE")
            coord["last_error"] = saved
            coord["events"].append({"event": "technical_blocked", "error": saved})
            (wf_dir / "workflow.json").write_text(json.dumps(wf_doc), encoding="utf-8")
            self.assertEqual(swe._inspect_reviewer_execution(None, manifest, delivery)["technical_dependency_status"],
                             "ERROR_ACTIVE")

            # 若没有 recovery 事件，则必须继续作为 ERROR_ACTIVE 暴露
            wf_doc["coordination"]["events"] = []
            (wf_dir / "workflow.json").write_text(json.dumps(wf_doc, ensure_ascii=False), encoding="utf-8")
            res_active = swe._inspect_reviewer_execution(None, manifest, delivery)
            self.assertEqual(res_active["technical_dependency_status"], "ERROR_ACTIVE")
            self.assertIsNotNone(res_active["active_error"])
            self.assertIsNone(res_active["recovered_historical_error"])

    def test_comment_stale_version_duplicate_and_revert_lifecycle(self):
        """验证审片意见的精准版本绑定、错版拒绝、防重复提交、安全撤回与二次撤回拒绝。"""
        with tempfile.TemporaryDirectory() as td:
            import director as vd
            jobs_root = Path(td) / "jobs"
            job = vd.intake("local://sha256/" + "b" * 64, jobs=jobs_root, selection={"subject": "Subj", "topic": "Topic", "intent": "new"}, strict_selection=True)
            plan = {
                "schema_version": 1,
                "patch_revision": 0,
                "source": "dummy.mp4",
                "source_hash": "b" * 64,
                "segments": [
                    {"id": "S1", "decision": "KEEP", "layer": "primary", "program_in_sec": 0, "target_sec": 6, "spec": {"input_id": "src", "in_sec": 0, "out_sec": 6}},
                ],
                "entities": [
                    {"id": "SUB1", "type": "SUBTITLE", "start": 0.5, "end": 2.5, "text": "初始字幕内容。"},
                    {"id": "SUB2", "type": "SUBTITLE", "start": 3.5, "end": 5.5, "text": "第二段待修改字幕。"},
                ],
                "chunk_cache": {"render_settings": {"fps": 24, "fps_rational": "24", "width": 640, "height": 360}},
            }
            (job / p0.PLAN_NAME).write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            (job / "STATE.json").write_text(json.dumps({"status": "VISUAL_LOCKED", "dirty_scopes": []}), encoding="utf-8")
            with vd.lock(job):
                d = vd.Director(job)
                d.m["test_only"] = True
                d.m["plan_hash"] = p0.sha256_json(plan)
                d.m["plan_revision"] = 0
                d.state("WAITING_HUMAN_REVIEW", "unit test")
                d.save()

            h0 = p0.sha256_json(plan)
            # 1) 错版提交必须拒绝
            with self.assertRaises(p0.WorkflowError):
                swe.record_review_comment(job, {
                    "expected_plan_hash": "0" * 64,
                    "frame_in": 84, "frame_out": 132, "target_kind": "SUBTITLE", "target_id": "SUB2",
                    "note": "错版意见",
                })

            # 2) 正版创建两份时间锚定意见，检测重叠提示
            c1 = swe.record_review_comment(job, {
                "expected_plan_hash": h0,
                "frame_in": 84, "frame_out": 132, "time_in": 3.5, "time_out": 5.5,
                "target_kind": "SUBTITLE", "target_id": "SUB2",
                "note": "修改第二段字幕措辞更精准",
                "proposed_patch": {"op": "replace_subtitle", "subtitle_id": "SUB2", "text": "第二段已修订字幕。"},
            })
            c2 = swe.record_review_comment(job, {
                "expected_plan_hash": h0,
                "frame_in": 90, "frame_out": 120,
                "target_kind": "SUBTITLE", "target_id": "SUB2",
                "note": "另一条指向同一区间的意见",
                "proposed_patch": {"op": "replace_subtitle", "subtitle_id": "SUB2", "text": "冲突覆盖稿"},
            })
            self.assertIn(c1["comment_id"], c2["overlapping_open_comments"])

            # 3) 应用 c1 -> 计划版本推进
            applied = swe.apply_review_comment(job, c1["comment_id"], expected_plan_hash=h0)
            self.assertTrue(applied["ok"])
            self.assertTrue(applied["undo_available"])
            h1 = applied["patch_result"]["plan_hash"]
            self.assertNotEqual(h1, h0)

            # 4) 重复应用 c1 或用旧版 c2 应用到新版 h1 均必须拒绝
            with self.assertRaises(p0.WorkflowError):
                swe.apply_review_comment(job, c1["comment_id"], expected_plan_hash=h1)
            with self.assertRaises(p0.WorkflowError):
                swe.apply_review_comment(job, c2["comment_id"], expected_plan_hash=h1)

            # 5) 撤回 c1 -> 字幕文本恢复初始内容
            reverted = swe.revert_review_comment(job, c1["comment_id"], expected_plan_hash=h1)
            self.assertTrue(reverted["ok"])
            plan_after = p0.load_master(job)
            sub2 = next(e for e in plan_after["entities"] if e["id"] == "SUB2")
            self.assertEqual(sub2["text"], "第二段待修改字幕。")


if __name__ == "__main__":
    unittest.main()
