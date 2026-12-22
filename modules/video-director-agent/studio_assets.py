"""Bounded local asset preparation for the existing Director, never a renderer.

PHOTO_MOTION moves the viewport over the supplied still; it does not generate
subject action, documentary evidence, dialogue, transcripts, or a final master.
"""
from __future__ import annotations

import copy
import math
import os
import re
import shutil
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path

MODULE = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE.parents[1] / "tools"))
sys.path.insert(0, str(MODULE.parent / "video-reviewer-agent"))
import chunk_cache as chunks
import video_workflow as p0
import media_policy
import pool_retime
from workflow_orchestrator import heavy_slot

VERSION = "1.0.0"
RECIPE = "bounded-photo-viewport-and-normalize-v1"
AUDIO_ADAPTER_VERSION = "local-timeline-audio-v1"
SPEECH_ADAPTER_VERSION = "supplied-speech-timeline-v1"
MAX_BYTES = 128 * 1024 * 1024
EXTENSIONS = {
    "image": {".png", ".jpg", ".jpeg", ".webp", ".bmp"},
    "video": {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"},
    "audio": {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"},
}


class StudioAssetError(RuntimeError):
    pass


def _number(value, label, low, high, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StudioAssetError(label + " must be a finite number")
    if not math.isfinite(value) or not low <= value <= high or (integer and int(value) != value):
        raise StudioAssetError(label + " out of bounds")
    return int(value) if integer else float(value)


def _local_path(raw, base=None):
    if not isinstance(raw, (str, Path)) or not str(raw).strip():
        raise StudioAssetError("local file path required")
    value = str(raw)
    if value.startswith(("\\\\", "//")) or "://" in value or (
        re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value) and not re.match(r"^[A-Za-z]:[\\/]", value)
    ):
        raise StudioAssetError("URL/UNC/device paths prohibited")
    path = Path(value)
    if not path.is_absolute() and base is not None:
        path = Path(base) / path
    try:
        path = media_policy.local_file(path)
    except (OSError, ValueError) as exc:
        raise StudioAssetError(str(exc)) from exc
    if str(path).startswith(("\\\\", "//")):
        raise StudioAssetError("resolved UNC paths prohibited")
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4:
            raise StudioAssetError("network drive prohibited")
    return path


def validate_brief(value, base):
    """Validate without running a media decoder or requesting a credential."""
    if not isinstance(value, dict):
        raise StudioAssetError("brief must be an object")
    brief = copy.deepcopy(value)
    mode = brief.get("mode", "auto")
    if mode not in {"auto", "VIDEO_PRODUCTION", "IMAGE_TO_VIDEO", "HYBRID"}:
        raise StudioAssetError("invalid mode")
    # Natural-language routing belongs to Director. Missing intent must never
    # silently downgrade a requested subject action to static viewport motion.
    motion_type = brief.get("motion_type")
    if motion_type is None and isinstance(brief.get('assets'), list) and not any(
            isinstance(row, dict) and row.get('kind') == 'image' for row in brief['assets']):
        # Legacy video/audio-only briefs do not animate stills. Preserve their
        # existing contract; require explicit intent whenever an image is used.
        motion_type = 'PHOTO_MOTION'
    if motion_type not in {"PHOTO_MOTION", "GENERATIVE_IMAGE_TO_VIDEO"}:
        raise StudioAssetError("invalid motion_type")
    if brief.get("audio_policy") not in {"intentional_silence", "preserve_source"}:
        raise StudioAssetError("explicit audio_policy required")
    profile = brief.get("content_profile", "unknown")
    if profile not in {"non_dialogue", "dialogue", "unknown"}:
        raise StudioAssetError("invalid content_profile")
    if not isinstance(brief.get("goal"), str) or not brief["goal"].strip():
        raise StudioAssetError("goal required")
    target = brief.get("target")
    if not isinstance(target, dict):
        raise StudioAssetError("target required")
    width = _number(target.get("width"), "width", 240, 1920, True)
    height = _number(target.get("height"), "height", 240, 1920, True)
    fps = _number(target.get("fps"), "fps", 1, 60, True)
    if width % 2 or height % 2 or width * height > 2073600:
        raise StudioAssetError("target must have even dimensions and at most 2073600 pixels")
    supplied = brief.get("budgets", {})
    if not isinstance(supplied, dict):
        raise StudioAssetError("budgets must be an object")
    limits = {"timeout_seconds": (180, 1, 180), "max_output_bytes": (MAX_BYTES, 1024 * 1024, MAX_BYTES),
              "max_candidates": (1, 1, 3), "max_attempts": (2, 1, 2)}
    if set(supplied) - set(limits):
        raise StudioAssetError("unknown budget field")
    budgets = {key: _number(supplied.get(key, default), key, low, high, True)
               for key, (default, low, high) in limits.items()}
    assets = brief.get("assets")
    if not isinstance(assets, list) or not 1 <= len(assets) <= 16:
        raise StudioAssetError("assets must contain 1..16 local inputs")
    seen, normalized = set(), []
    for row in assets:
        if not isinstance(row, dict):
            raise StudioAssetError("asset must be an object")
        asset = copy.deepcopy(row)
        sid = asset.get("id")
        if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid) or sid in seen:
            raise StudioAssetError("asset id missing, duplicate, or invalid")
        seen.add(sid)
        kind = asset.get("kind")
        if kind not in EXTENSIONS:
            raise StudioAssetError("invalid asset kind")
        path = _local_path(asset.get("path"), base)
        if path.suffix.lower() not in EXTENSIONS[kind]:
            raise StudioAssetError("unsupported local media extension for " + kind)
        rights = asset.get("rights")
        if not isinstance(rights, dict) or rights.get("editable") is not True or not all(
            isinstance(rights.get(key), str) and rights[key].strip() for key in ("basis", "source")
        ):
            raise StudioAssetError("rights require editable=true, basis, and source")
        sha = p0.sha256_file(path)
        if asset.get("sha256") is not None and asset["sha256"] != sha:
            raise StudioAssetError("input SHA256 mismatch: " + sid)
        start = _number(asset.get("in_sec", 0), "in_sec", 0, 86400)
        duration = _number(asset.get("duration", 3), "duration", 0.1, 60)
        end = _number(asset.get("out_sec", start + duration), "out_sec", 0.1, 86460)
        if not .1 <= end - start <= 60 or ("duration" in asset and abs(end - start - duration) > .001):
            raise StudioAssetError("asset trim/duration inconsistent or unbounded")
        if kind == "image" and start != 0:
            raise StudioAssetError("still image in_sec must be zero")
        motion = asset.get("motion", "push_in")
        if motion not in {"push_in", "pull_out", "pan_left", "pan_right"}:
            raise StudioAssetError("invalid photo motion")
        if "text" in asset and (not isinstance(asset["text"], str) or len(asset["text"]) > 2000):
            raise StudioAssetError("text must be plain text of at most 2000 characters")
        if kind == "video" and "content_profile" in asset and asset['content_profile'] not in {"non_dialogue", "dialogue", "unknown"}:
            raise StudioAssetError("invalid video content_profile")
        if kind == "audio":
            if asset.get("role") not in {"music", "narration", "audio"}:
                raise StudioAssetError("audio requires an explicit music/narration/audio role")
            asset["program_in_sec"] = _number(asset.get("program_in_sec"), "audio program_in_sec", 0, 180)
            asset["gain"] = _number(asset.get("gain"), "audio gain (linear amplitude)", 0, 2)
            if asset.get("content_profile", "unknown") not in {"non_dialogue", "dialogue", "unknown"}:
                raise StudioAssetError("invalid audio content_profile")
            asset["content_profile"] = asset.get("content_profile", "unknown")
            if asset["gain"] == 0 and (asset["role"] == "narration" or asset["content_profile"] != "non_dialogue"):
                raise StudioAssetError("muted speech cannot be registered as dialogue")
        asset.update(path=str(path), sha256=sha, in_sec=start, out_sec=end,
                     duration=round(end - start, 6), motion=motion)
        try:
            pool_retime.normalize(asset, fps, brief["audio_policy"])
        except ValueError as exc:
            raise StudioAssetError(f"{sid}: {exc}") from exc
        if asset.get("speech_transcript") is not None:
            if kind == "image":
                raise StudioAssetError("a still image cannot supply a speech transcript")
            supplied = asset["speech_transcript"]
            if not isinstance(supplied, dict) or supplied.get("timebase") != "asset_source" or supplied.get("complete_for_trim") is not True:
                raise StudioAssetError("speech_transcript requires asset_source timebase and complete_for_trim=true")
            if not isinstance(supplied.get("basis"), str) or not supplied["basis"].strip():
                raise StudioAssetError("speech transcript provenance basis required")
            for field in ("segments", "words"):
                if supplied.get(field):
                    transcript = _local_path(supplied[field], base)
                    if transcript.suffix.lower() not in ({".srt", ".json"} if field == "segments" else {".json"}):
                        raise StudioAssetError("unsupported supplied transcript format")
                    actual_hash = p0.sha256_file(transcript)
                    if supplied.get(field + "_sha256", actual_hash) != actual_hash:
                        raise StudioAssetError("supplied transcript SHA256 mismatch")
                    supplied[field], supplied[field + "_sha256"] = str(transcript), actual_hash
            if not supplied.get("segments"):
                raise StudioAssetError("supplied transcript segments required")
            speech_rows(asset)  # Validate text and timing without decoding media.
        normalized.append(asset)
    visual_duration = 0.0
    for row in normalized:
        if row["kind"] == "audio":
            continue
        if "time_transform" in row and any((Fraction(str(visual_duration))*unit).denominator != 1
                                           for unit in (fps, 48000)):
            raise StudioAssetError("retimed asset must start on the frame and PCM grids")
        visual_duration = round(visual_duration + row.get("pool_duration", row["duration"]), 6)
    if not visual_duration or visual_duration > 180:
        raise StudioAssetError("source pool exceeds 180 seconds")
    for asset in normalized:
        if asset["kind"] == "audio":
            if brief["audio_policy"] == "intentional_silence":
                raise StudioAssetError("intentional_silence cannot contain an explicit audio track")
            if asset["program_in_sec"] + asset["duration"] > visual_duration + .001:
                raise StudioAssetError("audio track exceeds the visual timeline")
    kinds = {row["kind"] for row in normalized}
    if any(row.get("speech_transcript") or (row["kind"] == "video" and row.get("content_profile") in {"dialogue", "unknown"}) or (row["kind"] == "audio" and
           (row["role"] == "narration" or row["content_profile"] != "non_dialogue")) for row in normalized):
        profile = "dialogue"  # Delivered narration is speech, even over silent photographs.
    resolved = "IMAGE_TO_VIDEO" if kinds == {"image"} else "VIDEO_PRODUCTION" if kinds == {"video"} else "HYBRID"
    if mode == "IMAGE_TO_VIDEO" and kinds - {"audio"} != {"image"}:
        raise StudioAssetError("IMAGE_TO_VIDEO requires only images")
    brief.update(mode=resolved if mode == "auto" else mode, motion_type=motion_type,
                 content_profile=profile, assets=normalized, target={"width": width, "height": height, "fps": fps}, budgets=budgets)
    return brief


def tool_versions(director_module):
    """Binary hashes fingerprint installed tool versions without executing them."""
    result = {"adapter": VERSION, "recipe": RECIPE, "director": director_module.VERSION,
              "chunk_cache": chunks.CHUNK_CACHE_VERSION, "chunk_code_sha256": p0.sha256_file(Path(chunks.__file__))}
    for name in ("ffmpeg", "ffprobe", "ovs"):
        found = shutil.which(name)
        result[name] = {"path": str(Path(found).absolute()), "sha256": p0.sha256_file(Path(found))} if found else {"available": False}
    for name in ("VIDEO_OVS_NODE", "VIDEO_OVS_CLI", "VIDEO_OVS_PRELOAD", "OVS_FFMPEG_PATH", "OVS_FFPROBE_PATH"):
        if os.environ.get(name):
            entry = _local_path(os.environ[name])
            result[name] = {"path": str(entry), "sha256": p0.sha256_file(entry)}
    return result


def asset_cache_key(asset, target, audio_policy, versions):
    return p0.sha256_json({"asset": asset, "target": target, "audio_policy": audio_policy, "tools": versions, "recipe": RECIPE})


def _task_tool_versions(director_module, brief):
    versions = tool_versions(director_module)
    if any(row["kind"] == "audio" for row in brief["assets"]):
        versions["audio_adapter"] = AUDIO_ADAPTER_VERSION
    if any(row.get("speech_transcript") for row in brief["assets"]):
        versions["speech_adapter"] = SPEECH_ADAPTER_VERSION
    if any("time_transform" in row for row in brief["assets"]):
        versions["retime"] = {"version": pool_retime.VERSION,
                              "adapter_sha256": p0.sha256_file(Path(__file__)),
                              "retime_sha256": p0.sha256_file(Path(pool_retime.__file__))}
    return versions


def audio_requires_speech_review(brief):
    return any(row["kind"] == "audio" and (row["role"] == "narration" or row["content_profile"] != "non_dialogue")
               for row in brief["assets"])


def speech_rows(asset):
    """Read supplied timing evidence; never infer words or claim an ASR run."""
    supplied = asset.get("speech_transcript") or {}
    if not supplied:
        return [], []
    for field in ("segments", "words"):
        if supplied.get(field) and p0.sha256_file(_local_path(supplied[field])) != supplied[field + "_sha256"]:
            raise StudioAssetError("supplied transcript changed: " + asset["id"])
    path = Path(supplied["segments"])
    payload = p0.parse_srt(path) if path.suffix.lower() == ".srt" else p0.read_json(path)
    rows = payload.get("segments") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        raise StudioAssetError("supplied transcript contains no segments")
    normalized = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("text"), str) or not row["text"].strip():
            raise StudioAssetError("supplied speech text missing")
        start = _number(row.get("start"), "transcript start", 0, 86460)
        end = _number(row.get("end"), "transcript end", 0, 86460)
        if end <= start:
            raise StudioAssetError("supplied speech timing invalid")
        if start < asset["out_sec"] and end > asset["in_sec"]:
            if start < asset["in_sec"] - .001 or end > asset["out_sec"] + .001:
                raise StudioAssetError("asset trim cuts through supplied speech; adjust trim or provide exact cut evidence")
            normalized.append({"start": start, "end": end, "text": row["text"]})
    if not normalized:
        raise StudioAssetError("supplied transcript has no speech inside the selected trim")
    words = p0.flatten_words(p0.read_json(Path(supplied["words"]))) if supplied.get("words") else []
    return normalized, [word for word in words if asset["in_sec"] <= word["start"] < word["end"] <= asset["out_sec"]]


