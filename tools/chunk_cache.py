from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from revision_write_fence import require_path_write, require_write
import hashlib
import json
import math
import os
import re
import shutil
import stat
import threading
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from video_clock import VERSION as VIDEO_CLOCK_VERSION, VideoClockError, verify_program


MANIFEST_REL = Path("cache/chunks/manifest.json")
PLAN_NAME = "MASTER_EDIT_PLAN.json"
STATE_NAME = "STATE.json"
CHUNK_CACHE_VERSION = "1.0"
P0_CONTRACT_VERSION = "v33-p0-1"
P0_MEASUREMENT_VERSION = "ffmpeg-av-decode-video-count-clock-grid-4"
DEFAULT_STALE_MAX_BYTES = 5 * 1024 * 1024 * 1024
DEFAULT_STALE_MAX_ENTRIES = 128
VISUAL_STATES = {"VISUAL_LOCKED", "FINAL_CANDIDATE", "QA_PASS", "FINAL_MASTER"}
STORY_STATES = {"STORY_LOCKED", *VISUAL_STATES}
HASH_FIELDS = (
    "plan_hash",
    "source_hash",
    "video_hash",
    "broll_hash",
    "subtitle_hash",
    "render_settings_hash",
)
AUDIO_HASH_FIELDS = ("narration_hash", "audio_hash")


class ChunkCacheError(RuntimeError):
    pass


def rational_fps(value: Any) -> Fraction:
    """Only an explicit fraction or an integer is an exact target selection."""
    try:
        if isinstance(value, dict):
            n, d = value["num"], value["den"]
            if type(n) is not int or type(d) is not int or n <= 0 or d <= 0:
                raise ValueError("positive integer numerator/denominator required")
            rate = Fraction(n, d)
        elif isinstance(value, str) and "/" in value:
            rate = Fraction(value)
        else:
            rate = Fraction(str(value))
            if rate.denominator != 1:
                raise ValueError("decimal FPS is ambiguous; select an explicit fraction")
        if not 0 < rate <= 120:
            raise ValueError("FPS outside supported range")
        return rate
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ChunkCacheError(f"UNKNOWN exact FPS {value!r}: {exc}") from exc


def resolve_timing_contract(plan: dict, settings: dict) -> dict:
    explicit = (plan.get("chunk_cache") or {}).get("timing_contract")
    if explicit is not None:
        if explicit.get("version") != 1 or explicit.get("quantization") != "nearest_half_up":
            raise ChunkCacheError("Unknown timing contract version/quantization")
        fps = rational_fps(explicit.get("fps"))
        policy = "nearest_half_up"
    else:
        # Legacy Plan bytes and seconds remain authoritative; do not migrate them.
        fps = rational_fps(settings.get("fps_rational", settings["fps"]))
        policy = "legacy_python_round"
    return {"version": P0_CONTRACT_VERSION, "policy": policy,
            "fps": {"num": fps.numerator, "den": fps.denominator},
            "legacy_plan": explicit is None, "interval": "[start_frame,end_frame)"}


def checked_source_sampling(project, plan, source, settings, *, chunk_safe):
    from t04_contract import SamplingContractError, require_sampling

    try:
        overlays = (broll_entities(plan, 0, timeline_duration(plan))
                    if any(row.get("type") == "BROLL" for row in plan.get("entities", [])) else [])
        additional = [resolve_path(project, str(row.get("source"))) for row in overlays]
        for row in overlays:
            if "prepared_sampling" in row:
                from broll_sampling import validate
                try:
                    validate(project,row,settings.get("fps_rational", settings.get("fps")),plan=plan)
                except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError) as exc:
                    raise ChunkCacheError(f"T10 B-roll verification failed: {exc}") from exc
        return require_sampling(project, plan, settings, source=source, runner=run,
                                chunk_safe=chunk_safe, additional_sources=additional)
    except SamplingContractError as exc:
        raise ChunkCacheError(str(exc)) from exc


def validate_sampling_declaration(plan):
    from t04_contract import SamplingContractError, declared_sampling

    try:
        declared_sampling(plan)
    except SamplingContractError as exc:
        raise ChunkCacheError(str(exc)) from exc


def sampling_contract(manifest):
    return manifest.get("timing_contract", {}).get("source_sampling")


def frame_boundary(seconds: Any, contract: dict) -> int:
    fps = rational_fps(contract["fps"])
    if contract["policy"] == "legacy_python_round":
        # Preserve the pre-V3.3 Python float/round policy for legacy plans.
        return round(float(seconds) * float(fps))
    value = Fraction(str(seconds)) * fps
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def validate_frame_boundaries(manifest: dict) -> None:
    cursor = 0
    for row in manifest["chunks"]:
        a, b = row.get("start_frame"), row.get("end_frame")
        if (type(a) is not int or type(b) is not int or a != cursor or b <= a
                or type(row.get("expected_frames")) is not int or row.get("expected_frames") != b - a):
            raise ChunkCacheError(f"P0 G0 invalid integer interval: {row.get('chunk_id')}")
        cursor = b
    if not cursor or cursor != manifest.get("expected_frames"):
        raise ChunkCacheError("P0 G0 global frame sum/end mismatch")


_tool_reads = ContextVar("p0_tool_reads", default=None)
_tool_owner = ContextVar("p0_tool_read_owner", default=None)


