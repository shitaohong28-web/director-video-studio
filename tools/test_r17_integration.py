"""Cross-entry regressions with synthetic text and integer luminance buffers.

These tests do not attest to any real render, human decision or native model call.
"""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for folder in ("tools", "modules/video-director-agent", "modules/video-reviewer-agent"):
    sys.path.insert(0, str(ROOT / folder))
import director
import editorial_auto_review as ear
import media_policy
import studio_budget
import studio_interview_draft as entry
import subtitle_recheck as reflow
import topic_guard as guard
import work_index
import workflow_orchestrator as flow
import video_workflow as wf
import text_packet


class EntryPoints(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="工作室 验收 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "user/.studio"
        self.home.mkdir(parents=True)
        self.jobs = self.root / "user/.studio-workspace/director-jobs"
        self.jobs.mkdir(parents=True)
        self.config = self.home / "environment.json"
        self.index = self.home / "works_index.json"
        self.config.write_text(json.dumps({"director_jobs": str(self.jobs)}), "utf-8")
        env = patch.dict(os.environ, {"VIDEO_DIRECTOR_HOME": str(self.home),
                                      "VIDEO_DIRECTOR_WORK_INDEX": str(self.index)})
        env.start()
        self.addCleanup(env.stop)
        for key in ("VIDEO_DIRECTOR_INDEX_ONLY", "VIDEO_DIRECTOR_ENVIRONMENT_CONFIG",
                    "VIDEO_DIRECTOR_HISTORY_ROOTS", "VIDEO_STUDIO_OUTPUT_ROOT"):
            os.environ.pop(key, None)

    def test_new_user_never_scans_ancestors_or_siblings(self):
        other = self.root / "other/old"
        other.mkdir(parents=True)
        (other / "STATE.json").write_text('{"state":"FINALIZED"}', "utf-8")
        self.assertEqual(guard.default_roots(), [self.jobs])
        self.assertEqual(guard.history(), [])
        job = director.intake("local://sha256/" + "5"*64, jobs=self.jobs, selection={
            "subject":"测试人物", "topic":"新装工程", "intent":"new"})
        self.assertTrue((job / "job_manifest.json").is_file())
        guard.refresh_index()
        self.assertEqual(len(work_index.load_records()), 1)
        self.assertEqual(guard.assess({"subject":"测试人物","topic":"新装工程"},
                                      source_url="local://sha256/" + "5"*64)["status"],
                         "DUPLICATE_SELECTION_BLOCKED")

    def test_empty_snapshot_requires_completed_scan(self):
        with patch.dict(os.environ, {"VIDEO_DIRECTOR_INDEX_ONLY":"1"}):
            with self.assertRaises(guard.TopicSelectionError):
                guard.history()
            work_index.save_index([], {"scan_completed":False})
            with self.assertRaises(guard.TopicSelectionError):
                guard.history()
            guard.refresh_index()
            self.assertEqual(guard.history(), [])

    def test_one_config_for_explicit_history_and_accounting(self):
        chosen = self.root / "config/alternate.json"
        chosen.parent.mkdir()
        selection = self.root / "selected"
        selection.mkdir()
        chosen.write_text(json.dumps({"director_jobs":str(selection),"local_token_budget_enforcement":False}),
                          encoding="utf-8")
        os.environ["VIDEO_DIRECTOR_ENVIRONMENT_CONFIG"] = str(chosen)
        self.assertEqual(guard.default_roots(), [selection])
        self.assertFalse(studio_budget.enforcement_enabled())
        chosen.write_text('{"director_jobs":"a","director_jobs":"b"}', encoding="utf-8")
        for fn in (guard.default_roots, studio_budget.enforcement_enabled):
            with self.assertRaises(ValueError):
                fn()

    def test_text_only_job_cannot_rebind_to_video(self):
        media = self.root / "new.bin"
        media.write_bytes(b"demo")
        (self.root / "imported_research.json").write_text(json.dumps({
            "meta":{"origin":"local_user_import", "source_url":"local://sha256/"+wf.sha256_file(media),
                    "imported_media":None}}), "utf-8")
        with self.assertRaisesRegex(ValueError, "原片"):
            entry.validate_import(self.root, media, wf.sha256_file(media))

    def test_missing_interview_evidence_stops_orchestrator(self):
        import chunk_cache as cache
        (self.root / wf.PLAN_NAME).write_text(
            '{"workflow":{"content_profile":"interview"}}', "utf-8")
        report = {"scope":"complete_candidate", "automated_pass":True, "frames":[{}],
                  "qa_contract":flow.CANDIDATE_QA_CONTRACT, "p0_contract":cache.P0_CONTRACT_VERSION}
        with patch.object(flow, "require_candidate_qa_checks", return_value=None):
            self.assertFalse(flow._complete_qa(self.root, report, {}))
        with self.assertRaises(ValueError):
            ear.verify_job_editorial_pass(self.root, report)

    def test_unregistered_positive_report_never_reaches_reviewer(self):
        ph, mh = "5"*64, "3"*64
        manifest = {"review":{"plan_hash":ph,"sha256":mh}}
        path = self.root / "qa/automated.json"
        path.parent.mkdir()
        qa = {"plan_hash":ph,"review_sha256":mh,"automated_pass":True,
              "auto_review":{"plan_hash":ph,"media_sha256":mh,"status":"PASS","engine_version":ear.VERSION}}
        path.write_text(json.dumps(qa),"utf-8")
        self.assertIsNone(text_packet._bound_auto_summary(self.root, manifest, mh))
        manifest["stages"] = {"qa":{"status":"DONE","output_hashes":{str(path):wf.sha256_file(path)}}}
        with self.assertRaises(ValueError):
            text_packet._bound_auto_summary(self.root, manifest, mh)
        qa["auto_review"]["plan_hash"] = "1"*64
        path.write_text(json.dumps(qa),"utf-8")
        self.assertIsNone(text_packet._bound_auto_summary(self.root, manifest, mh))

    def test_only_single_layout_change_can_be_measured(self):
        before = {"patch_revision":0, "entities":[
            {"id":"S1","type":"SUBTITLE","start":0,"end":3,"text":"原文没有改变。"}]}
        after = copy.deepcopy(before)
        after.update(patch_revision=1, updated_at="now")
        after["entities"][0]["text"] = "原文没有\n改变。"
        command = {"op":"replace_subtitle", "subtitle_id":"S1","text":after["entities"][0]["text"]}
        self.assertTrue(reflow._matches_reflow(before,after,command))
        after["entities"][0]["end"] = 4
        self.assertFalse(reflow._matches_reflow(before,after,command))
        after["entities"][0].update(end=3,text="原文已经\n改变。")
        self.assertFalse(reflow._matches_reflow(before,after,dict(command,text=after["entities"][0]["text"])))


class PictureControls(unittest.TestCase):
    # Simulate 1/8 of the image moving by two levels per step. The
    # frame delta is only 0.25 but motion across the span is clear.
    def compare(self, source, program):
        n = len(source)
        plan = {"segments":[{"id":"K1","layer":"primary","decision":"KEEP",
                "program_in_sec":"0","target_sec":str(n), "spec":{"in_sec":"0","out_sec":str(n)}}]}
        def pack(rows):
            return b"".join(bytes([i]+[127]*7) for i in rows)
        with patch.object(media_policy,"require_isolated"), patch.object(media_policy,"offline_environment",
                        return_value={}), patch.object(ear.subprocess,"check_output", side_effect=[pack(source),pack(program)]):
            return ear.compare_source_and_program_frames("source","program",plan,fps_rational="1",
                                                         total_frames=n, width=8, height=1)

    def test_slow_motion_is_not_a_hold(self):
        source = list(range(20,84,2))
        report = self.compare(source,source)
        self.assertEqual(report["status"],"PASS")
        item, = report["slow_motion_windows"]
        self.assertGreater(item["source_span_delta"],2.0)
        self.assertEqual(item["program_span_delta"],item["source_span_delta"])

    def test_small_moving_region_does_not_disappear_in_the_frame_average(self):
        motion = list(range(20, 32))
        report = self.compare(motion, [20]*12)
        problem, = report["findings"]
        self.assertLess(problem["source_span_delta"], 2)
        self.assertGreater(problem["motion_loss_tile"]["source_delta"], 5)
        self.assertEqual(problem["motion_loss_tile"]["program_delta"], 0)
        self.assertEqual(self.compare(motion,motion)["status"], "PASS")

    def test_real_freeze_and_static_control_remain_distinct(self):
        held = [24]*16
        self.assertEqual(self.compare(held,held)["status"],"PASS")
        report = self.compare(list(range(24,56,2)),held)
        self.assertEqual(report["status"],"FAIL")
        problem, = report["findings"]
        self.assertEqual(problem["code"],"DUPLICATE_OR_DROPPED_FRAME")
        self.assertEqual(problem["program_span_delta"],0)
        self.assertEqual(problem["frames"],16)


if __name__ == "__main__":
    unittest.main()
