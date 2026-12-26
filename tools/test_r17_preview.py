"""Planning and runtime boundaries for the local preview. No media is decoded here."""
from fractions import Fraction as F
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for folder in ("tools", "modules/video-director-agent", "modules/video-reviewer-agent"):
    sys.path.insert(0, str(ROOT / folder))

import studio_environment as environment
import studio_interview_draft as entry
import studio_material_preview as preview
import studio_quickstart as quick
import studio_bootstrap as setup


def plan_for(cuts, fps=F(30000, 1001)):
    cursor = 0
    segments = []
    for i, (a, b) in enumerate(cuts):
        segments.append({"id": f"K{i}", "order": i, "decision": "KEEP", "layer": "primary",
                         "program_in_sec": float(cursor / fps), "target_sec": float((b - a) / fps),
                         "spec": {"in_sec": float(a / fps), "out_sec": float(b / fps)}})
        cursor += b - a
    return {"segments": segments, "total_target_sec": float(cursor / fps)}


class PreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cfg = {k: str(self.home / k) for k in ("director_jobs", "reviewer_jobs", "installed_runtime")}
        self.cfg.update(heavy_lock=str(self.home / "state/heavy.lock"), python=sys.executable)

    def manifest(self):
        root = Path(self.cfg["installed_runtime"])
        rows = []
        for rel in environment.PREVIEW_BINARIES.values():
            path = root / rel
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(b"no executable")
            rows.append({"path": rel, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        path = root / "installed-tools.json"
        path.write_text(json.dumps({"files": rows, "scope": "interview-preview"}), encoding="utf-8")
        return root

    def test_draft_uses_only_two_pinned_binaries(self):
        root = self.manifest()
        paths, issues = environment.runtime_layout(self.cfg, verify_files=True, preview=True)
        self.assertEqual(issues, [])
        self.assertIn("verified_manifest", paths)
        self.assertNotIn("vendor", paths)
        self.assertNotIn("node", paths)
        _, issues = environment.runtime_layout(self.cfg, verify_files=True)
        self.assertTrue(issues)
        (root / "ffmpeg/ffprobe.exe").write_bytes(b"changed")
        paths, issues = environment.runtime_layout(self.cfg, verify_files=True, preview=True)
        self.assertTrue(issues)
        self.assertNotIn("verified_manifest", paths)

    def test_preview_cannot_mask_an_incomplete_full_manifest(self):
        root = self.manifest()
        manifest = root / "installed-tools.json"
        data = json.loads(manifest.read_text("utf-8"))
        del data["scope"]
        manifest.write_text(json.dumps(data), encoding="utf-8")
        paths, issues = environment.runtime_layout(self.cfg, verify_files=True, preview=True)
        self.assertTrue(issues)
        self.assertNotIn("verified_manifest", paths)

    def test_explicit_preview_configuration_ignores_path_node(self):
        tools = {}
        for key in ("ffmpeg", "ffprobe"):
            path = self.home / (key + ".exe")
            path.write_bytes(b"synthetic detector")
            tools[key] = str(path)
        out = self.home / "mirror"
        def check(key, path):
            return {"ok": bool(path and Path(path).is_file()), "summary": "fixture probe only"}
        with patch.object(setup, "probe_runtime_tool", side_effect=check):
            receipt = quick.run_configure_runtime(out, preview_only=True, **tools)
            self.assertEqual(receipt["status"], "PREVIEW_TOOLS_STAGED")
            self.assertFalse(receipt["full_render"])
            self.assertFalse((out / "node").exists())
            self.assertEqual(set(receipt["probes"]), {"ffmpeg", "ffprobe"})
            with self.assertRaises(ValueError):
                quick.run_configure_runtime(self.home / "other", preview_only=True, node="not-used", **tools)

    def test_reordered_fractional_clocks_and_contiguous_merging(self):
        fps = F(30000, 1001)
        plan = plan_for([(811, 900), (3, 37), (37, 94), (450, 551)])
        rows, frames = preview.timeline(plan, fps)
        self.assertEqual(frames, 281)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["segments"], ["K1", "K2"])
        self.assertEqual(rows[1]["program_frame"], 89)
        self.assertEqual(sum(r["samples"] for r in rows), round(281 * 48000 / fps))

    def test_preview_rejects_gap_speed_and_off_grid(self):
        for key in ("target_sec", "program_in_sec", "off_grid"):
            plan = plan_for([(0, 30), (90, 120)])
            row = plan["segments"][1]
            if key == "off_grid":
                row["spec"]["in_sec"] += .006
            else:
                row[key] += .3
            with self.assertRaises(ValueError):
                preview.timeline(plan, F(30000, 1001))

    def test_caption_clock_and_unicode(self):
        cue = {"type": "SUBTITLE", "id": "S1", "text": "Test\n\n这是一句测试", "start": 59.9996, "end": 60.5}
        self.assertIn("00:01:00,000 --> 00:01:00,500\nTest\n这是一句测试",
                      preview.captions({"entities": [cue]}, F(61)))
        with self.assertRaises(ValueError):
            preview.captions({"entities": [cue]}, F(60))

    def test_switching_a_registered_option_does_not_modify_the_import(self):
        brief = {"selected_option_id": "A-original", "structural_options":
                 {"options": [{"option_id": "A-original"}, {"option_id": "B-original"}]}}
        path = self.home / "edit_brief.json"
        path.write_text(json.dumps(brief), encoding="utf-8")
        research = {"meta": {"brief_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}
        self.assertEqual(entry.selected_brief(self.home, research, "B")["selected_option_id"], "B-original")
        self.assertEqual(entry.selected_brief(self.home, research)["selected_option_id"], "A-original")
        path.write_text(json.dumps({**brief, "selected_option_id": "B-original"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            entry.selected_brief(self.home, research)

    def test_preview_fails_closed_but_can_retry(self):
        for picture, audio in [("PASS", "FAIL"), ("FAIL", "PASS")]:
            measured = {"picture": {"status": picture}, "audio": {"audio_event_sync": {"status": audio}}}
            with self.assertRaisesRegex(ValueError, "未通过"):
                preview._check_measured(self.home, measured, "draft", "source")
        self.assertFalse((self.home / "material-preview").exists())
        self.assertEqual(len(list(self.home.glob("preview-failure-*.json"))), 2)
        preview._check_measured(self.home, {"picture": {"status": "PASS"},
                                          "audio": {"audio_event_sync": {"status": "UNKNOWN"}}},
                                "draft", "source")

    def test_registration_uses_flat_segments_without_double_counting_words(self):
        import plan_drafter as pd
        (self.home / "research").mkdir()
        words = [{"start": 0, "end": .5, "word": "one"}, {"start": .5, "end": 1, "word": "two"}]
        rows = [{"start": 0, "end": 1, "text": "One two", "words": words}]
        research = {"transcript": {"segments": rows, "words": words}}
        segments, tokens = entry.source_transcript(self.home, research)
        self.assertEqual(segments, tokens)
        raw = json.loads(segments.read_text("utf-8"))
        self.assertEqual(raw["segments"], rows)
        self.assertEqual(len(pd._lexical_words(research, raw["words"])), 2)
        self.assertEqual(entry.source_transcript(self.home, research), (segments, tokens))

    def test_partial_inline_words_do_not_claim_full_source_coverage(self):
        (self.home / "research").mkdir()
        rows = [{"start": 0, "end": 1, "text": "First second",
                 "words": [{"start": .2, "end": .5, "word": "First"}]}]
        segments, tokens = entry.source_transcript(self.home, {"transcript": {"segments": rows}})
        self.assertIsNone(tokens)
        self.assertEqual(json.loads(segments.read_text("utf-8"))["words"], [])

    def test_source_clock_rejects_non_uniform_actual_timestamps_even_with_right_average(self):
        # 250 frames in ten seconds. Index 100 is at 5 s, not 4 s.
        pts = [50 * i for i in range(100)] + [5000 + round(i * 1000 / 30) for i in range(150)]
        def check(points):
            return {"media_sha256": "test", "frame": {"time_base": "1/1000", "count": 250,
                                                        "presentation_pts": points}}
        with patch.object(preview.chunks, "measure_video_clock", return_value=check(pts)):
            with self.assertRaisesRegex(ValueError, "恒定帧率"):
                preview._clock_report(self.home / "example.mp4", F(25))
        with patch.object(preview.chunks, "measure_video_clock", return_value=check([i * 40 for i in range(250)])):
            self.assertEqual(preview._clock_report(self.home / "example.mp4", F(25))["grid"]["status"], "PASS")

    def test_wrong_source_parent_is_rejected_before_launcher(self):
        import studio_local
        movie = self.home / "source.mp4"
        movie.write_bytes(b"unopened test bytes")
        with patch("studio_interview_draft.validate_import") as validate, patch("subprocess.run") as grant:
            with self.assertRaisesRegex(ValueError, "单独存放"):
                studio_local.validate_draft_target(self.home, movie)
            validate.assert_not_called()
            grant.assert_not_called()

    def test_no_job_on_unusable_anchor(self):
        fixture = self.home / "example.json"
        rows = [{"start": i*5, "end": i*5+4, "text": f"I completed part {i} of the opening."}
                for i in range(20)]
        fixture.write_text(json.dumps({"segments": rows}), encoding="utf-8")
        dest = self.home / "new"
        with patch.object(quick.vd, "intake") as reserve:
            with self.assertRaisesRegex(ValueError, "INVALID_ANCHOR"):
                quick.run_import_interview(fixture, dest, subject="Guest", topic="Progress",
                                           anchor_seconds=[400], target_duration_sec=45)
            reserve.assert_not_called()
            self.assertFalse(dest.exists())

    def test_preview_blind_text_and_source_review_remain_separate(self):
        import studio_preview_evidence as evidence
        import media, text_packet
        folder = self.home / "audit"
        folder.mkdir()
        cues = [{"start": i, "end": i+.4 if i==1 else i+.95, "id": str(i), "text": str(i)} for i in range(20)]
        timing = evidence.caption_summary(cues, [0, 8, 20])
        self.assertEqual(timing["total_measured_cues"], 20)
        self.assertEqual(timing["minimum_sec"], .4)
        self.assertLessEqual(len(timing["additional_excerpt_cues"]), 10)
        ident = dict(media_sha256="a"*64, material_report_sha256="b"*64,
                     material_source_sha256="c"*64, plan_sha256="d"*64)
        data = dict(candidate_sha256="a"*64, preview_report_sha256="b"*64, source_sha256="c"*64,
                    draft_sha256="d"*64, caption_summary=timing, source_context=["locked reference"])
        package = folder / "package.json"
        audit = folder / "preview-audit.json"
        mapping = folder / "mapping.json"
        media.write(audit, data)
        media.write(mapping, {"segments": []})
        media.write(folder/"subtitles.json", cues)
        media.write(package, dict(identity=ident, duration=20, chapters=[{"id":"1", "start":0, "end":20}],
                                  artifact_hashes={str(p): media.sha(p) for p in folder.iterdir()}))
        first = media.read(text_packet.export(package, self.home/"pack"))
        self.assertEqual(first["caption_timing_summary"], timing)
        self.assertNotIn("locked reference", json.dumps(first))
        self.assertNotIn("source_mapping", first)
        later = media.read(text_packet.export(package, self.home/"pack", phase="source_check"))
        self.assertEqual(later["material_preview_observations"]["source_context"], ["locked reference"])
        with self.assertRaises(ValueError):
            text_packet.validate_initial_fields(later)
        media.write(mapping, {"segments": [{"start":2}]})
        with self.assertRaisesRegex(ValueError, "unsealed"):
            text_packet.export(package, self.home/"new", phase="source_check")
        data["source_context"] = ["changed"]
        media.write(audit, data)
        with self.assertRaisesRegex(ValueError, "unsealed"):
            text_packet.export(package, self.home/"other")

    def test_material_projection_rebuilt_from_frame_runs_and_bound_to_source(self):
        import studio_preview_evidence as evidence
        import media, video_workflow
        from time_mapping import review_segments
        movie = self.home / "material-preview/preview.mp4"
        movie.parent.mkdir()
        movie.write_bytes(b"dummy output")
        original = self.home/"external.mp4"
        original.write_bytes(b"dummy input")
        fps = F(25)
        plan = plan_for([(90, 115), (0, 25), (25, 50)], fps)
        plan.update(entities=[{"id":"x", "type":"SUBTITLE","start":0,"end":1,"text":"Example."}],
                    source=str(original), source_hash=media.sha(original),
                    draft_provenance=dict(material_preview_only=True),
                    chunk_cache={"render_settings":{"fps_rational":"25"}})
        script = self.home/"imported_research.json"
        media.write(script, dict(meta=dict(imported_media=str(original), origin="local_user_import",
                        timing_basis="transcript",source_url="local://sha256/"+media.sha(original)),
                        transcript={"segments":[{"start":0,"end":1,"text":"Example."}]}))
        plan.update(research_hash=media.sha(script))
        draft = self.home/"draft_plan.json"
        media.write(draft, plan)
        srt = movie.with_suffix(".srt")
        srt.write_text(preview.captions(plan, 3), encoding="utf-8")
        runs, count = preview.timeline(plan, fps)
        grid = {"status":"PASS"}
        import t19_content_sync as sync
        windows = [dict(w, lag_ms=0, corr=.95) for w in preview.pcm_windows(runs, fps)]
        audio = sync.summarize_segment_sync_evidence(audio_check={"windows":windows})
        measured = dict(source_clock={"sha256":media.sha(original),"grid":grid},
                        subtitle_mode="burned",
                        caption_pixels=dict(status="PASS",version=1,media_sha256=media.sha(movie),
                            plan_sha256=video_workflow.sha256_json(plan),fps="25",total_frames=count,
                            samples=[dict(cue="x",frame=12,core=.96,stroke=.93,status="PASS")]),
                        join_scan=dict(status="PASS", joins=[25], windows=[[0,50]], sampled_frames=50,
                                       fps="25", frames=count, blocking=[], advisories=[]),
                        preview_clock={"sha256":media.sha(movie),"grid":grid,"frame_count":count},
                        frame_count=count,full_decode=True,audio=dict(audio,windows=windows),fps_rational="25",
                        picture=dict(status="PASS",total_frames=count,compared_primary_frames=count,fps="25"))
        doc = dict(kind="material_preview",status="HUMAN_REVIEW_REQUIRED",source_sha256=media.sha(original),
                   video_sha256=media.sha(movie),srt_sha256=media.sha(srt),draft_sha256=media.sha(draft),
                   human_approval=False,final=False,runs=runs,measurements=measured)
        report = movie.parent/"report.json"
        media.write(report, doc)
        with patch.object(video_workflow, "validate_plan", return_value=[]):
            projection, observed = evidence.bound_inputs(original,movie)
            projected = review_segments(projection)
            self.assertEqual(observed["run_count"], 2)
            self.assertEqual([(p["start"],p["end"],p["source_range"]["in_sec"]) for p in projected],
                             [(0,1,3.6),(1,3,0)])
            self.assertNotIn("story", projection)
            measured["join_scan"]["sampled_frames"] -= 1
            media.write(report, doc)
            with self.assertRaisesRegex(ValueError, "剪口"):
                evidence.bound_inputs(original,movie)
            measured["join_scan"]["sampled_frames"] += 1
            doc["runs"][0]["program_frame"] += 1
            media.write(report, doc)
            with self.assertRaises(ValueError):
                evidence.bound_inputs(original,movie)
            original.write_bytes(b"other")
            with self.assertRaisesRegex(ValueError, "原片"):
                evidence.bound_inputs(original,movie)

    def test_dangling_tail_requires_complete_compatible_word_times(self):
        import interview_captions as layout
        from copy import deepcopy
        first = dict(id="one", start=0, end=2, speaker="GUEST", text=">> We made the room")
        tail = dict(id="two", start=2, end=2.32, speaker="GUEST", text="bright.")
        words = [dict(word=w, start=a, end=b) for w,a,b in
                 [("We",0,.2), ("made",.3,.7), ("the",.75,.9), ("room",1.2,1.9), ("bright",2,2.3)]]
        turns = [first,tail]
        cues = [dict(t,type="SUBTITLE") for t in turns]
        snapshot = deepcopy(turns)
        merged, audit = layout.layout(cues, turns, [0,0], words, 18)
        self.assertEqual(len(merged),1)
        self.assertEqual(merged[0]["text"],">> We made the room bright.")
        self.assertEqual(audit["changes"][0]["basis"],"registered_word_times")
        self.assertEqual(turns,snapshot)
        for alt, times, source in [
                (turns, words[:-1], [0,0]), (turns, words, [0,1]),
                ([first,dict(tail,speaker="HOST")], words, [0,0]),
                ([dict(first,text=first["text"]+"?"),tail], words, [0,0]),
                (turns, [dict(words[0],word="They"),*words[1:]], [0,0]),
                ([first,dict(tail,manual_correction={"corrected_by":"person"})],words,[0,0])]:
            output, info = layout.layout([dict(t,type="SUBTITLE") for t in alt],alt,source,times,18)
            self.assertEqual(len(output),2)
            self.assertFalse(info["changes"])

    def test_prefer_words_to_estimated_or_overcrowded_caption_breaks(self):
        import interview_captions as layout
        sentence = "The fields were empty, so we planted more trees for the next summer."
        pieces = sentence.split()
        seconds = len(pieces)*.4
        cue = dict(id="SUB1",start=0,end=seconds,type="SUBTITLE",
                   text="The fields were empty,\nso we planted more trees\nfor the next summer.")
        turns=[dict(id="one",start=0,end=seconds,text=sentence)]
        words = [dict(word=w,start=i*.4,end=(i+1)*.4) for i,w in enumerate(pieces)]
        out,_ = layout.layout([cue], turns,[F(0)],words,18)
        self.assertEqual(len(out),2)
        self.assertEqual(" ".join(" ".join(c["text"].split()) for c in out),sentence)
        self.assertEqual(out[0]["end"],out[1]["start"])
        self.assertIn(F(str(out[0]["end"])),{F(str(w["start"])) for w in words})
        out,report = layout.layout([cue],turns,[0],[],18)
        self.assertEqual(len(out),1)
        self.assertFalse(report["changes"])

    def test_short_turn_level_never_certifies_speech(self):
        import studio_preview_view as view
        turns = [{"start":1,"end":1.5}]
        runs = [{"program_frame":0,"in_frame":100,"out_frame":200}]
        for level,expected in [(0.1,"MEASURED"),(.002,"CHECK_LOW_LEVEL"),(0,"CHECK_LOW_LEVEL")]:
            def sample(path, start, duration, rate):
                if path=="input":
                    self.assertEqual(start,5.)
                    return [level]*4000
                return [.1]*8000+[level]*4000+[.1]*8000
            with patch("media_policy.require_isolated"), patch("t19_content_sync._decode_mono_f32_pcm",sample):
                report = view.short_turns("input","output",{"dialogue_turns":turns},runs,F(25))
            self.assertEqual(report["items"][0]["status"],expected)
            if expected=="CHECK_LOW_LEVEL":
                self.assertIsNone(report["items"][0]["lag_ms"])
                self.assertEqual(report["items"][0]["source_dbfs"],report["items"][0]["dbfs"])
        with patch("media_policy.require_isolated",side_effect=PermissionError("offline only")):
            with self.assertRaises(PermissionError):
                view.short_turns("input","output",{},runs,F(25))

    def test_review_list_escapes_user_text_and_keeps_unmeasured_items_visible(self):
        import studio_preview_view as view
        html = self.home/"review.html"
        cue = {"id":"SUB1","type":"SUBTITLE","start":0,"end":.75,
               "text":"</script><script>example()</script>"}
        report = dict(video_sha256="d"*64, runs=[{"program_frame":0},{"program_frame":50,"in_frame":120}],
                      measurements={"fps_rational":"25","frame_count":80,"picture":{"status":"PASS"},
                                    "audio":{"audio_event_sync":{"status":"UNKNOWN"},"windows":[]},
                                    "short_turns":{"measured":1,"items":[dict(start=.5,status="CHECK_LOW_LEVEL",
                                                                             dbfs=-50.,source_dbfs=-50.)]}})
        with patch.object(view,"audit_subtitles",return_value=dict(error_count=0,warning_count=0,warnings=[])):
            result = view.write_view(html,{"entities":[cue]},report)
        self.assertEqual(result["items"],4)
        page=html.read_text("utf-8")
        self.assertNotIn("<script>example()",page)
        self.assertIn("声音对照待复核",page)
        self.assertNotIn("innerHTML",page)
        self.assertIn("default-src 'none'",page)

    def test_preview_plan_cannot_be_used_for_production(self):
        import director
        from types import SimpleNamespace
        instance = SimpleNamespace(m={},job=self.home)
        for understood in (False, True):
            preview_only = dict(draft_provenance={"material_preview_only":True},
                                story={"full_source_understood":understood})
            with self.assertRaisesRegex(director.DirectorError,"MATERIAL_PREVIEW_ONLY"):
                director.Director.validate(instance, preview_only)
        with self.assertRaisesRegex(director.DirectorError,"MATERIAL_PREVIEW_ONLY"):
            director.Director.validate(instance, {}, material_preview=True)

    def test_material_review_checks_failed_unknown_and_reordered_pcm_windows(self):
        import studio_preview_evidence as evidence
        import t19_content_sync as sync
        from copy import deepcopy
        runs, count = preview.timeline(plan_for([(0,100)],F(25)),F(25))
        expected = preview.pcm_windows(runs,F(25))
        def measurements(lag):
            windows = [dict(w,lag_ms=lag,corr=.99) for w in expected]
            summary = sync.summarize_segment_sync_evidence(audio_check={"windows": windows})
            return dict(fps_rational="25", picture=dict(fps="25",total_frames=count,
                        compared_primary_frames=count,status="PASS"), audio=dict(summary,windows=windows))
        def check(data):
            return evidence.validate_measurements(data,runs,count,F(25))
        self.assertEqual(check(measurements(0)),"PASS")
        self.assertEqual(check(measurements(None)),"UNKNOWN")
        with self.assertRaises(ValueError):
            check(measurements(150))
        for edit in ("status","window","order","missing","fps","count"):
            data=deepcopy(measurements(0))
            audio=data["audio"]
            if edit=="status": audio["audio_event_sync"]["status"]="FAIL"
            if edit=="window": audio["windows"][0]["source_in"]+=.04
            if edit=="order": audio["windows"].reverse()
            if edit=="missing": audio["windows"].pop()
            if edit=="fps": data["fps_rational"]="30"
            if edit=="count": data["picture"]["compared_primary_frames"]-=1
            with self.assertRaises(ValueError):
                check(data)

    def test_chapter_tail_shorter_than_the_sampling_margin(self):
        from media import safe_sample_times
        probe={"streams":[{"codec_type":"video","avg_frame_rate":"25/1","duration":"300.04"}]}
        self.assertEqual(safe_sample_times([-.03,0.,300.,300.1,300.02],300.04,probe),[0.,300.])
        self.assertEqual(safe_sample_times([.1,0.,-.02],.04,{}),[0.])
        self.assertEqual(safe_sample_times([300.4],300.5,probe),[300.])

    def test_unknown_speaker_question_and_reply_must_not_collapse(self):
        from interview_captions import layout
        lines=[dict(id="a",speaker="UNKNOWN",speaker_verified=False,start=0,end=2,text="are you ready"),
               dict(id="b",speaker="UNKNOWN",speaker_verified=False,start=2,end=2.5,text="yes")]
        words=[dict(start=i*.5,end=(i+1)*.5,word=w) for i,w in enumerate(("are","you","ready","yes"))]
        words[-1].update(start=2,end=2.5)
        out,meta=layout(lines,lines,[0,0],words,18)
        self.assertEqual([r["text"] for r in out],["are you ready","yes"])
        self.assertEqual(meta["changes"],[])

    def test_preview_never_starts_outside_isolation(self):
        with patch("media_policy.require_isolated", side_effect=PermissionError("blocked")), \
             patch.object(preview, "_encode") as encode:
            with self.assertRaises(PermissionError):
                preview.audition(self.home, {}, self.home / "no-video", self.home / "no-plan")
            encode.assert_not_called()


if __name__ == "__main__":
    unittest.main()