def _open_read_locked(path):
    """Hold a fixed local Windows file open for reading, sharing neither writes nor deletes."""
    import ctypes
    import msvcrt
    from ctypes import wintypes as wt

    win = ctypes.WinDLL("kernel32", use_last_error=True)
    if (len(path.drive) != 2 or win.GetDriveTypeW(str(path.anchor)) != 3
            or path.is_symlink() or path.resolve(strict=True) != path):
        raise OSError("Tool cannot be pinned to a fixed local path")
    create = win.CreateFileW
    create.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
    create.restype = wt.HANDLE
    handle = create(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    if handle == wt.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        win.CloseHandle(wt.HANDLE(handle))
        raise
    return os.fdopen(fd, "rb")


def _tool_stamp(stream):
    st = os.fstat(stream.fileno())
    if not stat.S_ISREG(st.st_mode) or not st.st_ino or not st.st_dev:
        raise OSError("Tool has no stable file ID")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


class _PinnedTools:
    """Short-lived, context-owned handles. No source, output, code or receipt cache."""
    def __init__(self):
        self.owner = (os.getpid(), threading.current_thread())
        self.token = _tool_owner.set(None)
        self.items = {}
        self.closed = self.invalid = False

    def verify(self, path):
        try:
            held, stamp, digest = self.items[path]
            # Reopen the current name to catch re-pointed ancestors and volume changes.
            with path.open("rb") as current:
                if _tool_stamp(current) != stamp or _tool_stamp(held) != stamp:
                    raise OSError("file ID or bytes changed")
            return digest
        except (OSError, ValueError) as exc:
            self.invalid = True
            raise ChunkCacheError(f"P0 TOOL_IDENTITY_CHANGED: {path}") from exc

    def read(self, path):
        if self.invalid:
            raise ChunkCacheError("P0 TOOL_IDENTITY_CHANGED: invalidated scope")
        if path in self.items:
            return self.verify(path)
        name = path.name.lower()
        if name == "node.exe":
            expected = os.environ.get("VIDEO_OVS_NODE")
        elif name in ("ffmpeg.exe", "ffprobe.exe"):
            from workflow_orchestrator import resolve_executable
            expected = resolve_executable([path.stem.lower()])[0]
        else:
            return None
        if not expected or path != Path(expected) or not path.is_absolute():
            return None
        try:
            held = _open_read_locked(path)
        except OSError:
            return None  # No lease acquired. Rehash normally on every read.
        try:
            try:
                stamp = _tool_stamp(held)
            except OSError:
                return None
            value = hashlib.file_digest(held, "sha256").hexdigest()
            self.items[path] = held, stamp, value
        finally:
            if path not in self.items:
                held.close()
        return self.verify(path)


def _active_tools():
    tools = _tool_reads.get()
    if (tools is None or tools.closed
            or tools.owner != (os.getpid(), threading.current_thread())):
        return None
    try:
        _tool_owner.reset(tools.token)
    except ValueError:  # copy_context/async task has not acquired these handles
        return None
    tools.token = _tool_owner.set(None)
    return tools


def _verify_active_tools():
    """Verify before a commit as well as at scope exit, including recovered work."""
    tools = _active_tools()
    if tools is not None:
        if tools.invalid:
            raise ChunkCacheError("P0 TOOL_IDENTITY_CHANGED: invalidated scope")
        for path in tools.items:
            tools.verify(path)


@contextmanager
def _tool_read_scope():
    if os.name != "nt" or _active_tools() is not None:
        yield
        return
    tools = _PinnedTools()
    token = _tool_reads.set(tools)
    try:
        yield
        _verify_active_tools()
    finally:
        tools.closed = True
        _tool_reads.reset(token)
        _tool_owner.reset(tools.token)
        for held, _, _ in tools.items.values():
            held.close()
        tools.items.clear()


def renderer_identity() -> dict:
    result = {"contract": P0_CONTRACT_VERSION, "chunk_code": chunk_renderer_code(),
              "workflow_code": digest_file(Path(__file__).with_name("video_workflow.py"))}
    for name in ("ffmpeg", "ffprobe", "VIDEO_OVS_NODE", "VIDEO_OVS_CLI", "VIDEO_OVS_PRELOAD"):
        raw = os.environ.get(name) if name.startswith("VIDEO_") else shutil.which(name)
        path = Path(raw).absolute() if raw else None
        if path is None or not path.is_file():
            result[name] = {"available": False}
        else:
            result[name] = {"path": str(path), "sha256": digest_file(path)}
    entry = os.environ.get("VIDEO_OVS_CLI")
    if entry:
        package = Path(entry).parents[2] / "video-studio-tools"
        for relative in ("package.json", "dist/edit/edit.js", "dist/edit/args.js"):
            path = package / relative
            if not path.is_file():
                result["OVS_TOOLS:" + relative] = {"available": False}
            else:
                result["OVS_TOOLS:" + relative] = {"path": str(path), "sha256": digest_file(path)}
    return result


def renderer_environment():
    """Path-independent environment for a direct FFmpeg render."""
    import platform
    keys = ("PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "FFREPORT",
            "FFMPEG_DATADIR", "AV_LOG_FORCE_COLOR", "LANG", "LC_ALL", "TZ")
    return {"os": platform.system(), "os_version": platform.version(),
            "machine": platform.machine(), "settings": {k: os.environ.get(k) for k in keys}}


def chunk_render_identity(manifest):
    if not sampling_contract(manifest):
        return renderer_identity()
    # Sampled Chunks use the direct encoder and observation implementation.
    # Changes to uncalled Director/OVS/reviewer code do not change their recipe.
    import inspect
    identity = renderer_identity()
    observer = Path(__file__).with_name("t04_sampling.py")
    policy = Path(__file__).with_name("t04_contract.py")
    return {"contract": "t04_observed_ffmpeg_v1", "ffmpeg": identity["ffmpeg"],
            "ffprobe": identity["ffprobe"], "observation_code": digest_file(observer),
            "policy_code": digest_file(policy),
            "render_recipe": digest_json(inspect.getsource(render_sampled_chunk))}


B6_RENDERER_CODE = (
    "940baf4f0fb3038e360c3d44fddfbda75294bd72e3fa03e49fe8b2e6d0a0fbbc",
    "36099ee0eabc4259e67f86c04fcce07e845774ce889a6d810308d03f698f2dbb",
)
B62_RENDERER_CODE = (
    B6_RENDERER_CODE[0],
    "c24c21c03cf8b63b43588fba5077375d1084453ff4d382775fcd9a89fe41039c",
)
# This revision changes only ASR lock ownership in video_workflow.py.
C6_WORKFLOW_CODE = "65d9b65abb90c062abff2bb220451996dbf002088543a2733309507d1f284199"

# Matched Git LF and deployed CRLF pairs from the frozen, T19 and T12 builds.
# Only a replay of the *actual* direct recipe may bridge these versions.
DIRECT_RECERTIFY = {
    (chunk, workflow)
    for workflow, chunks in (
        # Exact R11.2 and R11.3 source bytes. Still require matching direct command, environment,
        # source digest, visual recipe, output digest and a new decoder certificate.
        ("e22eed79126fc7304ee49d828b60583e5a3ba66b9aab2ad46fe238487fc1d3aa", (
            "0389b86e38e9e4d5db39bf4919d57e310785b6a236ba058f340c2475606c84c9",
            "2a2274376f10180d2aaf8fecb693b3bcbbe578338eb4f5f07c400d3417954469",)),
        ("418846c0c2ebc5bff7ee10d08cdfadedf710dcf856979fd4c5175d2087abd877", (
            "25fe1637b6d5e7736c734962c8b73231a2e407c6c23afa5273ad9fcd16263035",
            "923acf1eafb37b11123fda43c905400e3d37a5fb2c18f0c72ffeafcd42cbd366",
            "9cd25f04aa8d49e6cf118175838696e49154483e056e3cb9aeca5d182d5181a0")),
        ("3dddeb3d007d20191d06d7f53b663510947d44a0d9d941ac09e241eb2fc0342d", (
            "aebef75890b1b25eac838ad602754ff411cc93edf0e6c40a77333d183332f6ab",
            "24177936cb7fe02040e6c26f4ee01e8d28926c45ba3b557394fd9b714a7847c5",
            "7872a48611aa5c64a606a904b88c4318b930c744b9140a8175a6c0f85a711e89")),
    ) for chunk in chunks
}


def renderer_reuse_basis(old, project, output, *, current_chunk=None, manifest=None, migration_file_hash=None):
    saved = old.get("renderer_identity")
    if not saved:
        return None
    current = chunk_render_identity(manifest) if manifest else renderer_identity()
    intent_path = output.parent / "render-command.json"
    require_cache_targets(project, [intent_path], writable=False)
    intent = read_json(intent_path) if intent_path.is_file() else {}
    runtime = intent.get("runtime")
    if runtime:
        original = runtime.get("identity", {})
        if (digest_json(original) != saved or intent.get("binding", {}).get("renderer_identity") != saved
                or runtime.get("command_sha256") != digest_json(intent.get("command"))
                or intent.get("completed_output_sha256") != old.get("output_hash")
                or runtime.get("environment") != renderer_environment()):
            return None
    if saved == digest_json(current):
        return "EXACT_RENDERER"
    if manifest and sampling_contract(manifest):
        # Existing decodes do not attest a different sampling recipe.
        return None
    recognized = {digest_json({**current, "chunk_code": a, "workflow_code": b})
                  for a,b in PREVIOUS_RENDERER_CODE}
    if saved in recognized:
        return "KNOWN_LEGACY_RECIPE_SAME_INSTALL"
    # A subtitle bake involves Orkas, fonts and additional executables. Its
    # relocation remains conservative until those dependencies are attested.
    if not runtime or runtime.get("recipe") != "direct_ffmpeg_v1" or not runtime.get("version"):
        return None
    if set(original) != set(current):
        return None
    prior_code = (original.get("chunk_code"), original.get("workflow_code"))
    migrated = prior_code in {B6_RENDERER_CODE, B62_RENDERER_CODE}
    direct_recheck = prior_code in DIRECT_RECERTIFY
    if direct_recheck:
        if (current_chunk is None or manifest is None
                or not b6_direct_recipe_matches(project, output, intent, original, current_chunk, manifest,
                                                migration_file_hash)):
            return None
    elif migrated:
        if (current["workflow_code"] != C6_WORKFLOW_CODE or current_chunk is None or manifest is None
                or not b6_direct_recipe_matches(project, output, intent, original, current_chunk, manifest,
                                                migration_file_hash)):
            return None
    elif prior_code not in {(current["chunk_code"], current["workflow_code"]), *PREVIOUS_RENDERER_CODE}:
        return None
    for name in original:
        if name in {"chunk_code", "workflow_code"}:
            continue
        a, b = original[name], current[name]
        if name in {"ffmpeg", "ffprobe"}:
            if not a.get("sha256") or a["sha256"] != b.get("sha256"):
                return None
            if (migrated or direct_recheck) and (migration_file_hash or digest_file)(Path(b["path"])) != a["sha256"]:
                return None
        elif a != b:
            return None
    if direct_recheck:
        return "VERIFIED_DIRECT_RECIPE_RECERTIFY"
    if migrated:
        return "VERIFIED_B6_DIRECT_RECIPE_RECERTIFY"
    return "IDENTICAL_FFMPEG_BYTES_RELOCATED"


def b6_direct_recipe_matches(project, output, intent, original, chunk, manifest, migration_file_hash):
    if any(not chunk.get(key) for key in HASH_FIELDS):
        return False
    expected = render_intent_binding(manifest, chunk)
    expected["renderer_identity"] = digest_json(original)
    if intent.get("binding") != expected:
        return False
    plan = load_plan(project)
    actual_source_hash = (migration_file_hash or digest_file)(source_path(project, plan))
    if actual_source_hash != chunk["source_hash"]:
        return False
    left, right = _sec(chunk["timeline_start"]), _sec(chunk["timeline_end"])
    if any(event["start"] < right and event["end"] > left for event in subtitle_document(project, plan)["events"]):
        return False
    command = chunk_video_command(project, plan, manifest, {**chunk, "output": str(output)})
    command[0] = original.get("ffmpeg", {}).get("path")
    return command[0] is not None and intent.get("command") == command


def decode_timeout_policy(timeout_seconds: float | None = None) -> dict:
    raw = timeout_seconds if timeout_seconds is not None else os.environ.get("VIDEO_DECODE_TIMEOUT_SECONDS", "300")
    try:
        value = float(raw)
    except (ValueError, TypeError) as exc:
        raise ChunkCacheError("UNKNOWN invalid decode timeout") from exc
    if not math.isfinite(value) or not 0.001 <= value <= 10800:
        raise ChunkCacheError("UNKNOWN decode timeout must be 0.001..10800 seconds")
    return {"version": "explicit-budget-1", "seconds": value,
            "source": "explicit" if timeout_seconds is not None else "environment" if "VIDEO_DECODE_TIMEOUT_SECONDS" in os.environ else "default"}


def measure_video_clock(path: Path, timeout_seconds: float | None = None) -> dict:
    from video_clock import observe

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modules/video-reviewer-agent"))
    from media_policy import require_isolated
    require_isolated()
    policy = decode_timeout_policy(timeout_seconds)
    before = digest_file(path)
    evidence = observe(path, digest_rows=digest_json,
                       run=lambda command: profiled_run(command, capture_output=True, text=True, encoding="utf-8",
                                                        errors="replace", timeout=policy["seconds"]))
    evidence["media_sha256"] = before
    if digest_file(path) != before:
        raise VideoClockError("UNKNOWN", "media bytes changed during clock observation", evidence)
    return evidence


def video_clock_code() -> str:
    return digest_file(Path(__file__).with_name("video_clock.py"))


def verified_video_clock(clock, media_hash, *, expected=None, fps=None) -> bool:
    if (not isinstance(clock, dict) or clock.get("version") != VIDEO_CLOCK_VERSION
            or clock.get("status") != "PASS" or clock.get("media_sha256") != media_hash):
        return False
    if expected is None:
        return True
    if (clock.get("frame") or {}).get("count") != expected:
        return False
    try:
        recomputed = dict(clock)
        verify_program(recomputed, expected, rational_fps(fps))
        return all(recomputed[name] == clock.get(name) for name in ("end_verification", "grid_verification"))
    except (VideoClockError, ChunkCacheError, KeyError, TypeError, ValueError, ZeroDivisionError):
        return False


def measure_decoded_frames(path: Path, timeout_seconds: float | None = None) -> dict:
    """Count passthrough output frames from an actual complete decoder run."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modules/video-reviewer-agent"))
    from media_policy import require_isolated
    guard = require_isolated()
    command = ["ffmpeg", "-v", "error", "-xerror", "-err_detect", "explode", "-i", str(path),
               "-map", "0:v:0", "-map", "0:a?", "-fps_mode", "passthrough", "-progress", "pipe:1", "-nostats", "-f", "null", os.devnull]
    policy = decode_timeout_policy(timeout_seconds)
    try:
        proc = profiled_run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=policy["seconds"])
    except subprocess.TimeoutExpired as exc:
        exc.measurement = {"actual_decoded_frames": None, "count_method": P0_MEASUREMENT_VERSION,
                           "decode_status": "UNKNOWN", "command": command, "returncode": getattr(exc, "returncode", None),
                           "decoder_stderr": exc.stderr or "", "decoder_progress": exc.stdout or "",
                           "network_guard": guard, "resources": getattr(exc, "metrics", {}),
                           "timeout_policy": policy, "timed_out": True}
        raise
    values = re.findall(r"^frame=(\d+)\s*$", proc.stdout, re.M)
    status = "PASS" if proc.returncode == 0 and values and "progress=end" in proc.stdout and not proc.stderr.strip() else "FAIL"
    if not values:
        status = "UNKNOWN"
    return {"actual_decoded_frames": int(values[-1]) if values else None, "count_method": P0_MEASUREMENT_VERSION,
            "decode_status": status, "command": command, "returncode": proc.returncode,
            "decoder_stderr": proc.stderr, "decoder_progress": proc.stdout, "network_guard": guard,
            "resources": getattr(proc, "metrics", {}), "timeout_policy": policy, "timed_out": False}


def certify_output(project: Path, output: Path, expected: int, binding: dict, receipt_path: Path, reuse: bool = True,
                   retry_request: dict | None = None, decode_timeout_seconds: float | None = None, *,
                   read_only: bool = False, before_pass=None, video_clock=None) -> dict:
    if not read_only:
        require_cache_targets(project,[output,receipt_path,receipt_path.parent/"certification-attempts",
                                       receipt_path.parent/"certification-history"])
        ensure_not_frozen(project, "P0 output certification")
    if type(expected) is not int or expected <= 0:
        raise ChunkCacheError("P0 invalid expected frame count")
    if retry_request is not None and (not isinstance(retry_request, dict) or
            set(retry_request) != {"request_id", "reason"} or
            any(not isinstance(v, str) or not v.strip() for v in retry_request.values())):
        raise ChunkCacheError("Explicit recertification needs request_id and reason")
    attempt = {"attempt_id": str(uuid.uuid4()), "retry_request": retry_request,
               "previous_receipt_sha256": digest_file(receipt_path) if receipt_path.is_file() else None}
    identity = renderer_identity()
    try:
        media_hash = digest_file(output)
    except OSError as exc:
        if read_only:
            raise ChunkCacheError(f"P0 UNKNOWN media identity: {exc}") from exc
        store_certification_attempt(receipt_path, {"status": "UNKNOWN", "output": str(output), "expected_frames": expected,
                                  "actual_decoded_frames": None, "error": str(exc), "at": now(), **attempt,
                                  "count_method": P0_MEASUREMENT_VERSION, "certifier_identity": identity,
                                  "binding": binding, "output_sha256": "UNKNOWN"})
        raise ChunkCacheError(f"P0 UNKNOWN media identity: {exc}; evidence={receipt_path}") from exc
    key = {"contract_version": P0_CONTRACT_VERSION, "measurement_version": P0_MEASUREMENT_VERSION,
           "output_sha256": media_hash, "expected_frames": expected, "binding": binding,
           "certifier_identity": identity, "video_clock_code_sha256": video_clock_code()}
    fps = (binding.get("timing_contract") or {}).get("fps")
    if receipt_path.is_file():
        try:
            prior = read_json(receipt_path)
        except ChunkCacheError:
            prior = {}
        if (retry_request is None and prior.get("key") == key and prior.get("status") in {"FAIL", "UNKNOWN"}):
            raise ChunkCacheError(f"P0 preserved {prior['status']}: expected={expected}, "
                                  f"decoded={prior.get('actual_decoded_frames')}; evidence={receipt_path}")
        if (retry_request is None and reuse and prior.get("key") == key and prior.get("status") == "PASS"
                and prior.get("actual_decoded_frames") == expected
                and prior.get("count_method") == P0_MEASUREMENT_VERSION
                and verified_video_clock(prior.get("video_clock"), media_hash, expected=expected, fps=fps)):
            if before_pass:
                before_pass()
            _verify_active_tools()
            return prior
    measured = None
    try:
        observed_clock = video_clock if video_clock is not None else measure_video_clock(output, decode_timeout_seconds)
        if not verified_video_clock(observed_clock, media_hash):
            raise VideoClockError("UNKNOWN", "observed clock has an incompatible version or media identity", observed_clock)
        measured = measure_decoded_frames(output, timeout_seconds=decode_timeout_seconds) if decode_timeout_seconds is not None else measure_decoded_frames(output)
        status = ("UNKNOWN" if measured["decode_status"] == "UNKNOWN" else
                  "PASS" if measured["decode_status"] == "PASS" and measured["actual_decoded_frames"] == expected else "FAIL")
        if status == "PASS" and observed_clock["frame"]["count"] != measured["actual_decoded_frames"]:
            raise VideoClockError("UNKNOWN", "decoded clock and full decoder frame counts differ", observed_clock)
        if measured["actual_decoded_frames"] == observed_clock["frame"]["count"] == expected:
            verify_program(observed_clock, expected, rational_fps(fps))
        record = {"key": key, "status": status, **measured, "video_clock": observed_clock, "at": now(), **attempt}
    except VideoClockError as exc:
        record = {"key": key, "decode_status": "UNKNOWN", "actual_decoded_frames": exc.evidence.get("frame", {}).get("count"),
                  "timed_out": bool(exc.evidence.get("packet_timed_out") or exc.evidence.get("frame_timed_out")),
                  "count_method": P0_MEASUREMENT_VERSION, **(measured or {}), "status": exc.status, "error": str(exc),
                  "video_clock": exc.evidence, "at": now(), **attempt}
    except Exception as exc:
        diagnostic = getattr(exc, "measurement", {})
        record = {"actual_decoded_frames": None, "count_method": P0_MEASUREMENT_VERSION, **diagnostic,
                  "key": key, "status": "UNKNOWN", "error": str(exc), "at": now(), **attempt}
    # Preserve previous receipts as evidence, including previous failure diagnostics.
    if record["status"] == "PASS" and digest_file(output) != media_hash:
        raise ChunkCacheError("T06 UNKNOWN: video bytes changed before certification commit")
    if record["status"] == "PASS" and before_pass:
        before_pass()
    if record["status"] == "PASS":
        _verify_active_tools()
    if not read_only:
        store_certification_attempt(receipt_path, record)
    if record["status"] != "PASS":
        raise ChunkCacheError(f"P0 certification {record['status']}: {output}; expected={expected}, "
                              f"decoded={record['actual_decoded_frames']}; {record.get('error', '')} evidence={receipt_path}")
    return record


def store_certification_attempt(receipt_path: Path, record: dict) -> None:
    """Append immutable attempts; latest is only a pointer-compatible full receipt."""
    attempt_name=record["attempt_id"]+".json"
    if Path(attempt_name).name!=attempt_name:
        raise ChunkCacheError("Invalid P0 certification attempt ID")
    path=receipt_path.parent/"certification-attempts"/attempt_name
    for target in (receipt_path,path):
        require_path_write(target)
        if not target.resolve().is_relative_to(receipt_path.parent.resolve()):
            raise ChunkCacheError("P0 certification target escapes its cache directory")
    if os.path.lexists(path):
        raise FileExistsError(path)
    preserve_receipt(receipt_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    write_json(receipt_path, record)


def preserve_receipt(receipt_path: Path) -> None:
    require_path_write(receipt_path)
    if receipt_path.is_file():
        history = receipt_path.parent / "certification-history" / (digest_file(receipt_path) + ".json")
        require_path_write(history)
        if not history.resolve().is_relative_to(receipt_path.parent.resolve()):
            raise ChunkCacheError("P0 certification history escapes its cache directory")
        if not history.exists():
            history.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(receipt_path, history)


def render_intent_binding(manifest: dict, chunk: dict) -> dict:
    return {"dependencies": {k: chunk.get(k) for k in HASH_FIELDS},
            "timing_contract": manifest["timing_contract"],
            "start_frame": chunk["start_frame"], "end_frame": chunk["end_frame"],
            "expected_frames": chunk["expected_frames"],
            "renderer_identity": digest_json(chunk_render_identity(manifest))}


def chunk_certification_binding(manifest: dict, chunk: dict) -> dict:
    return {"timing_contract": manifest["timing_contract"],
               "start_frame": chunk["start_frame"], "end_frame": chunk["end_frame"],
               "dependencies": {k: chunk.get(k) for k in HASH_FIELDS},
               "renderer_provenance": chunk.get("renderer_identity", "LEGACY_UNKNOWN")}


def validate_chunk_contract(project: Path, manifest: dict, chunk: dict, retry_request: dict | None = None,
                            decode_timeout_seconds: float | None = None, *, read_only: bool = False) -> dict:
    if not read_only:
        require_write(project)
    output = resolve_path(project, chunk["output"])
    receipt = output.parent / "p0-certification.json"
    require_cache_targets(project,[output,receipt,receipt.parent/"certification-attempts",
                                   receipt.parent/"certification-history"],writable=not read_only)
    try:
        binding = chunk_certification_binding(manifest, chunk)
        if sampling_contract(manifest):
            binding["source_sampling_evidence"] = digest_json(
                checked_sampled_chunk(project, manifest, chunk))
        reference = chunk.get("certification") or {}
        reuse = not reference or (receipt.is_file() and digest_file(receipt) == reference.get("sha256"))
        result = certify_output(project, output, chunk["expected_frames"], binding, receipt, reuse=reuse,
                                retry_request=retry_request, decode_timeout_seconds=decode_timeout_seconds, read_only=read_only)
    except Exception as exc:
        chunk["status"] = "DIRTY"
        chunk.setdefault("dirty_reasons", []).append("P0_CERTIFICATION_FAILED")
        chunk["certification_error"] = str(exc)
        if not read_only:
            write_json(project / MANIFEST_REL, manifest)
        raise ChunkCacheError(f"{chunk['chunk_id']}: {exc}") from exc
    if read_only:
        return result
    chunk["certification"] = {"path": str(receipt.relative_to(project)), "sha256": digest_file(receipt),
                               "status": "PASS", "actual_decoded_frames": result["actual_decoded_frames"]}
    chunk.pop("certification_error", None)
    return result


def validate_chunk_set(project: Path, manifest: dict, *, read_only: bool = False) -> dict:
    if not read_only:
        validate_manifest_targets(project,manifest)
    validate_frame_boundaries(manifest)
    prefix = 0
    rows = []
    for chunk in manifest["chunks"]:
        result = validate_chunk_contract(project, manifest, chunk, read_only=read_only)
        delta = result["actual_decoded_frames"] - chunk["expected_frames"]
        prefix += delta
        rows.append({"chunk_id": chunk["chunk_id"], "expected_frames": chunk["expected_frames"],
                     "actual_decoded_frames": result["actual_decoded_frames"], "delta": delta, "prefix_delta": prefix})
        if delta or prefix:
            raise ChunkCacheError("P0 G3 nonzero chunk/prefix frame delta")
    if not read_only:
        write_json(project / MANIFEST_REL, manifest)
    return {"status": "PASS", "expected_frames": manifest["expected_frames"], "chunks": rows}


def _sealed_candidate_observations(receipt, candidate_hash, expected, binding, audio, declaration, assembled):
    """Reuse only a complete observation whose original attempt is byte-identical.

    The caller has already validated the current Plan, chunks, source and AAC.
    A missing attempt, explicit recheck or changed input takes the measurement path.
    """
    from t19_content_sync import stable_observations
    if not receipt.is_file():
        return None
    saved = read_json(receipt)
    ident = saved.get("attempt_id")
    if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f-]{36}", ident):
        return None
    attempt = receipt.parent / "certification-attempts" / (ident + ".json")
    if (not attempt.is_file() or attempt.resolve().parent != receipt.parent.resolve() / "certification-attempts"
            or mux_file_hash(attempt) != mux_file_hash(receipt)):
        return None
    key = saved.get("key", {})
    previous = key.get("binding", {})
    effective = previous.get("effective_audio", {})
    scoped = previous.get("content_sync")
    if (saved.get("status") != "PASS" or saved.get("decode_status") != "PASS"
            or saved.get("actual_decoded_frames") != expected or key.get("expected_frames") != expected
            or key.get("measurement_version") != P0_MEASUREMENT_VERSION
            or key.get("contract_version") != P0_CONTRACT_VERSION
            or key.get("output_sha256") != candidate_hash or key.get("certifier_identity") != renderer_identity()
            or key.get("video_clock_code_sha256") != video_clock_code()
            or not verified_video_clock(saved.get("video_clock"), candidate_hash, expected=expected,
                                        fps=binding["timing_contract"]["fps"])
            or effective.get("candidate_sha256") != candidate_hash
            or effective.get("parent_receipt_sha256") != digest_json(audio)
            or effective.get("parent_aac_sha256") != audio["aac_sha256"]
            or effective.get("effective_pcm") != audio["aac"]["effective_pcm"]):
        return None
    current = {**binding, "effective_audio": effective}
    if declaration:
        if (not scoped or scoped.get("status") != "PASS" or scoped.get("binding") != declaration
                or scoped.get("candidate_sha256") != candidate_hash or scoped != stable_observations(assembled)):
            return None
        current["content_sync"] = scoped
    return current if current == previous else None


@_tool_read_scope()
def require_project_certification(project: Path, candidate: Path | None = None, retry_request: dict | None = None,
                                  decode_timeout_seconds: float | None = None, *, read_only: bool = False) -> dict:
    """Shared guard for render/HIT/recovery/clone/resume/assemble and delivery."""
    project = Path(project).absolute()
    state = load_state(project)
    if state.get("status") == "FINAL_MASTER" or state.get("final_master_frozen"):
        return {"status": "FROZEN_READ_ONLY"}
    if not read_only:
        if candidate is None:
            require_write(project)
        else:
            receipt = project/"qa/p0-candidate-certification.json"
            require_cache_targets(project,[resolve_path(project,candidate),receipt,
                receipt.parent/"certification-attempts",receipt.parent/"certification-history"])
    manifest_path = project / MANIFEST_REL
    plan = load_plan(project)
    selection = select_render_mode(project)
    if selection.get("source_sampling") and not manifest_path.is_file():
        raise ChunkCacheError("T04 G1 UNKNOWN: no sampled Chunk and source-frame receipt")
    if not manifest_path.is_file() or selection["render_mode"] == "FULL_RENDER":
        # Existing full-render fallback still needs the same global candidate count.
        manifest = make_manifest(project, 20.0, 30.0)
        if candidate is None:
            raise ChunkCacheError("P0 UNKNOWN: no chunk manifest or candidate")
        result = {"status": "PASS", "mode": "FULL_RENDER"}
    else:
        if not read_only and retry_request is None:
            checked=refresh_manifest(project,read_only=True)
            if any(row["status"]!="CLEAN" or candidate is not None and row.get("audio_dirty")
                   for row in checked["chunks"]):
                raise ChunkCacheError("P0 G2 candidate has DIRTY/unrendered dependencies; cache unchanged")
        manifest = refresh_manifest(project, retry_request=retry_request, decode_timeout_seconds=decode_timeout_seconds, read_only=read_only)
        if any(c["status"] != "CLEAN" for c in manifest["chunks"]):
            raise ChunkCacheError("P0 G2 candidate has DIRTY/unrendered dependencies")
        if candidate is not None and any(c.get("audio_dirty") for c in manifest["chunks"]):
            raise ChunkCacheError("P0 G2 candidate audio dependencies are DIRTY; assemble/audio QA required")
        result = validate_chunk_set(project, manifest, read_only=read_only)
    if candidate is not None:
        from t05_audio_contract import candidate_audio, mux_input_snapshot, publication_inputs, verify_mux_audio
        from t19_content_sync import (
            ContentSyncError, binding as sync_binding, case_label, measure as measure_sync, stable_observations,
        )

        path = resolve_path(project, candidate)
        sampled_candidate = verify_sampled_candidate(project, manifest, path) if sampling_contract(manifest) else None
        audio_inputs = {"chunk_audio": [{k: c.get(k) for k in AUDIO_HASH_FIELDS} for c in manifest["chunks"]]}
        preview = state.get("artifacts", {}).get("audio_preview")
        if preview:
            preview_path = resolve_path(project, preview)
            audio_inputs["preview"] = digest_file(preview_path) if preview_path.is_file() else "UNKNOWN"
        for name in ("music", "narration", "audio"):
            rows = (plan.get("tracks") or {}).get(name, [])
            if isinstance(rows, dict): rows = rows.get("segments", [rows])
            if isinstance(rows, list):
                audio_inputs[name] = [asset_hash(project, row) for row in rows if isinstance(row, dict)]
        binding = {"plan_hash": digest_json(plan), "timing_contract": manifest["timing_contract"],
                   "render_mode": result.get("mode", "CHUNK_CACHE"),
                   "chunk_outputs": [c.get("output_hash") for c in manifest["chunks"]], "audio_inputs": audio_inputs,
                   "visual_inputs": [{k: c.get(k) for k in HASH_FIELDS} for c in manifest["chunks"]]}
        if sampled_candidate:
            binding["source_sampling_evidence"] = sampled_candidate
        receipt = project / "qa/p0-candidate-certification.json"
        assembled_path = project / "qa/p0-assemble.json"
        assembled = read_json(assembled_path).get("content_sync") if assembled_path.is_file() else None
        candidate_hash = digest_file(path)
        if (isinstance(assembled, dict) and assembled.get("binding") and assembled.get("candidate_sha256") == candidate_hash
                and "content_sync" not in plan):
            raise ChunkCacheError("Content sync declaration removed from an unchanged assembled candidate")
        if receipt.is_file():
            prior = read_json(receipt).get("key", {})
            if (prior.get("output_sha256") == candidate_hash
                    and prior.get("binding", {}).get("content_sync", {}).get("binding")
                    and "content_sync" not in plan):
                raise ChunkCacheError("T19 content sync declaration removed from an unchanged candidate")
            prior_audio = prior.get("binding", {}).get("audio_inputs")
            if prior.get("output_sha256") == candidate_hash and prior_audio is not None and prior_audio != audio_inputs:
                raise ChunkCacheError("P0 G2 unchanged candidate has changed audio dependencies; cannot recertify stale content")
            prior_visual = prior.get("binding", {}).get("visual_inputs")
            if prior.get("output_sha256") == candidate_hash and prior_visual is not None and prior_visual != binding["visual_inputs"]:
                raise ChunkCacheError("P0 G2 unchanged candidate has changed visual dependencies; cannot recertify stale content")
        publication = publication_inputs(project)
        if load_plan(project) != plan:
            raise ChunkCacheError("T05 candidate Plan changed before certification")
        audio_path, audio_record = candidate_audio(project, plan, path, timeout=decode_timeout_seconds)
        stamp = mux_input_snapshot(project, audio_path, audio_record)
        try:
            sync_identity = sync_binding(project, plan, sys.modules[__name__])
        except ContentSyncError as exc:
            raise ChunkCacheError(str(exc)) from exc
        observed = None if retry_request is not None else _sealed_candidate_observations(
            receipt, candidate_hash, manifest["expected_frames"], binding, audio_record, sync_identity, assembled)
        if observed is not None:
            binding = observed
        else:
            binding["effective_audio"] = verify_mux_audio(path, audio_record, timeout=decode_timeout_seconds)
        if sync_identity and observed is None:
            measurement = measure_sync(project, plan, path, binding["effective_audio"],
                                       sync_identity, manifest["expected_frames"],
                                       sys.modules[__name__], timeout=decode_timeout_seconds)
            binding["content_sync"] = stable_observations(measurement)
            case = case_label(sync_identity)
            if binding["content_sync"]["status"] != "PASS":
                raise ChunkCacheError(f"{case} content sync blocked candidate certification: {measurement['status']}")
            if binding["content_sync"] != stable_observations(assembled):
                raise ChunkCacheError(f"{case} candidate measurement differs from the bound G4 anchor evidence")
        def require_current_inputs():
            if (publication_inputs(project) != publication
                    or mux_input_snapshot(project, audio_path, audio_record) != stamp
                    or digest_file(path) != binding["effective_audio"]["candidate_sha256"]):
                raise ChunkCacheError("T05 candidate, Plan or audio receipt changed during certification")
            try:
                if sync_binding(project, load_plan(project), sys.modules[__name__]) != sync_identity:
                    raise ContentSyncError("T19 content sync inputs changed during certification")
            except ContentSyncError as exc:
                raise ChunkCacheError(str(exc)) from exc

        require_current_inputs()
        result["candidate"] = certify_output(project, path, manifest["expected_frames"], binding,
                                               receipt, retry_request=retry_request, decode_timeout_seconds=decode_timeout_seconds,
                                               read_only=read_only, before_pass=require_current_inputs)
    return result


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ChunkCacheError(f"无法读取 JSON: {path}: {exc}") from exc


def write_json(path: Path, value: Any) -> None:
    require_path_write(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent,prefix=".cache-",delete=False,
                            mode="w",encoding="utf-8") as handle:
        temporary=Path(handle.name)
        try:
            handle.write(json.dumps(value,ensure_ascii=False,indent=2)+"\n")
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            _verify_active_tools()
            temporary.replace(path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def digest_json(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def digest_file(path: Path) -> str:
    if path.suffix.lower() == ".exe":
        tools = _active_tools()
        if tools is not None:
            pinned = tools.read(path)
            if pinned is not None:
                return pinned
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def project_dir(value: str | Path) -> Path:
    path = Path(value).absolute()
    if not path.is_dir():
        raise ChunkCacheError(f"项目目录不存在: {path}")
    return path


def load_plan(project: Path) -> dict[str, Any]:
    path = project / PLAN_NAME
    if not path.is_file():
        raise ChunkCacheError(f"缺少 {path}")
    return read_json(path)


def load_state(project: Path) -> dict[str, Any]:
    path = project / STATE_NAME
    if not path.is_file():
        raise ChunkCacheError(f"缺少 {path}")
    return read_json(path)


def save_state(project: Path, state: dict[str, Any]) -> None:
    require_cache_targets(project,[project/STATE_NAME])
    state["updated_at"] = now()
    write_json(project / STATE_NAME, state)


def ensure_not_frozen(project: Path, operation: str) -> None:
    require_write(project)
    state = load_state(project)
    if state.get("status") == "FINAL_MASTER" or state.get("final_master_frozen"):
        raise ChunkCacheError(f"FINAL_MASTER 已冻结；禁止自动 {operation}")


def update_cache_state(project: Path, **values: Any) -> None:
    require_write(project)
    state = load_state(project)
    state.update(values)
    save_state(project, state)


def resolve_path(project: Path, raw: str | Path) -> Path:
    path = Path(raw)
    return path.absolute() if path.is_absolute() else (project / path).absolute()


def source_path(project: Path, plan: dict[str, Any]) -> Path:
    raw = plan.get("source")
    if not raw:
        refs = plan.get("references") or []
        ref = next((row for row in refs if row.get("required")), refs[0] if refs else None)
        raw = ref.get("source") if ref else None
    if not raw:
        raise ChunkCacheError("MASTER_EDIT_PLAN 没有源视频路径")
    path = resolve_path(project, str(raw))
    if not path.is_file():
        raise ChunkCacheError(f"源视频不存在: {path}")
    expected = plan.get("source_hash")
    if expected:
        if digest_file(path) != expected:
            raise ChunkCacheError("P0 SOURCE_IDENTITY_CHANGED: actual source bytes differ from the Plan")
    return path


def run(command: list[str], cwd: Path | None = None, capture: bool = False,
        timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return profiled_run(
            command,
            cwd=str(cwd) if cwd else None,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ChunkCacheError(f"找不到命令: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        diagnostic = {"command": command, "returncode": exc.returncode,
                      "stdout": exc.stdout or "", "stderr": exc.stderr or "", "at": now()}
        evidence = ""
        if cwd is not None:
            record = Path(cwd) / "work/logs" / f"p0-command-failure-{time.time_ns()}.json"
            write_json(record, diagnostic)
            evidence = f"\nevidence={record}"
        detail = (exc.stderr or exc.stdout or "").strip()
        raise ChunkCacheError(f"命令失败 ({exc.returncode}): {' '.join(command[:10])}\n{detail}{evidence}") from exc


def ovs_command(*args: str) -> list[str]:
    # AppContainer can run Node directly while cmd/batch launchers may be denied.
    # These explicit paths reuse the installed CLI implementation; no shell or
    # alternate renderer is introduced. Fingerprinted by the asset adapter.
    node = os.environ.get("VIDEO_OVS_NODE")
    entry = os.environ.get("VIDEO_OVS_CLI")
    if node or entry:
        if not node or not entry:
            raise ChunkCacheError("VIDEO_OVS_NODE and VIDEO_OVS_CLI must be supplied together")
        paths = [Path(node), Path(entry)]
        if any(not p.is_absolute() or not p.is_file() or str(p).startswith(("\\\\", "//")) for p in paths):
            raise ChunkCacheError("Explicit local Node/Orkas entry files are required")
        prefix = [str(paths[0]), "--preserve-symlinks", "--preserve-symlinks-main"]
        preload = os.environ.get("VIDEO_OVS_PRELOAD")
        if preload:
            transport = Path(preload)
            if not transport.is_absolute() or not transport.is_file() or str(transport).startswith(("\\\\", "//")):
                raise ChunkCacheError("Explicit local Orkas transport file required")
            prefix.extend(["--import", transport.as_uri()])
        return [*prefix, str(paths[1]), *args]
    executable = shutil.which("ovs")
    if not executable:
        raise ChunkCacheError("找不到 Orkas CLI: ovs")
    if Path(executable).suffix.lower() in {".cmd", ".bat"}:
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", executable, *args]
    return [executable, *args]


def probe(path: Path, runner=None) -> dict[str, Any]:
    proc = (runner or run)(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture=True,
    )
    data = json.loads(proc.stdout)
    video = next((row for row in data.get("streams", []) if row.get("codec_type") == "video"), {})
    audio = next((row for row in data.get("streams", []) if row.get("codec_type") == "audio"), {})
    rate_raw = str(video.get("avg_frame_rate", "0/1"))
    if "/" in rate_raw:
        numerator, denominator = rate_raw.split("/", 1)
        fps = float(numerator) / float(denominator) if float(denominator) else 0.0
    else:
        fps = float(rate_raw or 0)
    return {
        "duration": float(data.get("format", {}).get("duration", 0)),
        "video_duration": float(video.get("duration") or data.get("format", {}).get("duration", 0)),
        "audio_duration": float(audio.get("duration") or data.get("format", {}).get("duration", 0)) if audio else 0.0,
        "codec": video.get("codec_name"),
        "profile": video.get("profile"),
        "pix_fmt": video.get("pix_fmt"),
        "width": int(video.get("width", 0) or 0),
        "height": int(video.get("height", 0) or 0),
        "fps": fps,
        "fps_rational": rate_raw,
        "time_base": video.get("time_base"),
        "audio_time_base": audio.get("time_base"),
        "has_audio": bool(audio),
        "audio_codec": audio.get("codec_name"),
        "sample_rate": int(audio.get("sample_rate", 0) or 0),
        "channels": int(audio.get("channels", 0) or 0),
    }


def _sec(value: Any) -> float:
    return float(Fraction(str(value)))


def primary_segments(plan: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [
        dict(row)
        for row in plan.get("segments", [])
        if row.get("layer", "primary") == "primary" and str(row.get("decision", row.get("edit_decision", "KEEP"))).upper() == "KEEP"
    ]
    rows.sort(key=lambda row: (_sec(row["program_in_sec"]) if row.get("program_in_sec") is not None else math.inf, _sec(row.get("order", 0))))
    cursor = Fraction(0)
    for row in rows:
        spec = row.get("spec") or {}
        source_duration = Fraction(str(spec.get("out_sec", 0))) - Fraction(str(spec.get("in_sec", 0)))
        duration = Fraction(str(row["target_sec"])) if row.get("target_sec") is not None else source_duration
        start = Fraction(str(row["program_in_sec"])) if row.get("program_in_sec") is not None else cursor
        row["_exact_start"] = start
        row["_exact_end"] = start + duration
        row["_timeline_start"] = float(start)
        row["_timeline_end"] = float(start + duration)
        cursor = start + duration
    if not rows:
        raise ChunkCacheError("没有可渲染的 KEEP primary segment")
    return rows


def entity_range(entity: dict[str, Any]) -> tuple[float, float] | None:
    start_raw = entity.get("start", entity.get("start_sec", entity.get("timeline_start")))
    if start_raw is None:
        return None
    start = Fraction(str(start_raw))
    end_raw = entity.get("end", entity.get("end_sec", entity.get("timeline_end")))
    if end_raw is None:
        duration = entity.get("duration", entity.get("target_sec"))
        if duration is None:
            return None
        end = start + Fraction(str(duration))
    else:
        end = Fraction(str(end_raw))
    return (float(start), float(end)) if end > start else None


def parse_ass_time(raw: str) -> float:
    h, m, s = raw.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def ass_time(value: float) -> str:
    # Round once before carrying seconds into minutes and hours.
    total = max(0, round(Fraction(str(value)) * 100))
    minutes, cs = divmod(total, 6000)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{cs // 100:02d}.{cs % 100:02d}"


def parse_ass(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"header": "", "styles": [], "events": []}
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = text.splitlines()
    events_index = next((i for i, line in enumerate(lines) if line.strip().lower() == "[events]"), len(lines))
    header_lines = lines[:events_index]
    event_header = []
    events = []
    for line in lines[events_index + 1 :]:
        if line.startswith("Format:") and not event_header:
            event_header.append(line)
        elif line.startswith("Dialogue:"):
            fields = line.split(",", 9)
            if len(fields) == 10:
                try:
                    start, end = parse_ass_time(fields[1]), parse_ass_time(fields[2])
                except ValueError:
                    continue
                events.append({"start": start, "end": end, "fields": fields, "raw": line})
    styles = [line for line in header_lines if line.startswith(("Style:", "Format:"))]
    header = "\n".join(header_lines + ["[Events]", *(event_header or ["Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text"])]) + "\n"
    return {"header": header, "styles": styles, "events": events}


def subtitle_source(project: Path, plan: dict[str, Any]) -> Path | None:
    captions = (plan.get("tracks") or {}).get("captions")
    raw = captions.get("source") if isinstance(captions, dict) else None
    if not raw:
        entity = next((row for row in plan.get("entities", []) if row.get("type") == "SUBTITLE" and row.get("source")), None)
        raw = entity.get("source") if entity else None
    if not raw:
        return None
    path = resolve_path(project, str(raw))
    return path if path.is_file() else None


def subtitle_document(project: Path, plan: dict[str, Any]) -> dict[str, Any]:
    path = subtitle_source(project, plan)
    document = parse_ass(path) if path else {"header": "", "styles": [], "events": []}
    offsets = [
        (Fraction(str(offset.get("at_sec", 0))), Fraction(str(offset.get("delta_sec", 0))))
        for offset in plan.get("timeline_offsets", [])
    ]
    margin = Fraction(1, 10**9)
    for event in document["events"]:
        ev_start = Fraction(str(event["start"]))
        ev_end = Fraction(str(event["end"]))
        for at, delta in offsets:
            if abs(delta) <= margin:
                continue
            if ev_start >= at - margin:
                ev_start += delta
                ev_end += delta
            elif ev_end > at + margin:
                ev_end += delta
        event["_exact_start"] = ev_start
        event["_exact_end"] = ev_end
        event["start"] = round(float(ev_start), 6)
        event["end"] = round(float(ev_end), 6)
    if not document["header"]:
        document["header"] = """[Script Info]
ScriptType: v4.00+
PlayResX: 640
PlayResY: 360
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Default,Arial,30,&H00FFFFFF,&H000000FF,&HCC000000,&H70000000,-1,0,0,0,100,100,0,0,1,2,0,2,30,30,24,1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
        document["styles"] = ["Style: Default,Arial,30,&H00FFFFFF,&H000000FF,&HCC000000,&H70000000,-1,0,0,0,100,100,0,0,1,2,0,2,30,30,24,1"]
        # An audition uses short, explicitly wrapped captions. Preserve those
        # lines and use a 5% text height on a 16:9 review instead of scaling
        # the legacy 360-line template to 60 px on a 720-line picture.
        settings = (plan.get("chunk_cache") or {}).get("render_settings") or {}
        provenance = plan.get("draft_provenance") or {}
        bilingual = plan.get("caption_layout") == "zh_above_en_v1"
        if ((provenance.get("auditioned_material") is True or provenance.get("material_preview_only") is True or bilingual)
                and settings.get("width") and settings.get("width") * 9 == settings.get("height", 0) * 16):
            style = "Style: Default,Arial,36,&H00FFFFFF,&H000000FF,&H00000000,&H70000000,-1,0,0,0,100,100,0,0,1,2.2,0,2,72,72,46,1"
            document["header"] = (document["header"].replace("PlayResX: 640", "PlayResX: 1280")
                                  .replace("PlayResY: 360", "PlayResY: 720")
                                  .replace(document["styles"][0], style))
            document["styles"] = [style]
            if bilingual:
                zh = "Style: Chinese,Microsoft YaHei,44,&H00FFFFFF,&H000000FF,&H00000000,&H70000000,-1,0,0,0,100,100,0,0,1,2.6,0,2,48,48,109,1"
                en = "Style: English,Microsoft YaHei,31,&H00F9F9F9,&H000000FF,&H00000000,&H70000000,0,0,0,0,100,100,0,0,1,2.2,0,2,48,48,38,1"
                document["header"] = document["header"].replace(style,zh+"\n"+en)
                document["styles"] = [zh,en]
        elif provenance.get("material_preview_only") is True or provenance.get("auditioned_material") is True:
            style = document["styles"][0].replace("&HCC000000","&H00000000")
            document["header"] = document["header"].replace(document["styles"][0],style)
            document["styles"] = [style]
    for entity in plan.get("entities", []):
        if entity.get("type") != "SUBTITLE" or not entity.get("text"):
            continue
        window = entity_range(entity)
        if not window:
            continue
        text = str(entity["text"]).replace("\n", r"\N")
        fields = ["Dialogue: 0", ass_time(window[0]), ass_time(window[1]), str(entity.get("style", "Default")), "", "0", "0", "0", "", text]
        if plan.get("caption_layout") == "zh_above_en_v1" and fields[3] == "Chinese":
            fields[0] = "Dialogue: 1"
        document["events"].append({"start": window[0], "end": window[1], "fields": fields, "raw": ",".join(fields), "entity_id": entity.get("id")})
    return document


def timeline_duration(plan: dict[str, Any]) -> float:
    return max(row["_timeline_end"] for row in primary_segments(plan))


def collect_safe_boundaries(project: Path, plan: dict[str, Any], ass: dict[str, Any]) -> set[float]:
    points = {0.0, timeline_duration(plan)}
    for row in primary_segments(plan):
        points.update((row["_timeline_start"], row["_timeline_end"]))
    for entity in plan.get("entities", []):
        window = entity_range(entity)
        if window:
            points.update(window)
    for event in ass.get("events", []):
        points.update((event["start"], event["end"]))
    for row in plan.get("safe_boundaries", []):
        try:
            raw_time = row.get("time", row) if isinstance(row, dict) else row
            points.add(float(Fraction(str(raw_time))))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    return {round(point, 6) for point in points if point >= 0}


def _format_manifest_time(value: Fraction) -> float | str:
    if (value * 1_000_000).denominator == 1:
        return float(value)
    return str(value)


def choose_boundaries(project: Path, plan: dict[str, Any], target: float, maximum: float, fps: float, ass: dict[str, Any], *, exact: bool = False) -> list[Any]:
    if target <= 0 or maximum < target:
        raise ChunkCacheError("Chunk target/max duration 非法")
    safe = collect_safe_boundaries(project, plan, ass)
    fps_frac = Fraction(str(fps)) if fps > 0 else Fraction(0)
    result: list[Fraction] = [Fraction(0)]
    minimum = min(2.0, target / 3)
    for segment in primary_segments(plan):
        seg_start = segment["_exact_start"]
        seg_end = segment["_exact_end"]
        cursor = max(result[-1], seg_start)
        if cursor > result[-1] + Fraction(1, 10000):
            result.append(cursor)
        while float(seg_end - cursor) > maximum + 1e-6:
            c_f, e_f = float(cursor), float(seg_end)
            candidates = [point for point in safe if c_f + minimum <= point <= min(e_f, c_f + maximum)]
            selected_f = min(candidates, key=lambda point: abs(point - (c_f + target))) if candidates else min(e_f, c_f + target)
            if fps_frac > 0:
                selected = Fraction(round(selected_f * float(fps_frac)), 1) / fps_frac
            else:
                selected = Fraction(str(round(selected_f, 6)))
            if float(selected) <= c_f + 0.05:
                selected = min(seg_end, cursor + Fraction(str(round(target, 6))))
            result.append(selected)
            cursor = selected
        if seg_end > result[-1] + Fraction(1, 10000):
            result.append(seg_end)
    deduped: list[Fraction] = []
    for point in result:
        if not deduped or point - deduped[-1] > Fraction(1, 1000):
            deduped.append(point)
    return deduped if exact else [float(point) for point in deduped]


def overlaps(start: float, end: float, window: tuple[float, float] | None) -> bool:
    return bool(window and window[0] < end - 1e-6 and window[1] > start + 1e-6)


def asset_hash(project: Path, entity: dict[str, Any]) -> str:
    raw = entity.get("source", entity.get("path"))
    if not raw:
        return ""
    path = resolve_path(project, str(raw))
    return digest_file(path) if path.is_file() else f"MISSING:{path}"


def render_settings(plan: dict[str, Any], source_info: dict[str, Any], overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    configured = dict((plan.get("chunk_cache") or {}).get("render_settings") or {})
    explicit = (plan.get("chunk_cache") or {}).get("timing_contract")
    if explicit and "source_sampling" in explicit:
        fps = rational_fps(explicit.get("fps"))
        for values in (configured, overrides or {}):
            for key in ("fps", "fps_rational"):
                if key in values and rational_fps(values[key]) != fps:
                    raise ChunkCacheError("T04 G0 conflicting configured target FPS")
    if not explicit:
        if "fps_rational" in configured:
            rational_fps(configured["fps_rational"])
        elif "fps" in configured:
            rational_fps(configured["fps"])
        if overrides and "fps" in overrides and "fps_rational" not in overrides:
            rational_fps(overrides["fps"])
            configured.pop("fps_rational", None)
    configured.update(overrides or {})
    rate = rational_fps(explicit["fps"] if explicit else configured.get("fps_rational", configured.get("fps", source_info.get("fps_rational", source_info["fps"]))))
    return {
        "codec": configured.get("codec", "libx264"),
        "preset": configured.get("preset", "veryfast"),
        "crf": int(configured.get("crf", 18)),
        "pix_fmt": configured.get("pix_fmt", "yuv420p"),
        "width": int(configured.get("width", source_info["width"])),
        "height": int(configured.get("height", source_info["height"])),
        "fps": float(rate),
        "fps_rational": f"{rate.numerator}/{rate.denominator}",
        "video_track_timescale": int(configured.get("video_track_timescale", 90000)),
        "audio_mode": "continuous_global_compose",
    }


def safety_assessment(
    plan: dict[str, Any],
    project: Path | None = None,
    settings: dict[str, Any] | None = None,
    source_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reasons = []
    from t04_contract import SamplingContractError, require_cut_clock
    try:
        require_cut_clock(plan)
    except SamplingContractError as exc:
        reasons.append(str(exc))
    configured = plan.get("chunk_cache") or {}
    if configured.get("enabled") is False:
        reasons.append("chunk cache explicitly disabled")
    if source_info:
        if not source_info.get("codec"):
            reasons.append("source codec is unknown")
        if source_info.get("width", 0) <= 0 or source_info.get("height", 0) <= 0:
            reasons.append("source resolution is invalid")
        if source_info.get("fps", 0) <= 0:
            reasons.append("source fps is invalid")
    if settings:
        if settings.get("codec") != "libx264":
            reasons.append(f"render codec {settings.get('codec')} is not chunk-certified")
        if settings.get("pix_fmt") != "yuv420p":
            reasons.append(f"pixel format {settings.get('pix_fmt')} is not chunk-certified")
        width, height, fps = int(settings.get("width", 0)), int(settings.get("height", 0)), float(settings.get("fps", 0))
        if width <= 0 or height <= 0 or width % 2 or height % 2:
            reasons.append(f"render resolution {width}x{height} is invalid")
        if fps <= 0 or fps > 120:
            reasons.append(f"render fps {fps} is invalid")
        if not settings.get("preset") or not 0 <= int(settings.get("crf", -1)) <= 51:
            reasons.append("render preset/crf is invalid")
        if int(settings.get("video_track_timescale", 0)) <= 0:
            reasons.append("render video timescale is invalid")
    primary_windows = []
    implicit_cursor = 0.0
    for row in plan.get("segments", []):
        if row.get("layer", "primary") == "primary" and str(row.get("decision", row.get("edit_decision", "KEEP"))).upper() == "KEEP":
            if row.get("source") != "edit":
                reasons.append(f"primary {row.get('id')} source={row.get('source')} requires existing full assemble")
            spec = row.get("spec") or {}
            unsupported = sorted(set(spec) - {"input_id", "in_sec", "out_sec"})
            if unsupported:
                reasons.append(f"primary {row.get('id')} has unsupported transforms: {', '.join(unsupported)}")
            duration = _sec(row["target_sec"]) if row.get("target_sec") is not None else (_sec(spec.get("out_sec", 0)) - _sec(spec.get("in_sec", 0)))
            start = _sec(row["program_in_sec"]) if row.get("program_in_sec") is not None else implicit_cursor
            primary_windows.append((start, start + duration, row.get("id")))
            implicit_cursor = start + duration
    primary_windows.sort()
    for previous, current in zip(primary_windows, primary_windows[1:]):
        if abs(previous[1] - current[0]) > 0.001:
            reasons.append(f"timeline dependency between {previous[2]} and {current[2]} is not contiguous")
    for entity in plan.get("entities", []):
        if entity.get("type") == "TRANSITION":
            reasons.append(f"transition {entity.get('id')} crosses chunk ownership")
        if entity.get("type") == "BROLL" and any(key in entity for key in ("x", "y", "width", "height", "opacity", "blend")):
            reasons.append(f"B-roll {entity.get('id')} is not a supported full-frame overlay")
        if entity.get("type") == "SUBTITLE" and entity.get("source") and Path(str(entity["source"])).suffix.lower() != ".ass":
            reasons.append(f"subtitle source {entity.get('source')} is not ASS")
        if entity.get("timeline_dependency") or entity.get("cross_chunk_dependency"):
            reasons.append(f"entity {entity.get('id')} has a cross-chunk timeline dependency")
    tracks = plan.get("tracks") or {}
    captions = tracks.get("captions")
    if isinstance(captions, dict):
        mode = str(captions.get("mode", "burn_in")).lower()
        if mode not in {"burn_in", "burned_in", "burnsubs"}:
            reasons.append(f"subtitle mode {mode} is not chunk-certified")
        source = captions.get("source")
        if source and Path(str(source)).suffix.lower() != ".ass":
            reasons.append(f"subtitle source {source} is not ASS")
    complex_audio = any(row.get("type") in {"NARRATION", "AUDIO"} for row in plan.get("entities", []))
    complex_audio = complex_audio or any(tracks.get(name) for name in ("narration", "music", "audio"))
    if project and complex_audio:
        state = load_state(project)
        existing = state.get("artifacts", {}).get("audio_preview")
        valid_preview = False
        if existing:
            from video_workflow import audio_plan_hash

            preview = resolve_path(project, existing)
            valid_preview = preview.is_file() and state.get("audio_preview_plan_hash") == audio_plan_hash(plan)
        if not valid_preview:
            reasons.append("continuous audio preview is missing or stale")
    reasons = list(dict.fromkeys(reasons))
    return {"safe": not reasons, "fallback": "existing_full_render" if reasons else None, "reasons": reasons}


def select_render_mode(project: Path) -> dict[str, Any]:
    plan = load_plan(project)
    validate_sampling_declaration(plan)
    source = source_path(project, plan)
    source_info = probe(source)
    settings = render_settings(plan, source_info)
    assessment = safety_assessment(plan, project=project, settings=settings, source_info=source_info)
    sampling = checked_source_sampling(project, plan, source, settings, chunk_safe=assessment["safe"])
    mode = "CHUNK_CACHE" if assessment["safe"] else "FULL_RENDER"
    if mode == "FULL_RENDER" and "content_sync" in plan:
        raise ChunkCacheError("T19 content sync UNKNOWN: declared anchors require the staged assembly route")
    selected = {"render_mode": mode, "reason": None if assessment["safe"] else "; ".join(assessment["reasons"]), "assessment": assessment, "render_settings": settings}
    if sampling:
        selected["source_sampling"] = sampling
    return selected


def chunk_parts(plan: dict[str, Any], start: float, end: float) -> list[dict[str, Any]]:
    parts = []
    for row in primary_segments(plan):
        left, right = max(start, row["_timeline_start"]), min(end, row["_timeline_end"])
        if right <= left + 1e-6:
            continue
        spec = row.get("spec") or {}
        source_start = _sec(spec["in_sec"]) + (left - row["_timeline_start"])
        parts.append({
            "segment_id": row.get("id"),
            "timeline_start": left,
            "timeline_end": right,
            "source_start": source_start,
            "source_end": source_start + (right - left),
            "reason": row.get("reason", row.get("editorial_reason")),
        })
    return parts


def chunk_fingerprints(project: Path, plan: dict[str, Any], start: float, end: float, settings: dict[str, Any], ass: dict[str, Any]) -> dict[str, str]:
    parts = chunk_parts(plan, start, end)
    source_digest = str(plan.get("source_hash") or digest_file(source_path(project, plan)))
    entities = [row for row in plan.get("entities", []) if overlaps(start, end, entity_range(row))]
    broll = [row for row in entities if row.get("type") == "BROLL"]
    subtitles = [row for row in entities if row.get("type") == "SUBTITLE"]
    narration = [row for row in entities if row.get("type") == "NARRATION"]
    audio = [row for row in entities if row.get("type") == "AUDIO"]
    cues = [
        {"start": row["start"], "end": row["end"], "raw": row["raw"]}
        for row in ass.get("events", [])
        if row["start"] < end and row["end"] > start
    ]
    tracks = plan.get("tracks") or {}
    global_audio = {key: value for key, value in tracks.items() if key in {"music", "narration", "audio_master", "audio"}}
    visual_entities = [row for row in entities if row.get("type") in {"BROLL", "SUBTITLE"}]
    subtitle_payload = {"styles": ass.get("styles", []), "cues": cues, "entities": subtitles} if cues or subtitles else {"styles": [], "cues": [], "entities": []}
    return {
        "plan_hash": digest_json({"parts": parts, "visual_entities": visual_entities}),
        "source_hash": source_digest,
        "video_hash": digest_json({"source": source_digest, "parts": parts}),
        "broll_hash": digest_json([{"entity": row, "asset_hash": asset_hash(project, row)} for row in broll]),
        "subtitle_hash": digest_json(subtitle_payload),
        "narration_hash": digest_json([{"entity": row, "asset_hash": asset_hash(project, row)} for row in narration]),
        "audio_hash": digest_json({"source": source_digest, "parts": parts, "entities": [{"entity": row, "asset_hash": asset_hash(project, row)} for row in audio], "tracks": global_audio}),
        "render_settings_hash": digest_json(settings),
    }


def make_manifest(project: Path, target: float, maximum: float, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    plan = load_plan(project)
    validate_sampling_declaration(plan)
    source = source_path(project, plan)
    source_info = probe(source)
    settings = render_settings(plan, source_info, overrides)
    safety = safety_assessment(plan, project=project, settings=settings, source_info=source_info)
    sampling = checked_source_sampling(project, plan, source, settings, chunk_safe=safety["safe"])
    ass = subtitle_document(project, plan)
    boundaries = choose_boundaries(project, plan, target, maximum, settings["fps"], ass, exact=True)
    contract = resolve_timing_contract(plan, settings)
    sampling_duration = None
    if sampling:
        if len(boundaries) != 2:
            raise ChunkCacheError("T04 G0 v1 requires a single Chunk covering the source window")
        if (settings["video_track_timescale"] / rational_fps(contract["fps"])).denominator != 1:
            raise ChunkCacheError("T04 G0 output time base cannot exactly represent the target frame period")
        contract["source_sampling"] = sampling
        window = sampling["source_range"]
        sampling_duration = Fraction(window["end"]) - Fraction(window["start"])
        boundaries = [Fraction(0), sampling_duration]
    frame_end = sampling_duration if sampling_duration is not None else boundaries[-1]
    # Check the original program for gaps/overlap before quantization can hide them.
    cursor = Fraction(0)
    for row in primary_segments(plan):
        start = row["_exact_start"]
        if abs(start - cursor) > Fraction(1, 1000000):
            raise ChunkCacheError("P0 G0 program gap/overlap")
        cursor = row["_exact_end"]
    chunks = []
    for index, (start, end) in enumerate(zip(boundaries, boundaries[1:]), 1):
        chunk_id = f"CHUNK_{index:04d}"
        hashes = chunk_fingerprints(project, plan, float(start), float(end), settings, ass)
        exact_end = sampling_duration if sampling_duration is not None else end
        left, right = frame_boundary(start, contract), frame_boundary(exact_end, contract)
        chunks.append({
            "chunk_id": chunk_id,
            "timeline_start": _format_manifest_time(start),
            "timeline_end": _format_manifest_time(exact_end),
            "duration": round(float(exact_end - start), 6),
            "start_frame": left, "end_frame": right, "expected_frames": right - left,
            "quantization_error_seconds": [str(Fraction(left, 1) / rational_fps(contract["fps"]) - start),
                                            str(Fraction(right, 1) / rational_fps(contract["fps"]) - exact_end)],
            "timing_contract_hash": digest_json(contract),
            "legacy_render_settings_hash": digest_json({k: v for k, v in settings.items() if k != "fps_rational"}),
            **hashes,
            "output": f"cache/chunks/{chunk_id}/render.mp4",
            "output_hash": None,
            "status": "DIRTY",
            "dirty_reasons": ["new_chunk"],
            "audio_dirty": True,
            "audio_dirty_reasons": ["new_chunk"],
        })
    manifest = {
        "schema_version": 1,
        "project": str(project.absolute()),
        "enabled": True,
        "updated_at": now(),
        "plan_file": PLAN_NAME,
        "strategy": {"target_duration": target, "max_duration": maximum, "boundary_priority": ["keep_segment", "scene_or_entity", "narration", "broll", "subtitle", "safe_or_frame_fallback"]},
        "render_settings": settings,
        "audio_strategy": "continuous_global_compose",
        "chunk_cache_version": CHUNK_CACHE_VERSION,
        "timing_contract": contract,
        "expected_frames": frame_boundary(frame_end, contract),
        "cache_lifecycle": {
            "stale_max_bytes": int(((plan.get("chunk_cache") or {}).get("lifecycle") or {}).get("stale_max_bytes", DEFAULT_STALE_MAX_BYTES)),
            "stale_max_entries": int(((plan.get("chunk_cache") or {}).get("lifecycle") or {}).get("stale_max_entries", DEFAULT_STALE_MAX_ENTRIES)),
            "stale_chunks": [],
        },
        "safety": safety,
        "chunks": chunks,
    }
    if overrides:
        manifest["render_overrides"] = dict(overrides)
    validate_frame_boundaries(manifest)
    return manifest


# Exact application builds known to use the same encoded Chunk recipe.
# The certifier identity still changes and a previous PASS never skips decoding.
PREVIOUS_RENDERER_CODE = (
    ("c1ac0468eae3f1dbf03540e1604ee4e2db784ba3d4c2f98fe4c94afd0aa4cfc8",
     "418846c0c2ebc5bff7ee10d08cdfadedf710dcf856979fd4c5175d2087abd877"),
    ("ec80b0f856ddd63b90aa59efc3df81748ec66e03a08a5ef2137a141d27804c16",
     "418846c0c2ebc5bff7ee10d08cdfadedf710dcf856979fd4c5175d2087abd877"),
    ("23b29f3e5bdfc4bc9968733881b34c12945edf02e825455b719ab7662c3c087f",
     "418846c0c2ebc5bff7ee10d08cdfadedf710dcf856979fd4c5175d2087abd877"),
    # T05 and T06 use the same legacy picture encoding recipe.
    ("45c6431a6ee8384f6693d98c8ad15d9edb9e60009f944eabd19b12ea44dd2ba3",
     "418846c0c2ebc5bff7ee10d08cdfadedf710dcf856979fd4c5175d2087abd877"),
    # T04's direct-picture renderer is unchanged by the audio contract.
    ("d2e2560d27e4e69ff550dc2d84e2dbf28d43f610b1da6114b6860cf988aa2ba4",
     "91d32895901f03fe0a4ce8e85cbb36701024c90beacf1180171cde3ae357e509"),
    # fd5c240d's unchanged, un-sampled CFR recipe can keep its cached pictures.
    ("41f26fd24f7c43e22e09db05e3b751fb63d1cbda4aa67a7aafc087ce880ad4a6",
     "72ce61f23512ad6a9626f604795e20572030ad0bf6270824d33541a7e45e30dc"),
    ("a59eea96508e9595230d5e52c28411d37a033d224ccb12d786d722c2d4945eed",
     "7430d92ac6018f67c2641a762d22bcb75dee972edde3e44c0a08f3787a3c4a20"),
    ("3c59f41148d21f9ffbd3ba85026d330c423046943e896b649ce0e790d724a9f3",
     "defe367b6a7bf41bbcfa606fa60e47f4a698fafc98205e3ffdd3cc3c722ae0b6"),
    ("1128d0fe0f1b4f814252e8d3364b0ff4c12b8139d5c190a167edc280e3ffcab1",
     "defe367b6a7bf41bbcfa606fa60e47f4a698fafc98205e3ffdd3cc3c722ae0b6"),
    ("aead00aa5956dea7d15761df40df69829305a63010bb79416697dd2300aed2ba",
     "bf5a0c957a253292e6d6ff7c61e4ecc3234dce4f72673d08bbd97a86c32416df"),
)


def require_cache_targets(project, paths, *, writable=True):
    job = project.resolve()
    targets = tuple(Path(p).absolute() for p in paths)
    if writable:
        require_write(project, *targets)
    if any(not p.resolve().is_relative_to(job) for p in targets):
        raise ChunkCacheError("P0 cache output escapes its Job; refusing cross-project writes")


def manifest_targets(project, manifest):
    if not manifest:
        return []
    return [resolve_path(project,row['output']) for row in manifest['chunks'] if row.get('output')]


def compare_chunk(old: dict[str, Any] | None, new: dict[str, Any], project: Path, *,
                  read_only: bool = False, manifest=None, migration_file_hash=None) -> tuple[str, list[str]]:
    if not old:
        return "DIRTY", ["new_chunk"]
    reasons = [f"{field} changed" for field in HASH_FIELDS if old.get(field) != new.get(field)]
    if old.get("timing_contract_hash") and old["timing_contract_hash"] != new.get("timing_contract_hash"):
        reasons.append("timing contract changed")
    output = resolve_path(project, str(old.get("output", new["output"])))
    if output.is_file() and old.get("output_hash"):
        basis = renderer_reuse_basis(old, project, output, current_chunk=new, manifest=manifest,
                                    migration_file_hash=migration_file_hash)
        if not old.get("renderer_identity"):
            reasons.append("renderer identity missing")
        elif basis is None:
            reasons.append("renderer identity changed")
        else:
            new["renderer_reuse_basis"] = basis
    # Legacy render settings lacked fps_rational. Adding its exact spelling alone
    # does not alter their legacy render recipe or justify re-encoding the cache.
    if (not old.get("timing_contract_hash") and old.get("render_settings_hash") == new.get("legacy_render_settings_hash")
            and "render_settings_hash changed" in reasons):
        reasons.remove("render_settings_hash changed")
    if not output.is_file():
        reasons.append("output missing")
    elif old.get("output_hash") and old["output_hash"] != digest_file(output):
        reasons.append("output_hash changed")
    elif not old.get("output_hash"):
        reasons.append("new_chunk")
    if old.get("status") == "DIRTY" and old.get("dirty_reasons"):
        reasons.extend(reason for reason in old["dirty_reasons"] if reason not in reasons)
    return ("CLEAN", []) if not reasons else ("DIRTY", reasons)


@_tool_read_scope()
def refresh_manifest(project: Path, retry_request: dict | None = None,
                     decode_timeout_seconds: float | None = None, *, read_only: bool = False) -> dict[str, Any]:
    if not read_only:
        ensure_not_frozen(project, "refresh Chunk manifest")
    path = project / MANIFEST_REL
    old = read_json(path) if path.exists() else None
    if read_only:
        require_cache_targets(project,[path,*manifest_targets(project,old)],writable=False)
    else:
        validate_manifest_targets(project,old)
    target = float((old or {}).get("strategy", {}).get("target_duration", 20.0))
    maximum = float((old or {}).get("strategy", {}).get("max_duration", 30.0))
    settings = dict((old or {}).get("render_overrides") or {})
    current_plan = load_plan(project)
    validate_sampling_declaration(current_plan)
    configured = current_plan.get("chunk_cache") or {}
    rate_is_declared = bool(configured.get("timing_contract")) or any(
        key in (configured.get("render_settings") or {}) for key in ("fps", "fps_rational"))
    if rate_is_declared:
        # A previously effective rate may never hide the cadence declared by
        # the current Plan. Persist only actual CLI overrides, not defaults.
        settings = {key: value for key, value in settings.items() if key not in {"fps", "fps_rational"}}
    current = make_manifest(project, target, maximum, settings)

    # Rehash unpinned migration inputs for every comparison. Only a verified
    # executable handle inside _tool_read_scope may reuse a digest.
    old_by_output = {}
    for prior in (old or {}).get("chunks", []):
        if prior.get("output"):
            # Director clones use Windows separators, generated plans use '/'.
            slot = resolve_path(project, prior["output"])
            if slot in old_by_output:
                raise ChunkCacheError(f"P0 duplicate prior output slot: {slot}")
            old_by_output[slot] = prior
    for row in current["chunks"]:
        # A cut can move a boundary while its existing output is still in place.
        # Carry the physical slot's old hash for conflict detection and archival.
        # A coincident window in a different slot must not claim the same file.
        previous = old_by_output.get(resolve_path(project, row["output"]))
        status, reasons = compare_chunk(previous, row, project, read_only=read_only, manifest=current)
        moved = previous and any(previous.get(k) != row.get(k) for k in
                                 ("timeline_start","timeline_end","start_frame","end_frame")
                                 if k in previous and k in row)
        if moved:
            status = "DIRTY"
            # A failed measurement remains binding for its original cut only.
            # Keep its on-disk receipt, and require fresh render + certification.
            if previous.get("output_hash") and "output_hash changed" not in reasons:
                reasons = [reason for reason in reasons if reason != "P0_CERTIFICATION_FAILED"]
            if "placement changed" not in reasons:
                reasons.append("placement changed")
        row["status"] = status
        row["dirty_reasons"] = reasons
        audio_reasons = [f"{field} changed" for field in AUDIO_HASH_FIELDS if previous and previous.get(field) != row.get(field)]
        if moved:
            audio_reasons.append("placement changed")
        if previous and previous.get("audio_dirty"):
            audio_reasons.extend(previous.get("audio_dirty_reasons") or ["pending audio assemble"])
        row["audio_dirty"] = bool(audio_reasons) or not bool(previous)
        row["audio_dirty_reasons"] = audio_reasons or (["new_chunk"] if not previous else [])
        if previous:
            row["output"] = previous.get("output", row["output"])
            row["output_hash"] = previous.get("output_hash")
            row["last_render_sec"] = previous.get("last_render_sec")
            for field in ("renderer_identity", "certification", "certification_error"):
                if moved and field=="certification_error" and "P0_CERTIFICATION_FAILED" not in reasons:
                    continue
                if field in previous:
                    row[field] = previous[field]
    if read_only:
        return current
    validate_manifest_targets(project,current)
    # First carry all previous bindings, so an early failure cannot discard the
    # untouched suffix's cache metadata or orphan its successful checkpoints.
    carry_stale_cache(project, old, current)
    for row in current["chunks"]:
        reasons = set(row["dirty_reasons"])
        if (retry_request is not None and row["status"] == "DIRTY" and "P0_CERTIFICATION_FAILED" in reasons
                and (reasons == {"P0_CERTIFICATION_FAILED"} or retryable_completed_render(project, current, row))):
            # Retry only the failed measurement; dependency/output mismatches
            # remain DIRTY and require the original render/revision workflow.
            validate_chunk_contract(project, current, row, retry_request, decode_timeout_seconds)
            row["status"] = "CLEAN"
            row["dirty_reasons"] = []
            row["output_hash"] = digest_file(resolve_path(project, row["output"]))
            continue
        if row["status"] == "CLEAN":
            validate_chunk_contract(project, current, row, retry_request, decode_timeout_seconds)
    # P0 certification must not opportunistically delete historical cache files.
    write_json(path, current)
    return current


def retryable_completed_render(project: Path, manifest: dict, chunk: dict) -> bool:
    """A failed first certificate may retain pre-render dirty reasons.

    Clear those only when the saved render intent proves this exact output was
    completed for the current dependencies. A changed source/output stays dirty.
    """
    output = resolve_path(project, chunk["output"])
    intent_path = output.parent / "render-command.json"
    if not output.is_file() or not intent_path.is_file():
        return False
    intent = read_json(intent_path)
    media_hash = digest_file(output)
    committed = chunk.get("output_hash")
    if committed is None:
        # Orphan recovery can fail before it commits output_hash. The failed
        # receipt, not an arbitrary replacement file, must prove its identity.
        receipt = output.parent / "p0-certification.json"
        if not receipt.is_file():
            return False
        record = read_json(receipt)
        key = record.get("key", {})
        if (record.get("status") not in {"FAIL", "UNKNOWN"}
                or key.get("binding") != chunk_certification_binding(manifest, chunk)
                or key.get("expected_frames") != chunk["expected_frames"]
                or key.get("certifier_identity") != renderer_identity()
                or key.get("measurement_version") != P0_MEASUREMENT_VERSION):
            return False
        committed = key.get("output_sha256")
    completed = intent.get("completed_output_sha256")
    return (media_hash == committed
            and intent.get("binding") == render_intent_binding(manifest, chunk)
            and (completed == media_hash if completed else
                 output.stat().st_mtime_ns >= intent_path.stat().st_mtime_ns))


def carry_stale_cache(project: Path, old: dict[str, Any] | None, current: dict[str, Any]) -> None:
    lifecycle = current.setdefault("cache_lifecycle", {})
    stale = list(((old or {}).get("cache_lifecycle") or {}).get("stale_chunks", []))
    current_keys = {
        (round(_sec(row["timeline_start"]), 6), round(_sec(row["timeline_end"]), 6), row.get("output_hash"))
        for row in current.get("chunks", [])
    }
    for row in (old or {}).get("chunks", []):
        key = (round(_sec(row["timeline_start"]), 6), round(_sec(row["timeline_end"]), 6), row.get("output_hash"))
        if key in current_keys:
            continue
        record = {
            "chunk_id": row.get("chunk_id"),
            "output": row.get("output"),
            "output_hash": row.get("output_hash"),
            "stale_at": now(),
            "reason": "superseded_hash_or_timeline",
        }
        identity = (record["output"], record["output_hash"])
        if identity not in {(item.get("output"), item.get("output_hash")) for item in stale}:
            stale.append(record)
    lifecycle["stale_chunks"] = stale


def prune_stale_cache(project: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    require_write(project, project / MANIFEST_REL.parent)
    lifecycle = manifest.setdefault("cache_lifecycle", {})
    stale = lifecycle.setdefault("stale_chunks", [])
    active_outputs = {resolve_path(project, row["output"]): row.get("output_hash") for row in manifest.get("chunks", [])}
    chunks_root = (project / MANIFEST_REL.parent).resolve()
    candidates = []
    total_bytes = 0
    for item in list(stale):
        raw = item.get("output")
        if not raw:
            continue
        output = resolve_path(project, raw)
        if output in active_outputs:
            if item.get("output_hash") != active_outputs[output]:
                stale.remove(item)  # same cache slot was replaced; the old bytes no longer exist
            continue
        if not output.is_file():
            stale.remove(item)
            continue
        parent = output.parent.resolve()
        if parent.parent != chunks_root or not parent.name.startswith("CHUNK_"):
            continue
        size = sum(path.stat().st_size for path in parent.rglob("*") if path.is_file())
        candidates.append((item, parent, size))
        total_bytes += size
    max_bytes = int(lifecycle.get("stale_max_bytes", DEFAULT_STALE_MAX_BYTES))
    max_entries = int(lifecycle.get("stale_max_entries", DEFAULT_STALE_MAX_ENTRIES))
    removed = []
    if total_bytes > max_bytes or len(candidates) > max_entries:
        for item, parent, size in candidates:
            shutil.rmtree(parent)
            removed.append({"output": item.get("output"), "bytes": size})
            total_bytes -= size
            stale.remove(item)
            if total_bytes <= max_bytes and len(candidates) - len(removed) <= max_entries:
                break
    lifecycle["stale_bytes"] = total_bytes
    lifecycle["stale_entries"] = len(candidates) - len(removed)
    lifecycle["last_cleanup"] = {"at": now(), "removed": removed} if removed else lifecycle.get("last_cleanup")
    return {"removed": removed, "stale_bytes": total_bytes, "stale_entries": lifecycle["stale_entries"]}


def create_manifest(project: Path, target: float, maximum: float, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    ensure_not_frozen(project, "重建 Chunk manifest")
    validate_existing_cache_targets(project)
    manifest = make_manifest(project, target, maximum, overrides)
    validate_manifest_targets(project,manifest)
    write_json(project / MANIFEST_REL, manifest)
    update_cache_state(
        project,
        chunk_cache_enabled=bool(manifest["safety"]["safe"]),
        chunk_cache_version=CHUNK_CACHE_VERSION,
        total_chunks=len(manifest["chunks"]),
        cache_hits=0,
        cache_misses=len(manifest["chunks"]),
        dirty_duration=round(sum(row["duration"] for row in manifest["chunks"]), 3),
        reused_duration=0.0,
        fallback_reason=None if manifest["safety"]["safe"] else "; ".join(manifest["safety"]["reasons"]),
        last_render_mode="CHUNK_CACHE" if manifest["safety"]["safe"] else "FULL_RENDER",
    )
    return manifest


def mark_range(manifest: dict[str, Any], start: float, end: float, reason: str) -> list[str]:
    affected = []
    for chunk in manifest.get("chunks", []):
        if _sec(chunk["timeline_start"]) < end and _sec(chunk["timeline_end"]) > start:
            chunk["status"] = "DIRTY"
            chunk.setdefault("dirty_reasons", [])
            if reason not in chunk["dirty_reasons"]:
                chunk["dirty_reasons"].append(reason)
            affected.append(chunk["chunk_id"])
    return affected


def mark_audio_range(manifest: dict[str, Any], start: float, end: float, reason: str) -> list[str]:
    affected = []
    for chunk in manifest.get("chunks", []):
        if _sec(chunk["timeline_start"]) < end and _sec(chunk["timeline_end"]) > start:
            chunk["audio_dirty"] = True
            chunk.setdefault("audio_dirty_reasons", [])
            if reason not in chunk["audio_dirty_reasons"]:
                chunk["audio_dirty_reasons"].append(reason)
            affected.append(chunk["chunk_id"])
    return affected


def find_item(plan: dict[str, Any], collection: str, item_id: str) -> dict[str, Any] | None:
    return next((row for row in plan.get(collection, []) if str(row.get("id")) == item_id), None)


def plan_segment_window(plan: dict[str, Any], segment_id: str) -> tuple[float, float] | None:
    row = next((item for item in primary_segments(plan) if str(item.get("id")) == segment_id), None)
    return (row["_timeline_start"], row["_timeline_end"]) if row else None


def mark_patch_dirty(project: Path, patch: dict[str, Any], before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any] | None:
    validate_existing_cache_targets(project)
    manifest_path = project / MANIFEST_REL
    if not manifest_path.exists():
        return None
    manifest = read_json(manifest_path)
    op = patch.get("op")
    ranges: list[tuple[float, float]] = []
    reason = str(op)
    structural = False
    audio_only = op in {"move_narration", "set_audio_gain"}
    if op == "replace_subtitle":
        item = find_item(before, "entities", str(patch.get("subtitle_id")))
        window = entity_range(item or {})
        if window:
            ranges.append(window)
        else:
            ranges.extend((_sec(row["timeline_start"]), _sec(row["timeline_end"])) for row in manifest["chunks"] if row.get("subtitle_hash") != digest_json({"styles": [], "cues": [], "entities": []}))
    elif op in {"replace_broll", "replace_asset"}:
        item_id = str(patch.get("segment_id", patch.get("id")))
        before_item = find_item(before, "entities", item_id) or {}
        if op == "replace_asset" and before_item.get("type") in {"NARRATION", "AUDIO"}:
            audio_only = True
        for plan in (before, after):
            window = entity_range(find_item(plan, "entities", item_id) or {})
            if window:
                ranges.append(window)
    elif op == "move_narration":
        item_id = str(patch.get("id"))
        for plan in (before, after):
            window = entity_range(find_item(plan, "entities", item_id) or {})
            if window:
                ranges.append(window)
    elif op == "set_audio_gain":
        item_id = patch.get("id", patch.get("segment_id"))
        if item_id:
            for plan in (before, after):
                window = entity_range(find_item(plan, "entities", str(item_id)) or {})
                if window:
                    ranges.append(window)
        if not ranges:
            ranges.append((0.0, max(_sec(row["timeline_end"]) for row in manifest["chunks"])))
    elif op == "update_cut_boundary":
        segment_id = str(patch.get("segment_id"))
        old_window = plan_segment_window(before, segment_id)
        new_window = plan_segment_window(after, segment_id)
        if old_window and new_window:
            old_duration = old_window[1] - old_window[0]
            new_duration = new_window[1] - new_window[0]
            structural = abs(old_duration - new_duration) > 1e-6
            if "new_start" in patch:
                change_start = min(old_window[0], new_window[0])
            else:
                change_start = min(old_window[1], new_window[1])
            ranges.append((change_start, max(timeline_duration(before), timeline_duration(after)) if structural else max(old_window[1], new_window[1])))
    affected = []
    for start, end in ranges:
        message = f"patch:{reason}" + (":timeline_offset_changed" if structural else "")
        marker = mark_audio_range if audio_only else mark_range
        affected.extend(marker(manifest, start, end, message))
    if structural:
        manifest["needs_replan_from"] = min(start for start, _ in ranges) if ranges else 0.0
    manifest["updated_at"] = now()
    write_json(manifest_path, manifest)
    return {"affected_chunks": sorted(set(affected)), "structural": structural, "ranges": ranges}


def localized_ass(ass: dict[str, Any], start: Any, end: Any, output: Path) -> bool:
    require_path_write(output)
    s_exact = Fraction(str(start))
    e_exact = Fraction(str(end))
    rows = []
    for event in ass.get("events", []):
        ev_s = event.get("_exact_start", Fraction(str(event["start"])))
        ev_e = event.get("_exact_end", Fraction(str(event["end"])))
        if ev_s >= e_exact or ev_e <= s_exact:
            continue
        fields = list(event["fields"])
        if ev_e <= ev_s or ass_time(ev_s) == ass_time(ev_e):
            raise ChunkCacheError("ASS 字幕本身不足一个可表示的时间间隔，请核对字幕起止点。")
        fields[1] = ass_time(max(ev_s, s_exact) - s_exact)
        fields[2] = ass_time(min(ev_e, e_exact) - s_exact)
        # A boundary may leave a sub-centisecond overlap. Even a trailing
        # zero-length packet can suppress the first valid cue in FFmpeg.
        if fields[1] != fields[2]:
            rows.append(",".join(fields))
    if not rows:
        return False
    output.write_text(ass["header"] + "\n".join(rows) + "\n", encoding="utf-8-sig")
    return True


def broll_entities(plan: dict[str, Any], start: float, end: float) -> list[dict[str, Any]]:
    return [row for row in plan.get("entities", []) if row.get("type") == "BROLL" and overlaps(start, end, entity_range(row))]


def chunk_video_command(project, plan, manifest, chunk):
    """Build the exact FFmpeg recipe without touching the cache."""
    settings = manifest["render_settings"]
    rate_arg = (f"{settings['fps']:.6f}" if manifest["timing_contract"]["legacy_plan"]
                else settings["fps_rational"])
    source = source_path(project, plan)
    chunk_dir = resolve_path(project, chunk["output"]).parent
    base_output = chunk_dir / "base.mp4"
    c_start, c_end = _sec(chunk["timeline_start"]), _sec(chunk["timeline_end"])
    parts = chunk_parts(plan, c_start, c_end)
    if not parts:
        raise ChunkCacheError(f"{chunk['chunk_id']} 没有 primary 内容")
    overlays = broll_entities(plan, c_start, c_end)
    # A full-range primary must not make FFmpeg expand limited-range overlay
    # luma a second time while negotiating its alpha plane.
    output_range = ":out_range=tv" if overlays else ""
    range_tag = ",setparams=range=limited" if overlays else ""
    fast_single_part = len(parts) == 1
    if fast_single_part:
        part = parts[0]
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{part['source_start']:.6f}",
            "-t", f"{part['source_end'] - part['source_start']:.6f}",
            "-i", str(source),
        ]
    else:
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    filters = []
    labels = []
    for index, part in enumerate(parts):
        label = f"v{index}"
        if fast_single_part:
            filters.append(
                f"[0:v]setpts=PTS-STARTPTS,scale={settings['width']}:{settings['height']}:flags=lanczos{output_range},"
                f"fps={rate_arg},format={settings['pix_fmt']}{range_tag}[{label}]"
            )
        else:
            filters.append(
                f"[0:v]trim=start={part['source_start']:.6f}:end={part['source_end']:.6f},"
                f"setpts=PTS-STARTPTS,scale={settings['width']}:{settings['height']}:flags=lanczos{output_range},"
                f"fps={rate_arg},format={settings['pix_fmt']}{range_tag}[{label}]"
            )
        labels.append(f"[{label}]")
    if len(labels) > 1:
        filters.append("".join(labels) + f"concat=n={len(labels)}:v=1:a=0[base]")
        current = "base"
    else:
        current = labels[0].strip("[]")
    for overlay_index, entity in enumerate(overlays, 1):
        asset = resolve_path(project, str(entity.get("source")))
        if not asset.is_file():
            raise ChunkCacheError(f"B-roll 素材不存在: {asset}")
        command.extend(["-i", str(asset)])
        window = entity_range(entity)
        assert window
        left, right = max(c_start, window[0]), min(c_end, window[1])
        local_start = left - c_start
        asset_start = left - window[0]
        duration = right - left
        br_label = f"br{overlay_index}"
        out_label = f"ov{overlay_index}"
        if "prepared_sampling" in entity:
            from broll_sampling import entity_bounds
            rate = Fraction(settings["fps_rational"])
            b_left, b_right, _ = entity_bounds(entity, rate)
            begin, stop = int(b_left * rate), int(b_right * rate)
            first = max(begin,chunk["start_frame"])
            last = min(stop,chunk["end_frame"])
            if first >= last:
                raise ChunkCacheError("T21 UNKNOWN: empty prepared frame overlap")
            offset = first - chunk["start_frame"]
            trim = f"trim=start_frame={first-begin}:end_frame={last-begin},setpts=PTS-STARTPTS"
            clock = f"fps={rate},setpts=PTS-STARTPTS+{offset}"
            enable = f"gte(n,{offset})*lt(n,{last-chunk['start_frame']})"
        else:
            trim = f"trim=start={asset_start:.6f}:duration={duration:.6f},setpts=PTS-STARTPTS+{local_start:.6f}/TB"
            clock = f"fps={rate_arg}"
            enable = f"gte(t,{local_start:.6f})*lt(t,{local_start + duration:.6f})"
        filters.append(
            f"[{overlay_index}:v]{trim},scale={settings['width']}:{settings['height']}:flags=lanczos:out_range=tv,"
            f"{clock},format=yuva420p,setparams=range=limited[{br_label}]"
        )
        filters.append(
            f"[{current}][{br_label}]overlay=0:0:eof_action=pass:enable='{enable}'[{out_label}]"
        )
        current = out_label
    command.extend([
        "-filter_complex", ";".join(filters), "-map", f"[{current}]", "-an",
        "-c:v", settings["codec"], "-preset", settings["preset"], "-crf", str(settings["crf"]),
        "-pix_fmt", settings["pix_fmt"], "-r", rate_arg,
        "-video_track_timescale", str(settings["video_track_timescale"]), "-movflags", "+faststart", str(base_output),
    ])
    if not manifest["timing_contract"]["legacy_plan"]:
        # This bounds newly sampled output by the declared Plan interval; it is
        # never used to repair or trim an already failing cached media file.
        command[-1:-1] = ["-frames:v", str(chunk["expected_frames"])]
    return command


def sampling_files(project, chunk, attempt, *, writable):
    identifier = attempt.get("id", "")
    if not re.fullmatch(r"[0-9a-f]{32}", identifier):
        raise ChunkCacheError("T04 G1 invalid render attempt identity")
    output = resolve_path(project, chunk["output"])
    staged = output.parent / f".t04-{identifier}.pending.mp4"
    observed = output.parent / f".t04-{identifier}.enc-pre.txt"
    require_cache_targets(project, [output, staged, observed], writable=writable)
    return output, staged, observed


def sampling_evidence(project, manifest, chunk, intent, media, observations):
    from t04_sampling import SamplingError, build_receipt, inspect_source

    policy = sampling_contract(manifest)
    attempt = intent["sampling_attempt"]
    closed = intent.get("completed_output_sha256")
    if (not closed or mux_file_hash(media) != closed
            or not attempt.get("observations_sha256")
            or mux_file_hash(observations) != attempt["observations_sha256"]):
        raise ChunkCacheError("T04 G1 UNKNOWN: completed render/observation evidence absent or changed")
    source = source_path(project, load_plan(project))
    if digest_file(source) != policy["source_observation"]["sha256"]:
        raise ChunkCacheError("T04 G1 source bytes changed")
    window = policy["source_range"]
    try:
        measured = build_receipt(inspect_source(source, runner=run), output=media,
            observation=observations, source_start=Fraction(window["start"]),
            source_end=Fraction(window["end"]), fps=rational_fps(policy["target_fps"]),
            expected_frames=chunk["expected_frames"], runner=run)
    except SamplingError as exc:
        raise ChunkCacheError(f"T04 G1 source-frame verification failed: {exc}") from exc
    if (digest_file(source) != policy["source_observation"]["sha256"]
            or mux_file_hash(media) != closed or mux_file_hash(observations) != attempt["observations_sha256"]):
        raise ChunkCacheError("T04 G1 inputs or observations changed during verification")
    return {"version": 1, "attempt_id": attempt["id"], "output_sha256": closed,
            "observations_sha256": attempt["observations_sha256"], "policy": policy,
            "chunk": chunk["chunk_id"], "program_frame_interval": [chunk["start_frame"], chunk["end_frame"]],
            "render_binding": intent["binding"], "runtime": intent["runtime"], **measured}


def checked_sampled_chunk(project, manifest, chunk):
    output = resolve_path(project, chunk["output"])
    path = output.parent / "render-command.json"
    require_cache_targets(project, [path], writable=False)
    intent = read_json(path) if path.is_file() else {}
    attempt = intent.get("sampling_attempt")
    if not attempt or not intent.get("source_frame_receipt"):
        raise ChunkCacheError("T04 G1 UNKNOWN: source-frame receipt missing")
    if (intent.get("binding") != render_intent_binding(manifest, chunk)
            or intent.get("runtime", {}).get("identity") != chunk_render_identity(manifest)
            or intent.get("runtime", {}).get("command_sha256") != digest_json(intent.get("command"))
            or intent.get("runtime", {}).get("environment") != renderer_environment()):
        raise ChunkCacheError("T04 G1 source-frame receipt binds another renderer or dependencies")
    _, staged, observations = sampling_files(project, chunk, attempt, writable=False)
    if os.path.lexists(staged):
        raise ChunkCacheError("T04 G1 pending sampled media still exists")
    verified = sampling_evidence(project, manifest, chunk, intent, output, observations)
    if verified != intent["source_frame_receipt"]:
        raise ChunkCacheError("T04 G1 source-frame receipt differs from actual observations")
    return verified


def publish_sampled_chunk(project, manifest, chunk, path, intent):
    attempt = intent["sampling_attempt"]
    output, staged, observations = sampling_files(project, chunk, attempt, writable=True)
    closed = intent.get("completed_output_sha256")
    if (intent.get("binding") != render_intent_binding(manifest, chunk)
            or intent["runtime"]["identity"] != chunk_render_identity(manifest)
            or intent["runtime"]["environment"] != renderer_environment()
            or intent["runtime"]["command_sha256"] != digest_json(intent.get("command"))):
        raise ChunkCacheError("T04 G1 render attempt identity changed")
    published = (closed and not os.path.lexists(staged) and mux_file_hash(output) == closed
                 and mux_file_id(output) == attempt.get("closed_file_id")
                 and bool(intent.get("source_frame_receipt")))
    media = output if published else staged
    if not closed or not media.is_file() or mux_file_id(media) != attempt.get("closed_file_id"):
        raise ChunkCacheError("T04 G1 UNKNOWN: render attempt lacks owned completed media")
    verified = sampling_evidence(project, manifest, chunk, intent, media, observations)
    if intent.get("source_frame_receipt"):
        if intent["source_frame_receipt"] != verified:
            raise ChunkCacheError("T04 G1 staged source-frame receipt differs from observations")
    else:
        if read_json(path) != intent:
            raise ChunkCacheError("T04 G1 render intent changed")
        intent = {**intent, "source_frame_receipt": verified}
        write_json(path, intent)
    if published:
        return
    previous = intent["previous_output_sha256"]
    if (read_json(path) != intent or mux_file_hash(staged) != closed
            or mux_file_id(staged) != attempt["closed_file_id"]
            or mux_file_hash(output) != previous
            or (mux_file_id(output) if previous else None) != attempt["previous_file_id"]):
        raise ChunkCacheError("T04 G1 sampled publication CAS conflict")
    _verify_active_tools()
    if previous is None:
        if os.name == "nt":
            staged.rename(output)
        else:
            os.link(staged, output)
            staged.unlink()
    else:
        staged.replace(output)


def preserve_prior_sampling(project, chunk, path, intent):
    attempt = intent.get("sampling_attempt")
    if not attempt:
        return
    output, staged, observations = sampling_files(project, chunk, attempt, writable=True)
    if (os.path.lexists(staged) or not intent.get("source_frame_receipt")
            or not chunk.get("output_hash")
            or mux_file_hash(output) != chunk["output_hash"]
            or chunk["output_hash"] != intent.get("completed_output_sha256")
            or mux_file_hash(observations) != attempt.get("observations_sha256")):
        raise ChunkCacheError("T04 G1 unresolved sampled render attempt; preserve its evidence")
    archive = path.with_name(f".t04-{attempt['id']}.receipt.json")
    require_cache_targets(project, [archive])
    raw = path.read_bytes()
    if archive.exists():
        if archive.read_bytes() != raw:
            raise ChunkCacheError("T04 G1 render history conflict")
    else:
        with archive.open("xb") as handle:
            handle.write(raw)


def render_sampled_chunk(project, plan, manifest, chunk, path):
    from t04_sampling import SamplingError, encoder_observation_args, inspect_source, video_filter_prefix

    started = time.perf_counter()
    source = source_path(project, plan)
    policy = sampling_contract(manifest)
    prior = read_json(path) if path.is_file() else {}
    preserve_prior_sampling(project, chunk, path, prior)
    if prior and not prior.get("sampling_attempt"):
        output = resolve_path(project, chunk["output"])
        legacy_stage = output.parent / "render-pending.mp4"
        if (os.path.lexists(legacy_stage) or not chunk.get("output_hash")
                or prior.get("completed_output_sha256") != chunk["output_hash"]):
            raise ChunkCacheError("T04 G1 unresolved legacy render intent; preserve its evidence")
    attempt = {"id": uuid.uuid4().hex}
    output, staged, observed = sampling_files(project, chunk, attempt, writable=True)
    if os.path.lexists(staged) or os.path.lexists(observed) or mux_file_hash(output) != chunk.get("output_hash"):
        raise ChunkCacheError("T04 G1 render stage or prior output conflict")
    attempt["previous_file_id"] = mux_file_id(output) if output.exists() else None
    identity = chunk_render_identity(manifest)
    ffmpeg = identity["ffmpeg"].get("path")
    if not ffmpeg or digest_file(source) != policy["source_observation"]["sha256"]:
        raise ChunkCacheError("T04 G0 renderer unavailable or source bytes changed")
    settings = manifest["render_settings"]
    window = policy["source_range"]
    try:
        prefix = video_filter_prefix(inspect_source(source, runner=run),
                                     Fraction(window["start"]), Fraction(window["end"]))
    except SamplingError as exc:
        raise ChunkCacheError(f"T04 G0 exact sampling window rejected: {exc}") from exc
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n", "-copyts", "-i", str(source),
               "-filter_complex",
               f"{prefix},scale={settings['width']}:{settings['height']}:flags=lanczos,"
               f"fps={settings['fps_rational']}:round=near,format={settings['pix_fmt']}[v]",
               "-map", "[v]", "-an", "-c:v", settings["codec"], "-preset", settings["preset"],
               "-crf", str(settings["crf"]), "-fps_mode", "passthrough",
               "-frames:v", str(chunk["expected_frames"]), "-video_track_timescale",
               str(settings["video_track_timescale"]), "-movflags", "+faststart",
               *encoder_observation_args(observed), str(staged)]
    version = run([ffmpeg, "-version"], cwd=project, capture=True).stdout.splitlines()[0]
    intent = {"command": command, "binding": render_intent_binding(manifest, chunk),
              "previous_output_sha256": chunk.get("output_hash"), "sampling_attempt": attempt,
              "runtime": {"identity": identity, "environment": renderer_environment(), "version": version,
                          "recipe": "t04_observed_ffmpeg_v1", "command_sha256": digest_json(command)}}
    write_json(path, intent)
    run(command, cwd=project)
    if read_json(path) != intent:
        raise ChunkCacheError("T04 G1 render intent changed during encoding")
    if not staged.is_file() or not observed.is_file():
        raise ChunkCacheError("T04 G1 UNKNOWN: renderer did not close media and observations")
    attempt["closed_file_id"] = mux_file_id(staged)
    attempt["observations_sha256"] = mux_file_hash(observed)
    intent["completed_output_sha256"] = mux_file_hash(staged)
    write_json(path, intent)
    publish_sampled_chunk(project, manifest, chunk, path, intent)
    return time.perf_counter() - started


def _direct_slot(output, chunk):
    before = mux_file_hash(output)
    if before is not None and before != chunk.get("output_hash"):
        raise ChunkCacheError(f"P0_OUTPUT_IDENTITY_CHANGED: unowned or changed render target: {output}")
    return before, mux_file_id(output) if before else None


def _publish_direct(staged, output, intent_path, intent, before):
    """Close a direct encode or its recovery against the same destination."""
    expected, prior_id = before
    if (not intent.get("completed_output_sha256") or read_json(intent_path) != intent
            or mux_file_hash(staged) != intent["completed_output_sha256"]
            or mux_file_hash(output) != expected
            or expected and mux_file_id(output) != prior_id):
        raise ChunkCacheError(f"P0_OUTPUT_IDENTITY_CHANGED: direct publication conflict: {output}")
    _verify_active_tools()
    if expected:
        staged.replace(output)
    elif os.name == "nt":
        staged.rename(output)
    else:
        os.link(staged,output)
        staged.unlink()


def render_chunk(project: Path, plan: dict[str, Any], manifest: dict[str, Any], chunk: dict[str, Any]) -> float:
    output = resolve_path(project,chunk["output"])
    require_cache_targets(project,[output,*(output.parent/name for name in
        ("base.mp4","subbed.mp4","subtitles.ass","render-command.json","render-pending.mp4"))])
    started = time.perf_counter()
    chunk_dir = output.parent
    chunk_dir.mkdir(parents=True, exist_ok=True)
    intent_path = chunk_dir / "render-command.json"
    if sampling_contract(manifest):
        return render_sampled_chunk(project, plan, manifest, chunk, intent_path)
    before = _direct_slot(output,chunk)
    if intent_path.is_file():
        preserve_prior_sampling(project, chunk, intent_path, read_json(intent_path))
    base_output = chunk_dir / "base.mp4"
    final_output = output
    settings = manifest["render_settings"]
    command = chunk_video_command(project, plan, manifest, chunk)
    binding = render_intent_binding(manifest, chunk)
    identity = renderer_identity()
    ffmpeg = identity["ffmpeg"].get("path")
    if not ffmpeg:
        raise ChunkCacheError("找不到命令: ffmpeg")
    command[0] = ffmpeg
    version = run([ffmpeg, "-version"], cwd=project, capture=True).stdout.splitlines()[0]
    runtime = {"identity": identity, "environment": renderer_environment(),
               "version": version, "command_sha256": digest_json(command)}
    prepared = {"command": command, "binding": binding,
                "previous_output_sha256": chunk.get("output_hash")}
    write_json(chunk_dir / "render-command.json", prepared)
    run(command, cwd=project)
    ass = subtitle_document(project, plan)
    local_ass = chunk_dir / "subtitles.ass"
    staged_output = chunk_dir / "render-pending.mp4"
    require_cache_targets(project,[staged_output])
    if localized_ass(ass, chunk["timeline_start"], chunk["timeline_end"], local_ass):
        runtime["recipe"] = "orkas_subtitle_bake_v1"
        subbed_output = chunk_dir / "subbed.mp4"
        run(ovs_command("edit", "burnsubs", str(base_output), "--srt", str(local_ass), "--out", str(subbed_output)), cwd=project)
        run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(subbed_output),
            "-map", "0:v:0", "-c", "copy", "-video_track_timescale", str(settings["video_track_timescale"]),
            "-movflags", "+faststart", str(staged_output),
        ])
        base_output.unlink(missing_ok=True)
        subbed_output.unlink(missing_ok=True)
    else:
        runtime["recipe"] = "direct_ffmpeg_v1"
        base_output.replace(staged_output)
    intent_path = chunk_dir / "render-command.json"
    intent = read_json(intent_path)
    if intent != prepared or renderer_identity() != identity or renderer_environment() != runtime["environment"]:
        raise ChunkCacheError("P0 UNKNOWN render identity changed during execution")
    intent.update(runtime=runtime, completed_output_sha256=digest_file(staged_output))
    write_json(intent_path, intent)
    _publish_direct(staged_output,final_output,intent_path,intent,before)
    return time.perf_counter() - started


def ensure_story_gate(project: Path) -> None:
    state = load_state(project)
    if state.get("status") not in STORY_STATES:
        raise ChunkCacheError(f"Chunk Render 需要 STORY_LOCKED；当前 {state.get('status')}")


def recover_interrupted_chunk(project: Path, plan: dict[str, Any], manifest: dict[str, Any], chunk: dict[str, Any]) -> bool:
    """Adopt a complete orphaned output left behind before manifest checkpointing."""
    require_write(project)
    if chunk.get("status") == "CLEAN":
        return False
    reasons = set(chunk.get("dirty_reasons") or [])
    previous = chunk.get("output_hash")
    if (not chunk.get("output") or not reasons or "P0_CERTIFICATION_FAILED" in reasons
            or not previous and not reasons.issubset({"new_chunk", "output missing"})):
        return False
    output = resolve_path(project, chunk["output"])
    staged = output.parent / "render-pending.mp4"
    intent_path = output.parent / "render-command.json"
    require_cache_targets(project, [output, staged, intent_path])
    local_ass = output.parent / "subtitles.ass"
    subtitle_path = subtitle_source(project, plan)
    inputs = [project / "MASTER_EDIT_PLAN.json"] + ([subtitle_path] if subtitle_path else [])
    intent = read_json(intent_path) if intent_path.is_file() else {}
    if sampling_contract(manifest):
        if not intent.get("sampling_attempt"):
            if not previous and os.path.lexists(output):
                raise ChunkCacheError("T04 G1 UNKNOWN: unowned orphaned sampled media")
            return False
        if intent.get("binding") != render_intent_binding(manifest, chunk):
            preserve_prior_sampling(project, chunk, intent_path, intent)
            return False
        publish_sampled_chunk(project, manifest, chunk, intent_path, intent)
        chunk["renderer_identity"] = intent["binding"]["renderer_identity"]
        chunk["output_hash"] = digest_file(output)
        validate_chunk_contract(project, manifest, chunk)
        chunk.update(status="CLEAN", dirty_reasons=[])
        return True
    completed = intent.get("completed_output_sha256")
    if previous:
        if (not completed or completed==previous or intent.get("previous_output_sha256")!=previous
                or intent.get("binding")!=render_intent_binding(manifest,chunk)):
            return False
        current = digest_file(output) if output.is_file() else None
        recovered = output if current==completed else staged if current==previous and staged.is_file() else None
    else:
        recovered = output if output.is_file() else staged if completed and staged.is_file() else None
    if recovered is None:
        if completed:
            raise ChunkCacheError(f"P0 UNKNOWN completed render bytes missing: {output}")
        return False
    if recovered == staged:
        before = _direct_slot(output,chunk)
    if not intent:
        raise ChunkCacheError(f"P0 UNKNOWN orphan renderer provenance: {output}")
    if intent.get("binding") != render_intent_binding(manifest, chunk):
        raise ChunkCacheError(f"P0 UNKNOWN orphan render intent mismatch: {output}")
    if completed:
        if completed != digest_file(recovered):
            raise ChunkCacheError(f"P0_OUTPUT_IDENTITY_CHANGED: orphan bytes conflict: {output}")
    elif recovered.stat().st_mtime_ns < intent_path.stat().st_mtime_ns:
        raise ChunkCacheError(f"P0 UNKNOWN orphan render intent mismatch: {output}")
    if not completed:
        if recovered.stat().st_mtime < max(path.stat().st_mtime for path in inputs if path.is_file()):
            return False
        if local_ass.is_file() and recovered.stat().st_mtime < local_ass.stat().st_mtime:
            return False
    try:
        info = probe(recovered)
    except Exception as exc:
        raise ChunkCacheError(f"P0 UNKNOWN cannot decode orphan Chunk: {recovered}") from exc
    settings = manifest["render_settings"]
    duration_ok = abs(info["video_duration"] - float(chunk["duration"])) <= 0.12
    format_ok = (
        info["codec"] == "h264"
        and info["pix_fmt"] == settings["pix_fmt"]
        and info["width"] == settings["width"]
        and info["height"] == settings["height"]
        and abs(info["fps"] - settings["fps"]) <= 0.001
        and not info["has_audio"]
    )
    if not (duration_ok and format_ok):
        raise ChunkCacheError(f"P0 UNKNOWN orphan format or duration mismatch: {recovered}")
    if recovered == staged:
        _publish_direct(staged,output,intent_path,intent,before)
    chunk["renderer_identity"] = intent["binding"]["renderer_identity"]
    validate_chunk_contract(project, manifest, chunk)
    chunk["output_hash"] = digest_file(output)
    chunk["status"] = "CLEAN"
    chunk["dirty_reasons"] = []
    chunk["last_render_sec"] = chunk.get("last_render_sec") or 0.0
    return True


from workflow_orchestrator import heavy_operation, profiled_run

def render_all(project: Path, use_cache: bool = True) -> dict[str, Any]:
    ensure_not_frozen(project, "Chunk Render")
    validate_existing_cache_targets(project)
    return _render_all(project,use_cache)


def validate_existing_cache_targets(project):
    path=project/MANIFEST_REL
    validate_manifest_targets(project,read_json(path) if path.is_file() else None)


def validate_manifest_targets(project,manifest):
    outputs=manifest_targets(project,manifest)
    all_targets=[project/MANIFEST_REL,project/STATE_NAME,*outputs]
    for output in outputs:
        all_targets.extend(output.parent/name for name in
            ("history","base.mp4","subbed.mp4","render-pending.mp4","subtitles.ass","render-command.json",
             "p0-certification.json","certification-history","certification-attempts"))
    require_cache_targets(project,all_targets)


@heavy_operation
@_tool_read_scope()
def _render_all(project: Path, use_cache: bool = True) -> dict[str, Any]:
    ensure_story_gate(project)
    manifest = refresh_manifest(project)
    if not manifest.get("safety", {}).get("safe", False):
        raise ChunkCacheError("Chunk Cache 不安全，回退现有完整 Render: " + "; ".join(manifest["safety"]["reasons"]))
    plan = load_plan(project)
    hits = misses = 0
    rendered = reused = 0.0
    audio_dirty_duration = 0.0
    elapsed = 0.0
    logs = []
    for chunk in manifest["chunks"]:
        output = resolve_path(project, chunk["output"])
        recovered = recover_interrupted_chunk(project, plan, manifest, chunk) if use_cache or sampling_contract(manifest) else False
        if recovered:
            manifest["updated_at"] = now()
            write_json(project / MANIFEST_REL, manifest)
            logs.append(f"{chunk['chunk_id']} RECOVERED")
        elif "renderer identity missing" in chunk.get("dirty_reasons", []) and use_cache:
            raise ChunkCacheError(f"{chunk['chunk_id']}: P0 UNKNOWN cached renderer identity")
        elif "output_hash changed" in chunk.get("dirty_reasons", []) and output.is_file():
            chunk["certification_error"] = "P0_OUTPUT_IDENTITY_CHANGED: committed cache bytes changed; not an orphan"
            write_json(project / MANIFEST_REL, manifest)
            raise ChunkCacheError(f"{chunk['chunk_id']}: {chunk['certification_error']}")
        if chunk.get("audio_dirty"):
            audio_dirty_duration += chunk["duration"]
        if use_cache and chunk["status"] == "CLEAN":
            validate_chunk_contract(project, manifest, chunk)
            hits += 1
            reused += chunk["duration"]
            logs.append(f"{chunk['chunk_id']} HIT")
            continue
        misses += 1
        rendered += chunk["duration"]
        reason = ", ".join(chunk.get("dirty_reasons") or ["cache disabled"])
        logs.append(f"{chunk['chunk_id']} DIRTY: {reason}")
        output = resolve_path(project, chunk["output"])
        if not sampling_contract(manifest) and output.is_file() and not chunk.get("output_hash"):
            raise ChunkCacheError(f"P0 UNKNOWN unowned render output: {output}")
        if "P0_CERTIFICATION_FAILED" in chunk.get("dirty_reasons", []) and output.is_file():
            validate_chunk_contract(project, manifest, chunk)
        if output.is_file():
            saved = output.parent / "history" / (digest_file(output) + ".mp4")
            require_cache_targets(project,[output,saved])
            if not saved.exists():
                saved.parent.mkdir(exist_ok=True)
                shutil.copy2(output, saved)
        seconds = render_chunk(project, plan, manifest, chunk)
        elapsed += seconds
        output = resolve_path(project, chunk["output"])
        chunk["output_hash"] = digest_file(output)
        chunk["renderer_identity"] = digest_json(chunk_render_identity(manifest))
        validate_chunk_contract(project, manifest, chunk)
        chunk["status"] = "CLEAN"
        chunk["dirty_reasons"] = []
        chunk["last_render_sec"] = round(seconds, 3)
        # Persist each completed chunk immediately. A long source-led render can
        # otherwise lose every cache hit when a later ffmpeg/OVS subprocess is
        # interrupted, forcing already verified chunks to render again.
        manifest["updated_at"] = now()
        write_json(project / MANIFEST_REL, manifest)
    total_duration = sum(row["duration"] for row in manifest["chunks"])
    metrics = {
        "total_chunks": len(manifest["chunks"]),
        "cache_hits": hits,
        "cache_misses": misses,
        "dirty_duration": round(rendered, 3),
        "total_duration": round(total_duration, 3),
        "rendered_duration": round(rendered, 3),
        "reused_duration": round(reused, 3),
        "cache_hit_ratio": round(hits / len(manifest["chunks"]), 6) if manifest["chunks"] else 0,
        "duration_reuse_ratio": round(reused / total_duration, 6) if total_duration else 0,
        "render_time": round(elapsed, 3),
        "audio_dirty_duration": round(audio_dirty_duration, 3),
    }
    manifest["last_render"] = {"at": now(), "logs": logs, "metrics": metrics}
    manifest.pop("needs_replan_from", None)
    write_json(project / MANIFEST_REL, manifest)
    update_cache_state(
        project,
        chunk_cache_enabled=True,
        chunk_cache_version=CHUNK_CACHE_VERSION,
        total_chunks=metrics["total_chunks"],
        cache_hits=metrics["cache_hits"],
        cache_misses=metrics["cache_misses"],
        dirty_duration=metrics["dirty_duration"],
        reused_duration=metrics["reused_duration"],
        fallback_reason=None,
        last_render_mode="CHUNK_CACHE",
        last_render_seconds=metrics["render_time"],
    )
    return {"logs": logs, "metrics": metrics}


def compatible_for_copy(infos: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    fields = ("codec", "profile", "pix_fmt", "width", "height", "time_base")
    first = infos[0]
    reasons = []
    for index, info in enumerate(infos[1:], 2):
        for field in fields:
            if info.get(field) != first.get(field):
                reasons.append(f"chunk {index} {field} mismatch")
        if abs(info.get("fps", 0) - first.get("fps", 0)) > 0.001:
            reasons.append(f"chunk {index} fps mismatch")
    return not reasons, reasons


def align_ovs_input_clocks(project, paths, infos, timescale):
    """Give OVS inputs an exact common track clock before its concat demuxer."""
    bases = [Fraction(info["time_base"]) for info in infos]
    if len(set(bases)) <= 1:
        return paths, []
    target = Fraction(1, timescale)
    attempt = project / "cache/chunks" / ("fallback-clock-" + uuid.uuid4().hex)
    require_cache_targets(project, [attempt])
    attempt.mkdir()
    outputs, evidence = [], []
    for index, (path, base) in enumerate(zip(paths, bases), 1):
        if base == target:
            outputs.append(path)
            continue
        prepared = attempt / f"{index:04d}.mp4"
        require_cache_targets(project, [prepared])
        source_hash = digest_file(path)
        source, _ = mux_stream(path, "v:0")
        completed = run(["ffmpeg", "-v", "error", "-xerror", "-n", "-copyts", "-i", str(path),
                         "-map", "0:v:0", "-c:v", "copy", "-avoid_negative_ts", "disabled",
                         "-video_track_timescale", str(timescale), "-movie_timescale", str(timescale),
                         str(prepared)], cwd=project)
        normalized, _ = mux_stream(prepared, "v:0")
        row = {"input": str(path), "input_sha256": source_hash, "input_time_base": str(base),
               "output": str(prepared), "output_sha256": digest_file(prepared),
               "output_time_base": normalized["time_base"], "argv": list(completed.args),
               "exit_code": completed.returncode, "input_packet_identity": source["packet_identity"],
               "output_packet_identity": normalized["packet_identity"]}
        if (completed.stderr.strip() or digest_file(path) != source_hash
                or normalized["time_base"] != str(target)
                or any(source[key] != normalized[key] for key in (
                    "packet_identity", "packet_count", "extradata_hash", "start", "duration", "presentation_end"
                ))):
            write_json(attempt/"clock-rejection.json", row)
            raise ChunkCacheError("T09 G3 fallback track-clock alignment could not preserve exact video packets")
        outputs.append(prepared)
        evidence.append(row)
    write_json(attempt/"clock-alignment.json", {"target_time_base": str(target), "inputs": evidence})
    return outputs, evidence


def render_global_audio(project: Path, plan: dict[str, Any], output: Path) -> tuple[Path, str]:
    from t05_audio_contract import produce, require_audio

    require_write(project, output)
    state = load_state(project)
    existing = state.get("artifacts", {}).get("audio_preview")
    if existing:
        path, _ = require_audio(project, plan, existing)
        return path, "reused_p0_audio_preview"
    path, _, hit = produce(project, plan, global_audio=True)
    return path, "reused_certified_global_audio" if hit else "continuous_source_audio"


def validate_assemble_targets(project: Path, output: Path) -> None:
    root = project / "cache/chunks"
    publications = [output, *mux_paths(output)]
    intermediates = [project / "qa" / name for name in ("p0-assemble.json", "p0-assembled-certification.json")]
    intermediates += [root / name for name in ("assembled-video.mp4", "concat.txt", "global-audio.m4a", "p0-concat-certification.json")]
    require_cache_targets(project, publications + intermediates)
    validate_existing_cache_targets(project)
    current = project / MANIFEST_REL
    owned = [project / name for name in (PLAN_NAME, STATE_NAME, MANIFEST_REL)]
    if current.is_file():
        owned.extend(manifest_targets(project, read_json(current)))
    preview = load_state(project).get("artifacts", {}).get("audio_preview")
    if preview:
        owned.append(resolve_path(project, preview))
    if {p.resolve() for p in publications} & {p.resolve() for p in owned + intermediates}:
        raise ChunkCacheError("P0 G4 Assemble output aliases a Job input or intermediate")


def chunk_renderer_code():
    """An Assemble-only change keeps the verified C.6 picture renderer identity."""
    source = Path(__file__).read_bytes()
    prefix, _, remainder = source.partition(b"\ndef validate_assemble_targets(")
    _, boundary, tail = remainder.partition(b"\ndef parser()")
    prefix = prefix.replace(b'"chunk_code": chunk_renderer_code()', b'"chunk_code": digest_file(Path(__file__))', 1)
    if boundary and hashlib.sha256(prefix + boundary + tail).hexdigest() == "e42e86692c9b0ddade9198c5d6da83c3c42e5a69fc12bd82f986ae89e5737f8a":
        return "41f26fd24f7c43e22e09db05e3b751fb63d1cbda4aa67a7aafc087ce880ad4a6"
    return hashlib.sha256(source).hexdigest()


def mux_paths(output):
    return tuple(output.with_name(f".{output.name}.assemble-{suffix}")
                 for suffix in ("intent.json", "staged.mp4", "writing.mp4"))


def mux_file_hash(path):
    if not os.path.lexists(path):
        return None
    if path.is_symlink() or path.is_junction() or not path.is_file() or path.stat().st_nlink != 1:
        raise ChunkCacheError(f"P0 G4 unexpected or aliased mux file: {path}")
    return digest_file(path)


def mux_file_id(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


def mux_attempt_id(intent):
    return intent.get("attempt_id") or "legacy-" + digest_json({
        key: intent[key] for key in ("output", "inputs", "before_sha256")
    })


def mux_output_base(project, output, intent_path, staged, writing):
    current = mux_file_hash(output)
    if mux_file_hash(intent_path):
        prior = read_json(intent_path)
        if (prior.get("version") != 1 or prior.get("output") != str(output)
                or current not in {prior["before_sha256"], prior.get("verified_sha256")}):
            raise ChunkCacheError("P0 G4 assemble output identity conflict")
        if current is None and prior["before_sha256"] is not None:
            raise ChunkCacheError("P0 G4 assemble output disappeared")
        if current is not None:
            owned = (prior.get("closed_file_id") if current == prior.get("verified_sha256")
                     and not os.path.lexists(staged) else prior.get("before_file_id"))
            if owned is not None and mux_file_id(output) != owned:
                raise ChunkCacheError("P0 G4 assemble output ownership conflict")
        return prior
    if os.path.lexists(staged) or os.path.lexists(writing):
        raise ChunkCacheError("P0 G4 unowned mux staging file")
    if current is not None:
        receipt = project / "qa/p0-assembled-certification.json"
        old = read_json(receipt) if receipt.is_file() else {}
        command = old.get("command") or []
        measured = command[command.index("-i") + 1:command.index("-i") + 2] if "-i" in command else []
        key = old.get("key", {})
        if (old.get("status") not in {"PASS", "FAIL"} or measured != [str(output)]
                or key.get("output_sha256") != current or not key.get("binding", {}).get("chunk_outputs")
                or old.get("decode_status") != "PASS" or type(old.get("actual_decoded_frames")) is not int):
            raise ChunkCacheError("P0 G4 existing output has no matching measured identity")
        return {"version": 1, "output": str(output), "before_sha256": current, "legacy_adoption": True}
    return None


def preserve_mux_bytes(project, source, archive, expected):
    require_cache_targets(project, [archive])
    if mux_file_hash(archive) is None:
        with NamedTemporaryFile(dir=archive.parent, prefix=".assemble-archive-", suffix=".mp4", delete=False) as handle:
            staging = Path(handle.name)
            with source.open("rb") as original:
                shutil.copyfileobj(original, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if mux_file_hash(staging) != expected:
            raise ChunkCacheError("P0 G4 previous output changed before archive")
        staging.rename(archive)
    if mux_file_hash(archive) != expected:
        raise ChunkCacheError("P0 G4 prior mux archive hash conflict")


def archive_rejected_mux(project, output, prior, staged, writing):
    expected = prior["closed_sha256"]
    attempt = mux_attempt_id(prior)
    if not re.fullmatch(r"(?:[a-f0-9]{32}|legacy-[a-f0-9]{64})", attempt):
        raise ChunkCacheError("P0 G4 invalid rejected mux attempt identity")
    suffix = (expected + "-" + digest_json(prior["inputs"])[:16] if attempt.startswith("legacy-") else attempt)
    archive = output.with_name(f".{output.name}.assemble-{suffix}.rejected.mp4")
    receipt = archive.with_suffix(".json")
    require_cache_targets(project, [archive, receipt, staged])
    staged_sha = mux_file_hash(staged)
    if (staged_sha not in {None, expected} or os.path.lexists(writing)
            or staged_sha and prior.get("closed_file_id", mux_file_id(staged)) != mux_file_id(staged)):
        raise ChunkCacheError("P0 G4 rejected mux staging altered")
    preserve_mux_bytes(project, staged, archive, expected)
    if mux_file_hash(receipt) is None:
        write_json(receipt, prior)
    if read_json(receipt) != prior:
        raise ChunkCacheError("P0 G4 rejected mux archive receipt conflict")
    if mux_file_hash(staged) == expected and ("closed_file_id" not in prior or mux_file_id(staged) == prior["closed_file_id"]):
        staged.unlink()
    elif os.path.lexists(staged):
        raise ChunkCacheError("P0 G4 staged mux changed before archival completion")
    return {"attempt_id": attempt, "receipt": str(receipt), "sha256": mux_file_hash(receipt)}


class MuxPacketRejected(ChunkCacheError):
    """Deterministic packet-contract mismatch in a closed mux."""


def reject_mux(intent_path, report_path, intent, failure):
    # Rejection is authoritative before the public diagnostic is refreshed.
    if not intent.get("rejected"):
        write_json(intent_path, {**intent, "rejected": failure})
    if not report_path.is_file() or read_json(report_path) != failure:
        write_json(report_path, failure)


def mux_rejection_path(report_path, intent, failure):
    if failure.get("phase") == "video_clock" or failure.get("stale_closure"):
        return report_path.with_name(f"p0-clock-{digest_json(mux_attempt_id(intent))[:24]}.json")
    return report_path


def retry_sync_observation(intent, staged_sha):
    """Only reopen a transient measurement on the original closed staging file."""
    failure = intent.get("rejected", {})
    observation = failure.get("content_sync", {})
    if (failure.get("phase") != "content_sync" or observation.get("status") != "UNKNOWN"
            or not staged_sha or intent.get("verified_sha256") or staged_sha != intent.get("closed_sha256")
            or staged_sha != failure.get("closed_sha256") or staged_sha != observation.get("candidate_sha256")
            or observation.get("binding") != intent["inputs"].get("content_sync")
            or failure.get("attempt_id") != mux_attempt_id(intent)):
        return None
    kind = observation.get("transient_error")
    request = os.environ.get("VIDEO_SYNC_RETRY_ID", "").strip()
    history = intent.get("sync_retries", [])
    if kind == "timeout":
        from t19_content_sync import measurement_timeout
        budget = measurement_timeout(observation["binding"], decode_timeout_policy()["seconds"])
        if not budget > observation["timeout_seconds"]:
            return None
        request = f"timeout:{budget}"
    elif kind != "io" or not request or len(request) > 128:
        return None
    if any(row["request"] == request for row in history):
        return None
    next_intent = dict(intent)
    next_intent["sync_retries"] = [*history, {"request": request, "at": now(),
                                             "rejected": next_intent.pop("rejected")}]
    return next_intent


def mux_stream(path, selector):
    fields = ("stream=codec_name,time_base,start_pts,duration_ts,extradata_hash,sample_rate,channels,channel_layout:"
              "packet=pts,dts,duration,data_hash,flags:packet_side_data=side_data_type,skip_samples,discard_padding,skip_reason,discard_reason")
    result = run(["ffprobe", "-v", "error", "-select_streams", selector, "-show_streams", "-show_packets",
                  "-show_data_hash", "sha256", "-show_entries", fields, "-of", "json", str(path)], capture=True)
    try:
        value = json.loads(result.stdout)
        stream, = value["streams"]
        base = Fraction(stream.pop("time_base"))
        packets = value["packets"]
        if not packets or not stream.get("extradata_hash") or base <= 0:
            raise ValueError("missing stream, codec configuration or packets")
        coordinates = [tuple(p[key] * base for key in ("pts", "dts", "duration")) for p in packets]
        start = stream.pop("start_pts") * base
        duration = stream.pop("duration_ts") * base
        if duration <= 0 or any(d <= 0 for _, _, d in coordinates):
            raise ValueError("nonpositive declared duration")
        fingerprints = [[str(pts), str(dts), str(length), p["data_hash"], p["flags"], p.get("side_data_list", [])]
                        for p, (pts, dts, length) in zip(packets, coordinates)]
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise MuxPacketRejected(f"P0 G4 incomplete {selector} packet/time evidence for {path}: {exc}") from exc
    return {**stream, "time_base": str(base), "start": str(start), "duration": str(duration),
            "presentation_end": str(max(pts + length for pts, _, length in coordinates)),
            "packet_count": len(packets), "last_decode_packets": fingerprints[-4:],
            "packet_identity": digest_json(fingerprints)}, coordinates


def verify_mux_streams(input_video, input_audio, target, frame_period, expected_frames):
    result = {}
    for stream, expected, selector in (("video", input_video, "v:0"), ("audio", input_audio, "a:0")):
        received, _ = mux_stream(target, selector)
        compare = set(expected) | set(received)
        compare.discard("time_base")  # Equivalent rational clocks are allowed.
        if stream == "video" and received["duration"] != expected["duration"]:
            tick = Fraction(expected["time_base"])
            ticks_per_frame = frame_period / tick
            nominal = math.floor(expected_frames * ticks_per_frame + Fraction(1, 2)) * tick
            presentation_end = Fraction(expected["presentation_end"])
            declared = {Fraction(expected["duration"]), Fraction(received["duration"])}
            # In a nonintegral cadence MP4 can report the final sample end instead
            # of the rounded program end. Both must be independently derivable.
            if (ticks_per_frame.denominator != 1 and abs(nominal - presentation_end) <= tick
                    and declared == {nominal, presentation_end}):
                compare.remove("duration")
        if any(received.get(key) != expected.get(key) for key in compare):
            raise MuxPacketRejected(f"P0 G4 {stream} packet payload, timing or padding changed during mux")
        result[stream] = {**received, "input_declared_duration": expected["duration"]}
    return result


def verify_sampled_candidate(project, manifest, output):
    chunk, = manifest["chunks"]
    receipt = checked_sampled_chunk(project, manifest, chunk)
    encoded = resolve_path(project, chunk["output"])
    streams = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "v",
                              "-show_entries", "stream=index", "-of", "json", str(output)],
                             capture=True).stdout).get("streams", [])
    if len(streams) != 1:
        raise ChunkCacheError("T04 G4 candidate must contain exactly one video stream")
    source_packets, _ = mux_stream(encoded, "v:0")
    output_packets, _ = mux_stream(output, "v:0")
    if any(source_packets[key] != output_packets[key]
           for key in ("packet_identity", "packet_count", "extradata_hash", "presentation_end")):
        raise ChunkCacheError("T04 G4 candidate video packets or presentation clock differ from sampled Chunk")
    return {"source_frame_receipt_sha256": digest_json(receipt), "output_sha256": digest_file(output),
            "output_video_time_base": output_packets["time_base"],
            "packet_identity": output_packets["packet_identity"]}


@heavy_operation
@_tool_read_scope()
def assemble_mux(project, output, video, audio, manifest, *, master_audio=False):
    from t05_audio_contract import mux_input_snapshot, publication_inputs, require_current, verify_mux_audio
    from t19_content_sync import (
        ContentSyncError, binding as sync_binding, case_label, measure as measure_sync, stable_observations,
    )

    output = output.absolute()
    intent_path, staged, writing = mux_paths(output)
    report_path = project / "qa/p0-assemble.json"
    require_cache_targets(project, [output, intent_path, staged, writing, report_path])
    ensure_not_frozen(project, "Assemble mux")
    if sampling_contract(manifest):
        chunk, = manifest["chunks"]
        if video.resolve() != resolve_path(project, chunk["output"]).resolve():
            raise ChunkCacheError("T04 G4 unsupported concat or re-encoded sampled video")
        checked_sampled_chunk(project, manifest, chunk)
    if len({p.resolve() for p in (output, intent_path, staged, writing, report_path, video, audio)}) != 7:
        raise ChunkCacheError("P0 G4 mux input and output paths must be distinct")
    publication = publication_inputs(project)
    plan = load_plan(project)
    try:
        sync_identity = sync_binding(project, plan, sys.modules[__name__])
    except ContentSyncError as exc:
        raise ChunkCacheError(str(exc)) from exc
    if master_audio:
        from t05_audio_contract import candidate_audio
        audio_path, audio_record = candidate_audio(project, plan, project / "REVIEW_MASTER.mp4")
    else:
        audio_path, audio_record = require_current(project, plan)
    if audio_path.resolve() != audio.resolve():
        raise ChunkCacheError("T05 G4 mux audio differs from the current certified Plan input")
    audio_snapshot = mux_input_snapshot(project, audio_path, audio_record)

    def require_unchanged_audio():
        if (publication_inputs(project) != publication
                or mux_input_snapshot(project, audio_path, audio_record) != audio_snapshot):
            raise ChunkCacheError("T05 G4 audio Plan, artifact selection or receipt changed")
        try:
            if sync_binding(project, load_plan(project), sys.modules[__name__]) != sync_identity:
                raise ContentSyncError("T19 G4 content sync inputs changed before publication")
        except ContentSyncError as exc:
            raise ChunkCacheError(str(exc)) from exc

    require_unchanged_audio()
    prior = mux_output_base(project, output, intent_path, staged, writing)
    input_hashes = {"video": digest_file(video), "audio": digest_file(audio)}
    inputs = {"sha256": input_hashes, "frames": manifest["expected_frames"], "video_clock_code_sha256": video_clock_code(),
              "audio_receipt_sha256": digest_json(audio_record),
              "timing_contract": manifest["timing_contract"], "tools": renderer_identity(),
              "qa": {"render_settings": manifest.get("render_settings"),
                     "chunks": [{key: row[key] for key in ("output_hash", "duration", "timeline_end")}
                                for row in manifest.get("chunks", [])]}}
    if sync_identity is not None:
        inputs["content_sync"] = sync_identity
    if prior and prior.get("inputs", {}).get("content_sync") and sync_identity is None:
        raise ChunkCacheError("T19 content sync declaration removed from an existing assembly intent")
    current = mux_file_hash(output)
    if prior and prior.get("inputs") == inputs:
        intent = prior
    else:
        adopted = prior and prior.get("legacy_adoption") and "inputs" not in prior
        supersedes = None
        # Classify a crash between closed staging and durable rejection using
        # the original attempt's recorded packet contract and the same tools.
        if (prior and not prior.get("rejected") and not prior.get("verified_sha256")
                and current == prior["before_sha256"] and prior.get("packet_contract")
                and prior["inputs"]["tools"] == inputs["tools"]):
            expected = prior.get("closed_sha256")
            if expected and mux_file_hash(staged) == expected and not os.path.lexists(writing):
                if prior.get("closed_file_id") != mux_file_id(staged):
                    raise ChunkCacheError("P0 G4 closed mux ownership conflict")
                packet = prior["packet_contract"]
                try:
                    prior_rate = rational_fps(prior["inputs"]["timing_contract"]["fps"])
                    prior_clock = measure_video_clock(staged)
                    if prior_clock["frame"]["count"] == prior["inputs"]["frames"]:
                        verify_program(prior_clock, prior["inputs"]["frames"], prior_rate)
                    verify_mux_streams(packet["video"], packet["audio"], staged,
                                       1 / prior_rate, prior["inputs"]["frames"])
                except (MuxPacketRejected, VideoClockError) as exc:
                    failure = {"phase": "video_clock" if isinstance(exc, VideoClockError) else "packet_validation",
                               "stale_closure": True, "error": str(exc),
                               "attempt_id": mux_attempt_id(prior), "diagnostic_output": str(staged),
                               "closed_sha256": expected}
                    if isinstance(exc, VideoClockError):
                        failure["video_clock"] = exc.evidence
                    reject_mux(intent_path, mux_rejection_path(report_path, prior, failure), prior, failure)
                    prior = {**prior, "rejected": failure}
        rejected = prior and prior.get("rejected") and current == prior["before_sha256"] and not prior.get("verified_sha256")
        if rejected:
            failure = prior["rejected"]
            reject_mux(intent_path, mux_rejection_path(report_path, prior, failure), prior, failure)
            supersedes = archive_rejected_mux(project, output, prior, staged, writing)
        elif prior and not adopted and (not prior.get("verified_sha256") or current != prior["verified_sha256"]
                                        or os.path.lexists(staged) or os.path.lexists(writing)):
            raise ChunkCacheError("P0 G4 unfinished mux has different inputs; preserve its evidence")
        intent = {"version": 1, "output": str(output), "inputs": inputs, "before_sha256": current,
                  "attempt_id": uuid.uuid4().hex, "before_file_id": mux_file_id(output) if current else None}
        if supersedes:
            intent["supersedes"] = supersedes
        if adopted or rejected and prior.get("legacy_adoption"):
            intent["legacy_adoption"] = True
        output.parent.mkdir(parents=True, exist_ok=True)
        write_json(intent_path, intent)
    staged_sha = mux_file_hash(staged)
    closed_sha = intent.get("closed_sha256")
    verified = intent.get("verified_sha256")
    if staged_sha is not None and (staged_sha != closed_sha or os.path.lexists(writing)):
        raise ChunkCacheError("P0 G4 staged mux hash or staging-path conflict")
    if staged_sha is not None and "closed_file_id" in intent and mux_file_id(staged) != intent["closed_file_id"]:
        raise ChunkCacheError("P0 G4 staged mux ownership conflict")
    if verified and verified not in (staged_sha, current):
        raise ChunkCacheError("P0 G4 verified mux bytes missing or changed")
    if verified and staged_sha is not None and staged_sha != verified:
        raise ChunkCacheError("P0 G4 staged mux identity conflict")
    if intent.get("rejected"):
        saved_rejection = intent["rejected"]
        reject_mux(intent_path, mux_rejection_path(report_path, intent, saved_rejection), intent, saved_rejection)
        resumed = retry_sync_observation(intent, staged_sha)
        if resumed is None:
            raise ChunkCacheError(saved_rejection.get("error", "P0 G4 assemble QA previously rejected"))
        require_unchanged_audio()
        if read_json(intent_path) != intent or mux_file_id(staged) != intent.get("closed_file_id"):
            raise ChunkCacheError("G4 observation retry ownership conflict")
        write_json(intent_path, resumed)
        intent = resumed
    if verified and current == verified and staged_sha is None and "publication_report" in intent:
        if mux_file_id(output) != intent["closed_file_id"] or os.path.lexists(writing):
            raise ChunkCacheError("P0 G4 published mux ownership conflict")
        result = intent["publication_report"]
        if not verified_video_clock(result.get("video_clock"), verified, expected=manifest["expected_frames"],
                                    fps=manifest["timing_contract"]["fps"]):
            raise ChunkCacheError("T06 UNKNOWN: published candidate clock receipt is incomplete or unbound")
        if result.get("effective_audio") != verify_mux_audio(output, audio_record):
            raise ChunkCacheError("T05 G4 published audio receipt differs from the actual candidate")
        if sync_identity is not None:
            measured = measure_sync(project, plan, output, result["effective_audio"], sync_identity,
                                    manifest["expected_frames"], sys.modules[__name__])
            if measured["status"] != "PASS" or stable_observations(measured) != stable_observations(result.get("content_sync")):
                raise ChunkCacheError(f"{case_label(sync_identity)} G4 published candidate anchor evidence is inconsistent")
        # The shared QA slot may have been lost or replaced by another output.
        # Re-use only the original positive binding, otherwise recertify the bytes.
        if (result.get("mux_integrity", {}).get("output_sha256") != verified
                or result["mux_integrity"].get("inputs") != input_hashes
                or result.get("format_match") is not True
                or any(result.get(k) != "PASS" for k in
                       ("decode", "duration_status", "audio_sync", "boundary_decode", "frame_contract"))):
            raise ChunkCacheError("G4 published report is incomplete or inconsistent")
        restored = certify_assembled(output, {**manifest, "assemble_mux": result["mux_integrity"],
                                              "effective_audio": result["effective_audio"],
                                              "content_sync": result.get("content_sync") or {}},
                                      video_clock=result["video_clock"])
        require_unchanged_audio()
        if (restored["key"]["output_sha256"] != verified or mux_file_hash(output) != verified
                or mux_file_id(output) != intent["closed_file_id"] or read_json(intent_path) != intent):
            raise ChunkCacheError("G4 published candidate changed during recovery")
        if not report_path.is_file() or read_json(report_path) != {**result, "output": str(output)}:
            write_json(report_path, {**result, "output": str(output)})
        return result
    video_input, clock = mux_stream(video, "v:0")
    audio_input, _ = mux_stream(audio, "a:0")
    step = 1 / rational_fps(manifest["timing_contract"]["fps"])
    expected_frames = manifest["expected_frames"]
    vbase = Fraction(video_input["time_base"])
    # Concat is independently decoded for the exact frame count. Preserve its
    # actual clock; separate chunks may quantize the same rational cadence at joins.
    if (len(clock) != expected_frames or Fraction(video_input["start"]) != 0
            or len({pts for pts, _, _ in clock}) != expected_frames
            or any(a[1] >= b[1] for a, b in zip(clock, clock[1:]))):
        raise ChunkCacheError("P0 G4 concatenated video has inconsistent packet count or timestamps")
    packet_contract = {"video": video_input, "audio": audio_input}
    if intent.get("attempt_id") and not verified and intent.get("packet_contract") != packet_contract:
        if "packet_contract" in intent:
            raise ChunkCacheError("P0 G4 recorded packet contract changed")
        intent["packet_contract"] = packet_contract
        write_json(intent_path, intent)
    if verified and current == verified and staged_sha is None:
        target = output
    else:
        target = staged
        if staged_sha is None and closed_sha:
            if (mux_file_hash(writing) != closed_sha
                    or "closed_file_id" in intent and mux_file_id(writing) != intent["closed_file_id"]):
                raise ChunkCacheError("P0 G4 closed mux hash conflict")
            writing.rename(staged)
        elif staged_sha is None:
            if mux_file_hash(writing) is not None:
                raise ChunkCacheError("P0 G4 unverified mux writing file; preserve its evidence")
            movie_scale = math.lcm(vbase.denominator, Fraction(audio_input["time_base"]).denominator)
            if movie_scale >= 2**31:
                raise ChunkCacheError("P0 G4 MP4 cannot preserve the exact input clocks")
            mux = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n", "-copyts",
                 "-i", str(video), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                 "-avoid_negative_ts", "disabled", "-video_track_timescale", str(vbase.denominator),
                 "-movie_timescale", str(movie_scale), "-movflags", "+faststart", str(writing)], cwd=project)
            if mux_file_hash(staged) is not None:
                raise ChunkCacheError("P0 G4 mux stage appeared during execution")
            closed_sha = mux_file_hash(writing)
            if closed_sha is None:
                raise ChunkCacheError("P0 G4 mux reported success without an output")
            intent.update(closed_sha256=closed_sha, closed_file_id=mux_file_id(writing),
                          mux_report={"argv": mux.args, "exit_code": mux.returncode,
                                      "stdout": mux.stdout, "stderr": mux.stderr})
            write_json(intent_path, intent)
            writing.rename(staged)
    media_hash = mux_file_hash(target)
    if media_hash is None or media_hash != closed_sha:
        raise ChunkCacheError("P0 G4 mux output does not match the closed file")
    try:
        observed_clock = measure_video_clock(target)
        if observed_clock["frame"]["count"] == expected_frames:
            verify_program(observed_clock, expected_frames, 1 / step)
        streams = verify_mux_streams(video_input, audio_input, target, step, expected_frames)
    except VideoClockError as exc:
        if (target == staged and not verified and mux_file_hash(staged) == closed_sha
                and mux_file_id(staged) == intent.get("closed_file_id")):
            failure = {"phase": "video_clock", "error": str(exc), "attempt_id": mux_attempt_id(intent),
                       "diagnostic_output": str(staged), "closed_sha256": closed_sha, "video_clock": exc.evidence}
            reject_mux(intent_path, mux_rejection_path(report_path, intent, failure), intent, failure)
        raise ChunkCacheError(f"G4 {exc}") from exc
    except MuxPacketRejected as exc:
        if (target == staged and not verified and mux_file_hash(staged) == closed_sha
                and (not intent.get("closed_file_id") or mux_file_id(staged) == intent["closed_file_id"])
                and input_hashes == {"video": digest_file(video), "audio": digest_file(audio)}):
            reject_mux(intent_path, report_path, intent,
                       {"phase": "packet_validation", "error": str(exc), "attempt_id": mux_attempt_id(intent),
                        "diagnostic_output": str(staged), "closed_sha256": closed_sha})
        raise
    evidence = {"contract": "preserve-packets-and-clock-1", "inputs": input_hashes,
                "streams": streams, "output_sha256": media_hash}
    effective_audio = verify_mux_audio(target, audio_record)
    content_sync = measure_sync(project, plan, target, effective_audio, sync_identity,
                                expected_frames, sys.modules[__name__])
    if sync_identity and content_sync["status"] != "PASS":
        failure = {"phase": "content_sync", "error": f"{case_label(sync_identity)} G4 content sync {content_sync['status']}",
                   "attempt_id": mux_attempt_id(intent), "diagnostic_output": str(target),
                   "closed_sha256": closed_sha, "content_sync": content_sync}
        require_unchanged_audio()
        if (target == staged and not verified and mux_file_hash(staged) == closed_sha
                and mux_file_id(staged) == intent.get("closed_file_id")):
            reject_mux(intent_path, mux_rejection_path(report_path, intent, failure), intent, failure)
        raise ChunkCacheError(f"{failure['error']}; evidence=qa/p0-assemble.json")
    result = qa_assembled(target, {**manifest, "assemble_mux": evidence, "effective_audio": effective_audio,
                                   "content_sync": content_sync},
                          video_clock=observed_clock)
    result["mux_integrity"] = evidence
    result["effective_audio"] = effective_audio
    result["content_sync"] = content_sync
    if (input_hashes != {"video": digest_file(video), "audio": digest_file(audio)}
            or media_hash != mux_file_hash(target)
            or intent.get("closed_file_id") and mux_file_id(target) != intent["closed_file_id"]):
        raise ChunkCacheError("P0 G4 mux input or output ownership changed during QA")
    require_unchanged_audio()
    required = {key: result.get(key) for key in ("decode", "duration_status", "audio_sync", "boundary_decode", "frame_contract")}
    required["format_match"] = "PASS" if result.get("format_match") is True else "FAIL"
    if any(value != "PASS" for value in required.values()):
        failure = {**result, "diagnostic_output": str(target), "phase": "assemble_qa"}
        if target == staged and not verified:
            reject_mux(intent_path, report_path, intent, failure)
        else:
            write_json(report_path, failure)
        raise ChunkCacheError(f"P0 G4 assemble QA blocked: {required}; evidence=qa/p0-assemble.json")
    if target == staged:
        stage_owner = intent.get("closed_file_id") or mux_file_id(staged)
        if stage_owner != mux_file_id(staged):
            raise ChunkCacheError("P0 G4 staged mux ownership changed during QA")
        if mux_file_hash(output) != intent["before_sha256"] or (
                intent.get("before_file_id") and mux_file_id(output) != intent["before_file_id"]):
            raise ChunkCacheError("P0 G4 output changed before publication")
        if intent.get("legacy_adoption"):
            archive = output.with_name(f".{output.name}.assemble-{intent['before_sha256']}.legacy.mp4")
            preserve_mux_bytes(project, output, archive, intent["before_sha256"])
            intent["legacy_archive"] = str(archive)
        write_json(intent_path, {**intent, "verified_sha256": media_hash, "closed_file_id": stage_owner,
                                 "publication_report": result})
        require_unchanged_audio()
        if mux_file_hash(staged) != media_hash or mux_file_id(staged) != stage_owner:
            raise ChunkCacheError("P0 G4 verified staging changed before publication")
        if mux_file_hash(output) != intent["before_sha256"] or (
                intent.get("before_file_id") and mux_file_id(output) != intent["before_file_id"]):
            raise ChunkCacheError("P0 G4 output changed before publication")
        _verify_active_tools()
        if intent["before_sha256"] is None and os.name == "nt":
            staged.rename(output)  # Windows rename refuses an existing destination.
        else:
            staged.replace(output)
    write_json(report_path, {**result, "output": str(output)})
    return result


