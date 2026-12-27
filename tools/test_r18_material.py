"""Material preview tests. Only synthetic metadata, never user approval."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from test_r17_preview import plan_for
import studio_preview_evidence as ev
import director as vd


class MaterialBinding(unittest.TestCase):
    def setUp(self):
        self.draft = plan_for([(0, 40), (80, 120)])
        self.draft.update(source_hash="a"*64, source="fixture.mp4", tracks={}, entities=[
            dict(type="SUBTITLE", start=.2, end=1, text="fixture", id="a")],
            chunk_cache=dict(render_settings=dict(fps_rational="30000/1001", width=1280, height=720)),
            draft_provenance=dict(material_preview_only=True), story=dict(full_source_understood=False))
        self.director = SimpleNamespace(is_local_test=lambda:True, m=dict(
            director_runtime=dict(thread_id="test-thread", agent_id="/root")))
        self.plan = copy.deepcopy(self.draft)
        self.plan["story"]["full_source_understood"] = True
        self.plan["draft_provenance"].pop("material_preview_only")
        self.plan["draft_provenance"]["auditioned_material"] = True
        self.facts = dict(draft_sha256="c"*64, candidate_sha256="b"*64, source_sha256="a"*64,
                          preview_report_sha256="d"*64)
        self.confirm = dict(origin="human_user", message_id="opaque-test", source_thread_id="test-thread",
            sha256="b"*64, plan_sha256="c"*64, statement=ev.MATERIAL_CHOICES[0],
            permissions=dict(scope="isolated_test",distribute=False,final_approved=False),
            observed_item=dict(type="UserMessage", id="opaque-test", content=[dict(type="text",
            text='<send_user_message_question_reply>\n'+json.dumps([dict(questionItemId="test-item",
                question="fixture "+("b"*12)+" "+("c"*12), answer=ev.MATERIAL_CHOICES[0])])+
                '\n</send_user_message_question_reply>')]))
        self.enterContext(patch.object(ev,"bound_inputs",return_value=({},self.facts)))
        self.enterContext(patch.object(ev,"attachments",return_value=(None,None,Path("draft"),None)))
        self.enterContext(patch.object(ev, "_read_preview_draft", return_value=self.draft, create=True))
        self.enterContext(patch.object(vd,"require_local_media_isolation",return_value={}))

    def bind(self):
        return ev.bind_material_preview(self.director,self.plan,Path("fixture.mp4"),Path("preview.mp4"),
                                        self.confirm,ev.MATERIAL_CHOICES[0])

    def test_only_unchanged_audition_survives_technical_annotation(self):
        info = self.bind()
        self.plan["readiness"] = {"human_material_preview":info}
        self.plan["segments"][0]["evidence"] = dict(cut_basis=dict(checked=True))
        self.plan["segments"][0]["purpose"] = "updated editorial notes"
        ev.verify_material_binding(self.director,self.plan)
        self.assertFalse(info["evidence"]["permissions"]["final_approved"])
        self.assertNotIn("approval",self.director.m)
        self.assertTrue(self.draft["draft_provenance"]["material_preview_only"])


    def test_binding_must_register_a_separate_director_digest(self):
        info = self.bind()
        self.plan["readiness"] = {"human_material_preview": info}
        self.plan["entities"][0]["text"] = "unheard change"
        info["audition"]["material_sha256"] = ev._material_digest(self.plan)
        with self.assertRaises(ValueError):
            ev.verify_material_binding(self.director, self.plan)

    def test_cannot_omit_audition_flag_or_downgrade_a_captured_event(self):
        info = self.bind()
        self.plan["readiness"] = {"human_material_preview": info}
        self.plan["draft_provenance"].clear()
        info.pop("audition")
        self.plan["entities"][0]["text"] = "unheard change"
        with self.assertRaisesRegex(vd.DirectorError, "MATERIAL_REVIEW_MISMATCH"):
            vd.Director.validate(self.director, self.plan)
        self.director.m.pop("material_audition", None)
        with self.assertRaisesRegex(vd.DirectorError, "MATERIAL_REVIEW_MISMATCH"):
            vd.Director.validate(self.director, self.plan)

    def test_authored_flag_and_immutable_job_evidence_are_both_required(self):
        self.plan["draft_provenance"].clear()
        with self.assertRaises(ValueError):
            self.bind()
        self.plan["draft_provenance"]["auditioned_material"] = True
        self.plan["readiness"] = {"human_material_preview":self.bind()}
        self.director.m.pop("material_audition", None)
        with self.assertRaises(ValueError):
            ev.verify_material_binding(self.director, self.plan)

    def test_changed_media_clock_caption_or_extra_sound_requires_new_material_check(self):
        self.plan["readiness"] = {"human_material_preview":self.bind()}
        for field, change in [
                ("source_hash","0"*64), ("tracks", dict(music=["other"])),
                ("entities",[dict(self.plan["entities"][0],text="replacement")]),
                ("segments",list(reversed(self.plan["segments"]))),
                ("segments",[dict(self.plan["segments"][0],target_sec=2)]+self.plan["segments"][1:]),
                ("chunk_cache",dict(render_settings=dict(fps_rational="25")))]:
            with self.subTest(field=field), patch.dict(self.plan,{field:change}):
                with self.assertRaises(ValueError):
                    self.bind()
                with self.assertRaises(ValueError):
                    ev.verify_material_binding(self.director,self.plan)

    def test_wrong_thread_question_hash_scope_and_machine_response_rejected(self):
        for changes in (dict(source_thread_id="wrong"), dict(sha256="d"*64), dict(plan_sha256="f"*64),
                        dict(statement="different"), dict(origin="agent"), dict(permissions=dict(
                        scope="isolated_test",distribute=False,final_approved=True)), dict(message_id="other"),
                        dict(observed_item=dict(self.confirm["observed_item"],content=[]))):
            with self.subTest(keys=changes.keys()), patch.dict(self.confirm,changes), self.assertRaises(ValueError):
                self.bind()

    def test_new_job_recognizes_partial_and_unmarked_question_replies(self):
        record = self.bind()
        record.pop("audition")
        self.director.m.pop("material_audition", None)
        record["evidence"].pop("sha256")
        record["evidence"].pop("plan_sha256")
        self.plan["readiness"] = {"human_material_preview":record}
        self.plan["draft_provenance"] = {}
        with self.assertRaisesRegex(vd.DirectorError, "MATERIAL_REVIEW_MISMATCH"):
            vd.Director.validate(self.director, self.plan)
        record["evidence"] = "existing independent listening note"
        self.assertFalse(ev.requires_material_binding(self.director,self.plan))
        self.plan["draft_provenance"].update(caption_layout={},material_preview_only=False)
        self.assertTrue(ev.requires_material_binding(self.director,self.plan))

    def test_top_level_bilingual_layout_cannot_bypass_audition_on_new_job(self):
        self.plan["caption_layout"] = "zh_above_en_v1"
        self.plan["readiness"] = {"human_material_preview": {
            "origin": "human_user", "pass": True, "evidence": "existing independent listening note"}}
        for provenance in (None, {}, {"material_preview_only": False}):
            with self.subTest(provenance=provenance):
                if provenance is None:
                    self.plan.pop("draft_provenance", None)
                else:
                    self.plan["draft_provenance"] = provenance
                self.assertTrue(ev.requires_material_binding(self.director, self.plan))
                with self.assertRaisesRegex(vd.DirectorError, "MATERIAL_REVIEW_MISMATCH"):
                    vd.Director.validate(self.director, self.plan)
        self.draft["caption_layout"] = self.plan["caption_layout"]
        self.assertFalse(ev.requires_material_binding(self.director, self.draft))

    def test_bound_bilingual_layout_is_part_of_the_audition(self):
        self.plan["caption_layout"] = self.draft["caption_layout"] = "zh_above_en_v1"
        self.plan["readiness"] = {"human_material_preview": self.bind()}
        ev.check_material_if_present(self.director, self.plan)
        self.plan.pop("caption_layout")
        with self.assertRaisesRegex(ValueError, "new audition"):
            ev.check_material_if_present(self.director, self.plan)

    def test_negative_reply_is_not_an_approval_even_if_echoed_as_expected(self):
        decline = "Fixture was missing captions."
        self.confirm["statement"] = decline
        item = self.confirm["observed_item"]["content"][0]
        item["text"] = item["text"].replace(json.dumps(ev.MATERIAL_CHOICES[0]),json.dumps(decline))
        self.assertIn(decline,item["text"])
        with self.assertRaises(ValueError):
            ev.bind_material_preview(self.director,self.plan,Path("fixture.mp4"),Path("preview.mp4"),
                                     self.confirm,decline)

    def test_draft_cannot_be_accepted_as_director_plan(self):
        with patch.dict(self.plan, draft_provenance=dict(material_preview_only=True)), self.assertRaises(ValueError):
            self.bind()
        self.director.is_local_test = lambda:False
        with self.assertRaises(ValueError):
            self.bind()

    def test_audition_style_changes_no_text_or_timing_or_legacy_header(self):
        self.plan["entities"][0]["text"]="line one\nline two"
        self.plan["draft_provenance"].pop("auditioned_material")
        old = vd.chunks.subtitle_document(Path.cwd(),self.plan)
        self.plan["draft_provenance"]["auditioned_material"]=True
        new = vd.chunks.subtitle_document(Path.cwd(),self.plan)
        self.assertEqual(old["events"],new["events"])
        self.assertIn("PlayResY: 360",old["header"])
        self.assertIn("PlayResY: 720",new["header"])
        self.assertIn("Default,Arial,36,",new["styles"][0])
        self.assertIn(new["styles"][0],new["header"])
        self.assertIn("&H00000000,",new["styles"][0])

    def test_automatic_import_is_not_claimed_as_full_reading(self):
        for origin in ("local_user_import", "existing_director_research"):
            with self.subTest(origin=origin):
                source = {"meta":{"origin":origin}}
                result = vd.research_reading_status(source)
                if origin=="local_user_import":
                    self.assertIsNone(result)
                else:
                    self.assertTrue(result)

class RenderedMaterial(unittest.TestCase):
    def test_round_before_formatting_ass_at_minute_and_hour_rollover(self):
        self.assertEqual(vd.chunks.ass_time(59.999), "0:01:00.00")
        self.assertEqual(vd.chunks.ass_time(3599.999), "1:00:00.00")
        self.assertEqual(vd.chunks.ass_time(-.01), "0:00:00.00")

    def test_sub_centisecond_traces_cannot_hide_the_next_caption(self):
        import tempfile
        from fractions import Fraction as F
        def cue(a,b,label):
            return dict(start=a,end=b,fields=["Dialogue: 0","", "", "Default","","0","0","0","",label])
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/"subtitles.ass"
            # Both the leading and trailing bleed can hide the first real subtitle in FFmpeg.
            left, right = F("50.05"), F("60.05")
            phantom=[cue(48,left+F(1,30000),"before"),cue(right-F(1,30000),63,"after")]
            mid=cue(left, left+1, "visible")
            for events in ([phantom[0],mid],[mid,phantom[1]],phantom):
                with self.subTest(count=len(events),start=events[0]["start"]):
                    out.unlink(missing_ok=True)
                    result=vd.chunks.localized_ass(dict(header="[Events]\n",events=events),left,right,out)
                    self.assertEqual(result,mid in events)
                    if result:
                        lines=out.read_text("utf-8-sig").splitlines()
                        self.assertEqual(len(lines),2)
                        self.assertTrue(lines[1].endswith(",visible"))
                    else:
                        self.assertFalse(out.exists())

    def test_true_too_short_cue_is_not_silently_removed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/"subtitles.ass"
            cue=dict(start=1,end=1.003,fields=["Dialogue: 0","", "", "Default","","0","0","0","","word"])
            with self.assertRaisesRegex(vd.chunks.ChunkCacheError,"ASS"):
                vd.chunks.localized_ass(dict(header="",events=[cue]),0,3,out)
            self.assertFalse(out.exists())

    def test_five_frame_tail_fails_before_requesting_audition(self):
        from fractions import Fraction as F
        import tempfile, studio_material_preview as p, interview_signals as signals
        runs, count = p.timeline(plan_for([(0,30),(80,110)],F(30)),F(30))
        def scan(colors):
            raw = b"".join(bytes([x])*signals.SIZE for x in colors)
            with patch.object(p,"_join_pixels",return_value=raw):
                return p.scan_joins(Path("fixture.mp4"),runs,F(30),count)
        # One full second of context around this splice.
        bad=scan([30]*25+[80]*5+[150]*30)
        self.assertEqual(bad["status"],"FAIL")
        self.assertEqual(bad["blocking"][0]["frames"],5)
        self.assertEqual(bad["blocking"][0]["start_frame"],25)
        ok=scan([30]*30+[150]*30)
        self.assertEqual(ok["status"],"PASS")
        self.assertEqual(ok["joins"],[30])
        blink=scan([30]*29+[160]+[30]*30)
        self.assertEqual(blink["blocking"][0]["code"],"SINGLE_FRAME_RETURN")
        with tempfile.TemporaryDirectory() as tmp:
            doc={"picture":{"status":"PASS"},"audio":{"audio_event_sync":{"status":"PASS"}},"join_scan":bad}
            with self.assertRaisesRegex(ValueError,"SHORT_SHOT"):
                p._check_measured(Path(tmp),doc,"draft","source")
            self.assertFalse(json.loads(next(Path(tmp).glob("preview-failure-*")).read_text("utf-8"))["human_approval"])
        with self.assertRaises(ValueError):
            scan([30]*59)

    def test_nonzero_scan_uses_global_frame_indices_and_merges_overlapping_windows(self):
        from fractions import Fraction as F
        import studio_material_preview as p, interview_signals as signals
        runs, count = p.timeline(plan_for([(0,110),(180,211),(300,440)],F(30)),F(30))
        def encode(_path,windows):
            return b"".join(bytes([20 if k<105 else 70 if k<110 else 200 if k<141 else 125])*signals.SIZE
                            for start,stop in windows for k in range(start,stop))
        with patch.object(p,"_join_pixels",side_effect=encode):
            scan=p.scan_joins(Path("fixture.mp4"),runs,F(30),count)
        self.assertEqual(scan["blocking"][0]["start_frame"],105)
        self.assertEqual(scan["blocking"][0]["joins"],[110])
        self.assertEqual(scan["windows"],[[80,171]])

    def test_merged_keeps_have_no_artificial_camera_boundary(self):
        from fractions import Fraction as F
        import studio_material_preview as p
        runs, count = p.timeline(plan_for([(0,60),(60,144)],F(30)),F(30))
        with patch.object(p,"_join_pixels",side_effect=AssertionError):
            scan=p.scan_joins(Path("fixture.mp4"),runs,F(30),count)
        self.assertEqual(scan["joins"],[])
        self.assertEqual(scan["status"],"PASS")

    def test_user_can_mark_new_turn_without_splitting_an_answer(self):
        import plan_drafter as pd
        def opts(at):
            rows=[dict(start=2*i,end=2*i+2,text=t) for i,t in enumerate((
                ">> What went wrong?",">> We couldn't get the file.",
                ">> Where was the backup?",">> We had a second copy.",
                ">> Her supervisor changed the topic.",">> A quiet day followed.",
                ">> We could finally reopen.",">> This is how it ended."))]
            return pd.suggest_dual_structural_options({"transcript":{"segments":rows}},
                target_duration_sec=9,anchor_seconds=[6.5],break_before_seconds=[at])
        doc=opts(8.)
        self.assertEqual(doc["topic_check"]["break_before_seconds"],[8.])
        for option in doc["options"]:
            self.assertEqual(next(k["out_sec"] for k in option["keeps"] if k["in_sec"]<=6<k["out_sec"]),8)
        for bad in (True,-1,8.1,float("nan"),0,2,6,16):
            with self.subTest(at=bad),self.assertRaisesRegex(pd.PlanDraftError,"INVALID_TURN_BREAK"):
                opts(bad)


class CaptionVerification(unittest.TestCase):
    def setUp(self):
        import interview_signals as sig, video_workflow as wf
        self.signals = sig
        self.plan=dict(draft_provenance={"auditioned_material":True}, entities=[
            dict(id="c1",type="SUBTITLE",text="First",start=0,end="3/5"),
            dict(id="c2",type="SUBTITLE",text="Second",start="3/5",end=2)])
        self.qa=dict(checks=dict(caption_pixels="PASS"),review_sha256="a"*64,
                     cut_continuity=dict(total_frames=50),probe=dict(fps_rational="25"),
                     caption_pixels=dict(version=1,status="PASS",media_sha256="a"*64,
                     plan_sha256=wf.sha256_json(self.plan),fps="25",total_frames=50,samples=[
                         dict(cue="c1",frame=8,core=.91,stroke=1.,status="PASS"),
                         dict(cue="c2",frame=32,core=1.,stroke=.97,status="PASS")]))

    def test_every_cue_must_have_a_distinct_current_nonempty_measurement(self):
        self.signals.verify_burned_captions(self.plan,self.qa)
        for op in (lambda q:q.pop("caption_pixels"),
                   lambda q:q["checks"].pop("caption_pixels"),
                   lambda q:q["caption_pixels"]["samples"].pop(),
                   lambda q:q["caption_pixels"]["samples"].reverse(),
                   lambda q:q["caption_pixels"].update(media_sha256="b"*64),
                   lambda q:q["caption_pixels"].update(plan_sha256="c"*64),
                   lambda q:q["caption_pixels"]["samples"][0].update(core=False),
                   lambda q:q["caption_pixels"]["samples"][1].update(stroke=.83),
                   lambda q:q["caption_pixels"]["samples"][0].update(core=float("nan"))):
            q=copy.deepcopy(self.qa)
            op(q)
            with self.assertRaisesRegex(ValueError,"CAPTION_PIXELS"):
                self.signals.verify_burned_captions(self.plan,q)
        self.plan["entities"][0]["text"]="Changed after the test"
        with self.assertRaises(ValueError):
            self.signals.verify_burned_captions(self.plan,self.qa)

    def test_unknown_stroke_or_core_is_not_a_pass(self):
        for v in (None, 2, -1, False, float("inf")):
            self.assertEqual(self.signals._caption_decision(v,1.),"UNKNOWN")
        self.assertEqual(self.signals._caption_decision(1.,.01),"FAIL")
        self.assertEqual(self.signals._caption_decision(.89,1.),"FAIL")
        self.assertEqual(self.signals._caption_decision(.9,.9),"PASS")
        self.signals.verify_burned_captions({},{})

    def test_a_cue_with_no_frame_is_never_verified_from_its_neighbor(self):
        from fractions import Fraction
        self.plan["entities"][0].update(start=.01,end=.02)
        with self.assertRaises(ValueError):
            self.signals._caption_targets(self.plan,Fraction(25),50)


class AutomaticClearanceCoverage(unittest.TestCase):
    """Fictional 25 fps interview. All source data and plans stay in memory."""

    def setUp(self):
        import plan_drafter as pd
        self.pd = pd
        self.source = dict(media_path="fiction.mp4", sha256="a" * 64,
                           probe=dict(duration=4, fps_rational="25"))
        self.frame = pd._frame_period(self.source)
        rows = [dict(start=0, end=1, text="A new pier."),
                dict(start=1, end=2.01, text="Wind."),
                dict(start=2.01, end=3.02, text="Sea bells."),
                dict(start=3.02, end=4, text="Gulls.")]
        self.words = [dict(word="Wind", start=1.2, end=1.98),
                      dict(word="Sea", start=2.10, end=2.35),
                      dict(word="bells", start=2.5, end=2.92),
                      dict(word="Gulls", start=3.06, end=3.9)]
        self.research = dict(meta=dict(duration_seconds=4), transcript=dict(segments=rows, words=self.words))
        keeps = [dict(id=k, in_sec=a, out_sec=b, purpose=k, semantic_basis=k,
                      attribution="unknown_speaker", cut_why="Change of subject.")
                 for k, a, b in [("K1", 0, 1), ("K2", 2.01, 3.02)]]
        options = [dict(option_id=oid, title=oid, narrative_thesis="The pier.",
                        story=dict(one_big_question="Where?", one_big_answer="At sea."),
                        keeps=copy.deepcopy(order)) for oid, order in [("A", keeps), ("B", keeps[::-1])]]
        self.doc = dict(options=options, recommended_option_id="A", recommendation_reason="In order.",
                        auto_structure=dict(version=1, timeline_sha256={
                            o["option_id"]: pd._geometry_digest(o) for o in options}))

    def draft(self, doc=None):
        pd = self.pd
        data = {"run.json": self.research, "source_manifest.json": self.source}
        with (patch.object(Path, "is_file", return_value=True),
              patch.object(pd, "_read_json", side_effect=lambda p: data[p.name]),
              patch.object(pd.p0, "sha256_file", return_value="b" * 64)):
            return pd.draft_plan_from_structural_options(
                Path("fiction"), doc or self.doc, selected_option_id="A", extra_brief={"generate_subtitles": False})

    def codes(self, plan):
        audit = self.pd.audit_plan_narrative(self.research, plan, frame=self.frame)
        return {issue["code"] for issue in audit["defects"]}

    def test_automatic_inward_edges_retain_every_word_and_still_need_listening(self):
        original = copy.deepcopy(self.doc)
        plan = self.draft()
        self.assertEqual(original, self.doc)
        doc = plan["structural_options"]
        for oid in ("A", "B"):
            reviews = doc["frame_alignment"][oid]["adjustments"]
            self.assertEqual([(a["frame"], a["outward_frame"]) for a in reviews], [(51, 50), (75, 76)])
            self.assertTrue(all(a["status"] == "HUMAN_LISTENING_REQUIRED" for a in reviews))
            audit = doc["coherence_audits"][oid]
            self.assertEqual(audit["fail_count"], 0)
            self.assertIn([2.01, 3.02], [r["source_range_sec"] for r in audit["relisten_ranges"]])
        self.assertEqual(plan["draft_provenance"]["narrative_coherence"]["fail_count"], 0)
        self.assertNotIn("PARTIAL_TRANSCRIPT_ROW", self.codes(self.draft(doc)))

    def test_missing_changed_or_clipped_words_still_fail(self):
        plan = self.draft()
        for index in (1, 2):
            with self.subTest(index=index):
                word = self.words.pop(index)
                self.assertIn("PARTIAL_TRANSCRIPT_ROW", self.codes(plan))
                self.words.insert(index, word)
        self.words[2]["word"] = "bell"
        self.assertIn("PARTIAL_TRANSCRIPT_ROW", self.codes(plan))
        self.words[2].update(word="bells", end=3.01)
        self.assertTrue({"PARTIAL_WORD", "PARTIAL_TRANSCRIPT_ROW"} <= self.codes(plan))

    def test_stale_or_missing_automatic_evidence_is_rejected(self):
        plan = self.draft()
        for field, value in [("status", "BLOCKED"), ("fps_rational", "24"), ("adjustments", [])]:
            with self.subTest(field=field):
                bad = copy.deepcopy(plan)
                bad["structural_options"]["frame_alignment"]["A"][field] = value
                self.assertIn("PARTIAL_TRANSCRIPT_ROW", self.codes(bad))
        plan["structural_options"]["frame_alignment"]["A"]["adjustments"][1]["outward_frame"] = 77
        self.assertIn("PARTIAL_TRANSCRIPT_ROW", self.codes(plan))

    def test_hand_edits_keep_their_own_edges_and_cannot_reuse_the_old_proof(self):
        plan = self.draft()
        self.pd.p0.active_keep_segments(plan)[1]["spec"]["out_sec"] = 2.96
        self.assertIn("PARTIAL_TRANSCRIPT_ROW", self.codes(plan))
        self.doc["options"][0]["keeps"][1].update(in_sec=2.04, out_sec=3.0)
        self.doc["options"][0]["omitted_sections"] = [{"reason": "Hand edit."}]
        manual = self.draft()
        self.assertNotIn("A", manual["structural_options"]["frame_alignment"])
        self.assertEqual(self.pd.p0.active_keep_segments(manual)[1]["spec"], dict(in_sec=2.04, out_sec=3.0))
        self.assertIn("PARTIAL_TRANSCRIPT_ROW", self.codes(manual))

    def test_missing_qualifier_is_a_real_loss(self):
        plan = self.draft()
        self.research["transcript"]["segments"][2]["text"] = "Never sea bells."
        self.assertIn("NEGATION_OR_QUALIFIER_LOST", self.codes(plan))

    def test_only_the_end_moves_when_the_leading_edge_is_protected(self):
        option = self.doc["options"][0]
        option["keeps"][1]["protect"] = [[2.01, 2.05]]
        self.doc["auto_structure"]["timeline_sha256"]["A"] = self.pd._geometry_digest(option)
        plan = self.draft()
        self.assertEqual(self.pd.p0.active_keep_segments(plan)[1]["spec"], dict(in_sec=2.0, out_sec=3.0))
        self.assertNotIn("PARTIAL_TRANSCRIPT_ROW", self.codes(plan))
        self.words[2]["end"] = 3.01
        self.assertIn("PARTIAL_WORD", self.codes(plan))

    def test_unavailable_registered_words_and_changed_timeline_fail_closed(self):
        plan = self.draft()
        plan["draft_provenance"]["speech_cut_check"]["registered_words"] = True
        self.assertTrue({"PARTIAL_TRANSCRIPT_ROW", "WORD_EVIDENCE_UNAVAILABLE"} <= self.codes(plan))
        plan["draft_provenance"]["speech_cut_check"]["registered_words"] = False
        plan["structural_options"]["options"][0]["keeps"][0]["protect"] = [[0.1, 0.2]]
        self.assertIn("PARTIAL_TRANSCRIPT_ROW", self.codes(plan))


class BurnedPreview(unittest.TestCase):
    def test_caption_select_keeps_every_frame_without_a_deep_sum(self):
        import re
        import interview_signals as sig
        for n in (1, 16, 17, 94, 100, 101, 104, 256, 257, 1200):
            frames = [7 + i * 31 for i in range(n)]
            cues = [(i, str(i) + lang) for i in frames for lang in ("_EN", "_ZH")]
            expr = sig._caption_select(cues)
            self.assertEqual([int(f) for f in re.findall(r"eq\(n,(\d+)\)", expr)], frames)
            stack = [1]
            for c in re.sub(r"eq\(n,\d+\)", "x", expr):
                if c == "(":
                    stack.append(1)
                elif c == ")":
                    self.assertLessEqual(stack.pop(), 16)
                elif c == "+":
                    stack[-1] += 1
                else:
                    self.assertEqual(c, "x")
            self.assertEqual(len(stack), 1)
            self.assertLessEqual(stack[0], 16)
        with self.assertRaisesRegex(ValueError, "no sample frames"):
            sig._caption_select([])

    def test_two_line_repair_preserves_quotes_width_and_both_languages(self):
        import subtitle_guard as sg
        for text, width, join in (
            ('After the flood, the team said "Shelter!"', 22, " "),
            ("Before sunset, survivors needed hospitalization.", 18, " "),
            ("实地探访的最后一天我们一起测试了GPS。", 18, ""),
        ):
            lines = sg.reflow_subtitle_text(text, max_units_per_line=width)["lines"]
            self.assertEqual(len(lines), 2)
            self.assertEqual(join.join(lines), text)
            self.assertTrue(all(sg.display_units(row) <= width for row in lines))
            self.assertTrue(all(any(ch.isalnum() for ch in row) for row in lines))

    def test_line_wrap_keeps_both_edges_of_a_short_quote_attached(self):
        import subtitle_guard as sg
        for text in ("The old station manager said “Go” and moved.",
                     "The station manager whispered “Go” and moved.",
                     "The old station manager said (Go) and moved.",
                     "The old station manager said ‘Go’ and moved."):
            with self.subTest(text=text):
                lines = sg.reflow_subtitle_text(text)["lines"]
                self.assertEqual(len(lines), 2)
                self.assertNotIn(lines[0][-1], "“‘(")
                self.assertNotIn(lines[1][0], "”’)")
                self.assertEqual(" ".join(lines), text)
                self.assertTrue(all(sg.display_units(row) <= 18 for row in lines))

    def test_english_suffix_stays_with_word_when_wrapping_and_rejoining(self):
        import subtitle_guard as sg
        for suffix in (".", "—", "!", "?!", "…", ",”", ".)", "’"):
            text = "Every marker names a single frame" + suffix
            width = sg.display_units(text[:-len(suffix)])
            result = sg.reflow_subtitle_text(text, max_units_per_line=width)
            self.assertEqual(result["line_count"], 2)
            self.assertEqual(" ".join(result["lines"]), text)
            self.assertTrue(result["lines"][-1].endswith("frame" + suffix))
            self.assertTrue(all(sg.display_units(row) <= width for row in result["lines"]))

    def setUp(self):
        from fractions import Fraction as F
        import studio_interview_draft as entry
        import studio_material_preview as mp
        self.entry,self.mp = entry,mp
        self.p = plan_for([(0,100)],F(25))
        self.p.update(source_hash="a"*64,
            chunk_cache=dict(render_settings=dict(width=1280,height=720,fps_rational="25")),
            entities=[dict(type="SUBTITLE",id=f"SUB{i}",text=t,start=i-1,end=i)
                      for i,t in enumerate(["Try this", "again.", ">> Ready?"],1)],
            draft_provenance=dict(material_preview_only=True, subtitle_audit_summary={}))
        self.doc = entry.translation_template(self.p)
        for g,z in zip(self.doc["groups"],["再试","一次。","准备好了吗？"]):
            g["zh"]=z

    def test_burn_is_primary_and_srt_stays_available(self):
        from fractions import Fraction as F
        p=self.entry.with_translations(self.p,self.doc)
        self.assertEqual(p["segments"],self.p["segments"])
        self.assertEqual(len(self.p["entities"]),3)
        self.assertEqual([e["style"] for e in p["entities"]],["Chinese","English"]*3)
        document=vd.chunks.subtitle_document(Path.cwd(),p)
        self.assertEqual([e["fields"][0] for e in document["events"]],["Dialogue: 1","Dialogue: 0"]*3)
        self.assertIn("48,48,109,1",document["styles"][0])
        self.assertIn("48,48,38,1",document["styles"][1])
        side=self.mp.captions(p,4)
        self.assertEqual(side.count(" --> "),3)
        self.assertIn("再试\nTry this",side)
        runs,_=self.mp.timeline(p,F(25))
        with patch.object(self.mp,"_run") as run:
            self.mp._encode(Path("original.mp4"),F(25),runs,Path("preview.mp4"),Path.cwd())
        cmd=run.call_args.args[0]
        self.assertNotIn("mov_text",cmd)
        self.assertIn("ass=screen.ass",cmd[cmd.index("-filter_complex")+1])

    def test_translator_can_group_adjacent_source_lines_without_retyping(self):
        self.doc["groups"][:2]=[dict(ids=["SUB1","SUB2"],zh="再试一次。")]
        plan=self.entry.with_translations(self.p,self.doc)
        self.assertEqual([c["text"] for c in plan["entities"][:2]],["再试一次。","Try this again."])
        self.assertEqual(plan["entities"][0]["end"],2)
        self.assertEqual(plan["entities"][1]["start"],0)

    def test_translation_does_not_change_english_scope_or_turns(self):
        for op in [lambda d:d.update(source_sha256="b"*64), lambda d:d.update(cues_sha256="b"*64),
                   lambda d:d["groups"].pop(), lambda d:d["groups"].reverse(),
                   lambda d:d["groups"][0].update(original="Other"),
                   lambda d:d["groups"][1].update(zh="{\\pos(0,0)}坏"),
                   lambda d:d["groups"][0].update(zh=""),
                   lambda d:d["groups"][1].update(ids=["SUB2","SUB3"],original="again. >> Ready?")]:
            doc=copy.deepcopy(self.doc)
            op(doc)
            with self.assertRaises(ValueError):
                self.entry.with_translations(self.p,doc)

    def test_symbol_mask_failure_of_either_lane_blocks(self):
        import io, interview_signals as sig
        frame=bytes([240]*20+[0]*20)*2
        black=frame
        white=frame
        first=bytes([0]*40)+frame[40:]
        rows=sig._read_caption_masks(io.BytesIO(first+black+white),[(1,"a_EN"),(1,"a_ZH")],4,20)
        self.assertEqual(len(rows),2)
        self.assertEqual({r["cue"]:r["status"] for r in rows},{"a_EN":"PASS","a_ZH":"FAIL"})

    def test_each_lane_is_required_and_must_match(self):
        import interview_signals as sig
        from fractions import Fraction as F
        plan=self.entry.with_translations(self.p,self.doc)
        self.assertEqual(len(sig._caption_targets(plan,F(25),100)),6)
        plan["entities"][0]["end"]=.99
        with self.assertRaises(ValueError):
            sig._caption_targets(plan,F(25),100)
        plan["entities"].pop(0)
        with self.assertRaises(ValueError):
            sig._caption_targets(plan,F(25),100)

    def test_controlled_pixels_both_bright_and_dark_are_required(self):
        import io, interview_signals as sig
        expected=bytes([255]*16+[0]*16)
        for pixels,ok in [(expected,True),(bytes([255]*32),False),(bytes(32),False)]:
            rows=sig._read_caption_masks(io.BytesIO(pixels+expected+expected),[(2,"a")],4,8)
            self.assertEqual(rows[0]["status"]=="PASS",ok)
        with self.assertRaises(ValueError):
            sig._read_caption_masks(io.BytesIO(expected),[(2,"a")],4,8)
