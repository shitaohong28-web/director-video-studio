"""R16+ Windows 一键安装、许可边界、隔离运行时配置校验与干净环境测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_bootstrap as sb


class R16WindowsInstallerTests(unittest.TestCase):
    def test_inspect_and_plan_preserve_license_and_privacy_boundaries(self):
        env_rep = sb.inspect_environment(python_exe=sys.executable)
        self.assertFalse(env_rep["bundled_third_party_binaries"])
        self.assertEqual(env_rep["privacy_boundary"]["default_media_policy"], "LOCAL_MEDIA_ONLY")
        self.assertFalse(env_rep["privacy_boundary"]["account_credentials_stored"])
        self.assertFalse(env_rep["privacy_boundary"]["system_path_mutated"])
        self.assertTrue(env_rep["readiness"]["offline_demo_and_planning"])

        plan = sb.build_install_plan(env_rep, include_optional=True)
        manual_ids = {row["id"] for row in plan["manual_only"]}
        self.assertIn("whisper_models", manual_ids)
        # 默认 dry_run=True 绝不修改系统
        exec_res = sb.apply_install_plan(plan, dry_run=True)
        self.assertTrue(exec_res["dry_run"])
        for row in exec_res["results"]:
            self.assertIn(row["status"], {"DRY_RUN_PLANNED", "MANUAL_REQUIRED", "SKIPPED_NO_VENV"})

    def test_configure_isolated_runtime_boundaries_and_idempotency(self):
        # 拒绝在仓库目录内初始化 home 或 work_root
        with self.assertRaises(ValueError):
            sb.configure_isolated_runtime(home_dir=ROOT / "bad-home", work_root=ROOT / "bad-work", python_exe=sys.executable)

        with tempfile.TemporaryDirectory(prefix="测试 安装 空间 ") as tmp:
            base = Path(tmp)
            home = base / "home 隔离"
            work = base / "work 隔离"
            res1 = sb.configure_isolated_runtime(home_dir=home, work_root=work, python_exe=sys.executable)
            self.assertEqual(res1["config_action"], "CREATED")
            self.assertTrue(res1["verification"]["ok"])
            self.assertTrue(res1["verification"]["offline_mode_ready"])
            self.assertEqual(res1["verification"]["privacy_policy"], "LOCAL_MEDIA_ONLY")

            cfg_path = Path(res1["config_path"])
            cfg_doc = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertFalse(cfg_doc["bundled_third_party_binaries"])
            self.assertFalse(cfg_doc["account_credentials_stored"])
            self.assertEqual(cfg_doc["media_privacy_policy"], "LOCAL_MEDIA_ONLY")

            # 二次运行保持幂等，不静默覆盖用户配置
            cfg_doc["custom_user_marker"] = "keep-me"
            cfg_path.write_text(json.dumps(cfg_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            res2 = sb.configure_isolated_runtime(home_dir=home, work_root=work, python_exe=sys.executable)
            self.assertEqual(res2["config_action"], "PRESERVED_EXISTING")
            after_doc = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(after_doc.get("custom_user_marker"), "keep-me")

            # 损坏 JSON 返回非零退出码并保留原文件不覆盖
            bad_home = base / "corrupt-home"
            (bad_home / "config").mkdir(parents=True, exist_ok=True)
            bad_cfg = bad_home / "config/environment.json"
            bad_cfg.write_text("{corrupt-json", encoding="utf-8")
            rc = sb.main(["setup", "--home", str(bad_home), "--work-root", str(work), "--python", sys.executable])
            self.assertEqual(rc, 3)
            self.assertEqual(bad_cfg.read_text(encoding="utf-8"), "{corrupt-json")

    def test_verify_rejects_credential_storage_and_in_repo_work_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "environment.json"
            bad.write_text(json.dumps({
                "code_root": str(ROOT),
                "python": sys.executable,
                "director_jobs": str(ROOT / "bad-jobs"),
                "reviewer_jobs": str(Path(tmp) / "rev"),
                "ascii_media_work": str(Path(tmp) / "ascii"),
                "account_credentials_stored": True,
            }), encoding="utf-8")
            ver = sb.verify_isolated_config(bad)
            self.assertFalse(ver["ok"])
            codes = {item["code"] for item in ver["issues"]}
            self.assertIn("WORK_INSIDE_CODE_ROOT", codes)
            self.assertIn("CREDENTIAL_POLICY_VIOLATION", codes)

    def test_windows_setup_ps1_clean_dry_run_and_launch_demo_showcase(self):
        ps_exe = shutil.which("powershell")
        script = ROOT / "setup-windows.ps1"
        if os.name != "nt" or not ps_exe or not script.is_file():
            self.skipTest("仅在 Windows PowerShell 环境验证 setup-windows.ps1")

        env = os.environ.copy()
        env["VIDEO_DIRECTOR_PYTHON"] = sys.executable

        # 1. --dry-run 只输出安装计划，零磁盘写入
        dry = subprocess.run(
            [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "--dry-run"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )
        self.assertEqual(dry.returncode, 0, msg=dry.stderr or dry.stdout)
        dry_doc = json.loads(dry.stdout)
        self.assertIn("install_plan", dry_doc)
        self.assertFalse(dry_doc["environment"]["bundled_third_party_binaries"])

        # 2. 在含中文与空格的干净隔离目录执行完整初始化 + Demo + 公开交互演示台
        with tempfile.TemporaryDirectory(prefix="干净 安装 目录 ") as tmp:
            base = Path(tmp)
            home = base / "home 配置"
            work = base / "work 空间"
            proc = subprocess.run(
                [
                    ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                    "--home", str(home),
                    "--work-root", str(work),
                    "--review-model", "gpt-6.3-astra",
                    "--launch-demo",
                    "--launch-showcase",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
            self.assertTrue((home / "config/environment.json").is_file())
            self.assertTrue((home / "config/runtime-verification.json").is_file())
            self.assertTrue((work / "quickstart-demo/review_workbench.html").is_file())
            self.assertTrue((work / "interactive-showcase/interactive_showcase.html").is_file())


if __name__ == "__main__":
    unittest.main()
