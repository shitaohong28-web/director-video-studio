"""Review installation and separation from full production. No network or global site packages."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import studio_review_runtime as r


class ReviewInstall(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review 桌面 "))).resolve()
        self.cache = self.root / "offline"
        self.cache.mkdir()
        self.target = self.root / r.VERSION
        self.paths = {"one/file.dat":b"abc", "two/mod.txt":b"xyz", "two/empty":b""}
        self.lock = self.fixture(self.paths)
        self.enterContext(patch.object(r, "_exclusive", side_effect=lambda *_: contextlib.nullcontext()))

    def fixture(self, files):
        archive = self.cache / "fake.whl"
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in files.items():
                z.writestr(name, data)
        if "a\\b" in files:
            # Windows ZipFile normalizes separators when creating a fixture.
            archive.write_bytes(archive.read_bytes().replace(b"a/b", b"a\\b"))
        row = {"name":archive.name, "sha256":r._sha(archive), "size":archive.stat().st_size}
        hashes = {k:hashlib.sha256(v).hexdigest() for k,v in files.items()}
        return dict(files=len(files), installed_bytes=sum(map(len, files.values())),
                    tree_sha256=r._digest(hashes), packages=[row])

    def simulate(self, *, fail=False, **options):
        with patch.object(r,"packages",return_value=self.lock), \
                patch.object(r,"_probe",side_effect=ValueError("probe") if fail else None,
                             return_value={"numpy":"test"}), \
                patch.object(r,"_range",side_effect=AssertionError("Unexpected network")):
            return r._setup(self.root, **options)

    def test_production_lock_is_closed_to_the_four_public_windows_packages(self):
        lock = r.packages()
        self.assertEqual(len(lock["packages"]), 4)
        self.assertEqual(lock["files"],1172)
        self.assertEqual(lock["installed_bytes"],176003806)
        self.assertEqual(sum(k["size"] for k in lock["packages"]),61651209)
        for k in lock["packages"]:
            self.assertTrue(k["url"].startswith("https://files.pythonhosted.org/packages/"))
            self.assertTrue(k["url"].endswith("/"+k["name"]))
            self.assertTrue(k["name"].endswith("win_amd64.whl"))
            self.assertRegex(k["sha256"], r"^[0-9a-f]{64}$")

    def test_plan_is_read_only_even_without_a_cache(self):
        result = r._setup(self.root)
        self.assertEqual(result["status"],"REVIEW_PLAN")
        self.assertEqual(set(self.root.iterdir()),{self.cache})

    def test_check_requires_existing_install(self):
        with self.assertRaisesRegex(ValueError,"REVIEW_SETUP_REQUIRED"):
            self.simulate(check=True)
        self.assertFalse(self.target.exists())

    def test_offline_and_idempotent_reuse_dont_approve_a_review(self):
        res = self.simulate(cache=self.cache)
        self.assertEqual(res["source"],"OFFLINE")
        self.assertTrue(res["preview_only"])
        self.assertIs(res["human_approval"],False)
        self.assertIs(res["independent_review_completed"],False)
        self.assertEqual(self.simulate(download=True)["source"],"EXISTING")
        self.assertEqual(self.simulate(check=True)["status"],"REVIEW_TOOLS_READY")

    def test_import_probe_must_pass_before_any_install_is_activated(self):
        with self.assertRaisesRegex(ValueError,"probe"):
            self.simulate(cache=self.cache,fail=True)
        self.assertEqual(set(self.root.iterdir()),{self.cache})

    def test_no_space_before_download(self):
        from types import SimpleNamespace
        with patch.object(r.shutil,"disk_usage",return_value=SimpleNamespace(free=0)), \
                self.assertRaisesRegex(ValueError,"NO_SPACE"):
            self.simulate(download=True)
        self.assertFalse(self.target.exists())

    def test_corrupt_or_missing_offline_wheel_never_falls_back_to_internet(self):
        p = self.cache / "fake.whl"
        p.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError,"CHECKSUM"):
            self.simulate(cache=self.cache)
        self.assertEqual(p.read_bytes(),b"bad")
        p.unlink()
        with self.assertRaisesRegex(ValueError,"OFFLINE_INCOMPLETE"):
            self.simulate(cache=self.cache)

    def test_corrupt_install_is_preserved_and_never_imported(self):
        self.simulate(cache=self.cache)
        path = self.target / "vendor/one/file.dat"
        path.write_bytes(b"zzz")
        with self.assertRaisesRegex(ValueError,"FILES_CHANGED"):
            self.simulate(download=True)
        self.assertEqual(path.read_bytes(), b"zzz")

    def test_extra_dll_and_empty_directories_fail_verification(self):
        self.simulate(cache=self.cache)
        vendor = self.target / "vendor"
        (vendor/"extra").mkdir()
        with self.assertRaisesRegex(ValueError,"FILES_CHANGED"):
            self.simulate(check=True)
        (vendor/"extra").rmdir()
        (vendor/"unexpected.dll").write_bytes(b"")
        with self.assertRaisesRegex(ValueError,"FILES_CHANGED"):
            self.simulate(check=True)

    def test_wrong_wheel_layout_does_not_extract(self):
        for name in ("../bad", "C:" + "/bad", "a\\b", "a.pth", "bad/file:device", "one./bad", "bad.pyc"):
            with self.subTest(name=name),self.assertRaisesRegex(ValueError,"WHEEL_INVALID"):
                self.lock = self.fixture({name:b""})
                self.simulate(cache=self.cache)
        self.assertEqual(set(self.root.iterdir()),{self.cache})

    def test_interruption_preserves_only_complete_chunks_then_resumes(self):
        row = self.lock["packages"][0]
        content = (self.cache / row["name"]).read_bytes()
        partial = self.root / "fake.whl.part"
        with patch.object(r,"LIMIT",17),patch.object(r,"_range",side_effect=[content[:17],ValueError("interrupted")]), \
                self.assertRaisesRegex(ValueError,"interrupted"):
            r._fetch(self.root, row, online=True)
        self.assertEqual(partial.read_bytes(),content[:17])
        with patch.object(r,"_range",return_value=content[17:]) as fetch:
            result = r._fetch(self.root, row, online=True)
            fetch.assert_called_once_with(row,17,len(content))
        self.assertEqual(result.read_bytes(), content)
        self.assertFalse(partial.exists())

    def test_bad_partial_cannot_be_promoted_and_a_fresh_retry_works(self):
        row = self.lock["packages"][0]
        content = (self.cache / row["name"]).read_bytes()
        partial = self.root / "fake.whl.part"
        partial.write_bytes(bytes(len(content)))
        with self.assertRaisesRegex(ValueError,"CHECKSUM"):
            r._fetch(self.root,row,online=True)
        self.assertFalse((self.root / "fake.whl").exists())
        self.assertEqual(len(list(self.root.glob("*.invalid-*"))),1)
        with patch.object(r,"_range",return_value=content):
            self.assertEqual(r._fetch(self.root,row,online=True).read_bytes(),content)

    def test_bad_managed_wheel_and_oversize_partial_are_preserved_before_clean_retry(self):
        row = self.lock["packages"][0]
        content = (self.cache / row["name"]).read_bytes()
        target = self.root / "fake.whl"
        target.write_bytes(b"damaged")
        (self.root / "fake.whl.part").write_bytes(content+b"x")
        with patch.object(r,"_range",return_value=content) as fetch:
            self.assertEqual(r._fetch(self.root,row,online=True),target)
            fetch.assert_called_once_with(row,0,len(content))
        self.assertEqual(target.read_bytes(), content)
        self.assertCountEqual([p.read_bytes() for p in self.root.glob("*.invalid-*")],
                              [b"damaged",content+b"x"])

    def test_duplicate_config_keys_block_before_native_code_or_network(self):
        cfg = self.root / "preview.json"
        cfg.write_text('{"installed_runtime":1,"installed_runtime":2}')
        with patch.object(r,"location") as location, self.assertRaisesRegex(ValueError,"PREVIEW_REQUIRED"):
            r._preflight(cfg)
        location.assert_not_called()

    def test_missing_probe_or_damaged_manifest_cannot_report_ready(self):
        cfg = self.root / "preview.json"
        cfg.write_text(json.dumps({"installed_runtime":str(self.root)}))
        with patch.object(r,"location",return_value=self.target), \
                self.assertRaisesRegex(ValueError,"PREVIEW_REQUIRED"):
            r._preflight(cfg)
        with patch.object(r,"location",return_value=self.target), patch.object(r,"check_pair"), \
                self.assertRaisesRegex(ValueError,"PREVIEW_REQUIRED"):
            r._preflight(cfg)

    def test_coordinator_only_resumes_read_only_text_review_from_the_original_thread(self):
        config = self.root / "preview.json"
        task = self.root / "preview-reviews/pilot-testcase"
        folder = task / "reviewer-jobs/pilot"
        package = folder / "round-00/local-evidence/package.json"
        package.parent.mkdir(parents=True)
        identity = dict(media_sha256="b"*64,plan_sha256="a"*64)
        handoff = dict(identity, scope="PILOT_ONLY",kind="UNAPPROVED_MATERIAL_PREVIEW",
                       folder=str(folder),media="sample")
        (task/"handoff.json").write_text(json.dumps(handoff))
        package.write_text(json.dumps(dict(identity=identity,codex_text_only=True)))
        state = dict(pilot=True, allow_revisions=False, director_runtime=dict(agent_id="/root",thread_id="run"),
                     rounds=[dict(round=0,media="sample",media_sha256="b"*64,package=str(package))],
                     coordination={"test":True})
        flow = folder / "workflow.json"
        flow.write_text(json.dumps(state))
        with patch.dict(os.environ,{"CODEX_THREAD_ID":"different"}), self.assertRaisesRegex(ValueError,"SCOPE"):
            r._pilot(config,folder)
        with patch.dict(os.environ,{"CODEX_THREAD_ID":"run"}):
            self.assertEqual(r._pilot(config,folder)[1],{"test":True})
            for change in ({"pilot":False}, {"director_job":"other"}, {"allow_revisions":True}):
                flow.write_text(json.dumps({**state,**change}))
                with self.assertRaisesRegex(ValueError,"SCOPE"):
                    r._pilot(config,folder)
            flow.write_text(json.dumps(state))
            package.write_text(json.dumps(dict(identity=identity,codex_text_only=False)))
            with self.assertRaisesRegex(ValueError,"PACKAGE_CHANGED"):
                r._pilot(config,folder)

    def test_no_dispatch_to_a_different_or_expired_task(self):
        from types import SimpleNamespace
        from workflow_orchestrator import task_action
        a = SimpleNamespace(config=None,workflow=None,step="claim",task_id="stale",executor="worker")
        with patch.object(r,"_pilot",return_value=(self.root,{"pending":"current"})), \
                patch("workflow_orchestrator.task_action") as action, self.assertRaisesRegex(ValueError,"PENDING_TASK"):
            r._coordinate(a)
        action.assert_not_called()

    def test_unverified_host_cannot_send_a_request(self):
        row = dict(self.lock["packages"][0],url="https://example.invalid/fake.whl")
        with patch.object(r.subprocess,"run") as run,self.assertRaisesRegex(ValueError,"SOURCE_INVALID"):
            r._range(row,0,12)
        run.assert_not_called()

    def test_media_review_requires_a_native_thread_before_creating_a_job(self):
        with patch.dict(os.environ, {"CODEX_THREAD_ID":""}), \
                self.assertRaisesRegex(ValueError, "REVIEW_NATIVE_SESSION_REQUIRED"):
            r._start(self.root/"preview.json",None,None)
        self.assertEqual(set(self.root.iterdir()),{self.cache})

    def test_wrong_runtime_cannot_replace_full_production(self):
        with self.assertRaisesRegex(ValueError,"REVIEW_SITE_INVALID"):
            r.location(self.root/"environment.json", {},worker=True)

    def test_launcher_and_ui_are_wired_to_the_same_separate_command(self):
        launcher=(TOOLS.parent/"start-studio.ps1").read_text("utf-8-sig")
        ui=(TOOLS/"studio_window.ps1").read_text("utf-8-sig")
        self.assertIn("'review-setup','review-start','review-task'",launcher)
        for flag in ("--cache","--download","--check"):
            self.assertIn("'portable','review-setup','"+flag+"'",ui)
        self.assertIn("Request-StudioInstallDecision $note",ui)
        self.assertIn("REVIEW_TOOLS_READY",ui)


if __name__=="__main__":
    unittest.main()
