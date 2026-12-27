"""Bounded, local-only continuity measurements for the Director's interview QA stage."""
from __future__ import annotations

import hashlib
import json
from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
import threading

import cut_continuity

# Per-frame data are numeric reductions. Never persist or disclose the decoded pixels.
WIDTH, HEIGHT, BODY = 128, 72, 52
SIZE = WIDTH * HEIGHT * 3


def implementation():
    files = [Path(__file__), Path(cut_continuity.__file__)]
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}


def music_only_span(segment, start, end):
    """Record clipped program time for a standalone ASR music tag, never lyrics."""
    marker = segment.get("text", "").strip()
    if marker.casefold() == "[music]":
        return {"start": start, "end": end, "marker": marker}
    return None


def _read_deltas(stream, expected):
    from PIL import Image, ImageChops, ImageStat

    def delta(a, b):
        return round(sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3, 3)

    changes = []
    previous = older = bottom = None
    first_luma = None
    for f in range(expected):
        buf = stream.read(SIZE)
        if len(buf) != SIZE:
            raise ValueError(f"INTERVIEW_CADENCE: incomplete decoded frame {f}/{expected}")
        frame = Image.frombytes("RGB", (WIDTH, HEIGHT), buf)
        top = frame.crop((0, 0, WIDTH, BODY))
        low = frame.crop((0, BODY, WIDTH, HEIGHT))
        luma = round(sum(ImageStat.Stat(top).mean) / 3, 3)
        if f == 0:
            first_luma = luma
        if previous is not None:
            row = dict(f=f, top=delta(previous, top), low=delta(bottom, low), luma_mean=luma)
            if f == 1 and first_luma is not None:
                row["frame0_luma_mean"] = first_luma
            if older is not None:
                row["skip"] = delta(older, top)
            changes.append(row)
        older, previous, bottom = previous, top, low
    if stream.read(1):
        raise ValueError("INTERVIEW_CADENCE: unexpected extra frame")
    return changes


def build_source_frame_map(segments, total_frames, rate, broll_items=None):
    """依据 Plan 的 KEEP 主段落与 B-roll/定格声明，推导每帧的来源帧坐标，供连续运动误报消除使用。"""
    rate = Fraction(rate)
    mapping = [None] * total_frames
    for seg in segments or []:
        spec = seg.get("spec") or {}
        if "in_sec" not in spec or "out_sec" not in spec:
            continue
        p_in = _frames(seg.get("program_in_sec", 0), rate)
        s_in = _frames(spec["in_sec"], rate)
        s_out = _frames(spec["out_sec"], rate)
        dur = max(0, s_out - s_in)
        src_id = str(spec.get("input_id") or "primary")
        for offset in range(dur):
            f_idx = p_in + offset
            if 0 <= f_idx < total_frames:
                mapping[f_idx] = {"source_id": src_id, "source_frame": s_in + offset, "role": "primary"}
    for item in broll_items or []:
        if not isinstance(item, dict):
            continue
        s_f = max(0, min(total_frames, round(float(Fraction(str(item.get("start", 0))) * rate))))
        e_f = max(s_f, min(total_frames, round(float(Fraction(str(item.get("end", 0))) * rate))))
        # A relative offset is not a source frame, particularly for holds and retimed inserts.
        for f_idx in range(s_f, e_f):
            mapping[f_idx] = None
    return mapping


def _frames(seconds, rate):
    exact = Fraction(str(seconds)) * rate
    frame = round(exact)
    if abs(frame - exact) > Fraction(1, 1000):
        raise ValueError("INTERVIEW_CADENCE: off-grid cut")
    return frame