def intake_assets(brief_file, jobs, director_module, strict_selection=True):
    original = _local_path(brief_file)
    raw = director_module.read(original)
    from topic_guard import require
    selection = raw.get('selection')
    guard = require(selection, media_hashes=[r.get('sha256') for r in raw.get('assets', []) if r.get('sha256')])
    brief = validate_brief(raw, original.parent)
    if guard is not None:
        guard = require(selection, media_hashes=[r['sha256'] for r in brief['assets']])
    versions = _task_tool_versions(director_module, brief)
    brief_hash = p0.sha256_json(brief)
    input_hashes = [{"id": row["id"], "path": row["path"], "sha256": row["sha256"]} for row in brief["assets"]]
    raw_hash = p0.sha256_file(original)
    task_hash = p0.sha256_json({"brief": brief, "brief_file_sha256": raw_hash, "tools": versions, "input_hashes": input_hashes})
    root = Path(jobs).absolute()
    if str(root).startswith(("\\\\", "//")) or "," in str(root):
        raise StudioAssetError("jobs must be a local path without commas")
    job = root / ("vd-assets-" + task_hash[:24])
    manifest = job / "job_manifest.json"
    if manifest.exists():
        if director_module.read(manifest).get("studio_task", {}).get("task_hash") != task_hash:
            raise StudioAssetError("asset Job identity collision")
        return job
    job.mkdir(parents=True, exist_ok=True)
    for folder in ("research", "subtitles", "qa", "history", "work"):
        (job / folder).mkdir(exist_ok=True)
    snapshot = job / "studio_brief.json"
    director_module.write(snapshot, brief)
    task = {"mode": brief["mode"], "motion_type": brief["motion_type"], "brief": brief,
            "brief_path": str(original), "brief_file_sha256": raw_hash, "brief_hash": brief_hash,
            "brief_snapshot_path": str(snapshot), "input_hashes": input_hashes, "task_hash": task_hash,
            "original_image_hashes": {row["id"]: row["sha256"] for row in brief["assets"] if row["kind"] == "image"},
            "recipe": RECIPE, "budget": brief["budgets"], "tool_versions": versions, "status": "INTAKEN"}
    identity = {"platform": "local_assets", "video_id": None, "task_hash": task_hash}
    initial = {"schema_version": 1, "agent": "AI Video Director", "version": director_module.VERSION,
               "job_id": job.name, "source_url": "local-assets:" + task_hash, "identity": identity,
               "state": "NEW", "created_at": director_module.now(), "stages": {}, "audit": [],
               "studio_task": task, "next_action": {"kind": "STUDIO_ASSET_PREPARE"}}
    initial.update(selection=selection, selection_guard=guard)
    initial["stages"]["intake"] = {"input": {"brief_hash": brief_hash, "input_hashes": input_hashes},
        "outputs": [str(snapshot)], "output_hashes": {str(snapshot): p0.sha256_file(snapshot)},
        "status": "DONE", "error": None, "evidence": [identity], "dependencies": [],
        "cache_key": task_hash, "checkpoint": "job_created", "result": {"job": str(job)}, "attempts": 0}
    director_module.write(manifest, initial)
    from studio_profiles import record as record_profile
    initial['profile_snapshot']=record_profile(job, mode='image-to-video')
    director_module.write(manifest, initial)
    p0.save_state(job, p0.load_state(job))
    return job


