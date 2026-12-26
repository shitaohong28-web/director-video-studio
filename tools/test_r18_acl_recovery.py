"""Windows launcher persistence and recovery using temporary JSON and fake DACL APIs only."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt", "Windows-only module, no real ACL changes")
class LaunchRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(__file__).parent / "local-media-sandbox/launcher.py"
        spec = importlib.util.spec_from_file_location("recovery_fixture", path)
        self.module = m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        self.root = Path(tmp.name)
        m.MANIFEST = self.root / "state.json"
        self.sid = "S-1-15-2-1-2-3-4-5-6-7"  # synthetic profile
        self.before = "D:AI(A;ID;FA;;;SY)"
        self.added = "(A;;0x1200a9;;;" + self.sid + ")"
        self.current = "D:AI" + self.added + "(A;ID;FA;;;SY)"
        self.state = dict(status="APPLIED", profile_created=True, profile=m.PROFILE, sid=self.sid,
                          entries=[dict(path=str(self.root), applied=False, access_mask="0x1200a9",
                                        before_sddl=self.before)], last_grant_error="interrupted manifest replacement")
        self.restore = self.enterContext(patch.object(m, "restore_dacl", side_effect=self.restore_acl))
        self.enterContext(patch.object(m, "read_dacl", side_effect=lambda p: self.current))
        self.remove = self.enterContext(patch.object(m.U, "DeleteAppContainerProfile", return_value=0))

    def restore_acl(self, path, value):
        self.assertEqual(path, self.root)
        self.current = value

    def test_transient_windows_lock_retries_atomic_replace(self):
        module = self.module
        orig = os.replace
        busy = PermissionError("busy")
        busy.winerror = 5
        calls = []
        def sharing(source, target):
            calls.append(str(target))
            if len(calls) <= 2:
                raise busy
            return orig(source, target)
        with patch.object(module.os, "replace", side_effect=sharing), patch.object(module.time, "sleep"):
            module.write_json(module.MANIFEST, self.state)
        self.assertEqual(len(calls), 3)
        self.assertEqual(json.loads(module.MANIFEST.read_bytes()), self.state)

    def test_persistent_write_denial_is_bounded_and_preserves_previous_file(self):
        m = self.module
        m.write_json(m.MANIFEST, self.state)
        previous = m.MANIFEST.read_bytes()
        exc = PermissionError("busy")
        exc.winerror = 32
        with patch.object(m.os, "replace", side_effect=exc) as replace, patch.object(m.time, "sleep"):
            with self.assertRaises(PermissionError):
                m.write_json(m.MANIFEST, dict(self.state, status="REVOKED"))
        self.assertGreater(replace.call_count, 1)
        self.assertLessEqual(replace.call_count, 8)
        self.assertEqual(m.MANIFEST.read_bytes(), previous)

    def test_recover_exact_unjournaled_grant_and_verify_before_releasing_profile(self):
        m = self.module
        m.write_json(m.MANIFEST, self.state)
        result = m.revoke()
        self.assertEqual(result["status"], "REVOKED")
        self.assertEqual(self.current, self.before)
        self.restore.assert_called_once_with(self.root, self.before)
        self.remove.assert_called_once_with(m.PROFILE)
        self.assertEqual(m.revoke(), result)
        self.assertEqual(self.restore.call_count, 1)


    def test_later_grant_failure_must_not_reseal_external_changes(self):
        m = self.module
        other = self.root / "other"
        other.touch()
        saved = self.current
        external = saved + "(A;;FA;;;BA)"
        first = dict(self.state["entries"][0], applied=True, after_sddl=saved)
        second = dict(self.state["entries"][0], path=str(other))
        failed = dict(self.state, status="APPLYING", entries=[first, second])
        def fail(*_):
            m.write_json(m.MANIFEST, failed)
            self.current = external
            raise PermissionError("second grant failed")
        m.ROOT = self.root
        m.SOURCE_GUARD = other
        m.REPORT = self.root / "report.json"
        m.PYTHON = Path(m.sys.executable).resolve()
        self.enterContext(patch.object(m.sys, "argv", ["launcher", "probe", "--auto-revoke"]))
        self.enterContext(patch.object(m, "parent_elevation", return_value=False))
        self.enterContext(patch.object(m, "profile_sid", return_value=(None, True)))
        self.enterContext(patch.object(m, "sid_text", return_value=self.sid))
        self.enterContext(patch.object(m.A, "FreeSid"))
        self.enterContext(patch.object(m, "prepare", side_effect=fail))
        self.enterContext(patch.object(m, "read_dacl", side_effect=lambda p: self.current if p == self.root else self.before))
        self.enterContext(patch("builtins.print"))
        with self.assertRaises(SystemExit):
            m.main()
        self.assertEqual(json.loads(m.REPORT.read_bytes())["acl_cleanup"], "FAILED")
        self.assertEqual(json.loads(m.MANIFEST.read_bytes())["entries"][0]["after_sddl"], saved)
        self.assertEqual(self.current, external)
        self.restore.assert_not_called()
        self.remove.assert_not_called()

    def test_unsealed_applied_entry_needs_exact_direct_ace(self):
        m = self.module
        self.state["entries"][0]["applied"] = True
        m.write_json(m.MANIFEST, self.state)
        self.assertEqual(m.revoke()["status"], "REVOKED")
        self.restore.assert_called_once_with(self.root, self.before)

    def test_interrupted_file_read_right_serialized_as_fr(self):
        m = self.module
        self.current = self.current.replace("0x1200a9", "FR")
        self.state["entries"][0]["access_mask"] = "0x120089"
        m.write_json(m.MANIFEST, self.state)
        self.assertEqual(m.revoke()["status"], "REVOKED")
        self.restore.assert_called_once_with(self.root, self.before)

    def test_unrelated_acl_changes_are_never_overwritten(self):
        m = self.module
        for name, change, current in [
                ("other_sid", {}, self.current.replace(self.sid, "S-1-15-2-123")),
                ("new_rights", {}, self.current.replace("0x1200a9", "0x1301bf")),
                ("inheritance", {}, self.current.replace("(A;;", "(A;OICI;")),
                ("other_rule", {}, self.current + "(A;;FA;;;BA)"),
                ("not_created", {"profile_created":False}, self.current),
                ("other_profile", {"profile":"other"}, self.current),
                ("no_interruption", {"last_grant_error":None}, self.current)]:
            with self.subTest(name=name):
                m.write_json(m.MANIFEST, dict(self.state, **change))
                self.current = current
                with self.assertRaises(RuntimeError):
                    m.revoke()
                self.restore.assert_not_called()
                self.remove.assert_not_called()
