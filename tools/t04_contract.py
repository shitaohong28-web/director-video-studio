"""Admission policy for the P0 source-to-program sampling contract."""

from __future__ import annotations

import hashlib
import json
import subprocess
from fractions import Fraction
from pathlib import Path


class SamplingContractError(RuntimeError):
    pass


STILL_DEMUXERS = {".bmp": "bmp_pipe", ".gif": "gif", ".jpg": "jpeg_pipe", ".jpeg": "jpeg_pipe",
                  ".png": "png_pipe", ".tif": "tiff_pipe", ".tiff": "tiff_pipe", ".webp": "webp_pipe"}


CLOCK_ALIASES = frozenset({
    "speed", "speed_ratio", "playback_rate", "rate", "reverse", "transform",
    "time_stretch", "audio_speed", "video_speed", "atempo", "tempo", "setpts",
    "transition", "transition_in", "transition_out", "crossfade", "freeze", "time_remap",
})
PICTURE_EFFECTS = frozenset({"freeze", "double", "half", "dissolve"})


def primary_clock_issue(row):
    """Detect declarations which would otherwise be dropped by the trim backend."""
    if ("edit_decision" in row and "decision" in row
            and str(row["decision"]).upper() != str(row["edit_decision"]).upper()):
        return "conflicting primary edit decisions"
    spec = row.get("spec", {})
    if not isinstance(spec, dict):
        return "invalid primary source specification"
    unsupported = ((CLOCK_ALIASES | {"effect"}).intersection(row)
                   | (CLOCK_ALIASES | {"effect", "time_transform"}).intersection(spec))
    if unsupported:
        return "unsupported primary clock fields: " + ", ".join(sorted(unsupported))
    return None


