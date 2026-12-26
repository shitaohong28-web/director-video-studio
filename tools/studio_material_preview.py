"""Audition a newly generated interview draft, without approving or rendering a master."""
from __future__ import annotations

from fractions import Fraction as F
import json
import os
from pathlib import Path
import subprocess
from contextlib import contextmanager
import uuid

import chunk_cache as chunks
import video_workflow as wf


def _clock(value):
    return F(str(value))


def _frame(value, fps):
    exact = _clock(value) * fps
    frame = round(exact)
    if abs(exact - frame) > F(1, 1000):
        raise ValueError("草稿剪点未落在原片帧上，请先检查帧率和转录。")
    return frame


def timeline(plan, fps):
    """Combine contiguous keeps and maintain a single exact audio sample clock."""
    if fps <= 0 or fps > 240:
        raise ValueError("请核实原片帧率。")
    cursor = 0
    runs = []
    for row in chunks.primary_segments(plan):
        start = _frame(row["spec"]["in_sec"], fps)
        end = _frame(row["spec"]["out_sec"], fps)
        if (start < 0 or start >= end or _frame(row["_exact_start"], fps) != cursor
                or _frame(row["_exact_end"], fps) != cursor + end - start):
            raise ValueError("暂不能预览含重叠、空隙或变速的草稿。")
        if runs and start == runs[-1]["out_frame"]:
            runs[-1]["out_frame"] = end
            runs[-1]["segments"].append(row["id"])
        else:
            runs.append(dict(in_frame=start, out_frame=end, program_frame=cursor, segments=[row["id"]]))
        cursor += end - start
    if not runs or _frame(plan["total_target_sec"], fps) != cursor:
        raise ValueError("时间线与草案长度不一致。")
    for run in runs:
        n = run["out_frame"] - run["in_frame"]
        at = run["program_frame"]
        run["samples"] = round((at + n) * 48000 / fps) - round(at * 48000 / fps)
    return runs, cursor


def _stamp(ms):
    secs, ms = divmod(ms, 1000)
    mins, secs = divmod(secs, 60)
    return f"{mins//60:02}:{mins%60:02}:{secs:02},{ms:03}"


def captions(plan, duration):
    cues = []
    for e in plan["entities"]:
        if e["type"] != "SUBTITLE":
            continue
        text = "\n".join(v.strip() for v in e["text"].splitlines() if v.strip())
        start, end = (round(_clock(e[k]) * 1000) for k in ("start", "end"))
        if not text or not 0 <= start < end <= round(duration * 1000) or "\0" in text:
            raise ValueError(f"预览字幕时间或内容无效 {e['id']}")
        cues.append((start, end, text))
    if not cues:
        raise ValueError("缺少可供试看的字幕。")
    return "\n".join(f"{i}\n{_stamp(a)} --> {_stamp(b)}\n{t}\n"
                     for i, (a, b, t) in enumerate(sorted(cues), 1))


def _run(cmd, cwd, timeout):
    try:
        return subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=cwd, timeout=timeout)
    except subprocess.CalledProcessError as exc:
        raise ValueError("素材预览失败，请检查独立版 FFmpeg 是否支持 H.264、AAC 和 mov_text。"
                         + exc.stderr.decode("utf-8", "replace")[-400:]) from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("预览超时，请缩短目标时长或减少剪口后重试。") from exc


