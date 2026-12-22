"""Exact source-window sampling and same-render FFmpeg provenance verification."""
from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from fractions import Fraction
import hashlib
import os
import re
import stat
import threading
from types import FunctionType, MethodType
import json
import math
from pathlib import Path
import subprocess


class SamplingError(RuntimeError):
    """The source timing or its rendered frame mapping cannot be certified."""


def _decoded_timing(path, runner):
    command = [
        "ffprobe", "-v", "error", "-select_streams", "v",
        "-show_streams", "-show_frames", "-show_entries",
        "stream=index,time_base,start_pts:stream_disposition=attached_pic:"
        "frame=stream_index,pts,best_effort_timestamp,duration",
        "-of", "json", str(path),
    ]
    try:
        result = runner(command, capture=True)
        if result.returncode or result.stderr.strip():
            raise SamplingError(f"FFprobe reported a video decode error for {path}: {result.stderr.strip()}")
        data = json.loads(result.stdout)
        stream, = data["streams"]
        index, start_pts = stream["index"], stream["start_pts"]
        time_base = Fraction(stream["time_base"])
        if (type(index) is not int or index < 0 or type(start_pts) is not int or time_base <= 0
                or stream.get("disposition", {}).get("attached_pic")):
            raise ValueError("attached picture or invalid stream index, start PTS or time base")
        frames = data["frames"]
        pts = []
        for frame in frames:
            stamp = frame["pts"]
            if (type(stamp) is not int or frame["stream_index"] != index
                    or stamp != frame["best_effort_timestamp"] or (pts and stamp <= pts[-1])):
                raise ValueError("missing, ambiguous or non-increasing presentation timestamps")
            pts.append(stamp)
        if not pts or pts[0] != start_pts:
            raise ValueError("first decoded PTS does not match the stream start")
        duration = frames[-1].get("duration")
        end_pts = pts[-1] + duration if type(duration) is int and duration > 0 else None
    except SamplingError:
        raise
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OSError,
            RuntimeError, subprocess.SubprocessError) as exc:
        raise SamplingError(f"T04 requires one video stream with exact decoded PTS for {path}: {exc}") from exc
    return {"stream_index": index, "time_base": str(time_base), "start_pts": start_pts,
            "end_pts": end_pts, "pts": pts}


# A ContextVar alone propagates its mutable value into copied contexts, so
# ownership additionally requires a live token created in the entering context.
_current_scope = ContextVar("t04_source_observation", default=None)
_context_guard = ContextVar("t04_source_observation_owner", default=None)


def _active_scope():
    scope = _current_scope.get()
    if (scope is None or scope.closed or scope.pid != os.getpid()
            or scope.thread is not threading.current_thread()):
        return None
    try:
        _context_guard.reset(scope.guard)
    except ValueError:  # copy_context(), including a child asyncio task
        return None
    scope.guard = _context_guard.set(None)
    return scope


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _fingerprint(path):
    """No metadata-only shortcut. Check both the file handle and its name."""
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode) or path.resolve(strict=True) != path:
            raise SamplingError(f"T04 requires a canonical regular file: {path}")
        stamp = _stamp(before)
        with path.open("rb") as handle:
            # Windows stat and fstat can disagree on the meaning of st_ctime.
            # Compare stable file IDs across APIs, full stamps within each API.
            opened = os.fstat(handle.fileno())
            if not os.path.samestat(before, opened) or before.st_size != opened.st_size:
                raise SamplingError(f"T04 file changed before hashing: {path}")
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if (_stamp(os.fstat(handle.fileno())) != _stamp(opened) or path.resolve(strict=True) != path
                    or _stamp(path.stat()) != stamp):
                raise SamplingError(f"T04 file changed while hashing: {path}")
        return path, (stamp, _stamp(opened)), digest
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, SamplingError):
            raise
        raise SamplingError(f"T04 file identity unavailable: {path}") from exc


