"""One-use preview permit tests. No media, decoders, worker or ACL changes.

The permit CLI is real. Both child workflow reports are in-memory fixtures;
these checks are not AppContainer evidence or audiovisual review.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import studio_agent as agent
import studio_agent_preview as preview


def put(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PreviewPermit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="本地 许可 ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "个人 空间"
        self.inbox = self.workspace / "inbox"
        self.inbox.mkdir(parents=True)
        self.original = self.root / "授权对象.bin"
        self.original.write_bytes(b"inert test bytes")
        self.transcript = self.inbox / "虚构 访谈.txt"
        self.transcript.write_text("[00:01-00:06] 嘉宾：保密原文示例", encoding="utf-8")
        runtime = self.root / "runtime"
        (runtime / "ffmpeg").mkdir(parents=True)
        # Plain inert placeholders satisfy path discovery only. Never invoked.
        rows = []
        for name in ("ffmpeg.exe", "ffprobe.exe"):
            file = runtime / "ffmpeg" / name
            file.write_bytes(b"not executable")
            rows.append({"path": "ffmpeg/" + name, "sha256": digest(file)})
        put(runtime / "installed-tools.json", {"scope": "interview-preview", "files": rows})
        self.config = self.root / "preview.json"
        self.doc = {
            "code_root": str(TOOLS.parent), "python": str(Path(sys.executable).resolve()),
            "installed_runtime": str(runtime), "heavy_lock": str(self.root / "locks" / "heavy.lock"),
            "director_jobs": str(self.root / "director"), "reviewer_jobs": str(self.root / "reviewer"),
            "production_root": str(self.root),
        }
        put(self.config, self.doc)
        self.args = [
            "--workspace", str(self.workspace), "--media", str(self.original),
            "--transcript", self.transcript.name, "--option", "B", "--target-duration-sec", "105",
            "--subject", "虚构讲述者", "--topic", "受控模拟",
            "--rights-basis", "测试用文字依据", "--timebase-evidence", "模拟时间码说明",
        ]
        self.folder = self.workspace / ".permits"

    def issue(self):
        value = preview.issue_cli(self.args)
        self.assertEqual(value.get("status"), "PERMIT_READY", value)
        self.assertRegex(value["permit_id"], agent.PERMIT_PATTERN)
        return value["permit_id"]

    def safe(self, value):
        text = json.dumps(value, ensure_ascii=False)
        for private in (self.root.name, self.original.name, self.transcript.name, "保密原文示例",
                        "测试用文字依据", "模拟时间码说明", self.config.name, "虚构讲述者", "受控模拟"):
            self.assertNotIn(private, text)
        return value

    def invoke(self, permit, **extra):
        return self.safe(agent.dispatch("studio_preview", {"permit_id": permit, **extra}, self.workspace))

    def test_operator_cli_and_no_authority_in_catalog(self):
        env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
        env.update({k: str(self.root) for k in ("HOME", "USERPROFILE", "TEMP", "TMP")})
        command = [sys.executable, "-B", "-E", "-s", "-X", "utf8", str(TOOLS / "studio_agent.py"), "permit"]
        result = subprocess.run([*command, *self.args, "--config", str(self.config)], cwd=self.root,
                                capture_output=True, env=env, timeout=20)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        receipt = self.safe(json.loads(result.stdout))
        self.assertEqual(set(receipt), {"status", "single_use", "permit_id"})
        self.assertTrue(receipt["single_use"])
        permit = receipt["permit_id"]
        self.assertTrue((self.folder / (permit + ".json")).is_file())
        self.assertNotEqual(self.issue(), permit)
        self.assertEqual(set(agent.SCHEMAS["studio_preview"]["properties"]), {"permit_id"})
        self.assertFalse(any("permit" in name for name in agent.SCHEMAS))
        self.assertEqual(agent.dispatch("permit", {}, self.workspace)["error"], "UNKNOWN_TOOL")
        with mock.patch.object(preview, "_execute", side_effect=AssertionError) as runner:
            for key in ("workspace", "media", "config", "option", "command", "rights_basis", "approve"):
                self.assertEqual(self.invoke(permit, **{key: "forbidden"})["error"], "INVALID_ARGUMENTS")
            self.assertEqual(self.invoke("../invalid")["error"], "INVALID_ARGUMENTS")
            self.assertEqual(self.invoke("f" * 64)["error"], "PERMIT_UNAVAILABLE")
            runner.assert_not_called()
        self.assertFalse((self.folder / (permit + ".used")).exists())
        self.assertEqual(list((self.workspace / "runs").iterdir()), [])

    def test_wrong_environment_or_incomplete_basis_refused(self):
        for key in ("code_root", "python"):
            put(self.config, {**self.doc, key: str(self.root if key == "code_root" else self.original)})
            self.assertEqual(self.safe(preview.issue_cli(self.args))["error"], "PERMIT_REFUSED")
        put(self.config, self.doc)
        for flag, value in (("--timebase-evidence", "  "), ("--rights-basis", ""),
                            ("--transcript", "../outside.txt"), ("--target-duration-sec", "nan"),
                            ("--option", "C"), ("--media", str(self.transcript))):
            args = self.args.copy()
            args[args.index(flag) + 1] = value
            self.assertIn("error", self.safe(preview.issue_cli(args)))
        self.assertFalse(self.folder.exists())

    def test_tamper_and_changed_input_never_launch(self):
        permit = self.issue()
        path = self.folder / (permit + ".json")
        doc = json.loads(path.read_bytes())
        doc["plan"]["option"] = "A"
        put(path, doc)
        with mock.patch.object(preview, "_execute") as runner:
            self.assertEqual(self.invoke(permit)["error"], "PERMIT_UNAVAILABLE")
            for file in (self.config, self.transcript, self.original,
                         Path(self.doc["installed_runtime"]) / "installed-tools.json"):
                permit = self.issue()
                prior = file.read_bytes()
                file.write_bytes(prior + b" ")
                self.assertEqual(self.invoke(permit)["error"], "PERMIT_CHANGED")
                file.write_bytes(prior)
                self.assertEqual(self.invoke(permit)["error"], "PERMIT_USED")
            runner.assert_not_called()

    def _fixture(self, script, args, run):
        out = run / "preview"
        if script == agent.QUICKSTART:
            self.assertEqual(args[0], "import-interview")
            self.assertEqual(args[args.index("--media") + 1], str(self.original))
            self.assertEqual(args[args.index("--config") + 1], str(self.config))
            self.assertEqual(args[args.index("--option") + 1], "B")
            self.assertEqual(Path(args[args.index("--transcript") + 1]).read_bytes(), self.transcript.read_bytes())
            out.mkdir()
            (out / "compare.html").write_bytes(b"test compare")
            put(out / "edit_brief.json", {"selected_option_id": preview.OPTION["B"], "target_duration_sec": 105})
            return 0, {
                "status": "IMPORTED_READY_FOR_PLANNING", "timing_basis": "transcript",
                "media_sha256": digest(self.original), "transcript_sha256": digest(self.transcript),
                "can_prepare_media_draft": True,
                "structure": {"status": "PROPOSALS_READY", "selected_option_id": preview.OPTION["B"]},
            }
        self.assertEqual(script, preview.LOCAL)
        self.assertEqual(args[:7], ["--config", str(self.config), "--output-root", str(out),
                                   "--media", str(self.original), "interview-draft"])
        self.assertEqual(args[7:], ["--rights-basis=测试用文字依据", "--timebase-evidence=模拟时间码说明", "--preview"])
        folder = out / "material-preview"
        folder.mkdir()
        import studio_material_preview as material
        import studio_preview_audit as audit
        import studio_preview_view as view
        from test_r20_preview_audit import fixture_plan, fixture_report
        draft = out / "draft_plan.json"
        plan = fixture_plan(digest(self.original),preview.OPTION["B"])
        put(draft,plan)
        data = {
            "status": "HUMAN_REVIEW_REQUIRED", "kind": "material_preview",
            "human_approval": False, "final": False, "source_sha256": digest(self.original),
            "draft_sha256": digest(draft),
        }
        for key, file, field in (("video", "preview.mp4", "video_sha256"),
                                 ("subtitles", "preview.srt", "srt_sha256"),
                                 ("review_html", "review.html", "review_html_sha256")):
            path = folder / file
            if key == "subtitles":
                path.write_text(material.captions(plan,4), encoding="utf-8")
            elif key == "video":
                path.write_bytes(b"inert fixture")
            data[key] = str(path)
            if key != "review_html":
                data[field] = digest(path)
        report = folder / "report.json"
        record = fixture_report(plan,movie=data["video_sha256"],draft=data["draft_sha256"],srt=data["srt_sha256"])
        record.update(data)
        record["technical_review"] = audit.build(plan,record)
        record["checklist"] = view.write_view(Path(data["review_html"]),plan,record)
        data["review_html_sha256"] = record["review_html_sha256"] = digest(Path(data["review_html"]))
        put(report, record)
        data.update(preview_version=audit.VERSION,technical_review=audit.summary(record["technical_review"]),
                    report_sha256=digest(report),picture="PASS",audio="PASS")
        probe = {"zero_payload_tcp_probe_error": 10013}
        return 0, {
            "status": "PASS", "acl_cleanup": "REVOKED", "mode": "ZERO_CAPABILITY_COMMAND",
            "launch": {"exit_code": 0, "suspended_token": {"is_appcontainer": True, "capability_sids": []}},
            "preflight": {"proof": {"status": "PASS", "parent_receipt": probe,
                                    "child": {"status": "PASS", "receipt": probe}}},
            "result": {"status": "DRAFT_ONLY", "media_rendered": True, "human_approval": False, "final": False,
                       "review_master_rendered": False, "selected_option_id": preview.OPTION["B"],
                       "source_sha256": digest(self.original), "transcript_cache": "HIT", "draft": str(draft),
                       "material_preview": {**data, "report": str(report), "frames": 100}},
        }

    def test_changed_dependency_or_binary_invalidates_permit(self):
        permit = self.issue()
        before = preview._sha

        def changed(path):
            return "c" * 64 if path.name == "plan_drafter.py" else before(path)
        with mock.patch.object(preview, "_sha", changed), mock.patch.object(preview, "_execute") as run:
            self.assertEqual(self.invoke(permit)["error"], "PERMIT_CHANGED")
            run.assert_not_called()
        permit = self.issue()
        (self.root / "runtime" / "ffmpeg" / "ffmpeg.exe").write_bytes(b"altered inert placeholder")
        with mock.patch.object(preview, "_execute") as run:
            self.assertEqual(self.invoke(permit)["error"], "PERMIT_CHANGED")
            run.assert_not_called()

    def test_single_use_and_projected_output_with_simulated_receipt(self):
        permit = self.issue()
        with mock.patch.object(preview, "_execute", side_effect=self._fixture) as runner:
            with preview._serial(self.folder):
                self.assertEqual(self.invoke(permit)["error"], "PREVIEW_BUSY")
            value = self.invoke(permit)
            self.assertEqual(value.get("status"), "DRAFT_ONLY", value)
            self.assertEqual(value["acl_cleanup"], "REVOKED")
            self.assertTrue(value["human_review_required"])
            self.assertEqual(value["native_reviewer"], "NOT_RUN")
            self.assertEqual(value["technical_review"]["status"],"PASS")
            self.assertEqual(value["technical_review"]["picture_frames"],100)
            self.assertEqual(value["technical_review"]["audio_seconds"],4)
            self.assertNotIn("issues",value["technical_review"])
            self.assertFalse(value["human_approval"] or value["final"] or value["review_master_rendered"])
            self.assertEqual(set(value["outputs"]), {"video", "subtitles", "review_html", "report", "draft", "compare_html"})
            for relative in value["outputs"].values():
                self.assertTrue(relative.startswith(value["run_dir"] + "/"))
                self.assertTrue((self.workspace / relative).is_file())
            self.assertEqual(self.invoke(permit)["error"], "PERMIT_USED")
            self.assertEqual(runner.call_count, 2)

    def test_failed_or_changed_receipts_never_become_a_preview(self):
        for failure in ("changed", "import", "cleanup", "parent", "final", "path", "tamper", "command",
                        "no_measurements", "false_picture", "summary", "wrong_digest", "lost_caption", "new_subtitle"):
            def simulate(script, args, run):
                code, result = self._fixture(script, args, run)
                if script == agent.QUICKSTART:
                    if failure == "changed":
                        self.transcript.write_bytes(self.transcript.read_bytes() + b" ")
                    if failure == "import":
                        result["can_prepare_media_draft"] = False
                    return code, result
                data = result["result"]["material_preview"]
                if failure == "cleanup":
                    result["acl_cleanup"] = "FAILED"
                elif failure == "parent":
                    result["preflight"]["proof"]["parent_receipt"]["zero_payload_tcp_probe_error"] = 0
                elif failure == "final":
                    result["result"]["final"] = True
                elif failure == "path":
                    data["video"] = str(self.original)
                elif failure == "tamper":
                    Path(data["review_html"]).write_bytes(b"altered")
                elif failure == "summary":
                    data["technical_review"]["audio_seconds"]=498
                elif failure == "wrong_digest":
                    data["report_sha256"]="b"*64
                elif failure in ("no_measurements","false_picture","lost_caption","new_subtitle"):
                    path=Path(data["report"])
                    report=json.loads(path.read_bytes())
                    if failure=="no_measurements":
                        report["measurements"]={"subtitle_mode":"burned"}
                    elif failure=="false_picture":
                        report["measurements"]["picture"]["findings"]=[{"code":"SINGLE_FRAME_RETURN"}]
                    elif failure=="lost_caption":
                        report["measurements"]["caption_pixels"]["samples"].clear()
                    else:
                        altered=Path(data["subtitles"])
                        altered.write_bytes(b"unrelated text")
                        data["srt_sha256"]=report["srt_sha256"]=digest(altered)
                        report["technical_review"]["srt_sha256"]=digest(altered)
                    put(path,report)
                    data["report_sha256"]=digest(path)
                elif failure == "command":
                    return 1, result
                return code, result

            with self.subTest(failure=failure), mock.patch.object(preview, "_execute", side_effect=simulate) as runner:
                permit = self.issue()
                expected = {"changed": "PERMIT_CHANGED", "import": "PREVIEW_IMPORT_FAILED",
                            "cleanup": "ACL_UNVERIFIED"}.get(failure, "PREVIEW_NOT_VERIFIED")
                self.assertEqual(self.invoke(permit)["error"], expected)
                self.assertEqual(self.invoke(permit)["error"], "PERMIT_USED")
                self.assertEqual(runner.call_count, 1 if failure in ("changed", "import") else 2)


if __name__ == "__main__":
    unittest.main()