def picture_clock_issue(row):
    """Do not promote a requested effect to an untransformed single-source overlay."""
    if (CLOCK_ALIASES | {"time_transform", "in_sec", "out_sec", "parents"}).intersection(row):
        return "use prepare-broll for transformed pictures"
    effect = row.get("effect")
    if "effect" in row and (not isinstance(effect, str) or effect not in PICTURE_EFFECTS):
        return "unsupported B-roll effect"
    if effect and effect != "dissolve" and ("second" in row or "second_in" in row):
        return "a second picture requires dissolve"
    source = Path(str(row.get("source") or ""))
    prepared_path = any(a.lower()=="cache" and b.lower()=="broll"
                        for a,b in zip(source.parts, source.parts[1:]))
    ref = row.get("prepared_sampling")
    if "prepared_sampling" in row or prepared_path or any(
            k in row for k in ("effect", "second", "second_in", "source_in", "primary_join")):
        if (not isinstance(ref, dict) or not isinstance(ref.get("path"), str)
                or not ref["path"].strip() or not isinstance(ref.get("sha256"), str)
                or len(ref["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in ref["sha256"])):
            return "prepared B-roll requires a matching sampling receipt"
    return None


def require_cut_clock(plan):
    """Only admit transforms that the native trim graph actually renders."""
    def unit(value):
        if not isinstance(value, dict) or set(value) != {"kind","rate"} or value["kind"] != "LINEAR":
            return False
        rate = value["rate"]
        if isinstance(rate, dict):
            return (set(rate)=={"num","den"} and type(rate["num"]) is type(rate["den"]) is int
                    and rate["num"] == rate["den"] > 0)
        try:
            return Fraction(str(rate)) == 1
        except (ValueError, ZeroDivisionError):
            return False

    for row in plan.get("segments", []):
        if row.get("layer","primary") != "primary":
            continue
        decision = str(row.get("decision", row.get("edit_decision", "KEEP"))).upper()
        if decision != "KEEP" and decision == str(row.get("edit_decision", decision)).upper():
            continue
        issue = primary_clock_issue(row)
        if issue:
            raise SamplingContractError("T21 UNKNOWN: " + issue)
        tf = row.get("time_transform")
        if "time_transform" in row and not (unit(tf) or (isinstance(tf,dict)
                and set(tf) == {"audio","video"} and all(unit(t) for t in tf.values()))):
            raise SamplingContractError("T21 UNKNOWN: primary clock requires explicit unit speed for both streams")
        spec = row.get("spec") or {}
        if "target_sec" in row and "in_sec" in spec and "out_sec" in spec:
            try:
                delta = Fraction(str(spec["out_sec"])) - Fraction(str(spec["in_sec"])) - Fraction(str(row["target_sec"]))
            except (ValueError, ZeroDivisionError) as exc:
                raise SamplingContractError("T21 UNKNOWN: invalid primary clock") from exc
            if abs(delta) > Fraction(1,1000000):
                raise SamplingContractError("T21 UNKNOWN: primary trim cannot represent implicit speed")
    for row in plan.get("entities", []):
        if row.get("type") == "BROLL":
            issue = picture_clock_issue(row)
            if issue:
                raise SamplingContractError("T21 UNKNOWN: " + issue)


def declared_sampling(plan: dict) -> dict | None:
    require_cut_clock(plan)
    configured = plan.get("chunk_cache")
    if configured is None:
        return None
    if not isinstance(configured, dict):
        raise SamplingContractError("T04 G0 UNKNOWN: chunk_cache must be an object")
    timing = configured.get("timing_contract")
    if timing is None:
        return None
    if not isinstance(timing, dict):
        raise SamplingContractError("T04 G0 UNKNOWN: timing_contract must be an object")
    if "source_sampling" not in timing:
        return None
    sampling = timing["source_sampling"]
    if (not isinstance(sampling, dict) or set(sampling) != {"version", "strategy", "stream_index"}
            or type(sampling["version"]) is not int or sampling["version"] != 1
            or sampling["strategy"] != "nearest_pts_v1"
            or type(sampling["stream_index"]) is not int or sampling["stream_index"] != 0):
        raise SamplingContractError("T04 G0 UNKNOWN: source_sampling requires version 1, nearest_pts_v1 and stream_index 0")
    if (type(timing.get("version")) is not int or timing["version"] != 1
            or timing.get("quantization") != "nearest_half_up" or "fps" not in timing):
        raise SamplingContractError("T04 G0 UNKNOWN: source_sampling requires an explicit version 1 timing contract and target FPS")
    _target_rate(timing["fps"])
    return sampling


def require_no_full_render(plan: dict) -> None:
    if any(row.get("type")=="TRANSITION" for row in plan.get("entities", [])):
        raise SamplingContractError("T21 UNKNOWN: native full trim cannot certify a transition")
    if declared_sampling(plan) is not None:
        raise SamplingContractError("T04 G0 UNSUPPORTED: declared source sampling requires the certified Chunk route")


def _target_rate(value) -> Fraction:
    try:
        if isinstance(value, dict):
            if set(value) != {"num", "den"} or any(type(v) is not int or v <= 0 for v in value.values()):
                raise ValueError("invalid numerator/denominator")
            rate = Fraction(value["num"], value["den"])
        else:
            rate = Fraction(str(value))
            if "/" not in str(value) and rate.denominator != 1:
                raise ValueError("non-integer FPS requires a rational value")
        if not 0 < rate <= 120:
            raise ValueError("rate outside supported range")
        return rate
    except (TypeError, ValueError, ZeroDivisionError) as exc:
        raise SamplingContractError("T04 G0 UNKNOWN: an exact target FPS is required") from exc


def _source_range(project: Path, plan: dict, source: Path) -> tuple[Fraction, Fraction]:
    rows = plan.get("segments") or []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise SamplingContractError("T04 G0 UNKNOWN: invalid segment list")
    decisions = [str(row.get("decision", row.get("edit_decision", "KEEP"))).upper() for row in rows]
    keeps = [row for row, decision in zip(rows, decisions) if decision == "KEEP"]
    if (len(keeps) != 1 or any(decision not in {"KEEP", "DELETE"} for decision in decisions)
            or any("edit_decision" in row and str(row["edit_decision"]).upper() != decision
                   for row, decision in zip(rows, decisions))):
        raise SamplingContractError("T04 G0 UNSUPPORTED: source sampling requires a single KEEP segment")
    row = keeps[0]
    spec = row.get("spec")
    if (row.get("layer", "primary") != "primary" or row.get("source") != "edit"
            or not isinstance(spec, dict) or set(spec) - {"input_id", "in_sec", "out_sec"}
            or set(row).intersection({"speed", "rate", "playback_rate", "speed_ratio", "reverse", "transform"})):
        raise SamplingContractError("T04 G0 UNSUPPORTED: source sampling requires an unmodified primary edit")
    tracks = plan.get("tracks")
    if ((tracks is not None and (not isinstance(tracks, dict) or any(tracks.values())))
            or plan.get("entities") or plan.get("timeline_offsets")):
        raise SamplingContractError("T04 G0 UNSUPPORTED: source sampling requires an edit without added layers or timeline offsets")
    try:
        start, end = Fraction(str(spec["in_sec"])), Fraction(str(spec["out_sec"]))
        program_start = Fraction(str(row.get("program_in_sec", 0)))
        duration = Fraction(str(row.get("target_sec", end - start)))
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise SamplingContractError("T04 G0 UNKNOWN: invalid source or program interval") from exc
    if not 0 <= start < end or program_start != 0 or duration != end - start:
        raise SamplingContractError("T04 G0 UNSUPPORTED: source sampling requires a continuous edit without speed changes")
    references = plan.get("references") or []
    if references:
        if not isinstance(references, list):
            raise SamplingContractError("T04 G0 UNKNOWN: invalid source references")
        matches = [ref for ref in references if isinstance(ref, dict) and ref.get("id") == spec.get("input_id")]
        if (len(matches) != 1 or not matches[0].get("source")
                or (project / str(matches[0]["source"])).resolve() != source.resolve()):
            raise SamplingContractError("T04 G0 UNKNOWN: primary input differs from the observed source")
    return start, end


def _file_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _source_version(source: Path) -> tuple:
    stat = source.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _observed_still(source: Path, runner) -> bool:
    demuxer = STILL_DEMUXERS.get(source.suffix.lower())
    if not demuxer:
        return False
    command = ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format",
               "-show_entries", "stream=codec_type,nb_read_frames:format=format_name",
               "-of", "json", str(source)]
    result = runner(command, capture=True)
    if result.returncode or result.stderr.strip():
        raise ValueError("image probe reported a decode error")
    data = json.loads(result.stdout)
    return (data.get("format", {}).get("format_name") == demuxer
            and data.get("streams") == [{"codec_type": "video", "nb_read_frames": "1"}])


def _observe(source, runner, *, bind_bytes=False, allow_still=False):
    from t04_sampling import inspect_source

    try:
        original = _source_version(source)
        source_sha256 = _file_digest(source) if bind_bytes else None
        observation = None if allow_still and _observed_still(source, runner) else inspect_source(source, runner=runner)
        if original != _source_version(source) or (bind_bytes and
                (source_sha256 != _file_digest(source) or original != _source_version(source))):
            raise SamplingContractError("T04 G0 UNKNOWN: source identity changed during observation")
    except SamplingContractError:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise SamplingContractError(f"T04 G0 UNKNOWN: source presentation timestamps could not be observed for {source}: {exc}") from exc
    return observation, source_sha256


def _require_unmodified_cadence(source, observation, target_rate):
    classification = observation.get("classification")
    if classification not in {"CFR", "VFR"} or (classification == "CFR" and not observation.get("cfr_fps")):
        raise SamplingContractError(f"T04 G0 UNKNOWN: presentation cadence could not be determined for {source}")
    if classification != "CFR" or _target_rate(observation["cfr_fps"]) != target_rate:
        raise SamplingContractError(f"T04 G0 SOURCE_SAMPLING_REQUIRED: observed {classification} input {source} requires explicit source sampling at {target_rate} FPS")


def require_sampling(project: Path, plan: dict, settings: dict, *, source: Path, runner,
                     chunk_safe: bool = True, additional_sources=()) -> dict | None:
    """Decide whether the admitted legacy route preserves the observed source cadence."""
    from t04_sampling import SamplingError, video_filter_prefix

    sampling = declared_sampling(plan)
    effective_rate = _target_rate(settings.get("fps_rational", settings.get("fps")))
    if sampling is not None:
        if not chunk_safe or plan["chunk_cache"].get("enabled") is False:
            raise SamplingContractError("T04 G0 UNSUPPORTED: source sampling requires a supported Chunk render")
        declared_rate = _target_rate(plan["chunk_cache"]["timing_contract"]["fps"])
        if effective_rate != declared_rate:
            raise SamplingContractError("T04 G0 UNKNOWN: effective sampling FPS differs from the Plan timing contract")
        start, end = _source_range(project, plan, source)
    observation, source_sha256 = _observe(source, runner, bind_bytes=sampling is not None)
    if sampling is None:
        _require_unmodified_cadence(source, observation, effective_rate)
        for extra in dict.fromkeys(additional_sources):
            if extra != source:
                observed, _ = _observe(extra, runner, allow_still=True)
                if observed is not None:
                    _require_unmodified_cadence(extra, observed, effective_rate)
        return None
    if plan.get("source_hash", source_sha256) != source_sha256:
        raise SamplingContractError("T04 G0 UNKNOWN: observed source bytes differ from the Plan")
    classification = observation.get("classification")
    if classification not in {"CFR", "VFR"} or (classification == "CFR" and not observation.get("cfr_fps")):
        raise SamplingContractError("T04 G0 UNKNOWN: source presentation cadence could not be determined")
    if observation["stream_index"] != sampling["stream_index"] or observation["start_pts"] != 0 or observation["pts"][0] != 0:
        raise SamplingContractError("T04 G0 UNSUPPORTED: source sampling v1 requires stream 0 with a zero presentation origin")
    pts = observation["pts"]
    if start / Fraction(observation["time_base"]) not in pts:
        raise SamplingContractError("T04 G0 UNSUPPORTED: source sampling v1 requires the in-point to match an observed presentation timestamp")
    try:
        video_filter_prefix(observation, start, end)
    except SamplingError as exc:
        raise SamplingContractError(f"T04 G0 UNKNOWN: source window is not supported by the observed presentation timestamps: {exc}") from exc
    return {**sampling,
            "target_fps": {"num": effective_rate.numerator, "den": effective_rate.denominator},
            "target_fps_source": "plan.chunk_cache.timing_contract.fps",
            "source_range": {"start": str(start), "end": str(end)},
            "source_observation": {"classification": classification, "cfr_fps": observation.get("cfr_fps"),
                                   "time_base": observation["time_base"], "start_pts": observation["start_pts"], "end_pts": observation["end_pts"],
                                   "presentation_frame_count": len(pts), "sha256": source_sha256,
                                   "pts_sha256": hashlib.sha256(json.dumps(pts, separators=(",", ":")).encode()).hexdigest()}}