def assemble(project: Path, output: Path) -> dict[str, Any]:
    validate_assemble_targets(project,output)
    ensure_not_frozen(project, "Chunk Assemble")
    return _assemble(project,output.absolute())


@heavy_operation
@_tool_read_scope()
def _assemble(project: Path, output: Path) -> dict[str, Any]:
    from t05_audio_contract import publication_inputs
    import video_workflow as _vw

    started = time.perf_counter()
    _vw.require_no_pending_patch_recovery(project)
    publication = publication_inputs(project)
    state = load_state(project)
    if state.get("status") not in VISUAL_STATES:
        raise ChunkCacheError(f"Final Candidate assemble 需要 VISUAL_LOCKED；当前 {state.get('status')}")
    if state.get("dirty_scopes"):
        raise ChunkCacheError("Delta QA 尚未关闭，不能 Assemble: " + ", ".join(state["dirty_scopes"]))
    mux_output_base(project, output, *mux_paths(output))
    manifest = refresh_manifest(project)
    if not manifest.get("safety", {}).get("safe", False):
        raise ChunkCacheError("Chunk Cache 不安全，回退现有完整 Render: " + "; ".join(manifest["safety"]["reasons"]))
    dirty = [row["chunk_id"] for row in manifest["chunks"] if row["status"] != "CLEAN"]
    if dirty:
        raise ChunkCacheError("存在未渲染 DIRTY Chunk: " + ", ".join(dirty))
    validate_chunk_set(project, manifest)
    plan = load_plan(project)
    audio, audio_mode = render_global_audio(project, plan, project / "cache/chunks/global-audio.m4a")
    paths = [resolve_path(project, row["output"]) for row in manifest["chunks"]]
    chunks_root = project / "cache/chunks"
    fallback_clock_alignment = []
    if sampling_contract(manifest):
        video_only, = paths
        mode, reasons = "certified_sampled_chunk", []
    else:
        video_only = chunks_root / "assembled-video.mp4"
        infos = [probe(path) for path in paths]
        compatible, reasons = compatible_for_copy(infos)
        if compatible:
            concat_file = chunks_root / "concat.txt"
            concat_file.write_text("\n".join(f"file '{path.as_posix().replace("'", "'\\''")}'" for path in paths) + "\n", encoding="utf-8")
            run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", "copy", "-movflags", "+faststart", str(video_only)])
            mode = "stream_copy"
        else:
            ovs_inputs, fallback_clock_alignment = align_ovs_input_clocks(
                project, paths, infos, manifest["render_settings"]["video_track_timescale"])
            run(ovs_command("edit", "concat", "--inputs", ",".join(map(str, ovs_inputs)), "--out", str(video_only)), cwd=project)
            mode = "fallback_reencode"
    certify_output(project, video_only, manifest["expected_frames"],
                   {"timing_contract": manifest["timing_contract"], "concat_mode": mode,
                    "fallback_clock_alignment": fallback_clock_alignment,
                    "chunk_outputs": [c["output_hash"] for c in manifest["chunks"]]},
                   chunks_root / "p0-concat-certification.json")
    result = assemble_mux(project, output, video_only, audio, manifest)
    if publication_inputs(project) != publication:
        raise ChunkCacheError("T05 G4 Plan or STATE changed before candidate registration")
    assemble_seconds = round(time.perf_counter() - started, 3)
    result.update({"output": str(output), "concat_mode": mode, "fallback_reasons": reasons, "audio_mode": audio_mode, "assemble_time": assemble_seconds})
    if fallback_clock_alignment:
        result["fallback_clock_alignment"] = fallback_clock_alignment
    manifest["last_assemble"] = {"at": now(), **result}
    for chunk in manifest["chunks"]:
        chunk["audio_dirty"] = False
        chunk["audio_dirty_reasons"] = []
    _verify_active_tools()
    write_json(project / MANIFEST_REL, manifest)
    state = load_state(project)
    state.setdefault("artifacts", {})["final_candidate"] = str(output.relative_to(project)) if output.is_relative_to(project) else str(output)
    state["last_assemble_seconds"] = assemble_seconds
    save_state(project, state)
    return result


