"""Offline synthetic transcript checks. No media, provider or approval."""
from copy import deepcopy
from html import escape
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan_drafter as draft
import studio_options_view as view


def transcript(*lines):
    rows = []
    at = 0
    for item in lines:
        duration, text = item if isinstance(item, tuple) else (5, item)
        rows.append({"start": at, "end": at + duration, "text": text})
        at += duration
    return {"meta": {"duration_seconds": at}, "transcript": {"segments": rows}}


def plan(src, seconds, **kwargs):
    return draft.suggest_dual_structural_options(src, target_duration_sec=seconds, **kwargs)


def order(option):
    return [n for k in option["keeps"] for n in k["source_row_indices"]]


def render(doc):
    return view.render_options(dict(structural_options=doc, selected_option_id=doc["recommended_option_id"]), "试读")


class ConnectedSpeech(unittest.TestCase):
    @staticmethod
    def paused():
        return transcript("When can the ferry leave?", (1, "[Laughter]"), "The ferry can leave tonight.",
                          (1, "[静音]"), "Only if the captain approves.", "One boat crossed at dawn.",
                          "A different crew steered the barge.")

    def test_pause_between_question_answer_and_condition_is_not_speech(self):
        src = self.paused()
        original = deepcopy(src)
        for marker in (1, 7, 13):
            doc = plan(src, 20, anchor_seconds=[marker, 18])
            self.assertEqual(doc["deep_narrative_graph"]["qa_pairs"][0]["answer_index"], 2)
            for opt in doc["options"]:
                seq = order(opt)
                self.assertCountEqual(seq, [0, 2, 4, 5])
                self.assertEqual(seq[seq.index(0):seq.index(0)+3], [0, 2, 4])
                oid = opt["option_id"]
                self.assertEqual(doc["option_comparison"]["duration_fit"][oid]["speech_sec"], 20)
                self.assertEqual(doc["coherence_audits"][oid]["fail_count"], 0)
        self.assertEqual(src, original)
        with self.assertRaisesRegex(draft.PlanDraftError, "ANCHOR_BUDGET"):
            plan(src, 12, anchor_seconds=[7])

    def test_unknown_gaps_and_chapter_changes_do_not_confirm_an_answer(self):
        for marker in ("[inaudible]", "[SILENCE] another sentence.", "[music]"):
            src = self.paused()
            src["transcript"]["segments"][1]["text"] = marker
            pairs = draft.build_deep_narrative_graph(src)["qa_pairs"]
            self.assertNotIn(2, [p["answer_index"] for p in pairs])
        src = self.paused()
        src["meta"]["chapters"] = [["earlier", "0:00"], ["later", "0:06"]]
        self.assertFalse(draft.build_deep_narrative_graph(src)["qa_pairs"])

    def test_qualifier_elsewhere_does_not_repair_an_interrupted_answer(self):
        keeps = [{"in_sec": 0, "out_sec": 5}, {"in_sec": 6, "out_sec": 11},
                 {"in_sec": 17, "out_sec": 22}, {"in_sec": 12, "out_sec": 17}]
        audit = draft.audit_narrative_coherence(self.paused(), {"keeps": keeps})
        defect = next(d for d in audit["defects"] if d["code"] == "NEGATION_OR_QUALIFIER_LOST")
        self.assertEqual((defect["restore_segment"]["start"], defect["added_seconds"]), (12, 0))
        self.assertIn("移到别处", defect["detail"])

    def test_later_answer_does_not_repair_a_different_reply_after_a_question(self):
        keeps = [{"in_sec": 0, "out_sec": 5}, {"in_sec": 17, "out_sec": 22},
                 {"in_sec": 6, "out_sec": 11}, {"in_sec": 12, "out_sec": 17}]
        audit = draft.audit_narrative_coherence(self.paused(), {"keeps": keeps})
        defect = next(d for d in audit["defects"] if d["code"] == "QUESTION_WITHOUT_ANSWER")
        self.assertEqual((defect["restore_segment"]["start"], defect["added_seconds"]), (6, 0))

    def test_corrections_are_bound_without_adding_words_to_quotes(self):
        for line in ("But it didn’t work.", "Not quite.", "I take that back.", "准确地说，只批准了一天。", "但这并未解决缺水问题。"):
            with self.subTest(line=line):
                src = transcript("All the wells reopened.", line, "A new well came online.", "Birds returned.")
                doc = plan(src, 15, anchor_seconds=[1, 11])
                for opt in doc["options"]:
                    first = next(k for k in opt["keeps"] if 0 in k["source_row_indices"])
                    self.assertEqual(first["source_row_indices"], [0, 1])
                    self.assertTrue(first["ending_excerpt"].endswith(line))
                    self.assertFalse(doc["coherence_audits"][opt["option_id"]]["fail_count"])

    def test_credits_cannot_serve_as_a_second_hook(self):
        src = transcript("A new library opened.", "Thanks for watching.", "A boat left.", "New classes began.")
        with self.assertRaisesRegex(draft.PlanDraftError, "ANCHOR_BUDGET"):
            plan(src, 10, anchor_seconds=[1, 6])


