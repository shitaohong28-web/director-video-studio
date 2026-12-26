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


class NarrativeRegression(unittest.TestCase):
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
