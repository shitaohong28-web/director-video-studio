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