def _callable_identity(fn):
    # Python repeatedly creates fresh bound method objects for the same
    # receiver. Keep strong references and compare by identity, never __eq__.
    if isinstance(fn, MethodType):
        return fn.__self__, fn.__func__, fn.__func__.__code__
    impl = fn if isinstance(fn, FunctionType) else type(fn).__call__
    return fn, impl, getattr(impl, "__code__", None)


def _engine_identity(runner):
    from workflow_orchestrator import profiled_run, resolve_executable

    binary = Path(resolve_executable(["ffprobe"])[0])
    if not binary.is_absolute():
        raise SamplingError("T04 could not identify the resolved ffprobe executable")
    binary = binary.resolve(strict=True)
    functions = (runner, profiled_run, resolve_executable, inspect_source, _source_timing, _decoded_timing)
    identities = tuple(_callable_identity(fn) for fn in functions)
    paths = {Path(__file__).resolve(strict=True)}
    for _, _, code in identities:
        if code is not None and not code.co_filename.startswith("<"):
            paths.add(Path(code.co_filename).resolve(strict=True))
    return identities, _fingerprint(binary), tuple(_fingerprint(path) for path in sorted(paths))


class _ObservationScope:
    def __init__(self, trusted, runner):
        self.pid, self.thread = os.getpid(), threading.current_thread()
        self.closed = self.invalid = False
        self.trusted = trusted
        self.observations = {}
        self.inputs = {path: _fingerprint(path) for path in trusted}
        for path, (_, _, digest) in self.inputs.items():
            if digest != trusted[path]:
                raise SamplingError(f"T04 trusted source SHA256 mismatch: {path}")
        try:
            self.engine = _engine_identity(runner)
        except (OSError, ValueError) as exc:
            raise SamplingError("T04 cannot bind observation engine") from exc

    def verify(self, runner, paths):
        if self.invalid or self.closed:
            raise SamplingError("T04 observation scope invalidated")
        try:
            for path in paths:
                if self.inputs[path] != _fingerprint(path):
                    raise SamplingError(f"T04 source identity changed: {path}")
            calls, executable, files = _engine_identity(runner)
            refs, expected, code_files = self.engine
            if (any(a is not b for x, y in zip(calls, refs) for a, b in zip(x, y))
                    or executable != expected or files != code_files):
                raise SamplingError("T04 observation runner, code or ffprobe changed")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.invalid = True
            self.observations.clear()
            if isinstance(exc, SamplingError):
                raise
            raise SamplingError("T04 observation identity unavailable") from exc

    def observe(self, source, runner, path):
        self.verify(runner, [path])
        if path not in self.observations:
            def execute(command, *, capture):
                result = runner(command, capture=capture)
                # Production profiled_run also records the actual executable.
                metrics = getattr(result, "metrics", None)
                if isinstance(metrics, dict) and "executable" in metrics:
                    if Path(metrics["executable"]).resolve() != self.engine[1][0]:
                        self.invalid = True
                        self.observations.clear()
                        raise SamplingError("T04 executed a different ffprobe")
                return result

            result = _source_timing(source, execute)
            self.verify(runner, [path])
            self.observations[path] = result
        return deepcopy(self.observations[path])


@contextmanager
def source_observation_scope(trusted_sources, *, runner):
    """Opt in for one task, with a mapping of canonical input paths to Plan SHA256.

    Nested use requires the same trust set and runner. Neither timing failures
    nor outputs are cached. The source allowlist is supplied by the task owner.
    """
    if not isinstance(trusted_sources, Mapping) or not trusted_sources or not callable(runner):
        raise SamplingError("T04 requires a nonempty trusted input mapping and runner")
    trusted = {}
    for source, expected in trusted_sources.items():
        path = Path(source)
        if (not path.is_absolute() or path in trusted or not isinstance(expected, str)
                or not re.fullmatch(r"[a-fA-F0-9]{64}", expected)):
            raise SamplingError("T04 requires unique absolute file paths and SHA256 digests")
        trusted[path] = expected.lower()
    parent = _active_scope()
    if parent is not None:
        if trusted != parent.trusted:
            raise SamplingError("T04 cannot change trusted sources inside an observation scope")
        parent.verify(runner, trusted)
        yield
        return
    scope = _ObservationScope(trusted, runner)
    token = _current_scope.set(scope)
    scope.guard = _context_guard.set(None)
    try:
        yield
        if not scope.invalid:
            scope.verify(runner, trusted)
    finally:
        scope.closed = True
        scope.observations.clear()
        _context_guard.reset(scope.guard)
        _current_scope.reset(token)


