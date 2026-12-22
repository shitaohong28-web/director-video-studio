"""R14 Batch 1 tests: long-interview full-transcript narrative analysis, dual distinct
structural options, attribution separation, single-option materialization, and cut trace.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "tools", ROOT / "modules/video-director-agent", ROOT / "modules/video-reviewer-agent"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import plan_drafter as pd
import subtitle_guard as sg
import video_workflow as p0


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class R14LongInterviewNarrativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.job = self.root / "job"
        src = self.root / "interview.mp4"
        src.write_bytes(b"synthetic-interview-source")
        self.research = {
            "meta": {
                "source_url": "local://synthetic/interview",
                "duration_seconds": 300.0,
                "chapters": [
                    {"start": 0, "end": 80, "title": "起：压力与退缩"},
                    {"start": 80, "end": 190, "title": "承：关键冲突与代价"},
                    {"start": 190, "end": 300, "title": "转合：自我重构与回答"},
                ],
            },
            "transcript": {
                "segments": [
                    {"start": 0.0, "end": 6.0, "speaker": "INTERVIEWER", "text": ">> 你当时为什么决定暂停巡演？"},
                    {"start": 6.5, "end": 22.0, "speaker": "GUEST", "text": "那段时间我每天都在失眠，但是舞台灯亮起时我必须微笑。"},
                    {"start": 25.0, "end": 55.0, "speaker": "GUEST", "text": "我以为停下来会失去一切，其实停下来才听见自己的呼吸。"},
                    {"start": 82.0, "end": 92.0, "speaker": "INTERVIEWER", "text": ">> 可是外界把你当成符号，这件事的代价是什么？"},
                    {"start": 92.5, "end": 135.0, "speaker": "GUEST", "text": "连和家人吃顿饭都变成公开表演，不过我后来明白这不是他们的错。"},
                    {"start": 140.0, "end": 182.0, "text": ">> 她提到的那种孤独并非一时情绪，而是长期角色撕裂的结果。"},
                    {"start": 195.0, "end": 245.0, "speaker": "GUEST", "text": "只有当我重新坐回钢琴前，我才意识到作品是我自己而不是面具。"},
                    {"start": 248.0, "end": 288.0, "speaker": "GUEST", "text": "所以现在我不再逃避那个名字，因为那是真实活过的证据。"},
                ]
            },
        }
        _write(self.job / "research/run.json", self.research)
        _write(self.job / "source_manifest.json", {
            "media_path": str(src),
            "sha256": p0.sha256_file(src),
            "probe": {"duration": 300.0, "fps": 24, "has_audio": True},
        })

    def _option_a(self) -> dict:
        return {
            "option_id": "OPT_A_ARC",
            "title": "时间弧线版：从失眠停摆到重新坐回钢琴前",
            "narrative_thesis": "沿着真实心理变化顺序展开，保留长回答与转折。",
            "story": {
                "one_big_question": "当名声把人困进角色里，她如何重新找回自己？",
                "one_big_answer": "通过承认停摆的恐惧，在钢琴与作品里把名字接回自己身上。",
            },
            "keeps": [
                {
                    "id": "K1", "in_sec": 0.0, "out_sec": 55.0,
                    "attribution": "interviewee_quote",
                    "purpose": "建立停摆背景与第一次心理转折",
                    "semantic_basis": "问答完整保留，包含'但是'与'其实'核心转折",
                },
                {
                    "id": "K2", "in_sec": 82.0, "out_sec": 135.0,
                    "attribution": "interviewee_quote",
                    "purpose": "呈现符号化代价与对家人的愧疚",
                    "semantic_basis": "保留记者发问与受访者长回答",
                    "cut_why": "前段完成停摆自述后切入记者追问代价，推进矛盾升级",
                },
                {
                    "id": "K3", "in_sec": 195.0, "out_sec": 288.0,
                    "attribution": "interviewee_quote",
                    "purpose": "以钢琴与接纳本名收束全篇论证",
                    "semantic_basis": "完整保留'只有'和'所以'收束句",
                    "cut_why": "省略记者旁白解读，直接由受访者本人给出转变答案",
                },
            ],
            "deletes": [
                {"id": "D1", "in_sec": 140.0, "out_sec": 182.0, "reason": "记者解说段与受访者自述重复，本方案保留受访者第一人称主体"},
            ],
            "omitted_sections": [
                {"range": [140.0, 182.0], "reason": "省去记者二次解读，突出人物原声主线"},
            ],
        }

    def _option_b(self) -> dict:
        return {
            "option_id": "OPT_B_CONTRAST",
            "title": "倒叙对照版：从公共符号代价切入再回望创作初心",
            "narrative_thesis": "先抛出公众符号撕裂的冲突，再回溯停摆与自我接纳。",
            "story": {
                "one_big_question": "公众符号是如何吞噬真实生活的，创作者还能夺回主导权吗？",
                "one_big_answer": "当创作者停止把作品当成取悦他人的面具，符号才重新归属本人。",
            },
            "keeps": [
                {
                    "id": "K1", "in_sec": 82.0, "out_sec": 182.0,
                    "attribution": "interviewer_commentary",
                    "purpose": "开篇直击公共符号与角色撕裂冲突",
                    "semantic_basis": "含受访者原话与记者归纳解读",
                },
                {
                    "id": "K2", "in_sec": 195.0, "out_sec": 288.0,
                    "attribution": "interviewee_quote",
                    "purpose": "以重新坐回钢琴前作为回应与和解",
                    "semantic_basis": "保留受访者完整自我重构原话",
                    "cut_why": "从记者外部观察切回受访者第一人称回应，形成内外视角对照",
                },
            ],
            "deletes": [
                {"id": "D1", "in_sec": 0.0, "out_sec": 55.0, "reason": "本方案采用冲突前置结构，省略开场巡演背景铺垫"},
            ],
            "omitted_sections": [
                {"range": [0.0, 55.0], "reason": "跳过前期失眠铺垫，直接以公共符号代价开题"},
            ],
        }

    def test_single_and_bilingual_subtitles_reach_the_reviewer(self):
        import director as vd
        from unittest.mock import patch
        d = vd.Director.__new__(vd.Director)
        d.job = self.job
        doc = {"events": [
            dict(entity_id=k, start=0, end=1, fields=[v])
            for k,v in [("SUB1","第一句"),("B_ZH","双语"),("B_EN","Bilingual")]]}
        with patch.object(vd.chunks, "subtitle_document", return_value=doc), \
             patch.object(vd.chunks, "timeline_duration", return_value=1), \
             patch.object(vd.chunks, "localized_ass"):
            d.export_subtitles({})
        rows = vd.read(self.job / "subtitles/semantic-pairs.json")
        self.assertEqual(len(rows), 2)
        self.assertEqual([r.get("text") for r in rows if r["id"]=="SUB1"], ["第一句"])
        self.assertEqual(rows[0]["en"], "Bilingual")

    def test_cut_audit_blocks_middle_of_word_but_allows_continuous_keep(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        seg = dict(id="a", decision="KEEP", program_in_sec=0, spec=dict(in_sec=0, out_sec="51/5"),
                   protect=[["1/2","3/4"]])
        plan = {"segments":[seg]}
        self.job.mkdir(exist_ok=True)
        words = [{"word":"hello","start":10.0,"end":10.4}]
        with patch.object(p0, "require_write"), patch.object(p0, "load_master", return_value=plan), \
             patch.object(p0, "load_state", return_value={"status":"PLANNING"}), \
             patch.object(p0, "source_from_plan", return_value=self.job/"fixture"), \
             patch.object(p0, "_plan_word_groups", return_value=(None,None,{None:words})), \
             patch.object(p0, "video_fps", return_value=30), \
             patch.object(p0, "boundary_audio_metrics", return_value={"silence":True}):
            args = SimpleNamespace(project=str(self.job))
            self.assertEqual(p0.command_audit_cuts(args)["cut_checks"], 1)
            plan["segments"].append(dict(id="b", decision="KEEP", program_in_sec="51/5",
                                         spec=dict(in_sec="51/5", out_sec=12)))
            self.assertEqual(p0.command_audit_cuts(args)["cut_checks"], 0)
            plan["segments"][1]["source"]="other"
            self.assertEqual(p0.command_audit_cuts(args)["cut_checks"], 2)

    def test_recut_shifts_later_turns_and_rejects_stale_dialogue(self):
        import copy
        plan = dict(segments=[dict(id="a",decision="KEEP",program_in_sec=0,target_sec=5,spec=dict(in_sec=0,out_sec=5)),
                              dict(id="b",decision="KEEP",program_in_sec=5,target_sec=3,spec=dict(in_sec=9,out_sec=12))],
                    dialogue_turns=[dict(id="one",start=0,end=3,text="前句"),dict(id="two",start=5,end=8,text="后句")],
                    entities=[dict(id="SUB2",type="SUBTITLE",text="后句",start=5,end=8)],total_target_sec=8)
        patch = dict(op="update_cut_boundary",segment_id="a",new_end=4)
        p0.apply_patch_to_plan(plan,patch)
        self.assertEqual(plan["dialogue_turns"][1]["start"],plan["entities"][0]["start"])
        self.assertEqual(p0.parse_rational(plan["dialogue_turns"][1]["end"]),7)
        saved=copy.deepcopy(plan)
        with self.assertRaisesRegex(p0.WorkflowError,"DIALOGUE_REALIGN_REQUIRED"):
            p0.apply_patch_to_plan(plan,{**patch,"new_end":2})
        self.assertEqual(plan,saved)
        plan["dialogue_turns"][1]["end"]=8
        self.assertIn("DIALOGUE_OUTSIDE_PROGRAM",{r["code"] for r in sg.audit_chinese_dialogue(plan)["errors"]})

    def test_analyze_narrative_preserves_unknown_speakers_and_detects_pivots_and_pauses(self):
        ana = pd.analyze_interview_narrative(self.research)
        self.assertTrue(ana["transcript_only"])
        self.assertFalse(ana["audio_heard"])
        self.assertGreaterEqual(len(ana["questions"]), 2)
        self.assertGreaterEqual(len(ana["pivots"]), 3)
        self.assertGreaterEqual(len(ana["long_pauses"]), 2)
        self.assertGreaterEqual(len(ana["long_answers"]), 3)
        self.assertTrue(any("UNKNOWN_SPEAKER" in note for note in ana["uncertain_facts"]))

    def test_dual_options_materializes_only_selected_option_and_traces_cut_why(self):
        dual = pd.build_dual_structural_options(
            self.research,
            self._option_a(),
            self._option_b(),
            recommended_option_id="OPT_A_ARC",
            recommendation_reason="方案 A 保持人物第一人称心理弧线完整，转折最自然。",
        )
        self.assertLess(dual["structural_difference"]["source_overlap_jaccard"], 0.85)
        plan = pd.draft_plan_from_structural_options(self.job, dual)
        self.assertEqual(plan["story"]["selected_option_id"], "OPT_A_ARC")
        self.assertEqual(plan["structural_options"]["rendered_options"], ["OPT_A_ARC"])
        self.assertEqual(plan["structural_options"]["unrendered_alternatives"], ["OPT_B_CONTRAST"])
        keeps = [s for s in plan["segments"] if s.get("decision") == "KEEP"]
        self.assertEqual(len(keeps), 3)
        self.assertEqual(keeps[1]["cut_why"], "前段完成停摆自述后切入记者追问代价，推进矛盾升级")
        tr = pd.trace_program_cuts(self.job, plan, fps=24)
        self.assertEqual(tr["cut_count"], 2)
        self.assertEqual(tr["cuts"][0]["to_segment"]["cut_why"], keeps[1]["cut_why"])
        self.assertEqual(tr["cuts"][0]["to_segment"]["attribution"], "interviewee_quote")

    def test_draft_entry_rechecks_dual_options_against_current_transcript(self):
        options = {
            "options": [self._option_a(), self._option_b()],
            "recommended_option_id": "OPT_A_ARC", "recommendation_reason": "保留长回答。",
            "narrative_analysis": {"audio_heard": True},
        }
        brief = {"structural_options": options, "selected_option_id": "OPT_B_CONTRAST"}
        plan = pd.draft_plan(self.job, brief)
        self.assertEqual(plan["workflow"]["content_profile"], "interview")
        self.assertEqual(plan["story"]["selected_option_id"], "OPT_B_CONTRAST")
        self.assertEqual(plan["structural_options"]["rendered_options"], ["OPT_B_CONTRAST"])
        self.assertFalse(plan["structural_options"]["narrative_analysis"]["audio_heard"])
        self.assertEqual(plan["structural_options"]["narrative_analysis"]["segment_count"], 8)
        self.assertEqual(len(p0.active_keep_segments(plan)), 2)
        self.assertEqual(plan["dialogue_turns"][0]["start"], 0)
        self.assertEqual(plan["dialogue_turns"][0]["speaker"], "INTERVIEWER")
        self.assertEqual(plan["dialogue_turns"][2]["speaker"], "UNKNOWN_SPEAKER")
        self.assertEqual(plan["draft_provenance"]["dialogue_audit"]["mix_audit"]["status"], "UNKNOWN")
        options["options"][0]["keeps"][1].pop("cut_why")
        with self.assertRaisesRegex(pd.PlanDraftError, "STRUCTURAL_MISSING_CUT_WHY"):
            pd.draft_plan(self.job, brief)

    def test_outward_ntsc_alignment_never_trims_speech(self):
        start, end = map(p0.parse_rational, pd.outward_frame_range("98.84", "102.92"))
        rate = p0.parse_rational("30000/1001")
        self.assertEqual((start * rate).denominator, 1)
        self.assertEqual((end * rate).denominator, 1)
        self.assertTrue(start <= p0.parse_rational("98.84") < start + 1 / rate)
        self.assertTrue(end - 1 / rate < p0.parse_rational("102.92") <= end)
        self.assertEqual(pd.outward_frame_range(start, end), [str(start), str(end)])

    def test_contiguous_keeps_preserve_single_full_caption_and_turn_across_100(self):
        self.research["transcript"]["segments"] = [
            {"start": 98.84, "end": 102.92, "text": "但是真相在后面。", "speaker": "GUEST"},
        ]
        _write(self.job / "research/run.json", self.research)
        brief = self._option_a()
        brief.pop("deletes")
        brief["keeps"] = [dict(k, in_sec=s, out_sec=e)
                          for k, (s, e) in zip(brief["keeps"], [(57, 100), (100, 101), (101, 115)])]
        plan = pd.draft_plan(self.job, brief)
        for rows in [plan["entities"], plan["dialogue_turns"]]:
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["start"], rows[0]["end"]), (41.84, 45.92))
        self.assertEqual(plan["segments"][1]["protect"], [[100, 101]])
        self.assertEqual(plan["segments"][2]["protect"], [[101, 102.92]])
        audit = sg.audit_subtitles(self.job, plan)
        self.assertNotIn("SUBTITLE_CROSSES_CUT_BOUNDARY", [w["code"] for w in audit["warnings"]])
        plan["segments"][1]["spec"]["in_sec"] = 100.1
        with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT"):
            pd.check_speech_cuts(self.job, plan)

    def test_exact_frame_tolerance_is_flagged_and_does_not_include_next_sentence(self):
        source = self.job / "source_manifest.json"
        doc = json.loads(source.read_text(encoding="utf-8"))
        doc["probe"]["fps_rational"] = "30000/1001"
        _write(source, doc)
        self.research["transcript"] = {
            "segments": [
                {"start": 77, "end": 80.32, "text": "上句。"},
                {"start": 80.32, "end": 186.92, "text": "完整回答。"},
                {"start": 186.92, "end": 189, "text": "下句。"},
            ],
            "words": [{"start": 80.22, "end": 80.32, "word": "."},
                      {"start": 186.92, "end": 188, "word": "[MUSIC]"}],
        }
        _write(self.job / "research/run.json", self.research)
        brief = self._option_a()
        brief["deletes"] = []
        a, b = pd.outward_frame_range("80.32", "186.92")
        brief["keeps"] = [dict(brief["keeps"][0], in_sec=a, out_sec=b)]
        plan = pd.draft_plan(self.job, brief)
        self.assertEqual([e["text"] for e in plan["entities"]], ["完整回答。"])
        self.assertEqual(plan["segments"][0]["original_quote"], "完整回答。")
        self.assertEqual(p0.parse_rational(plan["segments"][0]["target_sec"]), p0.parse_rational(b) - p0.parse_rational(a))
        self.assertEqual(len(plan["draft_provenance"]["speech_cut_check"]["frame_edge_reviews"]), 2)
        brief["keeps"][0]["in_sec"] = 80.31
        with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT"):
            pd.draft_plan(self.job, brief)
        brief["keeps"][0]["in_sec"] = a
        self.research["transcript"]["words"][0]["word"] = "time"
        _write(self.job / "research/run.json", self.research)
        with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT"):
            pd.draft_plan(self.job, brief)

    def test_discontinuous_cuts_reject_split_sentence_and_word_including_182_311(self):
        source = self.job / "source_manifest.json"
        doc = json.loads(source.read_text(encoding="utf-8"))
        doc["probe"]["duration"] = 400
        doc["words_path"] = str(self.job / "words.json")
        _write(source, doc)
        _write(self.job / "words.json", [{"start": 310.9, "end": 311.2, "word": "断词"}])
        self.research["transcript"]["segments"] = [
            {"start": 181.7, "end": 183.0, "text": "没有说完。"},
            {"start": 240, "end": 311, "text": "后半句。"},
        ]
        _write(self.job / "research/run.json", self.research)
        brief = self._option_a()
        brief["keeps"] = [dict(brief["keeps"][0], in_sec=181, out_sec=182)]
        brief["deletes"] = []
        with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT.*182"):
            pd.draft_plan(self.job, brief)
        brief["keeps"][0].update(in_sec=240, out_sec=311)
        with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT.*311"):
            pd.draft_plan(self.job, brief)
        brief["keeps"][0].update(out_sec=312)
        brief["deletes"] = [{"in_sec": 182, "out_sec": 240, "reason": "删去开场"}]
        with self.assertRaisesRegex(pd.PlanDraftError, "DRAFT_UNSAFE_SPEECH_CUT.*182"):
            pd.draft_plan(self.job, brief)

    def test_dialogue_entry_rejects_guessed_names_and_partial_mix_never_passes(self):
        plan = {"dialogue_turns": [
            {"start": 0, "end": 3, "speaker": "主持人甲"},
            {"start": 1, "end": 2, "speaker": "GUEST", "asr_confidence": 0.46},
        ]}
        audit = sg.audit_subtitles(None, plan)
        self.assertIn("UNVERIFIED_SPEAKER_NAME_GUESSED", [e["code"] for e in audit["errors"]])
        self.assertIn("OVERLAPPING_SPEECH", [w["code"] for w in audit["warnings"]])
        self.assertIn("LOW_CONFIDENCE_HOMOPHONE", [w["code"] for w in audit["warnings"]])
        for mix in ({"foo": "bar"}, {"dialogue_lufs": -12}, {"bgm_lufs": -28},
                    {"dialogue_lufs": False, "bgm_lufs": -31},
                    {"dialogue_lufs": -15, "bgm_lufs": float("nan")},
                    {"dialogue_lufs": -15, "bgm_lufs": -30, "narration_overlaps_dialogue": True}):
            with self.subTest(mix=mix):
                self.assertEqual(sg.audit_dialogue_mix({}, mix)["status"], "UNKNOWN")
                self.assertNotEqual(sg.audit_chinese_dialogue({}, audio_mix=mix)["status"], "PASS")
        complete = {"dialogue_lufs": -15, "bgm_lufs": -30}
        self.assertEqual(sg.audit_dialogue_mix({}, complete)["status"], "PASS")
        with_narration = {"entities": [{"type": "NARRATION"}]}
        self.assertEqual(sg.audit_dialogue_mix(with_narration, complete)["status"], "UNKNOWN")
        self.assertEqual(sg.audit_subtitles(None, {})["error_count"], 0)

    def test_rejects_non_distinct_duplicate_options_missing_attribution_or_narration_dominance(self):
        opt_a = self._option_a()
        opt_clone = json.loads(json.dumps(opt_a))
        opt_clone["option_id"] = "OPT_B_CLONE"
        with self.assertRaisesRegex(pd.PlanDraftError, "STRUCTURAL_OPTIONS_NOT_DISTINCT"):
            pd.build_dual_structural_options(
                self.research, opt_a, opt_clone,
                recommended_option_id="OPT_A_ARC",
                recommendation_reason="test",
            )

        bad_attr = self._option_b()
        bad_attr["keeps"][0]["attribution"] = "unknown_guess"
        with self.assertRaisesRegex(pd.PlanDraftError, "STRUCTURAL_MISSING_ATTRIBUTION"):
            pd.build_dual_structural_options(
                self.research, opt_a, bad_attr,
                recommended_option_id="OPT_A_ARC",
                recommendation_reason="test",
            )

        bad_nar = self._option_b()
        bad_nar["narrations"] = [{"id": "N1", "start": 0.0, "end": 120.0, "text": "过长旁白"}]
        with self.assertRaisesRegex(pd.PlanDraftError, "STRUCTURAL_NARRATION_DOMINATES"):
            pd.build_dual_structural_options(
                self.research, opt_a, bad_nar,
                recommended_option_id="OPT_A_ARC",
                recommendation_reason="test",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
