"""Synthetic editorial and timing cases. No approval, codec or network."""
from __future__ import annotations

from copy import deepcopy
from fractions import Fraction as F
from pathlib import Path
import hashlib
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import interview_review as review
import plan_drafter as draft
import story_focus
import studio_agent as agent
import studio_agent_preview as preview
import studio_desktop as desktop
import studio_options_view as view
import studio_preview_audit as audit
import test_r20_preview_audit as samples


def source(*lines, step=15):
    pos = 0
    rows = []
    for line in lines:
        duration, text = line if isinstance(line,tuple) else (step,line)
        rows.append({"start":pos,"end":pos+duration,"text":text})
        pos += duration
    return {"meta":{"duration_seconds":pos}, "transcript":{"segments":rows}}


def propose(src, query=None, seconds=30, **kwargs):
    return draft.suggest_dual_structural_options(src, target_duration_sec=seconds, goal=query, **kwargs)


def starts(opt):
    return [float(F(str(k["in_sec"]))) for k in opt["keeps"]]


class Selection(unittest.TestCase):
    def test_one_question_and_its_echo_cannot_redirect_the_entire_interview(self):
        units = [dict(editorial=False,spoken_text=text,chapter_id=None,break_before=False,
                      start=i*12,end=i*12+12,speech_duration=12,question=i==3,has_answer=i==4,
                      causal=False,turn=False,conclusion=False)
                 for i,text in enumerate(("orchards","sunset","wheat","school friend","school friend",
                                          "mountain","river","lantern","flight"))]
        topics=story_focus.discover(units,45,draft._topic_words)
        self.assertEqual(topics[0]["phrase"],"school friend")
        self.assertFalse(topics[0]["suggested"])

    def test_complete_explanation_beats_a_callback_when_it_fits(self):
        lines=("Where do tidal pools form? Tidal pools appear here because the coast is rocky.",
               "We examined the river.", "We built a small bridge.", "Those tidal pools.")
        groups=[dict(indices=[i],start=i*32,end=i*32+seconds,duration=seconds,
                     spoken_text=text,text=text,editorial=False,needs_setup=False,chapter_id=None,
                     relevance=0,break_before=False,question=(i==0),has_answer=(i==0))
                for i,(text,seconds) in enumerate(zip(lines,(26,8,7,4)))]
        self.assertEqual(story_focus.rank([dict(g) for g in groups],"tidal pools",75,draft._topic_words),(0,))
        self.assertEqual(story_focus.rank([dict(g) for g in groups],"tidal pools",12,draft._topic_words),(3,))

    def test_auto_topic_and_two_edits_stay_in_the_same_passage(self):
        data = source("An old factory opened.", "A pilot took off.", "The fair was crowded.",
                      "A ticket cost ten dollars.", "Solar panels changed the farm.",
                      "Solar panels reduced the bills because power was scarce.",
                      "But solar panels also cast a shadow.", "Solar panels finally paid for themselves.",
                      "A spring festival began.", "We tried a different instrument.",
                      "A musician arrived.", "The crowd applauded.")
        data["meta"]["chapters"] = [["history","0:00"],["farm","1:00"],["music","2:00"]]
        doc = propose(data, "访谈剪辑", seconds=45)
        check = doc["topic_check"]
        self.assertEqual(check["auto_focus"],"solar panels")
        self.assertTrue(check["single_passage"])
        self.assertIn("solar panels",view.discovered_topics(check))
        for opt in doc["options"]:
            self.assertTrue(all(60 <= t < 120 for t in starts(opt)))
        self.assertNotIn("auto_focus",propose(data,"music",seconds=45)["topic_check"])
        self.assertNotIn("auto_focus",propose(data,seconds=45,anchor_seconds=[125])["topic_check"])

    def test_discovery_skips_repeated_narrator_copy_and_uncorroborated_headings(self):
        data = source(*(["This fragile supply chain is collapsing."]*5 +
                        ["A windmill appeared.", "We sold pears.", "It snowed.", "Where was she?",
                         "New houses opened.", "The phone rang.", "A key was missing."]))
        for row in data["transcript"]["segments"][:5]:
            row["attribution"] = "editorial_inference"
        data["meta"]["chapters"] = [["solar panels","0:00"]]
        units = draft._story_units(draft._normalize_transcript_rows(data),
                                   draft.build_deep_narrative_graph(data),[],data,None)
        self.assertEqual(story_focus.discover(units,30,draft._topic_words),[])

    def test_chinese_topic_is_extracted_without_words_from_the_project_title(self):
        data = source("春天从一场小雨开始。","他走上了一座小桥。","姐姐给我带了一把伞。","风停了。",
                      "海水淡化解决了缺水的问题。","因为海水淡化很贵，村里只能分时供水。",
                      "海水淡化的成本从哪里来？","海水淡化的电费占了一半。","最后，大伙决定铺太阳能板。",
                      "结果没想到，还省了钱。","夏天来了。","海边开满了花。")
        topics = propose(data,seconds=45)["topic_check"]["suggestions"]
        self.assertEqual(topics[0]["phrase"],"海水淡化")
        self.assertLessEqual(len(topics),3)

    def test_distinct_subjects_instead_of_unrelated_short_turns(self):
        data = source("Reefs in the shallows are disappearing.", "The coast sees more tourists than ever before.",
                      "We have to protect local rivers.", "Car sales have reached a new high.")
        doc = propose(data, "reefs and rivers")
        for opt in doc["options"]:
            self.assertEqual(set(starts(opt)), {0,30})
            self.assertEqual(doc["topic_check"]["options"][opt["option_id"]]["keyword_matches"],["reefs","rivers"])
        self.assertNotEqual(*map(starts,doc["options"]))

    def test_default_ui_title_is_not_a_goal(self):
        data = source("欢迎收看今天的访谈。","工厂设备已经停用了三年。","工人们选择重组工厂。","新的工厂利润翻番。")
        default = propose(data, "访谈剪辑")
        self.assertEqual(list(map(starts,default["options"])),list(map(starts,propose(data)["options"])))
        for row in default["topic_check"]["options"].values():
            self.assertEqual(row["absent_terms"], [])

    def test_editorial_addition_and_headings_are_not_quotes(self):
        data = source("We met several new people.", "Solar panels can go on the roof.",
                      "We decided to use metal frames.","Local projects cover costs.")
        data["transcript"]["segments"][1]["attribution"] = "editorial_inference"
        data["meta"]["chapters"] = [["solar panels","0:00"],["solar panels","0:30"]]
        doc = propose(data, "solar panels")
        for row in doc["topic_check"]["options"].values():
            self.assertTrue(row["no_goal_terms_found"])
            self.assertFalse(row["keyword_matches"])
            self.assertFalse(row["omitted_terms"])

    def test_time_budget_can_relax_heuristic_but_never_operator_mark(self):
        data = source((6,"Solar panels helped."), "The company closed an old office.",
                      "Solar projects will attract large investments.","Panels account for seven percent of sales.")
        for row in propose(data, "solar panels")["options"]:
            self.assertEqual(row["estimated_duration_sec"],30)
        for row in propose(data, "solar panels", anchor_seconds=[1])["options"]:
            self.assertIn(0,starts(row))
        with self.assertRaisesRegex(draft.PlanDraftError,"ANCHOR_BUDGET"):
            propose(data,"solar panels",anchor_seconds=[1,7,22,37])

    def test_follows_are_not_turned_into_a_cold_open(self):
        data = source("Solar panels were our only option.", "My team couldn't afford it.",
                      "We led a small company.","Our office closed after five years.")
        doc = propose(data, "solar panels")
        self.assertEqual(starts(doc["options"][0]), [0,15])
        self.assertNotEqual(starts(doc["options"][1])[0], 15)

    def test_untrusted_evidence_escaped(self):
        label = '<script>bad()</script>'
        output = view.focus_map({"basis":"SPOKEN_TRANSCRIPT_ONLY","keyword_matches":[],
            "evidence":[{"source_sec":2,"keep_id":label,"reason":label,"matched":[label],"risk":label}],
            "absent_terms":[label],"omitted_terms":[label],"review_count":1,
            "omitted_examples":[{"source_sec":3,"reason":label,"matched":[label]}]})
        self.assertNotIn(label,output)
        self.assertIn("&lt;script&gt;",output)
        self.assertIn("00:03",output)

    def test_exported_chapter_shapes_and_mixed_scripts(self):
        meta = {"meta":{"chapters":[["Intro","00:02"],["Cloud","1:04:01"]]}}
        ch = story_focus.chapters(meta)
        self.assertEqual((ch[0]["end"], ch[1]["start"]),(3841,3841))
        for value in ("1:02:61","0:02","大海",""):
            meta["meta"]["chapters"][1][1] = value
            self.assertFalse(story_focus.chapters(meta))
        self.assertIn("sensor",draft._topic_words("Sensor水位测试"))
        self.assertNotIn("r水",draft._topic_words("Sensor水位测试"))

    def test_active_topic_survives_desktop_replan_and_revise(self):
        with tempfile.TemporaryDirectory() as home:
            root = agent._workspace(Path(home)/"studio",create=True)
            req = dict(action="sample",target=40,option="A",topic="水位计")
            first = desktop.project(root,req)
            self.assertEqual(first["status"],"PROPOSALS_READY")
            revise = desktop.project(root, dict(first, action="revise",option="B",old="半米",new="半公尺"))
            final = desktop.project(root,dict(revise,action="replan",target=36,option="A"))
            for result in [first,revise,final]:
                self.assertEqual(json.loads((root/result["outputs"]["brief"]).read_bytes())["goal"],req["topic"])
                self.assertNotIn(req["topic"],json.dumps(result,ensure_ascii=False))
            with self.assertRaisesRegex(agent.Refused,"PLAN_CHANGED"):
                desktop.project(root,dict(final,action="offer",option="B",topic="其他"))
            with self.assertRaises(ValueError):
                desktop.project(root,dict(req,topic="a"*161))

    def test_new_metrics_do_not_change_a_legacy_receipt(self):
        data = source("Small rivers make big changes.", "Large forests hold water.",
                      "The mountain trail needs repairs.","The summer flood damaged the road.")
        doc = propose(data,"rivers")
        selected = doc["recommended_option_id"]
        now = agent._compare(doc,selected,False)
        old = deepcopy(doc)
        for check in old["topic_check"]["options"].values():
            check.pop("basis")
        classic = agent._compare(old,selected,False)
        for opt in now["options"]:
            for name in ("matched_term_count","omitted_term_count","context_review_count"):
                self.assertIsInstance(opt.pop(name),int)
        self.assertEqual(classic,now)

    def test_chosen_edit_binds_the_goal_and_actual_spans(self):
        first = dict(id="K1",in_sec="2",out_sec="6")
        second = dict(id="K2",in_sec="9",out_sec="11")
        data = {"goal":"雨水","structural_options":{"options":[
            dict(option_id=oid,keeps=[first,second]) for oid in preview.OPTION.values()]}}
        token = preview.edit_identity(data,"A")
        self.assertNotEqual(token,preview.edit_identity(data,"B"))
        self.assertNotEqual(token,preview.edit_identity(dict(data,goal="工厂"),"A"))
        second["out_sec"]="12"
        self.assertNotEqual(token,preview.edit_identity(data,"A"))
        second["out_sec"]="11"
        data["structural_options"]["options"][0]["keeps"].reverse()
        self.assertNotEqual(token,preview.edit_identity(data,"A"))


