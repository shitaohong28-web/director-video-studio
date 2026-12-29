"""Opaque test bytes only. No production, media decoder, native event or real approval."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import studio_workbench_export as workbench
import studio_workbench_server as server
import director as vd
import studio_pipeline as pipeline


class Delivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.job = job = Path(temp.name).resolve()
        self.media = job / "REVIEW_MASTER.mp4"
        self.media.write_bytes(b"synthetic opaque bytes")
        self.final = job / "FINAL_MASTER.mp4"
        self.sha = vd.filehash(self.media)
        self.source = {"media_path": str(self.media), "sha256": self.sha,
                       "rights": {"editable": True, "basis": "synthetic fixture"}}
        self.put("source_manifest.json", self.source)
        plan = {"source_hash": self.sha, "patch_revision": 1, "segments": [], "entities": [], "tracks": {}}
        self.put(vd.p0.PLAN_NAME, plan)
        self.plan = vd.digest(plan)
        self.state = {"status": "VISUAL_LOCKED", "dirty_scopes": [], "history": [], "artifacts": {}}
        self.put(vd.p0.STATE_NAME, self.state)
        self.put("qa/automated.json", {})
        self.put(vd.p0.QA_NAME, {"checks": {}})
        self.put(vd.revision_tx.P0, {"status": "PASS", "key": {
            "output_sha256": self.sha, "binding": {"plan_hash": self.plan}}})
        self.put("job_manifest.json", {"schema_version": 1, "job_id": "fiction", "state": "WAITING_HUMAN_REVIEW",
            "source_url": "fixture://example", "identity": {}, "stages": {},
            "review": {"path": str(self.media), "sha256": self.sha, "plan_hash": self.plan}})
        self.d = vd.Director(job, read_only=True)
        self.token = f"REVIEW-{self.sha[:12]}-{self.plan[:12]}"
        self.payload = {"review_sha256": self.sha, "plan_hash": self.plan, "watched_full": True,
                        "origin": "human_user", "decision": "approve",
                        "statement": f"I watched all of {self.token} and approve FINAL"}
        self.enterContext(patch.object(vd.chunks, "require_project_certification",
                                       side_effect=AssertionError("unexpected media probe")))
        self.enterContext(patch.object(vd, "require_local_media_isolation",
                                       side_effect=AssertionError("unexpected media worker")))

    def put(self, name, value):
        path = self.job / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def files(self):
        return {f.relative_to(self.job): f.read_bytes() for f in self.job.rglob("*") if f.is_file()}

    def ready(self):
        self.enterContext(patch.object(pipeline, "candidate_qa", return_value={
            "status": "PASS", "dirty_scopes": [], "blockers": [], "failed_or_pending": {}}))
        self.enterContext(patch.object(pipeline, "review_status", return_value="READY_FOR_HUMAN_REVIEW"))
        self.enterContext(patch.object(self.d, "_certify_delivery_candidate", return_value={"status": "PASS"}))

    def assert_no_prompt(self):
        doc = self.d.delivery_manifest()
        self.assertEqual(doc["delivery_status"], "NOT_READY")
        self.assertFalse(doc["exact_approval_phrases"])
        self.assertIsNone(doc["candidate_token"])
        self.assertNotIn("批准生成 FINAL", self.d._delivery_bytes().decode())
        result = self.d.verify_approval_candidate(self.payload)
        self.assertFalse(result["eligible"])
        self.assertIsNone(result["candidate_token"])
        self.assertEqual(result["expected_statements"], [])
        return doc

    def test_pending_gate_hold_test_job_and_approval_cannot_issue_a_prompt(self):
        with patch.object(self.d, "_certify_delivery_candidate", return_value={"status": "PASS"}):
            self.assert_no_prompt()
        self.ready()
        self.assertIn(self.payload["statement"], self.d.delivery_manifest()["exact_approval_phrases"])
        for override in ({"operator_hold": {"active": True}}, {"test_only": True},
                         {"approval": {"decision": "approve"}}, {"freeze": {"path": "pending"}}):
            with self.subTest(override=override), patch.dict(self.d.m, override):
                self.assert_no_prompt()
        with patch.dict(self.d.m, {"source_url": "local://sha256/" + self.sha}):
            trial = self.d.delivery_manifest()
            self.assertEqual(trial["delivery_status"], "READY_FOR_HUMAN_REVIEW")
            self.assertFalse(trial["exact_approval_phrases"])
            self.assertFalse(self.d.verify_approval_candidate(self.payload)["eligible"])
        with patch.dict(self.d.m, {"approval": self.payload}), patch.object(pipeline, "verify_human_event"):
            doc = self.d.delivery_manifest()
            self.assertEqual(doc["dimensions"]["human_approval"]["status"], "APPROVED")
            self.assertFalse(doc["exact_approval_phrases"])
            self.assertNotIn("批准生成 FINAL", self.d._delivery_bytes().decode())
            self.assertFalse(self.d.verify_approval_candidate(self.payload)["eligible"])

    def test_preflight_requires_live_certification_and_never_probes_from_workbench(self):
        self.ready()
        before = self.files()
        sealed = self.d.verify_approval_candidate(self.payload, verify_sealed_receipt_only=True)
        self.assertIn("LIVE_REVALIDATION_REQUIRED", sealed["blockers"])
        self.assertFalse(sealed["expected_statements"])
        with (patch.object(vd, "require_local_media_isolation"),
              patch.object(self.d, "require_candidate_certification", side_effect=RuntimeError("stale proof")) as cert):
            result = self.d.verify_approval_candidate(self.payload)
            cert.assert_called_once_with(self.media, read_only=True)
            self.assertFalse(result["eligible"])
            self.assertFalse(result["expected_statements"])
            self.assertIsNone(result["candidate_token"])
        self.assertEqual(before, self.files())

    def test_missing_revoked_and_trial_source_grants_stop_before_human_event(self):
        self.ready()
        for rights in (None, {"editable": True}, {"editable": True, "basis": " "},
                       dict(self.source["rights"], revoked=True), dict(self.source["rights"], scope="isolated_test"),
                       dict(self.source["rights"], scope="public_offline_demo")):
            with self.subTest(rights=rights):
                self.put("source_manifest.json", dict(self.source, rights=rights))
                doc = self.assert_no_prompt()
                self.assertIn("PRODUCTION_RIGHTS_REQUIRED", str(doc["delivery_blockers"]))
                with self.assertRaisesRegex(vd.DirectorError, "PRODUCTION_RIGHTS_REQUIRED"):
                    pipeline.verify_final_source(self.d)
        self.put("source_manifest.json", dict(self.source, sha256="a" * 64))
        self.assert_no_prompt()

    def frozen(self, *, version=2):
        # Build only the read-side artifacts. No approve()/finalize(), native logs,
        # human userMessage, or production workflow is created by this fixture.
        self.final.write_bytes(self.media.read_bytes())
        approval = {"review_sha256": self.sha, "plan_hash": self.plan, "fixture": True}
        self.state.update(status="FINAL_MASTER", final_master_frozen=True, final_master_hash=self.sha,
                          final_plan_hash=self.plan, final_patch_revision=1, artifacts={"final_master": self.final.name})
        self.d.m.update(state="FINALIZED", approval=approval)
        if version is None:
            self.d.m["freeze"] = {"path": str(self.final), "sha256": self.sha, "plan_hash": self.plan}
            self.put(vd.p0.STATE_NAME, self.state)
        else:
            intent = {"inputs": self.d._freeze_inputs(approval), "method": "fixture", "at": "fixture"}
            tx = intent["transaction_id"] = vd.digest(intent)
            self.put(vd.FREEZE_INTENT, intent)
            self.state.update(final_freeze_transaction_id=tx, history=[{"to": "FINAL_MASTER", "transaction_id": tx}])
            self.put(vd.p0.STATE_NAME, self.state)
            self.put(vd.p0.QA_NAME, {"human_qa": "PASS", "human_evidence": approval, "checks": {}})
            _, receipt = self.d._frozen_receipt(approval)
            self.put(vd.FREEZE_RECEIPT, receipt)
            self.d.m["freeze"] = receipt
            report = self.d._delivery_bytes(freeze_format=version)
            (self.job / "delivery_report.md").write_bytes(report)
            journal = {"transaction_id": tx, "staging_name": f".delivery-{tx}.pending", "previous_sha256": None,
                       "report_sha256": vd.revision_tx.digest_bytes(report),
                       "freeze_receipt_sha256": self.d._receipt_sha256(receipt)}
            if version in (2,3):
                journal["report_format"] = version
            if version == 3:
                old = self.job / "delivery_manifest.json"
                journal.update(previous_index_sha256=vd.filehash(old) if old.is_file() else None,
                               index_sha256=self.d._receipt_sha256(self.d._frozen_index()))
            self.d.m["freeze_delivery"] = journal
        self.put("job_manifest.json", self.d.m)

    def check_frozen(self, ok):
        before = self.files()
        doc = self.d.delivery_manifest(verify_sealed_receipt_only=True)
        self.assertEqual(doc["state"], "FINALIZED")
        self.assertEqual(doc["delivery_status"], "FINALIZED" if ok else "NOT_READY")
        self.assertEqual(doc["certification"]["certified"], ok)
        self.assertFalse(doc["exact_approval_phrases"])
        self.assertNotIn("批准生成 FINAL", self.d._delivery_bytes().decode())
        self.assertFalse(self.d.verify_approval_candidate(self.payload)["expected_statements"])
        stages = {s["key"]: s for s in workbench._build_stage_pipeline(self.d.m, doc)}
        self.assertEqual(stages["finalization"]["status"], "DONE" if ok else "BLOCKED")
        info, path = workbench.resolve_current_candidate_media(self.job, self.d.m, doc, self.plan)
        self.assertEqual(path, self.final if ok else None)
        self.assertEqual(info["playable"], ok)
        if not ok:
            self.assertIsNone(doc["freeze"])
            self.assertIn("FINAL_FREEZE_BLOCKED", str(doc["delivery_blockers"]))
        self.assertEqual(before, self.files())

    def test_frozen_files_are_checked_without_mutating_or_recovering_the_job(self):
        self.frozen()
        self.check_frozen(True)
        for name in (self.final.name, self.media.name, vd.FREEZE_INTENT, vd.FREEZE_RECEIPT,
                     vd.revision_tx.P0, "delivery_report.md"):
            path = self.job / name
            raw = path.read_bytes()
            with self.subTest(name=name):
                path.unlink()
                self.check_frozen(False)
                path.write_bytes(raw + b"changed")
                self.check_frozen(False)
                path.write_bytes(raw)
        with patch.dict(self.d.m):
            self.d.m.pop("freeze_delivery")
            self.check_frozen(False)
        (self.job / self.d.m["freeze_delivery"]["staging_name"]).write_bytes(b"pending")
        self.check_frozen(False)

    def test_pre_versioned_journals_retain_the_original_digest(self):
        self.frozen(version=1)
        self.check_frozen(True)

    def test_legacy_final_needs_both_files_and_never_falls_back_to_review(self):
        self.frozen(version=None)
        before = self.files()
        self.d.delivery()
        self.assertEqual(before, self.files())
        self.check_frozen(True)
        self.d.m["freeze"]["path"] = str(self.media)
        self.check_frozen(False)
        self.d.m.pop("freeze")
        self.check_frozen(False)

    def test_resume_and_finalize_never_reissue_a_stale_legacy_receipt(self):
        self.frozen(version=None)
        self.assertEqual(self.d.resume()["delivery_status"], "FINALIZED")
        self.assertEqual(self.d.finalize(), self.d.m["freeze"])
        self.final.write_bytes(b"changed")
        before = self.files()
        result = self.d.resume()
        self.assertEqual(result["delivery_status"], "NOT_READY")
        self.assertFalse(result["render_executed"])
        self.assertNotIn("freeze", result)
        with self.assertRaisesRegex(vd.DirectorError, "FINAL_FREEZE_BLOCKED"):
            self.d.finalize()
        self.assertEqual(before, self.files())

    def test_workbench_keeps_damaged_jobs_frozen_and_does_not_restore_missing_intake(self):
        self.frozen()
        self.final.unlink()
        before = self.files()
        snap = workbench.build_job_snapshot(self.job, allow_patch=True)
        self.assertTrue(snap["read_only"])
        self.assertTrue(snap["mutation_guard"]["is_frozen"])
        self.assertEqual(snap["delivery"]["delivery_status"], "NOT_READY")
        self.assertFalse(snap["media_playback"]["playable"])
        self.assertEqual(before, self.files())

    def test_read_only_command_error_never_writes_an_intake_or_error(self):
        path = self.job / "test-input.json"
        for content in (None, "{bad-syntax"):
            if content is not None:
                path.write_text(content, encoding="utf-8")
            before = self.files()
            with patch("sys.argv", ["director","verify-approval","--job",str(self.job),"--file",str(path)]), \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(vd.main(),1)
                self.assertIn("error",json.loads(err.getvalue()))
            self.assertEqual(before,self.files())

    def test_status_without_frozen_flag_blocks_both_workbench_and_media(self):
        self.put(vd.p0.STATE_NAME,dict(self.state,status="FINAL_MASTER",final_master_frozen=False))
        before = self.files()
        snap = workbench.build_job_snapshot(self.job,allow_patch=True)
        self.assertTrue(snap["read_only"] and snap["mutation_guard"]["is_frozen"])
        self.assertFalse(snap["media_playback"]["playable"])
        handler = Mock()
        with contextlib.ExitStack() as stack:
            server.StudioWorkbenchHandler._serve_bound_media(handler,self.job,stack,head_only=True)
        self.assertEqual(handler._send_json.call_args.args[0],409)
        self.assertEqual(before,self.files())

    def test_report_and_index_resume_once_and_conflicting_index_is_preserved(self):
        index = self.job / "delivery_manifest.json"
        self.put(index.name,dict(state="WAITING_HUMAN_REVIEW",exact_approval_phrases=["old placeholder"]))
        self.frozen(version=3)
        self.check_frozen(False)
        self.d.delivery()
        value=vd.read(index)
        self.assertEqual(value["state"],"FINALIZED")
        self.assertFalse(value["exact_approval_phrases"] or value["next_action"])
        self.assertEqual(value["freeze"],self.d.m["freeze"])
        self.check_frozen(True)
        before=self.files()
        self.d.delivery()
        self.assertEqual(before,self.files())
        index.write_bytes(b"modified")
        with self.assertRaisesRegex(vd.DirectorError,"FINAL_DELIVERY_BLOCKED"):
            self.d.delivery()
        self.assertEqual(index.read_bytes(), b"modified")
        self.check_frozen(False)

    def test_range_read_checks_receipt_independently_of_snapshot(self):
        self.frozen()
        self.check_frozen(True)
        (self.job / vd.FREEZE_RECEIPT).unlink()
        before = self.files()
        handler = Mock()
        with contextlib.ExitStack() as stack:
            server.StudioWorkbenchHandler._serve_bound_media(handler, self.job, stack, head_only=True)
        code, body = handler._send_json.call_args.args
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "FINAL_FREEZE_BLOCKED")
        self.assertEqual(before, self.files())


if __name__ == "__main__":
    unittest.main()
