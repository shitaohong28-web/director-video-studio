"""Technical synchronization of declared flash/pulse events."""

from fractions import Fraction
from hashlib import file_digest, sha256
from pathlib import Path
import json
import math
import struct
import subprocess
from tempfile import TemporaryFile

from t05_audio_observation import AudioObservationError, source_stream


VERSION = "flash-pulse-v1"
DRIFT_VERSION = "flash-pulse-drift-v1"
RATE = 48000
MAX_DURATION = 10
MAX_DRIFT_DURATION = 7200
MAX_DRIFT_FRAMES = 432000
MAX_EVENTS = 30


class ContentSyncError(RuntimeError):
    pass


def case_label(declaration):
    return "T12" if isinstance(declaration, dict) and declaration.get("version") == DRIFT_VERSION else "T19"


def stable_observations(result):
    """Project evidence onto values that survive publishing identical bytes."""
    if not isinstance(result, dict):
        return None
    return {key: ({name: value for name, value in item.items() if name != "commands"}
                  if key in ("source", "program") and isinstance(item, dict) else item)
            for key, item in result.items()}


def _time(value):
    if type(value) not in (int, str, float) or len(str(value)) > 40:
        raise ValueError("expected an exact rational time")
    return Fraction(str(value))


def _map_events(plan, declared):
    drift = declared["version"] == DRIFT_VERSION
    events = declared["events"]
    minimum = 3 if drift else 2
    if not isinstance(events, list) or not minimum <= len(events) <= MAX_EVENTS:
        raise ValueError(f"content sync requires {minimum} to {MAX_EVENTS} declared events")
    if plan.get("entities") or any((plan.get("tracks") or {}).values()):
        raise ValueError("this measurement version requires a single unmixed source")
    active = [segment for segment in plan["segments"]
              if segment["layer"] == "primary" and segment["decision"] == "KEEP"]
    segment, = active
    spec = segment["spec"]
    source_in, source_out = _time(spec["in_sec"]), _time(spec["out_sec"])
    program_in = _time(segment["program_in_sec"])
    duration = _time(segment["target_sec"])
    max_duration = MAX_DRIFT_DURATION if drift else MAX_DURATION
    if (source_in != 0 or program_in != 0 or duration != source_out
            or not 0 < duration <= max_duration or set(spec) != {"input_id", "in_sec", "out_sec"}):
        raise ValueError("unsupported source-to-Program mapping")
    mapped = []
    last_end = Fraction(0)
    for event in events:
        left, right = map(_time, event["source_window"])
        source_time = _time(event["source_video_time"])
        offset = _time(event["audio_offset"])
        if (event["segment_id"] != segment["id"] or not 0 <= last_end <= left < right <= source_out
                or not left <= source_time < right or not left <= source_time + offset < right
                or (drift and (right - left > 4 or offset != 0))
                or not isinstance(event["id"], str) or not event["id"].strip()):
            raise ValueError("invalid event identity, window or mapping")
        mapped.append((event["id"], left, right, source_time, offset))
        last_end = right
    if len({row[0] for row in mapped}) != len(mapped):
        raise ValueError("duplicate event IDs")
    if drift and mapped[-1][3] - mapped[0][3] < 60:
        raise ValueError("drift events must span at least 60 seconds")
    return mapped


def binding(project, plan, cache):
    """Bind the current Plan, declared scope, measured source, code and tool bytes."""
    if "content_sync" not in plan:
        return None
    try:
        declared = plan["content_sync"]
        if not isinstance(declared, dict) or declared.get("version") not in (VERSION, DRIFT_VERSION):
            raise ValueError("unknown content measurement version")
        _map_events(plan, declared)
        source = cache.source_path(project, plan)
        source_hash = cache.digest_file(source)
        if source_hash != declared["source_sha256"] or source_hash != plan.get("source_hash"):
            raise ValueError("declared source digest differs from actual source")
        return {"version": declared["version"], "code_sha256": cache.digest_file(Path(__file__)),
                "plan_sha256": cache.digest_json(plan), "source_sha256": source_hash,
                "declaration_sha256": cache.digest_json(declared), "tools": cache.renderer_identity()}
    except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError) as exc:
        raise ContentSyncError(f"{case_label(plan.get('content_sync'))} content sync UNKNOWN: {exc}") from exc


