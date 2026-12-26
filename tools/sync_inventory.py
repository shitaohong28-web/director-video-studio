"""Inspect P0/P1 and QA records. Verify segment media hashes without decoding."""

from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import re

from chunk_cache import (AUDIO_HASH_FIELDS, HASH_FIELDS, VIDEO_CLOCK_VERSION,
                         chunk_certification_binding, rational_fps)
from video_clock import VideoClockError, verify_program
from revision_transaction import require_local
from time_mapping import build_time_mapping
from t19_content_sync import (SEGMENT_SYNC_VERSION, stable_observations as _sync_observations,
                              summarize_segment_sync_evidence, validate_job_segment_sync)
from video_workflow import audio_plan_hash, sha256_json


def _obj(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _json(raw):
    return _obj(json.loads(raw)) if raw is not None else {}


def _number(value):
    try:
        return Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None


def _issue(issues, code, *, chunk=None, interval=None, domain=None):
    issues.append({"code": code, "chunk_id": chunk, "domain": domain, "interval": interval})


def _span(values):
    if isinstance(values, list) and len(values) == 2:
        start, stop = map(_number, values)
        if start is not None and stop is not None and 0 <= start < stop:
            return [str(start), str(stop)]
    return None


def _clock(clock, expected_hash, actual, *, require_grid, timing=None):
    """Project recorded display coordinates and check their internal links."""
    frame = _obj(clock.get("frame"))
    first, last = _obj(frame.get("first")), _obj(frame.get("last"))
    packet = _obj(clock.get("last_display_packet"))
    grid = _obj(clock.get("grid_verification"))
    end = _obj(clock.get("end_verification"))
    base = _number(frame.get("time_base"))
    pts = frame.get("presentation_pts")
    valid_pts = (isinstance(pts, list) and type(actual) is int and len(pts) == actual == frame.get("count")
                 and bool(pts) and all(type(point) is int for point in pts)
                 and first.get("pts") == pts[0] and last.get("pts") == pts[-1]
                 and all(a < b for a, b in zip(pts, pts[1:])))
    duration = packet.get("duration")
    valid_end = (type(duration) is int and duration > 0 and type(last.get("pts")) is int
                 and packet.get("pts") == last["pts"] and last.get("pkt_pos") not in (None, "-1")
                 and packet.get("pos") == last["pkt_pos"] and last.get("duration") in (None, duration))
    valid_grid = (isinstance(grid.get("mismatch_intervals"), list) and bool(grid.get("status"))
                  and not (grid.get("status") == "PASS" and bool(grid.get("mismatch_intervals")))
                  and end.get("actual_duration") == duration and end.get("last_display_pts") == last.get("pts")
                  and _number(end.get("time_base")) == base and type(end.get("actual_end_ticks")) is int
                  and valid_end and end["actual_end_ticks"] == last["pts"] + duration)
    version_ok = ("version" not in clock) or (clock.get("version") == VIDEO_CLOCK_VERSION)
    complete = (clock.get("status") == "PASS" and version_ok
                and clock.get("media_sha256") == expected_hash and _sha(expected_hash) and base is not None
                and base > 0 and type(frame.get("stream_index")) is int and _sha(frame.get("ordered_rows_sha256"))
                and valid_pts and valid_end and (valid_grid or not require_grid))
    if complete and require_grid and timing is not None:
        try:
            # The stored PASS is a claim. Recompute the grid and verify stored end/grid blocks match.
            recomputed = dict(clock)
            verify_program(recomputed, actual, rational_fps(timing["fps"]))
            re_end = _obj(recomputed.get("end_verification"))
            re_grid = _obj(recomputed.get("grid_verification"))
            if clock.get("version") == VIDEO_CLOCK_VERSION:
                if end != re_end or grid != re_grid:
                    complete = False
            elif (end.get("status") != re_end.get("status")
                  or grid.get("status") != re_grid.get("status")
                  or grid.get("mismatch_intervals") != re_grid.get("mismatch_intervals")
                  or any(re_end.get(k) != v for k, v in end.items() if k in re_end)
                  or any(re_grid.get(k) != v for k, v in grid.items() if k in re_grid)):
                complete = False
        except (VideoClockError, ValueError, KeyError, ZeroDivisionError, TypeError, RuntimeError):
            complete = False
    return {"status": "RECORDED" if complete else "UNKNOWN", "stream_index": frame.get("stream_index"),
            "time_base": str(base) if base is not None and base > 0 else None,
            "presentation_pts": pts if valid_pts else None, "first_pts": first.get("pts"),
            "last_pts": last.get("pts"), "last_duration_ticks": duration if valid_end else None,
            "end_pts": last["pts"] + duration if valid_end else None,
            "grid_status": grid.get("status", "UNKNOWN"), "end_status": end.get("status", "UNKNOWN"),
            "mismatch_intervals": grid.get("mismatch_intervals"), "frame_rows_sha256": frame.get("ordered_rows_sha256")}


def _audio(sidecar, effective, plan, candidate_sha256, issues, interval):
    binding = _obj(sidecar.get("binding"))
    receipt = _obj(sidecar.get("receipt"))
    pcm = _obj(effective.get("effective_pcm"))
    candidates = (_obj(_obj(receipt.get("aac")).get("effective_pcm")),
                  _obj(binding.get("program")))
    rate = pcm.get("sample_rate")
    cuts = binding.get("cuts")
    ready = (receipt.get("status") == "PASS" and _sha(receipt.get("aac_sha256"))
             and effective.get("parent_receipt_sha256") == sha256_json(receipt)
             and effective.get("parent_aac_sha256") == receipt.get("aac_sha256") == sidecar.get("aac_sha256")
             and effective.get("candidate_sha256") == candidate_sha256
             and receipt.get("binding_sha256") == sha256_json(binding)
             and binding.get("audio_plan_sha256") == audio_plan_hash(plan)
             and binding.get("source_sha256") == plan.get("source_hash")
             and bool(candidates[0]) and pcm == candidates[0] and _sha(pcm.get("sha256"))
             and type(rate) is int and rate > 0 and pcm.get("start_sample") == 0
             and type(pcm.get("end_sample")) is int and pcm["end_sample"] > 0
             and pcm.get("sample_count") == pcm["end_sample"]
             and all(pcm.get(key) == candidates[1].get(key) for key in ("start_sample", "end_sample", "sample_rate"))
             and binding.get("boundary_rounding") in {"ceil-half-open", "nearest-half-up-global"} and isinstance(cuts, list) and bool(cuts))
    protected = []
    kept = [row for row in _list(plan.get("segments"))
            if row.get("layer", "primary") == "primary" and str(row.get("decision", row.get("edit_decision", "KEEP"))).upper() == "KEEP"]
    cursor = 0
    if ready:
        kept.sort(key=lambda row: _number(row.get("program_in_sec")) or 0)
        ready = len(kept) == len(cuts)
        for segment, cut in zip(kept, cuts):
            cut = _obj(cut)
            spec = _obj(segment.get("spec"))
            source = _span([spec.get("in_sec"), spec.get("out_sec")])
            start, duration = _number(segment.get("program_in_sec")), _number(segment.get("target_sec"))
            if not source or start is None or duration is None or duration <= 0:
                ready = False
                continue
            if binding["boundary_rounding"] == "ceil-half-open":
                source_samples = [(_number(t) * rate).__ceil__() for t in source]
                program_samples = [(start * rate).__ceil__(), ((start + duration) * rate).__ceil__()]
            else:
                from t05_audio_contract import sample_boundary
                program_samples = [sample_boundary(t, rate) for t in (start, start+duration)]
                first = sample_boundary(source[0], rate)
                source_samples = [first, first + program_samples[1] - program_samples[0]]
            if (segment.get("id") != cut.get("segment") or source_samples != cut.get("source_samples")
                    or program_samples != cut.get("program_samples") or cursor != program_samples[0]):
                ready = False
            cursor = program_samples[1]
            ranges = segment.get("protect", [])
            if not isinstance(ranges, list):
                ready = False
                continue
            for bounds in ranges:
                protected_range = _span(bounds)
                if not protected_range:
                    ready = False
                    continue
                if binding["boundary_rounding"] == "ceil-half-open":
                    left, right = [(_number(t) * rate).__ceil__() for t in protected_range]
                else:
                    left, right = [sample_boundary(t, rate) for t in protected_range]
                if not source_samples[0] <= left < right <= source_samples[1]:
                    ready = False
                    continue
                offset = program_samples[0] - source_samples[0]
                protected.append({"segment_id": segment.get("id"), "pool_seconds": protected_range,
                                  "pool_samples": [left, right], "program_samples": [left + offset, right + offset]})
        ready = ready and cursor == pcm["end_sample"]
    if not ready:
        _issue(issues, "AUDIO_PROTECTION_BINDING_OR_SAMPLE_RANGES_MISSING", interval=interval, domain="PROGRAM")
    return {"status": "RECORDED" if ready else "UNKNOWN", "effective_pcm": pcm, "cuts": cuts,
            "plan_protected_ranges": protected, "parent_aac_sha256": effective.get("parent_aac_sha256")}


def _content_sync(report, plan, candidate_sha256, issues):
    record = _obj(report.get("content_sync"))
    if not plan.get("content_sync"):
        return {"status": "UNKNOWN", "outside_declared_events": "UNKNOWN", "events": {}}
    binding = _obj(record.get("binding"))
    sections = {"source": plan.get("source_hash"), "program": candidate_sha256}
    valid = (record.get("candidate_sha256") == candidate_sha256 and binding.get("plan_sha256") == sha256_json(plan)
             and binding.get("source_sha256") == sections["source"] and record.get("status") == "PASS")
    selected = {}
    for name, expected_hash in sections.items():
        section = _obj(record.get(name))
        events = _list(section.get("events"))
        if section.get("sha256") != expected_hash or not events:
            valid = False
        selected[name] = []
        for row in events:
            event = _obj(row)
            raw = event.get("window")
            interval = _span(raw.split() if isinstance(raw, str) else raw)
            if not interval or not event.get("id") or event.get("status") != "PASS":
                valid = False
            selected[name].append({**{field: event.get(field) for field in (
                "id", "status", "video_pts", "video_time_base", "video_time", "audio_sample",
                "audio_time", "audio_minus_video", "offset_error", "tolerance")}, "window_seconds": interval})
    wanted = [row.get("id") for row in _list(_obj(plan.get("content_sync")).get("events"))]
    if not valid or not wanted or any([row["id"] for row in found] != wanted for found in selected.values()):
        _issue(issues, "CONTENT_SYNC_BINDING_OR_EVENT_RANGES_MISSING")
        valid = False
    return {"status": "RECORDED" if valid else "UNKNOWN", "outside_declared_events": "UNKNOWN", "events": selected}


def _mapping(graph, plan_digest, plan_sha, master_sha, program_interval, issues):
    edges = _obj(graph.get("edges"))
    required = ("MASTER", "PROGRAM", "POOL", "RAW")
    if (graph.get("plan_digest") != plan_digest or graph.get("plan_sha256") not in (None, plan_sha)
            or graph.get("master_sha256") not in (None, master_sha) or graph.get("program_interval") != program_interval
            or not isinstance(graph.get("lipsync_exclusions"), list)
            or any(not isinstance(edges.get(domain), list) for domain in required) or not edges.get("PROGRAM")):
        _issue(issues, "MAPPING_INVENTORY_MISSING_OR_STALE", interval=program_interval, domain="PROGRAM")
        return {"status": "UNKNOWN", "anomalies": []}
    anomalies = []
    for domain in required:
        if not edges[domain]:
            anomalies.append({"domain": domain, "status": "UNKNOWN",
                              "interval": program_interval if domain == "MASTER" else None,
                              "reason": "no scoped edge"})
        for edge in edges[domain]:
            edge = _obj(edge)
            output = _obj(edge.get("output"))
            window = _span(output.get("interval"))
            if not window:
                _issue(issues, "MAPPING_ANOMALY_RANGE_MISSING", interval=program_interval, domain=domain)
            if edge.get("status") == "UNKNOWN":
                anomalies.append({"domain": domain, "status": "UNKNOWN", "edge_id": edge.get("id"),
                                  "interval": window, "stream": output.get("stream"), "reason": edge.get("reason")})
    return {"status": "PARTIAL" if anomalies else "RECORDED", "anomalies": anomalies,
            "plan_digest":plan_digest, "plan_sha256":plan_sha, "master_sha256":master_sha,
            "pool_sha256":graph.get("pool_sha256"), "program_interval":program_interval,
            "lipsync_exclusions": graph["lipsync_exclusions"], "edges": edges}


def build_sync_inventory(plan_bytes, manifest_bytes, *, candidate_sha256, chunk_receipts, candidate_receipt=None,
                         assembled_receipt=None, assembly_report=None, audio_receipt=None, mapping=None,
                         concat_receipt=None, derivative_receipt=None, segment_sync=None):
    """Export all declared chunks and bound receipts, with BLOCKED on missing or inconsistent evidence.

    JSON inputs are raw bytes so chunk receipt references can be validated over
    the exact artifacts. `mapping` is the time_mapping result for the same Plan.
    `candidate_sha256` is the media identity already obtained by the caller.
    """
    issues, hashes = [], {}

    def record(label, raw):
        try:
            if not isinstance(raw, bytes):
                raise ValueError("expected raw JSON bytes")
            data = _json(raw)
            if not data:
                raise ValueError("missing JSON object")
        except (TypeError, ValueError, UnicodeError):
            _issue(issues, "JSON_MISSING_OR_INVALID:" + label)
            return {}
        hashes[label] = sha256(raw).hexdigest()
        return data

    plan, manifest = record("plan", plan_bytes), record("manifest", manifest_bytes)
    candidate = record("candidate_certification", candidate_receipt)
    assembled = record("assembled_certification", assembled_receipt)
    report = record("assembly_report", assembly_report)
    audio = record("audio_receipt", audio_receipt)
    concat = record("concat_certification", concat_receipt)
    timing = _obj(manifest.get("timing_contract"))
    chunks = [_obj(row) for row in _list(manifest.get("chunks"))]
    expected_total = manifest.get("expected_frames")
    plan_digest = sha256_json(plan)
    outputs = [chunk.get("output_hash") for chunk in chunks]
    candidate_key = _obj(candidate.get("key"))
    candidate_binding = _obj(candidate_key.get("binding"))
    assembled_binding = _obj(_obj(assembled.get("key")).get("binding"))
    effective = _obj(report.get("effective_audio"))
    mux = _obj(report.get("mux_integrity"))
    if report.get("format_match") is not True or any(report.get(field) != "PASS" for field in (
            "decode","duration_status","audio_sync","boundary_decode","frame_contract")):
        _issue(issues,"ASSEMBLY_QA_NOT_PASSED")
    sync = _sync_observations(report.get("content_sync"))
    clock = _clock(_obj(candidate.get("video_clock")), candidate_sha256, candidate.get("actual_decoded_frames"), require_grid=True, timing=timing)
    if (not _sha(candidate_sha256) or not chunks or type(expected_total) is not int or expected_total <= 0
            or not timing or candidate_binding.get("plan_hash") != plan_digest
            or candidate_binding.get("visual_inputs") != [{field: chunk.get(field) for field in HASH_FIELDS} for chunk in chunks]
            or _obj(candidate_binding.get("audio_inputs")).get("chunk_audio") !=
            [{field: chunk.get(field) for field in AUDIO_HASH_FIELDS} for chunk in chunks]
            or candidate_binding.get("effective_audio") != effective or assembled_binding.get("effective_audio") != effective
            or assembled_binding.get("mux_integrity") != mux or mux.get("output_sha256") != candidate_sha256
            or (plan.get("content_sync") and (_sync_observations(candidate_binding.get("content_sync")) != sync
                                              or _sync_observations(assembled_binding.get("content_sync")) != sync))
            or _obj(mux.get("inputs")).get("audio") != effective.get("parent_aac_sha256")
            or report.get("video_clock") != assembled.get("video_clock") or not all(_sha(value) for value in outputs)
            or clock != _clock(_obj(assembled.get("video_clock")), candidate_sha256,
                               assembled.get("actual_decoded_frames"), require_grid=True, timing=timing)):
        _issue(issues, "CANDIDATE_PLAN_OR_DEPENDENCIES_MISMATCH")
    for label, cert, media_hash in (("CANDIDATE", candidate, candidate_sha256), ("ASSEMBLED", assembled, candidate_sha256),
                                    ("CONCAT", concat, _obj(mux.get("inputs")).get("video"))):
        key = _obj(cert.get("key"))
        binding = _obj(key.get("binding"))
        observed = _clock(_obj(cert.get("video_clock")), media_hash, cert.get("actual_decoded_frames"),
                          require_grid=True, timing=timing)
        if (not _sha(media_hash) or key.get("output_sha256") != media_hash or key.get("expected_frames") != expected_total
                or binding.get("timing_contract") != timing or binding.get("chunk_outputs") != outputs
                or cert.get("actual_decoded_frames") != expected_total or cert.get("decode_status") != "PASS"
                or cert.get("status") != "PASS" or observed["status"] != "RECORDED"
                or observed["end_status"] != "PASS" or observed["grid_status"] != "PASS"
                or bool(observed["mismatch_intervals"])):
            _issue(issues, label + "_CLOCK_OR_CERTIFICATION_MISMATCH")

    rows, identifiers = [], set()
    frame_cursor, program_cursor, actual_cursor, prefix = 0, Fraction(0), 0, 0
    for chunk in chunks:
        identifier = chunk.get("chunk_id")
        if not isinstance(identifier, str) or not re.fullmatch(r"CHUNK_\d{4,}", identifier) or identifier in identifiers:
            _issue(issues, "MISSING_OR_DUPLICATE_CHUNK_ID", chunk=identifier)
        identifiers.add(identifier if isinstance(identifier, str) else None)
        left, right, planned = (chunk.get(key) for key in ("start_frame", "end_frame", "expected_frames"))
        program = _span([chunk.get("timeline_start"), chunk.get("timeline_end")])
        if (not all(type(value) is int for value in (left, right, planned)) or planned <= 0
                or left != frame_cursor or right - left != planned or not program
                or _number(program[0]) != program_cursor):
            _issue(issues, "CHUNK_PROGRAM_BOUNDARY_MISMATCH", chunk=identifier, interval=program, domain="PROGRAM")
        frame_cursor, program_cursor = right, _number(program[1]) if program else None
        label = "chunk:" + str(identifier)
        cert = record(label, chunk_receipts.get(identifier) if isinstance(identifier, str) else None)
        key = _obj(cert.get("key"))
        ref = _obj(chunk.get("certification"))
        binding = _obj(key.get("binding"))
        expected_binding = chunk_certification_binding(manifest, chunk) if timing and all(k in chunk for k in ("start_frame", "end_frame")) else {}
        actual = cert.get("actual_decoded_frames")
        local = _clock(_obj(cert.get("video_clock")), chunk.get("output_hash"), actual,
                       require_grid=actual == planned, timing=timing)
        binding_valid = not (not cert or not _sha(ref.get("sha256")) or ref.get("sha256") != hashes.get(label)
                or key.get("output_sha256") != chunk.get("output_hash") or key.get("expected_frames") != planned
                or any(binding.get(name) != value for name, value in expected_binding.items())
                or not all(_sha(chunk.get(field)) for field in (*HASH_FIELDS, *AUDIO_HASH_FIELDS))
                or chunk.get("source_hash") != plan.get("source_hash") or ref.get("actual_decoded_frames") != actual
                or local["status"] != "RECORDED")
        if not binding_valid:
            _issue(issues, "CHUNK_RECEIPT_OR_CLOCK_MISMATCH", chunk=identifier, interval=program, domain="PROGRAM")
        delta = actual - planned if type(actual) is int and type(planned) is int else None
        prefix = prefix + delta if prefix is not None and delta is not None else None
        if delta != 0 or cert.get("status") != "PASS" or cert.get("decode_status") != "PASS":
            _issue(issues, "CHUNK_FRAME_COUNT_OR_DECODE", chunk=identifier, interval=program, domain="PROGRAM")
        if (local["mismatch_intervals"] or local["grid_status"] == "FAIL" or local["end_status"] == "FAIL"
                or (actual == planned and (local["grid_status"] != "PASS" or local["end_status"] != "PASS"))):
            _issue(issues, "CHUNK_DISPLAY_CLOCK_ANOMALY", chunk=identifier, interval=program, domain="PROGRAM")
        observed_end = actual_cursor + actual if actual_cursor is not None and type(actual) is int and actual > 0 else None
        rows.append({"chunk_id": identifier, "scheduled_frames": [left, right], "program_seconds": program,
                     "N": planned, "actual_decoded_frames": actual, "d": delta, "D": prefix,
                     "chunk_sha256": chunk.get("output_hash"), "receipt_sha256": hashes.get(label),
                     "receipt_binding_status": "MATCHED" if binding_valid else "UNKNOWN",
                     "dependencies": {field: chunk.get(field) for field in (*HASH_FIELDS, *AUDIO_HASH_FIELDS)},
                     "local_video_clock": local, "assembled_frame_indices": [actual_cursor, observed_end],
                     "global_video_clock": {"status": "UNKNOWN"}})
        actual_cursor = observed_end

    if frame_cursor != expected_total or set(chunk_receipts) - identifiers:
        _issue(issues, "CHUNK_INVENTORY_COUNT_OR_MEMBERSHIP_MISMATCH")
    global_pts = clock["presentation_pts"]
    # Candidate global PTS can be attributed to a chunk only under an admitted
    # ordered concat with the same complete frame accounting.
    if global_pts is not None and actual_cursor == len(global_pts) == expected_total and all(row["d"] == 0 for row in rows) and not issues:
        for row in rows:
            first, stop = row["assembled_frame_indices"]
            row["global_video_clock"] = {"status": "RECORDED", "time_base": clock["time_base"],
                                         "presentation_pts": global_pts[first:stop],
                                         "end_boundary_pts": global_pts[stop] if stop < len(global_pts) else clock["end_pts"],
                                         "terminal_duration_ticks": clock["last_duration_ticks"] if stop == len(global_pts) else None}
    program_interval = ["0", str(program_cursor)] if program_cursor is not None and program_cursor > 0 else None
    parent_effective = effective
    if derivative_receipt is not None:
        derivative = record("audio_derivative", derivative_receipt)
        child = _obj(derivative.get("receipt"))
        recipe = _obj(derivative.get("binding"))
        parent = _obj(recipe.get("parent"))
        original = _obj(audio.get("receipt"))
        original_pcm = _obj(_obj(original.get("aac")).get("effective_pcm"))
        final_pcm = _obj(effective.get("effective_pcm"))
        from dialogue_master import GAIN, verifies_limiter
        limited_ok = (_obj(plan.get("workflow")).get("content_profile") == "interview"
                      and verifies_limiter(recipe, original_pcm.get("sample_count")))
        if ((recipe.get("version") != GAIN and not limited_ok) or child.get("status") != "PASS"
                or recipe.get("source_sha256") != original.get("aac_sha256")
                or parent.get("transaction_sha256") != hashes.get("audio_receipt")
                or parent.get("receipt_sha256") != sha256_json(original)
                or parent.get("effective_pcm") != original_pcm
                or child.get("binding_sha256") != sha256_json(recipe)
                or child.get("aac_sha256") != effective.get("parent_aac_sha256")
                or child.get("aac_sha256") != derivative.get("aac_sha256")
                or sha256_json(child) != effective.get("parent_receipt_sha256")
                or _obj(child.get("aac")).get("effective_pcm") != final_pcm
                or effective.get("candidate_sha256") != candidate_sha256
                or any(original_pcm.get(k) != final_pcm.get(k) for k in
                       ("sample_count","sample_rate","channels","channel_layout","start_sample","end_sample"))):
            _issue(issues, "MASTER_AUDIO_DERIVATION_MISMATCH", domain="PROGRAM")
        parent_effective = {"parent_receipt_sha256": sha256_json(original), "parent_aac_sha256": original.get("aac_sha256"),
                            "effective_pcm": original_pcm, "candidate_sha256": candidate_sha256}
    voice = _audio(audio, parent_effective, plan, candidate_sha256, issues, program_interval)
    if derivative_receipt is not None:
        voice.update(source_pcm=original_pcm, effective_pcm=final_pcm, gain_db=recipe.get("gain_db"),
                     master_aac_sha256=effective.get("parent_aac_sha256"))
    content_sync = _content_sync(report, plan, candidate_sha256, issues)
    mapping_view = _mapping(_obj(mapping), plan_digest, hashes.get("plan"), candidate_sha256, program_interval, issues)
    if isinstance(segment_sync, dict) and segment_sync.get("status") == "FAIL":
        _issue(issues, "SEGMENT_CONTENT_SYNC_FAILED", interval=program_interval, domain="PROGRAM")
    payload = {"schema_version": 1, "status": "BLOCKED" if issues else "COMPLETE", "issues": issues,
               "candidate_sha256": candidate_sha256, "plan_digest": plan_digest, "artifact_sha256": hashes,
               "program_seconds": program_interval, "candidate_video_clock": clock, "chunks": rows,
               "expected_frames": expected_total, "sum_decoded_frames": actual_cursor, "terminal_D": prefix,
               "audio_protection": voice, "content_sync": content_sync, "time_mapping": mapping_view,
               "tool_execution_coverage": {"scope": "supplied receipt and binding inspection", "rows": len(rows)},
               "reviewer_text_coverage": {"status": "NOT_RECORDED"}, "reviewer_visual_coverage": {"status": "NOT_RECORDED"},
               "reviewer_audio_coverage": {"status": "NOT_RECORDED"}, "human_coverage": {"status": "NOT_RECORDED"}}
    if isinstance(segment_sync, dict):
        payload["segment_content_sync"] = segment_sync
    return payload


def read_segment_content_sync(job, candidate_sha256, *, plan=None):
    """Verify the exact QA transaction for both full-render and chunked reviews."""
    root = Path(job).resolve()
    try:
        job_file = require_local(root, "job_manifest.json")
        director = _json(job_file.read_bytes()) if job_file.is_file() else {}
        stage = _obj(_obj(director.get("stages")).get("qa"))
        qa_file = require_local(root, "qa/automated.json")
        qa_raw = qa_file.read_bytes() if qa_file.is_file() else None
        qa = _json(qa_raw)
        stage_input = _obj(stage.get("input"))
        if plan is None:
            plan = _json(require_local(root, "MASTER_EDIT_PLAN.json").read_bytes())
        required = (_obj(plan.get("workflow")).get("content_profile") == "interview"
                    and (_obj(director.get("identity")).get("platform") == "local_test"
                         or str(director.get("source_url", "")).startswith("local://sha256/")))
        if not any("segment_sync_version" in row or "segment_content_sync" in row
                   for row in (qa, stage_input, _obj(stage.get("result")), _obj(qa.get("checks")))):
            return {**summarize_segment_sync_evidence(), "gate": "UNKNOWN", "required": required}
        expected = {"segment_sync_version": SEGMENT_SYNC_VERSION,
                    "review_sha256": candidate_sha256, "plan_hash": sha256_json(plan)}
        hashes = _obj(stage.get("output_hashes"))
        if (stage.get("status") != "DONE" or qa_raw is None
                or [h for name, h in hashes.items() if Path(name) == qa_file] != [sha256(qa_raw).hexdigest()]
                or stage.get("result") != qa
                or any(qa.get(k) != value or stage_input.get(k) != value for k, value in expected.items())):
            raise ValueError("unbound QA stage")
        receipt = validate_job_segment_sync(root, plan, candidate_sha256, qa["segment_content_sync"])
        for name, key in (("source_manifest_sha256","source_manifest_sha256"), ("plan_file_sha256","plan_sha256")):
            if qa.get(name) != receipt["binding"][key] or stage_input.get(name) != qa.get(name):
                raise ValueError("stale QA dependencies")
        if _obj(qa.get("checks")).get("segment_content_sync") != receipt["gate"]:
            raise ValueError("segment gate mismatch")
        return {**receipt, "qa_sha256": sha256(qa_raw).hexdigest(), "required": True}
    except (OSError, RuntimeError, TypeError, KeyError, AttributeError, ValueError, ZeroDivisionError):
        return {**summarize_segment_sync_evidence(), "gate": "UNKNOWN", "required": True,
                "error": "SEGMENT_CONTENT_SYNC_UNBOUND"}


def _registered_recording(source, source_bytes, plan, observed):
    """Identity between a registered local file and its Pool. No external clock inference.

    The segment QA reader has rehashed the Plan, source, candidate and registration.
    Never infer RAW from a general timebase.verified flag or a captured timecode.
    """
    clock = _obj(source.get("timebase"))
    binding = _obj(observed.get("binding"))
    file_sha = source.get("sha256")
    if (not _sha(file_sha) or file_sha != plan.get("source_hash")
            or source.get("source_url") != "local://sha256/" + file_sha
            or source.get("status") != "READY" or not source_bytes
            or any(k in source for k in ("mapping", "source_mapping", "capture_evidence",
                                         "capture_manifest", "embedded_audio", "clock_model"))
            or clock.get("kind") != "local_master" or clock.get("verified") is not True
            or clock.get("clock_model") or clock.get("capture_manifest_path")
            or _number(clock.get("offset_seconds", 0)) != 0
            or observed.get("gate") != "PASS" or not _sha(observed.get("qa_sha256"))
            or binding.get("source_sha256") != file_sha
            or binding.get("source_manifest_sha256") != sha256(source_bytes).hexdigest()
            or not source.get("media_path") or not plan.get("source")
            or Path(source["media_path"]).resolve() != Path(plan["source"]).resolve()):
        return source
    probe = _obj(source.get("probe"))
    rows = []
    for stream, key in (("video", "time_base"), ("audio", "audio_time_base")):
        if stream == "audio" and probe.get("has_audio") is not True:
            continue
        duration, base = _number(probe.get(stream + "_duration")), _number(probe.get(key))
        if not duration or duration <= 0 or not base or base <= 0:
            continue
        rows.append({"streams": [stream], "pool_in": 0, "pool_out": str(duration),
                     "raw_in": 0, "raw_out": str(duration), "raw_sha256": file_sha,
                     "raw_probe": probe, "time_transform": {"kind": "LINEAR", "rate": 1},
                     "raw_evidence": {"location": "qa/automated.json",
                                      "sha256": observed["qa_sha256"],
                                      "method": "registered local file SHA256 equality",
                                      "verified_scope": "identical file coordinates only, no remote clock or perception",
                                      "uncertainty_seconds": "0"}})
    return {**source, "mapping": rows} if rows else source


def read_sync_inventory(job, candidate_sha256, *, mapping=None, segment_sync=None, include_local_recording=False):
    """Read bounded existing JSON below a job directory and build its sync inventory."""
    root = Path(job).resolve()
    errors = []

    def read(relative, *, optional=False):
        name = str(relative).replace("\\", "/")
        path = PureWindowsPath(name)
        try:
            if path.drive or path.root or ".." in path.parts or path.suffix.lower() != ".json":
                raise ValueError("expected a relative job JSON path")
            target = require_local(root, name)
            if optional and not target.exists():
                return None
            return target.read_bytes()
        except (OSError, ValueError):
            _issue(errors, "JOB_JSON_MISSING_OR_UNSAFE:" + Path(name).name)
            return None

    def parse(raw, label):
        try:
            return _json(raw)
        except (TypeError, ValueError, UnicodeError):
            _issue(errors, "JOB_JSON_INVALID:" + label)
            return {}

    plan_bytes, manifest_bytes = read("MASTER_EDIT_PLAN.json"), read("cache/chunks/manifest.json")
    plan = parse(plan_bytes, "MASTER_EDIT_PLAN.json")
    manifest = parse(manifest_bytes, "manifest.json")
    report_bytes = read("qa/p0-assemble.json")
    report = parse(report_bytes, "p0-assemble.json")
    reads = {}
    for chunk in _list(manifest.get("chunks")):
        identifier = _obj(chunk).get("chunk_id")
        if isinstance(identifier, str) and re.fullmatch(r"CHUNK_\d{4,}", identifier):
            reference = _obj(chunk.get("certification")).get("path")
            canonical = f"cache/chunks/{identifier}/p0-certification.json"
            if not isinstance(reference, str) or reference.replace("\\", "/") != canonical:
                _issue(errors, "CHUNK_RECEIPT_PATH_MISSING_OR_UNSAFE", chunk=identifier)
            else:
                reads[identifier] = read(canonical)

    state = parse(read("STATE.json", optional=True), "STATE.json")
    preview = _obj(state.get("artifacts")).get("audio_preview")
    sound = None
    if isinstance(preview, str) and preview:
        sound = read(preview + ".audio-contract.json")
    else:
        effective = _obj(report.get("effective_audio"))
        wanted = effective.get("parent_receipt_sha256")
        owner = read("job_manifest.json", optional=True)
        if owner:
            prior_stage = _obj(_obj(parse(owner, "job_manifest.json").get("stages")).get("audio_master"))
            prior_input = _obj(prior_stage.get("input"))
            if prior_stage.get("status") == "DONE" and prior_input.get("normalization_contract") == 3:
                # The mux points at the derivative. Locate the source by its
                # exact registered receipt, then check both links below.
                wanted = prior_input.get("parent")
        matches = []
        try:
            chunks_dir = require_local(root, "cache/chunks")
            for path in sorted(chunks_dir.glob("global-audio-*.m4a.audio-contract.json")):
                raw = read(path.relative_to(root))
                receipt = _obj(parse(raw, path.name).get("receipt"))
                if receipt and sha256_json(receipt) == wanted:
                    matches.append(raw)
        except (OSError, ValueError):
            _issue(errors, "AUDIO_RECEIPT_DIRECTORY_UNSAFE")
        if len(matches) == 1:
            sound = matches[0]
        else:
            _issue(errors, "AUDIO_RECEIPT_HASH_MATCH_MISSING_OR_AMBIGUOUS")

    derivative = None
    parent_sound_obj = parse(sound, "audio") if sound else {}
    parent_receipt_obj = _obj(parent_sound_obj.get("receipt"))
    if sound and parent_receipt_obj.get("aac_sha256") != _obj(report.get("effective_audio")).get("parent_aac_sha256"):
        # Derivatives are addressed by their producer binding, never by the newest filename.
        director = parse(read("job_manifest.json"), "job_manifest.json")
        stage = _obj(_obj(director.get("stages")).get("audio_master"))
        stage_input = _obj(stage.get("input"))
        target = _obj(stage.get("result")).get("path")
        try:
            child = Path(target).resolve().relative_to(root)
            if (stage.get("status") != "DONE" or stage_input.get("normalization_contract") != 3
                    or not re.fullmatch(r"cache/audio/MASTER-[a-f0-9]{64}\.m4a", child.as_posix())):
                raise ValueError("unbound audio stage")
            derivative = read(child.as_posix()+".audio-contract.json")
            norm_bytes = read("qa/audio_normalization.json")
            if norm_bytes is None:
                _issue(errors, "MASTER_AUDIO_NORMALIZATION_REPORT_MISSING")
            elif derivative is not None:
                norm_report = parse(norm_bytes, "audio_normalization.json")
                deriv_obj = parse(derivative, "audio_derivative")
                deriv_binding = _obj(deriv_obj.get("binding"))
                deriv_receipt = _obj(deriv_obj.get("receipt"))
                deriv_parent = _obj(deriv_binding.get("parent"))
                parent_receipt_sha = sha256_json(parent_receipt_obj)
                out_loudness = _obj(norm_report.get("output"))
                in_loudness = _obj(norm_report.get("input"))
                measured = deriv_binding.get("measured")
                from dialogue_master import LIMITED, CORRECTED, verifies_limiter, expected_gain as target_gain
                limited = deriv_binding.get("version") in (LIMITED, CORRECTED)
                try:
                    out_i = float(out_loudness["input_i"])
                    out_tp = float(out_loudness["input_tp"])
                    in_i = float(in_loudness["input_i"])
                    gain_val = float(norm_report["gain_db"])
                    loudness_ok = (all(v == v and abs(v) != float("inf") for v in (out_i, out_tp, in_i, gain_val))
                                   and -16.0 <= out_i <= -12.0 and out_tp <= -1.0
                                   and -16.0 <= in_i + gain_val <= -12.0)
                    for probe_block in (in_loudness, out_loudness):
                        if "exit_code" in probe_block and (type(probe_block["exit_code"]) is not int or probe_block["exit_code"] != 0):
                            loudness_ok = False
                        if "argv" in probe_block and (not isinstance(probe_block["argv"], list) or not probe_block["argv"]
                                                      or not all(isinstance(arg, str) and arg for arg in probe_block["argv"])):
                            loudness_ok = False
                    if "input_tp" in in_loudness:
                        in_tp = float(in_loudness["input_tp"])
                        expected_gain = target_gain(in_i, in_tp, limited=limited)
                        if not (in_tp == in_tp and abs(in_tp) != float("inf") and abs(gain_val - expected_gain) <= 1e-9):
                            loudness_ok = False
                    if measured is not None:
                        measured_obj = _obj(measured)
                        m_i = float(measured_obj["input_i"])
                        m_tp = float(measured_obj["input_tp"])
                        in_tp = float(in_loudness["input_tp"])
                        expected_gain = target_gain(m_i, m_tp, limited=limited)
                        if (type(in_loudness.get("exit_code")) is not int or in_loudness.get("exit_code") != 0
                                or type(out_loudness.get("exit_code")) is not int or out_loudness.get("exit_code") != 0
                                or not all(v == v and abs(v) != float("inf") for v in (m_i, m_tp, in_tp))
                                or in_i != m_i or in_tp != m_tp
                                or abs(gain_val - expected_gain) > 1e-9):
                            loudness_ok = False
                except (KeyError, TypeError, ValueError):
                    loudness_ok = False
                stage_binding_ok = True
                if limited:
                    pcm = _obj(_obj(parent_receipt_obj.get("aac")).get("effective_pcm"))
                    stage_binding_ok = (verifies_limiter(deriv_binding, pcm.get("sample_count"))
                                        and norm_report.get("processing") == deriv_binding.get("version")
                                        and norm_report.get("filter") == deriv_binding.get("filter"))
                    if stage_binding_ok and deriv_binding.get("version") == CORRECTED:
                        probe = deriv_binding["retry_probe"]
                        path = "cache/audio/MASTER-" + probe["binding_sha256"] + ".m4a.audio-contract.json"
                        prior = parse(read(path), "first_audio_derivative")
                        first = _obj(prior.get("binding"))
                        receipt = _obj(prior.get("receipt"))
                        stage_binding_ok = (first.get("version") == LIMITED
                            and verifies_limiter(first, pcm.get("sample_count"))
                            and first.get("parent") == deriv_parent and first.get("measured") == measured
                            and first.get("source_sha256") == deriv_binding.get("source_sha256")
                            and sha256_json(first) == probe["binding_sha256"] == receipt.get("binding_sha256")
                            and sha256_json(receipt) == probe["receipt_sha256"] and receipt.get("status") == "PASS"
                            and prior.get("aac_sha256") == probe["aac_sha256"] == receipt.get("aac_sha256")
                            and norm_report.get("retry_probe") == probe and norm_report.get("post_gain_db") == 1)
                if deriv_binding.get("version") != CORRECTED and any(
                        k in norm_report for k in ("retry_probe", "post_gain_db")):
                    stage_binding_ok = False
                if not limited and ("processing" in norm_report or "filter" in norm_report):
                    stage_binding_ok = False
                if "output_hashes" in stage:
                    out_hashes = stage.get("output_hashes")
                    if not isinstance(out_hashes, dict):
                        stage_binding_ok = False
                    else:
                        norm_hashes = {}
                        for raw_key, digest in out_hashes.items():
                            try:
                                rel_key = Path(raw_key).resolve().relative_to(root).as_posix()
                            except (TypeError, ValueError, OSError):
                                rel_key = str(raw_key).replace("\\", "/")
                            norm_hashes[rel_key] = digest
                        if (norm_hashes.get(child.as_posix()) != deriv_receipt.get("aac_sha256")
                                or norm_hashes.get("qa/audio_normalization.json") != sha256(norm_bytes).hexdigest()):
                            stage_binding_ok = False
                if "evidence" in stage:
                    evidence_rows = stage.get("evidence")
                    if not isinstance(evidence_rows, list) or not evidence_rows or norm_report not in evidence_rows:
                        stage_binding_ok = False
                if (norm_report.get("normalization_contract") != 3
                        or stage_input.get("parent") != parent_receipt_sha
                        or deriv_parent.get("receipt_sha256") != parent_receipt_sha
                        or deriv_parent.get("transaction_sha256") != sha256(sound).hexdigest()
                        or norm_report.get("parent") != deriv_parent
                        or norm_report.get("gain_db") != deriv_binding.get("gain_db")
                        or norm_report.get("aac_sha256") != deriv_receipt.get("aac_sha256")
                        or norm_report.get("derivative_receipt_sha256") != sha256_json(deriv_receipt)
                        or norm_report.get("effective_pcm") != _obj(deriv_receipt.get("aac")).get("effective_pcm")
                        or not loudness_ok or not stage_binding_ok):
                    _issue(errors, "MASTER_AUDIO_NORMALIZATION_REPORT_MISMATCH")
        except (TypeError, ValueError, OSError):
            _issue(errors, "MASTER_AUDIO_STAGE_MISSING_OR_UNSAFE")
    candidate_bytes = read("qa/p0-candidate-certification.json")
    observed = read_segment_content_sync(root, candidate_sha256, plan=plan)
    if mapping is None and plan:
        source_bytes = read("source_manifest.json", optional=True)
        source = parse(source_bytes, "source_manifest.json")
        try:
            if include_local_recording:
                source = _registered_recording(source, source_bytes, plan, observed)
            plan_sha = sha256(plan_bytes).hexdigest()
            cert = parse(candidate_bytes, "candidate")
            clock = _clock(_obj(cert.get("video_clock")),candidate_sha256,cert.get("actual_decoded_frames"),require_grid=True,timing=manifest.get("timing_contract"))
            pcm = _obj(_obj(report.get("effective_audio")).get("effective_pcm"))
            segments = []
            probe = {"time_base": clock.get("time_base")}
            if clock["status"] == "RECORDED" and clock["grid_status"] == clock["end_status"] == "PASS":
                total = _number(_list(manifest.get("chunks"))[-1]["timeline_end"])
                for stream, base, end in (("video",_number(clock["time_base"]),clock["end_pts"]),
                                           ("audio",Fraction(1,pcm["sample_rate"]),pcm["end_sample"])):
                    # Identity is valid only inside the actually presented overlap.
                    if (stream=="video" and clock["first_pts"] != 0) or (stream=="audio" and pcm["start_sample"] != 0):
                        continue
                    limit = min(total,base*end)
                    if stream == "audio":
                        probe["audio_time_base"]=str(base)
                    segments.append({"stream":stream,"chunk_id":"program","master_in":0,"master_out":str(limit),
                        "program_in":0,"program_out":str(limit),"time_transform":{"kind":"LINEAR","rate":1},
                        "plan_sha256":plan_sha,"media_sha256":candidate_sha256,
                        "evidence":{"location":"qa/p0-candidate-certification.json","sha256":sha256(candidate_bytes).hexdigest(),
                                    "method":"presented clock overlap","verified_scope":"time coordinate only",
                                    "uncertainty_seconds":str(base/2)}})
            assets = {}
            from broll_sampling import projection
            for entity in plan.get("entities", []):
                if entity.get("type") != "BROLL" or "prepared_sampling" not in entity:
                    continue
                ref = entity["prepared_sampling"]
                data = read(ref["path"])
                if not data or sha256(data).hexdigest()!=ref["sha256"]:
                    raise ValueError("B-roll sampling receipt missing or changed")
                rate = rational_fps(manifest["timing_contract"]["fps"])
                assets[entity["source"]] = projection(entity,parse(data,"B-roll sampling"),rate,plan=plan)
            mapping = build_time_mapping(plan, source, legacy_linear=True, plan_sha256=plan_sha, assets=assets, read_retime=read,
                master={"sha256":candidate_sha256,"probe":probe,"segments":segments})
        except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError, RuntimeError):
            _issue(errors, "PROGRAM_MAPPING_BUILD_FAILED")
    if segment_sync is not None and segment_sync != observed:
        _issue(errors, "SEGMENT_CONTENT_SYNC_OVERRIDE_MISMATCH", domain="PROGRAM")
    if observed["required"] and observed["gate"] == "UNKNOWN":
        _issue(errors, observed.get("error", "SEGMENT_CONTENT_SYNC_MISSING_OR_UNKNOWN"), domain="PROGRAM")
    inventory = build_sync_inventory(plan_bytes, manifest_bytes, candidate_sha256=candidate_sha256,
                                     chunk_receipts=reads, candidate_receipt=candidate_bytes, derivative_receipt=derivative,
                                     assembled_receipt=read("qa/p0-assembled-certification.json"), assembly_report=report_bytes,
                                     audio_receipt=sound, mapping=mapping,
                                     concat_receipt=read("cache/chunks/p0-concat-certification.json"),
                                     segment_sync=observed)
    if observed.get("qa_sha256"):
        inventory["artifact_sha256"]["segment_qa"] = observed["qa_sha256"]
        if include_local_recording:
            inventory["artifact_sha256"]["source_manifest"] = observed["binding"]["source_manifest_sha256"]
    if errors:
        inventory["status"] = "BLOCKED"
        inventory["issues"].extend(errors)
    return inventory