def _verify_inputs(task):
    if p0.sha256_file(_local_path(task["brief_path"])) != task["brief_file_sha256"]:
        raise StudioAssetError("brief file changed; intake a new Job")
    if p0.sha256_json(task["brief"]) != task["brief_hash"]:
        raise StudioAssetError("persisted brief hash mismatch")
    snapshot = p0.read_json(_local_path(task["brief_snapshot_path"]))
    if snapshot != task["brief"]:
        raise StudioAssetError("brief snapshot changed")
    current = [{"id": row["id"], "path": row["path"], "sha256": p0.sha256_file(_local_path(row["path"]))}
               for row in task["brief"]["assets"]]
    if current != task["input_hashes"] or any(a["sha256"] != b["sha256"] for a, b in zip(current, task["brief"]["assets"])):
        raise StudioAssetError("input changed; intake a new Job")
    for asset in task["brief"]["assets"]:
        if asset.get("speech_transcript"):
            speech_rows(asset)
    identity = {"brief": task["brief"], "brief_file_sha256": task["brief_file_sha256"],
                "tools": task["tool_versions"], "input_hashes": task["input_hashes"]}
    if p0.sha256_json(identity) != task["task_hash"]:
        raise StudioAssetError("persisted task hash mismatch")


def photo_filter(asset, target):
    """Frame-indexed real zoompan; keep text for Director SUBTITLE entities."""
    width, height, fps = (target[key] for key in ("width", "height", "fps"))
    frames = max(2, round(asset["duration"] * fps))
    progress = f"min(on/{frames - 1},1)"
    zoom, x, y = f"1+0.12*{progress}", "iw/2-iw/zoom/2", "ih/2-ih/zoom/2"
    if asset["motion"] == "pull_out":
        zoom = f"1.12-0.12*{progress}"
    elif asset["motion"] in {"pan_left", "pan_right"}:
        zoom = "1.12"
        x = f"(iw-iw/zoom)*{'(1-' + progress + ')' if asset['motion'] == 'pan_left' else progress}"
    return (f"scale={width * 2}:{height * 2}:force_original_aspect_ratio=increase,"
            f"crop={width * 2}:{height * 2},zoompan=z='{zoom}':x='{x}':y='{y}':"
            f"d=1:s={width}x{height}:fps={fps},setsar=1,format=yuv420p")