class StoryDiscovery(unittest.TestCase):
    @staticmethod
    def two_passages():
        src = transcript(*[(2, f"Small green turbines {x} because of weather.")
                           for x in ("turned", "stopped", "shook", "broke", "failed")],
                         (6, "Orchard trees grew on a hillside."),
                         (6, "Orchard trees flourished because workers hauled water."),
                         (6, "Orchard trees saved the farm."),
                         (6, "Orchard trees changed our work."),
                         (6, "In the end the farm was profitable."),
                         "Ships arrived.", "A street opened.", "A sale began.", "A museum reopened.")
        src["meta"]["chapters"] = [["first", "0:00"], ["second", "0:10"], ["third", "0:40"]]
        return src

    def test_second_supported_passage_can_replace_an_infeasible_first(self):
        doc = plan(self.two_passages(), 30)
        info = doc["topic_check"]
        self.assertTrue(info["single_passage"])
        self.assertEqual(info["suggestions"][0]["phrase"], "small green turbines")
        self.assertEqual(info["auto_focus"], "orchard trees")
        self.assertEqual([s["phrase"] for s in info["suggestions"] if s["suggested"]], ["orchard trees"])
        for opt in doc["options"]:
            self.assertEqual(set(order(opt)), set(range(5, 10)))
            self.assertEqual(order(opt)[-1], 9)
            self.assertNotIn("turbines", json.dumps(info["options"][opt["option_id"]]["evidence"]))

    def test_unmatched_title_does_not_silently_replace_the_brief(self):
        doc = plan(self.two_passages(), 30, goal="织布机")
        info = doc["topic_check"]
        self.assertNotIn("auto_focus", info)
        self.assertTrue(all(not s["suggested"] for s in info["suggestions"]))
        self.assertTrue(all(s["no_goal_terms_found"] for s in info["options"].values()))
        self.assertIn("没有替换", render(doc))
        self.assertTrue(all(o["story"]["one_big_question"] == "织布机" for o in doc["options"]))

    def test_repeated_promo_and_duplicate_rows_are_not_an_auto_topic(self):
        for repeated in (["Thanks for watching our weekly report."]*4,
                         ["Silver turbines failed because of rain."]*4):
            src = transcript(*repeated, "Fish returned.", "It rained.", "Stone paths opened.",
                             "Small shops grew.", "The lake froze.", "Traders left.")
            self.assertFalse(plan(src, 15)["topic_check"].get("auto_focus"))

    def test_a_word_form_is_a_hint_only(self):
        src = transcript("We built a table.", "Repairing a bicycle took a week.",
                         "A small bakery opened.", "Fresh bread sold out.", "Repairing chairs was easy.")
        doc = plan(src, 10, goal="repairing bicycles")
        info = doc["topic_check"]["options"]
        for opt in doc["options"]:
            check = info[opt["option_id"]]
            self.assertIn(1, order(opt))
            self.assertEqual(check["keyword_matches"], ["repairing"])
            self.assertEqual(check["absent_terms"], ["bicycles"])
            self.assertIn(["bicycle"], [r["related_forms"] for r in check["evidence"]])

    def test_incomplete_brief_does_not_turn_a_stray_word_into_a_cold_open(self):
        src = transcript("The doctor read the local paper.", "A student was traveling to school.",
                         "Why was the school closed?", "The roof collapsed because of heavy snow.",
                         "Engineers repaired the roof.", "Ultimately the school reopened.",
                         "A paper crane was folded.", "Another train departed.")
        doc = plan(src, 20, goal="paper mills, school funding and flood relief")
        for opt in doc["options"]:
            check = doc["topic_check"]["options"][opt["option_id"]]
            self.assertTrue(check["fragment_only"])
            self.assertTrue(check["keyword_matches"])
            self.assertIn("funding", check["absent_terms"])
            seq = order(opt)
            self.assertEqual(2 in seq, 3 in seq)
        self.assertIn("只匹配到零散用词", render(doc))
        named = plan(src, 20, goal="heavy snow, flood relief")
        self.assertFalse(any(c["fragment_only"] for c in named["topic_check"]["options"].values()))

    def test_no_unmotivated_reverse_when_another_selection_is_available(self):
        src = transcript("A boat docked.", "A truck arrived.", "Workers opened the gate.",
                         "Visitors crossed the yard.", "New students unpacked.", "Classes began.")
        doc = plan(src, 15)
        self.assertLess(doc["structural_difference"]["source_overlap_jaccard"], .85)
        self.assertFalse(doc["structural_difference"]["order_differs"])
        a, b = map(order, doc["options"])
        self.assertNotEqual(a[0], b[0])
        self.assertEqual(b, sorted(b))