def _observe(media, count, duration):
    from media_policy import local_file, offline_environment, require_isolated
    require_isolated()
    video = local_file(media)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg")
    args = [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-threads", "3",
            "-i", str(video), "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"scale={WIDTH}:{HEIGHT}:flags=area,format=rgb24", "-fps_mode", "passthrough",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    with subprocess.Popen(args, env=offline_environment(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        watchdog = threading.Timer(max(90, duration * 2), proc.kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            changes = _read_deltas(proc.stdout, count)
            if proc.wait(timeout=20) != 0:
                raise ValueError("INTERVIEW_CADENCE: decoder failed")
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
    return changes


def _caption_targets(plan, rate, total):
    """Choose a displayed frame for each cue; never replace missing times by guesses."""
    from math import ceil
    targets = []
    provenance = plan.get("draft_provenance") or {}
    if provenance.get("auditioned_material") is not True and provenance.get("material_preview_only") is not True:
        return targets
    for entity in plan.get("entities", []):
        if entity.get("type") != "SUBTITLE":
            continue
        a, b = (Fraction(str(entity[k])) for k in ("start", "end"))
        lo, hi = ceil(a*rate), min(total, ceil(b*rate))
        if not entity.get("text") or not entity.get("id") or not 0 <= lo < hi:
            raise ValueError("CAPTION_PIXELS: no visible frame for cue")
        sample = min(max(round((a+b)*rate/2), lo), hi-1)
        targets.append((sample, str(entity["id"])))
    targets.sort()
    bilingual = plan.get("caption_layout") == "zh_above_en_v1"
    if bilingual:
        groups = {}
        for e in plan["entities"]:
            if e.get("type") == "SUBTITLE":
                name = e["id"]
                key = (name[:-3], str(e["start"]), str(e["end"]))
                if (name[-3:],e.get("style")) not in (("_EN","English"),("_ZH","Chinese")):
                    raise ValueError("CAPTION_PIXELS: invalid bilingual lane")
                groups.setdefault(key,set()).add(name[-3:])
        if any(len(pair) != 2 for pair in groups.values()):
            raise ValueError("CAPTION_PIXELS: incomplete bilingual pair")
    n = 2 if bilingual else 1
    if (not targets or len(targets) > 1200*n or n * len(set(f for f,_ in targets)) != len(targets)
            or len(set(i for _,i in targets)) != len(targets)):
        raise ValueError("CAPTION_PIXELS: missing, overlapping or too many cue samples")
    return targets


def _caption_metrics(actual, black, white):
    """Measure opaque foreground and outline positions from independent backgrounds."""
    # Use the same metric in the standard-library preview and the full QA runtime.
    def fraction(expected, observed):
        count = expected.count(1)
        if count < 12:
            return None
        lost = sum(1 for i,x in enumerate(expected) if x and not observed[i])
        return round((count-lost)/count,6)
    core = black.translate(bytes(int(x>231) for x in range(256)))
    stroke = white.translate(bytes(int(x<60) for x in range(256)))
    return (fraction(core,actual.translate(bytes(int(x>=182) for x in range(256)))),
            fraction(stroke,actual.translate(bytes(int(x<=107) for x in range(256)))))


def _caption_decision(ink, border):
    import math
    if any(type(v) not in (int,float) or not math.isfinite(v) or not 0 <= v <= 1 for v in (ink,border)):
        return "UNKNOWN"
    return "PASS" if min(ink,border) >= .90 else "FAIL"


def _caption_reference(job, plan, targets, preview=False):
    """Render whole intended cues without using the suspect per-chunk ASS packets."""
    import re
    import chunk_cache as cache
    doc = cache.subtitle_document(job,plan)
    events = {e.get("entity_id"):e for e in doc["events"]}
    if len(events) != len(targets) or any(e not in events for _,e in targets):
        raise ValueError("CAPTION_PIXELS: unexpected subtitle document")
    # In a mixed language interview the burn tool selects a font per chunk.
    # Build the same Windows font choice from *intended* text, never from pixels.
    fonts = {key:"" for _,key in targets} if preview else {}
    spans = [] if preview else cache.read_json(Path(job)/"cache/chunks/manifest.json")["chunks"]
    for chunk in spans:
        low, high = (Fraction(str(chunk[k])) for k in ("timeline_start","timeline_end"))
        texts = []
        for e in events.values():
            a = max(low,Fraction(str(e["start"])))
            b = min(high,Fraction(str(e["end"])))
            if a < b and cache.ass_time(a-low) != cache.ass_time(b-low):
                texts.append(e["fields"][-1])
        body = " ".join(texts)
        family = ("Yu Gothic UI" if re.search(r"[\u3040-\u30ff]",body) else
                  "Microsoft YaHei" if re.search(r"[\u4e00-\u9fff]",body) else "")
        for frame, key in targets:
            if chunk["start_frame"] <= frame < chunk["end_frame"]:
                if key in fonts:
                    raise ValueError("CAPTION_PIXELS: duplicated frame coverage")
                fonts[key] = family
    lines = []
    order = {frame:i for i,frame in enumerate(dict.fromkeys(f for f,_ in targets))}
    for frame,key in targets:
        i = order[frame]
        fields = list(events[key]["fields"])
        fields[1:3] = [cache.ass_time(i), cache.ass_time(i+1)]
        if fonts[key]:
            fields[-1] = "{\\fn" + fonts[key] + "}" + fields[-1]
        lines.append(",".join(fields))
    return doc["header"] + "\n".join(lines) + "\n"


def _read_caption_masks(stream, targets, width, band):
    from itertools import groupby
    size = width * band
    rows = []
    for frame,items in groupby(targets,key=lambda t:t[0]):
        buf = stream.read(3*size)
        if len(buf) != 3*size:
            raise ValueError("CAPTION_PIXELS: incomplete sample")
        group = list(items)
        # Both lanes must independently match, even over a flat or bright picture.
        split = width * (band - round(band*104/240))
        for _,key in group:
            lo,hi = (0,size) if len(group)==1 else ((0,split) if key.endswith("_ZH") else (split,size))
            planes = [buf[k*size+lo:k*size+hi] for k in range(3)]
            ink, border = _caption_metrics(*planes)
            rows.append(dict(cue=key, frame=frame, core=ink, stroke=border,
                             status=_caption_decision(ink,border)))
    if stream.read(1):
        raise ValueError("CAPTION_PIXELS: unexpected sample")
    return rows


def _caption_select(targets):
    """Select each requested frame once, including when two language lanes share it."""
    # A flat sum exceeds FFmpeg's expression depth at 101 samples. Keep the
    # same predicates in order, with a bounded number of siblings per level.
    terms = [f"eq(n,{frame})" for frame in dict.fromkeys(f for f, _ in targets)]
    if not terms:
        raise ValueError("CAPTION_PIXELS: no sample frames")
    while len(terms) > 16:
        terms = ["(" + "+".join(terms[i:i+16]) + ")" for i in range(0, len(terms), 16)]
    return "+".join(terms)


def _observe_captions(video, reference, targets, width, height, duration):
    from media_policy import offline_environment, require_isolated
    import tempfile, uuid
    require_isolated()
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg")
    # Only an internally generated basename reaches the filter parser.
    filename = Path(tempfile.gettempdir()) / ("glyph-" + uuid.uuid4().hex + ".ass")
    band = 2*((height+5)//6)
    select = _caption_select(targets)
    common = f"crop={width}:{band}:0:{height-band},format=gray"
    graph = (f"[0:v:0]select='{select}',settb=1/1,setpts=N,split=3[a][b][c];"
             f"[a]{common}[v];"
             f"[b]drawbox=color=black:t=fill,ass={filename.name},{common}[dark];"
             f"[c]drawbox=color=white:t=fill,ass={filename.name},{common}[light];"
             "[v][dark][light]vstack=inputs=3:shortest=1[out]")
    args = [ffmpeg,"-nostdin","-hide_banner","-v","error","-xerror","-threads","3",
            "-i",str(video),"-filter_complex_threads","2","-filter_complex",graph,
            "-map","[out]","-an","-sn","-dn","-fps_mode","passthrough",
            "-pix_fmt","gray","-f","rawvideo","pipe:1"]
    with filename.open("xb") as dest:
        dest.write(reference.encode("utf-8-sig"))
    try:
        with subprocess.Popen(args,env=offline_environment(),cwd=filename.parent,
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as proc:
            watchdog = threading.Timer(max(90,duration*2),proc.kill)
            watchdog.daemon = True
            watchdog.start()
            try:
                rows = _read_caption_masks(proc.stdout,targets,width,band)
                if proc.wait(timeout=20) != 0:
                    raise ValueError("CAPTION_PIXELS: decoder failed")
                return rows
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()
    finally:
        filename.unlink(missing_ok=True)


def measure_burned_captions(job, plan, media, info, media_hash, total):
    """One middle-frame test per auditioned cue. No OCR or reading-speed verdict."""
    from media_policy import require_isolated, local_file
    import video_workflow as wf
    require_isolated()
    video = local_file(media)
    rate = Fraction(info["fps_rational"])
    targets = _caption_targets(plan,rate,total)
    if not targets:
        raise ValueError("CAPTION_PIXELS: expected an auditioned interview")
    width, height = int(info["width"]), int(info["height"])
    if not (128 <= width <= 7680 and 72 <= height <= 4320 and width%2 == height%2 == 0):
        raise ValueError("CAPTION_PIXELS: unsupported dimensions")
    ref = _caption_reference(job,plan,targets,preview=(plan.get("draft_provenance") or {}).get("material_preview_only") is True)
    rows = _observe_captions(video,ref,targets,width,height,float(total/rate))
    if wf.sha256_file(video) != media_hash:
        raise ValueError("CAPTION_PIXELS: candidate changed")
    states = {row["status"] for row in rows}
    return dict(status="FAIL" if "FAIL" in states else "UNKNOWN" if "UNKNOWN" in states else "PASS",
                version=1, media_sha256=media_hash, plan_sha256=wf.sha256_json(plan),
                fps=str(rate), total_frames=total, samples=rows,
                scope="逐条抽查中间帧白字与描边，无法证明全文无误、全程可见、口型同步或读速合适。")


def verify_burned_captions(plan, qa):
    """Reject missing or recycled frame samples even if a summary says PASS."""
    provenance = plan.get("draft_provenance") or {}
    if provenance.get("auditioned_material") is not True and provenance.get("material_preview_only") is not True:
        return
    import video_workflow as wf
    doc = qa.get("caption_pixels") or {}
    rate = Fraction(qa["probe"]["fps_rational"])
    total = qa["cut_continuity"]["total_frames"]
    targets = _caption_targets(plan,rate,total)
    rows = doc.get("samples")
    if (doc.get("version") != 1 or not isinstance(rows,list) or len(rows) != len(targets)
            or doc.get("status") != "PASS" or qa["checks"].get("caption_pixels") != "PASS"
            or doc.get("fps") != str(rate) or doc.get("total_frames") != total
            or doc.get("media_sha256") != qa["review_sha256"] or doc.get("plan_sha256") != wf.sha256_json(plan)
            or any((row.get("frame"),row.get("cue")) != target or type(row.get("frame")) is not int
                   or row.get("status") != "PASS" or _caption_decision(row.get("core"),row.get("stroke")) != "PASS"
                   for row,target in zip(rows,targets))):
        raise ValueError("CAPTION_PIXELS: failed, incomplete or stale caption samples")


def screen(media, info, segments, cues, media_hash, *, source_frames=None, cut_context=None, broll_items=None, music_spans=None):
    """Evaluate picture changes on original output frame boundaries. Advisory only."""
    rate = Fraction(info["fps_rational"])
    if not 0 < rate <= 240:
        raise ValueError("INTERVIEW_CADENCE: invalid frame rate")
    count = _frames(info["video_duration"], rate)
    cuts = [_frames(s["program_in_sec"], rate) for s in segments]
    if count < 1 or not cuts or cuts[0] != 0:
        raise ValueError("INTERVIEW_CADENCE: invalid program origin")
    latest = Fraction(count, 1) / rate
    # ASS events use centiseconds. Clipping sub-frame tail rounding never adds a visible frame.
    normalized = []
    for cue in cues:
        end = Fraction(str(cue["end"]))
        if end > latest + Fraction(1, 100):
            raise ValueError("INTERVIEW_CADENCE: subtitle exceeds video")
        normalized.append(dict(start=cue["start"], end=min(end, latest)))
    observed = _observe(media, count, float(latest))
    if isinstance(observed, tuple) and len(observed) == 2:
        changes, black_frames = observed
    else:
        changes = observed
        black_frames = None
        if isinstance(changes, list) and changes and isinstance(changes[0], dict):
            f0_luma = changes[0].get("frame0_luma_mean")
            if isinstance(f0_luma, (int, float)) and float(f0_luma) <= 8.0:
                black_frames = [0]
    with Path(media).open("rb") as fd:
        if hashlib.file_digest(fd, "sha256").hexdigest() != media_hash:
            raise ValueError("INTERVIEW_CADENCE: media changed while reading")
    inferred = source_frames is None
    if source_frames is None and all(isinstance(s, dict) and isinstance(s.get("spec"), dict) and "in_sec" in s["spec"] for s in segments):
        source_frames = build_source_frame_map(segments, count, rate, broll_items=broll_items)
    has_extended = any(x is not None for x in (source_frames, black_frames, cut_context, broll_items, music_spans))
    if has_extended:
        result = cut_continuity.evaluate(
            count, rate, cuts[1:], changes, normalized,
            source_frames=source_frames,
            black_frames=black_frames,
            cut_context=cut_context,
            broll_items=broll_items,
            music_spans=music_spans,
        )
    else:
        result = cut_continuity.evaluate(count, rate, cuts[1:], changes, normalized)
    # A continuous edit plan can contain a flash already present in the source.
    # Keep those cases in the human review queue until picture evidence is supplied.
    if inferred:
        for observation in result.get("continuous_motion_observations", ()):
            observation.update(basis="计划中的源帧连续，原片内部仍可能存在短镜头。", verified=False)
            result["findings"].append({**observation, "code": "RAPID_CHANGE"})
            result["status"] = "REVIEW_REQUIRED"
    result.update(media_sha256=media_hash, changes_sha256=hashlib.sha256(
        json.dumps(changes, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        compared_frames=count, method="mean absolute RGB difference, 128x72 area, upper 52 rows")
    return result
