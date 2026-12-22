"""Measure presentation samples and packet timing under the bound FFmpeg decoder."""
from fractions import Fraction
import hashlib
import json
import re


class AudioObservationError(RuntimeError):
    """The observed stream does not establish an unambiguous audio clock."""


_STREAM_FIELDS = "stream=index,codec_name,codec_type,time_base,start_pts,duration_ts,sample_rate,channels,channel_layout"
_FRAME_FIELDS = "frame=pts,best_effort_timestamp,stream_index,nb_samples"
_PACKET_FIELDS = ("packet=stream_index,pts,dts,duration,data_hash:"
                  "packet_side_data=side_data_type,skip_samples,discard_padding,skip_reason,discard_reason")
_MOV = {"mov", "mp4", "m4a"}
_PACKET_HASH = re.compile(r"SHA256:[0-9a-f]{64}", re.IGNORECASE)


def _run(command, runner):
    # The caller owns subprocess timeout/termination handling.
    result = runner(command, capture=True)
    if result.returncode or result.stderr.strip():
        raise AudioObservationError(f"T05 audio observation failed: {result.stderr.strip() or command[0]}")
    return result.stdout


def _probe(path, runner, *, source=False, frames=False, packets=False, ignore_edit=False):
    command = ["ffprobe", "-v", "error"]
    if ignore_edit:
        command += ["-ignore_editlist", "1"]
    command += ["-select_streams", "a:0" if source else "a", "-show_streams", "-show_format"]
    fields = [_STREAM_FIELDS, "format=format_name"]
    if packets:
        command += ["-show_packets", "-show_data_hash", "sha256"]
        fields.append(_PACKET_FIELDS)
    if frames:
        command += ["-show_frames"]
        fields.append(_FRAME_FIELDS)
    command += ["-show_entries", ":".join(fields), "-of", "json", str(path)]
    try:
        document = json.loads(_run(command, runner))
        stream, = document["streams"]
        if frames and packets:
            events = document.pop("packets_and_frames")
            document["frames"] = [item for item in events if item["type"] == "frame"]
            document["packets"] = [item for item in events if item["type"] == "packet"]
        return stream, document, command
    except (KeyError, TypeError, ValueError) as exc:
        raise AudioObservationError(f"T05 requires a single observable selected audio stream: {path}") from exc


def _stream(stream):
    try:
        index = stream["index"]
        rate = int(stream["sample_rate"])
        channels = stream["channels"]
        time_base = Fraction(stream["time_base"])
        start = stream.get("start_pts")
        if (stream["codec_type"] != "audio" or type(index) is not int or index < 0 or rate <= 0
                or type(channels) is not int or channels <= 0 or time_base <= 0
                or (start is not None and type(start) is not int)):
            raise ValueError("invalid stream fields")
        layout = stream.get("channel_layout")
        layout_source = "stream"
        if layout in (None, "", "unknown"):
            # FFmpeg's unambiguous defaults for one and two channels. Never
            # infer positions for a multichannel stream lacking its layout.
            layout = {1: "mono", 2: "stereo"}.get(channels)
            layout_source = "default_by_channel_count"
        if not isinstance(layout, str) or not layout:
            raise ValueError("unknown channel layout")
        return {"stream_index": index, "codec_name": stream["codec_name"], "sample_rate": rate,
                "channels": channels, "channel_layout": layout, "channel_layout_source": layout_source,
                "time_base": str(time_base), "start_pts": start}
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise AudioObservationError("T05 requires a known sample rate, channel layout and exact stream time base") from exc


def source_stream(path, *, runner):
    """Identify the stream that the product's explicit first-audio selection uses."""
    raw, data, _ = _probe(path, runner, source=True, frames=True)
    stream = _stream(raw)
    start, end, frames = _decoded_frames(data.get("frames", []), stream)
    if stream["start_pts"] is not None and start != _sample_units(stream["start_pts"], stream):
        raise AudioObservationError("T05 source stream start disagrees with decoded sample origin")
    return {**stream, "effective_start_sample": start, "effective_end_sample": end,
            "presentation_frames": frames}


def _sample_units(ticks, stream):
    if type(ticks) is not int:
        raise AudioObservationError("T05 audio timestamp or duration is missing")
    value = ticks * Fraction(stream["time_base"]) * stream["sample_rate"]
    if value.denominator != 1:
        raise AudioObservationError("T05 audio timestamp or duration is not on the effective sample clock")
    return value.numerator


