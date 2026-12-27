"""Fictional text and exact timestamps only. No source media required."""
import copy
from fractions import Fraction
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "modules/video-director-agent"))
import director
import plan_drafter as pd


def _research(*lines):
    return {"meta": {"duration_seconds": 240}, "transcript": {"segments": [
        {"start": a, "end": b, "text": text} for a, b, text in lines
    ]}}


def _plan(*spans):
    cursor = Fraction()
    segments = []
    for i, (a, b) in enumerate(spans, 1):
        duration = Fraction(str(b)) - Fraction(str(a))
        segments.append({"id": f"K{i}", "order": i, "decision": "KEEP", "source": "edit",
                         "spec": {"in_sec": a, "out_sec": b},
                         "program_in_sec": str(cursor), "target_sec": str(duration)})
        cursor += duration
    return {"segments": segments}


class QuoteBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.job = ROOT / "fictional-quote-fixture"
        self.source = {"media_path": "fictional", "sha256": "a" * 64,
                       "probe": {"duration": 240, "fps_rational": "30"}}

    def test_contiguous_frame_cut_transfers_the_rounded_start_even_if_more_rows_follow(self):
        for fps, timestamp in (("30", 141.133), ("30000/1001", 141.274)):
            edge = str(4234 / Fraction(fps))
            with self.subTest(fps=fps):
                self.source["probe"]["fps_rational"] = fps
                rows = _research((140, timestamp, "甲"), (timestamp, 142.567, "乙"), (142.567, 144, "丙"))
                quotes = pd.quote_evidence(self.job, self.source, rows, _plan((140, edge), (edge, 144)))
                self.assertEqual(quotes, {"K1": "甲", "K2": "乙 丙"})

    def test_last_line_is_not_repeated_and_rounded_end_cannot_fill_a_silent_keep(self):
        edge = "7087/30"
        rows = _research((235, 236.233, "前句"), (236.233, 237, "末句"))
        quotes = pd.quote_evidence(self.job, self.source, rows, _plan((235, edge), (edge, 237)))
        self.assertEqual(quotes, {"K1": "前句", "K2": "末句"})
        for fps, end in (("30", 1.067), ("30000/1001", 1.068)):
            edge = str(32 / Fraction(fps))
            with self.subTest(fps=fps):
                self.source["probe"]["fps_rational"] = fps
                quotes = pd.quote_evidence(self.job, self.source, _research((0, end, "前句")),
                                           _plan((0, edge), (edge, 2)))
                self.assertEqual(quotes, {"K1": "前句", "K2": ""})

    def test_real_crossings_and_short_turns_survive(self):
        edge = "31/30"
        for start in (0.8, 1.032, 1.0331):
            with self.subTest(start=start):
                rows = _research((start, 1.2, "跨界"), (1.2, 1.24, "嗯"))
                self.assertEqual(pd.quote_evidence(self.job, self.source, rows, _plan((0, edge), (edge, 2))),
                                 {"K1": "跨界", "K2": "嗯"})
        rows = _research((1.033, 1.034, "好"))
        self.assertEqual(pd.quote_evidence(self.job, self.source, rows, _plan((0, edge), (edge, 2))),
                         {"K1": "", "K2": "好"})
        rows = _research((0.7, 1.3, "跨界"))
        self.assertEqual(pd.quote_evidence(self.job, self.source, rows, _plan((0, edge), (edge, 2))),
                         {"K1": "跨界", "K2": "跨界"})

    def test_real_gap_still_needs_external_word_evidence_and_cuts_cannot_split_words(self):
        edge = "31/30"
        rows = _research((0, 1, "甲"), (1.033, 1.4, "乙"))
        with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_QUOTE_UNSUPPORTED"):
            pd.quote_evidence(self.job, self.source, rows, _plan((0, 1), (edge, 2)))
        rows["transcript"]["words"] = [{"word": "乙", "start": 1.033, "end": 1.1}]
        plan = _plan((0, edge), (edge, 2))
        plan["structural_options"] = {"selected_option_id": "A", "frame_alignment": {"A": {"status": "ALIGNED"}}}
        with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT"):
            pd._check_speech_cuts(self.job, self.source, rows, pd._normalize_transcript_rows(rows), plan)

    def test_half_millisecond_requires_a_frame_and_a_continuous_program(self):
        self.source["probe"]["fps_rational"] = "30000/1001"
        rows = _research((0, 0.5, "前"), (0.5, 0.7, "中"), (0.7, 1, "后"))
        edge = "1001/2000"  # frame 15, exactly half a millisecond after 0.500
        self.assertEqual(pd.quote_evidence(self.job, self.source, rows, _plan((0, edge), (edge, 1))),
                         {"K1": "前", "K2": "中 后"})
        # A close but off-grid cut, a programme gap or another source must keep legacy ownership.
        for cut, change in (("0.5004", {}), (edge, {"program_in_sec": "0.5006"}), (edge, {"source": "other"})):
            with self.subTest(cut=cut, change=change):
                plan = _plan((0, cut), (cut, 1))
                plan["segments"][1].update(change)
                self.assertEqual(pd.quote_evidence(self.job, self.source, rows, plan),
                                 {"K1": "前 中", "K2": "后"})

    def test_draft_and_director_agree_without_moving_subtitles_turns_or_protection(self):
        edge = "2117/15"
        rows = _research((140, 141.133, "出发。"), (141.133, 142.567, "但是下雨了。"), (142.567, 144, "回家。"))
        docs = {self.job / "source_manifest.json": self.source, self.job / "research/run.json": rows}

        def open_doc(path, mode="r", **kwargs):
            text = json.dumps(docs[path])
            return io.BytesIO(text.encode()) if "b" in mode else io.StringIO(text)

        keeps = [{"id": seg["id"], **seg["spec"], "purpose": "行程", "semantic_basis": "原话",
                  "attribution": "interviewee_quote", "cut_why": "转折"}
                 for seg in _plan((140, edge), (edge, 144))["segments"]]
        story = {"one_big_question": "去哪？", "one_big_answer": "回家。"}
        opt = {"title": "行程", "story": story, "narrative_thesis": "天气", "omitted_sections": []}
        options = {"recommended_option_id": "A", "recommendation_reason": "按时间",
                   "options": [{**opt, "option_id": "A", "keeps": keeps},
                               {**opt, "option_id": "B", "keeps": list(reversed(keeps))}]}
        context = SimpleNamespace(job=self.job, m={})
        with patch.object(Path, "is_file", lambda p: p in docs), patch.object(Path, "open", open_doc):
            manual = pd.draft_plan(self.job, {"story": story, "keeps": keeps})
            plan = pd.draft_plan(self.job, {"structural_options": options})
            self.assertEqual([s["original_quote"] for s in manual["segments"]], ["出发。 但是下雨了。", "回家。"])
            self.assertEqual([s["original_quote"] for s in plan["segments"]], ["出发。", "但是下雨了。 回家。"])
            for field in ("dialogue_turns", "entities"):
                self.assertEqual(plan[field], manual[field])
            for field in ("protect", "spec", "target_sec", "program_in_sec", "audio_source"):
                self.assertEqual([s[field] for s in plan["segments"]], [s[field] for s in manual["segments"]])
            self.assertEqual(director.Director.validate(context, plan), 4)
            self.assertEqual(director.Director.validate(context, manual), 4)
            self.source["timebase"] = {"kind": "browser_capture"}
            captured = pd.draft_plan(self.job, {"structural_options": options})
            self.assertEqual([s["original_quote"] for s in captured["segments"]],
                             [s["original_quote"] for s in manual["segments"]])
            del self.source["timebase"]
            forged = copy.deepcopy(plan)
            forged["segments"][0]["original_quote"] = "但是下雨了。"
            with self.assertRaisesRegex(director.DirectorError, "original_quote"):
                director.Director.validate(context, forged)
            keeps[0]["original_quote"] = "但是下雨了。"
            with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_QUOTE_UNSUPPORTED"):
                pd.draft_plan(self.job, {"structural_options": options})


if __name__ == "__main__":
    unittest.main()
