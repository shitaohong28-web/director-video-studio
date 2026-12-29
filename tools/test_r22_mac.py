"""Portable contract checks. Real macOS and media admission use the separate host smoke command."""
from __future__ import annotations
import copy
import errno
import hashlib
import json
import os
import platform
from types import SimpleNamespace
from pathlib import Path
import re
import sys
import tempfile
import unittest
import wave
import zipfile
from unittest.mock import MagicMock, patch
import xml.etree.ElementTree as ET

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import studio_agent as agent
import studio_agent_preview as preview
import studio_mac as ui
import studio_mac_guard as guard
import studio_mac_runtime as mac
import studio_mac_timeline as timeline
import studio_mac_whisper as native
import studio_speech as speech


def proof(component="interview-draft"):
    row = dict(pid=14, network={"loopback": errno.EPERM, "external": errno.EACCES},
               read_denied=True, write_denied=True)
    return dict(status="PASS", mode=mac.MAC_MODE, component=component,
                result={"status": guard._ALLOWED[component]}, acl_cleanup="NO_GRANTS",
                memory=dict(policy="GROUP_RSS_SAMPLED", budget_mib=2048, samples=6, peak_bytes=100000000),
                process_cleanup="EXITED", profile_sha256="f"*64, exit_code=0,
                preflight={"parent": row, "child": dict(row, pid=15)})


class MacCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="Mac 文字 O'Brien "))).resolve()
        self.site = self.tmp / "sites" / "one"
        self.workspace = mac.workspace(self.site)
        self.fake = self.tmp / "brew"
        self.config = self.site / "preview.json"

    def test_draft_reads_a_real_site_history_including_a_first_empty_scan(self):
        foreign = self.tmp / "foreign.json"
        with patch.dict(os.environ, {"VIDEO_DIRECTOR_WORK_INDEX": str(foreign)}):
            index = guard._prepare_history(self.site)
            initial = json.loads(index.read_bytes())
            self.assertEqual(initial["works"], [])
            self.assertTrue(initial["coverage"]["scan_completed"])
            self.assertFalse(initial["coverage"]["media_decoded"])
            job = self.site / "jobs" / "previous"
            job.mkdir(parents=True)
            (job / "STATE.json").write_text('{"status":"FINAL_MASTER","title":"Old work"}')
            guard._prepare_history(self.site)
            self.assertFalse(foreign.exists())
        with patch.dict(os.environ, {"VIDEO_DIRECTOR_WORK_INDEX": str(index),
                                     "VIDEO_DIRECTOR_INDEX_ONLY":"1"}):
            from topic_guard import history
            self.assertEqual([row["status"] for row in history()], ["COMPLETED"])
            (job / "STATE.json").unlink()
            guard._prepare_history(self.site)
            self.assertEqual(len(history()), 1)

    def test_invalid_job_metadata_does_not_enable_a_draft(self):
        job = self.site / "jobs" / "previous"
        job.mkdir(parents=True)
        (job / "STATE.json").write_text("{")
        with self.assertRaisesRegex(ValueError, "HISTORY_METADATA_UNREADABLE"):
            guard._prepare_history(self.site)
        self.assertFalse((self.site / "works_index.json").exists())

    def binaries(self):
        for name in ("ffmpeg", "ffprobe", "whisper-cli"):
            formula = mac.TOOLS[name][0]
            path = self.fake / "Cellar" / formula / "1.0" / "bin" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"inert fixture " + name.encode())
            path.chmod(0o755)
        paths = {name: self.fake / "Cellar" / mac.TOOLS[name][0] / "1.0" / "bin" / name for name in mac.TOOLS}
        self.enterContext(patch.object(mac, "find_tool", side_effect=paths.__getitem__))
        return paths

    def setup_plan(self):
        return dict(formulas=[], brew_found=False, model_bytes=0, speech=False, sandbox_present=True)

    def test_no_media_install_when_opening_workspace(self):
        with patch.object(mac.subprocess, "run") as invoke:
            self.assertEqual(mac.workspace(self.site), self.workspace)
            self.assertFalse(self.config.exists())
            invoke.assert_not_called()

    def test_check_distinguishes_install_plans_from_verified_readiness(self):
        self.config.write_text("{}", encoding="utf-8")
        with patch.object(ui.clients, "check_bridge", return_value=["studio_plan"]), \
                patch.object(guard, "doctor") as probe, patch.object(mac, "verify") as verify:
            result = ui.environment(self.workspace)
            self.assertEqual(result["features"], {"text":"READY","preview":"NOT_CHECKED","speech":"NOT_CHECKED"})
            self.assertFalse(result["install_options"]["preview"]["speech"])
            self.assertTrue(result["install_options"]["speech"]["speech"])
            probe.assert_not_called()
            verify.assert_not_called()

    def test_doctor_reports_which_features_are_really_configured(self):
        with patch.object(ui.clients, "check_bridge", return_value=["studio_plan"]), \
                patch.object(guard, "doctor", return_value={"status":"PASS"}) as probe, \
                patch.object(mac, "verify", return_value={}) as verify:
            first = ui.environment(self.workspace, probe_media=True)
            self.assertEqual((first["status"], first["isolation"]), ("TEXT_READY", "NOT_RUN"))
            self.assertIn("请配置试剪", ui.environment_message(first))
            probe.assert_not_called()
            self.config.write_text("{}", encoding="utf-8")
            plain = ui.environment(self.workspace, probe_media=True)
            self.assertEqual(plain["features"]["preview"], "READY")
            self.assertEqual(plain["features"]["speech"], "NOT_CONFIGURED")
            self.assertIn("自动字幕尚未配置", ui.environment_message(plain))
            verify.return_value = {"model_sha256": "7"*64}
            full = ui.environment(self.workspace, probe_media=True)
            self.assertEqual((full["status"], full["isolation"]), ("MEDIA_READY", "PASS"))
            self.assertEqual(full["features"]["speech"], "READY")
            self.assertIn("自动字幕已就绪", ui.environment_message(full))
            probe.return_value = {"status":"FAIL"}
            with self.assertRaisesRegex(ValueError, "未通过"):
                ui.environment(self.workspace, probe_media=True)

    def test_mac_locality_uses_volume_flags_including_external_disks(self):
        with patch.object(mac, "_mount_flags", return_value=0x1001):
            mac.require_local_volume(self.site / "new")
        with patch.object(mac, "_mount_flags", return_value=0x1), self.assertRaises(ValueError):
            mac.require_local_volume(self.site)

    def test_mac_blocks_network_workspace_before_creating_it(self):
        target = self.site / "not-created"
        with patch.object(sys, "platform", "darwin"), patch.object(mac, "_mount_flags", return_value=0):
            with self.assertRaises(agent.Refused):
                agent._workspace(target, create=True)
        self.assertFalse(target.exists())

    def test_check_never_uses_shell_or_model(self):
        with patch.object(mac, "intel", return_value=False), patch.object(mac, "BREW", (self.fake,)), \
                patch.object(mac.subprocess, "run") as run:
            first = mac.inspect_setup(self.site)
            second = mac.inspect_setup(self.site, speech=True)
            self.assertEqual(first["formulas"], ["ffmpeg-full"])
            self.assertEqual(first["model_bytes"], 0)
            self.assertEqual(second["formulas"], ["ffmpeg-full", "whisper.cpp"])
            self.assertGreater(second["model_bytes"], 0)
            run.assert_not_called()

    def test_intel_does_not_require_homebrew_for_preview(self):
        with patch.object(mac, "intel", return_value=True), patch.object(mac, "BREW", (self.fake,)), \
                patch.object(mac.subprocess, "run") as run:
            plan = mac.inspect_setup(self.site)
            self.assertFalse(plan["formulas"])
            self.assertEqual(plan["intel_bytes"], 53006765)
            self.assertFalse(plan["brew_found"])
            with_speech = mac.inspect_setup(self.site, True)
            self.assertFalse(with_speech["formulas"])
            self.assertTrue(with_speech["whisper_library"])
            self.assertEqual(with_speech["library_bytes"], native.ZIP_SIZE)
            self.assertFalse(plan["whisper_library"])
            run.assert_not_called()

    def test_intel_whisper_offline_never_fetches_or_repairs_damaged_cache(self):
        with patch.object(mac, "intel", return_value=True), patch.object(native.subprocess,"run") as run:
            with self.assertRaisesRegex(ValueError, "离线"):
                native.install(self.site, offline=True)
            lib = native.path_for(self.site)
            lib.parent.mkdir()
            lib.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "SPEECH_HASH_MISMATCH"):
                native.install(self.site, offline=False)
            self.assertEqual(lib.read_bytes(), b"changed")
            run.assert_not_called()

    def test_disappearing_model_cannot_expand_confirmation_into_a_download(self):
        cache = mac.model_path(self.site)
        cache.parent.mkdir()
        plan = dict(self.setup_plan(), speech=True, whisper_library=True, library_bytes=0)
        for offline in (True, False):
            cache.write_bytes(b"cached")
            def vanish(site, *, offline):
                self.assertTrue(offline)
                cache.unlink()
            with patch.object(mac, "_darwin"), patch.object(mac, "inspect_setup", return_value=plan), \
                    patch.object(native, "install", side_effect=vanish), patch.object(mac.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "模型缺失"):
                    mac.install(self.site, plan, offline=offline, confirmed=True)
                run.assert_not_called()
                self.assertFalse(self.config.exists())

    def test_intel_doctor_loads_model_with_cpu_and_releases_on_failure(self):
        lib = MagicMock()
        lib.whisper_full_default_params_by_ref.return_value.contents = SimpleNamespace(strategy=0,n_threads=2)
        lib.whisper_context_default_params_by_ref.return_value.contents = SimpleNamespace(use_gpu=True)
        lib.whisper_init_from_file_with_params.side_effect = [None, 7]
        with patch.object(native, "_library", return_value=lib):
            with self.assertRaisesRegex(ValueError, "MAC_WHISPER_MODEL_FAILED"):
                native.probe(self.tmp / "test-lib", self.tmp / "模型.bin")
            lib.whisper_free.assert_not_called()
            native.probe(self.tmp / "test-lib", self.tmp / "模型.bin")
        self.assertFalse(lib.whisper_init_from_file_with_params.call_args.args[1].use_gpu)
        self.assertEqual(lib.whisper_free_context_params.call_count, 2)
        self.assertEqual(lib.whisper_free_params.call_count, 2)
        lib.whisper_free.assert_called_once_with(7)

    def test_model_load_failure_cannot_register_media_ready(self):
        self.binaries()
        plan = dict(self.setup_plan(), speech=True)
        with patch.object(mac, "_darwin"), patch.object(mac, "inspect_setup", return_value=plan), \
                patch.object(mac, "_get_model"), patch.object(mac, "_model_digest", return_value="a"*64), \
                patch.object(guard, "doctor", return_value={"status":"FAIL","worker_error":"MAC_WHISPER_MODEL_FAILED"}):
            with self.assertRaisesRegex(ValueError,"加载本机模型"):
                mac.install(self.site, plan, confirmed=True)
            self.assertFalse(self.config.exists())

    def test_cli_doctor_requires_model_output_even_on_zero_exit(self):
        def recognize(*args, **kw):
            out = Path(kw["cwd"])
            with wave.open(str(out / "probe.wav"),"rb") as f:
                self.assertEqual(f.readframes(f.getnframes()), bytes(32000))
            (out / "probe.json").write_text('{"transcription":[]}')
        with patch.dict(os.environ, {"VIDEO_WHISPER_CLI":"test", "VIDEO_WHISPER_MODEL":"model",
                                     "TMPDIR":str(self.tmp)}), patch.object(guard.subprocess,"run") as run:
            with self.assertRaisesRegex(ValueError, "MAC_WHISPER_MODEL_FAILED"):
                guard._probe_cli_model()
            run.side_effect = recognize
            guard._probe_cli_model()
            self.assertFalse(list(self.tmp.glob("model-*")))

    def test_intel_keeps_low_confidence_without_changing_multibyte_text(self):
        import studio_speech_worker as worker
        lib = MagicMock()
        lib.whisper_full_n_tokens.return_value = 4
        lib.whisper_full_get_token_text.side_effect = [b"[_BEG_]", b"\xe6", b"\xb2\xb3", b" "]
        lib.whisper_full_get_token_p.side_effect = [.96, .09]
        tokens = native._tokens(lib, 9, 0)
        self.assertEqual([x["p"] for x in tokens], [.96, .09])
        data = {"transcription":[dict(text="How does it", offsets={"from":0,"to":1000}),
                                 dict(text="work?", offsets={"from":1000,"to":1830}, tokens=tokens)]}
        raw, info = worker.timed_text(data,[900]*50,5000)
        self.assertEqual(raw,b"1\n00:00:00,000 --> 00:00:01,830\nHow does it work?\n")
        self.assertEqual(info["check_points"][0]["checks"], ["LOW_TOKEN_PROBABILITY"])
        data["transcription"] = [dict(text="河。", offsets={"from":0, "to":1200}, tokens=tokens)]
        raw, info = worker.timed_text(data,[900]*50,5000)
        self.assertTrue(raw.decode().endswith("河。\n"))

    def test_intel_library_checks_the_archive_member_and_extracted_bytes(self):
        data = b"inert test fixture"
        for name, mode, correct in (("unexpected", 0o100755, True), (native.MEMBER, 0o120777, True),
                                    (native.MEMBER, 0o100755, False), (native.MEMBER, 0o100755, True)):
            src = self.tmp / "official.zip"
            dst = self.tmp / ("out" if correct else "damaged")
            row = zipfile.ZipInfo(name)
            row.create_system = 3
            row.external_attr = mode << 16
            with zipfile.ZipFile(src, "w") as w:
                w.writestr(row, data)
                w.writestr("../unwanted", b"skip")
            with patch.multiple(native, ZIP_SIZE=src.stat().st_size, ZIP_SHA=preview._sha(src), BIN_SIZE=len(data),
                                BIN_SHA=hashlib.sha256(data).hexdigest() if correct else "1"*64):
                if name == native.MEMBER and mode == 0o100755 and correct:
                    native.unpack(src, dst)
                    self.assertEqual(dst.read_bytes(), data)
                    dst.chmod(0o600)
                else:
                    with self.assertRaisesRegex(ValueError, "SPEECH_HASH_MISMATCH"):
                        native.unpack(src, dst)
                self.assertFalse((self.tmp.parent / "unwanted").exists())

    def test_intel_registration_reopens_the_same_engine_even_if_cli_appears(self):
        self.binaries()
        lib = native.path_for(self.site)
        lib.parent.mkdir()
        lib.write_bytes(b"fixture 1")
        with patch.object(mac, "intel", return_value=True), patch.object(mac, "_darwin"), \
                patch.object(mac, "_model_digest", return_value="9"*64), \
                patch.multiple(native, BIN_SIZE=9, BIN_SHA=preview._sha(lib)):
            manifest = mac._manifest(self.site, True, "brew", library=True)
            self.assertEqual(set(manifest["files"]), {"ffmpeg", "ffprobe", "whisper-lib"})
            mac._register(self.site, manifest)
            self.assertEqual(mac.verify(self.config, speech=True), manifest)
            lib.write_bytes(b"fixture 2")
            with self.assertRaisesRegex(ValueError, "SPEECH_HASH_MISMATCH"):
                mac.verify(self.config, speech=True)

    def test_intel_read_only_library_cannot_be_used_as_a_program(self):
        lib = native.path_for(self.site)
        with patch.object(guard, "BREW", (self.fake,)):
            args = guard.profile(self.site / "task", [], library=lib)
        tag, = [x.split("=")[0] for x in args if x.endswith("=" + str(lib))]
        rules = [s for s in args[-1].splitlines() if '"' + tag + '"' in s]
        self.assertEqual(rules, ['(allow file-read* file-map-executable (literal (param "' + tag + '")))'])

    def test_intel_transcription_abi_and_audio_conversion(self):
        self.assertEqual(native.abi(), [48,304,4,28,40,44,72,104,268])
        path = self.tmp / "audio.wav"
        for rate in (8000, 16000):
            with wave.open(str(path), "wb") as f:
                f.setparams((1,2,rate,0,"NONE","not compressed"))
                f.writeframes(b"\x00\x80\x00\x40"*160)
            if rate == 8000:
                with self.assertRaisesRegex(ValueError, "SPEECH_BAD_TIMING"):
                    native._samples(path)
            else:
                self.assertEqual(list(native._samples(path)), [-1.0, 0.5]*160)

    def test_apple_installer_requires_confirmation_and_the_right_cpu(self):
        with patch.object(mac, "_darwin"), patch.object(mac.subprocess,"run") as call:
            with self.assertRaises(ValueError):
                mac.brew_installer(self.site)
            with patch.object(mac.os, "uname", return_value=SimpleNamespace(machine="x86_64"), create=True), \
                    self.assertRaises(ValueError):
                mac.brew_installer(self.site,confirmed=True)
            call.assert_not_called()

    def test_apple_installer_is_pinned_before_signature_check_and_never_auto_installed(self):
        payload = b"synthetic installer"
        self.enterContext(patch.object(mac,"_darwin"))
        self.enterContext(patch.object(mac.os,"uname",return_value=SimpleNamespace(machine="arm64"),create=True))
        self.enterContext(patch.object(platform,"mac_ver",return_value=("15.8",None,None)))
        self.enterContext(patch.object(mac,"BREW_PKG",(len(payload),hashlib.sha256(payload).hexdigest())))
        def simulate(cmd, **kwargs):
            if cmd[0] == "/usr/bin/curl":
                self.assertTrue(cmd[-1].startswith("https://github.com/Homebrew/brew/releases/download/"))
                Path(cmd[cmd.index("--output")+1]).write_bytes(payload)
                return
            self.assertEqual(cmd[:2],["/usr/sbin/pkgutil","--check-signature"])
            return SimpleNamespace(stdout=b"Developer ID Installer: example")
        with patch.object(mac.subprocess,"run",side_effect=simulate) as run:
            target = mac.brew_installer(self.site,confirmed=True)
            self.assertEqual(target.read_bytes(),payload)
            self.assertEqual(mac.brew_installer(self.site,confirmed=True),target)
            self.assertEqual(run.call_count,3)
        with patch.object(mac.subprocess,"run",return_value=SimpleNamespace(stdout=b"unsigned")), \
                self.assertRaisesRegex(ValueError,"签名"):
            mac.brew_installer(self.site,confirmed=True)
        target.write_bytes(b"tampered")
        with patch.object(mac.subprocess,"run") as run, self.assertRaises(ValueError):
            mac.brew_installer(self.site,confirmed=True)
        run.assert_not_called()

    def test_intel_offline_does_not_download(self):
        plan = dict(self.setup_plan(), intel_bytes=53)
        with patch.object(mac, "_darwin"), patch.object(mac, "inspect_setup", return_value=plan), \
                patch.object(mac.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                mac.install(self.site, plan, confirmed=True, offline=True)
            run.assert_not_called()

    def archive(self, name, *, extra=False, mode=0o100755):
        source = self.tmp / (name + ".zip")
        payload = ("inert " + name).encode()
        item = zipfile.ZipInfo(name)
        item.create_system = 3
        item.external_attr = mode << 16
        with zipfile.ZipFile(source, "w") as z:
            z.writestr(item, payload)
            if extra:
                z.writestr("../foreign", b"outside")
        data = source.read_bytes()
        return source, (len(data), hashlib.sha256(data).hexdigest(), len(payload), hashlib.sha256(payload).hexdigest())

    def test_untrusted_extra_zip_member_or_link_is_never_extracted(self):
        for options in (dict(extra=True), dict(mode=0o120777)):
            archive, spec = self.archive("ffmpeg", **options)
            with patch.dict(mac.INTEL, ffmpeg=spec), self.assertRaises(ValueError):
                mac._unpack_tool(archive, self.site, "ffmpeg")
            self.assertFalse((self.site / "ffmpeg").exists())
            self.assertFalse((self.site.parent / "foreign").exists())

    def test_intel_pair_rechecks_installed_files_and_requires_exact_archive(self):
        folder = mac._static_dir(self.site)
        folder.mkdir()
        for key in list(mac.INTEL):
            archive, spec = self.archive(key)
            with self.assertRaises(ValueError):
                mac._unpack_tool(archive, folder, key)
            self.enterContext(patch.dict(mac.INTEL, {key:spec}))
            mac._unpack_tool(archive, folder, key)
        if os.name == "nt":
            # NTFS exposes 0666 for writable files regardless of POSIX chmod.
            # Exercise the real POSIX execution mode on the Mac host.
            self.enterContext(patch.object(mac, "_executable", side_effect=lambda p: p.resolve(strict=True)))
        with patch.object(mac, "intel", return_value=True), patch.object(mac, "find_tool") as fn:
            self.assertEqual(set(mac._manifest(self.site, False, "intel")["files"]), set(mac.INTEL))
            (folder / "ffprobe").write_bytes(b"replacement")
            with self.assertRaises(ValueError):
                mac._manifest(self.site, False, "intel")
            fn.assert_not_called()

    def test_brew_pair_preferred_on_new_setup_despite_a_damaged_intel_cache(self):
        paths = self.binaries()
        mac._static_dir(self.site).mkdir()
        with patch.object(mac, "intel", return_value=True), patch.object(mac, "_darwin"):
            plan = mac.inspect_setup(self.site)
            self.assertEqual((plan["video_provider"], plan["intel_bytes"]), ("brew", 0))
            manifest = mac._manifest(self.site, False)
            self.assertEqual(manifest["files"]["ffmpeg"]["path"], str(paths["ffmpeg"]))
            mac._register(self.site, manifest)
            self.assertEqual(mac.verify(self.config), manifest)
            with self.assertRaises(ValueError):
                mac._manifest(self.site, False, "intel")

    def test_verifying_a_static_registration_never_picks_a_new_brew_pair(self):
        self.binaries()
        manifest = mac._manifest(self.site, False)
        for key in mac.INTEL:
            manifest["files"][key]["path"] = str(mac._static_dir(self.site) / key)
        mac._register(self.site, manifest)
        with patch.object(mac, "_darwin"), patch.object(mac, "intel", return_value=True), \
             patch.object(mac, "_static_pair", side_effect=ValueError("damaged")) as pinned:
            with self.assertRaisesRegex(ValueError, "damaged"):
                mac.verify(self.config)
            pinned.assert_called_once_with(mac._static_dir(self.site))

    def test_smoke_location_shares_heavy_lock_without_touching_the_current_site(self):
        location = self.tmp / "another Mac" / "sites" / "workspace"
        with patch.object(mac, "site_path", return_value=location):
            parent = mac.sites_root()
            self.assertTrue(parent.is_dir())
            self.assertEqual((parent / "synthetic").parent.parent, location.parent.parent)
            self.assertFalse(location.exists())

    def test_incomplete_download_preserves_existing_configuration(self):
        self.config.write_bytes(b"previous")
        source, spec = self.archive("ffmpeg")
        def download(args, **kwargs):
            dest = Path(args[args.index("--output")+1])
            dest.write_bytes(source.read_bytes() if "ffmpeg-9.1" in dest.name else b"partial")
        with patch.object(mac, "intel", return_value=True), patch.object(mac, "_darwin"), \
                patch.dict(mac.INTEL, ffmpeg=spec), patch.object(mac.subprocess, "run", side_effect=download), \
                patch.object(mac.shutil, "disk_usage", return_value=type("Usage", (), {"free":2**30})):
            with self.assertRaises(ValueError):
                mac._install_intel(self.site)
        self.assertFalse(mac._static_dir(self.site).exists())
        self.assertEqual(self.config.read_bytes(), b"previous")

    def test_no_silent_install_or_changed_plan(self):
        with patch.object(mac, "_darwin"), patch.object(mac, "inspect_setup", return_value=self.setup_plan()), \
                patch.object(mac.subprocess, "run") as runner:
            with self.assertRaises(ValueError):
                mac.install(self.site, self.setup_plan())
            with self.assertRaises(ValueError):
                mac.install(self.site, dict(self.setup_plan(), formulas=["changed"]), confirmed=True)
            runner.assert_not_called()

    def test_offline_has_no_install_fallback(self):
        plan = {**self.setup_plan(), "formulas": ["ffmpeg-full"], "brew_found": True}
        with patch.object(mac, "_darwin"), patch.object(mac, "inspect_setup", return_value=plan), \
                patch.object(mac.subprocess, "run") as runner:
            with self.assertRaises(ValueError):
                mac.install(self.site, plan, confirmed=True, offline=True)
            runner.assert_not_called()

    def test_no_sandbox_no_registration(self):
        plan = {**self.setup_plan(), "sandbox_present": False}
        with patch.object(mac, "_darwin"), patch.object(mac, "inspect_setup", return_value=plan):
            with self.assertRaises(ValueError):
                mac.install(self.site, plan, confirmed=True)
        self.assertFalse(self.config.exists())

    def test_probe_failure_keeps_prior_configuration(self):
        self.binaries()
        self.config.write_bytes(b"old")
        with patch.object(mac, "_darwin"), patch.object(guard, "doctor", return_value={"status":"FAIL"}), \
                patch.object(mac, "inspect_setup", return_value=self.setup_plan()):
            with self.assertRaises(ValueError):
                mac.install(self.site, self.setup_plan(), confirmed=True)
        self.assertEqual(self.config.read_bytes(), b"old")

    def test_runtime_registration_rejects_byte_drift(self):
        paths = self.binaries()
        with patch.object(mac, "_darwin"):
            manifest = mac._manifest(self.site, False)
            mac._register(self.site, manifest)
            self.assertEqual(mac.verify(self.config), manifest)
            mac._register(self.site, manifest)
            self.assertEqual(list(self.site.glob("preview-backup-*")), [])
            paths["ffmpeg"].write_bytes(b"different")
            with self.assertRaises(ValueError):
                mac.verify(self.config)

    def test_preview_tools_alone_do_not_enable_asr(self):
        self.binaries()
        with patch.object(mac, "_darwin"):
            mac._register(self.site, mac._manifest(self.site, False))
            with self.assertRaises(ValueError):
                mac.verify(self.config, speech=True)

    def test_runtime_registration_preserves_unrelated_data(self):
        self.binaries()
        self.config.write_bytes(b'{"custom":true}')
        with self.assertRaises(ValueError):
            mac._register(self.site, mac._manifest(self.site, False))
        self.assertEqual(self.config.read_bytes(), b'{"custom":true}')

    def test_runtime_rejects_redirected_output_root(self):
        self.binaries()
        mac._register(self.site, mac._manifest(self.site, False))
        doc = json.loads(self.config.read_bytes())
        doc["installed_runtime"] = str(self.tmp)
        self.config.write_bytes(mac._encoded(doc))
        with patch.object(mac, "_darwin"), self.assertRaises(ValueError):
            mac.verify(self.config)

    def test_model_offline_digest_and_bad_cache(self):
        local = self.tmp / "offline.bin"
        local.write_bytes(b"test")
        spec = {"model": {"size": 4, "sha256": hashlib.sha256(b"test").hexdigest()}}
        with patch.object(mac, "packages", return_value=spec), patch.object(mac.subprocess, "run") as run:
            self.assertEqual(mac._get_model(self.site, source=local), spec["model"]["sha256"])
            path = mac.model_path(self.site)
            path.write_bytes(b"same")
            with self.assertRaises(ValueError):
                mac._get_model(self.site, source=local)
            self.assertEqual(path.read_bytes(), b"same")
            run.assert_not_called()

    def test_bad_model_never_becomes_active(self):
        local = self.tmp / "offline.bin"
        local.write_bytes(b"bad")
        spec = {"model": {"size": 3, "sha256": "c"*64}}
        with patch.object(mac, "packages", return_value=spec), self.assertRaises(ValueError):
            mac._get_model(self.site, source=local)
        self.assertFalse(mac.model_path(self.site).exists())
        self.assertEqual(local.read_bytes(), b"bad")

    def test_only_fresh_candidates_after_changing_conditions(self):
        session = ui.Session(self.workspace)
        session.accept(dict(source_name="test.srt", run_id="0"*20, status="PROPOSALS_READY"))
        session.movie = self.tmp / "film.mp4"
        req = session.preview_request("B")
        self.assertEqual((req["rights"], req["timing"]), (False, False))
        session.reset()
        with self.assertRaises(ValueError):
            session.preview_request("A", rights=True, timing=True)

    def test_sample_cannot_authorize_an_unrelated_movie(self):
        session = ui.Session(self.workspace)
        session.accept(dict(source_name="demo.srt", run_id="a"*20, status="PROPOSALS_READY"), sample=True)
        session.movie = self.tmp / "example.mov"
        with self.assertRaises(ValueError):
            session.preview_request("A", rights=True, timing=True)

    def test_speech_binding_survives_replan_not_source_change(self):
        session = ui.Session(self.workspace)
        task = dict(source_name="file.srt", run_id="a"*20, status="PROPOSALS_READY")
        session.movie = self.tmp / "original.mov"
        session.accept(dict(task, speech={"source_sha256":"b"*64}))
        session.reset()
        session.accept(task)
        self.assertEqual(session.preview_request("B")["asr_source"], "b"*64)
        session.reset(source=True)
        self.assertIsNone(session.speech)
        self.assertIsNone(session.movie)

    def test_real_text_roundtrip_and_changed_inbox(self):
        task = ui.demo(self.workspace)["task"]
        self.assertEqual(task["native_reviewer"], "NOT_RUN")
        page = ui.open_output(self.workspace, task, "compare_html")
        self.assertTrue(page.is_file())
        (self.workspace / "inbox" / task["source_name"]).write_bytes(b"changed")
        with self.assertRaises(agent.Refused):
            ui.desk.previous(self.workspace, task)
        page.write_text("changed", encoding="utf-8")
        with self.assertRaises(ui.clients.CheckFailed):
            ui.open_output(self.workspace, task, "compare_html")

    def test_listen_page_must_match_local_caption_receipt(self):
        folder = self.site / "transcripts" / "asr-demo"
        folder.mkdir(parents=True)
        page = folder / ("listen-" + hashlib.sha256(b"ok").hexdigest()[:12] + ".html")
        page.write_bytes(b"ok")
        speech_item = {"listen":str(page), "archive":str(folder / "transcript.srt")}
        self.assertEqual(ui.listen_file(self.site, speech_item), page)
        page.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            ui.listen_file(self.site, speech_item)

    def test_bootstrap_is_posix_and_pinned(self):
        script = (TOOLS.parent / "Studio.command").read_bytes()
        self.assertTrue(script.startswith(b"#!/bin/sh\n"))
        self.assertNotIn(b"\r", script)
        for value in (b"pkgutil --check-signature", b"shasum -a 256", b"python.org/ftp/python/",
                      b"--proto-redir '=https'", b"-I -B -X utf8", b"tkinter"):
            self.assertIn(value, script)
        self.assertEqual(len(re.findall(rb"digest='[0-9a-f]{64}'", script)), 1)
        self.assertNotIn(b"sudo ", script)
        self.assertNotIn(b"xattr ", script)
        text_only = script.split(b") probe='import sys;", 1)[0]
        self.assertIn(b"--self-test", text_only)
        self.assertNotIn(b"--doctor", text_only)
        self.assertNotIn(b"--mac-smoke", text_only)


class Isolation(unittest.TestCase):
    def test_memory_receipt_rejects_missing_or_over_budget_samples(self):
        for k,v in (("samples",0), ("peak_bytes",False), ("peak_bytes",2**32),
                    ("budget_mib",0), ("policy","FILES_ONLY")):
            r = proof()
            r["memory"][k]=v
            with patch.object(sys, "platform","darwin"), self.assertRaisesRegex(ValueError, "MAC_MEMORY"):
                guard.verify_receipt(r, "interview-draft")

    def test_group_watchdog_reaps_on_excess_or_repeated_missing_readings(self):
        for observed, code in ((512*1024**2, "MAC_MEMORY_EXCEEDED"), (None, "MAC_MEMORY_UNVERIFIED")):
            with patch.object(guard,"_group_meter",return_value=lambda group: observed), \
                    patch.object(guard.subprocess,"Popen") as spawn, \
                    patch.object(guard.signal,"SIGKILL",9,create=True), \
                    patch.object(guard.os,"killpg",create=True) as kill:
                child = spawn.return_value
                child.pid = 71
                child.poll.return_value = None
                child.communicate.side_effect = guard.subprocess.TimeoutExpired("unit", 0.25)
                memory = dict(samples=0, peak_bytes=0, budget_mib=256)
                with self.assertRaisesRegex(ValueError,code):
                    guard._run(["unit"], {}, Path.cwd(), 60, memory)
                self.assertEqual(child.communicate.call_count, 1 if observed else 3)
                self.assertEqual(memory["peak_bytes"], observed or 0)
                kill.assert_called_once()
                child.wait.assert_called_once()

    def test_speech_reports_a_real_budget_failure_instead_of_bad_audio(self):
        receipt = dict(status="FAIL", acl_cleanup="NO_GRANTS", worker_error="MAC_MEMORY_EXCEEDED")
        with patch.object(sys, "platform", "darwin"), self.assertRaises(agent.Refused) as exc:
            speech._review_receipt(receipt)
        self.assertIn("内存预算", exc.exception.result["message"])

    def test_fixture_matches_director_minimum(self):
        code = Path(guard.__file__).read_text("utf-8")
        self.assertIn("testsrc2=size=1280x720:rate=25:duration=48", code)
        self.assertEqual(len(ui.desk.EXAMPLE)*4, 48)

    def test_macos_receipt_is_native_only(self):
        with patch.object(sys, "platform", "win32"), self.assertRaises(ValueError):
            guard.verify_receipt(proof(), "interview-draft")

    def test_macos_receipt_is_component_specific(self):
        with patch.object(sys, "platform", "darwin"):
            guard.verify_receipt(proof(), "interview-draft")
            with self.assertRaises(ValueError):
                guard.verify_receipt(proof(), "transcribe")
            speech._review_receipt(proof("transcribe"))
            with self.assertRaises(ValueError):
                speech._review_receipt(proof())

    def test_macos_receipt_does_not_reuse_an_acl_stamp(self):
        for key, value in (("mode", "ZERO_CAPABILITY_COMMAND"),("acl_cleanup","REVOKED"),
                           ("exit_code", False),("process_cleanup","UNKNOWN"),("profile_sha256","")):
            with self.subTest(field=key), patch.object(sys, "platform", "darwin"), self.assertRaises(ValueError):
                guard.verify_receipt({**proof(), key:value}, "interview-draft")

    def test_incomplete_or_network_reachable_child_blocks(self):
        for side in ("parent", "child"):
            for field, value in (("network",{"external":111,"loopback":errno.EACCES}),
                                 ("read_denied",False),("write_denied",False),
                                 ("network",{"external":True,"loopback":errno.EPERM})):
                data = copy.deepcopy(proof())
                data["preflight"][side][field] = value
                with self.subTest(side=side, field=field), patch.object(sys,"platform","darwin"), self.assertRaises(ValueError):
                    guard.verify_receipt(data,"interview-draft")

    def test_profile_never_treats_a_path_as_policy(self):
        root = Path(__file__).resolve().parent.parent.parent / "space (quoted) '"
        with patch.object(guard, "BREW", (Path(sys.base_prefix).resolve() / "brew",)):
            result = guard.profile(root / "output", [], source=root / "selected.mov")
        content = result[-1]
        self.assertIn("(deny default)", content)
        self.assertIn("(deny network*)", content)
        self.assertNotIn("quoted", content)
        self.assertTrue(any(str(root / "selected.mov") in arg for arg in result[:-1]))
        self.assertEqual(content.count("file-write*"), 1)

    def test_dyld_can_open_root_directory_not_its_descendants(self):
        self.assertIn('(allow file-read* (literal "/"))', guard._BASIC)
        self.assertNotIn('(subpath "/")', guard._BASIC)
        self.assertIn('(deny network*)', guard._BASIC)

    def test_rejects_broad_output_path(self):
        with self.assertRaises(ValueError):
            guard.profile(Path(Path.cwd().anchor), [])

    def test_unverified_process_is_never_a_worker(self):
        with patch.object(sys, "platform", "linux"), self.assertRaises(RuntimeError):
            guard._deny_test(Path.cwd() / "canary")

    def test_deny_probe_tests_write_without_requesting_read(self):
        with patch.object(sys, "platform", "darwin"), patch.object(guard.socket, "socket") as sock, \
                patch.object(guard.os,"open", side_effect=[PermissionError(), 29]) as file_open, \
                patch.object(guard.os,"close") as file_close:
            sock.return_value.__enter__.return_value.connect_ex.return_value = errno.EPERM
            with self.assertRaisesRegex(RuntimeError, "MAC_FILES_UNVERIFIED"):
                guard._deny_test("canary")
            self.assertEqual([item.args[1] for item in file_open.call_args_list], [os.O_RDONLY, os.O_WRONLY])
            file_close.assert_called_once_with(29)

    def test_preflight_cannot_fall_back_to_host(self):
        with patch.object(mac, "_darwin"), patch.object(Path, "is_file", return_value=False), \
                patch.object(guard, "_run") as runner:
            with self.assertRaises(ValueError):
                guard.run(Path.cwd(), {}, Path.cwd(), "doctor")
            runner.assert_not_called()


class Timeline(unittest.TestCase):
    @staticmethod
    def fixture():
        from test_r20_preview_audit import fixture_plan, fixture_report
        d = fixture_plan()
        return d, fixture_report(d)["measurements"]

    def test_xml_time_and_uri_are_frame_exact(self):
        plan, measured = self.fixture()
        source = Path.cwd() / "space & 测试.mov"
        root = ET.fromstring(timeline.fcpxml(plan, measured, source))
        self.assertEqual(root.find(".//asset").get("src"), source.as_uri())
        self.assertEqual(root.find(".//asset-clip").get("start"), "8s")
        self.assertEqual(root.find(".//sequence").get("duration"), "4s")
        self.assertEqual(root.find(".//format").get("frameDuration"), "1/25s")

    def test_xml_fractional_timebase(self):
        plan, measured = self.fixture()
        plan["chunk_cache"]["render_settings"]["fps_rational"] = "30000/1001"
        measured["source_clock"]["grid"]["rate"] = measured["fps_rational"] = "30000/1001"
        measured["frame_count"] = 120
        with self.assertRaisesRegex(ValueError, "原片帧"):
            timeline.fcpxml(plan, measured, Path.cwd() / "camera.mp4")
        plan["segments"][0].update(target_sec="4.004", spec={"in_sec":"8.008", "out_sec":"12.012"})
        plan["total_target_sec"] = "4.004"
        root = ET.fromstring(timeline.fcpxml(plan, measured, Path.cwd() / "camera.mp4"))
        self.assertEqual(root.find(".//format").get("frameDuration"), "1001/30000s")
        self.assertEqual(root.find(".//sequence").get("duration"), "1001/250s")

    def test_reverse_order_export_retains_source_time(self):
        plan, measured = self.fixture()
        plan["segments"].append(dict(id="K2", decision="KEEP", order=2, layer="primary",
                                     program_in_sec="4", target_sec="2", spec=dict(in_sec="1",out_sec="3")))
        plan["total_target_sec"] = "6"
        measured["frame_count"] = 150
        root = ET.fromstring(timeline.fcpxml(plan, measured, Path.cwd() / "camera.mp4"))
        self.assertEqual([(r.get("offset"), r.get("start")) for r in root.findall(".//asset-clip")],
                         [("0s", "8s"), ("4s", "1s")])

    def test_xml_wrong_clock_or_source_rejected(self):
        plan, measured = self.fixture()
        for attr, value in (("sha256","e"*64),("frame_count",10),("grid",dict(status="FAIL", rate="25"))):
            with self.subTest(field=attr), self.assertRaises(ValueError):
                row = copy.deepcopy(measured)
                row["source_clock"][attr] = value
                timeline.fcpxml(plan,row,Path.cwd() / "source.mp4")