def _digest(data):
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode("ascii")).hexdigest()


def _decoded_frames(decoded, stream):
    evidence = []
    end = None
    for frame in decoded:
        if (frame.get("stream_index") != stream["stream_index"]
                or frame.get("pts") != frame.get("best_effort_timestamp")):
            raise AudioObservationError("T05 decoded frame identity or presentation timestamp is ambiguous")
        stamp = _sample_units(frame.get("pts"), stream)
        count = frame.get("nb_samples")
        if type(count) is not int or count <= 0 or (end is not None and stamp != end):
            raise AudioObservationError("T05 decoded sample positions contain a gap, overlap or unknown sample count")
        evidence.append([stamp, count])
        end = stamp + count
    if not evidence:
        raise AudioObservationError("T05 decoder supplied no audio frames")
    return evidence[0][0], end, {"frame_count": len(evidence), "sample_clock_sha256": _digest(evidence)}


def _pcm_hash(path, stream, runner, sample_format):
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-i", str(path),
               "-map", f"0:{stream['stream_index']}", "-c:a", f"pcm_{sample_format}",
               "-f", "hash", "-hash", "sha256", "-"]
    value = re.fullmatch(r"SHA256=([0-9a-f]{64})", _run(command, runner).strip(), re.IGNORECASE)
    if value is None:
        raise AudioObservationError("T05 FFmpeg supplied no complete decoded PCM hash")
    return value.group(1).lower(), command


def _effective_pcm(path, stream, raw, data, runner, sample_format, *, wav=False):
    start, end, decoded = _decoded_frames(data.get("frames", []), stream)
    declared_start = stream["start_pts"]
    if (declared_start is None and not wav) or (
            declared_start is not None and _sample_units(declared_start, stream) != start):
        raise AudioObservationError("T05 decoded sample origin disagrees with the stream presentation origin")
    if _sample_units(raw.get("duration_ts"), stream) != end - start:
        raise AudioObservationError("T05 decoded interval disagrees with the stream presentation duration")
    sha256, command = _pcm_hash(path, stream, runner, sample_format)
    return {"start_sample": start, "end_sample": end, "sample_count": end - start,
            "sample_rate": stream["sample_rate"], "channels": stream["channels"],
            "channel_layout": stream["channel_layout"], "sample_format": sample_format,
            "sha256": sha256}, decoded, command


def observe_pcm(path, *, runner):
    """Measure the exact interleaved float samples in the staged encoder input."""
    raw, data, probe = _probe(path, runner, frames=True)
    stream = _stream(raw)
    if data["format"]["format_name"] != "wav" or stream["codec_name"] != "pcm_f32le":
        raise AudioObservationError("T05 v1 encoder input must be materialized float PCM WAV")
    pcm, frames, hashing = _effective_pcm(path, stream, raw, data, runner, "f32le", wav=True)
    return {"stream": stream, "effective_pcm": pcm, "decoded_frames": frames,
            "command": {"presentation": probe, "pcm_hash": hashing}}


def _packets(data, stream):
    packets = []
    end = None
    for packet in data.get("packets", []):
        stamp = _sample_units(packet.get("pts"), stream)
        duration = _sample_units(packet.get("duration"), stream)
        payload = packet.get("data_hash", "")
        if (packet.get("stream_index") != stream["stream_index"]
                or packet.get("pts") != packet.get("dts") or duration <= 0
                or not _PACKET_HASH.fullmatch(payload) or (end is not None and stamp != end)):
            raise AudioObservationError("T05 compressed packet clock or payload identity is ambiguous")
        skip, discard = 0, 0
        timing = [side for side in packet.get("side_data_list", []) if side.get("side_data_type") == "Skip Samples"]
        if timing:
            if len(timing) != 1:
                raise AudioObservationError("T05 compressed packet carries conflicting sample padding")
            skip = timing[0].get("skip_samples")
            discard = timing[0].get("discard_padding")
            if type(skip) is not int or type(discard) is not int or min(skip, discard) < 0:
                raise AudioObservationError("T05 compressed packet carries invalid sample padding")
        packets.append({"pts": packet["pts"], "dts": packet["dts"], "duration": packet["duration"],
                        "start_sample": stamp, "duration_samples": duration, "payload_sha256": payload[7:].lower(),
                        "skip_samples": skip, "discard_padding": discard,
                        "sample_padding_side_data": timing})
        end = stamp + duration
    if not packets or any(row["skip_samples"] for row in packets[1:]) or any(
            row["discard_padding"] for row in packets[:-1]):
        raise AudioObservationError("T05 compressed audio requires packets and unambiguous head/tail padding")
    return packets