def _capture(command, timeout):
    return subprocess.run(command, capture_output=True, check=True, timeout=timeout).stdout


def _video(path, timeout, limit, *, drift=False):
    probe = ["ffprobe", "-v", "error"]
    if drift:
        probe += ["-read_intervals", f"%+{MAX_DRIFT_DURATION + 1}"]
    probe += ["-select_streams", "v:0", "-show_frames", "-show_streams",
             "-show_entries", "stream=time_base:frame=pts", "-of", "json", str(path)]
    clock = json.loads(_capture(probe, timeout))
    stream, = clock["streams"]
    base = Fraction(stream["time_base"])
    pts = [row["pts"] for row in clock["frames"]]
    times = [tick * base for tick in pts]
    if not times or len(times) > limit or times[0] != 0 or any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError("unknown video presentation clock")
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0",
           "-vf", "scale=8:8:flags=area,format=gray", "-fps_mode", "passthrough",
           "-frames:v", str(limit + 1), "-f", "rawvideo", "-"]
    pixels = _capture(cmd, timeout)
    if len(pixels) != len(times) * 64:
        raise ValueError("video samples do not match observed frame PTS")
    flashes = [(i, tick, times[i]) for i, tick in enumerate(pts)
               if min(pixels[i * 64:(i + 1) * 64]) >= 200]
    return flashes, str(base), [probe, cmd]


def _pcm(path, reference, timeout, windows, *, drift=False):
    max_duration = MAX_DRIFT_DURATION if drift else MAX_DURATION
    sample_count = reference["sample_count"]
    if (reference["channels"] != 1 or reference["sample_rate"] != RATE
            or not 0 < sample_count <= RATE * max_duration):
        raise ValueError("unsupported PCM scope")
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-map", "0:a:0",
           "-c:a", "pcm_s16le", "-f", "s16le", "-"]
    if drift:
        # Decode once from the real stream origin. Avoid seeking into AAC priming
        # or holding hours of raw PCM in Python memory.
        cmd[-1:-1] = ["-af", f"atrim=end_sample={sample_count + 1}"]
    with TemporaryFile() as pcm:
        subprocess.run(cmd, stdout=pcm, stderr=subprocess.PIPE, check=True, timeout=timeout)
        if pcm.seek(0, 2) != 2 * sample_count:
            raise ValueError("decoded PCM does not match the effective sample interval")
        pcm.seek(0)
        digest = file_digest(pcm, "sha256").hexdigest()
        if reference.get("sha256", digest) != digest:
            raise ValueError("decoded PCM does not match the certified digest")
        clips = []
        for start, stop in windows:
            if not 0 <= start < stop <= sample_count:
                clips.append([])
                continue
            pcm.seek(2 * start)
            clips.append([abs(row[0]) for row in struct.iter_unpack("<h", pcm.read(2 * (stop - start)))])
    return clips, digest, cmd


