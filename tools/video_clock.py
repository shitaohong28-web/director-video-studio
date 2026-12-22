"""Observe decode-order video packet clocks and decoded display timestamps."""
from fractions import Fraction
import json
import subprocess


VERSION = "video-packet-display-clock-v3"


class VideoClockError(RuntimeError):
    def __init__(self, status, detail, evidence, *, case="T06"):
        self.status = status
        self.evidence = evidence
        super().__init__(f"{case} {status}: {detail}")


def observe(path, *, run, digest_rows):
    """Keep demux packet order and decoder display order separate."""
    common = ["ffprobe", "-v", "error", "-select_streams", "v", "-show_streams"]
    streams = "stream=index,time_base"
    packet_args = [*common, "-fflags", "+nofillin", "-show_packets", "-show_entries",
                   f"{streams}:packet=stream_index,pts,dts,duration,pos", "-of", "json", str(path)]
    frame_args = [*common, "-show_frames", "-show_entries",
                  f"{streams}:frame=stream_index,pts,best_effort_timestamp,duration,pkt_pos",
                  "-of", "json", str(path)]
    evidence = {"version": VERSION, "packet_command": packet_args, "frame_command": frame_args}

    def rows(argv, name, source):
        try:
            result = run(argv)
            evidence[name + "_command"] = list(result.args)
            evidence[name + "_exit"] = result.returncode
            if result.returncode or result.stderr.strip():
                raise ValueError(result.stderr.strip() or f"exit {result.returncode}")
            payload = json.loads(result.stdout)
            stream, = payload["streams"]
            base = Fraction(stream["time_base"])
            items = payload[source]
            if (type(stream["index"]) is not int or base <= 0 or not items
                    or any(row["stream_index"] != stream["index"] for row in items)):
                raise ValueError("missing or ambiguous selected video stream")
        except subprocess.TimeoutExpired as exc:
            evidence[name + "_timed_out"] = True
            raise VideoClockError("UNKNOWN", f"{name} observation timed out", evidence) from exc
        except (KeyError, ValueError, TypeError, ZeroDivisionError, OSError, subprocess.SubprocessError) as exc:
            raise VideoClockError("UNKNOWN", f"{name} observation unavailable: {exc}", evidence) from exc
        block = {"stream_index": stream["index"], "time_base": str(base), "count": len(items),
                 "first": items[0], "last": items[-1], "ordered_rows_sha256": digest_rows(items)}
        evidence[name] = block
        return items, block

    def strictly_increasing(items, key, name):
        prior = None
        for i, item in enumerate(items):
            stamp = item.get(key)
            if type(stamp) is not int:
                evidence["violation"] = {"sequence": name, "ordinal": i, "actual": item}
                raise VideoClockError("UNKNOWN", f"missing original {name} at index {i}", evidence)
            if prior is not None and stamp <= prior:
                evidence["violation"] = {"sequence": name, "ordinal": i, "previous": items[i - 1], "actual": item}
                raise VideoClockError("FAIL", f"{name} is not strictly increasing at {i}: {prior} -> {stamp}", evidence)
            prior = stamp

    packets, packet_clock = rows(packet_args, "packet", "packets")
    strictly_increasing(packets, "dts", "packet DTS")
    frames, display_clock = rows(frame_args, "frame", "frames")
    if (display_clock["stream_index"], display_clock["time_base"]) != (packet_clock["stream_index"], packet_clock["time_base"]):
        raise VideoClockError("UNKNOWN", "packet and decoded display observations selected different video clocks", evidence)
    strictly_increasing(frames, "pts", "decoded display PTS")
    display_clock["presentation_pts"] = [row["pts"] for row in frames]
    last = frames[-1]
    pos = last.get("pkt_pos")
    matching = [row for row in packets if pos not in (None, "-1") and row.get("pos") == pos
                and row.get("pts") == last["pts"]]
    if len(matching) == 1:
        evidence["last_display_packet"] = matching[0]
    evidence["status"] = "PASS"
    return evidence