def _packet_summary(packets, stream):
    presentation = [[row["start_sample"], row["duration_samples"], row["payload_sha256"],
                     row["skip_samples"], row["discard_padding"]] for row in packets]
    return {"time_base": stream["time_base"], "count": len(packets), "first": packets[0], "last": packets[-1],
            "presentation_identity": _digest(presentation),
            "packet_clock_and_payload_sha256": _digest(packets)}


def _edit_list(played, raw):
    # The supported edited path changes a constant origin or drops whole
    # leading packets. Payload identity establishes the correspondence.
    removed = len(raw) - len(played)
    if removed < 0:
        raise AudioObservationError("T05 container edit interpretation cannot be reconciled to raw audio packets")
    offset = played[0]["start_sample"] - raw[removed]["start_sample"]
    for index, (presentation, original) in enumerate(zip(played, raw[removed:])):
        if (presentation["payload_sha256"] != original["payload_sha256"]
                or presentation["start_sample"] - original["start_sample"] != offset
                or (presentation["duration_samples"] != original["duration_samples"]
                    and index != len(played) - 1)):
            raise AudioObservationError("T05 container edit interpretation changes packet identity or its relative clock")
    removed_samples = raw[removed]["start_sample"] - raw[0]["start_sample"]
    return {"method": "ffprobe_default_vs_ignore_editlist", "origin_offset_samples": offset,
            "removed_leading_packets": removed, "removed_leading_samples": removed_samples,
            "last_packet_duration_change_samples": played[-1]["duration_samples"] - raw[-1]["duration_samples"],
            "affects_packet_clock": bool(removed or offset or
                                         played[-1]["duration_samples"] != raw[-1]["duration_samples"])}


def observe_aac(path, *, runner):
    """Measure AAC packet priming, container timing and the presented PCM."""
    raw, data, probe = _probe(path, runner, frames=True, packets=True)
    stream = _stream(raw)
    if stream["codec_name"] != "aac" or not (_MOV & set(data["format"]["format_name"].split(","))):
        raise AudioObservationError("T05 v1 requires AAC in an MP4-family container with observable presentation timing")
    played = _packets(data, stream)
    ignored_raw, ignored, raw_probe = _probe(path, runner, packets=True, ignore_edit=True)
    ignored_stream = _stream(ignored_raw)
    if any(ignored_stream[key] != stream[key] for key in
           ("stream_index", "codec_name", "sample_rate", "channels", "channel_layout", "time_base")):
        raise AudioObservationError("T05 container edit probe changed the selected audio stream")
    unedited = _packets(ignored, ignored_stream)
    edit = _edit_list(played, unedited)
    pcm, frames, hashing = _effective_pcm(path, stream, raw, data, runner, "s16le")
    first, last = played[0], played[-1]
    skip, discard = first["skip_samples"], last["discard_padding"]
    if first["start_sample"] + skip != pcm["start_sample"]:
        raise AudioObservationError("T05 compressed start and observed priming disagree with the effective sample origin")
    if not skip and not edit["removed_leading_samples"]:
        raise AudioObservationError("T05 necessary AAC priming evidence is missing or ambiguous")
    packet_end = last["start_sample"] + last["duration_samples"]
    if packet_end - pcm["end_sample"] not in {0, discard}:
        raise AudioObservationError("T05 compressed tail and observed discard disagree with the effective sample end")
    return {"stream": stream, "effective_pcm": pcm, "decoded_frames": frames,
            "packets": _packet_summary(played, stream), "unadjusted_packets": _packet_summary(unedited, ignored_stream),
            "priming": {"method": "packet_skip_samples" if skip else "container_removed_whole_packets",
                        "priming_samples": edit["removed_leading_samples"] + skip,
                        "skip_samples": skip, "discard_padding": discard,
                        "discard_already_reflected_in_packet_duration": bool(discard and packet_end == pcm["end_sample"])},
            "edit_list": edit, "command": {"presentation": probe, "ignore_editlist": raw_probe, "pcm_hash": hashing}}
