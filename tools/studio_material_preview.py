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
    if plan.get("caption_layout") == "zh_above_en_v1":
        pairs = {}
        for a,b,t in cues:
            pairs.setdefault((a,b),[]).append(t)
        if any(len(group)!=2 for group in pairs.values()):
            raise ValueError("双语字幕需要成对且同起同止。")
        cues = [(a,b,"\n".join(lines)) for (a,b),lines in pairs.items()]
    return "\n".join(f"{i}\n{_stamp(a)} --> {_stamp(b)}\n{t}\n"
                     for i, (a, b, t) in enumerate(sorted(cues), 1))


def _run(cmd, cwd, timeout):
    try:
        return subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=cwd, timeout=timeout)
    except subprocess.CalledProcessError as exc:
        raise ValueError("素材预览失败，请检查独立版 FFmpeg 是否支持 H.264、AAC 和 libass 字幕烧录。"
                         + exc.stderr.decode("utf-8", "replace")[-400:]) from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("预览超时，请缩短目标时长或减少剪口后重试。") from exc


def _encode(source, fps, runs, video, temp):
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
                 f"settb=expr={fps.denominator}/{fps.numerator},setpts=N,ass=screen.ass[video]")
    graph.append("".join(f"[a{i}]" for i in range(n))
                 + f"concat=n={n}:v=0:a=1,asetpts=N/SR/TB[audio]")
    cmd.extend(["-filter_complex", ";".join(graph), "-map", "[video]",
                "-map", "[audio]", "-map_metadata", "-1", "-map_chapters", "-1",
                "-c:v", "libx264", "-threads", "3", "-preset", "veryfast", "-crf", "18",
                "-r", str(fps), "-c:a", "aac", "-ar", "48000", "-b:a", "160k", "-movflags", "+faststart", str(video)])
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


def _join_windows(runs, fps, frames):
    from math import ceil
    radius = max(4, ceil(fps))
    joins = [r["program_frame"] for r in runs[1:]]
    windows = []
    for join in joins:
        left, right = max(0, join - radius), min(frames, join + radius)
        if windows and left <= windows[-1][1]:
            windows[-1][1] = right
        else:
            windows.append([left, right])
    return joins, windows