def _probe(director, path, timeout):
    def audited_run(argv, cwd=None, capture=False):
        argv = [argv[0], "-threads", "2", "-protocol_whitelist", "file,pipe", *argv[1:]]
        return subprocess.CompletedProcess(argv, 0, stdout=director.command(argv, "asset_probe", timeout=timeout()), stderr="")
    return chunks.probe(Path(path), runner=audited_run)


def _check_probe(info, target, duration):
    if (info.get("width") != target["width"] or info.get("height") != target["height"] or
        abs(info.get("fps", 0) - target["fps"]) > .01 or not info.get("has_audio") or
        info.get("audio_codec") != "aac" or abs(info.get("duration", 0) - duration) > max(.15, 2 / target["fps"])):
        raise StudioAssetError("prepared source does not match target, duration, or AAC contract")


def source_mapping(asset, clip, info, cursor, treatment):
    """A truthful source map, including the limits of a supplied still."""
    duration = float(asset.get("pool_duration", asset["duration"]))
    kind = "PHOTO_MOTION" if asset["kind"] == "image" else "VIDEO_NORMALIZED"
    return {"asset_id": asset["id"], "kind": asset["kind"], "input_path": asset["path"],
        **({"time_transform": asset["time_transform"]} if "time_transform" in asset else {}),
        "input_sha256": asset["sha256"], "input_in_sec": asset["in_sec"], "input_out_sec": asset["out_sec"],
        "source_pool_in_sec": round(cursor, 6), "source_pool_out_sec": round(cursor + duration, 6),
        "duration": duration, "prepared_path": str(clip), "prepared_sha256": p0.sha256_file(clip),
        "preparation_kind": kind, "motion": asset["motion"] if asset["kind"] == "image" else None,
        "rights": asset["rights"], "text": asset.get("text"), "is_real_documentary": False if asset["kind"] == "image" else None,
        "is_model_motion": False, "generated_subject_action": False, "audio_treatment": treatment,
        "provenance_note": "viewport motion over a supplied still; not real documentary movement or model-generated subject action" if kind == "PHOTO_MOTION" else "normalized supplied video; documentary provenance unverified"}


def pool_filter(mapping, fps):
    """Keep the program clock independent of encoder delay and container tails."""
    from t05_audio_contract import sample_boundary
    filters = []
    cursor = Fraction(0)
    bounds = []
    for i, row in enumerate(mapping):
        end = cursor + Fraction(str(row["duration"]))
        start_frame, end_frame = (chunks.frame_boundary(t, {"fps": str(fps), "policy": "half_up"})
                                  for t in (cursor, end))
        first, stop = (sample_boundary(t, 48000) for t in (cursor, end))
        if start_frame >= end_frame or first >= stop:
            raise StudioAssetError("empty asset interval on the target grid")
        bounds.append({"program_frames":[start_frame,end_frame],"program_samples_48000":[first,stop]})
        filters.extend([f"[{i}:v:0]trim=end_frame={end_frame-start_frame},setpts=PTS-STARTPTS[v{i}]",
                        f"[{i}:a:0]atrim=end_sample={stop-first},asetpts=PTS-STARTPTS[a{i}]"])
        cursor = end
    for stream, flags, pts in (("v","v=1:a=0",f"setpts=N/({fps}*TB)"),("a","v=0:a=1","asetpts=N/SR/TB")):
        inputs = "".join(f"[{stream}{i}]" for i in range(len(mapping)))
        filters.append(f"{inputs}concat=n={len(mapping)}:{flags},{pts}[{stream}]")
    return ";".join(filters), bounds, float(cursor)


