"""Offline, path-isolated tests. No codec, model, network, AppContainer or native reviewer is invoked."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_agent as bridge
import studio_desktop as desktop
import studio_speech as host
import studio_speech_runtime as runtime
import studio_speech_view as view
import studio_speech_worker as worker


def saved_plan(*previous):
    # Include both independently selectable spans just as the window now
    # verifies them before offering an edit for preview.
    options = [{"option_id": oid, "keeps": [{"id": "K1", "in_sec": 0, "out_sec": 10}]}
               for oid in desktop.preview.OPTION.values()]
    return (*previous, {"goal":"访谈剪辑", "structural_options":{"options":options}})


def digest(b):
    return hashlib.sha256(b).hexdigest()


def row(start=0, end=1000, text="The river.", p=.96):
    return {"offsets": {"from": start, "to": end}, "text": text, "tokens": [{"text": text, "p": p}]}


def cues(*segments, levels=None, ms=5000):
    return worker.timed_text({"transcription": list(segments)}, [900] * 50 if levels is None else levels, ms)


class TimecodeTests(unittest.TestCase):
    def test_joins_tail_and_retains_timestamps_and_low_confidence(self):
        raw, info = cues(row(text="How does it"), row(1000, 1830, "work?", .09))
        self.assertEqual(raw, b"1\n00:00:00,000 --> 00:00:01,830\nHow does it work?\n")
        self.assertEqual(info["check_points"][0]["checks"], ["LOW_TOKEN_PROBABILITY"])

    def test_gap_or_completed_sentence_stays_separate(self):
        for first, start in (("I stopped.", 1000), ("This word", 1300), ("你好", 1010)):
            self.assertEqual(cues(row(text=first), row(start, 2100, "Again."))[1]["cues"], 2)

    def test_invalid_time_must_not_be_hidden_by_merge(self):
        for start, end in [(1000, 500), (500, 500), (-1, 500), (True, 500), ("1", 500)]:
            with self.subTest(start=start), self.assertRaisesRegex(ValueError, "BAD_TIMING"):
                cues(row(start, end, "I will"), row(500, 1800, "sing."))

    def test_disallows_overlap_and_long_overrun(self):
        for segments in ((row(), row(800, 1600)), (row(900, 3600000),), (row(5000, 5010),)):
            with self.assertRaisesRegex(ValueError, "BAD_TIMING"):
                cues(*segments)

    def test_rounding_at_end_cannot_extend_media(self):
        raw, _ = cues(row(4000, 5020))
        self.assertIn(b"00:00:05,000", raw)

    def test_silent_gap_missing_music_and_no_words(self):
        for args in ([], [row(text="[BLANK_AUDIO]")], [row(text="...")], [row(text="[MUSIC]")]):
            with self.assertRaisesRegex(ValueError, "NO_TEXT"):
                cues(*args)
        with self.assertRaisesRegex(ValueError, "NO_TEXT"):
            cues(row(), levels=[1] * 50)

    def test_number_repeat_quiet_and_fast_warnings(self):
        _, info = cues(row(0, 300, "水位3米"), row(300, 1100, "水位3米"), levels=[240] * 50)
        points = info["check_points"]
        self.assertTrue({"CHECK_NUMBER", "QUIET", "CHECK_READING_TIME"} <= set(points[0]["checks"]))
        self.assertIn("REPEATED", points[1]["checks"])

    def test_audio_format_markers_do_not_become_srt_control(self):
        for text in ("test --> nope", "{tag}", "test\\Nmore", "a\x00b"):
            with self.assertRaisesRegex(ValueError, "UNSAFE_TEXT"):
                cues(row(text=text))

    def test_time_over_one_hour(self):
        self.assertEqual(worker._stamp(3662030), "01:01:02,030")

    def test_finite_cue_budget(self):
        with patch.object(bridge, "MAX_SEGMENTS", 1), self.assertRaisesRegex(ValueError, "CAPACITY"):
            cues(row(), row(1100, 2000))

    def test_proofreader_escapes_markup_and_keeps_filename_private(self):
        raw, result = cues(row(text="</script><div>river"))
        page = view.page(raw, dict(result, source_sha256="b"*64, duration_ms=4000,
                                   source_name="private-file.wav"), 123).decode()
        self.assertNotIn("</script><div>river", page)
        self.assertNotIn("private-file.wav", page)
        self.assertIn("default-src 'none'", page)
        self.assertIn("media-src blob:", page)
        self.assertIn("textContent", page)

    def test_view_rejects_wrong_cue_count(self):
        raw, result = cues(row())
        with self.assertRaisesRegex(ValueError, "BAD_TIMING"):
            view.page(raw, dict(result, cues=2), 1)

    def test_no_guess_on_multiple_tracks_or_missing_audio(self):
        policy = type("StandIn", (), {"require_isolated": staticmethod(lambda: None)})()
        with patch.dict(sys.modules, media_policy=policy), patch.object(worker, "_digest", return_value="id"), \
                patch.dict(os.environ, OVS_FFMPEG_PATH="not-invoked", OVS_FFPROBE_PATH="not-invoked"):
            for count, why in ((0, "NO_AUDIO"), (2, "MULTIPLE_AUDIO"), (1, "TOO_LONG")):
                value = {"streams": [{"codec_type": "audio"}]*count, "format": {"duration": 12000}}
                with patch.object(worker, "_run", return_value=json.dumps(value)) as run, \
                        self.assertRaisesRegex(ValueError, why):
                    worker.recognize(Path("placeholder"), None, None, "en", "id")
                self.assertEqual(run.call_count, 1)


class FolderCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name).resolve()
        self.site = self.root / "本地 [A] & test" / "sites" / "beef"
        self.site.mkdir(parents=True)


class PackageTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.binary = b"not executable"
        self.archive = self.root / "tool.zip"
        self.model = self.root / "model.bin"
        self.model.write_bytes(b"fixture")
        with ZipFile(self.archive, "w") as z:
            z.writestr("Release/whisper-cli.exe", self.binary)
            z.writestr("Release/not-selected.txt", b"extra")
        def spec(p):
            return dict(size=p.stat().st_size, name=p.name, sha256=digest(p.read_bytes()))
        self.lock = dict(cli=dict(spec(self.archive), files={"whisper-cli.exe": digest(self.binary)}),
                         model=spec(self.model))
        mock = patch.object(runtime, "packages", return_value=self.lock)
        mock.start()
        self.addCleanup(mock.stop)
        self.target = runtime.location(self.site)

    def install(self, repair=False):
        return runtime.install(self.site, self.archive, self.model, repair=repair)

    def test_verified_subset_and_reuse(self):
        self.assertEqual(runtime.state(self.site), "NOT_INSTALLED")
        self.assertEqual(self.install(), "INSTALLED")
        self.assertEqual(runtime.state(self.site), "VERIFY_ON_USE")
        self.assertEqual(runtime.install(self.site), "REUSED")
        self.assertFalse((self.target/"bin"/"not-selected.txt").exists())

    def test_existing_local_runtime_copies_only_pinned_files(self):
        other = self.root / "existing"
        for sub in ("bin", "models"):
            (other/sub).mkdir(parents=True)
        (other/runtime.CLI).write_bytes(self.binary)
        (other/runtime.MODEL).write_bytes(b"fixture")
        (other/"note").write_bytes(b"keep")
        self.assertEqual(runtime.install(self.site, source=other), "INSTALLED")
        self.assertFalse((self.target/"note").exists())
        self.assertEqual((other/"note").read_bytes(), b"keep")

    def test_byte_change_same_size_fails_before_use(self):
        self.install()
        (self.target/runtime.MODEL).write_bytes(b"badfile")
        self.assertEqual(runtime.state(self.site), "VERIFY_ON_USE")
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            runtime.verify(self.target)
        with self.assertRaisesRegex(ValueError, "REPAIR_REQUIRED"):
            self.install()
        self.assertEqual((self.target/runtime.MODEL).read_bytes(), b"badfile")

    def test_bad_archive_or_model_preserved_not_installed(self):
        original = self.archive.read_bytes()
        self.archive.write_bytes(b"not zip")
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            self.install()
        self.assertFalse(self.target.exists())
        self.archive.write_bytes(original)
        self.model.write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            self.install()
        self.assertEqual(self.model.read_bytes(), b"invalid")
        self.assertFalse(self.target.exists())

    def test_repair_keeps_original_even_when_replacement_is_unavailable(self):
        self.install()
        old = self.target / runtime.CLI
        old.write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "PACKAGES_REQUIRED"):
            runtime.install(self.site, repair=True)
        self.assertEqual(old.read_bytes(), b"damaged")
        self.assertEqual(self.install(True), "REPAIRED_WITH_BACKUP")
        backup, = self.target.parent.glob(self.target.name + ".backup-*")
        self.assertEqual((backup/runtime.CLI).read_bytes(), b"damaged")
        self.assertEqual(old.read_bytes(), self.binary)

    def test_rollback_when_replacement_rename_fails(self):
        self.install()
        old = self.target / runtime.CLI
        old.write_bytes(b"before")
        rename = Path.rename
        def simulated(src, dst):
            if src.name.startswith(".speech-"):
                raise PermissionError("busy")
            return rename(src, dst)
        with patch.object(Path, "rename", simulated), self.assertRaises(PermissionError):
            self.install(True)
        self.assertEqual(old.read_bytes(), b"before")

    def test_missing_component_or_other_file_is_detected(self):
        self.install()
        new = self.target / "bin" / "unexpected.txt"
        new.write_bytes(b"unexpected")
        self.assertEqual(runtime.state(self.site), "REPAIR_REQUIRED")
        self.assertEqual(new.read_bytes(), b"unexpected")
        new.unlink()
        (self.target/runtime.CLI).unlink()
        self.assertEqual(runtime.state(self.site), "REPAIR_REQUIRED")

    def test_wrong_site_cannot_escape_base(self):
        with self.assertRaisesRegex(ValueError, "SITE_INVALID"):
            runtime.location(self.root)

    def test_low_disk_prevents_staging(self):
        with patch.object(runtime.shutil, "disk_usage", return_value=type("Stats", (), dict(free=100))()), \
                self.assertRaisesRegex(ValueError, "DISK_FULL"):
            self.install()
        self.assertFalse(self.target.exists())


def sample_receipt(raw, source):
    result = dict(source_sha256=source, transcript_sha256=digest(raw), status="TRANSCRIPT_READY",
                  language="en", model_sha256=runtime.packages()["model"]["sha256"], cues=1,
                  check_points=[], duration_ms=1000, human_review_required=True, human_approval=False, final=False)
    proof = dict(zero_payload_tcp_probe_error=10013)
    return dict(status="PASS", acl_cleanup="REVOKED", mode="ZERO_CAPABILITY_COMMAND", result=result,
                launch=dict(exit_code=0, suspended_token=dict(is_appcontainer=True, capability_sids=[])),
                preflight=dict(proof=dict(status="PASS", parent_receipt=proof.copy(),
                                          child=dict(status="PASS", receipt=proof.copy()))))


class ReceiptTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.raw = cues(row())[0]
        self.source = self.root / "source.wav"
        self.source.write_bytes(b"fixture")
        self.key = host._fingerprint(digest(self.source.read_bytes()), "en", "x", "y")
        self.r = sample_receipt(self.raw, self.key["source_sha256"])

    def resolve(self, refresh=False):
        return host._resolve(self.site/"preview.json", self.source, self.site, self.key, refresh=refresh)

    def fake(self, script, argv, parent):
        self.assertIs(script, host.preview.LOCAL)
        self.assertEqual(parent, self.site)
        out = Path(argv[argv.index("--output-root")+1])
        for name in ("audio.wav", "recognized.json", "unrelated.note"):
            (out/name).write_bytes(b"temp")
        (out/"transcript.srt").write_bytes(self.raw)
        return 0, self.r

    def test_local_only_consent_before_any_file_access(self):
        for consent in (False, None, 1, "yes"):
            with self.assertRaisesRegex(bridge.Refused, "CONSENT_REQUIRED"):
                host.transcribe("missing", "missing", consent=consent)
        self.assertNotIn("studio_transcribe", bridge.SCHEMAS)
        self.assertNotIn("studio_permit", bridge.SCHEMAS)

    def test_invalid_refresh_and_language_cannot_launch(self):
        for opts in (dict(language="xx"), dict(refresh="False")):
            with self.assertRaises(ValueError):
                host.transcribe("missing", "missing", consent=True, **opts)

    def test_unsupported_extension_cannot_issue_media_read(self):
        workspace = bridge._workspace(self.site/"agents", create=True)
        bad = self.root / "wrong.txt"
        bad.write_text("text", encoding="utf8")
        with self.assertRaisesRegex(bridge.Refused, "SOURCE_REQUIRED"):
            host.transcribe(workspace, bad, consent=True)

    def test_parent_and_child_need_no_network_receipts(self):
        for value in (self.r["preflight"]["proof"]["parent_receipt"],
                      self.r["preflight"]["proof"]["child"]["receipt"]):
            value["zero_payload_tcp_probe_error"] = 0
            with self.assertRaisesRegex(bridge.Refused, "ISOLATION_FAILED"):
                host._review_receipt(self.r)
            value["zero_payload_tcp_probe_error"] = 10013

    def test_cleanup_and_token_required(self):
        self.r["acl_cleanup"] = "APPLIED"
        with self.assertRaisesRegex(bridge.Refused, "ACL_UNVERIFIED"):
            host._review_receipt(self.r)
        self.r["acl_cleanup"] = "REVOKED"
        self.r["launch"]["suspended_token"]["capability_sids"] = ["unexpected"]
        with self.assertRaisesRegex(bridge.Refused, "ISOLATION_FAILED"):
            host._review_receipt(self.r)

    def test_specific_failures_survive_sandbox(self):
        for name in ("SPEECH_NO_AUDIO", "SPEECH_NO_SIGNAL", "SPEECH_MULTIPLE_AUDIO", "SPEECH_DISK_FULL"):
            with self.assertRaisesRegex(bridge.Refused, name):
                host._review_receipt(dict(status="FAIL", acl_cleanup="REVOKED", worker_error="ValueError: "+name))

    def test_modified_model_timing_flags_or_verdict_blocked(self):
        (self.site/"transcript.srt").write_bytes(self.raw)
        for opt in (dict(source_sha256="x"), dict(cues=2), dict(human_approval=True), dict(final=True),
                    dict(duration_ms=0), dict(model_sha256="x"), dict(check_points=[{"cue": 50, "checks":["QUIET"]}]),
                    dict(check_points=[{"cue": 1, "checks":["other"]}])):
            with self.assertRaisesRegex(ValueError, "INVALID_RESULT"):
                host._verified_output(self.site, {**self.r["result"], **opt}, self.key)

    def test_cache_hit_no_rerun_and_force_fresh_keeps_original(self):
        with patch.object(host.preview, "_execute", side_effect=self.fake) as execute:
            raw, _, state, original = self.resolve()
            self.assertEqual(state, "MISS")
            self.assertEqual(raw, self.raw)
            self.assertEqual(self.resolve()[2:], ("HIT", original))
            self.assertEqual(execute.call_count, 1)
            _, _, state, new = self.resolve(True)
            self.assertEqual(state, "REFRESH")
            self.assertNotEqual(new, original)
            self.assertEqual(self.resolve()[2:], ("HIT", new))
            self.assertEqual(execute.call_count, 2)
            self.assertEqual((original/"transcript.srt").read_bytes(), self.raw)

    def test_failed_refresh_does_not_move_pointer(self):
        with patch.object(host.preview, "_execute", side_effect=self.fake):
            old = self.resolve(True)[-1]
            self.r.update(status="FAIL", worker_error="SPEECH_NO_AUDIO")
            with self.assertRaisesRegex(bridge.Refused, "SPEECH_NO_AUDIO"):
                self.resolve(True)
            self.assertEqual(self.resolve()[2:], ("HIT", old))
        for out in self.site.glob("asr-*"):
            self.assertFalse((out/"audio.wav").exists())
            self.assertFalse((out/"recognized.json").exists())
            self.assertTrue((out/"unrelated.note").exists())

    def test_cache_modification_never_overwrites_user_text(self):
        with patch.object(host.preview, "_execute", side_effect=self.fake) as execute:
            original = self.resolve()[-1]
            s = original/"transcript.srt"
            s.write_bytes(b"keep my draft")
            with self.assertRaisesRegex(bridge.Refused, "CACHE_CHANGED"):
                self.resolve()
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(s.read_bytes(), b"keep my draft")

    def test_cache_index_cannot_point_outside_store(self):
        with patch.object(host.preview, "_execute", side_effect=self.fake):
            self.resolve(True)
            next(self.site.glob("*.current")).write_bytes(b"../private")
            with self.assertRaisesRegex(bridge.Refused, "CACHE_CHANGED"):
                self.resolve()

    def test_source_modified_while_decoding_never_becomes_cache(self):
        def altered(*args):
            value = self.fake(*args)
            self.source.write_bytes(b"different")
            return value
        with patch.object(host.preview, "_execute", side_effect=altered), \
                self.assertRaisesRegex(bridge.Refused, "INPUT_CHANGED"):
            self.resolve()
        self.assertFalse(list(self.site.glob("*/receipt.json")))

    def test_language_media_runtime_all_change_cache_key(self):
        key = host._fingerprint("A", "zh", "C", "D")
        for n in range(4):
            args = ["A", "zh", "C", "D"]
            args[n] = "other"
            self.assertNotEqual(key, host._fingerprint(*args))


class DesktopTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.workspace = bridge._workspace(self.site/"agents", create=True)
        self.request = dict(action="transcribe", option="B", media="sample.wav", target=42, rights=True, language="zh")
        self.speech = dict(status="TRANSCRIPT_READY", source_name="sample.srt", listen="listen.html")

    def test_planning_uses_inbox_name_and_never_shares_audio_path(self):
        with patch.object(host, "transcribe", return_value=self.speech), \
                patch.object(desktop, "rpc", return_value=dict(status="PROPOSALS_READY")) as call:
            result = desktop.project(self.workspace, self.request)
            self.assertEqual(result["speech"], self.speech)
            call.assert_called_once_with(self.workspace, "studio_plan",
                                         dict(transcript="sample.srt", target_duration_sec=42, option="B"))

    def test_mcp_error_keeps_transcription_available(self):
        for kwargs in (dict(side_effect=subprocess.TimeoutExpired("tool", 5)), dict(return_value=None),
                       dict(return_value={"error":"NO_PLAN"})):
            with patch.object(host, "transcribe", return_value=self.speech), patch.object(desktop, "rpc", **kwargs):
                result = desktop.project(self.workspace, self.request)
                self.assertEqual(result["speech"], self.speech)
                self.assertEqual(result["status"], "TRANSCRIPT_READY")
                self.assertIn("plan_error", result)

    def test_bad_budget_stops_before_recognition(self):
        with patch.object(host, "transcribe", side_effect=AssertionError()):
            for target in (0, True, 86401, "5"):
                with self.assertRaises(ValueError):
                    desktop.project(self.workspace, dict(self.request, target=target))

    def test_operating_copy_must_still_match_the_original_plan_before_a_grant(self):
        fake = self.root / "selected.mp4"
        fake.write_bytes(b"fixture only")
        media_sha = digest(fake.read_bytes())
        for action in ("preview", "offer"):
            for issue, code in (("transcript", "PLAN_CHANGED"), ("media", "SPEECH_INPUT_CHANGED")):
                current = {"transcript": digest(b"old transcript"), "media": media_sha}
                current[issue] = "e"*64
                request = dict(action=action, media=str(fake), option="A", rights=True,
                               timing=True, handoff=True, asr_source=media_sha)
                p = desktop.preview
                with self.subTest(action=action, issue=issue), \
                        patch.object(desktop, "previous", return_value=saved_plan(40, "in.srt", b"old transcript")), \
                        patch.object(p, "_transcript", return_value=(".srt", b"current transcript")), \
                        patch.object(p, "_identity", return_value=current), \
                        patch.object(p, "_exclusive", side_effect=AssertionError()) as write, \
                        patch.object(desktop, "rpc", side_effect=AssertionError()):
                    result = desktop.project(self.workspace, request)
                    self.assertEqual(result.get("error"), code)
                    write.assert_not_called()

    def test_swapped_movie_cannot_spend_a_preview_permit(self):
        media = self.root / "other.mp4"
        media.write_bytes(b"fixture")
        req = dict(action="preview", rights=True, timing=True, media=str(media), asr_source="a"*64)
        with patch.object(desktop, "previous", return_value=saved_plan(10, "in.srt", b"text")), \
                patch.object(desktop.preview, "issue_cli", side_effect=AssertionError()), \
                self.assertRaisesRegex(bridge.Refused, "INPUT_CHANGED"):
            desktop.project(self.workspace, req)


class OperatorHandoffTests(FolderCase):
    """Synthetic only. No real permission, media or approval exists in these examples."""
    def setUp(self):
        super().setUp()
        self.workspace = bridge._workspace(self.site/"agents", create=True)
        self.folder = self.workspace/".permits"
        self.folder.mkdir()
        self.token = "0"*64
        self.run_id = "b"*20
        self.marker = self.folder/(self.token+".used")
        self.doc = {"version":1, "workspace":str(self.workspace), "plan":{"option":"A"}}
        self.file = self.folder/(self.token+".json")
        self.file.write_text(json.dumps(self.doc), encoding="utf8")
        signature = patch.object(desktop.preview, "_signature", return_value=self.token)
        signature.start()
        self.addCleanup(signature.stop)

    def act(self, action):
        return desktop.project(self.workspace, dict(action=action, permit_id=self.token))

    def test_no_model_facing_issuance_or_withdrawal(self):
        for name in ("studio_offer", "studio_follow", "studio_withdraw", "studio_transcribe"):
            self.assertNotIn(name, bridge.SCHEMAS)
        with patch.object(desktop, "previous", return_value=saved_plan(40, "read.srt", b"sample")), \
                patch.object(desktop.preview, "issue_cli", side_effect=AssertionError()), \
                self.assertRaisesRegex(bridge.Refused, "HANDOFF_CONSENT_REQUIRED"):
            desktop.project(self.workspace, {"action":"offer", "rights":True, "timing":True, "handoff":1})

    def test_offer_requires_both_checks_and_a_separate_opt_in(self):
        with patch.object(desktop, "previous", return_value=saved_plan(40, "in.srt", b"unused")), \
                patch.object(desktop.preview, "issue_cli", side_effect=AssertionError()):
            for rights, timing in [(True,False),(False,True)]:
                with self.assertRaisesRegex(bridge.Refused, "CONSENT_REQUIRED"):
                    desktop.project(self.workspace, dict(action="offer", rights=rights, timing=timing, handoff=True))

    def test_offer_never_launches_the_preview(self):
        fake = self.root / "fiction.mp4"
        fake.write_bytes(b"placeholder")
        value = dict(status="PERMIT_READY", permit_id=self.token, single_use=True)
        with patch.object(desktop, "previous", return_value=saved_plan(40, "in.srt", b"unused")), \
                patch.object(desktop.preview, "issue_cli", return_value=value), \
                patch.object(desktop, "rpc", side_effect=AssertionError()):
            result = desktop.project(self.workspace, dict(action="offer", media=str(fake), option="A",
                                                         rights=True, timing=True, handoff=True))
            self.assertEqual(result, value)

    def test_unclaimed_wait_and_withdrawal_are_idempotent(self):
        with patch.object(bridge, "dispatch", side_effect=AssertionError()):
            self.assertEqual(self.act("follow"), {"status":"WAITING_FOR_AGENT"})
            self.assertFalse(self.marker.exists())
            self.assertEqual(self.act("withdraw"), {"status":"WITHDRAWN"})
            self.assertEqual(self.act("withdraw"), {"status":"WITHDRAWN"})
            self.assertEqual(self.act("follow"), {"status":"WITHDRAWN"})
            with self.assertRaisesRegex(bridge.Refused, "PERMIT_USED"), \
                    patch.object(bridge, "_validate"):
                desktop.preview._claim(self.folder, self.token, self.workspace)

    def test_withdrawal_cannot_overwrite_an_existing_claim(self):
        self.marker.write_text(self.run_id, encoding="ascii")
        with patch.object(bridge, "dispatch", return_value={"error":"SUMMARY_UNAVAILABLE"}) as call:
            result = self.act("withdraw")
            call.assert_called_once_with("studio_summary", dict(run_id=self.run_id), self.workspace)
        self.assertEqual(result, dict(status="ALREADY_CLAIMED", run_id=self.run_id))
        self.assertEqual(self.marker.read_text("ascii"), self.run_id)

    def test_unrelated_completed_draft_cannot_be_displayed(self):
        self.marker.write_text(self.run_id, encoding="ascii")
        d = dict(status="DRAFT_ONLY", run_id=self.run_id, final=False, human_approval=False,
                 acl_cleanup="REVOKED", selected_option="A")
        with patch.object(bridge, "dispatch", return_value=d), \
                patch.object(desktop.preview, "verify_preview_binding", return_value=False), \
                self.assertRaisesRegex(bridge.Refused, "HANDOFF_CHANGED"):
            self.act("follow")
        with patch.object(bridge, "dispatch", return_value=d), \
                patch.object(desktop.preview, "verify_preview_binding", return_value=True) as verify:
            self.assertEqual(self.act("follow"), d)
            verify.assert_called_once_with(self.workspace, self.run_id, self.doc)

    def test_other_workspace_cannot_be_withdrawn(self):
        self.file.write_text(json.dumps(dict(self.doc, workspace="another")), encoding="utf8")
        with self.assertRaises(ValueError):
            self.act("withdraw")
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