def _encode(source, fps, runs, caption, video, temp):
    # Seek each retained interval independently so a flashback does not buffer the
    # entire preceding interview in RAM. All paths are argv items, never filter text.
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin", "-n",
           "-filter_complex_threads", "2"]
    graph = []
    for i, row in enumerate(runs):
        frames = row["out_frame"] - row["in_frame"]
        start = row["in_frame"] / fps
        cmd.extend(["-threads", "1", "-protocol_whitelist", "file,pipe", "-ss",
                    f"{max(0, float(start) - .000001):.6f}", "-t", f"{float(frames/fps)+.1:.6f}",
                    "-i", str(source)])
        # Normalise to square pixels at the original display aspect, even for
        # anamorphic sources. Keep both dimensions even for the 4:2:0 encoder.
        graph.append(f"[{i}:v]trim=end_frame={frames},setpts=PTS-STARTPTS,"
                     "scale=w='max(2,2*round(min(1280,min(720,ih)*dar)/2))':"
                     "h='max(2,2*round(min(min(720,ih),1280/dar)/2))',"
                     f"setsar=1,format=yuv420p[v{i}]")
        graph.append(f"[{i}:a]aresample=48000,atrim=end_sample={row['samples']},asetpts=N/SR/TB[a{i}]")
    n = len(runs)
    graph.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0,"
                 f"settb=expr={fps.denominator}/{fps.numerator},setpts=N[video]")
    graph.append("".join(f"[a{i}]" for i in range(n))
                 + f"concat=n={n}:v=0:a=1,asetpts=N/SR/TB[audio]")
    cmd.extend(["-i", str(caption), "-filter_complex", ";".join(graph), "-map", "[video]",
                "-map", "[audio]", "-map", f"{n}:s:0", "-map_metadata", "-1", "-map_chapters", "-1",
                "-c:v", "libx264", "-threads", "3", "-preset", "veryfast", "-crf", "18",
                "-r", str(fps), "-c:a", "aac", "-ar", "48000", "-b:a", "160k", "-c:s", "mov_text",
                "-disposition:s:0", "default", "-movflags", "+faststart", str(video)])
    if len(subprocess.list2cmdline(cmd)) > 30000:
        raise ValueError("剪口太多或原片路径太长，请保留草稿并改用较短的路径或较短的选段。")
    _run(cmd, temp, 720)


def _clock_report(path, fps, expected=None):
    from video_clock import verify_grid, VideoClockError
    try:
        evidence = chunks.measure_video_clock(path)
        count = evidence["frame"]["count"]
        if not count or (expected is not None and count != expected):
            raise ValueError("预览帧数与草稿不一致。")
        grid = verify_grid(evidence, count, fps)
    except (VideoClockError, chunks.ChunkCacheError) as exc:
        raise ValueError("无法确认从零开始的恒定帧率。请使用恒定帧率的原片并核对字幕时间。" + str(exc)) from exc
    return {"sha256": evidence["media_sha256"], "frame_count": count, "grid": grid}


def pcm_windows(runs, fps):
    windows = []
    for row in runs:
        length = (row["out_frame"] - row["in_frame"]) / fps
        width = min(length, F(3, 2))
        for tag, off in [("in", F(0)), ("out", length - width)] if length > width else [("whole", F(0))]:
            windows.append({"id": row["segments"][0] + "-" + tag, "duration": float(width),
                            "source_in": float(row["in_frame"] / fps + off),
                            "program_in": float(row["program_frame"] / fps + off)})
    return windows


