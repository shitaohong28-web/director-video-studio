"""Regression fixtures for the evidence gates. No media access or model requests."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "tools", ROOT / "modules/video-director-agent", ROOT / "modules/video-reviewer-agent"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import editorial_auto_review as review
import review_capabilities as caps
import video_workflow as wf
import t19_content_sync as sync
import studio_workbench_export as workbench

MEDIA = "1" * 64
OTHER = "2" * 64


def sample_plan():
    return {"source_hash": "a" * 64, "patch_revision": 0, "entities": [], "segments": [
        {"id": "K", "decision": "KEEP", "layer": "primary", "program_in_sec": "0", "target_sec": "3",
         "spec": {"in_sec": "5", "out_sec": "8"}}]}


def receipt(media=MEDIA):
    return sync._segment_receipt({"candidate_sha256": media, "source_sha256": "a" * 64,
                                  "intentional_silence": False},
                                 [{"id":"K","program_in":"0","source_in":"5","duration":"2","corr":0.98,"lag_ms":0}])


class ReviewEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.plan = sample_plan()

    def report(self, **kw):
        return review.build_auto_review_report(None, self.plan, media_sha256=MEDIA, **kw)

    def test_actual_receipt_nested_identity_rejected(self):
        for kw in ({"segment_sync": receipt(OTHER)}, {"automated_qa": {"segment_content_sync": receipt(OTHER)}}):
            report = self.report(**kw)
            self.assertEqual(report["status"], "FAIL")
            self.assertTrue(report["stale_evidence_errors"])
            self.assertEqual(report["dimensions"]["dialogue_audio_sync"]["status"], "UNKNOWN")

    def test_pcm_window_change_fails(self):
        audio = receipt()
        audio["windows"][0]["correlation"] = 0.01
        self.assertTrue(self.report(segment_sync=audio)["stale_evidence_errors"])

    def test_fractional_audio_failure_and_conflict(self):
        audio = {"candidate_sha256": MEDIA, "gate":"PASS", "audio_event_sync":{"status":"FAIL",
                 "failures":[{"program_sec":"3/2","lag_ms":146.0,"duration":"1/2"}]}}
        report = self.report(segment_sync=audio)
        self.assertEqual(report["status"],"FAIL")
        self.assertEqual(report["raw_issues"][0]["program_range_sec"], [1.5,2.0])
        self.assertEqual(self.report(segment_sync={"gate":"FAIL"})["status"], "FAIL")

    def test_no_frame_proof_never_resolves(self):
        first = self.report(frame_comparison={"status":"FAIL","fps":"24","findings":[
            {"code":"SINGLE_FRAME_RETURN","start_frame":31,"end_frame":32}]})
        for incomplete in ({"segment_sync":{"gate":"UNKNOWN"}}, {"frame_comparison":{"status":"UNKNOWN","findings":[]}},
                           {"frame_comparison":{"status":"PASS","compared_primary_frames":0,"findings":[]}}):
            now = self.report(previous_report=first, **incomplete)
            self.assertNotEqual(now["status"],"PASS")
            self.assertEqual(now["dimensions"]["transition_logic"]["status"],"UNKNOWN")
            self.assertEqual(now["resolution_diff"]["resolved_count"],0)
            self.assertEqual(now["resolution_diff"]["unverified_count"],1)

    def test_cut_basis_uses_real_boundary_and_continuous_exception(self):
        edge = {"safe":False, "inside_spoken_word":True,"requested_sec":8.0}
        self.plan["segments"][0]["evidence"] = {"cut_basis":{"boundaries":{"out":edge}}}
        report = self.report(cut_audit={"cut_checks":1,"boundaries":2})
        issue, = report["raw_issues"]
        self.assertEqual(issue["code"], "WORD_SPLIT_CUT")
        self.assertEqual(issue["program_range_sec"][0],3)
        edge.update(continuous_source=True,safe=True)
        self.assertNotIn("WORD_SPLIT_CUT", [i["code"] for i in self.report()["raw_issues"]])

    def test_no_model_name_can_claim_real_playback(self):
        consent = {"granted":True, "authorized_by":"owner","scope":"candidate_review",
                   "account_boundary":"user_owned_account","media_sha256":MEDIA}
        for media, plan in ((None,None),(OTHER,OTHER),(MEDIA,OTHER)):
            result = caps.detect_review_capabilities("gpt-6.3-astra", enable_native_av=True,
                         privacy_policy="USER_AUTHORIZED_NATIVE_AV", media_consent=consent,
                         media_sha256=media, plan_hash=plan)
            self.assertFalse(result["capabilities"]["can_claim_real_audiovisual_viewing"])
            if not media or media != MEDIA:
                self.assertEqual(result["active_review_mode"], caps.MODE_STANDARD)
            self.assertEqual(result["execution_status"], "NOT_RUN")
        with self.assertRaises(ValueError):
            caps.build_native_av_review_contract(plan_hash=OTHER, media_sha256=MEDIA,
                   capability_report={"active_review_mode":caps.MODE_ASTRA_NATIVE_AV})

    def test_unavailable_media_in_workbench_cannot_claim_ready(self):
        for mode in ("MEDIA_UNAVAILABLE","NO_CURRENT_CANDIDATE","MEDIA_HASH_MISMATCH"):
            entry = {"mode":mode,"sha256":MEDIA,"playable":False,"bytes":0}
            self.assertFalse(workbench.has_verified_media(entry))
            with tempfile.TemporaryDirectory() as tmp:
                self.assertIsNone(workbench.bound_editorial_qa(Path(tmp), {}, entry, OTHER))

    def test_missing_source_compare_and_old_binding_fail_closed(self):
        frame = {"status":"PASS","compared_primary_frames":72,"total_frames":72,"media_sha256":OTHER}
        self.assertEqual(self.report(frame_comparison=frame)["status"],"FAIL")
        self.assertNotEqual(self.report(segment_sync={"gate":"PASS"})["status"],"PASS")
