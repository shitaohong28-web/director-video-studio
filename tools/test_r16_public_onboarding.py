"""R16 公开版安装体验与首次使用回归测试：覆盖无 Git、无配置、重复初始化、损坏配置、中文空格路径、异 cwd、访谈导入与缺依赖退出码。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import studio_quickstart as sq


class TestR16PublicOnboarding(unittest.TestCase):
    def _clean_env(self, home_dir: Path) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMSPEC"}}
        env.update(
            PYTHONUTF8="1",
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONNOUSERSITE="1",
            HOME=str(home_dir),
            USERPROFILE=str(home_dir),
            VIDEO_DIRECTOR_HOME=str(home_dir / ".video-director"),
        )
        return env

    def test_doctor_init_idempotent_and_corrupt_config_preserved(self):
        """测试无配置 doctor、重复 init 幂等不覆盖、以及损坏 JSON 报错并保留原文件。"""
        with tempfile.TemporaryDirectory(prefix="测试 路径 ") as td:
            base = Path(td).resolve()
            env = self._clean_env(base)
            # 1) 从异 cwd 执行 doctor（无配置时基础与离线示例应 READY，媒体运行时为 NOT_CONFIGURED）
            p1 = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools/studio_quickstart.py"), "doctor"],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            doc = json.loads(p1.stdout)
            self.assertEqual(doc["overall_status"], "READY_OFFLINE_DEMO")
            self.assertEqual(doc["capabilities"]["core_metadata"]["status"], "READY")
            self.assertEqual(doc["capabilities"]["offline_demo"]["status"], "READY")
            self.assertEqual(doc["capabilities"]["media_runtime"]["status"], "NOT_CONFIGURED")
            self.assertEqual(doc["capabilities"]["native_reviewer"]["status"], "EXTERNAL_SESSION_REQUIRED")

            # 2) 首次 init 与重复 init（幂等且不覆盖用户自定义键）
            p2 = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools/studio_quickstart.py"), "init", "--home", str(base / "私有 配置")],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            r2 = json.loads(p2.stdout)
            self.assertEqual(r2["status"], "INITIALIZED")
            env_file = Path(r2["environment_file"])
            self.assertTrue(env_file.is_file())
            custom = json.loads(env_file.read_text("utf-8"))
            custom["user_custom_note"] = "keep-me"
            env_file.write_text(json.dumps(custom, ensure_ascii=False, indent=2), encoding="utf-8")

            p3 = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools/studio_quickstart.py"), "init", "--home", str(base / "私有 配置")],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p3.returncode, 0)
            self.assertEqual(json.loads(p3.stdout)["status"], "KEPT_EXISTING")
            self.assertEqual(json.loads(env_file.read_text("utf-8"))["user_custom_note"], "keep-me")

            # 3) 损坏配置 JSON：init 与 doctor 均必须返回 EXIT_CONFIG_ERROR(3) 且保留原文件内容不被覆写
            broken_text = "{ broken json"
            env_file.write_text(broken_text, encoding="utf-8")
            p4 = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools/studio_quickstart.py"), "init", "--home", str(base / "私有 配置")],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p4.returncode, sq.EXIT_CONFIG_ERROR)
            self.assertEqual(env_file.read_text("utf-8"), broken_text)

            p5 = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools/studio_quickstart.py"), "doctor", "--config", str(env_file)],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p5.returncode, sq.EXIT_CONFIG_ERROR)
            self.assertEqual(json.loads(p5.stdout)["capabilities"]["media_runtime"]["status"], "BROKEN")

    def test_offline_demo_in_chinese_space_path_produces_viewable_outputs(self):
        """测试在含中文与空格的异 cwd 下运行离线 demo，生成双方案对比、计划、自动审片与单文件离线工作台 HTML。"""
        with tempfile.TemporaryDirectory(prefix="示例 输出 目录 ") as td:
            base = Path(td).resolve()
            demo_out = base / "首次 体验 结果"
            env = self._clean_env(base)
            p = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools/studio_quickstart.py"), "demo", "--out", str(demo_out)],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8", timeout=90,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            res = json.loads(p.stdout)
            self.assertEqual(res["status"], "DEMO_READY")
            self.assertFalse(res["media_rendered"])
            self.assertFalse(res["final_master_generated"])
            for key, fpath in res["outputs"].items():
                self.assertTrue(Path(fpath).is_file(), f"Missing output {key}: {fpath}")
            html = Path(res["outputs"]["workbench_html"]).read_text("utf-8")
            self.assertIn("__STUDIO_STATIC_SNAPSHOT__", html)
            self.assertIn("OPT_A_CHRONO", html)
            self.assertIn("OPT_B_TENSION", html)

    def test_import_user_srt_and_missing_runtime_honest_exit_code(self):
        """测试导入用户本地 .srt 访谈字幕，以及缺少工具时 configure-runtime 与 studio_local 返回可信错误码。"""
        with tempfile.TemporaryDirectory(prefix="访谈 导入 ") as td:
            base = Path(td).resolve()
            env = self._clean_env(base)
            srt = base / "我的 访谈.srt"
            srt.write_text(
                "1\n00:00:00,000 --> 00:00:04,500\n主持人：你为什么启动这个项目？\n\n"
                "2\n00:00:04,600 --> 00:00:11,000\n嘉宾：因为我们希望每个剪口都能回查原文和理由。\n",
                encoding="utf-8",
            )
            imp_out = base / "导入 结果"
            p = subprocess.run(
                [
                    sys.executable, "-B", str(ROOT / "tools/studio_quickstart.py"),
                    "import-interview", "--transcript", str(srt), "--out", str(imp_out),
                    "--subject", "测试受访者", "--topic", "本地访谈导入验证",
                ],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8", timeout=90,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            res = json.loads(p.stdout)
            self.assertEqual(res["status"], "IMPORTED_READY_FOR_PLANNING")
            self.assertEqual(res["segment_count"], 2)
            self.assertTrue(Path(res["narrative_analysis_json"]).is_file())
            self.assertTrue(srt.is_file())

            # 缺少工具路径时 configure-runtime 应诚实返回 EXIT_NOT_READY(2) 且不写假清单
            rt_out = base / "missing-rt"
            p_rt = subprocess.run(
                [
                    sys.executable, "-B", str(ROOT / "tools/studio_quickstart.py"),
                    "configure-runtime", "--out", str(rt_out),
                    "--ffmpeg", str(base / "no-ffmpeg.exe"),
                    "--ffprobe", str(base / "no-ffprobe.exe"),
                ],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p_rt.returncode, sq.EXIT_NOT_READY)
            self.assertFalse((rt_out / "installed-tools.json").exists())

            # studio_local 遇到缺配置文件时应返回退出码 2 与清晰修复提示
            p_sl = subprocess.run(
                [sys.executable, "-B", str(ROOT / "tools/studio_local.py"), "--config", str(base / "absent.json"), "--output-root", str(base), "director", "--help"],
                cwd=str(base), env=env, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(p_sl.returncode, 2)
            self.assertIn("studio_quickstart.py init", p_sl.stderr)


if __name__ == "__main__":
    unittest.main()