def measure(source, video, plan, runs, fps, frames):
    import editorial_auto_review as auto
    from t19_content_sync import verify_segment_content_sync
    probe = _run(["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(video)], video.parent, 20)
    streams = json.loads(probe.stdout)["streams"]
    if [s["codec_type"] for s in streams] != ["video", "audio", "subtitle"]:
        raise ValueError("预览音视频或字幕流不完整。")
    v, a, s = streams
    if (int(v["nb_frames"]) != frames or F(v["avg_frame_rate"]) != fps or
            abs(F(a["duration"]) - frames / fps) > max(F(1, 40), 1 / fps)
            or int(s.get("nb_frames", 0)) < sum(e["type"] == "SUBTITLE" for e in plan["entities"])):
        raise ValueError("预览帧数、声音时长或字幕数量与草稿不一致。")
    _run(["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", str(video),
          "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"], video.parent, 240)
    picture = auto.compare_source_and_program_frames(
        source, video, plan, fps_rational=fps, total_frames=frames)
    windows = pcm_windows(runs, fps)
    pcm = verify_segment_content_sync(source, video, windows)
    from studio_preview_view import short_turns
    levels = short_turns(source, video, plan, runs, fps)
    return {"fps_rational": str(fps), "frame_count": frames, "full_decode": True,
            "picture": picture, "audio": pcm, "short_turns": levels, "subtitle_codec": s["codec_name"]}


@contextmanager
def _staging(folder):
    # Windows Python 3.12 can strip the inherited AppContainer SID in mkdtemp.
    # A new ordinary directory inherits exactly this job's write grant instead.
    stage = folder / (".audition-" + uuid.uuid4().hex[:14])
    stage.mkdir()
    try:
        yield stage
    finally:
        if stage.exists() and not stage.is_symlink() and not stage.is_junction():
            for name in ("preview.mp4", "preview.srt", "report.json", "review.html"):
                (stage / name).unlink(missing_ok=True)
            stage.rmdir()


def _check_measured(folder, measured, draft_hash, source_hash):
    # A technical failure is not a successful viewing request. Store only the
    # measurements so the same draft can be retried after the fault is corrected.
    picture = measured["picture"]["status"]
    audio = measured["audio"]["audio_event_sync"]["status"]
    if "FAIL" in (picture, audio):
        diagnostic = folder / ("preview-failure-" + uuid.uuid4().hex[:12] + ".json")
        with diagnostic.open("x", encoding="utf-8") as f:
            json.dump({"status": "FAIL", "draft_sha256": draft_hash, "source_sha256": source_hash,
                       "measurements": measured, "human_approval": False}, f, ensure_ascii=False, indent=2)
        raise ValueError(f"素材预览未通过音画检测，已保留草稿。请核对 {diagnostic}")


def audition(folder, plan, source, draft):
    """Read-only against source and job. Publish only as an unapproved material preview."""
    from media_policy import require_isolated
    require_isolated()
    source, draft, folder = Path(source), Path(draft), Path(folder)
    if Path(plan["source"]).resolve(strict=True) != source or json.loads(draft.read_text("utf-8-sig")) != plan:
        raise ValueError("预览来源或草稿不匹配。")
    draft_hash = wf.sha256_file(draft)
    fps = F(plan["chunk_cache"]["render_settings"]["fps_rational"])
    runs, frames = timeline(plan, fps)
    destination = folder / "material-preview"
    if destination.exists() or destination.is_symlink():
        raise ValueError("素材预览已存在，请保留原文件。")
    with _staging(folder) as stage:
        video = stage / "preview.mp4"
        sub = stage / "preview.srt"
        sub.write_text(captions(plan, frames / fps), encoding="utf-8")
        source_clock = _clock_report(source, fps)
        if source_clock["sha256"] != plan["source_hash"]:
            raise ValueError("原片与草稿不一致。")
        _encode(source, fps, runs, sub, video, stage)
        measured = measure(source, video, plan, runs, fps, frames)
        measured["source_clock"] = source_clock
        measured["preview_clock"] = _clock_report(video, fps, frames)
        if wf.sha256_file(source) != plan["source_hash"] or wf.sha256_file(draft) != draft_hash:
            raise ValueError("预览生成期间原片或草稿有变化，停止使用该预览。")
        _check_measured(folder, measured, draft_hash, plan["source_hash"])
        result = {"status": "HUMAN_REVIEW_REQUIRED", "kind": "material_preview", "runs": runs,
                  "video": str(destination / video.name), "subtitles": str(destination / sub.name),
                  "video_sha256": wf.sha256_file(video), "srt_sha256": wf.sha256_file(sub),
                  "source_sha256": plan["source_hash"], "draft_sha256": draft_hash,
                  "human_approval": False, "final": False, "measurements": measured}
        from studio_preview_view import write_view
        checklist = write_view(stage / "review.html", plan, result)
        result.update(checklist=checklist, review_html=str(destination / "review.html"),
                      review_html_sha256=wf.sha256_file(stage / "review.html"))
        (stage / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        os.rename(stage, destination)
    return {**{k: v for k, v in result.items() if k not in ("measurements", "runs")},
            "report": str(destination / "report.json"), "picture": measured["picture"].get("status"),
            "audio": measured["audio"]["audio_event_sync"]["status"], "frames": frames}