def prepare_assets(director):
    media_policy.require_isolated()
    director.mutable()
    task = director.m["studio_task"]
    _verify_inputs(task)
    brief, budget = task["brief"], task["budget"]
    if brief["motion_type"] == "GENERATIVE_IMAGE_TO_VIDEO":
        reason = "GENERATIVE_IMAGE_TO_VIDEO unavailable; PHOTO_MOTION is not model-generated action"
        task["status"] = "BLOCKED_BY_CAPABILITY"
        director.blocked("asset_prepare", {"task_hash": task["task_hash"]}, [], reason, ["intake"])
        director.m["next_action"] = {"kind": "BLOCKED_BY_CAPABILITY", "reason": reason}
        director.state("SOURCE_BLOCKED", reason)
        return {"status": "BLOCKED_BY_CAPABILITY", "reason": reason, "task_hash": task["task_hash"]}
    module = sys.modules[director.__class__.__module__]
    versions = _task_tool_versions(module, brief)
    if versions != task["tool_versions"]:
        raise StudioAssetError("tool versions changed; intake a new Job")
    if any(versions[name].get("available") is False for name in ("ffmpeg", "ffprobe", "ovs")):
        raise StudioAssetError("required local ffmpeg/ffprobe/ovs tool missing")
    prior = director.m["stages"].get("asset_prepare", {})
    if prior.get("status") == "FAILED" and prior.get("attempts", 0) >= budget["max_attempts"]:
        raise StudioAssetError("STOP RULE: asset preparation max_attempts exhausted")
    started = time.monotonic()
    def remaining():
        value = budget["timeout_seconds"] - (time.monotonic() - started)
        if value <= 0:
            raise StudioAssetError("asset preparation timeout budget exhausted")
        return value
    def retime_run(argv, *, capture):
        media_policy.require_isolated()
        argv = [argv[0], "-threads", "2", "-protocol_whitelist", "file,pipe", *argv[1:]]
        director.event("command", label="retime_observation", argv=argv)
        return chunks.run(argv, capture=capture, timeout=remaining())
    def execute():
        with heavy_slot("asset_prepare"):
            root = director.job / "cache/studio_assets"
            root.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(root).free < 2 * budget["max_output_bytes"] + 16 * 1024 * 1024:
                raise StudioAssetError("insufficient free disk for bounded asset preparation")
            task["status"] = "PREPARING"
            director.save()
            mapping, audio_mapping, clips, outputs, cursor = [], [], [], [], 0.0
            target = brief["target"]
            clip_cap = budget["max_output_bytes"] // (2 * len(brief["assets"]))
            for asset in brief["assets"]:
                remaining()
                key = asset_cache_key(asset, target, brief["audio_policy"], versions)
                if asset["kind"] == "audio":
                    audio_path = root / (key + ".m4a")
                    audio_meta = root / (key + "-audio.json")
                    cached_audio = p0.read_json(audio_meta) if audio_meta.is_file() else {}
                    intact_audio = (audio_path.is_file() and cached_audio.get("cache_key") == key and
                                    cached_audio.get("sha256") == p0.sha256_file(audio_path))
                    if not intact_audio:
                        original_probe = _probe(director, Path(asset["path"]), remaining)
                        if not original_probe["has_audio"] or asset["out_sec"] > original_probe["duration"] + .03:
                            raise StudioAssetError("audio trim exceeds actual source: " + asset["id"])
                        partial = root / (key + ".partial.m4a")
                        director.command(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-threads", "2",
                            "-protocol_whitelist", "file,pipe", "-ss", str(asset["in_sec"]), "-i", asset["path"],
                            "-map", "0:a:0", "-vn", "-t", str(asset["duration"]), "-af", "aresample=48000,asetpts=PTS-STARTPTS",
                            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-map_metadata", "-1",
                            "-fs", str(clip_cap), str(partial)], "asset_audio_" + asset["id"], timeout=remaining())
                        audio_probe = _probe(director, partial, remaining)
                        if (not audio_probe["has_audio"] or audio_probe["audio_codec"] != "aac" or
                            abs(audio_probe["duration"] - asset["duration"]) > .08 or not 0 < partial.stat().st_size <= clip_cap):
                            raise StudioAssetError("audio preparation duration/codec/byte contract failed")
                        partial.replace(audio_path)
                        p0.write_json(audio_meta, {"cache_key": key, "sha256": p0.sha256_file(audio_path), "probe": audio_probe})
                    audio_mapping.append({"asset_id": asset["id"], "kind": "audio", "preparation_kind": "AUDIO_TRACK",
                        "input_path": asset["path"], "input_sha256": asset["sha256"], "input_in_sec": asset["in_sec"],
                        "input_out_sec": asset["out_sec"], "duration": asset["duration"], "program_in_sec": asset["program_in_sec"],
                        "gain": asset["gain"], "role": asset["role"], "content_profile": asset["content_profile"],
                        "rights": asset["rights"], "prepared_path": str(audio_path), "prepared_sha256": p0.sha256_file(audio_path),
                        "source_pool_in_sec": None, "source_pool_out_sec": None, "dialogue_transcript_created": False})
                    outputs.extend([audio_path, audio_meta])
                    continue
                clip, metadata = root / (key + ".mp4"), root / (key + ".json")
                speed = "time_transform" in asset
                duration = asset.get("pool_duration", asset["duration"])
                observation = root / (key + "-encoder.txt")
                try:
                    cached = p0.read_json(metadata) if metadata.is_file() else {}
                except (OSError, ValueError, p0.WorkflowError):
                    cached = {}
                if not isinstance(cached, dict):
                    cached = {}
                intact = (cached.get("cache_key") == key and isinstance(cached.get("probe"), dict) and
                          ((cached.get("audio_treatment") == "tempo_adjusted" and observation.is_file()
                            and isinstance(cached.get("retime"), dict)
                            and p0.sha256_file(observation) == cached["retime"].get("encoder_sha256"))
                           if speed else cached.get("audio_treatment") in {
                               "preserved_source", "intentional_silence", "silence_padding_no_source_audio"}) and
                          clip.is_file() and 0 < clip.stat().st_size <= clip_cap and
                          p0.sha256_file(clip) == cached.get("sha256"))
                if intact:
                    info, treatment = cached["probe"], cached["audio_treatment"]
                else:
                    source = Path(asset["path"])
                    source_info = _probe(director, source, remaining) if asset["kind"] == "video" else {}
                    if source_info and asset["out_sec"] > source_info["duration"] + .03:
                        raise StudioAssetError("input trim exceeds source duration: " + asset["id"])
                    preserve = asset["kind"] == "video" and brief["audio_policy"] == "preserve_source" and source_info.get("has_audio")
                    treatment = "preserved_source" if preserve else "intentional_silence" if brief["audio_policy"] == "intentional_silence" else "silence_padding_no_source_audio"
                    temporary = root / (key + ".partial.mp4")
                    argv = ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-threads", "2", "-filter_threads", "2", "-protocol_whitelist", "file,pipe"]
                    audio_filter = "aresample=48000,apad"
                    encoder_args = []
                    if asset["kind"] == "image":
                        argv += ["-loop", "1", "-framerate", str(target["fps"]), "-i", str(source)]
                        video_filter = photo_filter(asset, target)
                    else:
                        prefix = ""
                        resample = f"fps={target['fps']},"
                        if speed:
                            if not preserve:
                                raise StudioAssetError("speed requires a complete source audio stream")
                            prefix, audio_filter, encoder_args, context = pool_retime.filters(
                                asset, target, source, retime_run, observation)
                            treatment = "tempo_adjusted"
                            argv += ["-xerror", "-i", str(source)]
                            resample = ""
                        else:
                            argv += ["-ss", str(asset["in_sec"]), "-i", str(source)]
                        video_filter = (prefix + f"scale={target['width']}:{target['height']}:force_original_aspect_ratio=decrease,"
                            f"pad={target['width']}:{target['height']}:(ow-iw)/2:(oh-ih)/2,{resample}setsar=1,format=yuv420p")
                    if not preserve:
                        argv += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                    argv += ["-map", "0:v:0", "-map", "0:a:0" if preserve else "1:a:0", "-vf", video_filter,
                        "-af", audio_filter, "-t", str(duration), "-r", str(target["fps"]), *encoder_args,
                        "-c:v", "libx264", "-preset", "veryfast", "-threads", "2", "-pix_fmt", "yuv420p",
                        "-b:v", str(min(4_000_000, max(100_000, int(clip_cap * 7 / duration) - 96000))),
                        "-c:a", "aac", "-b:a", "96k", "-ar", "48000", "-ac", "2", "-map_metadata", "-1",
                        "-movflags", "+faststart", "-fs", str(clip_cap), str(temporary)]
                    director.command(argv, "asset_normalize_" + asset["id"], timeout=remaining())
                    if not temporary.is_file() or not 0 < temporary.stat().st_size <= clip_cap:
                        raise StudioAssetError("prepared clip missing or exceeds byte budget")
                    info = _probe(director, temporary, remaining)
                    _check_probe(info, target, duration)
                    proof = ({"retime": pool_retime.observe(context, temporary, observation, retime_run)}
                             if speed else {})
                    temporary.replace(clip)
                    cached = {"cache_key": key, "sha256": p0.sha256_file(clip), "probe": info,
                              "audio_treatment": treatment, "input_sha256": asset["sha256"], **proof}
                    p0.write_json(metadata, cached)
                _check_probe(info, target, duration)
                mapping.append(source_mapping(asset, clip, info, cursor, treatment))
                if speed:
                    mapping[-1]["retime_receipt"] = {"path": metadata.relative_to(director.job).as_posix(),
                                                     "sha256": p0.sha256_file(metadata)}
                    outputs.append(observation)
                cursor = round(cursor + duration, 6)
                clips.append(clip)
                outputs.extend([clip, metadata])
            pool = root / (task["task_hash"] + "-pool.mp4")
            temporary_pool = root / (task["task_hash"] + "-pool.partial.mp4")
            graph, bounds, cursor = pool_filter(mapping, target["fps"])
            for row, interval in zip(mapping, bounds):
                row.update(interval)
                if "retime_receipt" in row:
                    pool_retime.projection(row, p0.read_json(director.job / row["retime_receipt"]["path"]))
            if len(clips) == 1:
                shutil.copyfile(clips[0], temporary_pool)
            else:
                director.command(["ffmpeg","-v","error","-xerror","-y",
                    *(v for clip in clips for v in ("-i",str(clip))),"-filter_complex",graph,
                    "-map","[v]","-map","[a]","-c:v","libx264","-pix_fmt","yuv420p","-preset","veryfast",
                    "-fps_mode","passthrough","-c:a","aac","-ar","48000","-ac","2",str(temporary_pool)],
                    "asset_source_pool",timeout=remaining())
            embedded_audio = bool(audio_mapping) and (brief["content_profile"] != "non_dialogue" or audio_requires_speech_review(brief))
            if embedded_audio:
                # A transcript cache must describe the bytes it is keyed by.
                # Mix speech into the pool before registering its source hash.
                from t05_audio_contract import prepare_pool_mix
                mixed_pool = root / (task["task_hash"] + "-speech-pool.partial.mp4")
                args, mix = prepare_pool_mix(director.job, temporary_pool, mixed_pool, audio_mapping,
                                             cursor, task["task_hash"], remaining())
                director.command(args, "asset_embed_speech_tracks", timeout=remaining())
                mixed_pool.replace(temporary_pool)
            if not temporary_pool.is_file() or temporary_pool.stat().st_size + sum(path.stat().st_size for path in clips) + sum(Path(row["prepared_path"]).stat().st_size for row in audio_mapping) > budget["max_output_bytes"]:
                raise StudioAssetError("source pool exceeds aggregate media byte budget")
            probe = _probe(director, temporary_pool, remaining)
            _check_probe(probe, target, cursor)
            if abs(probe["video_duration"]*target["fps"]-bounds[-1]["program_frames"][1]) > .01:
                raise StudioAssetError("prepared video clock differs from the declared program frame count")
            clock_evidence = {}
            if "retime" in versions:
                clock_evidence["pool_observation"] = pool_retime.measure_output(
                    temporary_pool, target["fps"], bounds[-1]["program_frames"][1],
                    bounds[-1]["program_samples_48000"][1], retime_run)
            temporary_pool.replace(pool)
            _verify_inputs(task)
            source_hash = p0.sha256_file(pool)
            map_path = root / (task["task_hash"] + "-mapping.json")
            p0.write_json(map_path, mapping + audio_mapping)
            source_manifest = director.job / "source_manifest.json"
            rights = {"editable": True, "basis": "per-input explicit rights declarations", "source": "local_assets", "inputs": [row["rights"] for row in brief["assets"]]}
            manifest = {"schema_version": 1, "source_url": director.m["source_url"], "status": "READY",
                "media_path": str(pool), "sha256": source_hash, "bytes": pool.stat().st_size, "probe": probe,
                "rights": rights, "timebase": {"kind": "local_asset_pool", "verified": True, "evidence": str(map_path)},
                "registered_at": p0.utc_now(), "transcript_path": None, "words_path": None,
                "task_hash": task["task_hash"], "brief_hash": task["brief_hash"], "input_hashes": task["input_hashes"],
                "mapping": mapping, "audio_mapping": audio_mapping, "motion_type": brief["motion_type"], "content_profile": brief["content_profile"],
                "audio_policy": brief["audio_policy"], "generated_subject_action": False, **clock_evidence}
            if embedded_audio:
                manifest["audio_tracks_embedded"] = True
                manifest["embedded_audio"] = {**mix, "source_sha256": source_hash}
            p0.write_json(source_manifest, manifest)
            task.update(status="PREPARED", source_sha256=source_hash, mapping_path=str(map_path))
            director.save()
            result = {"status": "PREPARED", "source_path": str(pool), "source_sha256": source_hash,
                "duration": cursor, "mapping": mapping, "audio_mapping": audio_mapping, "probe": probe, "source_manifest_path": str(source_manifest),
                "task_hash": task["task_hash"], "brief_hash": task["brief_hash"], "input_hashes": task["input_hashes"],
                "motion_type": brief["motion_type"], "content_profile": brief["content_profile"], "audio_policy": brief["audio_policy"]}
            if embedded_audio:
                result["embedded_audio_sha256"] = p0.sha256_json(manifest["embedded_audio"])
            return result, [*outputs, pool, map_path, source_manifest], [{"kind": "local_asset_preparation", "recipe": RECIPE,
                "no_asr_created": True, "generated_subject_action": False, "mapping": str(map_path)}]
    try:
        result = director.stage("asset_prepare", {"task_hash": task["task_hash"], "brief_hash": task["brief_hash"],
            "input_hashes": task["input_hashes"], "tools": versions, "pool_clock": 2,
            **({"pool_mix": "pool-embedded-v1"} if any(row["kind"] == "audio" for row in brief["assets"])
               and (brief["content_profile"] != "non_dialogue" or audio_requires_speech_review(brief)) else {})},
            execute, ["intake"])
    except Exception:
        task["status"] = director.m["stages"].get("asset_prepare", {}).get("status", "FAILED")
        director.save()
        raise
    task["status"] = "PREPARED"
    director.state("SOURCE_READY", "bounded local asset pool prepared; Director render/QA/Reviewer remain required")
    return result


