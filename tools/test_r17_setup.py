"""Isolated Windows onboarding checks. No packages, real media, ACL changes or account access."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import studio_bootstrap as sb
import studio_budget
import studio_environment as env
import studio_quickstart as sq


class SetupTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="工作室 测试 ")
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.user = self.base / "用户 甲"
        self.home = self.user / ".video-director"
        self.config = self.home / "environment.json"
        self.legacy = self.user / "AppData/Local/DirectorVideoStudio" / "home" / "config/environment.json"
        isolated = {key: value for key, value in os.environ.items()
                    if key.upper() in {"WINDIR", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "PATHEXT"}}
        path = [Path(sys.executable).parent]
        if os.name == "nt":
            system32 = Path(os.environ["SystemRoot"]) / "System32"
            path += [system32, system32 / "WindowsPowerShell/v1.0"]
        isolated.update(HOME=str(self.user), USERPROFILE=str(self.user),
                        LOCALAPPDATA=str(self.user / "AppData/Local"), PATH=os.pathsep.join(map(str, path)),
                        VIDEO_DIRECTOR_PYTHON=sys.executable, PYTHONNOUSERSITE="1", PYTHONUTF8="1")
        self.enterContext(patch.dict(os.environ, isolated, clear=True))

    def command(self, *args, code=0):
        result = subprocess.run(list(map(str, args)), capture_output=True, cwd=self.base, encoding="utf-8",
                                errors="replace", timeout=60)
        self.assertEqual(result.returncode, code, (result.stdout + result.stderr)[-1500:])
        return result

    def test_manager_alias_is_not_a_python_or_a_probe_target(self):
        for path in (r"programs\PyManager\python.exe", "tools/PYMANAGER/python3.exe",
                     "PyManager/python.exe", r"bin\pymanager.exe",
                     r"vendor\WindowsApps\python.exe"):
            with self.subTest(path=path):
                self.assertTrue(sb._is_windows_store_stub(path))
                self.assertTrue(sb._is_windows_store_stub(str(self.base / path)))
        for path in ("Python312/python.exe", "PyManager/versions/3.12/python.exe",
                     "Apps/MyPyManager/python3.exe"):
            self.assertFalse(sb._is_windows_store_stub(path))
        stub = self.base / "PyManager" / "python.exe"
        stub.parent.mkdir()
        stub.write_bytes(b"not executable")
        with patch.object(sb.subprocess, "run") as run:
            self.assertEqual(sb._probe_binary([stub], ["-B", "-I", "--version"])["status"], "MISSING")
            run.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell only")
    def test_launcher_skips_named_manager_and_finds_a_real_python(self):
        shell = shutil.which("powershell.exe")
        self.assertIsNotNone(shell)
        setup = (shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                 ROOT / "setup-windows.ps1", "--dry-run")
        alias = self.base / "PyManager" / "python.exe"
        alias.parent.mkdir()
        alias.write_bytes(b"not executable")
        os.environ["VIDEO_DIRECTOR_PYTHON"] = str(alias)
        self.assertIn("3.12", self.command(*setup, code=2).stderr)
        os.environ.pop("VIDEO_DIRECTOR_PYTHON")
        os.environ["PATH"] = str(alias.parent) + os.pathsep + os.environ["PATH"]
        result = json.loads(self.command(*setup).stdout)
        self.assertEqual(Path(result["environment"]["tools"]["python"]["path"]), Path(sys.executable))
        self.assertFalse(self.config.exists())

    def test_orphaned_verification_kept_when_config_is_recreated(self):
        self.home.mkdir(parents=True)
        old = self.home / "runtime-verification.json"
        old.write_text("history", encoding="utf-8")
        result = sb.configure_isolated_runtime()
        report = Path(result["verification_path"])
        self.assertEqual(old.read_text("utf-8"), "history")
        self.assertNotEqual(report, old)
        self.assertEqual(json.loads(report.read_bytes())["config_sha256"],
                         __import__("hashlib").sha256(self.config.read_bytes()).hexdigest())

    def test_download_opens_without_building_or_running_the_project(self):
        import studio_showcase
        repo = Path(__file__).resolve().parents[1]
        start = (repo/"Start.html").read_text(encoding="utf-8")
        html = (repo/"Demo.html").read_text(encoding="utf-8")
        for token in ('href="./Demo.html"', '--preview-only', '--anchor-second', 'interview-draft', 'Read-Host'):
            self.assertIn(token,start)
        self.assertEqual(html,studio_showcase.render_showcase_html(studio_showcase.build_showcase_payload()))
        for page in (start,html):
            self.assertNotRegex(page,r'(?i)(?:src|href)\s*=\s*["\x27]https?://')
        self.assertIn("UI_APPROVAL_FORBIDDEN",html)

    def test_setup_init_doctor_local_and_budget_agree(self):
        first = sb.configure_isolated_runtime()
        self.assertEqual(Path(first["config_path"]), self.config)
        self.assertFalse(first["verification"]["local_media_render_ready"])
        self.assertFalse(first["environment"]["readiness"]["full_isolated_subtitle_render"])
        doc = json.loads(self.config.read_text("utf-8"))
        doc.update(local_token_budget_enforcement=False, custom_value="不覆盖")
        self.config.write_text(json.dumps(doc), "utf-8")
        before = self.config.read_bytes()
        self.assertFalse(studio_budget.enforcement_enabled())
        self.assertEqual(sq.run_init()["status"], "KEPT_EXISTING")
        self.assertEqual(sb.configure_isolated_runtime()["config_action"], "PRESERVED_EXISTING")
        self.assertEqual(self.config.read_bytes(), before)
        install = self.command(sys.executable, "-B", ROOT / "tools/install_studio.py", "--doctor")
        report = json.loads(install.stdout)["doctor"]["capabilities"]
        self.assertEqual(report["media_runtime"]["config_path"], str(self.config))
        self.assertNotEqual(report["appcontainer_sandbox"]["status"], "READY")
        self.assertFalse(report["media_runtime"]["local_media_render_ready"])
        self.assertNotEqual(report["transcription_asr"]["status"], "READY")
        blocked = self.command(sys.executable, "-B", ROOT / "tools/studio_local.py",
                               "--output-root", self.base, "director", "--help", code=2)
        self.assertIn(str(self.config), json.loads(blocked.stderr)["reason"])
        self.assertIn("installed_runtime", blocked.stderr)

    def test_legacy_config_conflict_explicit_overrides_and_isolation(self):
        self.legacy.parent.mkdir(parents=True)
        self.legacy.write_text('{"local_token_budget_enforcement": false}', "utf-8")
        self.assertEqual(env.resolve_config_path(), self.legacy)
        self.assertFalse(studio_budget.enforcement_enabled())
        self.config.parent.mkdir(parents=True)
        self.config.write_text("{}", "utf-8")
        with self.assertRaisesRegex(env.ConfigError, "AMBIGUOUS_CONFIG"):
            env.resolve_config_path()
        self.assertTrue(sq.run_doctor()["config_corrupt"])
        self.assertEqual(sq.run_init()["exit_code"], 3)
        os.environ["VIDEO_DIRECTOR_ENVIRONMENT_CONFIG"] = str(self.legacy)
        self.assertEqual(env.resolve_config_path(), self.legacy)
        self.assertEqual(env.resolve_config_path(self.config), self.config)
        self.assertEqual(env.resolve_config_path(home_dir=self.home), self.config)
        del os.environ["VIDEO_DIRECTOR_ENVIRONMENT_CONFIG"]
        os.environ["VIDEO_DIRECTOR_HOME"] = str(self.base / "独立私有")
        self.assertEqual(env.resolve_config_path(), self.base / "独立私有/environment.json")

    def test_corrupt_nested_config_never_falls_back_or_writes(self):
        old = self.home / "config/environment.json"
        old.parent.mkdir(parents=True)
        for text in ('{"bad"', '[]', '{"python":"x","python":"y"}'):
            old.write_text(text, "utf-8")
            with self.assertRaises(env.ConfigError):
                sb.configure_isolated_runtime()
            self.assertTrue(sq.run_doctor()["config_corrupt"])
            self.assertFalse(self.config.exists())
            self.assertEqual(old.read_text("utf-8"), text)
        self.assertFalse((self.home / "config/runtime-verification.json").exists())

    def test_repository_paths_and_new_arguments_cannot_replace_configuration(self):
        with self.assertRaisesRegex(ValueError, "ISOLATION_VIOLATION"):
            sq.run_init(work_root=ROOT / "do-not-create")
        self.assertFalse(self.config.exists())
        sb.configure_isolated_runtime()
        before = self.config.read_bytes()
        with self.assertRaisesRegex(env.ConfigError, "CONFIG_CONFLICT"):
            sb.configure_isolated_runtime(runtime_dir=self.base / "new")
        self.assertEqual(self.config.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "ASCII"):
            sb.configure_isolated_runtime(config_path=self.base / "fresh.json", ascii_work=self.base / "中文")

    def test_path_tools_are_not_isolated_runtime_and_plan_is_read_only(self):
        fake = {"available": True, "version_raw": "v22.0", "meets_min_version": True, "status": "OK"}
        with patch.object(sb, "_probe_binary", return_value=fake):
            result = sb.inspect_environment()
        self.assertTrue(result["readiness"]["ffmpeg_pair_discovered"])
        self.assertFalse(result["readiness"]["full_isolated_subtitle_render"])
        self.assertFalse(result["readiness"]["local_media_probing_and_cuts"])
        result["tools"]["ffprobe"] = {"meets_min_version": False}
        plan = sb.build_install_plan(result)
        self.assertIn("ffmpeg", [row["id"] for row in plan["actions"]])
        self.assertNotIn("--accept-", json.dumps(plan))
        with patch.object(subprocess, "run") as process, self.assertRaises(ValueError):
            sb.apply_install_plan(plan, dry_run=False)
        process.assert_not_called()
        self.assertFalse(self.config.exists())

    def test_explicit_missing_runtime_does_not_persist_bad_configuration(self):
        for option in ("runtime_dir", "reviewer_runtime_dir", "whisper_runtime_dir"):
            with self.subTest(option=option), self.assertRaises(ValueError):
                sb.configure_isolated_runtime(**{option: self.base / "absent"})
            self.assertFalse(self.config.exists())

    def test_synthetic_entry_rejects_external_grants_and_nonempty_output_before_launch(self):
        out = self.base / "全新目录"
        out.mkdir()
        command = [sys.executable, "-B", ROOT / "tools/studio_local.py", "--output-root", out]
        for args in (["--media", "personal.mp4", "media-demo"], ["--write-job", "job", "media-demo"],
                     ["media-demo", "extra"], ["media-demo", "--media", "personal.mp4"]):
            with self.subTest(args=args):
                result = self.command(*command, *args, code=2)
                self.assertIn("synthetic input", json.loads(result.stderr)["reason"])
                self.assertEqual(list(out.iterdir()), [])
        marker = out / "personal.txt"
        marker.write_bytes(b"keep")
        result = self.command(*command, "media-demo", code=2)
        self.assertIn("empty output directory", json.loads(result.stderr)["reason"])
        self.assertEqual(marker.read_bytes(), b"keep")

    def test_setup_permission_denial_and_dry_run_are_non_destructive(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError("read only")):
            self.assertEqual(sb.main(["setup"]), 5)
            self.assertEqual(sb.configure_isolated_runtime(dry_run=True)["config_action"], "WOULD_CREATE")
        self.assertFalse(self.config.exists())

    def test_relocated_manifest_uses_current_bytes_and_reports_tampering(self):
        runtime = self.base / "运行时"
        rows = []
        for name, rel in env.RUNTIME_FILES.items():
            current = runtime / rel
            current.parent.mkdir(parents=True, exist_ok=True)
            current.write_bytes(name.encode())
            rows.append({"path": str(self.base / "former-machine" / rel),
                         "sha256": hashlib.sha256(current.read_bytes()).hexdigest()})
        self.assertEqual(env.check_manifest(runtime, rows), [])
        (runtime / env.RUNTIME_FILES["node"]).write_bytes(b"changed")
        self.assertIn("node/node.exe", str(env.check_manifest(runtime, rows)))

    def test_build_manifest_from_local_packages_without_old_install_or_global_changes(self):
        # This fixture exercises only file staging and hashing. It never runs an executable.
        source, out = self.base / "本机工具", self.base / "新镜像"
        source.mkdir()
        binaries = {}
        for key in ("ffmpeg", "ffprobe", "node"):
            tool = source / (key + ".exe")
            tool.write_bytes(key.encode())
            binaries[key] = str(tool)
        packages = source / "node_modules"
        for name in ("@orkas/video-studio", "@orkas/video-studio-core", "@orkas/video-studio-tools", "citty", "consola"):
            package = packages / name
            (package / "dist").mkdir(parents=True)
            (package / "package.json").write_text(json.dumps({"name": name}), "utf-8")
            (package / "LICENSE").write_text("fixture notice", "utf-8")
            (package / "dist/index.js").write_text("// staging fixture", "utf-8")
        (source / "private.txt").write_text("excluded", "utf-8")
        cli = packages / "@orkas/video-studio/dist/index.js"
        vendor = self.base / "reviewer-runtime/vendor"
        vendor.mkdir(parents=True)
        (vendor / "fixture").write_text("placeholder", "utf-8")
        with patch.object(sb, "probe_runtime_tool", return_value={"ok": True}), \
             patch.object(sb, "_vendor_probe", return_value={"ok": True}), \
             patch.object(sb.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            result = sq.run_configure_runtime(out, **binaries, orkas_cli=str(cli), reviewer_vendor=str(vendor))
        self.assertEqual(result["status"], "RUNTIME_STAGED")
        manifest = out / "installed-tools.json"
        raw = manifest.read_bytes()
        doc = json.loads(raw)
        self.assertFalse(doc["publisher_signature_verified"])
        self.assertEqual(doc["provenance"], "LOCAL_INVENTORY_ONLY")
        self.assertEqual(len(doc["files"]), 18)
        self.assertEqual((out / "orkas-cli-v2/node_modules/citty/LICENSE").read_text("utf-8"), "fixture notice")
        self.assertEqual(env.check_manifest(out, doc["files"]), [])
        self.assertFalse((out / "private.txt").exists())
        self.assertFalse(self.config.exists())
        with self.assertRaises(ValueError):
            sq.run_configure_runtime(out, **binaries, orkas_cli=str(cli), reviewer_vendor=str(vendor))
        self.assertEqual(raw, manifest.read_bytes())

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell only")
    def test_windows_default_entry_no_git_no_launcher_no_install_and_error_codes(self):
        shell = shutil.which("powershell.exe")
        self.assertTrue(shell)
        common = (shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File")
        setup = (*common, ROOT / "setup-windows.ps1")
        start = (*common, ROOT / "start-studio.ps1")
        dry = json.loads(self.command(*setup, "--dry-run").stdout)
        self.assertFalse(dry["environment"]["tools"]["git"]["available"])
        self.assertFalse(self.config.exists())
        self.command(*setup, "--apply-deps", code=2)
        self.assertFalse(self.config.exists())
        first = json.loads(self.command(*setup).stdout)
        self.assertEqual(Path(first["config_path"]), self.config)
        self.assertEqual(json.loads(self.command(*setup).stdout)["config_action"], "PRESERVED_EXISTING")
        checked = json.loads(self.command(*start, "doctor").stdout)
        self.assertEqual(checked["capabilities"]["media_runtime"]["config_path"], str(self.config))
        self.command(*start, "local", "--output-root", self.base, "director", "--help", code=2)
        self.config.write_text("{", "utf-8")
        self.command(*setup, code=3)
        self.command(*start, "doctor", code=3)
        self.assertEqual(self.config.read_bytes(), b"{")
        os.environ["VIDEO_DIRECTOR_PYTHON"] = str(self.base / "missing-python.exe")
        self.assertIn("3.12", self.command(*setup, "--dry-run", code=2).stderr)

    @unittest.skipUnless(os.name == "nt", "Windows DLL definitions only; no ACL API invoked")
    def test_cleanup_failure_and_foreign_grants_fail_closed(self):
        spec = importlib.util.spec_from_file_location("isolated_launcher_test",
                                                       ROOT / "tools/local-media-sandbox/launcher.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.MANIFEST = self.base / "acl-state.json"
        module.MANIFEST.write_text('{"status":"APPLIED","sid":"demo","profile_created":true}', "utf-8")
        with self.assertRaises(RuntimeError):
            module.check_fresh_run()
        report = {"status": "PASS", "sid": "unrelated"}
        with patch.object(module, "revoke") as revoke:
            module.finish_temporary_run(report)
            revoke.assert_not_called()
        self.assertEqual(report["status"], "FAIL")
        report = {"status": "PASS", "sid": "demo"}
        with patch.object(module, "revoke", side_effect=RuntimeError("independent ACL edit")):
            module.finish_temporary_run(report)
        self.assertEqual((report["status"], report["acl_cleanup"]), ("FAIL", "FAILED"))
        report = {"status": "FAIL", "sid": "demo"}
        with patch.object(module, "revoke", return_value={"status": "REVOKED"}):
            module.finish_temporary_run(report)
        self.assertEqual((report["status"], report["acl_cleanup"]), ("FAIL", "REVOKED"))


if __name__ == "__main__":
    unittest.main()