def inspect_source(source, *, runner):
    """Only explicitly admitted sources can reuse their decoded timing."""
    scope = _active_scope()
    if scope is not None:
        path = Path(source).absolute()
        if path in scope.trusted:
            return scope.observe(source, runner, path)
    return _source_timing(source, runner)


def _source_timing(source, runner):
    """Derive the observed input cadence from decoded presentation timestamps."""
    timing = _decoded_timing(source, runner)
    pts = timing["pts"]
    if len(pts) < 2:
        raise SamplingError("T04 source cadence requires at least two decoded frames")
    first_gap = pts[1] - pts[0]
    constant = all(right - left == first_gap for left, right in zip(pts, pts[1:]))
    timing["classification"] = "CFR" if constant else "VFR"
    timing["cfr_fps"] = str(1 / (first_gap * Fraction(timing["time_base"]))) if constant else None
    return timing


def _window(source_info, source_start, source_end):
    time_base = Fraction(source_info["time_base"])
    try:
        start, end = Fraction(str(source_start)), Fraction(str(source_end))
    except (ValueError, ZeroDivisionError) as exc:
        raise SamplingError("T04 source window requires exact rational bounds") from exc
    if not 0 <= start < end:
        raise SamplingError("T04 source window must be a nonempty half-open interval")
    origin = source_info["start_pts"]
    pts = source_info["pts"]
    end_pts = source_info["end_pts"]
    if end_pts is None:
        end_pts = pts[-1]
    if origin + end / time_base > end_pts:
        raise SamplingError("T04 source window extends beyond the observed presentation end")
    # Ceil both cuts: an integer source PTS belongs to [start,end) exactly
    # when it belongs to the integer tick interval [ceil(start),ceil(end)).
    first = origin + math.ceil(start / time_base)
    stop = origin + math.ceil(end / time_base)
    left = bisect_left(pts, first)
    right = bisect_left(pts, stop)
    if left == right:
        raise SamplingError("T04 source window contains no decoded frames")
    return time_base, first, stop, left, right


def video_filter_prefix(source_info, source_start, source_end):
    """Build the frame-window filter for a single -copyts input without seeking."""
    _, first, stop, _, _ = _window(source_info, source_start, source_end)
    return (f"[0:{source_info['stream_index']}]"
            f"trim=start_pts={first}:end_pts={stop},setpts=PTS-STARTPTS")


def encoder_observation_args(path):
    """Emit original decoder identity alongside each frame sent to the encoder."""
    return ["-stats_enc_pre:v:0", str(path),
            "-stats_enc_pre_fmt:v:0", "{n} {pts} {tb} {ni} {ptsi} {tbi}"]