def rebind_revision_audio(plan, job, mapping):
    """Rebind exact approved audio bytes to the target Job's prepared mapping."""
    expected={row["asset_id"]:row for row in mapping.get("audio_mapping",[])}
    for track in plan.get("tracks",{}).values():
        for row in track.get("segments",[]) if isinstance(track,dict) else ():
            if not row.get("asset_id"):
                continue
            actual=expected.get(row["asset_id"])
            if actual is None:
                raise StudioAssetError("revision audio asset has no target mapping")
            target=_local_path(actual["prepared_path"],job)
            prior=_local_path(row["path"])
            if (not target.is_relative_to(job.resolve()) or not prior.is_file()
                    or p0.sha256_file(prior)!=row["sha256"]
                    or not target.is_file()
                    or p0.sha256_file(target)!=row["sha256"]
                    or actual["prepared_sha256"]!=row["sha256"]
                    or actual["input_sha256"]!=row["input_sha256"]):
                raise StudioAssetError("revision audio byte identity changed; prepare a new Plan")
            row["path"]=str(target)
    if "embedded_audio_sha256" in plan:
        from t05_audio_contract import pool_mix_binding
        if not mapping.get("embedded_audio"):
            raise StudioAssetError("revision needs the target Pool mix receipt")
        plan["embedded_audio_sha256"] = p0.sha256_json(mapping["embedded_audio"])
        pool_mix_binding(plan, mapping)


