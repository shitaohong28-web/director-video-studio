"""Synthetic observations only. No codecs, media, AppContainer or native reviewer."""
from __future__ import annotations
from copy import deepcopy
from fractions import Fraction as F
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import studio_material_preview as mp
import studio_preview_audit as audit
import studio_preview_evidence as evidence
import studio_preview_view as view
import t19_content_sync as sync
import video_workflow as wf


def fixture_plan(source_hash="a"*64, option="OPT_B_TENSION_REORDER"):
    return dict(source_hash=source_hash, total_target_sec=4, draft_provenance=dict(material_preview_only=True),
                structural_options=dict(selected_option_id=option),
                chunk_cache=dict(render_settings=dict(fps_rational="25",width=1280,height=720)),
                segments=[dict(id="K1",decision="KEEP",order=1,layer="primary",program_in_sec="0",
                               target_sec="4",spec=dict(in_sec="8",out_sec="12"))],
                entities=[dict(id="SUB1",type="SUBTITLE",start=1,end=3,text="A test.")])


def fixture_report(plan, *, movie="b"*64, draft="c"*64, srt="d"*64):
    fps=F(25)
    runs,n=mp.timeline(plan,fps)
    source=plan["source_hash"]
    grid=dict(status="PASS",rate="25",nominal_ticks_per_frame="512",mismatch_intervals=[],
              tolerance_ticks="1/2", max_abs_delta_ticks="0")
    windows=[dict(w,lag_ms=0,corr=.99) for w in mp.pcm_windows(runs,fps)]
    observations=dict(
        fps_rational="25", full_decode=True, frame_count=n,
        identity=dict(media_sha256=movie,source_sha256=source,plan_hash=wf.sha256_json(plan)),
        source_clock=dict(sha256=source,frame_count=500,grid=dict(grid)),
        preview_clock=dict(sha256=movie,frame_count=n,grid=dict(grid)),
        join_scan=dict(status="PASS",joins=[],windows=[],sampled_frames=0,
                       fps="25",frames=n,blocking=[],advisories=[]),
        subtitle_mode="burned", caption_pixels=dict(
            status="PASS",version=1,media_sha256=movie,plan_sha256=wf.sha256_json(plan),
            fps="25",total_frames=n,samples=[dict(cue="SUB1",frame=50,core=.96,stroke=.93,status="PASS")]),
        picture=dict(schema_version=1,status="PASS",total_frames=n,compared_primary_frames=n,fps="25",
                     excluded_overlay_frames=0,top_max_mae=.23, findings=[]),
        short_turns=dict(eligible=0,measured=0,items=[]),
        audio=dict(sync.summarize_segment_sync_evidence({"windows":windows}),windows=windows),
        frame_trace=audit.frame_trace(bytes([110])*audit.WIDTH*audit.HEIGHT*n,n),
        audio_trace=dict(rate=8000,step=2000,units="mono_rms_dbfs",
                         rows=[[i*2000,2000,2000,-18.2,-18.3,0] for i in range(16)]))
    return dict(preview_version=audit.VERSION,kind="material_preview",status="HUMAN_REVIEW_REQUIRED",
                video_sha256=movie,source_sha256=source,draft_sha256=draft,srt_sha256=srt,
                human_approval=False,final=False,runs=runs,measurements=observations)