def verify_end(clock, frames, rate):
    """Check the end of the last displayed frame using its matched raw packet."""
    observed = clock["frame"]["last"]
    packet = clock.get("last_display_packet") or {}
    duration = packet.get("duration")
    pts = observed["pts"]
    base = Fraction(clock["frame"]["time_base"])
    # End comparison is performed in ticks, against the exact unrounded plan.
    # A continuous exact boundary admits at most half a target tick.
    expected_start = Fraction(frames - 1, 1) / (rate * base)
    expected_end = Fraction(frames, 1) / (rate * base)
    verification = {"source": "matched original packet by file position and PTS",
                    "time_base": str(base), "last_display_pts": pts, "actual_duration": duration,
                    "decoded_duration": observed.get("duration"), "expected_last_pts_ticks": str(expected_start),
                    "expected_end_ticks": str(expected_end), "tolerance_ticks": "1/2"}
    clock["end_verification"] = verification

    def reject(status, reason):
        verification.update(status=status, reason=reason)
        raise VideoClockError(status, reason, clock, case="T07")

    if (packet.get("pts") != pts or observed.get("pkt_pos") in (None, "-1")
            or observed["pkt_pos"] != packet.get("pos")):
        reject("UNKNOWN", "last displayed frame has no unique matching original packet")
    if type(duration) is not int:
        reject("UNKNOWN", "last displayed frame has no reliably measured packet duration")
    if duration <= 0:
        reject("FAIL", f"last displayed frame has nonpositive duration {duration}")
    decoded_duration = verification["decoded_duration"]
    if decoded_duration is not None and decoded_duration != duration:
        reject("UNKNOWN", "decoded and matched packet durations contradict each other")
    end = pts + duration
    verification.update(actual_end_ticks=end, actual_end_seconds=str(end * base),
                        end_error_ticks=str(end - expected_end))
    if (abs(pts - expected_start) > Fraction(1, 2) or abs(end - expected_end) > Fraction(1, 2)):
        reject("FAIL", f"last displayed frame ends at tick {end}; expected {expected_end} within half a tick")
    verification["status"] = "PASS"
    return verification


def verify_grid(clock, frames, rate):
    """Compare every displayed index to the exact Program cadence."""
    display = clock["frame"]
    points = display.get("presentation_pts")
    step = 1 / (Fraction(display["time_base"]) * rate)
    verification = {"rate": str(rate), "nominal_ticks_per_frame": str(step),
                    "tolerance_ticks": "1/2", "mismatch_intervals": []}
    clock["grid_verification"] = verification
    if (not isinstance(points, list) or len(points) != frames
            or any(type(stamp) is not int for stamp in points)):
        raise VideoClockError("UNKNOWN", "display timestamps are unavailable for one or more frame indices", clock, case="T11")
    regions = verification["mismatch_intervals"]
    max_abs = Fraction()
    for index, stamp in enumerate(points):
        delta = stamp - index * step
        magnitude = abs(delta)
        max_abs = max(max_abs, magnitude)
        if magnitude <= Fraction(1, 2):
            continue
        if regions and regions[-1]["end_frame"] == index:
            region = regions[-1]
            region["end_frame"] = index + 1
            region["last_delta_ticks"] = str(delta)
        else:
            regions.append({"start_frame": index, "end_frame": index + 1,
                            "first_delta_ticks": str(delta), "last_delta_ticks": str(delta)})
    verification["max_abs_delta_ticks"] = str(max_abs)
    if regions:
        verification["status"] = "FAIL"
        first = regions[0]
        raise VideoClockError("FAIL", f"display PTS off the Program grid at frames [{first['start_frame']},"
                              f"{first['end_frame']}), first offset {first['first_delta_ticks']} ticks",
                              clock, case="T11")
    verification["status"] = "PASS"
    return verification


def verify_program(clock, frames, rate):
    verify_end(clock, frames, rate)
    verify_grid(clock, frames, rate)