def bind_revision_speech(old, dest, plan):
    """Install the exact source-keyed ASR evidence into a separate target cache."""
    evidence=plan.get("speech_evidence")
    if not evidence:
        return
    from revision_transaction import require_local
    from revision_write_fence import require_write
    import tempfile
    import os
    old,dest=Path(old).resolve(),Path(dest).resolve()
    names=("segments.json","words.json","transcript.txt","language.json","metadata.json")
    if set(evidence)!={"segments.json","words.json","metadata.json"}:
        raise StudioAssetError("incomplete ASR Plan evidence")
    source=p0.read_json(old/"source_manifest.json")
    prepared=p0.read_json(dest/"source_manifest.json")
    h,cache=p0.find_cache(old,Path(source["media_path"]))
    if h!=plan["source_hash"] or h!=prepared["sha256"] or p0.sha256_file(Path(prepared["media_path"]))!=h:
        raise StudioAssetError("revision ASR audio identity changed")
    target=p0.cache_dir(dest,h)
    binding_path=require_local(dest,(target/"target-binding.json").relative_to(dest).as_posix())
    metadata=p0.read_json(cache/"metadata.json")
    target_binding={"job_id":p0.read_json(dest/"job_manifest.json")["job_id"],
                    "source":prepared["media_path"],"source_sha256":h,
                    "original_asr_metadata_sha256":evidence["metadata.json"],
                    "asr_audio_sha256":(metadata.get("word_evidence") or {}).get("audio_sha256"),
                    "evidence":evidence}
    if binding_path.is_file() and p0.read_json(binding_path)!=target_binding:
        raise StudioAssetError("revision ASR target binding conflict")
    bindings=[]
    for name in names:
        src=cache/name
        dst=require_local(dest,(target/name).relative_to(dest).as_posix())
        fingerprint=p0.sha256_file(src)
        if name in evidence and evidence[name]!=fingerprint:
            raise StudioAssetError("revision ASR evidence changed: "+name)
        if dst.exists() and p0.sha256_file(dst)!=fingerprint:
            raise StudioAssetError("revision target ASR evidence conflict: "+name)
        bindings.append((src,dst,fingerprint))
    require_write(dest,binding_path,*(dst for _,dst,_ in bindings))
    target.mkdir(parents=True,exist_ok=True)
    for src,dst,fingerprint in bindings:
        if dst.exists():
            continue
        fd,temp=tempfile.mkstemp(dir=target,prefix=".asr-")
        os.close(fd)
        tmp=Path(temp)
        try:
            shutil.copyfile(src,tmp)
            if p0.sha256_file(tmp)!=fingerprint:
                raise StudioAssetError("revision ASR copy changed")
            os.link(tmp,dst)
        finally:
            tmp.unlink(missing_ok=True)
    p0.find_cache(dest,Path(prepared["media_path"]))
    if not binding_path.is_file():
        p0.write_json(binding_path,target_binding)