class PreviewScreen(unittest.TestCase):
    def setUp(self):
        self.plan=fixture_plan()
        self.report=fixture_report(self.plan)
        self.measured=self.report["measurements"]

    def build(self):
        review=audit.build(self.plan,self.report)
        self.report["technical_review"]=review
        return review

    def test_only_scoped_checks_can_pass(self):
        review=self.build()
        self.assertEqual(review["status"],"PASS",review)
        self.assertEqual(review["join_status"],"NOT_REQUIRED")
        self.assertEqual((review["continuity_frames"],review["picture_frames"],review["audio_seconds"]),(100,100,4))
        self.assertEqual(review["dimensions"]["human_lipsync"]["status"],"HUMAN_REQUIRED")
        self.assertEqual(review["native_reviewer"],"NOT_RUN")
        self.assertEqual(review["audio_outside_sync_windows"],"UNKNOWN")
        self.assertFalse(review["final"] or review["human_approval"])
        compact=audit.verify(self.plan,json.loads(json.dumps(self.report)))
        self.assertEqual(compact["status"],"PASS")
        self.assertNotIn("sha256",str(compact))
        self.assertNotIn("issues",compact)

    def test_unknown_tail_uses_actual_interval_and_reordered_source(self):
        windows=self.measured["audio"]["windows"]
        windows[-1].update(lag_ms=None,corr=None)
        self.measured["audio"]=dict(sync.summarize_segment_sync_evidence({"windows":windows}),windows=windows)
        review=self.build()
        self.assertEqual((review["status"],review["unknown_count"]),("UNKNOWN",1))
        row=view.checklist(self.plan,self.report)["checks"][0]
        self.assertEqual((row["at"],row["window"],row["sources"]),(2.5,[1.,4.],[[9.,12.]]))
        self.assertEqual(row["kind"],"sound")
        self.assertEqual(audit.verify(self.plan,self.report)["status"],"UNKNOWN")
        self.measured["picture"]={"status":"UNKNOWN","reason":"picture_budget_exceeded","findings":[]}
        self.assertEqual(self.build()["unknown_count"],2)

    def test_failure_positions_are_reconstructed_and_do_not_echo_private_content(self):
        from studio_agent_preview import _failure_advice
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            (folder/"draft_plan.json").write_bytes(b"draft")
            draft = hashlib.sha256(b"draft").hexdigest()
            self.measured["picture"].update(status="FAIL", findings=[dict(code="SINGLE_FRAME_RETURN",
                start_frame=25, basis="private words")])
            with self.assertRaises(ValueError):
                mp._check_measured(folder, self.measured, draft, "source")
            advice = _failure_advice(folder, "source")
            self.assertIn("00:01.00", advice)
            self.assertNotIn("private", advice)
            self.assertIn("单帧", advice)
            self.assertIsNone(_failure_advice(folder, "different"))
            (folder/"draft_plan.json").write_bytes(b"changed")
            self.assertIsNone(_failure_advice(folder, "source"))

    def test_missing_caption_jump_and_bad_measurements(self):
        self.measured["caption_pixels"] = dict(status="FAIL", samples=[dict(frame=50, status="FAIL")])
        advice = audit.failure_advice(self.measured)
        self.assertIn("00:02.00", advice)
        self.assertIn("字幕", advice)
        self.measured["caption_pixels"]["samples"][0]["frame"] = -1
        self.assertIsNone(audit.failure_advice(self.measured))

    def test_missing_voice_uses_source_comparison_only(self):
        review = dict(issues=[dict(code="SOURCE_AUDIO_LOST", severity="FAIL",
                                   program_range_sec=[1.2, 2.0], detail="hidden")])
        text = audit.failure_advice(self.measured, review)
        self.assertIn("00:01.20", text)
        self.assertNotIn("hidden", text)
        self.assertIn("缺声", text)

    def test_middle_dropout_blocks_even_when_both_sync_windows_pass(self):
        def sample(path,start,duration,rate):
            self.assertEqual(start,8 if path=="source" else 0)
            samples=[.18]*round(duration*rate)
            if path=="preview":
                samples[14000:18000]=[0]*4000
            return samples
        with patch("media_policy.require_isolated"),patch.object(sync,"_decode_mono_f32_pcm",sample):
            self.measured["audio_trace"]=audit.audio_trace("source","preview",self.report["runs"],F(25))
        review=self.build()
        self.assertEqual((review["status"],review["audio_event_sync"]),("FAIL","PASS"))
        self.assertEqual(review["issues"][0]["program_range_sec"],[1.75,2.25])
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError,"SOURCE_AUDIO_LOST"):
                mp._check_measured(Path(tmp),self.measured,"draft","source",review)
            diagnostic=json.loads(next(Path(tmp).glob("preview-failure-*.json")).read_bytes())
            self.assertFalse(diagnostic["final"] or diagnostic["human_approval"])
            self.assertFalse((Path(tmp)/"material-preview").exists())
        with self.assertRaises(ValueError):
            audit.verify(self.plan,self.report)

    def test_matched_source_quiet_under_captions_is_advisory_and_gaps_unknown(self):
        for row in self.measured["audio_trace"]["rows"][4:8]:
            row[3]=row[4]=-65
        review=self.build()
        self.assertEqual(review["status"],"REVIEW_ADVISORIES")
        self.assertEqual(review["issues"][0]["code"],"QUIET_CAPTION")
        self.measured["audio_trace"]["rows"][-1][2]=1500
        review=self.build()
        self.assertEqual(review["status"],"UNKNOWN")
        self.assertEqual(review["audio_seconds"],3.9375)

    def test_black_interior_detected_away_from_all_joins(self):
        size=audit.WIDTH*audit.HEIGHT
        raw=bytes([110])*size*43+bytes(size*7)+bytes([110])*size*50
        self.measured["frame_trace"]=audit.frame_trace(raw,100)
        review=self.build()
        self.assertEqual(review["status"],"REVIEW_ADVISORIES")
        self.assertEqual(review["issues"][0]["code"],"LOW_PREVIEW_LUMA")
        self.assertEqual(review["issues"][0]["program_range_sec"],[1.72,2.0])
        with self.assertRaises(ValueError):
            audit.frame_trace(raw[:-1],100)

    def test_ranges_crossing_reordered_cut_are_not_invented_as_one_source(self):
        runs=[dict(program_frame=0,in_frame=300,out_frame=350),
              dict(program_frame=50,in_frame=75,out_frame=125)]
        item=audit.locate(dict(program_range_sec=[2,2]),runs,F(25),100)
        self.assertEqual(item["source_ranges_sec"],[[12.5,14.0],[3.0,4.5]])
        self.assertEqual(item["listening_range_sec"],[.5,3.5])

    def test_low_confidence_transcript_and_paired_cues_have_real_positions(self):
        self.plan.update(dialogue_turns=[dict(id="voice",start=2.5,end=3.75,asr_confidence=.15,text="Test")])
        self.report=fixture_report(self.plan)
        review=self.build()
        found=next(r for r in review["issues"] if r["code"]=="LOW_CONFIDENCE_HOMOPHONE")
        self.assertEqual(found["program_range_sec"],[2.5,3.75])
        self.assertEqual(audit._text_issue({"target_id":"a<->b"},{"a":(1,3),"b":(2,3.5)}),[2,3])
        self.assertEqual(audit._text_issue({"target_id":"a->b"},{"a":(1,2),"b":(2,3.5)}),[1,3.5])

    def test_simulated_staging_binds_report_and_summary_without_exposing_measurements(self):
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp).resolve()
            source=home/"inert-source.bin"
            source.write_bytes(b"inert sample")
            plan=fixture_plan(wf.sha256_file(source))
            plan["source"]=str(source)
            draft=home/"draft_plan.json"
            draft.write_text(json.dumps(plan),encoding="utf-8")
            def ass(_doc,_start,_end,path):
                path.write_bytes(b"inert subtitle")
                return True
            def encode(_source,_fps,_runs,path,_stage):
                path.write_bytes(b"inert output")
            def measurements(_source,movie,_plan,_runs,_fps,_n):
                return fixture_report(plan,movie=wf.sha256_file(movie))["measurements"]
            def clock(path,_fps,expected=None):
                key="source_clock" if expected is None else "preview_clock"
                return dict(self.measured[key],sha256=wf.sha256_file(path))
            with (patch("media_policy.require_isolated"),patch.object(mp.chunks,"subtitle_document",return_value={}),
                  patch.object(mp.chunks,"localized_ass",ass),patch.object(mp,"_encode",encode),
                  patch.object(mp,"measure",measurements),patch.object(mp,"_clock_report",clock),
                  patch.object(mp.subprocess,"run",side_effect=AssertionError("no real decoder"))):
                receipt=mp.audition(home,plan,source,draft)
            report=Path(receipt["report"])
            self.assertEqual(wf.sha256_file(report),receipt["report_sha256"])
            self.assertNotIn("measurements",receipt)
            self.assertNotIn("issues",receipt["technical_review"])
            self.assertEqual(audit.verify(plan,json.loads(report.read_bytes())),receipt["technical_review"])
            self.assertTrue(Path(receipt["review_html"]).is_file())
            self.assertFalse(receipt["human_approval"] or receipt["final"])

    def test_absent_contradictory_or_stale_evidence_rejected(self):
        self.build()
        for edit in [
                lambda d:d["picture"]["findings"].append({"code":"SOURCE_PROGRAM_FRAME_MISMATCH"}),
                lambda d:d["picture"].update(top_max_mae=9),
                lambda d:d["preview_clock"]["grid"].update(max_abs_delta_ticks="2"),
                lambda d:d["source_clock"].update(frame_count=37),
                lambda d:d["audio_trace"]["rows"].pop(4),
                lambda d:d["audio_trace"]["rows"].reverse(),
                lambda d:d["frame_trace"]["rows"].pop(50),
                lambda d:d["caption_pixels"]["samples"][0].update(frame=49),
                lambda d:d["caption_pixels"]["samples"][0].update(stroke=None),
                lambda d:d["short_turns"].update(measured=1),
                lambda d:d["identity"].update(media_sha256="f"*64),
                lambda d:d.update(full_decode=False)]:
            copy=deepcopy(self.report)
            edit(copy["measurements"])
            with self.subTest(edit=edit),self.assertRaises(ValueError):
                audit.verify(self.plan,copy)
        self.report["technical_review"]["human_approval"]=True
        with self.assertRaises(ValueError):
            audit.verify(self.plan,self.report)

    def test_listening_groups_keep_all_timestamps_across_a_jump_cut(self):
        checks = [dict(at=t, window=[t-1,t+1], label=label, note=label) for t,label in
                  [(1.2,"速度"),(1.2,"短字幕"),(2,"剪口"),(6,"低声")]]
        runs = [dict(program_frame=0, in_frame=0, out_frame=50),
                dict(program_frame=50, in_frame=250, out_frame=500)]
        grouped = view._listening_groups(checks, runs, F(25))
        self.assertEqual(len(grouped), 2)
        self.assertEqual(grouped[0]["members"], [0,1,2])
        self.assertEqual(grouped[0]["sources"], [[0.2,2.0],[10.0,11.0]])
        self.assertEqual(grouped[1]["members"], [3])

    def test_overlapping_review_points_never_make_one_unbounded_queue(self):
        checks = [dict(at=t, window=[t-1,t+1],label="声音",note="核听") for t in range(1,21)]
        grouped = view._listening_groups(checks,[dict(program_frame=0,in_frame=0,out_frame=625)], F(25))
        self.assertEqual([i for g in grouped for i in g["members"]], list(range(20)))
        self.assertTrue(all(g["window"][1]-g["window"][0]<=8 for g in grouped))

    def test_view_retains_safe_text_and_no_raw_source_link(self):
        self.measured["audio_trace"]["rows"][6][-1]=4
        self.build()
        with tempfile.TemporaryDirectory() as tmp:
            html=Path(tmp)/"review.html"
            view.write_view(html,self.plan,self.report)
            page=html.read_text("utf-8")
            self.assertIn("row.window[0]",page)
            self.assertIn("data.source_sha",page)
            self.assertIn("原片",page)
            self.assertNotIn("innerHTML",page)
            self.assertNotIn("file://",page)
            self.assertNotIn("fetch(",page)


if __name__ == "__main__":
    unittest.main()
