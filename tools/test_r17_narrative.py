"""公开可复现的双方案与剪口反例。仅用临时目录、虚构带时间戳转录，不执行媒体。"""
from __future__ import annotations

import copy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plan_drafter as pd
import video_workflow as p0


def _research(lines, *, duration=5):
    return {
        "meta": {"duration_seconds": duration * len(lines)},
        "transcript": {"segments": [
            {"start": i * duration, "end": (i + 1) * duration, "speaker": speaker, "text": text,
             "speaker_verified": speaker in {"GUEST_A", "GUEST_B"}}
            for i, (speaker, text) in enumerate(lines)
        ]},
    }


def _long_source():
    lines = [(None, "[MUSIC]")]
    for topic in ("图书馆", "菜园", "操场", "活动室", "食堂", "礼堂", "工作坊", "阅览室", "球场", "实验室"):
        lines.extend([
            ("HOST", f"为什么选择在{topic}试点？"),
            ("GUEST_A", f"因为附近居民来{topic}方便。"),
            ("GUEST_B", f"但是{topic}的场地要先预约。"),
            ("GUEST_B", "并不是每个周末都能开放。"),
            ("GUEST_A", f"所以我们保留了{topic}的候补登记。"),
            ("GUEST_A", f"最后，{topic}的预约都交给志愿者管理。"),
            (None, "[SILENCE]"),
        ])
    lines += [("GUEST_A", "归根结底，图书馆让更多邻居能见面。"), (None, "[BLANK_AUDIO]")]
    return _research(lines)


def _job(root, doc):
    job = Path(root)
    (job / "research").mkdir()
    (job / "research/run.json").write_text(json.dumps(doc), encoding="utf-8")
    (job / "source_manifest.json").write_text(json.dumps({
        "schema_version": 1, "media_path": str(job / "fixture.mp4"),
        "sha256": hashlib.sha256(b"fictional interview").hexdigest(),
        "probe": {"duration": doc["meta"]["duration_seconds"], "fps_rational": "25"},
    }), encoding="utf-8")
    return job


def _keep(start, end, **fields):
    return {"in_sec": start, "out_sec": end, **fields}


def _unlabelled(lines, spans=None):
    src = _research([(None, text) for text in lines])
    if spans:
        src["meta"]["duration_seconds"] = spans[-1][1]
        for row, (start, end) in zip(src["transcript"]["segments"], spans, strict=True):
            row.update(start=start, end=end)
    return src


