"""Real CLI imports from outside the source tree, no native runtime required."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_r17_narrative import _long_source
import studio_quickstart as sq
import plan_drafter as pd


class TestInterviewImport(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="访谈 外部 ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.dest = self.root / "方案 A 与 B"

    def cli(self, source, *extra, success=True):
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMSPEC"}}
        env.update(PYTHONUTF8="1", HOME=str(self.root), USERPROFILE=str(self.root),
                   VIDEO_DIRECTOR_HOME=str(self.root / ".studio"), VIDEO_DIRECTOR_HISTORY_ROOTS=str(self.root / "history"))
        p = subprocess.run([sys.executable, "-B", str(Path(sq.__file__).resolve()),
                            "import-interview", "--transcript", str(source), "--out", str(self.dest),
                            "--subject", "测试讲述者", "--topic", "公共空间 <script>unsafe()</script>", *extra],
                           env=env, cwd=str(self.root), timeout=60, encoding="utf-8", capture_output=True)
        self.assertEqual(p.returncode, 0 if success else 4, p.stderr)
        return json.loads(p.stdout if success else p.stderr)

    def test_selected_proposal_reaches_draft_and_escapes_html(self):
        source = self.root / "访谈.json"
        doc = _long_source()
        source.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        result = self.cli(source, "--target-duration", "210", "--option", "B")
        review = result["structure"]
        self.assertEqual(review["selected_option_id"], "OPT_B_TENSION_REORDER")
        self.assertEqual(review["selection_origin"], "explicit")
        self.assertEqual(len(review["duration_fit"]), 2)
        self.assertIsNone(result["media_sha256"])
        html = Path(review["compare_html"]).read_text("utf-8")
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("原片选段", html)
        path = Path(review["brief"])
        original = path.read_bytes()
        # A manifest fixture authorizes only the text draft, not rendering.
        job = Path(result["job_dir"])
        (job / "source_manifest.json").write_text(json.dumps({
            "media_path": str(job / "fixture"), "sha256": "d"*64,
            "probe": {"fps_rational": "25", "duration": doc["meta"]["duration_seconds"]},
        }), encoding="utf-8")
        plan = pd.draft_plan(job, json.loads(original))
        self.assertEqual(plan["structural_options"]["selected_option_id"], review["selected_option_id"])
        self.assertEqual(plan["structural_options"]["option_comparison"]["duration_fit"], review["duration_fit"])
        self.assertIn("空目录", self.cli(source, success=False)["error"])
        self.assertEqual(original, path.read_bytes())

    def test_untimed_transcript_cannot_authorize_edits(self):
        source = self.root / "稿子.txt"
        source.write_text("主持人：当时怎么样？\n嘉宾：我当时没有时间。\n后来我去了山里。\n我还是回来了。", encoding="utf-8")
        result = self.cli(source)
        self.assertEqual(result["timing_basis"], "estimated")
        self.assertEqual(result["structure"]["status"], "TIMECODES_REQUIRED")
        self.assertFalse((self.dest / "edit_brief.json").exists())
        job = Path(result["job_dir"])
        (job / "source_manifest.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(pd.PlanDraftError, "TIMECODES_REQUIRED"):
            pd.draft_plan(job, {"keeps": [{"in_sec": 0, "out_sec": 5}]})

    def test_speaker_and_exact_times_and_short_material(self):
        src = self.root / "note.txt"
        src.write_text("[00:01.25-00:06] 主持人：怎样？\n[00:06-00:10] 嘉宾：还好。", encoding="utf-8")
        rows = sq._load_user_transcript(src)
        self.assertEqual((rows[0]["start"], rows[0]["speaker"], rows[1]["end"]), (1.25, "主持人", 10))
        result = self.cli(src)
        self.assertEqual(result["structure"]["status"], "MORE_MATERIAL_REQUIRED")
        self.assertNotIn("brief", result["structure"])

    def test_malformed_timing_is_never_silently_dropped(self):
        src = self.root / "bad.srt"
        src.write_text("1\n00:00:01,100 --> 00:00:03,120\nHello\n\n2\n00:99:00,000 --> 00:99:01,000\nEnd",
                       encoding="utf-8")
        self.assertIn("时间戳", self.cli(src, success=False)["error"])
        self.assertFalse(self.dest.exists())
        src = self.root / "bad.json"
        for row in ({"start": 1}, {"start": "NaN", "end": 2}, {"start": 1, "end": 0}):
            src.write_text(json.dumps([dict(row, text="word")]), encoding="utf-8")
            with self.assertRaises(ValueError):
                sq._load_user_transcript(src)

    def test_preserve_attribution_and_words_without_trusting_a_name(self):
        src = self.root / "speakers.json"
        row = {"speaker_id": "speaker_2", "speaker_verified": True, "speaker_role": "host",
               "start": 0, "end": 3, "text": "你好吗？", "words": [{"text": "好", "start": 1, "end": 2}]}
        src.write_text(json.dumps([row]), encoding="utf-8")
        parsed, = sq._load_user_transcript(src)
        self.assertEqual(parsed["words"], [{"word":"好", "start":1.0, "end":2.0}])
        for key in ("speaker_id", "speaker_role"):
            self.assertEqual(parsed[key], row[key])
        self.assertNotIn("speaker_verified", parsed)

    def test_global_estimated_timestamps_and_optional_word_lists(self):
        source = self.root / "estimate.json"
        row = {"start":0, "end":3, "text":"例子。", "words":None}
        sample = {"transcript":{"segments":[row]}, "meta":{"timing_basis":"estimated"},
                  "words":[{"start":0,"end":1,"word":"例子"}]}
        source.write_text(json.dumps(sample),encoding="utf-8")
        res = self.cli(source)
        self.assertEqual(res["structure"]["status"], "TIMECODES_REQUIRED")
        saved = json.loads(Path(res["research_json"]).read_bytes())
        self.assertEqual(saved["transcript"]["words"], sample["words"])
        self.assertNotIn("words", saved["transcript"]["segments"][0])
        row["words"] = [{"word":"bad", "end":-2, "start":0}]
        source.write_text(json.dumps(sample),encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"逐词时间"):
            sq._load_user_transcript(source)

    def test_colons_do_not_drop_the_original_meaning(self):
        for text in ("我并不认为：所有人都会成功。", "The truth: we tried twice.", "12:30 meeting",
                     "https://example.test/", "ghost: a letter", "NOT_GUEST: words"):
            self.assertEqual(sq._speaker_line(text), ("UNKNOWN_SPEAKER", text))
        self.assertEqual(sq._speaker_line("记者：为什么？"), ("记者", "为什么？"))
        self.assertEqual(sq._speaker_line("Guest_A: first"), ("Guest_A", "first"))
        for label in ("ghost", "NOT_GUEST", "来宾并非受访者", "采访者朋友"):
            self.assertEqual(pd._infer_row_attribution({"text": "Hello.", "raw": {"speaker": label}}, None),
                             "unknown_speaker")

    def test_standalone_markers_never_fill_the_timeline(self):
        labels = ("[NO_AUDIO]", "[鼓掌]", "[CROSSTALK]", "[unintelligible]", "[inaudible 00:04]",
                  "(noise)", "[music] [silence]", "【笑声】", "[ambient background]")
        for marker in labels:
            self.assertFalse(pd._is_lexical(marker), marker)
            self.assertTrue(pd._is_lexical(marker + " 仍要保留这句话。"))
        doc = {"transcript": {"segments": [
            {"start": 2*i, "end": 2*i+2, "text": m} for i, m in enumerate(labels)]}}
        with self.assertRaisesRegex(pd.PlanDraftError, "TOO_SHORT"):
            pd.suggest_dual_structural_options(doc)


if __name__ == "__main__":
    unittest.main()
