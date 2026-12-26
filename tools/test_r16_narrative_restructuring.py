"""R16 长访谈深层内容图谱、7 类连贯性缺陷审计与双结构重构测试（公开安全，零外部媒体依赖）。"""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
DIRECTOR = ROOT / "modules/video-director-agent"
for _p in (TOOLS, DIRECTOR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import director as vd
import plan_drafter as pd
import studio_workbench_export as swe
import video_workflow as p0


def _zh_multispeaker_research() -> dict:
    return {
        "schema_version": 1,
        "meta": {
            "source_url": "local://sha256/" + hashlib.sha256(b"zh-multi").hexdigest(),
            "title": "为什么还要做慢工程",
            "duration_seconds": 54.0,
            "chapters": [{"start": 0, "end": 26, "title": "缘起与代价"}, {"start": 26, "end": 54, "title": "转折与结语"}],
        },
        "analysis": {
            "overview": "完整中文多说话人访谈，包含提问、因果、转折、反例限定与结论。",
            "coverage": [{"start": 0.0, "end": 54.0, "summary": "全片覆盖"}],
        },
        "transcript": {
            "language": "zh",
            "segments": [
                {"start": 0.0, "end": 5.0, "speaker": "INTERVIEWER", "text": "你为什么在大家都追求极速出片的时代还坚持做本地审核工具？"},
                {"start": 5.0, "end": 12.0, "speaker": "GUEST", "text": "因为我见过太多创作者被黑盒流程坑惨，所以第一天就决定把证据摆在明面上。"},
                {"start": 12.0, "end": 18.0, "speaker": "GUEST", "text": "这个决定让前三个月交付慢了一半，团队一度怀疑是否值得。"},
                {"start": 18.0, "end": 25.0, "speaker": "GUEST", "text": "但是直到一次真实长访谈返工，我们才发现只重渲单块省下四小时，彻底推倒重来了旧架构。"},
                {"start": 25.0, "end": 31.0, "speaker": "GUEST", "text": "并不是说自动化越多越好，相反如果不保留人工看听门槛，系统反而更危险。"},
                {"start": 31.0, "end": 37.0, "speaker": "INTERVIEWER", "text": "那你觉得未来还会坚持这条路线吗？"},
                {"start": 37.0, "end": 44.0, "speaker": "GUEST", "text": "是的，因为创作者真正稀缺的不是速度，而是能放心地对每一帧负责。"},
                {"start": 44.0, "end": 54.0, "speaker": "GUEST", "text": "归根结底，真正重要的工具观是把时间还给内容本身，而不是让创作者替黑盒收拾烂摊子。"},
            ],
        },
    }


def _en_qa_research() -> dict:
    return {
        "schema_version": 1,
        "meta": {
            "source_url": "local://sha256/" + hashlib.sha256(b"en-qa").hexdigest(),
            "title": "Why Local First Matters",
            "duration_seconds": 36.0,
        },
        "analysis": {"overview": "English Q&A interview.", "coverage": [{"start": 0.0, "end": 36.0, "summary": "full"}]},
        "transcript": {
            "language": "en",
            "segments": [
                {"start": 0.0, "end": 6.0, "speaker": "Interviewer", "text": "Why did you abandon the cloud pipeline after two years?"},
                {"start": 6.0, "end": 13.0, "speaker": "Guest", "text": "Because creators could not audit why a cut happened, so trust broke down."},
                {"start": 13.0, "end": 20.0, "speaker": "Guest", "text": "However, once we rebuilt locally, every frame became verifiable on disk."},
                {"start": 20.0, "end": 27.0, "speaker": "Guest", "text": "Not that speed does not matter, it just never comes before honesty."},
                {"start": 27.0, "end": 36.0, "speaker": "Guest", "text": "Ultimately, what matters is giving editors full control over every final decision."},
            ],
        },
    }


class NarrativeRestructuringTests(unittest.TestCase):
    def test_analyze_interview_narrative_preserves_legacy_14_keys(self) -> None:
        base = pd.analyze_interview_narrative(_zh_multispeaker_research())
        expected_keys = {
            "audio_heard", "chapter_count", "chapters", "long_answers", "long_pauses",
            "pivots", "questions", "schema_version", "segment_count", "source_duration_sec",
            "source_url", "transcript_only", "turn_count", "uncertain_facts",
        }
        self.assertEqual(set(base.keys()), expected_keys)

    def test_deep_graph_extracts_zh_and_en_and_never_guesses_unknown_speakers(self) -> None:
        g_zh = pd.build_deep_narrative_graph(_zh_multispeaker_research())
        self.assertEqual(g_zh["primary_guest_speaker"], "GUEST")
        self.assertGreaterEqual(len(g_zh["qa_pairs"]), 2)
        self.assertGreaterEqual(len(g_zh["causal_chains"]), 2)
        self.assertGreaterEqual(len(g_zh["turning_points"]), 1)
        self.assertGreaterEqual(len(g_zh["counterexamples"]), 1)
        self.assertGreaterEqual(len(g_zh["conclusions"]), 1)

        g_en = pd.build_deep_narrative_graph(_en_qa_research())
        self.assertEqual(g_en["primary_guest_speaker"], "Guest")
        self.assertGreaterEqual(len(g_en["qa_pairs"]), 1)
        self.assertGreaterEqual(len(g_en["turning_points"]), 1)
        self.assertGreaterEqual(len(g_en["counterexamples"]), 1)
        self.assertGreaterEqual(len(g_en["conclusions"]), 1)

        # 无 speaker 标注时严禁猜测人名
        anon = {
            "meta": {"source_url": "local://sha256/" + "1" * 64, "duration_seconds": 20.0},
            "transcript": {"segments": [
                {"start": 0.0, "end": 5.0, "text": "为什么坚持做这件事？"},
                {"start": 5.0, "end": 12.0, "text": "因为我觉得真实比速度更重要。"},
                {"start": 12.0, "end": 20.0, "text": "归根结底，作品需要自己负责。"},
            ]},
        }
        g_anon = pd.build_deep_narrative_graph(anon)
        self.assertIsNone(g_anon["primary_guest_speaker"])
        self.assertEqual(g_anon["speakers"][0]["speaker"], "UNKNOWN_SPEAKER")

    def test_all_seven_coherence_defects_and_counterexample_preservation(self) -> None:
        res = _zh_multispeaker_research()
        # 故意构造触发前 6 类缺陷 + 第 7 类结尾悬空的反例选项
        bad_opt = {
            "option_id": "BAD_OPT",
            "opening_hook": "普通切入",
            "keeps": [
                # 触发 MISSING_SETUP (略去 0-5s) + ORPHAN_ANSWER_QUESTION_CUT (略去提问)
                {"id": "K1", "in_sec": 5.0, "out_sec": 12.0, "purpose": "展开观点"},
                # 触发 DANGLING_PRONOUN_CONTEXT ("这个决定...") 需单切 12-18 且让 K1 不覆盖前文 -> 下面单独测
                # 触发 NEGATION_OR_QUALIFIER_LOST (保留 18-25s 却切掉 25-31s "并不是说...")
                {"id": "K2", "in_sec": 18.0, "out_sec": 25.0, "purpose": "讲转折"},
                # 触发 DANGLING_ENDING (停在 31-37s 提问句 "?"，省略后面回答与结论)
                {"id": "K3", "in_sec": 31.0, "out_sec": 37.0, "purpose": "收尾提问"},
            ],
        }
        aud = pd.audit_narrative_coherence(res, bad_opt)
        codes = {d["code"] for d in aud["defects"]}
        self.assertIn("MISSING_SETUP", codes)
        self.assertIn("ORPHAN_ANSWER_QUESTION_CUT", codes)
        self.assertIn("NEGATION_OR_QUALIFIER_LOST", codes)
        self.assertIn("DANGLING_ENDING", codes)
        self.assertEqual(aud["status"], "FAIL")  # 反例限定被切掉必须为 FAIL
        neg = next(d for d in aud["defects"] if d["code"] == "NEGATION_OR_QUALIFIER_LOST")
        self.assertEqual(neg["restore_segment"]["start"], 25.0)
        self.assertEqual(neg["restore_segment"]["end"], 31.0)
        self.assertEqual(neg["added_seconds"], 6.0)

        # 单独验证 DANGLING_PRONOUN_CONTEXT + CAUSAL_INVERSION + REDUNDANT_ARGUMENT
        res_extra = {
            "meta": {"source_url": "local://sha256/" + "2" * 64, "duration_seconds": 40.0},
            "transcript": {"segments": [
                {"start": 0.0, "end": 5.0, "speaker": "GUEST", "text": "早期团队决定放弃黑盒自动剪辑方案。"},
                {"start": 5.0, "end": 10.0, "speaker": "GUEST", "text": "这个决定让我们多花了一整年去打磨基础架构。"},
                {"start": 10.0, "end": 18.0, "speaker": "GUEST", "text": "因为每次出错都要手工查日志，大家很痛苦。"},
                {"start": 18.0, "end": 26.0, "speaker": "GUEST", "text": "所以后来我们把每个步骤的证据哈希都做了强校验。"},
                {"start": 26.0, "end": 34.0, "speaker": "GUEST", "text": "所以后来我们把每个步骤的证据哈希都做了强校验，确保可复核。"},
            ]},
        }
        bad_opt2 = {
            "option_id": "BAD_OPT_2",
            "keeps": [
                {"id": "K1", "in_sec": 18.0, "out_sec": 26.0, "purpose": "讲结果", "cut_why": "直接切入"},
                {"id": "K2", "in_sec": 5.0, "out_sec": 10.0, "purpose": "指代句", "cut_why": "顺接"},
                {"id": "K3", "in_sec": 26.0, "out_sec": 34.0, "purpose": "重复强调", "cut_why": "顺接"},
            ],
        }
        aud2 = pd.audit_narrative_coherence(res_extra, bad_opt2)
        codes2 = {d["code"] for d in aud2["defects"]}
        self.assertIn("DANGLING_PRONOUN_CONTEXT", codes2)
        self.assertIn("CAUSAL_INVERSION", codes2)
        self.assertIn("REDUNDANT_ARGUMENT", codes2)

        # 正常对照：保留原声反例（18-31s）+ 提问（0-5s）+ 结论（44-54s）后，不应再报反例丢失或悬空结尾
        good_opt = {
            "option_id": "GOOD_OPT",
            "keeps": [
                {"id": "K1", "in_sec": 0.0, "out_sec": 12.0, "purpose": "立题与原因"},
                {"id": "K2", "in_sec": 18.0, "out_sec": 31.0, "purpose": "转折与反例限定完整保留"},
                {"id": "K3", "in_sec": 44.0, "out_sec": 54.0, "purpose": "观点收束"},
            ],
        }
        aud_good = pd.audit_narrative_coherence(res, good_opt)
        self.assertEqual(aud_good["fail_count"], 0)
        self.assertNotIn("NEGATION_OR_QUALIFIER_LOST", {d["code"] for d in aud_good["defects"]})
        self.assertNotIn("DANGLING_ENDING", {d["code"] for d in aud_good["defects"]})

    def test_suggest_dual_structural_options_distinct_and_materializable_to_workbench(self) -> None:
        res = _zh_multispeaker_research()
        dual = pd.suggest_dual_structural_options(res, target_duration_sec=30.0)
        self.assertEqual(len(dual["options"]), 2)
        self.assertTrue(dual["structural_difference"]["order_differs"] or dual["structural_difference"]["source_overlap_jaccard"] < 0.85)
        self.assertIn("coherence_audits", dual)
        self.assertIn("option_comparison", dual)
        self.assertIn("deep_narrative_graph", dual)

        # 缺证据/过短转录必须明确拒绝，不得臆造双方案
        with self.assertRaises(pd.PlanDraftError):
            pd.suggest_dual_structural_options({"meta": {"duration_seconds": 5.0}, "transcript": {"segments": [{"start": 0, "end": 5, "text": "只有一句"}]}})

        # 物化进真实 Director Job 并确认工作台快照暴露 narrative_coherence
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs_root = root / "jobs"
            job = vd.intake(
                res["meta"]["source_url"],
                jobs=jobs_root,
                selection={"subject": "受访者", "topic": "慢工程", "intent": "new"},
                strict_selection=True,
            )
            rpath = root / "r.json"
            vd.write(rpath, res)
            with vd.lock(job):
                d = vd.Director(job)
                d.m["test_only"] = True
                d.save()
                d.research(str(rpath))
                vd.write(job / "source_manifest.json", {
                    "schema_version": 1,
                    "sha256": res["meta"]["source_url"].split("/")[-1],
                    "media_path": str(job / "sources/placeholder.mp4"),
                    "path": str(job / "sources/placeholder.mp4"),
                    "probe": {"duration": 54.0, "width": 1280, "height": 720, "fps": 24.0},
                })
                plan = pd.draft_plan_from_structural_options(job, dual, selected_option_id=dual["recommended_option_id"])
                vd.write(job / p0.PLAN_NAME, plan)
            snap = swe.build_job_snapshot(job, static_bundle=True)
            self.assertIsInstance(snap.get("narrative_coherence"), dict)
            self.assertEqual(snap["narrative_coherence"]["graph_summary"]["primary_guest_speaker"], "GUEST")


if __name__ == "__main__":
    unittest.main()