def _events(media, events, reference, timeout, limit, *, drift=False):
    flashes, video_base, video_commands = _video(media, timeout, limit, drift=drift)
    origin = reference["start_sample"]
    windows = [(math.ceil(left * RATE) - origin, math.ceil(right * RATE) - origin)
               for _, left, right, _, _ in events]
    clips, pcm_hash, audio_command = _pcm(media, reference, timeout, windows, drift=drift)
    rows = []
    for (event_id, left, right, expected_time, expected_offset), (start, _), pcm in zip(events, windows, clips):
        row = {"id": event_id, "window": [str(left), str(right)], "expected_video_time": str(expected_time),
               "expected_audio_minus_video": str(expected_offset), "status": "UNKNOWN"}
        rows.append(row)
        found = [(i, tick, time) for i, tick, time in flashes if left <= time < right]
        if len(found) != 1 or not pcm:
            continue
        peak = max(range(len(pcm)), key=pcm.__getitem__)
        level = pcm[peak]
        # Permit the local AAC impulse response, reject silence, tied peaks and separated pulses.
        if level < 4000 or pcm.count(level) != 1 or any(
                value * 2 >= level and abs(i - peak) > RATE // 100 for i, value in enumerate(pcm)):
            continue
        frame, pts, video_time = found[0]
        decoded_index = start + peak
        audio_sample = origin + decoded_index
        audio_time = Fraction(audio_sample, RATE)
        offset = audio_time - video_time
        error = offset - expected_offset
        row.update(video_frame=frame, video_pts=pts, video_time_base=video_base, video_time=str(video_time),
                   audio_decoded_index=decoded_index, audio_sample=audio_sample, audio_time=str(audio_time),
                   audio_minus_video=str(offset), offset_error=str(error), tolerance="1/48000",
                   status="PASS" if video_time == expected_time and abs(error) <= Fraction(1, RATE) else "FAIL")
    with media.open("rb") as handle:
        media_hash = file_digest(handle, "sha256").hexdigest()
    return {"sha256": media_hash,
            "effective_pcm": {**reference, "sha256": pcm_hash},
            "commands": [*video_commands, audio_command], "events": rows}


def _drift_summary(rows):
    if any("offset_error" not in row for row in rows):
        return {"pattern": "UNKNOWN"}
    points = [(Fraction(row["video_time"]), Fraction(row["offset_error"])) for row in rows]
    span = points[-1][0] - points[0][0]
    if span <= 0:
        return {"pattern": "UNKNOWN"}
    start, intercept = points[0]
    rate = (points[-1][1] - intercept) / span
    residual = max(abs(offset - intercept - (time - start) * rate) for time, offset in points)
    tolerance = Fraction(2, RATE)
    pattern = ("NONLINEAR_AT_MEASURED_EVENTS" if residual > tolerance else
               "LINEAR_DRIFT_AT_MEASURED_EVENTS" if abs(rate * span) > tolerance else
               "FIXED_OFFSET_AT_MEASURED_EVENTS" if abs(intercept) > tolerance / 2 else
               "NO_RESOLVED_DRIFT_AT_MEASURED_EVENTS")
    return {"pattern": pattern, "slope_ppm": str(rate * 1_000_000),
            "slope_uncertainty_ppm": str(tolerance * 1_000_000 / span),
            "anchor_span_seconds": str(span), "initial_offset_seconds": str(intercept),
            "max_residual_seconds": str(residual), "residual_limit_seconds": str(tolerance)}


def measurement_timeout(identity, budget):
    return budget if identity["version"] == DRIFT_VERSION else min(30, budget)


def measure(project, plan, media, effective_audio, identity, frames, cache, *, timeout=None):
    """Compare independently scoped source and Program markers, using presented PCM."""
    result = {"binding": identity, "candidate_sha256": effective_audio["candidate_sha256"],
              "status": "UNKNOWN", "outside_declared_events": "UNKNOWN",
              "continuous_perception": "HUMAN_REQUIRED"}
    if identity is None:
        result["reason"] = "No content sync anchor declaration"
        return result
    try:
        drift = identity["version"] == DRIFT_VERSION
        budget = cache.decode_timeout_policy(timeout)["seconds"]
        timeout = measurement_timeout(identity, budget)
        source = cache.source_path(project, plan)
        events = _map_events(plan, plan["content_sync"])
        source_audio = source_stream(
            source, runner=lambda cmd, capture: subprocess.run(
                cmd, capture_output=capture, encoding="utf-8", timeout=timeout))
        first, last = source_audio["effective_start_sample"], source_audio["effective_end_sample"]
        source_pcm = {"start_sample": first, "end_sample": last, "sample_count": last - first,
                      "sample_rate": source_audio["sample_rate"], "channels": source_audio["channels"]}
        limit = MAX_DRIFT_FRAMES if drift else 600
        if type(frames) is not int or not 0 < frames <= limit:
            raise ValueError("frame count outside bounded detector scope")
        result["source"] = _events(source, events, source_pcm, timeout, limit, drift=drift)
        result["program"] = _events(media, events, effective_audio["effective_pcm"], timeout, frames, drift=drift)
        if (result["source"]["sha256"] != identity["source_sha256"]
                or result["program"]["sha256"] != result["candidate_sha256"]
                or binding(project, cache.load_plan(project), cache) != identity):
            raise ValueError("measurement input identity changed")
        measured = [row for scope in ("source", "program") for row in result[scope]["events"]]
        statuses = {row["status"] for row in measured}
        result["status"] = "FAIL" if "FAIL" in statuses else "UNKNOWN" if "UNKNOWN" in statuses else "PASS"
        if drift:
            result["source_drift"] = _drift_summary(result["source"]["events"])
            result["program_drift"] = _drift_summary(result["program"]["events"])
        else:
            offsets = [Fraction(row["offset_error"]) for row in result["program"]["events"]
                       if "offset_error" in row]
            if (len(offsets) == len(events)
                    and (all(v > Fraction(1, RATE) for v in offsets) or all(v < -Fraction(1, RATE) for v in offsets))
                    and max(offsets) - min(offsets) <= Fraction(2, RATE)):
                result["program_pattern"] = "FIXED_OFFSET_AT_MEASURED_EVENTS"
        return result
    except (AudioObservationError, ContentSyncError, OSError, ValueError, KeyError, TypeError,
            subprocess.SubprocessError) as exc:
        result["reason"] = str(exc)
        if isinstance(exc, subprocess.TimeoutExpired):
            result.update(transient_error="timeout", timeout_seconds=timeout)
        elif isinstance(exc, OSError):
            result.update(transient_error="io", errno=exc.errno)
        return result


def reviewer_projection(job, candidate_sha256, cache):
    """Read the current scoped G4 proof and expose only observation fields."""
    if not job or not (job / "MASTER_EDIT_PLAN.json").is_file():
        return None
    plan = cache.load_plan(job)
    if "content_sync" not in plan:
        return None
    receipt = cache.read_json(job / "qa/p0-assemble.json")["content_sync"]
    current = binding(job, plan, cache)
    if (receipt.get("binding") != current or receipt.get("candidate_sha256") != candidate_sha256
            or receipt.get("status") != "PASS"):
        raise ContentSyncError(f"{case_label(current)} G5 requires current media- and Plan-bound G4 anchor evidence")
    certification = cache.read_json(job / "qa/p0-assembled-certification.json")
    key = certification.get("key", {})
    if (certification.get("status") != "PASS" or key.get("output_sha256") != candidate_sha256
            or stable_observations(key.get("binding", {}).get("content_sync")) != stable_observations(receipt)):
        raise ContentSyncError(f"{case_label(current)} G5 assembly certificate and anchor evidence disagree")
    keep = ("id", "window", "expected_video_time", "expected_audio_minus_video", "video_frame",
            "video_pts", "video_time_base", "video_time", "audio_decoded_index", "audio_sample",
            "audio_time", "audio_minus_video", "offset_error", "tolerance", "status")
    report = {"method": current["version"], "plan_sha256": current["plan_sha256"],
              "candidate_sha256": candidate_sha256, "outside_declared_events": "UNKNOWN",
              "continuous_perception": "HUMAN_REQUIRED"}
    for scope in ("source", "program"):
        row = receipt[scope]
        report[scope] = {"sha256": row["sha256"], "effective_pcm": row["effective_pcm"],
                         "events": [{key: event[key] for key in keep} for event in row["events"]]}
        if current["version"] == DRIFT_VERSION:
            report[scope]["drift"] = receipt[f"{scope}_drift"]
    return report


def summarize_segment_sync_evidence(
    audio_check: dict | None = None,
    frame_check: dict | None = None,
    *,
    max_lag_ms: float = 40.0,
    max_mae: float = 5.0,
    min_correlation: float = 0.5,
) -> dict:
    """汇总分段级音画交叉核对证据，明确分离音频事件同步、视频帧匹配与人类口型同步(UNKNOWN)。"""
    def finite(value):
        try:
            number = float(value)
            if not isinstance(value, bool) and math.isfinite(number):
                return number
        except (TypeError, ValueError, OverflowError):
            pass
        return None

    audio_windows, audio_failures = [], []
    unknown = False
    if isinstance(audio_check, dict):
        windows = audio_check.get("windows", audio_check.get("segments", []))
        for group in (windows, audio_check.get("spot_checks", [])):
            if not isinstance(group, list):
                unknown = True
                continue
            for item in group:
                row = item if isinstance(item, dict) else {}
                lag = finite(row.get("lag_ms", row.get("offset_ms")))
                corr = finite(row.get("corr", row.get("correlation")))
                idx = len(audio_windows)
                entry = {"index": idx, "id": row.get("id") or row.get("segment") or f"W{idx + 1}",
                         "program_sec": row.get("program_sec", row.get("program_in")),
                         "source_sec": row.get("source_sec", row.get("source_in")),
                         "lag_ms": lag, "correlation": corr}
                audio_windows.append(entry)
                if lag is not None and abs(lag) > max_lag_ms:
                    audio_failures.append({**entry, "reason": f"audio_lag_ms={lag:.2f} exceeds ±{max_lag_ms:.1f}ms"})
                elif lag is None or corr is None or not -1 <= corr <= 1:
                    unknown = True
                elif corr < min_correlation:
                    audio_failures.append({**entry, "reason": f"correlation={corr:.3f} below {min_correlation:.2f}"})
    audio_status = "FAIL" if audio_failures else "UNKNOWN" if unknown or not audio_windows else "PASS"

    video_status = "UNKNOWN"
    video_summary = {}
    video_failures = []
    if isinstance(frame_check, dict):
        top_mae = finite(frame_check.get("top_max_mae", frame_check.get("max_mae")))
        freeze_mae = finite(frame_check.get("freeze_top_max"))
        frames_checked = frame_check.get("frames_compared", frame_check.get("frame_count"))
        video_summary = {"frames_compared": frames_checked, "top_max_mae": top_mae,
                         "freeze_top_max": freeze_mae}
        for key, value in (("top_max_mae", top_mae), ("freeze_top_max", freeze_mae)):
            if value is not None and value > max_mae:
                video_failures.append({"reason": f"{key}={value:.3f} exceeds {max_mae:.2f}"})
        if video_failures:
            video_status = "FAIL"
        elif (type(frames_checked) is int and frames_checked > 0 and top_mae is not None and top_mae >= 0
              and (frame_check.get("freeze_top_max") is None or freeze_mae is not None and freeze_mae >= 0)):
            video_status = "PASS"

    overall = "FAIL" if "FAIL" in (audio_status, video_status) else {
        ("PASS", "PASS"): "PASS", ("PASS", "UNKNOWN"): "PARTIAL_AUDIO_ONLY",
        ("UNKNOWN", "PASS"): "PARTIAL_VIDEO_ONLY",
    }.get((audio_status, video_status), "UNKNOWN")

    return {
        "schema_version": 1,
        "status": overall,
        "audio_event_sync": {
            "status": audio_status,
            "window_count": len(audio_windows),
            "max_abs_lag_ms": max((abs(float(w["lag_ms"])) for w in audio_windows if w.get("lag_ms") is not None), default=None),
            "tolerance_ms": float(max_lag_ms),
            "failures": audio_failures,
        },
        "video_frame_sync": {
            "status": video_status,
            "summary": video_summary,
            "max_mae_limit": float(max_mae),
            "failures": video_failures,
        },
        "human_lipsync": {
            "status": "UNKNOWN",
            "reason": "自动波形互相关与帧差异仅验证声明区间内的信号同步，绝不替代人类观看听音口型确认",
        },
        "outside_measured_windows": "UNKNOWN",
    }


def _decode_mono_f32_pcm(media_path, start_sec: float, duration_sec: float, *, rate: int = 8000, timeout: int = 30) -> list[float]:
    from media_policy import local_file, offline_environment, require_isolated
    require_isolated()
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-xerror",
        "-ss", f"{start_sec:.6f}", "-t", f"{duration_sec:.6f}",
        "-i", str(local_file(media_path)), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(rate),
        "-f", "f32le", "-",
    ]
    raw = subprocess.run(cmd, capture_output=True, check=True, timeout=timeout, env=offline_environment()).stdout
    count = len(raw) // 4
    if count == 0:
        return []
    return list(struct.unpack(f"<{count}f", raw[:count * 4]))


