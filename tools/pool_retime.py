"""Rational A/V retiming at asset intake, before speech analysis and 1:1 editing."""
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import re

from t04_contract import CLOCK_ALIASES
from t04_sampling import inspect_source, encoder_observation_args, _encoder_observation
from t05_audio_observation import source_stream, observe_aac

VERSION = "pool-cfr-atempo-1"
AUDIO_HZ = 48000


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("expected rational time")
    try:
        return Fraction(str(value))
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("invalid rational time") from exc


def _rate(tf):
    if (not isinstance(tf, dict) or set(tf) != {"kind", "rate", "audio"}
            or tf["kind"] != "SPEED" or tf["audio"] != "preserve_pitch"):
        raise ValueError("use SPEED with an explicit rational rate and audio=preserve_pitch")
    speed = _number(tf["rate"])
    if speed == 1 or not Fraction(1, 2) <= speed <= 2 or speed.denominator > 1000:
        raise ValueError("use a bounded non-unit rate between 1/2 and 2")
    return speed


def _grid(start, end, fps, speed):
    left, right = _number(start), _number(end)
    target = (right - left) / speed
    if (not 0 <= left < right or right - left > 60 or target < Fraction(1, 10)
            or type(fps) is not int or not 1 <= fps <= 60
            or any((time * unit).denominator != 1 for time in (left, right, target)
                   for unit in (fps, AUDIO_HZ, 10**6))):
        raise ValueError("speed trim and output must be exact on the frame, sample and brief grids")
    return {"fps": fps, "raw_frames": [int(t * fps) for t in (left, right)],
            "raw_samples": [int(t * AUDIO_HZ) for t in (left, right)],
            "frames": int(target * fps), "samples": int(target * AUDIO_HZ)}


def normalize(asset, fps, policy):
    unsupported = (CLOCK_ALIASES | {"effect"}).intersection(asset)
    if unsupported:
        raise ValueError("unsupported asset clock fields: " + ", ".join(sorted(unsupported)))
    if "time_transform" not in asset:
        if "pool_duration" in asset:
            raise ValueError("pool_duration is derived only from an explicit speed transform")
        return
    if asset["kind"] != "video" or policy != "preserve_source":
        raise ValueError("speed requires video with original sound")
    if asset.get("speech_transcript") is not None:
        raise ValueError("speed requires speech analysis of the actual retimed Pool")
    speed = _rate(asset["time_transform"])
    grid = _grid(asset["in_sec"], asset["out_sec"], fps, speed)
    duration = grid["samples"] / AUDIO_HZ
    if "pool_duration" in asset and _number(asset["pool_duration"]) != _number(duration):
        raise ValueError("derived pool_duration mismatch")
    asset["pool_duration"] = duration
    asset["time_transform"]["rate"] = str(speed)


def _indices(grid, speed):
    return [grid["raw_frames"][0] + int(n * speed) for n in range(grid["frames"])]


def filters(asset, target, source, runner, observation):
    """Validate both source clocks before applying an exact floor selection."""
    speed, fps = _rate(asset["time_transform"]), target["fps"]
    grid = _grid(asset["in_sec"], asset["out_sec"], fps, speed)
    raw = inspect_source(source, runner=runner)
    sound = source_stream(source, runner=runner)
    first, stop = grid["raw_frames"]
    begin, end = grid["raw_samples"]
    if (raw["start_pts"] != 0 or raw["cfr_fps"] != str(fps) or stop > len(raw["pts"])
            or raw["end_pts"] is None or raw["end_pts"] * Fraction(raw["time_base"]) < Fraction(stop, fps)
            or sound["sample_rate"] != AUDIO_HZ or sound["channel_layout"] not in {"mono", "stereo"}
            or sound["start_pts"] != 0 or sound["effective_start_sample"] != 0 or sound["effective_end_sample"] < end):
        raise ValueError("speed requires measured zero-origin target CFR and complete 48 kHz mono/stereo")
    # For output n, keep the last input frame with ceil(frame / rate) <= n.
    vf = (f"trim=start_frame={first}:end_frame={stop},tpad=stop_mode=clone:stop=2,"
          f"settb=1/{fps * speed.numerator},setpts=N*{speed.denominator},"
          f"fps={fps}:start_time=0:round=up,trim=end_frame={grid['frames']},setpts=N,")
    # Guard the first overlap window and supply a finite silent right handle.
    # Neither the nominal ratio nor the resulting sample count proves word timing.
    af = (f"atrim=start_sample={begin}:end_sample={end},asetpts=N/SR/TB,"
          f"adelay=1024S:all=1,apad=pad_len=4800,atempo={float(speed):.15g},"
          f"atrim=end_sample={grid['samples']},asetpts=N/SR/TB")
    return vf, af, encoder_observation_args(observation), (raw, sound, grid, speed)