class Comparison(unittest.TestCase):
    def test_detached_rows_and_real_timestamps_are_escaped(self):
        injection = "<script>malicious()</script>"
        src = transcript("The first shipment arrived.", injection, "More goods arrived.", "A new port opened.")
        doc = plan(src, 10, anchor_seconds=[1, 11])
        html = render(doc)
        self.assertNotIn(injection, html)
        self.assertIn(escape(injection), html)
        self.assertIn("剪口附近的原话", html)
        self.assertIn("未识别到明确总结句", html)
        self.assertIn("共同保留的内容换了顺序", html)
        self.assertIn("00:05 – 00:10", html)
        self.assertIn("default-src 'none'", html)
        for opt in doc["options"]:
            check = doc["topic_check"]["options"][opt["option_id"]]
            self.assertEqual([b["keep_id"] for b in check["story_beats"]], ["K1", "K2"])
            self.assertTrue(any(item["excerpt"] == injection for item in check["cut_context"]))
        src["transcript"]["segments"][1]["attribution"] = "editorial_inference"
        revised = plan(src, 10, anchor_seconds=[1, 11])
        self.assertNotIn(injection, json.dumps(revised["topic_check"]))

    def test_shared_partial_intervals_are_based_on_geometry_not_keep_ids(self):
        a, b = (dict(keeps=[dict(in_sec=x, out_sec=y) for x, y in spans])
                for spans in [[(0, 5), (5, 10)], [(3, 9), (9, 12)]])
        html = view.differences(dict(options=[a, b], structural_difference={
            "source_overlap_jaccard": 7/12, "order_differs": False}))
        for value in ("00:03 – 00:10", "00:00 – 00:03", "00:10 – 00:12"):
            self.assertIn(value, html)
        self.assertEqual(view.differences({}), "")


if __name__ == "__main__":
    unittest.main()