def _cross_correlate_lag_ms(ref: list[float], cand: list[float], *, rate: int = 8000, max_search_ms: float = 350.0) -> tuple[float | None, float]:
    """在 ±max_search_ms 窗口内做归一化互相关，返回 (lag_ms, best_corr)。正 lag 表示候选音频滞后于参考源。"""
    n = min(len(ref), len(cand))
    if n < rate // 4:
        return None, 0.0
    max_shift = min(int(rate * max_search_ms / 1000.0), n // 3)
    if (not all(math.isfinite(x) for audio in (ref, cand) for x in audio)
            or any(max(audio) - min(audio) < 1e-6 for audio in (ref, cand))):
        return None, 0.0
    def corr_at(shift: int, stride=1) -> float:
        if shift >= 0:
            a0, b0, length = 0, shift, n - shift
        else:
            a0, b0, length = -shift, 0, n + shift
        if length <= 0:
            return 0.0
        dot = 0.0
        na = 0.0
        nb = 0.0
        for i in range(0, length, stride):
            va = ref[a0 + i]
            vb = cand[b0 + i]
            dot += va * vb
            na += va * va
            nb += vb * vb
        denom = math.sqrt(na * nb)
        return (dot / denom) if denom > 1e-12 else 0.0

    # Screen every integer lag, then measure the strongest candidates on full PCM.
    # Stepping over lags would miss narrow peaks between adjacent coarse positions.
    import heapq
    shortlist = heapq.nlargest(8, range(-max_shift, max_shift + 1),
                               key=lambda s: corr_at(s, max(1, n // 192)))
    best_c, best_shift = max((corr_at(s), s) for s in {*shortlist, 0})
    return round(best_shift * 1000.0 / rate, 3), round(best_c, 4)


def verify_segment_content_sync(
    source_path: Path | str,
    program_path: Path | str,
    segments: list[dict],
    *,
    tolerance_ms: float = 40.0,
    min_correlation: float = 0.5,
    search_ms: float = 350.0,
    rate: int = 8000,
    timeout: int = 45,
) -> dict:
    """对多段剪辑成片执行真实分段级波形互相关检验；故意偏移（如 150ms）将被准确判 FAIL。"""
    src_p, prg_p = Path(source_path), Path(program_path)
    windows = []
    for idx, seg in enumerate(segments):
        sid = str(seg.get("id") or f"SEG_{idx + 1}")
        src_in = float(_time(seg["source_in"]))
        prg_in = float(_time(seg["program_in"]))
        dur = float(_time(seg["duration"]))
        lag_ms, corr = None, None
        if dur >= .25:
            try:
                ref = _decode_mono_f32_pcm(src_p, src_in, dur, rate=rate, timeout=timeout)
                cand = _decode_mono_f32_pcm(prg_p, prg_in, dur, rate=rate, timeout=timeout)
                if min(len(ref), len(cand)) >= int(dur * rate) - 2:
                    lag_ms, corr = _cross_correlate_lag_ms(ref, cand, rate=rate, max_search_ms=search_ms)
            except (OSError, subprocess.SubprocessError):
                # Preserve earlier measured failures while exposing this window as UNKNOWN.
                pass
        windows.append({
            "id": sid,
            "source_in": seg["source_in"],
            "program_in": seg["program_in"],
            "duration": seg["duration"],
            "lag_ms": lag_ms,
            "corr": corr,
        })
    summary = summarize_segment_sync_evidence(
        audio_check={"windows": windows},
        frame_check=None,
        max_lag_ms=tolerance_ms,
        min_correlation=min_correlation,
    )
    summary["windows"] = windows
    return summary


SEGMENT_SYNC_VERSION = "pcm-segment-v1"


def _segment_context(job, plan, candidate_sha256):
    """Bind exact files, current source bytes and deterministic sample positions."""
    import chunk_cache
    from revision_transaction import require_local
    from t04_contract import require_cut_clock
    root = Path(job).resolve()
    plan_raw = require_local(root, "MASTER_EDIT_PLAN.json").read_bytes()
    source_raw = require_local(root, "source_manifest.json").read_bytes()
    master = require_local(root, "REVIEW_MASTER.mp4")
    if (json.loads(plan_raw) != plan or not plan.get("source_hash")
            or json.loads(source_raw).get("sha256") != plan["source_hash"]
            or chunk_cache.digest_file(master) != candidate_sha256):
        raise ContentSyncError("segment identity mismatch")
    source = chunk_cache.source_path(root, plan)  # also hashes actual source bytes
    manifest = require_local(root, "job_manifest.json")
    task = json.loads(manifest.read_bytes()).get("studio_task") if manifest.is_file() else None
    silence = (task or {}).get("brief", {}).get("audio_policy") == "intentional_silence"
    require_cut_clock(plan)
    spans = []
    for row in plan["segments"]:
        if (row.get("layer", "primary") != "primary"
                or str(row.get("decision", row.get("edit_decision", "KEEP"))).upper() != "KEEP"):
            continue
        duration = _time(row["target_sec"])
        window = min(Fraction(2), duration)
        start, source_in = _time(row["program_in_sec"]), _time(row["spec"]["in_sec"])
        if min(start, source_in) < 0 or duration <= 0:
            raise ContentSyncError("invalid segment")
        # Keep short clips whole. Sample head, centre and tail of longer clips.
        offsets = [0] if duration <= 2 else [0, duration-window]
        if duration >= 6:
            offsets.insert(1, (duration-window)/2)
        for offset in offsets:
            spans.append({"id": str(row["id"]), "source_in": str(source_in + offset),
                          "program_in": str(start + offset), "duration": str(window)})
    if not spans:
        raise ContentSyncError("no primary segments")
    binding = {"version": SEGMENT_SYNC_VERSION, "source_sha256": plan["source_hash"],
               "plan_sha256": sha256(plan_raw).hexdigest(), "source_manifest_sha256": sha256(source_raw).hexdigest(),
               "candidate_sha256": candidate_sha256, "intentional_silence": silence,
               "windows_sha256": chunk_cache.digest_json(spans), "sample_rate": 8000, "search_ms": 350}
    return binding, source, master, spans


def _segment_receipt(binding, windows):
    from video_workflow import sha256_json
    result = summarize_segment_sync_evidence({"windows": windows})
    gate = "NOT_REQUIRED" if binding["intentional_silence"] else result["audio_event_sync"]["status"]
    return {**result, "gate": gate, "binding": binding, "windows": windows,
            "evidence_sha256": sha256_json({"binding":binding, "windows":windows})}


def measure_job_segment_sync(job, plan, candidate_sha256):
    """Called once by isolated candidate QA. Reviewers only inspect its sealed JSON."""
    try:
        binding, source, master, spans = _segment_context(job, plan, candidate_sha256)
        windows = [] if binding["intentional_silence"] else verify_segment_content_sync(source, master, spans)["windows"]
        return _segment_receipt(binding, windows)
    except (OSError, RuntimeError, TypeError, KeyError, ValueError, ZeroDivisionError, AttributeError) as exc:
        return {**summarize_segment_sync_evidence(), "gate": "UNKNOWN", "error": type(exc).__name__}


def validate_job_segment_sync(job, plan, candidate_sha256, receipt):
    """Recompute every scope, digest, decision and threshold without media decoding."""
    binding, _, _, spans = _segment_context(job, plan, candidate_sha256)
    windows = receipt["windows"]
    expected = [] if binding["intentional_silence"] else spans
    if (not isinstance(windows, list) or len(windows) != len(expected)
            or any({k: row[k] for k in span} != span or set(row) != set(span) | {"lag_ms", "corr"}
                   for row, span in zip(windows, expected))
            or receipt != _segment_receipt(binding, windows)):
        raise ContentSyncError("segment evidence or coverage mismatch")
    return receipt
