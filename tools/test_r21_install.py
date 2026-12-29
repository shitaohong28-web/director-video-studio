"""Exercise the real Windows installation entry points with inert offline fixtures."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import unittest

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import test_r19_portable as prior


@unittest.skipUnless(os.name == "nt", "Windows PowerShell and WPF")
class InstallPlan(unittest.TestCase):
    invoke = prior.PortableSetup.invoke
    write_lock = prior.PortableSetup.write_lock

    def setUp(self):
        prior.PortableSetup.setUp(self)
        self.lock["python"] = prior.make_archive(self.cache, "py.zip", {"marker.txt": b"verified"})
        self.media = {"pkg/bin/ffmpeg.exe": b"media", "pkg/bin/ffprobe.exe": b"probe", "pkg/LICENSE": b"license"}
        self.lock["preview"] = prior.make_archive(self.cache, "av.zip", self.media)
        self.write_lock()
        self.cli = {"whisper-cli.exe": b"cli", "example.dll": b"lib"}
        spec = prior.make_archive(self.cache, "whisper-bin-x64.zip",
                                  {"Release/" + k: v for k, v in self.cli.items()})
        spec["files"] = {k: prior.digest(v) for k, v in self.cli.items()}
        self.model = self.cache / "ggml-small.bin"
        self.model.write_bytes(b"weights")
        self.voice = {"cli": spec, "model": {"name": self.model.name, "size": 7, "urls": ["offline"],
                                             "sha256": prior.digest(self.model.read_bytes())}}
        (self.source / "tools" / "speech-lock.json").write_text(json.dumps(self.voice), encoding="utf-8")
        self.offline = ("-Cache", self.cache, "-Mode", "Speech")

    def plan(self, *args):
        result = json.loads(self.invoke("-File", self.setup, "-DryRun", *args))
        self.assertFalse(result["network_used"])
        self.assertRegex(result["plan_id"], r"^[A-F0-9]{64}$")
        return result

    def installed_base(self):
        python = self.base / "python-3.14.11"
        python.mkdir(parents=True)
        (python / "marker.txt").write_bytes(b"verified")
        media = self.base / "ffmpeg-9.0.2"
        (media / "ffmpeg").mkdir(parents=True)
        rows = []
        for name, raw in self.media.items():
            file = media / "LICENSE" if name.endswith("LICENSE") else media / "ffmpeg" / Path(name).name
            file.write_bytes(raw)
            if file.suffix == ".exe":
                rows.append({"path": str(file), "sha256": prior.digest(raw)})
        (media / "installed-tools.json").write_text(json.dumps({"scope": "interview-preview", "files": rows}))

    def installed_speech(self, folder):
        (folder / "bin").mkdir(parents=True)
        (folder / "models").mkdir()
        for name, raw in self.cli.items():
            (folder / "bin" / name).write_bytes(raw)
        shutil.copyfile(self.model, folder / "models" / self.model.name)

    def test_all_misses_and_corrupt_cache_reported_before_writes(self):
        (self.cache / "av.zip").unlink()
        (self.cache / self.voice["cli"]["name"]).write_bytes(b"bad")
        self.model.unlink()
        partial = self.cache / (self.model.name + ".part")
        partial.write_bytes(b"prefix")
        before = {p.name: p.read_bytes() for p in self.cache.iterdir()}
        plan = self.plan(*self.offline)
        self.assertFalse(plan["ready"])
        self.assertEqual([d["state"] for d in plan["dependencies"]], ["CACHED", "MISSING", "CORRUPT", "MISSING"])
        self.assertEqual(plan["download_bytes"], self.lock["preview"]["size"] + self.voice["cli"]["size"] + 7)
        message = self.invoke("-File", self.setup, *self.offline, expected=2)
        for name in ("av.zip", self.voice["cli"]["name"], self.model.name, "HASH_MISMATCH"):
            self.assertIn(name, message)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.cache.iterdir()})
        self.assertFalse(self.base.exists())

    def test_revalidate_existing_components_and_keep_prior_site(self):
        self.installed_base()
        self.model.unlink()
        plan = self.plan(*self.offline)
        self.assertEqual([d["state"] for d in plan["dependencies"]], ["INSTALLED", "INSTALLED", "CACHED", "MISSING"])
        self.assertEqual(plan["download_bytes"], 7)
        prior_config = Path(plan["config"]).with_name("text.json")
        prior_config.parent.mkdir(parents=True)
        prior_config.write_bytes(b"preserve")
        self.assertIn("OFFLINE_PACKAGE_MISSING", self.invoke("-File", self.setup, *self.offline, expected=2))
        self.assertEqual(prior_config.read_bytes(), b"preserve")
        self.assertFalse(Path(plan["config"]).exists())
        self.assertFalse((self.base / "setup.lock").exists())
        (self.base / "ffmpeg-9.0.2/ffmpeg/ffprobe.exe").write_bytes(b"wrong")
        damaged = self.plan(*self.offline)
        self.assertEqual(damaged["dependencies"][1]["state"], "CORRUPT")

    def test_speech_import_and_explicit_repair_do_not_damage_previous_runtime(self):
        self.installed_base()
        previous = self.base / "whisper-1.9.2"
        source = self.root / "working"
        self.installed_speech(previous)
        self.installed_speech(source)
        good = self.plan(*self.offline, "-RepairSpeech")
        self.assertFalse(good["repair_speech"])
        self.assertEqual([d["state"] for d in good["dependencies"]], ["INSTALLED"] * 4)
        bad = previous / "models" / self.model.name
        bad.write_bytes(b"changed")
        refused = self.plan(*self.offline)
        self.assertEqual(refused["dependencies"][3]["issue"], "SPEECH_REPAIR_REQUIRED")
        self.model.unlink()
        self.assertIn("OFFLINE_PACKAGE_MISSING", self.invoke("-File", self.setup, *self.offline,
                                                            "-RepairSpeech", expected=2))
        imported = self.plan(*self.offline, "-SpeechFrom", source, "-RepairSpeech")
        self.assertTrue(imported["repair_speech"])
        self.assertEqual(imported["download_bytes"], 0)
        self.assertEqual([d["state"] for d in imported["dependencies"][-2:]], ["IMPORTED", "IMPORTED"])
        (source / "bin" / "example.dll").write_bytes(b"bad")
        self.assertFalse(self.plan(*self.offline, "-SpeechFrom", source, "-RepairSpeech")["ready"])
        self.assertEqual(bad.read_bytes(), b"changed")
        self.assertFalse((self.base / "setup.lock").exists())

    def test_low_space_blocks_even_with_all_files_cached(self):
        helper = self.source / "tools" / "portable-paths.ps1"
        with helper.open("a", encoding="utf-8") as stream:
            stream.write("\nfunction Get-StudioFreeSpace { return 1L }\n")
        plan = self.plan(*self.offline)
        self.assertFalse(plan["space_ok"])
        self.assertFalse(plan["ready"])
        self.assertEqual(plan["available_bytes"], 1)
        self.assertGreater(plan["required_bytes"], 64 * 1024**2)
        self.assertEqual(plan["download_bytes"], 0)
        self.assertIn("DISK_SPACE", self.invoke("-File", self.setup, *self.offline, expected=2))
        self.assertFalse(self.base.exists())

    def test_partial_progress_and_versioned_speech_cache_only_read_on_dry_run(self):
        archives = self.base / "archives"
        voice = archives / "whisper-1.9.2"
        voice.mkdir(parents=True)
        partial = archives / "py.zip.part"
        partial.write_bytes((self.cache / "py.zip").read_bytes()[:5])
        shutil.copyfile(self.model, voice / self.model.name)
        shutil.copyfile(self.cache / self.voice["cli"]["name"], voice / (self.voice["cli"]["name"] + ".part"))
        plan = self.plan("-Download", "-Mode", "Speech")
        self.assertEqual([d["state"] for d in plan["dependencies"]], ["PARTIAL", "MISSING", "CACHED_PARTIAL", "CACHED"])
        self.assertEqual(plan["download_bytes"], sum(p["size"] for p in self.lock.values()) - 5)
        self.assertFalse((self.base / "setup.lock").exists())
        self.assertEqual(partial.stat().st_size, 5)
        self.assertFalse((voice / self.voice["cli"]["name"]).exists())
        # Offline planning also finds prior versioned downloads, but never consumes .part.
        offline = self.plan("-Mode", "Speech")
        self.assertEqual([d["state"] for d in offline["dependencies"]], ["MISSING"] * 3 + ["CACHED"])

    def test_repeat_plan_and_cancel_before_install(self):
        archive = self.base / "archives"
        archive.mkdir(parents=True)
        shutil.copyfile(self.cache / "py.zip", archive / "py.zip")
        plan = self.plan("-Mode", "Text", "-Download")
        self.assertEqual(plan["download_bytes"], 0)
        self.assertTrue(plan["ready"])
        self.assertIn("Cancelled", self.invoke("-File", self.setup, "-Interactive", "-ExpectedPlan",
                                              plan["plan_id"], input_data=b"2\r\nn\r\n"))
        self.assertEqual(list(self.base.iterdir()), [archive])

    def test_flat_and_versioned_voice_packages_selected_individually_and_bound_to_plan(self):
        self.installed_base()
        archive = self.base / "archives"
        version = archive / "whisper-1.9.2"
        version.mkdir(parents=True)
        cli = self.voice["cli"]["name"]
        for name in (cli, self.model.name):
            shutil.copyfile(self.cache / name, archive / name)
        flat = self.plan("-Mode", "Speech", "-Cache", archive)
        self.assertEqual([Path(d["source_directory"]) for d in flat["dependencies"][2:]], [archive, archive])
        self.assertEqual(flat["download_bytes"], 0)
        shutil.copyfile(archive / cli, version / cli)
        broken = version / (self.model.name + ".part")
        broken.write_bytes(b"damaged")
        mixed = self.plan("-Mode", "Speech", "-Download")
        self.assertEqual(mixed["download_bytes"], 0)
        self.assertEqual([Path(d["source_directory"]) for d in mixed["dependencies"][2:]], [version, archive])
        self.assertFalse(mixed["can_quarantine"])
        self.assertEqual(broken.read_bytes(), b"damaged")
        changed = self.invoke("-File", self.setup, "-Mode", "Speech", "-Cache", archive,
                              "-ExpectedPlan", flat["plan_id"], expected=2)
        self.assertIn("SETUP_PLAN_CHANGED", changed)
        self.assertFalse((self.base / "setup.lock").exists())

    def test_partial_recovery_rejects_offline_and_replaced_bytes(self):
        cache = self.base / "archives"
        cache.mkdir(parents=True)
        part = cache / "py.zip.part"
        part.write_bytes(b"!" * self.lock["python"]["size"])
        args = ("-Mode", "Text", "-Download")
        plan = self.plan(*args)
        self.assertTrue(plan["can_quarantine"])
        self.assertEqual(plan["dependencies"][0]["partial_sha256"], prior.digest(part.read_bytes()).upper())
        self.assertFalse(self.plan("-Mode", "Text", "-Cache", cache)["can_quarantine"])
        self.assertIn("PARTIAL_CONSENT_REQUIRED", self.invoke("-File", self.setup, *args,
                                                             "-QuarantinePartial", expected=2))
        approved = ("-QuarantinePartial", "-ExpectedPlan", plan["plan_id"])
        self.assertIn("SETUP_PLAN_CHANGED", self.invoke("-File", self.setup, "-Mode", "Text",
                                                       "-Cache", cache, *approved, expected=2))
        new = b"?" * self.lock["python"]["size"]
        part.write_bytes(new)
        self.assertIn("SETUP_PLAN_CHANGED", self.invoke("-File", self.setup, *args, *approved, expected=2))
        self.assertEqual(part.read_bytes(), new)
        self.assertEqual(list(cache.iterdir()), [part])
        self.assertFalse((self.base / "setup.lock").exists())

    def test_bad_existing_config_blocks_download_and_only_selected_config_is_checked(self):
        self.installed_base()
        key = prior.digest(str(self.source).lower().encode())[:16]
        site = self.base / "sites" / key
        site.mkdir(parents=True)
        config = site / "preview.json"
        text = site / "text.json"
        text.write_bytes(b"malformed unrelated config")
        wanted = {"code_root": str(self.source), "production_root": str(site / "work"),
                  "python": str(self.base / "python-3.14.11/python.exe"),
                  "installed_runtime": str(self.base / "ffmpeg-9.0.2"), "extra": {"names": ["a", "b"]}}
        args = ("-Mode", "Speech", "-Download")
        config.write_text(json.dumps(wanted), encoding="utf-8-sig")
        parsed = self.plan(*args)
        self.assertEqual(parsed["config_state"]["status"], "VERIFIED", parsed)
        self.assertEqual(parsed["download_bytes"], sum(p["size"] for p in self.voice.values()))
        # Inert fixture: never let this test invoke the downloader, even on a regression.
        with (self.source / "tools" / "portable-paths.ps1").open("a", encoding="utf-8") as helper:
            helper.write("\nfunction Receive-StudioPackage { throw 'UNEXPECTED_FETCH' }\n")
        for raw, issue in ((b"{bad", "CORRUPT_EXISTING_CONFIG"),
                           (b'{"x":0,"x":1,' + json.dumps(wanted).encode()[1:], "CORRUPT_EXISTING_CONFIG"),
                           (json.dumps({**wanted, "code_root": str(self.root)}).encode(), "CONFIG_CONFLICT"),
                           (json.dumps({**wanted, "installed_runtime": str(self.root)}).encode(), "CONFIG_CONFLICT")):
            with self.subTest(issue=issue):
                config.write_bytes(raw)
                result = self.invoke("-File", self.setup, *args, expected=2)
                self.assertIn(issue, result)
                self.assertNotIn("UNEXPECTED_FETCH", result)
                self.assertEqual(config.read_bytes(), raw)
                self.assertFalse((self.base / "setup.lock").exists())
                self.assertFalse((self.base / "archives").exists())

    def test_exfat_source_or_target_stops_media_but_text_is_allowed(self):
        helper = self.source / "tools" / "portable-paths.ps1"
        with helper.open("a", encoding="utf-8") as stream:
            stream.write("""