def measure_output(path, fps, frames, samples, runner):
    output = inspect_source(path, runner=runner)
    audio = observe_aac(path, runner=runner)
    pcm = audio["effective_pcm"]
    if (output["start_pts"] != 0 or output["cfr_fps"] != str(fps) or len(output["pts"]) != frames
            or output["end_pts"] is None or output["end_pts"] * Fraction(output["time_base"]) != Fraction(frames, fps)
            or pcm["sample_rate"] != AUDIO_HZ or pcm["start_sample"] != 0 or pcm["end_sample"] != samples):
        raise ValueError("retimed output has incorrect video or effective audio interval")
    return {"decoded_frames": frames, "time_base": output["time_base"],
            "pcm": pcm, "priming": audio["priming"]}


def observe(context, path, observation, runner):
    raw, sound, grid, speed = context
    fps = grid["fps"]
    rows = _encoder_observation(observation, Fraction(raw["time_base"]), raw["pts"],
                                *grid["raw_frames"], Fraction(fps), grid["frames"])
    if [row["ni"] for row in rows] != _indices(grid, speed):
        raise ValueError("speed encoder input did not follow the exact frame selection")
    return {"version": VERSION, "grid": grid, "rate": str(speed),
            "video_time_base": raw["time_base"], "video_stream": raw["stream_index"],
            "source_pts": [row["ptsi"] for row in rows],
            "encoder_sha256": sha256(Path(observation).read_bytes()).hexdigest(),
            "raw_audio": {name: sound[name] for name in ("time_base", "stream_index", "sample_rate",
                          "effective_start_sample", "effective_end_sample")},
            "output": measure_output(path, fps, grid["frames"], grid["samples"], runner)}


def binding(mapping):
    """Bind Plan to paths relative to this Job and all affected pool placements."""
    rows = [{key: row.get(key) for key in ("asset_id", "input_sha256", "input_in_sec", "input_out_sec",
             "source_pool_in_sec", "source_pool_out_sec", "program_frames", "program_samples_48000",
             "prepared_sha256", "time_transform", "audio_treatment", "retime_receipt")}
            for row in mapping if "retime_receipt" in row or row.get("audio_treatment") == "tempo_adjusted"]
    if not rows:
        return {}
    return {"pool_retime_sha256": sha256(json.dumps(rows, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()}


def _sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def projection(row, record):
    proof = record["retime"]
    speed = _rate(row["time_transform"])
    grid = _grid(row["input_in_sec"], row["input_out_sec"], proof["grid"]["fps"], speed)
    output, sound, fps = proof["output"], proof["raw_audio"], grid["fps"]
    pcm = output["pcm"]
    base = _number(proof["video_time_base"])
    first, stop = (_number(row[key]) for key in ("source_pool_in_sec", "source_pool_out_sec"))
    if (proof["version"] != VERSION or proof["grid"] != grid or proof["rate"] != str(speed)
            or not _sha(record["sha256"]) or not _sha(record["input_sha256"])
            or record["sha256"] != row["prepared_sha256"] or record["input_sha256"] != row["input_sha256"]
            or record["audio_treatment"] != "tempo_adjusted" or row["audio_treatment"] != "tempo_adjusted"
            or first < 0 or (first * fps).denominator != 1 or (first * AUDIO_HZ).denominator != 1
            or (stop-first)*fps != grid["frames"] or (stop-first)*AUDIO_HZ != grid["samples"]
            or row["program_frames"] != [first * fps, stop * fps]
            or row["program_samples_48000"] != [first * AUDIO_HZ, stop * AUDIO_HZ]
            or not _sha(proof["encoder_sha256"]) or base <= 0
            or proof["source_pts"] != [Fraction(i, fps) / base for i in _indices(grid, speed)]
            or sound["sample_rate"] != AUDIO_HZ or sound["effective_start_sample"] != 0
            or sound["effective_end_sample"] < grid["raw_samples"][1]
            or output["decoded_frames"] != grid["frames"] or not _sha(pcm["sha256"])
            or pcm["sample_rate"] != AUDIO_HZ or pcm["start_sample"] != 0 or pcm["end_sample"] != grid["samples"]):
        raise ValueError("retimed source receipt no longer matches the pool")
    return proof


def verify(plan, manifest, read):
    rows = manifest.get("mapping", [])
    expected = binding(rows)
    if plan.get("pool_retime_sha256") != expected.get("pool_retime_sha256"):
        raise ValueError("Plan and retimed pool binding differ")
    verified = {}
    for row in rows:
        if "retime_receipt" not in row and row.get("audio_treatment") != "tempo_adjusted":
            continue
        ref = row["retime_receipt"]
        if not re.fullmatch(r"cache/studio_assets/[0-9a-f]{64}\.json", ref["path"]):
            raise ValueError("invalid retime receipt path")
        data = read(ref["path"])
        if not data or sha256(data).hexdigest() != ref["sha256"]:
            raise ValueError("asset retime receipt missing or changed")
        key = row["asset_id"]
        if key in verified:
            raise ValueError("duplicate retimed asset id")
        verified[key] = projection(row, json.loads(data.decode("utf-8-sig")))
    return verified