def trace_job_time(job, points, *, from_domain, to_domain, stream="both", asset_hash=None):
    """Read-only coordinates for the currently registered, measured chunk candidate."""
    from chunk_cache import digest_file
    from director_job_lock import lock
    from time_mapping import query_time_mapping
    from video_workflow import sha256_json, require_no_pending_patch_recovery

    if (from_domain == to_domain or stream not in ("both", "video", "audio")
            or not 1 <= len(points) <= 128 or any(_number(p) is None or _number(p) < 0 for p in points)):
        raise ValueError("Expected 1..128 nonnegative seconds and two different time domains")
    root = Path(job).resolve()
    with lock(root, create=False):
        require_no_pending_patch_recovery(root)
        manifest = _json(require_local(root, "job_manifest.json").read_bytes())
        review = _obj(manifest.get("review"))
        media = require_local(root, "REVIEW_MASTER.mp4")
        state = _json(require_local(root, "STATE.json").read_bytes())
        plan = require_local(root, "MASTER_EDIT_PLAN.json").read_bytes()
        plan_hash = sha256_json(_json(plan))
        if (state.get("dirty_scopes") != [] or not _sha(review.get("sha256"))
                or not review.get("path") or (root / review["path"]).resolve() != media
                or review.get("plan_hash") != plan_hash or digest_file(media) != review["sha256"]):
            raise ValueError("TRACE_BLOCKED: no clean, current REVIEW and Plan binding")
        cert = _json(require_local(root, "qa/p0-candidate-certification.json").read_bytes())
        key = _obj(cert.get("key"))
        binding = _obj(key.get("binding"))
        if (cert.get("status") != "PASS" or key.get("output_sha256") != review["sha256"]
                or binding.get("plan_hash") != plan_hash or binding.get("render_mode") != "CHUNK_CACHE"):
            raise ValueError("TRACE_BLOCKED: registered chunk candidate certificate required")
        inventory = read_sync_inventory(root, review["sha256"], include_local_recording=True)
        if (inventory["status"] != "COMPLETE" or inventory["plan_digest"] != plan_hash
                or inventory["artifact_sha256"]["plan"] != sha256(plan).hexdigest()):
            raise ValueError("TRACE_BLOCKED: incomplete or stale sync inventory " +
                             str([row["code"] for row in inventory["issues"][:5]]))
        graph = inventory["time_mapping"]
        streams = ("video", "audio") if stream == "both" else (stream,)
        rows = [query_time_mapping(graph, at, from_domain=from_domain, to_domain=to_domain,
                                   stream=name, asset_hash=asset_hash)
                for at in points for name in streams]
        return {"candidate_sha256": review["sha256"], "plan_hash": plan_hash,
                "plan_sha256": inventory["artifact_sha256"]["plan"], "mapping_status": graph["status"],
                "scope": "Recorded time coordinates only. Unmeasured timestamps, speech and lip sync remain unknown.",
                "queries": rows}