def _encoder_observation(path, source_time_base, pts, left, right, fps, expected_frames):
    rows = []
    try:
        with Path(path).open(encoding="ascii") as evidence:
            for index, row in enumerate(evidence):
                if index >= expected_frames:
                    raise SamplingError("T04 encoder observation contains excess frames")
                n, obs_pts, tb, ni, ptsi, tbi = row.split()
                obs_index, output_pts, source_index, source_pts = map(int, (n, obs_pts, ni, ptsi))
                output_base, input_base = Fraction(tb), Fraction(tbi)
                if (obs_index != index or output_base <= 0 or input_base != source_time_base
                        or output_pts * output_base != Fraction(index, 1) / fps
                        or not left <= source_index < right or source_pts != pts[source_index]):
                    raise SamplingError(f"T04 encoder observation has invalid frame identity or PTS at output frame {index}")
                rows.append({"n": obs_index, "pts": output_pts, "tb": str(output_base),
                             "ni": source_index, "ptsi": source_pts, "tbi": str(input_base)})
    except (OSError, ValueError, ZeroDivisionError) as exc:
        raise SamplingError(f"T04 encoder observation is unavailable or malformed: {exc}") from exc
    if len(rows) != expected_frames:
        raise SamplingError(f"T04 encoder observation frame count differs: {expected_frames} expected, {len(rows)} observed")
    return rows


def _selection(indices, left, right):
    selected = set(indices)
    return {
        "source_indices": indices,
        "repeated_output_indices": [index for index in range(1, len(indices))
                                    if indices[index] == indices[index - 1]],
        "dropped_source_indices": [index for index in range(left, right) if index not in selected],
    }


def build_receipt(source_info, *, output, observation, source_start, source_end,
                  fps, expected_frames, runner):
    """Compare an independent source-PTS oracle with observed encode and decode data."""
    try:
        if isinstance(fps, dict):
            fps = Fraction(fps["num"], fps["den"])
        else:
            fps = Fraction(str(fps))
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise SamplingError("T04 receipt requires exact target FPS") from exc
    if fps <= 0 or type(expected_frames) is not int or expected_frames <= 0:
        raise SamplingError("T04 receipt requires positive exact target FPS and frame count")
    time_base, start_pts, stop_pts, left, right = _window(source_info, source_start, source_end)
    pts = source_info["pts"]
    # The local clock is anchored to the first decoded PTS in the window.
    # Each output tick holds the last frame whose rounded position has arrived.
    target_positions = [math.floor((stamp - pts[left]) * time_base * fps + Fraction(1, 2))
                        for stamp in pts[left:right]]
    expected_indices = [left + bisect_right(target_positions, index) - 1 for index in range(expected_frames)]
    expected = _selection(expected_indices, left, right)
    expected["source_pts"] = [pts[index] for index in expected_indices]

    rows = _encoder_observation(observation, time_base, pts, left, right, fps, expected_frames)
    observed_indices = [row["ni"] for row in rows]
    for index, (actual, planned) in enumerate(zip(observed_indices, expected_indices)):
        if actual != planned:
            raise SamplingError(f"T04 source selection differs at output frame {index}: "
                                f"expected source frame {planned} (PTS {pts[planned]}), "
                                f"observed source frame {actual} (PTS {pts[actual]})")

    decoded = _decoded_timing(output, runner)
    decoded_base = Fraction(decoded["time_base"])
    if len(decoded["pts"]) != expected_frames:
        raise SamplingError(f"T04 decoded output frame count differs: "
                            f"{expected_frames} expected, {len(decoded['pts'])} observed")
    for index, stamp in enumerate(decoded["pts"]):
        actual = stamp * decoded_base
        encoded = rows[index]["pts"] * Fraction(rows[index]["tb"])
        if actual != encoded:
            raise SamplingError(f"T04 decoded output PTS differs at frame {index}: {encoded} encoded, {actual} decoded")

    observed = _selection(observed_indices, left, right)
    observed.update(encoder_rows=rows, decoded_output=decoded)
    return {
        "schema_version": 1,
        "source": {"stream_index": source_info["stream_index"], "time_base": str(time_base),
                   "start_pts": start_pts, "end_pts": stop_pts, "first_source_index": left,
                   "first_selected_window_pts": pts[left], "end_source_index": right},
        "target": {"fps": str(fps), "frame_count": expected_frames},
        "expected": expected,
        "observed": observed,
        "verification": {"status": "PASS", "source_selection": True, "decoded_output_pts": True},
    }
