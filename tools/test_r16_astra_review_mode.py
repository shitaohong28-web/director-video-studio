"""R16+ GPT-6.3 Astra 可选原生音视频审片模式、能力检测与审片隔离边界测试。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
REVIEWER = ROOT / "modules/video-reviewer-agent"
for _p in (TOOLS, REVIEWER):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import review_capabilities as rcap
import text_packet as tp


class R16AstraReviewModeTests(unittest.TestCase):
    def test_exact_astra_model_matching(self):
        for good in ("gpt-6.3-astra", "GPT-6.3 Astra", "openai/gpt-6.3-astra-preview", "gpt_6.3_astra"):
            self.assertTrue(rcap.is_gpt_6_3_astra(good), msg=good)
        for bad in ("", None, "gpt-4o", "gpt-6.3-mini", "claude-4", "astra-fake", "standard-text-reviewer"):
            self.assertFalse(rcap.is_gpt_6_3_astra(bad), msg=str(bad))

    def test_non_astra_model_cannot_claim_real_audiovisual_viewing(self):
        media_sha = hashlib.sha256(b"demo-media").hexdigest()
        cap = rcap.detect_review_capabilities(
            model_name="gpt-4o",
            enable_native_av=True,
            privacy_policy="USER_AUTHORIZED_NATIVE_AV",
            media_consent={
                "granted": True,
                "authorized_by": "creator",
                "scope": "review",
                "account_boundary": "user_owned_account",
                "media_sha256": media_sha,
            },
            media_sha256=media_sha,
        )
        self.assertEqual(cap["active_review_mode"], rcap.MODE_STANDARD)
        self.assertFalse(cap["capabilities"]["native_audio_video_inspection"])
        self.assertFalse(cap["capabilities"]["can_claim_real_audiovisual_viewing"])
        self.assertTrue(cap["capabilities"]["human_final_approval_required"])
        self.assertTrue(any("MODEL_WITHOUT_NATIVE_AV" in r for r in cap["downgrade_reasons"]))

    def test_astra_downgrades_without_privacy_opt_in_or_current_hash_consent(self):
        media_sha = hashlib.sha256(b"cand-v2").hexdigest()
        stale_sha = hashlib.sha256(b"cand-v1").hexdigest()

        # 本地隐私隔离边界下自动降级
        cap_local = rcap.detect_review_capabilities(
            model_name="gpt-6.3-astra",
            enable_native_av=True,
            privacy_policy="LOCAL_MEDIA_ONLY",
            media_sha256=media_sha,
        )
        self.assertEqual(cap_local["active_review_mode"], rcap.MODE_STANDARD)
        self.assertTrue(cap_local["downgraded"])
        self.assertFalse(cap_local["capabilities"]["can_claim_real_audiovisual_viewing"])

        # 旧哈希授权自动拦截降级
        cap_stale = rcap.detect_review_capabilities(
            model_name="gpt-6.3-astra",
            enable_native_av=True,
            privacy_policy="USER_AUTHORIZED_NATIVE_AV",
            media_consent={
                "granted": True,
                "authorized_by": "creator",
                "scope": "review",
                "account_boundary": "user_owned_account",
                "media_sha256": stale_sha,
            },
            media_sha256=media_sha,
        )
        self.assertEqual(cap_stale["active_review_mode"], rcap.MODE_STANDARD)
        self.assertFalse(cap_stale["media_consent_verified"])

    def test_astra_opt_in_active_and_contract_stale_hash_rejection(self):
        media_sha = hashlib.sha256(b"cand-v3").hexdigest()
        plan_hash = hashlib.sha256(b"plan-v3").hexdigest()
        cap_ok = rcap.detect_review_capabilities(
            model_name="GPT-6.3 Astra",
            enable_native_av=True,
            privacy_policy="USER_AUTHORIZED_NATIVE_AV",
            media_consent={
                "granted": True,
                "authorized_by": "creator_self",
                "scope": "candidate_review",
                "account_boundary": "user_owned_account",
                "media_sha256": media_sha,
            },
            media_sha256=media_sha,
            plan_hash=plan_hash,
        )
        self.assertEqual(cap_ok["active_review_mode"], rcap.MODE_ASTRA_NATIVE_AV)
        self.assertTrue(cap_ok["capabilities"]["native_audio_video_inspection"])
        self.assertTrue(cap_ok["capabilities"]["human_final_approval_required"])
        self.assertFalse(cap_ok["account_and_privacy_boundary"]["credentials_stored_in_repo"])

        contract = rcap.build_native_av_review_contract(
            plan_hash=plan_hash,
            media_sha256=media_sha,
            capability_report=cap_ok,
            focus_ranges=[[0.0, 4.0]],
        )
        self.assertEqual(contract["status"], "READY_FOR_USER_AUTHORIZED_NATIVE_AV_REVIEW")
        self.assertTrue(contract["human_final_approval_required"])

        # 候选媒体哈希变更后必须拒绝复用旧能力契约
        with self.assertRaises(ValueError):
            rcap.build_native_av_review_contract(
                plan_hash=plan_hash,
                media_sha256=hashlib.sha256(b"cand-v4").hexdigest(),
                capability_report=cap_ok,
            )

    def test_reviewer_text_packet_exposes_capabilities_only_in_source_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = root / "director-job"
            ev_dir = root / "evidence"
            out_dir = root / "packets"
            job.mkdir(parents=True)
            ev_dir.mkdir(parents=True)
            media_sha = hashlib.sha256(b"review-master-bytes").hexdigest()
            plan_hash = hashlib.sha256(b"plan-bytes").hexdigest()

            (job / "job_manifest.json").write_text(json.dumps({
                "job_id": "astra-packet-test",
                "review": {"sha256": media_sha, "plan_hash": plan_hash, "path": "REVIEW_MASTER.mp4"},
                "review_capabilities_config": {
                    "model_name": "gpt-6.3-astra",
                    "enable_native_av": True,
                    "privacy_policy": "LOCAL_MEDIA_ONLY",
                },
            }), encoding="utf-8")
            (ev_dir / "subtitles.json").write_text(json.dumps([
                {"id": "SUB_1", "start": 0.2, "end": 2.0, "zh": "测试字幕一"}
            ], ensure_ascii=False), encoding="utf-8")
            (ev_dir / "mapping.json").write_text(json.dumps([
                {"id": "K1", "start": 0.0, "end": 3.0, "source_range": {"in_sec": "0", "out_sec": "3"}}
            ]), encoding="utf-8")
            pkg = ev_dir / "package.json"
            pkg.write_text(json.dumps({
                "director_job": str(job),
                "base_evidence": str(ev_dir),
                "duration": 3.0,
                "identity": {"media_sha256": media_sha},
                "chapters": [{"id": "CH1", "start": 0.0, "end": 3.0, "title": "Ch1"}],
                "focus_ranges": [[0.0, 3.0]],
            }), encoding="utf-8")

            ind_path = tp.export(pkg, out_dir, phase="independent")
            ind_doc = json.loads(ind_path.read_text(encoding="utf-8"))
            self.assertNotIn("later_technical_qa", ind_doc)
            self.assertNotIn("review_capabilities", ind_doc)

            sc_path = tp.export(pkg, out_dir, phase="source_check")
            sc_doc = json.loads(sc_path.read_text(encoding="utf-8"))
            rc = sc_doc["later_technical_qa"]["review_capabilities"]
            self.assertEqual(rc["declared_model"], "gpt-6.3-astra")
            self.assertEqual(rc["active_review_mode"], rcap.MODE_STANDARD)
            self.assertTrue(rc["downgraded"])


if __name__ == "__main__":
    unittest.main()