function Get-StudioFileSystem([string]$Base) {
    if ($Base -eq $env:TEST_EXFAT) {return 'exFAT'}
    return 'NTFS'
}
""")
        for role, path in (("source", self.source), ("target", self.base)):
            self.env["TEST_EXFAT"] = str(path)
            plan = self.plan(*self.offline)
            self.assertFalse(plan["ready"])
            self.assertEqual(plan["media_acl_unsupported"], [role])
            self.assertIn("PERSISTENT_ACL_REQUIRED", " ".join(plan["issues"]))
        refused = self.invoke("-File", self.setup, "-Mode", "Preview", "-Cache", self.cache, expected=2)
        self.assertIn("PERSISTENT_ACL_REQUIRED", refused)
        self.assertTrue(self.plan("-Mode", "Text", "-Cache", self.cache)["ready"])
        self.assertFalse(self.base.exists())

    def test_space_hint_tracks_actual_volume_without_blocking_reuse(self):
        window = self.source / "tools" / "studio_window.ps1"
        shutil.copyfile(TOOLS / window.name, window)
        self.env.update(TEST_WINDOW=str(window))
        out = self.invoke("-STA","-NonInteractive","-Command", r"""
            $ErrorActionPreference='Stop'
            [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
            . $env:TEST_WINDOW
            $State.Layout=Get-StudioPortableLayout $SourceRoot
            $wanted=[IO.Path]::GetPathRoot($State.Layout.base)
            function Get-StudioVolumeBytes([string]$Drive) {
                if ($Drive -ne $wanted -or $script:free -lt 0) {throw 'unavailable'}
                return $script:free
            }
            $report=@{preview_ready=$true;preview_check='PREFLIGHT_REQUIRED';speech_check='VERIFY_ON_USE'}
            $cases=foreach($bytes in @(0,64MB,(64MB+32000*30),(64MB+32000*60*8),4GB,-1)){
                $script:free=$bytes
                Set-StudioHealth $report 'checked'
                [pscustomobject]@{space=$UI.VolumeFree.Text;limit=$UI.SpeechSpace.Text;message=$UI.Message.Text;
                    canUse=$State.Ready -and $State.SpeechReady -and $State.Media;low=$State.SpaceLow}
            }
            $script:free=0
            $report.preview_ready=$false
            $report.preview_check='REPAIR_REQUIRED'
            Set-StudioHealth $report 'checked'
            $full=$UI.Message.Text
            $script:free=1GB
            Set-StudioHealth $report 'checked'
            $bad=$UI.Message.Text
            $report.speech_check='NOT_INSTALLED'
            Set-StudioHealth $report 'checked'
            [ordered]@{cases=$cases;full=$full;bad=$bad;absent=$UI.SpeechSpace.Text;
                fault=(Explain-StudioFailure 'OSError [WinError 112]' $null)}|ConvertTo-Json -Depth 4 -Compress
        """)
        row = json.loads(out)
        self.assertEqual([x["low"] for x in row["cases"]],[True,True,False,False,False,False])
        self.assertTrue(all(x["canUse"] for x in row["cases"]))
        self.assertEqual([x["limit"] for x in row["cases"]],["新识别空间不足","新识别空间不足",
                         "新识别上限约 30 秒","新识别上限约 8 分钟","新识别上限 3 小时",""])
        self.assertIn("未知",row["cases"][-1]["space"])
        self.assertIn("释放",row["full"])
        self.assertNotIn("修复",row["full"])
        self.assertIn("修复",row["bad"])
        self.assertFalse(row["absent"])
        self.assertIn("空间不足",row["fault"])

    def test_window_preserves_partial_then_replans_before_download(self):
        window = self.source / "tools" / "studio_window.ps1"
        shutil.copyfile(TOOLS / window.name, window)
        self.env.update(TEST_WINDOW=str(window))
        archive = self.base / "archives"
        archive.mkdir(parents=True)
        part = archive / "py.zip.part"
        data = b"!" * self.lock["python"]["size"]
        part.write_bytes(data)
        self.env["TEST_PART"] = str(part)
        with (self.source / "tools" / "portable-paths.ps1").open("a", encoding="utf-8") as helper:
            helper.write("\nfunction Receive-StudioPackage { throw 'UNEXPECTED_FETCH' }\n")
        out = self.invoke("-STA", "-NonInteractive", "-Command", r"""
            $ErrorActionPreference='Stop'
            [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
            . $env:TEST_WINDOW
            $State.Layout=Get-StudioPortableLayout $SourceRoot
            $script:kinds=@()
            $script:questions=@()
            function Request-StudioInstallDecision($Text,$Title,$Icon) {
                $script:questions+=$Title
                return $script:questions.Count -eq 2
            }
            foreach ($attempt in 1..2) {
                Start-StudioInstall Text
                while ($State.Busy) {
                    $script:kinds+=$State.Busy.Kind
                    if (!$State.Busy.Process.WaitForExit(10000)) {throw 'worker timeout'}
                    $State.Busy.Stdout.Wait()
                    $State.Busy.Stderr.Wait()
                    Receive-StudioResult
                }
                if ($attempt -eq 1 -and ![IO.File]::Exists($env:TEST_PART)) {throw 'changed without consent'}
            }
            @{kinds=$script:kinds;questions=$script:questions;message=$UI.Message.Text}|ConvertTo-Json -Compress
        """)
        result = json.loads(out)
        self.assertEqual(result["kinds"], ["setup-plan", "setup-plan", "setup-quarantine", "setup-plan"], result)
        self.assertEqual(len(result["questions"]), 3)
        self.assertIn("重新检查", result["questions"][0])
        self.assertIn("配置工作室", result["questions"][-1])
        backup, = archive.iterdir()
        self.assertTrue(backup.name.startswith(part.name + ".rejected-"))
        self.assertEqual(backup.read_bytes(), data)
        self.assertFalse((self.base / "python-3.14.11").exists())

    def test_cache_loss_does_not_authorize_a_larger_download(self):
        self.env.update(TEST_HELPER=str(self.source / "tools" / "portable-paths.ps1"), TEST_CACHE=str(self.cache))
        (self.cache / "py.zip").unlink()
        output = self.invoke("-Command", r"""
            $ErrorActionPreference='Stop'
            . $env:TEST_HELPER
            try {Receive-StudioPackage (Get-StudioLock).python $env:TEST_CACHE $true 0}
            catch {Write-Output $_.Exception.Message}
        """)
        self.assertIn("SETUP_PLAN_CHANGED", output)
        self.assertFalse((self.cache / "py.zip.part").exists())

    def test_junction_cache_ancestor_refused(self):
        import _winapi
        link = self.root / "redirect"
        _winapi.CreateJunction(str(self.cache), str(link))
        child = self.cache / "sub"
        child.mkdir()
        result = self.invoke("-File", self.setup, "-DryRun", "-Cache", link / "sub", expected=2)
        self.assertIn("UNSAFE_PATH", result)
        self.assertFalse(self.base.exists())

    def test_window_dry_run_then_changed_plan_rechecks_prior_install(self):
        # Exercise real WPF dispatch and both installer processes without opening a window.
        # Substitute only the confirmation dialog and the synthetic prior site's health reply.
        window = self.source / "tools" / "studio_window.ps1"
        shutil.copyfile(TOOLS / window.name, window)
        self.start.write_text("""if (($args -join ' ') -ne 'portable check-agents'){exit 31}
        '{"status":"MCP_OK","tools":[],"preview_ready":false,"speech_check":"NOT_INSTALLED"}'
        """, encoding="utf-8-sig")
        self.env.update(TEST_WINDOW=str(window), TEST_CACHE=str(self.cache))
        out = self.invoke("-STA", "-NonInteractive", "-Command", r"""
            $ErrorActionPreference='Stop'
            [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
            . $env:TEST_WINDOW
            $State.Layout=Get-StudioPortableLayout $SourceRoot
            [void][IO.Directory]::CreateDirectory($State.Layout.site)
            $prior=@{code_root=$SourceRoot;production_root=Join-Path $State.Layout.site 'work';
                python=Join-Path $State.Layout.python 'python.exe';custom='preserve'}
            [IO.File]::WriteAllText($State.Layout.text,($prior|ConvertTo-Json -Compress))
            $script:kinds=@()
            function Confirm-StudioInstall($Plan) {
                if (!$Plan.ready -or $Plan.download_allowed -or $Plan.mode -ne 'Text') {throw 'bad offline plan'}
                $script:info=Format-StudioInstallPlan $Plan
                [IO.File]::WriteAllText((Join-Path $env:TEST_CACHE 'py.zip'),'changed')
                return $true
            }
            Start-StudioInstall Text $env:TEST_CACHE
            while ($State.Busy) {
                $script:kinds+=$State.Busy.Kind
                if (!$State.Busy.Process.WaitForExit(10000)) {throw 'worker timeout'}
                $State.Busy.Stdout.Wait()
                $State.Busy.Stderr.Wait()
                Receive-StudioResult
            }
            @{kinds=$script:kinds;info=$script:info;message=$UI.Message.Text;ready=$State.Ready;
                media=$State.Media;enabled=$UI.GoPlan.IsEnabled;prior=([IO.File]::ReadAllText($State.Layout.text)|ConvertFrom-Json).custom} |
                ConvertTo-Json -Compress
        """)
        result = json.loads(out)
        self.assertEqual(result["kinds"], ["setup-plan", "setup", "check"], result)
        self.assertIn("py.zip", result["info"])
        self.assertIn("发生变化", result["message"])
        self.assertTrue(result["ready"] and result["enabled"])
        self.assertFalse(result["media"])
        self.assertEqual(result["prior"], "preserve")
        self.assertFalse((self.base / "setup.lock").exists())


if __name__ == "__main__":
    unittest.main()