def validate_asset_plan(director, plan):
    errors = p0.validate_plan(plan)
    if errors:
        raise StudioAssetError("Plan invalid: " + "; ".join(errors))
    task = director.m["studio_task"]
    _verify_inputs(task)
    source = p0.read_json(director.job / "source_manifest.json")
    actual = p0.sha256_file(_local_path(source["media_path"]))
    if source.get("sha256") != actual or plan.get("source_hash") != actual or task.get("source_sha256") != actual:
        raise StudioAssetError("Plan/source SHA256 mismatch")
    if _local_path(plan.get("source", ""), director.job) != _local_path(source["media_path"]):
        raise StudioAssetError("Plan source path mismatch")
    if plan.get("brief_hash") != task["brief_hash"] or plan.get("input_hashes") != task["input_hashes"]:
        raise StudioAssetError("Plan brief/input hashes mismatch")
    if source.get("brief_hash") != task["brief_hash"] or source.get("task_hash") != task["task_hash"] or source.get("input_hashes") != task["input_hashes"]:
        raise StudioAssetError("registered source identity mismatch")
    if ("retime" in task["tool_versions"] or "pool_retime_sha256" in plan
            or pool_retime.binding(source.get("mapping", []))):
        from revision_transaction import require_local
        try:
            verified = pool_retime.verify(plan, source, lambda rel: require_local(director.job.resolve(), rel).read_bytes())
            expected = {row["id"]: row for row in task["brief"]["assets"] if "time_transform" in row}
            if set(verified) != set(expected):
                raise ValueError("retimed assets differ from the intake brief")
            for row in source["mapping"]:
                if row["asset_id"] not in expected:
                    continue
                item = expected[row["asset_id"]]
                if (item["time_transform"] != row["time_transform"] or item["sha256"] != row["input_sha256"]
                        or (item["in_sec"],item["out_sec"]) != (row["input_in_sec"],row["input_out_sec"])):
                    raise ValueError("retimed source trim changed")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise StudioAssetError(f"unverified pool timing: {exc}") from exc
    evidence=plan.get("speech_evidence",{})
    if evidence:
        from revision_transaction import require_local
        _,cache=p0.find_cache(director.job,_local_path(source["media_path"]))
        binding_path=require_local(director.job.resolve(),(cache/"target-binding.json").relative_to(director.job).as_posix())
        metadata=p0.read_json(cache/"metadata.json")
        if Path(metadata["source"]).resolve()!=Path(source["media_path"]).resolve():
            if not binding_path.is_file():
                raise StudioAssetError("speech cache is not registered against this Job")
            binding=p0.read_json(binding_path)
            if (binding.get("job_id")!=director.m["job_id"] or binding.get("source")!=source["media_path"]
                    or binding.get("source_sha256")!=actual or binding.get("evidence")!=evidence
                    or binding.get("original_asr_metadata_sha256")!=evidence.get("metadata.json")
                    or binding.get("asr_audio_sha256")!=(metadata.get("word_evidence") or {}).get("audio_sha256")):
                raise StudioAssetError("speech cache target binding changed")
    for name, expected_hash in evidence.items():
        if name not in {"segments.json", "words.json", "metadata.json"}:
            raise StudioAssetError("invalid speech evidence artifact")
        path = director.job / "cache/asr" / actual / name
        if not path.is_file() or p0.sha256_file(path) != expected_hash:
            raise StudioAssetError("speech cache changed; review subtitles and re-prepare")
    expected_audio = {row["asset_id"]: row for row in source.get("audio_mapping", [])}
    if set(expected_audio) != {row["id"] for row in task["brief"]["assets"] if row["kind"] == "audio"}:
        raise StudioAssetError("registered source omitted an audio input")
    planned_audio = [row for track in plan.get("tracks", {}).values() if isinstance(track, dict)
                     for row in track.get("segments", []) if row.get("asset_id")]
    if len(planned_audio) != len(expected_audio) or {row["asset_id"] for row in planned_audio} != set(expected_audio):
        raise StudioAssetError("audio input silently omitted or duplicated in Plan tracks")
    for row in planned_audio:
        actual_audio = expected_audio[row["asset_id"]]
        if (row.get("path") != actual_audio["prepared_path"] or row.get("sha256") != actual_audio["prepared_sha256"] or
            p0.sha256_file(_local_path(row["path"])) != row["sha256"] or row.get("input_sha256") != actual_audio["input_sha256"] or
            row.get("start_sec") != actual_audio["program_in_sec"] or row.get("gain") != actual_audio["gain"] or
            row.get("role") != actual_audio["role"] or row.get("duration") != actual_audio["duration"]):
            raise StudioAssetError("audio track hashes, gain, role, or timing mismatch")
    cursor = 0.0
    for segment in p0.active_keep_segments(plan):
        p0.verify_cut_protection(segment)
        start, end = float(segment["spec"]["in_sec"]), float(segment["spec"]["out_sec"])
        placement = _number(segment.get("program_in_sec"), "program_in_sec", 0, 180)
        duration = _number(segment.get("target_sec"), "target_sec", .001, 180)
        if not all(math.isfinite(value) for value in (start, end)) or start < 0 or end > source["probe"]["duration"] + .03:
            raise StudioAssetError("segment exceeds registered pool")
        if abs(placement - cursor) > .001 or abs(duration - (end - start)) > .001:
            raise StudioAssetError("non-contiguous output timeline or mismatched duration")
        if segment.get("original_quote"):
            raise StudioAssetError("asset-only Plan cannot invent original_quote")
        cursor += duration
    if not cursor:
        raise StudioAssetError("Plan has no KEEP segments")
    for entity in plan.get("entities", []):
        if entity.get("type") == "SUBTITLE":
            start = _number(entity.get("start"), "subtitle start", 0, cursor)
            end = _number(entity.get("end"), "subtitle end", 0, cursor)
            if end <= start:
                raise StudioAssetError("subtitle range invalid")
            if any(char in entity.get("text", "") for char in ("{", "}", "\\")):
                raise StudioAssetError("subtitle text must not contain ASS control syntax")
        if entity.get("type") == "NARRATION" and not entity.get("produced_path"):
            raise StudioAssetError("narration requires an actual produced asset")
    return cursor