class Listening(unittest.TestCase):
    def test_episode_reference_is_optional_local_text_with_no_authority(self):
        import studio_episode_view as episode
        import studio_preview_view as screen
        injected = "</script><script>bad()</script>__EPISODE_SCRIPT__"
        data = dict(cues=[dict(text=injected)],checks=[],quiet_checks=0,caption_warning_count=0)
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp)/"test.html"
            with patch.object(screen,"checklist",return_value=data):
                result = screen.write_view(page,{}, {})
            html = page.read_text("utf8")
        self.assertEqual(result["items"],0)
        self.assertNotIn(injected,html)
        self.assertIn("__EPISODE_SCRIPT__",html)
        self.assertEqual(html.count(episode.SCRIPT),1)
        self.assertIn("选择完整访谈",html)
        for marker in ("innerHTML","fetch(","XMLHttpRequest","localStorage","sessionStorage",
                       "indexedDB","sendBeacon","eval(","human_approval","window.open","</script>"):
            self.assertNotIn(marker,episode.SCRIPT)
        self.assertIn("default-src 'none'",html)
        self.assertIn("tools/studio_episode_view.py",__import__("export_studio").FILES)

    def test_episode_side_by_side_only_attaches_to_real_join_markers(self):
        import studio_preview_view as screen
        runs=[dict(program_frame=0,in_frame=0,out_frame=50),dict(program_frame=50,in_frame=75,out_frame=125)]
        issue=dict(code="CUT_LEVEL_STEP",program_range_sec=[2,2],kind="sound",severity="WARN",
                   source_ranges_sec=[[0,2],[3,5]],listening_range_sec=[0,4])
        r=dict(runs=runs,technical_review=dict(total_frames=100,issues=[issue]))
        checks=screen._review_checks(r,F(25))
        self.assertEqual([x.get("join") for x in checks],[True,None])
        self.assertIn("整期",checks[0]["note"])
        self.assertEqual(checks[0]["source_gap"],[2,3])
        self.assertCountEqual(screen._listening_groups(checks,runs,F(25))[0]["members"],[0,1])

    def test_source_jump_records_no_text_without_inferring_silence(self):
        runs = [dict(program_frame=0,in_frame=0,out_frame=50),
                dict(program_frame=50,in_frame=100,out_frame=150),
                dict(program_frame=100,in_frame=25,out_frame=75)]
        rows = [dict(start=0,end=2.001,text="left"),dict(start=3.999,end=6,text="right")]
        rows.append(dict(start=2.1,end=3,text="editor's guess",raw={"attribution":"editorial_inference"}))
        gap, back = review.join_context(runs,F(25),rows)
        self.assertEqual(gap["coverage"], "NO_REGISTERED_TEXT")
        self.assertEqual((gap["source_out"], gap["next_source_in"]), (2,4))
        self.assertEqual(back["direction"], "BACKWARD")
        self.assertNotIn("coverage",back)
        import studio_preview_view as screen
        checks = screen._review_checks(dict(runs=runs,technical_review=dict(total_frames=150,issues=[])),F(25))
        self.assertEqual(checks[0]["source_gap"], [2,4])
        self.assertIsNone(checks[1]["source_gap"])
        self.assertIn("重排",checks[1]["note"])

    def test_source_jump_excerpts_are_bounded_and_exclude_editor_notes(self):
        runs = [dict(program_frame=i*25,in_frame=i*250,out_frame=i*250+25) for i in range(20)]
        rows = [dict(start=i, end=i+1, text=str(i)+"x"*160, notes="private") for i in range(200)]
        joins = review.join_context(runs,F(25),rows,limit=12)
        self.assertEqual((len(joins),joins[0]["join"],joins[-1]["join"]),(12,1,19))
        self.assertEqual(joins[0]["registered_rows"],9)
        self.assertEqual(len(joins[0]["excerpts"]),3)
        self.assertEqual(len(joins[0]["excerpts"][0]["text_excerpt"]),120)
        self.assertNotIn("private",json.dumps(joins))

    def test_bilingual_flags_are_cautions_and_cannot_borrow_another_sentence(self):
        def cues(english,chinese,pos):
            return [dict(id=str(pos)+lang,style=lang,type="SUBTITLE",start=pos,end=pos+1,text=text)
                    for lang,text in [("English",english),("Chinese",chinese)]]
        for word in ["I never agreed.","I didn't agree.","I did not approve it.","I can’t agree."]:
            plan=dict(caption_layout="zh_above_en_v1",
                      entities=cues(word,"我同意。",0)+cues("I dislike rain.","我不喜欢下雨。",1))
            issues=review._bilingual_risks(plan,[])
            self.assertEqual([x["code"] for x in issues],["TRANSLATION_NEGATION"])
            self.assertEqual(issues[0]["severity"],"WARN")
            plan["entities"][1]["text"]="我不同意。"
            self.assertFalse(review._bilingual_risks(plan,[]))
        plan=dict(caption_layout="zh_above_en_v1",
                  entities=cues("Only if", "水位下降",0)+cues("the rain stops.", "才行。",1))
        self.assertFalse(review._bilingual_risks(plan,[]))
        self.assertEqual(review._bilingual_risks(plan,[1])[0]["code"],"TRANSLATION_CONDITION")

    def test_left_and_right_signal_at_reordered_splice(self):
        fps=F(25)
        runs=[dict(program_frame=0,in_frame=75,out_frame=100),dict(program_frame=25,in_frame=25,out_frame=50)]
        def pcm(path,start,duration,rate):
            return [.5 if start in (0,3) else .25]*round(rate*duration)
        with patch("media_policy.require_isolated"),patch("t19_content_sync._decode_mono_f32_pcm",side_effect=pcm):
            trace=audit.audio_trace("source","movie",runs,fps)
        self.assertEqual(trace["join_edges"],[[8000,-6.02,-6.02,-12.04,-12.04]])
        risk=review.inspect({},runs,fps,trace,[(.2,.99)],8000)
        self.assertEqual(risk[0]["code"],"CUT_ACTIVE_AUDIO")
        mapped=audit.locate(risk[0],runs,fps,50)
        self.assertEqual(mapped["source_ranges_sec"],[[3.,4.],[1.,2.]])
        trace["join_edges"][0][0]+=1
        with self.assertRaises(ValueError):
            review.inspect({},runs,fps,trace,[],8000)

    def test_level_jump_no_speech_no_claim_and_missing_samples(self):
        trace={"join_edges":[[8000,-39,-38,-12,-11]]}
        self.assertFalse(review._audio_risks(trace,[1],[],8000))
        issue=review._audio_risks(trace,[1],[(1,2)],8000)
        self.assertEqual(issue[0]["code"],"CUT_LEVEL_STEP")
        trace["join_edges"][0][1]=None
        self.assertEqual(review._audio_risks(trace,[1],[],8000)[0]["severity"],"UNKNOWN")
        with self.assertRaises(ValueError):
            review._audio_risks({},[1],[],8000)

    def test_dependency_on_the_other_side_of_a_cut(self):
        script=dict(dialogue_turns=[dict(start=0,end=.95,text="I could do that only if"),
                                    dict(start=1.1,end=2,text="所以才要记住。")])
        issues=review._speech_risks(script,[1],F(30))
        self.assertEqual([i["code"] for i in issues],["CUT_OPEN_CLAUSE","CUT_NEEDS_SETUP"])

    def test_old_evidence_remains_readable_without_upgrade(self):
        plan=samples.fixture_plan()
        report=samples.fixture_report(plan)
        report["preview_version"]=audit.LEGACY
        report["technical_review"]=audit.build(plan,report)
        audit.verify(plan,report)
        self.assertFalse(report["technical_review"]["final"])
        report["measurements"]["audio_trace"]["join_edges"]=[]
        with self.assertRaisesRegex(ValueError,"降级"):
            audit.build(plan,report)


if __name__=="__main__":
    unittest.main()
