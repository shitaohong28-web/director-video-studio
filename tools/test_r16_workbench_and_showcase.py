"""R16+ 升级版 HTML 工作台（多 Agent 流转/返工对照/审片模式/人工审批边界）与公开交互演示台测试。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_quickstart as sq
import studio_showcase as ss
import studio_workbench_export as swe


class R16WorkbenchAndShowcaseTests(unittest.TestCase):
    def test_upgraded_workbench_snapshot_and_static_html_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            demo_out = Path(tmp) / "demo-out"
            res = sq.run_demo(demo_out)
            job_dir = Path(res["job_dir"])

            snap = swe.build_job_snapshot(job_dir, allow_patch=False, static_bundle=True)
            self.assertIn("agent_handoff_board", snap)
            self.assertIn("review_capabilities", snap)

            board = snap["agent_handoff_board"]
            roles = [r["role"] for r in board["roles"]]
            self.assertEqual(roles, ["Director", "Editor", "Reviewer", "Human Gate"])
            human_role = next(r for r in board["roles"] if r["role"] == "Human Gate")
            self.assertFalse(human_role["ui_approval_allowed"])
            self.assertFalse(snap["mutation_guard"]["human_approval_via_ui_allowed"])
            self.assertGreaterEqual(board["subtitle_count"], 1)
            self.assertGreaterEqual(board["keep_count"], 1)
            self.assertIn("rework_comparison", board)

            html_path = Path(res["outputs"]["workbench_html"])
            html = html_path.read_text(encoding="utf-8")
            for marker in (
                'id="agentHandoffStripPanel"',
                'id="agentHandoffStrip"',
                'id="workflowProgressBadge"',
                'id="reviewCapabilityBadge"',
                'id="reworkCompareSummary"',
                "renderAgentHandoffStrip",
            ):
                self.assertIn(marker, html)
            # 确认纯离线，不包含外链 script 或 stylesheet
            self.assertIsNone(re.search(r"<(?:script|link)[^>]+https?://", html, re.IGNORECASE))

    def test_public_interactive_showcase_fictional_offline_and_real_engine_data(self):
        with self.assertRaises(ValueError):
            ss.generate_showcase(ROOT / "bad-showcase")

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "showcase-out"
            rc = sq.main(["showcase", "--out", str(out_dir)])
            self.assertEqual(rc, 0)

            html_path = out_dir / "interactive_showcase.html"
            bundle_path = out_dir / "SHOWCASE_BUNDLE.json"
            self.assertTrue(html_path.is_file())
            self.assertTrue(bundle_path.is_file())

            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
            self.assertIn("原创虚构", bundle["fictional_notice"])
            self.assertEqual(len(bundle["dual_options"]["options"]), 2)
            # 校验真实 v1→v2 局部返工闭环与音频 PCM 一致性
            v1 = bundle["revisions"]["v1"]
            v2 = bundle["revisions"]["v2"]
            self.assertEqual(v1["audio_pcm_sha256"], v2["audio_pcm_sha256"])
            self.assertGreaterEqual(v2["auto_review"]["resolution_diff"]["resolved_count"], 1)
            self.assertEqual(v2["chunks"][0]["status"], "REBUILT")
            self.assertTrue(all(c["status"] == "REUSED_CACHE" for c in v2["chunks"][1:]))
            # 校验三种审片能力场景
            sc = bundle["review_capability_scenarios"]
            self.assertEqual(sc["standard"]["active_review_mode"], "standard_evidence_plus_human")
            self.assertEqual(sc["astra_privacy_downgraded"]["active_review_mode"], "standard_evidence_plus_human")
            self.assertTrue(sc["astra_privacy_downgraded"]["downgraded"])
            self.assertEqual(sc["astra_authorized"]["active_review_mode"], "gpt_6_3_astra_native_av")
            self.assertTrue(sc["astra_authorized"]["capabilities"]["human_final_approval_required"])

            html = html_path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"<(?:script|link)[^>]+https?://", html, re.IGNORECASE))
            self.assertIn("FICTIONAL AUTHORIZED DEMO", html)
            self.assertIn("UI_APPROVAL_FORBIDDEN", html)


if __name__ == "__main__":
    unittest.main()