def certify_assembled(output: Path, manifest: dict[str, Any], *, video_clock=None) -> dict[str, Any]:
    project = Path(manifest["project"])
    binding = {"timing_contract": manifest["timing_contract"],
               "chunk_outputs": [c["output_hash"] for c in manifest["chunks"]],
               "mux_integrity": manifest.get("assemble_mux"), "effective_audio": manifest.get("effective_audio")}
    if manifest.get("content_sync", {}).get("binding"):
        binding["content_sync"] = manifest["content_sync"]
    if sampling_contract(manifest):
        binding["source_sampling_evidence"] = verify_sampled_candidate(project, manifest, output)
    return certify_output(project, output, manifest["expected_frames"], binding,
                          project / "qa/p0-assembled-certification.json", video_clock=video_clock)


def qa_assembled(output: Path, manifest: dict[str, Any], *, video_clock=None) -> dict[str, Any]:
    info = probe(output)
    candidate_frames = certify_assembled(output, manifest, video_clock=video_clock)
    expected = sum(row["duration"] for row in manifest["chunks"])
    decode = candidate_frames["decode_status"] == "PASS"
    duration_error = abs(info["duration"] - expected)
    av_duration_error = abs(info["video_duration"] - info["audio_duration"]) if info["has_audio"] else expected
    boundaries = [round(_sec(row["timeline_end"]), 6) for row in manifest["chunks"][:-1]]
    boundary_checks = []
    for boundary in boundaries:
        start = max(0.0, boundary - 0.08)
        proc = profiled_run(
            [
                "ffmpeg", "-v", "error", "-ss", f"{start:.6f}", "-i", str(output),
                "-t", "0.16", "-map", "0:v:0", "-f", "null", "NUL",
            ],
            capture_output=True,
        )
        boundary_checks.append({"at": boundary, "decode": "PASS" if proc.returncode == 0 else "FAIL"})
    settings = manifest["render_settings"]
    return {
        "decode": "PASS" if decode else "FAIL",
        "duration": round(info["duration"], 3),
        "expected_duration": round(expected, 3),
        "duration_error": round(duration_error, 3),
        "duration_status": "PASS" if duration_error <= 0.15 else "FAIL",
        "frame_contract": candidate_frames["status"],
        "video_clock": candidate_frames["video_clock"],
        "actual_decoded_frames": candidate_frames["actual_decoded_frames"],
        "fps": round(info["fps"], 6),
        "resolution": f"{info['width']}x{info['height']}",
        "audio_present": info["has_audio"],
        "audio_sync": ("PASS" if manifest.get("effective_audio") and info["has_audio"]
                       and av_duration_error <= 0.15 else "FAIL"),
        "av_duration_error": round(av_duration_error, 3),
        "format_match": info["width"] == settings["width"] and info["height"] == settings["height"] and abs(info["fps"] - settings["fps"]) <= 0.001,
        "concat_boundaries": boundaries,
        "boundary_decode": "PASS" if all(row["decode"] == "PASS" for row in boundary_checks) else "FAIL",
        "boundary_checks": boundary_checks,
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="MASTER_EDIT_PLAN Chunk Render Cache")
    sub = root.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--project", required=True)
    p.add_argument("--target-duration", type=float, default=20.0)
    p.add_argument("--max-duration", type=float, default=30.0)
    p.add_argument("--width", type=int)
    p.add_argument("--height", type=int)
    p.add_argument("--fps", type=float)
    p = sub.add_parser("render")
    p.add_argument("--project", required=True)
    p.add_argument("--no-cache", action="store_true")
    p = sub.add_parser("assemble")
    p.add_argument("--project", required=True)
    p.add_argument("--output", required=True)
    p = sub.add_parser("status")
    p.add_argument("--project", required=True)
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        project = project_dir(args.project)
        if args.command == "plan":
            overrides = {key: value for key in ("width", "height", "fps") if (value := getattr(args, key)) is not None}
            manifest = create_manifest(project, args.target_duration, args.max_duration, overrides)
            result = {"manifest": str(project / MANIFEST_REL), "total_chunks": len(manifest["chunks"]), "total_duration": timeline_duration(load_plan(project))}
        elif args.command == "render":
            result = render_all(project, use_cache=not args.no_cache)
        elif args.command == "assemble":
            result = assemble(project, Path(args.output).resolve())
        else:
            result = read_json(project / MANIFEST_REL)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ChunkCacheError, ValueError, KeyError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