class NarrativeRegression(unittest.TestCase):
    def test_independent_subject_after_capitalized_word_stays_separate(self):
        for left, right in (
            ("The final day was Friday", "Rain flooded the road."),
            ("The last delivery was Friday", "Rain on the roof disrupted the concert."),
            ("The next stop was York", "Workers repaired the track."),
            ("The next stop was York", "Workers in the yard repaired a fence."),
            ("We met Clara", "Volunteers opened the shelter."),
        ):
            with self.subTest(left=left, right=right):
                src = _unlabelled([left, right, "Visitors left the building.", "Fire crews put out the flames."])
                self.assertFalse(pd._joins_sentence(*pd._normalize_transcript_rows(src)[:2]))
                audit = pd.audit_narrative_coherence(src, {"keeps": [_keep(5, 10)]})
                self.assertNotIn("PARTIAL_SENTENCE", {d["code"] for d in audit["defects"]})
                doc = pd.suggest_dual_structural_options(src, target_duration_sec=10, anchor_seconds=[6, 11])
                self.assertEqual([[k["source_row_indices"] for k in opt["keeps"]] for opt in doc["options"]],
                                 [[[1], [2]], [[2], [1]]])

    def test_name_evidence_outweighs_capitalization_alone(self):
        src = _unlabelled(["Our guide was Morgan", "O'Neil drew that map.",
                           "A volunteer helped us.", "Several paths were marked."])
        self.assertFalse(pd._joins_sentence(*pd._normalize_transcript_rows(src)[:2]))
        src["transcript"]["segments"][2]["text"] = "Morgan O'Neil helped us."
        self.assertTrue(pd._joins_sentence(*pd._normalize_transcript_rows(src)[:2]))
        src["transcript"]["segments"][1]["text"] = ">> O'Neil drew that map."
        self.assertFalse(pd._joins_sentence(*pd._normalize_transcript_rows(src)[:2]))
        title = _unlabelled(["We planned the Nora", "Shaw festival in spring."])
        self.assertTrue(pd._joins_sentence(*pd._normalize_transcript_rows(title)))

    def test_same_title_is_not_the_same_chapter_for_a_followup(self):
        speech = ["What happened that day?", "A flood cut power.", "Workers rescued families.",
                  "Roads reopened.", "Schools started classes.", "Repairs cost millions."]
        for silence in (False, True):
            for title in ("Sports", "Floods", ""):
                with self.subTest(silence=silence, title=title):
                    delta = int(silence)
                    lines = ["The stadium closed during renovations."] + ["[SILENCE]"] * delta + speech
                    spans = [(0, 5)] + [(5, 6)] * delta + [
                        (5 * i + delta, 5 * (i + 1) + delta) for i in range(1, 7)]
                    src = _unlabelled(lines, spans)
                    src["meta"]["chapters"] = [{"start": 0, "end": 5, "title": title},
                                               {"start": 5, "end": 35 + delta, "title": "Floods" if title else ""}]
                    doc = pd.suggest_dual_structural_options(
                        src, target_duration_sec=30, anchor_seconds=[t + delta for t in (6, 16, 21, 26, 31)])
                    for option in doc["options"]:
                        self.assertEqual(option["estimated_duration_sec"], 30)
                        self.assertEqual(sorted(i for k in option["keeps"] for i in k["source_row_indices"]),
                                         list(range(1 + delta, 7 + delta)))

    def test_no_target_allows_a_hook_beside_a_long_required_question_and_setup(self):
        src = _unlabelled(["The dam broke on Monday.", "What happened that day?", "A flood cut power.",
                           "Workers rescued families."], [(0, 120), (120, 125), (125, 220), (220, 270)])
        doc = pd.suggest_dual_structural_options(src, anchor_seconds=[121])
        self.assertEqual([[k["source_row_indices"] for k in opt["keeps"]] for opt in doc["options"]],
                         [[[0], [1, 2], [3]], [[3], [0], [1, 2]]])
        self.assertTrue(all(fit["status"] == "UNSPECIFIED"
                            for fit in doc["option_comparison"]["duration_fit"].values()))
        with self.assertRaisesRegex(pd.PlanDraftError, "ANCHOR_BUDGET"):
            pd.suggest_dual_structural_options(src, target_duration_sec=220, anchor_seconds=[121])

    def test_short_non_speech_between_setup_and_marked_followup(self):
        dialogue = ["What happened that day?", "A flood cut power.", "Workers rescued families.",
                    "Roads reopened.", "Schools started classes.", "Repairs cost millions."]
        for pauses, split_chapter, retain in (
            ([1], False, True), ([1, 1], False, True), ([1, 1.5], False, False),
            ([9], False, False), ([1], True, False),
        ):
            with self.subTest(pauses=pauses, chapter=split_chapter):
                spans = [(0, 5)]
                for width in pauses:
                    spans.append((spans[-1][1], spans[-1][1] + width))
                offset = sum(pauses)
                spans.extend((5*i + offset, 5*i + 5 + offset) for i in range(1, 7))
                src = _unlabelled(["The dam broke on Monday.", *(["[SILENCE]"] * len(pauses)), *dialogue], spans)
                if split_chapter:
                    src["meta"]["chapters"] = [{"start": 0, "end": 5, "title": "Prologue"},
                                               {"start": 5, "end": 36, "title": "Aftermath"}]
                marks = [t + offset for t in (6, 16, 21, 26, 31)]
                doc = pd.suggest_dual_structural_options(src, target_duration_sec=35, anchor_seconds=marks)
                for opt in doc["options"]:
                    kept = [k["source_row_indices"] for k in opt["keeps"]]
                    first = len(pauses) + 1
                    self.assertIn([first, first + 1], kept)
                    self.assertFalse(any(0 < i < first for group in kept for i in group))
                    self.assertEqual([0] in kept, retain)
                    if retain:
                        self.assertEqual(kept.index([0]) + 1, kept.index([first, first + 1]))
                    fit = doc["option_comparison"]["duration_fit"][opt["option_id"]]
                    self.assertEqual(fit["speech_sec"], 35 if retain else 30)
                    self.assertEqual(fit["program_sec"], fit["speech_sec"])

    def test_dropped_speech_cannot_be_treated_as_silence(self):
        rows = pd._normalize_transcript_rows(_unlabelled(
            ["The bridge closed.", "[SILENCE] A word.", "What happened that day?"],
            [(0, 5), (5, 6), (6, 11)]))
        before = {"indices": [0], "end": 5, "chapter": "News"}
        after = {"indices": [2], "start": 6, "chapter": "News"}
        self.assertFalse(pd._nearby_setup(rows, before, after))

    def test_capitalized_date_does_not_absorb_an_independent_question(self):
        for left in ("We arrived on Monday", "We arrived on Monday.", "The final day was Friday"):
            with self.subTest(left=left):
                src = _unlabelled([left, "What caused the fire?", "A faulty kettle caught fire.",
                                   "Visitors left the building.", "Fire crews put out the flames."])
                pair = pd.build_deep_narrative_graph(src)["qa_pairs"][0]
                self.assertEqual((pair["question"]["start"], pair["answer"]["end"]), (5, 15))
                audit = pd.audit_narrative_coherence(src, {"keeps": [_keep(5, 15)]})
                self.assertNotIn("PARTIAL_SENTENCE", {d["code"] for d in audit["defects"]})
                doc = pd.suggest_dual_structural_options(src, target_duration_sec=14, anchor_seconds=[6, 16])
                for opt in doc["options"]:
                    self.assertCountEqual([pd._span(k) for k in opt["keeps"]], [(5, 15), (15, 20)])

    def test_apostrophe_in_cross_caption_name(self):
        for surname in ("O'Neil", "O’Neil", "Park-Reed"):
            src = _unlabelled(["We met Clara", f"{surname} at dawn.",
                               "The search continued.", "Neighbors shared a meal."])
            doc = pd.suggest_dual_structural_options(src, target_duration_sec=20, anchor_seconds=[6])
            for opt in doc["options"]:
                self.assertIn((0, 10), [pd._span(k) for k in opt["keeps"]])
            audit = pd.audit_narrative_coherence(src, {"keeps": [_keep(5, 15)]})
            self.assertIn("PARTIAL_SENTENCE", {d["code"] for d in audit["defects"]})

    def test_repeated_intact_name_can_confirm_a_weak_boundary(self):
        src = _unlabelled(["Everyone remembered Morgan", "Hale, our guide.",
                           "Morgan Hale drew the map.", "Visitors found the trail."])
        original = copy.deepcopy(src)
        rows = pd._normalize_transcript_rows(src)
        self.assertTrue(pd._joins_sentence(*rows[:2]))
        self.assertEqual(src, original)
        src["transcript"]["segments"][2]["text"] = "A volunteer drew the map."
        self.assertFalse(pd._joins_sentence(*pd._normalize_transcript_rows(src)[:2]))

    def test_marked_followup_keeps_its_setup_with_and_without_target(self):
        src = _unlabelled(["The dam broke on Monday.", "What happened that day?", "A flood cut power.",
                           "Workers rescued families.", "Roads reopened.", "Schools started classes.",
                           "Repairs cost millions."])
        marks = [6, 16, 21, 26, 31]
        for target in (35, None):
            doc = pd.suggest_dual_structural_options(src, target_duration_sec=target, anchor_seconds=marks)
            for opt in doc["options"]:
                sequence = [k["source_row_indices"] for k in opt["keeps"]]
                self.assertEqual(sequence.index([0]) + 1, sequence.index([1, 2]))
                fit = doc["option_comparison"]["duration_fit"][opt["option_id"]]
                self.assertEqual(fit["status"], "ON_TARGET" if target else "UNSPECIFIED")
                self.assertEqual(fit["program_sec"], 35)
        with self.assertRaisesRegex(pd.PlanDraftError, "ANCHOR_BUDGET"):
            pd.suggest_dual_structural_options(src, target_duration_sec=30, anchor_seconds=marks)

    def test_no_target_does_not_act_like_a_hard_duration_limit(self):
        src = _unlabelled(["A bridge collapsed.", "Engineers closed the road.",
                           "Buses took another route.", "Repairs lasted a week."],
                          [(0, 260), (260, 315), (315, 370), (370, 425)])
        for marks in ([12], [12, 300]):
            doc = pd.suggest_dual_structural_options(src, anchor_seconds=marks)
            for opt in doc["options"]:
                spans = [pd._span(k) for k in opt["keeps"]]
                self.assertTrue(all(any(start <= t < end for start, end in spans) for t in marks))
                self.assertIsNone(doc["option_comparison"]["duration_fit"][opt["option_id"]]["target_sec"])
            with self.assertRaisesRegex(pd.PlanDraftError, "ANCHOR_BUDGET"):
                pd.suggest_dual_structural_options(src, target_duration_sec=210, anchor_seconds=marks)

    def test_adjacent_outcome_can_supply_the_only_independent_hook(self):
        lines = ["A flash flood hit the valley.", "What happened that day?",
                 "Families left their homes.", "The river returned to its banks."]
        spans = [(0, 10), (10, 15), (15, 20), (20, 23)]
        def options():
            return pd.suggest_dual_structural_options(_unlabelled(lines, spans),
                                                      target_duration_sec=23, anchor_seconds=[1, 11])
        doc = options()
        self.assertEqual([[k["source_row_indices"] for k in opt["keeps"]] for opt in doc["options"]],
                         [[[0], [1, 2], [3]], [[3], [0], [1, 2]]])
        for closing in ("Thanks for listening.", "Goodbye.", "谢谢收看。"):
            lines[-1] = closing
            with self.assertRaisesRegex(pd.PlanDraftError, "ANCHOR_BUDGET"):
                options()

    def test_first_requested_mark_can_lead_even_when_it_is_the_last_keep(self):
        src = _unlabelled(["The dam broke on Monday.", "Floodwaters covered the streets.",
                           "Workers rescued families.", "Roads reopened.", "Police closed bridges.",
                           "Schools opened.", "Repairs took weeks.", "The town finally recovered."])
        doc = pd.suggest_dual_structural_options(src, target_duration_sec=35, anchor_seconds=[31, 6, 11, 16, 21, 26])
        a, b = [[k["source_row_indices"] for k in opt["keeps"]] for opt in doc["options"]]
        self.assertEqual(a, [[1], [2], [3], [4], [5], [6]])
        self.assertEqual(b, [[6], *a[:-1]])

    def test_reordered_setup_carries_the_question_that_depends_on_it(self):
        src = _unlabelled(["Homes were evacuated.", "A flash flood hit the valley.",
                           "What happened that day?", "Families left their homes."],
                          [(0, 3), (3, 13), (13, 18), (18, 23)])
        doc = pd.suggest_dual_structural_options(src, target_duration_sec=23, anchor_seconds=[4, 14])
        self.assertEqual([[k["source_row_indices"] for k in opt["keeps"]] for opt in doc["options"]],
                         [[[0], [1], [2, 3]], [[1], [2, 3], [0]]])

    def test_duration_fit_uses_unrounded_intervals_and_inclusive_endpoints(self):
        lines = ["A flash flood hit the valley.", "The flood cut power.",
                 "Families left their homes.", "The river returned to its banks."]
        for target, marks, edges in (
            (20.3, [3, 12], [0, 2.9, 11.6, 20.3, 23.2]),
            (9, [2, 6], [0, 1.2856, 5.1428, 9, 10.2856]),
        ):
            src = _unlabelled(lines, list(zip(edges, edges[1:])))
            doc = pd.suggest_dual_structural_options(src, target_duration_sec=target, anchor_seconds=marks)
            for opt in doc["options"]:
                self.assertCountEqual([k["source_row_indices"] for k in opt["keeps"]], [[1], [2]])
                fit = doc["option_comparison"]["duration_fit"][opt["option_id"]]
                self.assertEqual((fit["program_status"], fit["speech_status"]), ("ON_TARGET", "ON_TARGET"))
        for actual, expected in ((17.3999, "UNDER_TARGET"), (17.4, "ON_TARGET"),
                                 (23.2, "ON_TARGET"), (23.2001, "OVER_TARGET")):
            self.assertEqual(pd._duration_fit(actual, 20.3, 30, actual)["status"], expected)
        self.assertEqual(pd._duration_fit(7.7142, 9, 10, 7.7142)["status"], "UNDER_TARGET")

    def test_split_english_names_stay_with_their_question_and_answer(self):
        src = _research([(None, line) for line in (
            "Why did the town call Clara", "Stone after dark?",
            "Our first witness was Owen", "Reed from the harbor.",
            "The search ended at dawn.", "Neighbors shared a meal.",
        )])
        pair = pd.build_deep_narrative_graph(src)["qa_pairs"][0]
        self.assertEqual(pair["question"]["start"], 0)
        self.assertEqual(pair["answer"]["end"], 20)
        for mark in (1, 11):
            doc = pd.suggest_dual_structural_options(src, target_duration_sec=25, anchor_seconds=[mark])
            for opt in doc["options"]:
                self.assertIn((0, 20), [pd._span(k) for k in opt["keeps"]])
        for span in ((5, 20), (0, 15)):
            audit = pd.audit_narrative_coherence(src, {"keeps": [_keep(*span)]})
            self.assertIn("PARTIAL_SENTENCE", {d["code"] for d in audit["defects"]})

    def test_capitalized_words_respect_turns_and_sentence_boundaries(self):
        for left, right, speaker, gap in (
            ("We met Clara.", "Stone walls surrounded us.", None, 0),
            ("We met Clara", ">> Stone walls surrounded us.", None, 0),
            ("We met Clara", "Stone walls surrounded us.", "HOST", 0),
            ("We met Clara", "Stone walls surrounded us.", None, 3),
            ("We met Clara", "How did the rescue go?", None, 0),
            ("We spoke with Marco", "She checked the map.", None, 0),
        ):
            rows = pd._normalize_transcript_rows(_research([(None, left), (speaker, right)]))
            rows[1]["start"] += gap
            self.assertFalse(pd._joins_sentence(*rows))

    def test_complete_marked_cut_within_tolerance_uses_only_marked_units(self):
        src = _research([(None, line) for line in (
            "Welcome to the show.", "Why did the school move?", "Rain flooded the old hall.",
            "Engineers checked the roof.", "A new site was donated.",
            "Volunteers carried the benches.", "Classes resumed on Monday.", "Thanks for listening.",
        )])
        marks = [16, 11, 21, 26, 31]
        for target in (31, 35, 36):
            doc = pd.suggest_dual_structural_options(src, target_duration_sec=target, anchor_seconds=marks)
            a, b = ([pd._span(k) for k in opt["keeps"]] for opt in doc["options"])
            self.assertNotEqual(a[0], b[0])
            if target <= 35:
                self.assertEqual(b[0], (15, 20))
                self.assertCountEqual(a, b)
            for spans in (a, b):
                self.assertIn((5, 15), spans)
                self.assertTrue(all(any(start <= t < end for start, end in spans) for t in marks))
                seconds = sum(end - start for start, end in spans)
                if target <= 35:
                    self.assertEqual(seconds, 30)
                else:
                    self.assertGreaterEqual(seconds, target - target / 7)

    def test_marked_pauses_do_not_count_as_speech_toward_the_target(self):
        lines = [
            "Why was the tent moved?", "Rain had soaked the field.", "Where did the group go?",
            "Pupils used the school hall.", "Families returned the following day.",
        ]
        for start in (8, 9):
            spans = ((0, 3), (start, start+2), (start+2, start+5), (start+5, start+12), (start+12, 24))
            doc = pd.suggest_dual_structural_options(_unlabelled(lines, spans),
                                                      target_duration_sec=21, anchor_seconds=[14, start+1])
            for fit in doc["option_comparison"]["duration_fit"].values():
                self.assertEqual((fit["status"], fit["speech_sec"], fit["program_sec"]),
                                 ("ON_TARGET", 27 - start, 24))

    def test_identical_marked_openings_cannot_fake_a_second_cut(self):
        for closing in ("Farewell.", "Our show airs every week."):
            src = _unlabelled(["Welcome.", "The river ran dry.", "The river ran dry.", closing],
                              [(0, 1), (1, 11), (11, 21), (21, 22)])
            with self.assertRaisesRegex(pd.PlanDraftError, "ANCHOR_BUDGET"):
                pd.suggest_dual_structural_options(src, target_duration_sec=21, anchor_seconds=[2, 12])

    def test_director_marks_keep_complete_answer_even_when_goal_language_differs(self):
        r = _long_source()
        doc = pd.suggest_dual_structural_options(r, target_duration_sec=120,
                                                 goal="A different alphabet", anchor_seconds=[112, 12])
        self.assertEqual(doc["topic_check"]["anchor_seconds"], [112, 12])
        for opt in doc["options"]:
            check = doc["topic_check"]["options"][opt["option_id"]]
            self.assertTrue(check["no_goal_terms_found"])
            self.assertTrue(len(check["anchors"]) == 2)
            for t in (112, 12):
                kept = [k for k in opt["keeps"] if pd._span(k)[0] <= t < pd._span(k)[1]]
                self.assertEqual(len(kept), 1)
                self.assertIn("为什么选择", kept[0]["semantic_basis"])
                self.assertIn("因为", kept[0]["semantic_basis"])
        for raw in (-.1, 0, float("inf"), 999):
            with self.assertRaisesRegex(pd.PlanDraftError, "INVALID_ANCHOR"):
                pd.suggest_dual_structural_options(r, target_duration_sec=120, anchor_seconds=[raw])
        with self.assertRaisesRegex(pd.PlanDraftError, "ANCHOR_BUDGET"):
            pd.suggest_dual_structural_options(r, target_duration_sec=10, anchor_seconds=[112, 12, 47])

    def test_prompt_with_automatic_full_stop_must_not_lose_the_reply(self):
        r = _research([("HOST", "We planned for five years."), ("HOST", "It felt over, like."),
                       ("GUEST", "I was ready to give up."), ("GUEST", "But friends helped me."),
                       ("HOST", "Today the doors are open.")])
        graph = pd.build_deep_narrative_graph(r)
        units = pd._story_units(pd._normalize_transcript_rows(r), graph, [], r, None)
        self.assertTrue(any(1 in u["indices"] and 2 in u["indices"] for u in units))
        gap = {"keeps": [{"id": "a", "in_sec": 0, "out_sec": 10},
                         {"id": "b", "in_sec": 20, "out_sec": 25}]}
        self.assertIn("UNFINISHED_PROMPT", {x["code"] for x in pd.audit_narrative_coherence(r, gap)["defects"]})
        gap["keeps"][1]["in_sec"] = 10
        self.assertNotIn("UNFINISHED_PROMPT", {x["code"] for x in pd.audit_narrative_coherence(r, gap)["defects"]})

    def test_intro_to_quotation_and_non_fragment_have_different_edges(self):
        self.assertTrue(pd._needs_reply("她接着这样回答。"))
        self.assertTrue(pd._needs_reply("Here is what she said."))
        self.assertFalse(pd._needs_reply("This is the work I like."))
        self.assertFalse(pd._needs_reply("我很喜欢这个地方。"))

    def test_budget_changes_the_edit_without_music_or_conflicting_deletions(self):
        source = _long_source()
        # 输入时间码乱序。不能拿原数组下标当时间顺序，亦不能擅自覆盖它。
        source["transcript"]["segments"].reverse()
        original = copy.deepcopy(source)
        for seconds in (60, 210):
            doc = pd.suggest_dual_structural_options(source, target_duration_sec=seconds)
            comparison = doc["option_comparison"]
            self.assertEqual(len({o["keeps"][0]["in_sec"] for o in doc["options"]}), 2)
            for opt in doc["options"]:
                identifier = opt["option_id"]
                self.assertEqual(comparison["duration_fit"][identifier]["status"], "ON_TARGET")
                self.assertLessEqual(abs(opt["estimated_duration_sec"] - seconds), seconds / 7)
                self.assertEqual(comparison["unknown_speaker_ratio"][identifier], 0)
                self.assertGreater(comparison["interviewee_voice_ratio"][identifier], 0.5)
                self.assertLessEqual(comparison["interviewee_voice_ratio"][identifier], 1.0)
                self.assertEqual(doc["coherence_audits"][identifier]["fail_count"], 0)
                spans = [pd._span(k) for k in opt["keeps"]]
                self.assertEqual(pd._interval_overlap_sec(spans, [pd._span(d) for d in opt["deletes"]]), 0)
                for row in source["transcript"]["segments"]:
                    if row["text"].startswith("["):
                        self.assertFalse(pd._interval_overlap_sec(spans, [(row["start"], row["end"])]))
        self.assertEqual(source, original)

    def test_unknown_roles_are_not_coerced_to_interviewee_or_reporter(self):
        source = _research([(None, "Why build a footpath?"), ("UNKNOWN_SPEAKER", "Because the roads flood."),
                            ("SPEAKER_2", "However, the hill is steep."), (None, "Ultimately we need safer crossings.")])
        doc = pd.suggest_dual_structural_options(source, target_duration_sec=210)
        self.assertIsNone(doc["deep_narrative_graph"]["primary_guest_speaker"])
        self.assertIn("相同", doc["recommendation_reason"])
        self.assertNotIn("风险更低", doc["recommendation_reason"])
        for opt in doc["options"]:
            oid = opt["option_id"]
            cmp = doc["option_comparison"]
            self.assertEqual(cmp["duration_fit"][oid]["status"], "INSUFFICIENT_MATERIAL")
            self.assertAlmostEqual(cmp["duration_fit"][oid]["shortfall_sec"], 190)
            self.assertIsNone(cmp["interviewee_voice_ratio"][oid])
            self.assertEqual(cmp["unknown_speaker_ratio"][oid], 1.0)
            self.assertEqual(cmp["original_audio_ratio"][oid], 1.0)
            self.assertEqual({k["attribution"] for k in opt["keeps"]}, {"unknown_speaker"})
            self.assertEqual(opt["deletes"], [])
            self.assertEqual(opt["omitted_sections"], [])
            self.assertNotEqual(doc["coherence_audits"][oid]["status"], "PASS")

    def test_partial_qualifier_is_not_retained_and_restore_counts_only_missing_seconds(self):
        src = _research([("GUEST", "工具让登记更快。"), ("GUEST", "但不代表可以跳过核对。"),
                         ("GUEST", "最终仍需保留原始记录。")])
        for intervals in ([_keep(0, 5.04)], [_keep(0, 5), _keep(5, 5.04)]):
            audit = pd.audit_narrative_coherence(src, {"keeps": intervals})
            drop = next(d for d in audit["defects"] if d["code"] == "NEGATION_OR_QUALIFIER_LOST")
            self.assertEqual(audit["status"], "FAIL")
            self.assertEqual(drop["added_seconds"], 4.96)
            self.assertEqual(drop["restore_segment"]["start"], 5.0)
            self.assertEqual(drop["restore_segment"]["end"], 10.0)
        complete = pd.audit_narrative_coherence(src, {"keeps": [_keep(0, 5.04), _keep(5.04, 10)]})
        self.assertEqual(complete["fail_count"], 0)

    def test_missing_time_evidence_silence_and_unfinished_clauses_fail_closed(self):
        src = _research([("GUEST", "I thought we could"), ("GUEST", "build a new crossing."),
                         (None, "[音乐]"), (None, "[BLANK_AUDIO]")])
        for intervals in ([], [{}], [_keep(25, 30)], [_keep(10, 15)], [_keep(0, 5)], [_keep(5, 10)], [_keep(0, 20)]):
            with self.subTest(intervals=intervals):
                audit = pd.audit_narrative_coherence(src, {"keeps": intervals})
                self.assertEqual(audit["status"], "FAIL")
        with self.assertRaisesRegex(pd.PlanDraftError, "NARRATIVE_TOO_SHORT"):
            pd.suggest_dual_structural_options(src)
        with self.assertRaisesRegex(pd.PlanDraftError, "INVALID_TARGET"):
            pd.suggest_dual_structural_options(_long_source(), target_duration_sec=-1)

    def test_draft_selects_once_preserves_two_options_and_rechecks_revisions(self):
        src = _long_source()
        with tempfile.TemporaryDirectory() as directory:
            job = _job(directory, src)
            selected_id = "OPT_B_TENSION_REORDER"
            brief = {"content_profile": "interview", "target_duration_sec": 210,
                     "selected_option_id": selected_id, "goal": "邻居怎样使用公共空间？"}
            plan = pd.draft_plan(job, brief)
            self.assertFalse(p0.validate_plan(plan))
            self.assertEqual(plan["story"]["one_big_question"], brief["goal"])
            self.assertEqual(plan["story"]["selected_option_id"], selected_id)
            dual = plan["structural_options"]
            self.assertEqual(len(dual["options"]), 2)
            self.assertEqual(dual["rendered_options"], [selected_id])
            self.assertEqual(len(dual["coherence_audits"]), 2)
            self.assertEqual(dual["option_comparison"]["target_duration_sec"], 210)
            self.assertEqual(plan["draft_provenance"]["subtitle_audit_summary"]["error_count"], 0)
            self.assertEqual({s["structural_option_id"] for s in p0.active_keep_segments(plan)}, {selected_id})
            # 旧方案中伪造通过并改动实际节目，复检必须读取修订后的片段。
            dual["coherence_audits"][selected_id] = {"status": "PASS"}
            seg = p0.active_keep_segments(plan)[0]
            seg["spec"]["out_sec"] = float(Fraction(str(seg["spec"]["in_sec"]))) + 0.04
            self.assertEqual(pd.audit_plan_narrative(src, plan)["status"], "FAIL")
            second = pd.draft_plan(job, {"structural_options": dual, "selected_option_id": "OPT_A_CHRONO_ARC"})
            self.assertEqual(second["story"]["selected_option_id"], "OPT_A_CHRONO_ARC")
            self.assertIn("defects", second["structural_options"]["coherence_audits"][selected_id])
            self.assertFalse((job / "MASTER_EDIT_PLAN.json").exists())

    def test_word_crossing_and_hand_edited_timeline(self):
        src = _research([("GUEST", "We tried a shorter route."), ("GUEST", "Residents took the bus."),
                         ("GUEST", "The shortcut flooded."), ("GUEST", "A bridge made the path safer."),
                         ("GUEST", "Ultimately, the whole street could cross safely.")])
        with tempfile.TemporaryDirectory() as directory:
            job = _job(directory, src)
            manifest = json.loads((job / "source_manifest.json").read_text())
            manifest["words_path"] = "words.json"
            (job / "source_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (job / "words.json").write_text(json.dumps([{"word": "crossing", "start": 9.9, "end": 10.1}]), encoding="utf-8")
            plan = pd.draft_plan(job, {"target_duration_sec": 20})
            for opt in plan["structural_options"]["options"]:
                for item in opt["keeps"] + opt["deletes"]:
                    self.assertNotIn(10, pd._span(item))
            keep = _keep(0, 15, purpose="交代走访", semantic_basis="前半段原话")
            manual = {"story": {"one_big_question": "What changed?", "one_big_answer": "A crossing."},
                      "keeps": [keep], "target_duration_sec": 210, "content_profile": "interview"}
            materialized = pd.draft_plan(job, manual)
            self.assertEqual(materialized["total_target_sec"], 15)
            self.assertNotIn("structural_options", materialized)
            manual["deletes"] = [dict(keep, reason="冲突反例")]
            with self.assertRaisesRegex(pd.PlanDraftError, "KEEP_DELETE_CONFLICT"):
                pd.draft_plan(job, manual)

    def test_cross_row_question_answer_and_contiguous_source_with_program_gap(self):
        src = _research([("HOST", "Why was the"), ("HOST", "first bridge closed?"),
                         ("GUEST", "Because the river"), ("GUEST", "flooded last year."),
                         ("GUEST", "Ultimately we chose a higher site.")])
        pair = pd.build_deep_narrative_graph(src)["qa_pairs"][0]
        self.assertEqual(pair["question"]["start"], 0)
        self.assertEqual(pair["question"]["text"], "Why was the first bridge closed?")
        self.assertEqual(pair["answer"]["end"], 20)
        self.assertEqual(pair["answer"]["text"], "Because the river flooded last year.")
        audit = pd.audit_narrative_coherence(src, {"keeps": [_keep(10, 25)]})
        restore = next(d for d in audit["defects"] if d["code"] == "ORPHAN_ANSWER_QUESTION_CUT")
        self.assertEqual(restore["added_seconds"], 10)
        gap = {"keeps": [_keep(0, 5, program_in_sec=0), _keep(5, 25, program_in_sec=8)]}
        self.assertEqual(pd.audit_narrative_coherence(src, gap)["status"], "FAIL")
        gap["keeps"][1]["program_in_sec"] = 5
        self.assertEqual(pd.audit_narrative_coherence(src, gap)["status"], "PASS")
        untimed = {"meta": {"duration_seconds": 20}, "transcript": {"segments": [{"text": "Untimed"}]}}
        self.assertEqual(pd.audit_narrative_coherence(untimed, {"keeps": [_keep(0, 20)]})["status"], "FAIL")

    def test_program_and_timed_speech_are_separate_targets(self):
        src = _research([("HOST", "去哪里？"), ("GUEST", "图书馆。"),
                         ("HOST", "何时？"), ("GUEST", "周末。")], duration=4)
        for r, start in zip(src["transcript"]["segments"], (0, 7, 8, 15)):
            r.update(start=start, end=start+1)
        with tempfile.TemporaryDirectory() as directory:
            job = _job(directory, src)
            plan = pd.draft_plan(job, {"target_duration_sec": 16})
            fits = plan["structural_options"]["option_comparison"]["duration_fit"]
            for fit in [*fits.values(), pd.audit_plan_narrative(src, plan, job=job)["duration_fit"]]:
                self.assertEqual((fit["program_status"], fit["program_sec"]), ("ON_TARGET", 16))
                self.assertEqual((fit["speech_status"], fit["speech_sec"]), ("INSUFFICIENT_MATERIAL", 4))
                self.assertEqual(fit["status"], "INSUFFICIENT_MATERIAL")
                self.assertEqual(fit["speech_shortfall_sec"], 12)

    def test_manual_target_survives_and_changed_words_are_read_again(self):
        src = _research([(None, "Rain began."), (None, "The path flooded."),
                         (None, "We turned back."), (None, "The path dried out.")])
        with tempfile.TemporaryDirectory() as directory:
            job = _job(directory, src)
            manifest = job / "source_manifest.json"
            source = json.loads(manifest.read_text())
            source["words_path"] = "source-words.json"
            manifest.write_text(json.dumps(source), encoding="utf-8")
            words = job / source["words_path"]
            words.write_text(json.dumps([{"word": "back", "start": 14, "end": 15}]), encoding="utf-8")
            plan = pd.draft_plan(job, {
                "target_duration_sec": 210, "story": {"one_big_question": "Where?", "one_big_answer": "Back."},
                "keeps": [_keep(0, 15, purpose="交代结果", semantic_basis="前三句")],
            })
            self.assertEqual(plan["target_duration_sec"], 210)
            self.assertEqual(plan["total_target_sec"], 15)
            before = pd.audit_plan_narrative(src, plan, job=job)
            self.assertEqual(before["duration_fit"]["speech_shortfall_sec"], 195)
            self.assertEqual(before["duration_fit"]["program_status"], "UNDER_TARGET")
            self.assertIsNone(before["speech_metrics"]["interviewee_voice_ratio"])
            self.assertEqual({turn["speaker"] for turn in plan["dialogue_turns"]}, {"UNKNOWN_SPEAKER"})
            self.assertEqual(before["speech_metrics"]["unknown_speaker_ratio"], 1)
            words.write_text(json.dumps([{"word": "back", "start": 14, "end": 15.2}]), encoding="utf-8")
            after = pd.audit_plan_narrative(src, plan, job=job)
            self.assertNotEqual(before["word_evidence_sha256"], after["word_evidence_sha256"])
            self.assertIn("PARTIAL_WORD", [d["code"] for d in after["defects"]])
            self.assertEqual(after["status"], "FAIL")

    def test_director_accepts_an_aligned_leading_question_only_with_its_words(self):
        from types import SimpleNamespace
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modules/video-director-agent"))
        import director
        src = _research([("HOST", "去哪里？"), ("GUEST", "图书馆。"),
                         ("HOST", "何时？"), ("GUEST", "周末。")])
        edges = (0, .45, 1.030, 1.6, 2.014)
        for row, start, end in zip(src["transcript"]["segments"], edges, edges[1:]):
            row.update(start=start, end=end)
        src["meta"]["duration_seconds"] = 3
        options = pd.suggest_dual_structural_options(src, target_duration_sec=2)
        with tempfile.TemporaryDirectory() as directory:
            job = _job(directory, src)
            m = job / "source_manifest.json"
            meta = json.loads(m.read_text("utf-8"))
            meta["words_path"] = "source-words.json"
            m.write_text(json.dumps(meta), encoding="utf-8")
            words = [{"word": "图书馆", "start": .52, "end": .92}, {"word": "何时", "start": 1.15, "end": 1.4}]
            w = job / meta["words_path"]
            w.write_text(json.dumps(words), encoding="utf-8")
            plan = pd.draft_plan(job, {"structural_options": options, "selected_option_id": "OPT_B_TENSION_REORDER"})
            instance = SimpleNamespace(m={}, job=job)
            first = p0.active_keep_segments(plan)[0]
            self.assertEqual(p0.parse_rational(first["spec"]["in_sec"]), Fraction(26, 25))
            self.assertIn("何时", first["original_quote"])
            self.assertGreater(director.Director.validate(instance, plan), 1)
            wrong = copy.deepcopy(plan)
            p0.active_keep_segments(wrong)[0]["original_quote"] = "前一句与此无关。"
            with self.assertRaises(director.DirectorError):
                director.Director.validate(instance, wrong)
            w.write_text(json.dumps(words[:1]), encoding="utf-8")
            with self.assertRaises(director.DirectorError):
                director.Director.validate(instance, plan)

    def test_auto_frame_grid_and_reordered_shared_edge_have_exact_word_owners(self):
        from interview_signals import _frames
        src = _research([("HOST", "去哪里？"), ("GUEST", "图书馆。"),
                         ("HOST", "何时？"), ("GUEST", "周末。")])
        times = (0, 0.45, 1.010, 1.60, 2.014)
        for r, a, b in zip(src["transcript"]["segments"], times, times[1:]):
            r.update(start=a, end=b)
        src["meta"]["duration_seconds"] = 3
        proposed = pd.suggest_dual_structural_options(src, target_duration_sec=2)
        original = copy.deepcopy(proposed)
        for rate in ("25", "30000/1001"):
            with self.subTest(rate=rate), tempfile.TemporaryDirectory() as directory:
                job = _job(directory, src)
                manifest = job / "source_manifest.json"
                source = json.loads(manifest.read_text())
                source["probe"]["fps_rational"] = rate
                source["words_path"] = "source-words.json"
                manifest.write_text(json.dumps(source), encoding="utf-8")
                word_path = job / source["words_path"]
                word_path.write_text(json.dumps([
                    {"word": "图书馆", "start": 0.52, "end": 0.92},
                    {"word": "何时", "start": 1.15, "end": 1.4},
                ]), encoding="utf-8")
                for oid in ("OPT_A_CHRONO_ARC", "OPT_B_TENSION_REORDER"):
                    plan = pd.draft_plan(job, {"structural_options": proposed, "selected_option_id": oid})
                    primary = p0.active_keep_segments(plan)
                    keeps = sorted(pd._span(k["spec"]) for k in primary)
                    self.assertEqual(keeps[0][1], keeps[1][0])
                    self.assertEqual(len(plan["dialogue_turns"]), 4)
                    self.assertEqual({t["text"] for t in plan["dialogue_turns"]}, {r["text"] for r in src["transcript"]["segments"]})
                    self.assertEqual(plan["draft_provenance"]["narrative_coherence"]["fail_count"], 0)
                    self.assertNotIn("QUESTION_WITHOUT_ANSWER", [
                        issue["code"] for issue in plan["draft_provenance"]["narrative_coherence"]["defects"]
                    ])
                    deletes = [pd._span(s["spec"]) for s in plan["segments"] if s["decision"] == "DELETE"]
                    self.assertEqual(pd._interval_overlap_sec(keeps, deletes), 0)
                    self.assertEqual(len(pd._merge_intervals(keeps + deletes)), 1)
                    for a, b in keeps + deletes:
                        _frames(a, Fraction(rate))
                        _frames(b, Fraction(rate))
                    for seg in primary:
                        _frames(seg["program_in_sec"], Fraction(rate))
                        _frames(seg["target_sec"], Fraction(rate))
                self.assertEqual(proposed, original)
                # 同一旧方案，关键信息仅缺半个词，不能用其他段的词表为重排共边背书。
                word_path.write_text(json.dumps([{"word": "图", "start": 0.52, "end": 0.92}]), encoding="utf-8")
                with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT.*1.010000"):
                    pd.draft_plan(job, {"structural_options": proposed, "selected_option_id": "OPT_B_TENSION_REORDER"})
                word_path.write_text(json.dumps([
                    {"word": "图书馆", "start": 0.91, "end": 1.01},
                    {"word": "何时", "start": 1.01, "end": 1.2},
                ]), encoding="utf-8")
                with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT.*1.010000"):
                    pd.draft_plan(job, {"structural_options": proposed, "selected_option_id": "OPT_A_CHRONO_ARC"})
                # 用户给定的手工原边界不套用自动整帧扩展。
                manual = pd.draft_plan(job, {
                    "story": {"one_big_question": "去哪里？", "one_big_answer": "图书馆。"},
                    "keeps": [_keep(0, 1.01, purpose="提出问题", semantic_basis="第一组问答")],
                })
                self.assertEqual(manual["total_target_sec"], 1.01)


if __name__ == "__main__":
    unittest.main()