def _join_pixels(video, windows):
    from interview_signals import WIDTH, HEIGHT, SIZE
    cases = "+".join(f"between(n,{left},{right-1})" for left, right in windows)
    if sum(end - start for start, end in windows) * SIZE > 96 * 1024**2 or len(cases) > 24000:
        raise ValueError("剪口检查范围太大，请缩短预览后重试。")
    cmd = ["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-threads", "3", "-i", str(video),
           "-map", "0:v:0", "-an", "-sn", "-vf",
           f"select='{cases}',scale={WIDTH}:{HEIGHT}:flags=area,format=rgb24",
           "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    return _run(cmd, video.parent, 240).stdout


def scan_joins(video, runs, fps, frames):
    """Use real preview pixels and the REVIEW thresholds without Pillow in the light install."""
    import cut_continuity
    from interview_signals import WIDTH, BODY, SIZE
    joins, windows = _join_windows(runs, fps, frames)
    buf = memoryview(_join_pixels(video, windows) if windows else b"")
    if len(buf) != sum(end-start for start,end in windows) * SIZE:
        raise ValueError("剪口画面解码不完整，无法检查闪帧。")

    def distance(a, b):
        return round(sum(abs(x-y) for x,y in zip(a,b)) / len(a), 3)

    blocking, advisories = [], []
    pos, body = 0, WIDTH * BODY * 3
    for left, stop in windows:
        changes = []
        prev = older = None
        for i in range(stop-left):
            current = buf[pos:pos+SIZE]
            pos += SIZE
            if prev is not None:
                row = dict(f=i, top=distance(prev[:body],current[:body]),
                           low=distance(prev[body:],current[body:]))
                if older is not None:
                    row["skip"] = distance(older[:body],current[:body])
                changes.append(row)
            older, prev = prev, current
        local = [f-left for f in joins if left < f < stop]
        report = cut_continuity.evaluate(stop-left, fps, local, changes)
        for item in report["findings"]:
            entry = {**item, "start_frame":left + item["start_frame"],
                     "end_frame":left + item["end_frame"], "joins":[left + f for f in item.get("joins", [])]}
            target = blocking if item["code"] in ("SHORT_SHOT", "SINGLE_FRAME_RETURN") else advisories
            target.append(entry)
    return dict(status="FAIL" if blocking else "PASS", windows=windows, joins=joins, blocking=blocking,
                advisories=advisories, fps=str(fps), frames=frames, sampled_frames=pos // SIZE,
                scope="仅核对预览中不连续剪口前后各约一秒，不能代替全片审看。")


def verify_join_scan(scan, runs, fps, frames):
    joins, windows = _join_windows(runs, fps, frames)
    if (not isinstance(scan, dict) or scan.get("status") != "PASS" or scan.get("blocking") != []
            or scan.get("joins") != joins or scan.get("windows") != windows
            or scan.get("fps") != str(fps) or scan.get("frames") != frames
            or scan.get("sampled_frames") != sum(b-a for a,b in windows)
            or not isinstance(scan.get("advisories"), list)
            or any(not isinstance(row, dict) or row.get("code") in ("SHORT_SHOT", "SINGLE_FRAME_RETURN")
                   for row in scan["advisories"])):
        raise ValueError("预览剪口缺少对应的逐帧检测或仍有残镜，请重新预览。")


def measure(source, video, plan, runs, fps, frames):
    import editorial_auto_review as auto
    import studio_preview_audit as audit
    from t19_content_sync import verify_segment_content_sync
    from media_policy import require_isolated
    require_isolated()
    movie_hash = wf.sha256_file(video)
    probe = _run(["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(video)], video.parent, 20)
    streams = json.loads(probe.stdout)["streams"]
    if [s["codec_type"] for s in streams] != ["video", "audio"]:
        raise ValueError("预览应包含一条已压字幕的视频流和一条原声。")
    v, a = streams
    if (int(v["nb_frames"]) != frames or F(v["avg_frame_rate"]) != fps or
            abs(F(a["duration"]) - frames / fps) > max(F(1, 40), 1 / fps)):
        raise ValueError("预览帧数、声音时长或字幕数量与草稿不一致。")
    # Retain numeric frame reductions from the existing complete decode, not
    # a second full video pass. The null output decodes the entire audio track.
    if frames * audit.WIDTH * audit.HEIGHT > 64 * 1024**2:
        raise ValueError("逐帧检查超过轻量预览的内存范围，请缩短预览后重试。")
    raw = _run(["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-threads", "3",
                "-protocol_whitelist", "file,pipe", "-i", str(video), "-map", "0:v:0",
                "-vf", f"scale={audit.WIDTH}:{audit.HEIGHT}:flags=area,format=gray",
                "-fps_mode", "passthrough", "-frames:v", str(frames+1),
                "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
                "-map", "0:a:0", "-f", "null", "-"], video.parent, 240).stdout
    trace = audit.frame_trace(raw, frames)
    del raw
    picture = auto.compare_source_and_program_frames(
        source, video, plan, fps_rational=fps, total_frames=frames)
    windows = pcm_windows(runs, fps)
    pcm = verify_segment_content_sync(source, video, windows)
    from studio_preview_view import short_turns
    levels = short_turns(source, video, plan, runs, fps)
    import interview_signals
    pixels = interview_signals.measure_burned_captions(video.parent, plan, video, dict(
        width=v["width"],height=v["height"],fps_rational=str(fps)),movie_hash,frames)
    return {"fps_rational": str(fps), "frame_count": frames, "full_decode": True,
            "identity":dict(media_sha256=movie_hash,source_sha256=plan["source_hash"],plan_hash=wf.sha256_json(plan)),
            "frame_trace":trace, "audio_trace":audit.audio_trace(source,video,runs,fps),
            "join_scan": scan_joins(video, runs, fps, frames),
            "picture": picture, "audio": pcm, "short_turns": levels, "caption_pixels":pixels, "subtitle_mode":"burned"}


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
            for name in ("preview.mp4", "preview.srt", "screen.ass", "report.json", "review.html"):
                (stage / name).unlink(missing_ok=True)
            stage.rmdir()


def _check_measured(folder, measured, draft_hash, source_hash, review=None):
    # A technical failure is not a successful viewing request. Store only the
    # measurements so the same draft can be retried after the fault is corrected.
    picture = measured["picture"]["status"]
    audio = measured["audio"]["audio_event_sync"]["status"]
    scan = measured.get("join_scan", {})
    ink = measured.get("caption_pixels", {})
    if ("FAIL" in (picture, audio, scan.get("status"), (review or {}).get("status"))
            or ink.get("status") in ("FAIL","UNKNOWN")):
        diagnostic = folder / ("preview-failure-" + uuid.uuid4().hex[:12] + ".json")
        with diagnostic.open("x", encoding="utf-8") as f:
            json.dump({"status": "FAIL", "draft_sha256": draft_hash, "source_sha256": source_hash,
                       "measurements": measured, "technical_review":review, "human_approval": False,
                       "final": False}, f, ensure_ascii=False, allow_nan=False, indent=2)
        if ink.get("status") in ("FAIL","UNKNOWN"):
            raise ValueError(f"部分字幕未能在预览画面上检出，请检查字体与烧录记录 {diagnostic}")
        if scan.get("blocking"):
            row = scan["blocking"][0]
            at = float(row["start_frame"] / F(scan["fps"]))
            raise ValueError(f"预览 {at:.2f} 秒处发现 {row['frames']} 帧残镜 ({row['code']})。"
                             f"请保留完整问答并调整选段后再预览，草稿与检测已保留在 {diagnostic}")
        if review:
            issue = next((row for row in review["issues"] if row["severity"] == "FAIL"), None)
            if issue:
                at = issue["program_range_sec"][0]
                raise ValueError(f"预览 {at:.2f} 秒未通过技术检查 ({issue['code']})。请核对 {diagnostic}")
        raise ValueError(f"素材预览未通过音画检测，已保留草稿。请核对 {diagnostic}")


def verify_preview_pixels(measured, plan, movie_hash, fps, frames):
    import interview_signals
    if measured.get("subtitle_mode") != "burned" or not (plan.get("draft_provenance") or {}).get("material_preview_only"):
        raise ValueError("缺少压制字幕的预览证据。")
    doc = measured.get("caption_pixels") or {}
    interview_signals.verify_burned_captions(plan, dict(
        caption_pixels=doc, checks={"caption_pixels":doc.get("status")}, review_sha256=movie_hash,
        probe={"fps_rational":str(fps)}, cut_continuity={"total_frames":frames}))


def audition(folder, plan, source, draft):
    """Read-only against source and job. Publish only as an unapproved material preview."""
    from media_policy import require_isolated
    import studio_preview_audit as audit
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
        for row in plan["entities"]:
            if row.get("type")=="SUBTITLE" and any(ch in row["text"] for ch in ("{","}","\\","\0")):
                raise ValueError("字幕内含格式控制字符，请先改为纯文本。")
        if (plan.get("tracks") or {}).get("captions"):
            raise ValueError("预览仅支持当前草稿中明确登记的字幕。")
        ass = chunks.subtitle_document(stage, plan)
        if not chunks.localized_ass(ass, F(0), frames/fps, stage/"screen.ass"):
            raise ValueError("预览中没有可烧录的字幕。")
        _encode(source, fps, runs, video, stage)
        (stage/"screen.ass").unlink()
        measured = measure(source, video, plan, runs, fps, frames)
        measured["source_clock"] = source_clock
        measured["preview_clock"] = _clock_report(video, fps, frames)
        if wf.sha256_file(source) != plan["source_hash"] or wf.sha256_file(draft) != draft_hash:
            raise ValueError("预览生成期间原片或草稿有变化，停止使用该预览。")
        _check_measured(folder, measured, draft_hash, plan["source_hash"])
        result = {"status": "HUMAN_REVIEW_REQUIRED", "kind": "material_preview", "runs": runs,
                  "preview_version":audit.VERSION,
                  "video": str(destination / video.name), "subtitles": str(destination / sub.name),
                  "video_sha256": wf.sha256_file(video), "srt_sha256": wf.sha256_file(sub),
                  "source_sha256": plan["source_hash"], "source_bytes":source.stat().st_size, "draft_sha256": draft_hash,
                  "human_approval": False, "final": False, "measurements": measured}
        review = audit.build(plan, result)
        _check_measured(folder, measured, draft_hash, plan["source_hash"], review)
        result["technical_review"] = review
        from studio_preview_view import write_view
        checklist = write_view(stage / "review.html", plan, result)
        result.update(checklist=checklist, review_html=str(destination / "review.html"),
                      review_html_sha256=wf.sha256_file(stage / "review.html"))
        report = stage / "report.json"
        report.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
        report_hash = wf.sha256_file(report)
        if (wf.sha256_file(video) != result["video_sha256"] or wf.sha256_file(sub) != result["srt_sha256"]
                or wf.sha256_file(draft) != draft_hash):
            raise ValueError("审片过程中预览或草稿发生变化。")
        os.rename(stage, destination)
    return {**{k: v for k, v in result.items() if k not in ("measurements", "runs", "technical_review")},
            "technical_review":audit.summary(review), "report_sha256":report_hash,
            "report": str(destination / "report.json"), "picture": measured["picture"].get("status"),
            "audio": measured["audio"]["audio_event_sync"]["status"], "frames": frames}
