"""Build and inspect the declared timeline and separately referenced evidence.

Seconds and time bases are serialized as rational strings. No files are opened.
Evidence entries identify caller-supplied records, without authenticating them.
"""

from fractions import Fraction
from hashlib import sha256
import json
import re
from t04_contract import PICTURE_EFFECTS, primary_clock_issue, picture_clock_issue


STREAMS = ("video", "audio")
EPSILON = Fraction(1, 1_000_000)
OVERLAY_KEYS = {"x", "y", "width", "height", "opacity", "blend"}


def _hash(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) else None


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")).hexdigest()


def _number(value):
    if isinstance(value, dict):
        n, d = value["num"], value["den"]
        if type(n) is not int or type(d) is not int:
            raise ValueError("rational components must be integers")
        return Fraction(n, d)
    return Fraction(str(value))


def _optional_number(value):
    try:
        return _number(value)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def _interval(start, end):
    left, right = _optional_number(start), _optional_number(end)
    return (left, right) if left is not None and right is not None and 0 <= left < right else None


def _placement(row):
    start = row.get("start", row.get("start_sec", row.get("timeline_start")))
    end = row.get("end", row.get("end_sec", row.get("timeline_end")))
    duration = row.get("duration", row.get("target_sec"))
    if end is None and start is not None and duration is not None:
        end = _number(start) + _number(duration)
    return _interval(start, end)


def _endpoint(domain, asset, stream, interval):
    probe = asset.get("probe") or {}
    raw = next((row for row in probe.get("streams", []) if row.get("codec_type") == stream), {})
    base = _optional_number(raw.get("time_base", probe.get("time_base") if stream == "video"
                                    else probe.get("audio_time_base")))
    return {"domain": domain, "sha256": _hash(asset.get("sha256")), "stream": stream,
            "stream_index": raw.get("index"), "unit": "second",
            "time_base": str(base) if base is not None and base > 0 else None,
            "interval": [str(bound) for bound in interval] if interval else None}


def _default_transform(row, configured):
    return row.get("time_transform", {"kind": "LINEAR", "rate": 1} if configured else {})


def _edge(identifier, output, parent, transform, evidence, *, scope="plan",
          uncertainty=None, reason=None, legacy=False):
    transform = transform if isinstance(transform, dict) else {}
    kind = transform.get("kind")
    rate = _optional_number(transform.get("rate"))
    frame_duration = _optional_number(transform.get("frame_duration_sec"))
    output_range = output["interval"]
    parent_range = parent["interval"]
    if reason is None:
        if not (output_range and parent_range and output["sha256"] and parent["sha256"]):
            reason = "missing endpoint interval or asset identity"
        elif kind in ("LINEAR", "SPEED") and rate is not None and rate > 0:
            output_length = _number(output_range[1]) - _number(output_range[0])
            parent_length = _number(parent_range[1]) - _number(parent_range[0])
            if abs(rate * output_length - parent_length) > (EPSILON if legacy else 0):
                reason = "declared rate does not fit both intervals"
        elif (kind == "FREEZE" and output["stream"] == "video" and frame_duration is not None
              and frame_duration > 0 and _number(parent_range[1]) - _number(parent_range[0]) == frame_duration):
            pass
        else:
            reason = "missing or unsupported transform"
    return {"id": identifier, "output": output, "parent": parent,
            "transform": {"kind": kind or "UNKNOWN", "rate": str(rate) if rate is not None else None,
                          "frame_duration_sec": str(frame_duration) if frame_duration is not None else None},
            "evidence": evidence, "coverage": output_range, "evidence_scope": scope,
            "uncertainty_seconds": uncertainty, "status": "UNKNOWN" if reason else
            ("DECLARED" if scope == "plan" else "EVIDENCE_REFERENCED"), "reason": reason}


def _reference(row):
    if not isinstance(row, dict):
        return None, None
    uncertainty = _optional_number(row.get("uncertainty_seconds"))
    if (not _hash(row.get("sha256")) or not row.get("location") or not row.get("method")
            or not row.get("verified_scope") or uncertainty is None or uncertainty < 0):
        return None, None
    return {key: row[key] for key in ("sha256", "location", "method", "verified_scope")}, str(uncertainty)


def _raw_edges(source_manifest, capture, pool_edges, raw_edges, retimed):
    local = source_manifest.get("mapping", [])
    rows = capture.get("source_mapping", []) or local
    timebase = source_manifest.get("timebase") or {}
    for index, row in enumerate(rows):
        pool = _interval(row.get("pool_in", row.get("source_pool_in_sec")),
                         row.get("pool_out", row.get("source_pool_out_sec")))
        raw = _interval(row.get("raw_in", row.get("input_in_sec")),
                        row.get("raw_out", row.get("input_out_sec")))
        asset = {"sha256": row.get("raw_sha256", row.get("input_sha256")),
                 "probe": row.get("raw_probe", row.get("input_probe"))}
        evidence, uncertainty = _reference(row.get("raw_evidence"))
        speed = "retime_receipt" in row or row.get("audio_treatment") == "tempo_adjusted"
        proof = retimed.get(row.get("asset_id")) if speed and rows is local else None
        if proof:
            asset["probe"] = {"streams": [
                {"codec_type": "video", "index": proof["video_stream"], "time_base": proof["video_time_base"]},
                {"codec_type": "audio", "index": proof["raw_audio"]["stream_index"],
                 "time_base": proof["raw_audio"]["time_base"]}]}
            evidence = {"sha256": row["retime_receipt"]["sha256"], "location": row["retime_receipt"]["path"],
                        "method": proof["version"], "verified_scope": "encoder input PTS and effective PCM interval"}
            uncertainty = proof["video_time_base"]
        for stream in row.get("streams", STREAMS):
            if stream not in STREAMS:
                continue
            reason = None if evidence else "missing scoped raw-to-pool evidence"
            if row.get("audio_treatment") not in (None, "preserved_source") and stream == "audio":
                reason = "pool audio is not a direct recording parent"
            if speed:
                if not proof:
                    reason = "missing verified pool retime receipt"
                elif stream == "audio":
                    reason = "tempo adjustment has no verified per-sample content map"
            output = _endpoint("POOL", source_manifest, stream, pool)
            parent = _endpoint("RAW", asset, stream, raw)
            edge = _edge(str(index), output, parent, row.get("time_transform"), evidence,
                         scope="raw_to_pool", uncertainty=uncertainty, reason=reason)
            if proof and stream == "video" and edge["status"] != "UNKNOWN":
                edge["transform"] = {"kind": "FRAME_SELECTION", "effect": "speed", "rate": proof["rate"],
                                     "source_pts": proof["source_pts"], "fps": str(proof["grid"]["fps"]),
                                     "source_start_pts": 0}
            if proof and stream == "audio":
                edge.update(uncertainty_seconds=None, effective_pcm=proof["output"]["pcm"],
                            evidence_scope="tempo ratio and clip PCM extent only")
            pool_edges.append(edge)
            clock = row.get("source_clock") or {}
            clock_evidence, clock_uncertainty = _reference(clock.get("evidence"))
            model_flags = (clock.get("kind"), clock.get("clock_model"), row.get("clock_model"),
                           capture.get("clock_model"), timebase.get("clock_model"))
            exact = ("NOT_FRAME_MAPPING" not in model_flags and clock.get("kind") == "FRAME_MAPPING"
                     and clock.get("verified_frame_mapping") is True and clock_evidence is not None)
            raw_range = _interval(clock.get("raw_in"), clock.get("raw_out")) if exact else raw
            source_range = _interval(clock.get("source_in"), clock.get("source_out")) if exact else None
            raw_edges.append(_edge(str(index), _endpoint("RAW", asset, stream, raw_range),
                                   _endpoint("SOURCE", clock, stream, source_range), clock.get("time_transform"),
                                   clock_evidence, scope="source_to_raw", uncertainty=clock_uncertainty,
                                   reason=None if exact else "source clock has no frame mapping"))


def build_time_mapping(plan, source_manifest, *, master=None, assets=None, capture_manifest=None,
                       legacy_linear=False, plan_sha256=None, read_retime=None):
    """Return JSON-ready edges directed from Master toward Source.

    `assets` is keyed by the existing Plan entity's `source` path. Asset and
    master probe records may contain ffprobe `streams` and stream time bases.
    Master `segments` declare each stream, chunk_id, master_in/out, program_in/out,
    time_transform and an evidence reference. Each reference requires location,
    sha256, method, verified_scope and uncertainty_seconds.

    Plan segments can declare time_transform globally or keyed by video/audio.
    A TRANSITION entity supplies two source parents, each with in_sec/out_sec and
    time_transform. LINEAR/SPEED use a positive rational rate. FREEZE declares
    the source's single-frame duration. Legacy linear mode asserts that the
    caller selected an existing ordinary trim backend for otherwise plain rows.
    """
    master = master or {}
    assets = assets or {}
    digest = _digest(plan)
    if plan_sha256 is not None and not _hash(plan_sha256):
        raise ValueError("invalid Plan file SHA256")
    plan_ref = {"sha256": plan_sha256 or digest, "method": "plan_declaration"}
    program = {"sha256": plan_sha256 or digest, "probe": {"time_base": "1", "audio_time_base": "1"}}
    pool_identity = _hash(source_manifest.get("sha256"))
    pool_error = None if pool_identity and plan.get("source_hash") == pool_identity else "Plan/pool identity mismatch"
    edges = {domain: [] for domain in ("MASTER", "PROGRAM", "POOL", "RAW")}
    retimed = {}
    if read_retime is not None and not pool_error:
        from pool_retime import verify
        retimed = verify(plan, source_manifest, read_retime)
    _raw_edges(source_manifest, capture_manifest or {}, edges["POOL"], edges["RAW"], retimed)
    primary = [row for row in plan.get("segments", []) if row.get("layer", "primary") == "primary"
               and str(row.get("decision", row.get("edit_decision", "KEEP"))).upper() == "KEEP"]
    primary.sort(key=lambda row: (_number(row["program_in_sec"]), row.get("order", 0)))
    cursor = Fraction(0)
    for index, row in enumerate(primary):
        spec = row.get("spec") or {}
        trim = _interval(spec.get("in_sec"), spec.get("out_sec"))
        start = _number(row["program_in_sec"])
        duration = _number(row["target_sec"])
        window = _interval(start, start + duration)
        if not window or abs(start - cursor) > EPSILON:
            raise ValueError("invalid absolute Program boundaries")
        if index + 1 < len(primary):
            next_start = _number(primary[index + 1]["program_in_sec"])
            if abs(next_start - window[1]) <= EPSILON:
                window = _interval(start, next_start)
                if not window:
                    raise ValueError("non-positive Program interval")
        cursor = window[1]
        protected = [_interval(*bounds) for bounds in row.get("protect", [])]
        if any(bounds is None or trim is None or any(bounds[0] < cut < bounds[1] for cut in trim)
               for bounds in protected):
            raise ValueError("Plan cut invades a protected interval")
        for stream in STREAMS:
            transform = _default_transform(row, legacy_linear)
            if isinstance(transform, dict) and any(key in transform for key in STREAMS):
                transform = transform.get(stream)
            reason = pool_error or primary_clock_issue(row)
            if stream == "audio" and (source_manifest.get("probe") or {}).get("has_audio") is False:
                reason = "registered Pool has no audio stream"
            edge = _edge(row.get("id"), _endpoint("PROGRAM", program, stream, window),
                         _endpoint("POOL", source_manifest, stream, trim), transform,
                         {**plan_ref, "location": "segments/" + str(row.get("id"))},
                         reason=reason, legacy=legacy_linear and "time_transform" not in row)
            edge["role"] = "primary"
            if stream == "audio":
                edge["protected_pool_intervals"] = [[str(time) for time in bounds] for bounds in protected]
            edges["PROGRAM"].append(edge)

    exclusions = []
    for row in plan.get("entities", []):
        role = row.get("type")
        if role not in {"BROLL", "TRANSITION"}:
            continue
        window = _placement(row)
        if (role == "BROLL" and "prepared_sampling" in row and assets.get(row.get("source"), {}).get("fps")
                and "start" in row and "end" in row):
            from broll_sampling import _time
            rate = _number(assets[row["source"]]["fps"])
            window = _interval(_time(row["start"],rate), _time(row["end"],rate))
        if not window or window[1] > cursor:
            raise ValueError("visual entity outside Program")
        output = _endpoint("PROGRAM", program, "video", window)
        exclusions.append({"id": row.get("id"), "interval": output["interval"], "reason": role})
        prepared = assets.get(row.get("source"), {})
        issue = picture_clock_issue(row) if role == "BROLL" else None
        primary_join = "primary_join" in row or "primary_join" in prepared
        if primary_join:
            from broll_sampling import verify_primary_join
            try:
                verify_primary_join(plan, row, prepared, _number(prepared["fps"]))
                issue = issue or pool_error
            except (KeyError, TypeError, IndexError, ValueError, ZeroDivisionError):
                issue = "unverified primary join"
        if role == "BROLL" and row.get("effect") and prepared.get("effect") != row["effect"]:
            issue = "requested effect does not match the prepared picture"
        if issue:
            edge = _edge(row.get("id"), output, _endpoint("SOURCE", {}, "video", None),
                         {}, plan_ref, reason=issue)
            edge["role"] = role
            edges["PROGRAM"].append(edge)
            continue
        if role == "BROLL" and "prepared_sampling" in row and prepared.get("effect"):
            effect = prepared["effect"]
            effect_parents = prepared.get("parents") or []
            expected_parent_count = 2 if effect == "dissolve" else 1
            valid_parent_count = effect in PICTURE_EFFECTS and len(effect_parents) == expected_parent_count
            if not effect_parents:
                edge = _edge(row.get("id"), output, _endpoint("SOURCE", {}, "video", None), {}, row["prepared_sampling"],
                             reason="prepared effect missing parent metadata")
                edge["role"] = "TRANSITION" if effect == "dissolve" else "BROLL"
                edges["PROGRAM"].append(edge)
                continue
            for index, asset in enumerate(effect_parents):
                parent = _endpoint("POOL" if primary_join else "SOURCE", asset, "video",
                                   _interval(*asset["source_range"]))
                edge = _edge(row.get("id"), output, parent, {}, row["prepared_sampling"])
                edge["role"] = "TRANSITION" if effect == "dissolve" else "BROLL"
                selected_pts = asset.get("selected_pts") or []
                freeze_ok = effect != "freeze" or (bool(selected_pts) and len(set(selected_pts)) == 1)
                if (valid_parent_count and freeze_ok and parent["sha256"] and parent["time_base"]
                        and parent["interval"] and not OVERLAY_KEYS.intersection(row)
                        and len(selected_pts) == (window[1]-window[0])*_number(asset["fps"])):
                    edge.update(status="EVIDENCE_REFERENCED", reason=None,
                                evidence_scope="prepared picture selection only", uncertainty_seconds=parent["time_base"],
                                evidence={**row["prepared_sampling"], "prepared_sha256":asset["prepared_sha256"]},
                                transform={"kind":"FRAME_SELECTION","effect":effect,"input_index":index,
                                           "fps":asset["fps"],"source_pts":selected_pts,
                                           "source_start_pts":asset["source_start_pts"]})
                elif not valid_parent_count:
                    edge.update(status="UNKNOWN", reason="prepared effect parent count mismatch")
                elif not freeze_ok:
                    edge.update(status="UNKNOWN", reason="prepared freeze must map every output frame to one source PTS")
                edges["PROGRAM"].append(edge)
            continue
        parents = row.get("parents", []) if role == "TRANSITION" else [row]
        if role == "TRANSITION" and len(parents) != 2:
            parents = [{}]
        for parent in parents:
            asset = assets.get(parent.get("source"), {})
            trim = _interval(parent.get("in_sec"), parent.get("out_sec"))
            recipe = legacy_linear and role == "BROLL" and not OVERLAY_KEYS.intersection(row)
            if recipe and trim is None and "in_sec" not in parent and "out_sec" not in parent:
                trim = (Fraction(0), window[1] - window[0])
            edge = _edge(row.get("id"), output, _endpoint("SOURCE", asset, "video", trim),
                         _default_transform(parent, recipe),
                         {**plan_ref, "location": "entities/" + str(row.get("id"))},
                         reason="unsupported compositing" if role == "BROLL" and OVERLAY_KEYS.intersection(row) else None)
            edge["role"] = role
            if role == "BROLL" and "prepared_sampling" in parent:
                if not asset.get("selected_pts"):
                    edge.update(status="UNKNOWN",reason="missing prepared B-roll observation")
                elif edge["status"] != "UNKNOWN":
                    edge["parent"]["interval"] = asset["source_range"]
                    edge["transform"] = {"kind":"FRAME_SELECTION","fps":asset["fps"],
                                         "source_pts":asset["selected_pts"],"source_start_pts":asset["source_start_pts"]}
                    edge["evidence"] = {**parent["prepared_sampling"],"prepared_sha256":asset["prepared_sha256"]}
                    edge.update(evidence_scope="prepared picture selection only",status="EVIDENCE_REFERENCED",
                                uncertainty_seconds=edge["parent"]["time_base"])
            edges["PROGRAM"].append(edge)

    from t05_audio_contract import pool_mix_binding, timed_inputs
    embedded = pool_mix_binding(plan, source_manifest)
    prepared = {r["id"]: r for r in embedded["inputs"]} if embedded else {}
    for ident, row in timed_inputs(plan).items():
        if row.get("gain", row.get("volume")) == 0:
            continue
        if embedded:
            # Speech was mixed before transcription. A cut moves the primary
            # Pool window, never the already rendered speech relative to it.
            record = prepared[ident]
            span = tuple(Fraction(v, 48000) for v in record["program_samples"])
            asset = {"sha256": record["sha256"], "probe": {"audio_time_base": "1/48000"}}
            edge = _edge(ident, _endpoint("POOL", source_manifest, "audio", span),
                         _endpoint("SOURCE", asset, "audio", (Fraction(0), span[1]-span[0])),
                         {"kind": "LINEAR", "rate": 1}, {"sha256": plan["embedded_audio_sha256"],
                         "location": "source_manifest.json/embedded_audio", "method": embedded["version"]},
                         scope="prepared audio placement only", uncertainty="1/48000", reason=pool_error)
            edge["role"] = "embedded_audio"
            edges["POOL"].append(edge)
            continue
        window = _placement({"start": 0, "end": cursor, **row})
        if not window or window[1] > cursor:
            raise ValueError("audio track outside Program")
        asset = assets.get(row.get("path") or row.get("source"), {"sha256": row.get("sha256")})
        start = _number(row.get("in_sec", 0))
        trim = _interval(start, start + window[1] - window[0])
        conflict = row.get("sha256") and asset.get("sha256") != row["sha256"]
        edge = _edge(ident, _endpoint("PROGRAM", program, "audio", window),
                     _endpoint("SOURCE", asset, "audio", trim), _default_transform(row, legacy_linear),
                     {**plan_ref, "location": "timed_audio/" + ident},
                     reason="Plan/audio asset hash mismatch" if conflict else None)
        edge["role"] = "audio_track"
        edges["PROGRAM"].append(edge)

    for row in master.get("segments", []):
        stream = row.get("stream")
        if stream not in STREAMS:
            raise ValueError("invalid Master stream")
        output = _endpoint("MASTER", master, stream, _interval(row.get("master_in"), row.get("master_out")))
        parent = _endpoint("PROGRAM", program, stream, _interval(row.get("program_in"), row.get("program_out")))
        evidence, uncertainty = _reference(row.get("evidence"))
        reason = None
        if not evidence or not output["time_base"]:
            reason = "missing scoped Master clock evidence or stream time base"
        elif not parent["interval"] or _number(parent["interval"][1]) > cursor:
            reason = "Master binding outside current Program"
        elif row.get("plan_sha256") != program["sha256"] or row.get("media_sha256") != output["sha256"]:
            reason = "Master binding does not match current Plan/media"
        edges["MASTER"].append(_edge(row.get("chunk_id"), output, parent, row.get("time_transform"), evidence,
                                     scope="program_to_master", uncertainty=uncertainty, reason=reason))

    return {"schema_version": 1, "plan_digest": digest, "plan_sha256": plan_sha256,
            "master_sha256": _hash(master.get("sha256")), "pool_sha256": pool_identity,
            "program_interval": ["0", str(cursor)], "lipsync_exclusions": exclusions, "edges": edges}


def review_segments(plan):
    """One primary placement projection for initial and delta review."""
    rows = []
    pending = any(e.get("type") == "TRANSITION" or
                  (e.get("type") == "BROLL" and picture_clock_issue(e))
                  for e in (plan or {}).get("entities", []))
    for s in (plan or {}).get("segments", []):
        if str(s.get("decision", s.get("edit_decision", "KEEP"))).upper() != "KEEP" or s.get("layer","primary") != "primary":
            continue
        start = _number(s["program_in_sec"])
        stop = start + _number(s["target_sec"])
        placement = {"id":s["id"],"start":float(start),"end":float(stop),
                     "source_range":s.get("spec"),"capture_id":s.get("capture_id")}
        if "time_transform" in s:
            placement["time_transform"] = s["time_transform"]
        if pending or primary_clock_issue(s):
            placement["unsupported_clock"] = True
        rows.append(placement)
    return rows


def review_mapping_status(segments, duration):
    """Validate geometry without treating declarations as rendered evidence."""
    cursor = Fraction(0)
    status = "PASS"
    for row in segments:
        if row.get("unsupported_clock") or primary_clock_issue({**row, "spec": row.get("source_range")}):
            status = "UNKNOWN"
        start, stop = _number(row["start"]), _number(row["end"])
        spec = row["source_range"]
        left, right = _number(spec["in_sec"]), _number(spec["out_sec"])
        if min(start,left)<0 or not start<stop or not left<right or abs(start-cursor)>EPSILON:
            raise ValueError("invalid review segment boundaries")
        transform = row.get("time_transform")
        if "time_transform" not in row:
            if abs(stop-start-(right-left))>EPSILON:
                raise ValueError("non-unit review segment requires a declared transform")
        else:
            # A Plan can describe a non-unit clock, but the cut renderer does
            # not attest the actual speed/freeze or an omitted stream.
            for stream in STREAMS:
                declared = transform
                if isinstance(transform,dict) and any(k in transform for k in STREAMS):
                    declared = transform.get(stream)
                if (not isinstance(declared,dict) or declared.get("kind")!="LINEAR"
                        or _optional_number(declared.get("rate"))!=1):
                    status = "UNKNOWN"
                elif abs(stop-start-(right-left))>EPSILON:
                    raise ValueError("linear transform disagrees with interval lengths")
        cursor = stop
    if segments and abs(cursor-_number(duration))>Fraction(1,10):
        raise ValueError("source mapping end mismatch")
    return status


def primary_audio_under_broll(mapping, plan, plan_sha256, master_sha256):
    """Allow local ASR excerpts across picture inserts only on a single 1:1 sound path.

    This proves the declared clock to the local pool, never a picture match,
    a remote source mapping, speaker identity or perceptual lip sync.
    """
    def span(record):
        return tuple(_number(v) for v in record["interval"])

    def sound_edges(domain):
        rows = mapping["edges"][domain]
        if any(e["output"]["stream"] not in STREAMS or
               e["output"]["stream"] != e["parent"]["stream"] for e in rows):
            raise ValueError("unidentified stream")
        return [e for e in rows if e["output"]["stream"] == "audio"]

    def linear(row, output_span, parent_span, source, target):
        child, parent, tr = row["output"], row["parent"], row["transform"]
        return ((child["domain"],child["sha256"]) == source
                and (parent["domain"],parent["sha256"]) == target
                and all(end["unit"] == "second" and _number(end["time_base"]) > 0
                        for end in (child,parent))
                and span(child) == output_span and span(parent) == parent_span
                and tuple(map(_number,row["coverage"])) == output_span
                and tr["kind"] == "LINEAR" and _number(tr["rate"]) == 1)

    try:
        pool = plan["source_hash"]
        if (not all(_hash(h) for h in (master_sha256,plan_sha256,pool))
                or mapping["master_sha256"] != master_sha256 or mapping["pool_sha256"] != pool
                or mapping["plan_sha256"] != plan_sha256 or mapping["plan_digest"] != _digest(plan)):
            return False
        exclusions = mapping["lipsync_exclusions"]
        if (not exclusions or any(row["reason"] != "BROLL" for row in exclusions)
                or any(e["type"] not in {"BROLL", "SUBTITLE"} for e in plan["entities"])):
            return False
        inserts = {e["id"]: e for e in plan["entities"] if e["type"]=="BROLL"}
        if (len(inserts) != sum(e["type"]=="BROLL" for e in plan["entities"])
                or len(inserts) != len(exclusions) or {e["id"] for e in exclusions} != set(inserts)):
            return False
        master, = sound_edges("MASTER")
        program = ("PROGRAM",plan_sha256)
        whole = tuple(map(_number,mapping["program_interval"]))
        reference,_ = _reference({**master["evidence"],"uncertainty_seconds":master["uncertainty_seconds"]})
        if (not reference or master["status"] != "EVIDENCE_REFERENCED"
                or master["evidence_scope"] != "program_to_master"
                or not linear(master,whole,whole,("MASTER",master_sha256),program)):
            return False
        visuals=[e for e in mapping["edges"]["PROGRAM"]
                 if e["output"]["stream"]=="video" and e.get("role") != "primary"]
        if len(visuals)!=len(exclusions):
            return False
        for exclusion in exclusions:
            row=inserts[exclusion["id"]]
            picture, = [v for v in visuals if v["id"]==row["id"]]
            interval=_placement(row)
            if "prepared_sampling" in row:
                from broll_sampling import _time
                fps=_number(picture["transform"]["fps"])
                if fps <= 0:
                    return False
                interval=_interval(_time(row["start"],fps),_time(row["end"],fps))
            if (picture["role"]!="BROLL" or picture["output"]["domain"]!="PROGRAM"
                    or picture["output"]["sha256"]!=plan_sha256 or not interval
                    or not (whole[0] <= interval[0] < interval[1] <= whole[1])
                    or span(exclusion)!=interval or span(picture["output"])!=interval
                    or tuple(map(_number,picture["coverage"]))!=interval):
                return False
        audio = sound_edges("PROGRAM")
        keeps = [s for s in plan["segments"] if s["decision"]=="KEEP"]
        if not audio or len(audio) != len(keeps):
            return False
        cursor = Fraction(0)
        for edge, keep in zip(audio,keeps):
            source = tuple(_number(keep["spec"][key]) for key in ("in_sec","out_sec"))
            stop = cursor + source[1] - source[0]
            if (edge["role"] != "primary" or edge["status"] != "DECLARED"
                    or edge["evidence"]["sha256"] != plan_sha256 or edge["evidence_scope"] != "plan"
                    or edge["id"] != keep["id"] or stop <= cursor or source[0] < 0
                    or _number(keep["program_in_sec"]) != cursor
                    or not linear(edge,(cursor,stop),source,program,("POOL",pool))):
                return False
            cursor = stop
        return whole == (0,cursor)
    except (AttributeError,KeyError,TypeError,ValueError,IndexError,ZeroDivisionError,OverflowError):
        return False


def _matches(endpoint, stream, time, asset_hash):
    interval = endpoint["interval"]
    return (endpoint["stream"] == stream and interval is not None
            and (asset_hash is None or endpoint["sha256"] == asset_hash)
            and _number(interval[0]) <= time < _number(interval[1]))


def _follow(mapping, domain, stream, time, asset_hash=None):
    if domain == "SOURCE":
        return []
    candidates = [edge for edge in mapping["edges"][domain] if _matches(edge["output"], stream, time, asset_hash)]
    if domain == "PROGRAM":
        visual = [edge for edge in candidates if edge["role"] in {"BROLL", "TRANSITION"}]
        if visual:
            candidates = visual
        multi = (stream == "audio" and sum(edge["role"] == "primary" for edge in candidates) <= 1) or (
                     len(candidates) == 2 and all(edge["role"] == "TRANSITION" for edge in candidates)
                     and candidates[0]["id"] == candidates[1]["id"])
    elif domain == "POOL" and stream == "audio":
        multi = sum(edge.get("role") != "embedded_audio" for edge in candidates) <= 1
    else:
        multi = False
    if not candidates or (len(candidates) > 1 and not multi):
        return [{"domain": domain, "status": "UNKNOWN", "parent_time_seconds": None,
                 "reason": "overlapping declarations" if candidates else "no scoped mapping for this interval"}]
    result = []
    for edge in candidates:
        trace = {**edge, "parent_time_seconds": None, "parent_ticks": None, "upstream": []}
        if edge["status"] != "UNKNOWN":
            parent, transform = edge["parent"], edge["transform"]
            mapped = _number(parent["interval"][0])
            if transform["kind"] == "FRAME_SELECTION":
                index = int((time-_number(edge["output"]["interval"][0]))*_number(transform["fps"]))
                if not 0 <= index < len(transform["source_pts"]):
                    trace.update(status="UNKNOWN", reason="frame selection index out of bounds")
                    result.append(trace)
                    continue
                mapped = (transform["source_pts"][index]-transform["source_start_pts"])*_number(parent["time_base"])
                if transform.get("effect") == "dissolve":
                    weight = Fraction(index+1, len(transform["source_pts"])+1)
                    trace["blend_weight"] = str(weight if transform["input_index"] else 1-weight)
            elif transform["kind"] != "FREEZE":
                mapped += (time - _number(edge["output"]["interval"][0])) * _number(transform["rate"])
            if _matches(parent, stream, mapped, None):
                trace["parent_time_seconds"] = str(mapped)
                if parent["time_base"] is not None:
                    trace["parent_ticks"] = str(mapped / _number(parent["time_base"]))
                    if transform["kind"] == "FRAME_SELECTION":
                        trace["source_pts"] = transform["source_pts"][index]
                trace["upstream"] = _follow(mapping, parent["domain"], stream, mapped, parent["sha256"])
            else:
                trace.update(status="UNKNOWN", reason="mapped coordinate outside parent interval")
        result.append(trace)
    return result


def trace_master_time(mapping, master_time, *, domain="MASTER"):
    """Return independent stream traces for rational seconds on the chosen axis.

    Use domain='PROGRAM' for a Plan-only query. Rational ticks indicate a clock
    coordinate, with actual decoded-frame/sample selection outside this API.
    """
    if domain not in ("MASTER", "PROGRAM"):
        raise ValueError("trace domain must be MASTER or PROGRAM")
    seconds = _number(master_time)
    return {"domain": domain, "time_seconds": str(seconds), "plan_digest": mapping["plan_digest"],
            "plan_sha256": mapping["plan_sha256"], "master_sha256": mapping["master_sha256"],
            **{stream: _follow(mapping, domain, stream, seconds) for stream in STREAMS}}


DOMAIN_ORDER = ("MASTER", "PROGRAM", "POOL", "RAW", "SOURCE")


def _query_evidence(edge):
    # Do not copy private locations, complete PTS arrays or a transcript into a CLI result.
    proof = edge.get("evidence") or {}
    return {"evidence_scope": edge.get("evidence_scope"),
            "evidence_sha256": _hash(proof.get("sha256")),
            "uncertainty_seconds": edge.get("uncertainty_seconds"),
            "parent_sha256": edge["parent"]["sha256"],
            "parent_interval": edge["parent"]["interval"],
            "parent_time_base": edge["parent"]["time_base"],
            "output_interval": edge["output"]["interval"]}


def _forward_step(mapping, current_domain, stream, time, asset_hash=None, *, to_domain="MASTER"):
    """Follow actual parent edges. Prepared inserts may go straight from SOURCE to PROGRAM."""
    children = DOMAIN_ORDER[DOMAIN_ORDER.index(to_domain):DOMAIN_ORDER.index(current_domain)]
    groups = mapping.get("edges", {})
    matches = []
    for child_domain, edge in ((child, e) for child in children for e in groups.get(child, [])):
        if edge.get("status") not in {"DECLARED", "EVIDENCE_REFERENCED"}:
            continue
        parent = edge.get("parent") or {}
        output = edge.get("output") or {}
        if (parent.get("domain") != current_domain or parent.get("stream") != stream
                or output.get("domain") != child_domain or output.get("stream") != stream
                or not _hash(parent.get("sha256")) or not _hash(output.get("sha256"))):
            continue
        if not _matches(parent, stream, time, asset_hash):
            continue
        tr = edge.get("transform") or {}
        kind = tr.get("kind")
        out_iv = output.get("interval")
        par_iv = parent.get("interval")
        if not out_iv or not par_iv:
            continue
        out_start, out_end = _number(out_iv[0]), _number(out_iv[1])
        par_start = _number(par_iv[0])
        mapped_times = []
        if kind in ("LINEAR", "SPEED"):
            rate = _optional_number(tr.get("rate"))
            if rate is not None and rate > 0:
                candidate = out_start + (time - par_start) / rate
                if out_start <= candidate < out_end:
                    mapped_times.append((candidate, {}))
        elif kind == "FREEZE":
            # 定格把单个父帧投影为整个子区间
            mapped_times.append((out_start, {"freeze_output_interval": [str(out_start), str(out_end)]}))
        elif kind == "FRAME_SELECTION":
            fps = _optional_number(tr.get("fps"))
            pts_list = tr.get("source_pts") or []
            base = _optional_number(parent.get("time_base"))
            start_pts = tr.get("source_start_pts", 0)
            if fps and fps > 0 and base and base > 0 and pts_list:
                # A clock tick need not equal the source or output frame duration.
                # Only an observed source PTS is evidence. Keep every use (including slow motion).
                if len(pts_list) != (out_end - out_start) * fps:
                    continue
                for idx, pts in enumerate(pts_list):
                    if (pts - start_pts) * base == time:
                        cand = out_start + Fraction(idx, 1) / fps
                        if out_start <= cand < out_end:
                            extra = {"frame_index": idx, "source_pts": pts, "effect": tr.get("effect")}
                            if tr.get("effect") == "dissolve":
                                weight = Fraction(idx + 1, len(pts_list) + 1)
                                extra["blend_weight"] = str(weight if tr.get("input_index") else 1 - weight)
                            mapped_times.append((cand, extra))

        for cand_time, extra in mapped_times:
            # 若在 PROGRAM 域有视频 BROLL 覆盖了主轨该时刻，标记视频被 B-roll 替换（音频仍保留主轨）
            occluded_by = None
            if child_domain == "PROGRAM" and stream == "video" and edge.get("role") == "primary":
                for other in groups[child_domain]:
                    if (other.get("role") in {"BROLL", "TRANSITION"}
                            and _matches(other["output"], "video", cand_time, output["sha256"])):
                        occluded_by = {"id": other.get("id"), "role": other.get("role")}
                        break
            matches.append({
                "edge_id": edge.get("id"),
                "role": edge.get("role"),
                "status": edge.get("status"),
                "from_domain": current_domain,
                "to_domain": child_domain,
                "child_time_seconds": str(cand_time),
                "child_sha256": output.get("sha256"),
                "transform_kind": kind,
                "occluded_by": occluded_by,
                **_query_evidence(edge),
                **extra,
            })
    return matches


def query_time_mapping_reverse(mapping, time_seconds, *, from_domain="MASTER", to_domain="RAW", stream="video", asset_hash=None):
    """反向查询（如 MASTER -> PROGRAM -> POOL -> RAW）：逐层解析并明确标记无证据断点为 UNKNOWN。"""
    if from_domain not in DOMAIN_ORDER or to_domain not in DOMAIN_ORDER:
        raise ValueError("unknown mapping domain")
    if stream not in STREAMS:
        raise ValueError("invalid stream")
    if DOMAIN_ORDER.index(from_domain) >= DOMAIN_ORDER.index(to_domain):
        raise ValueError("reverse query requires from_domain closer to MASTER than to_domain")
    t = _number(time_seconds)

    def walk(dom, cur_t, cur_hash):
        nodes = _follow(mapping, dom, stream, cur_t, cur_hash)
        leaves = []
        for node in nodes:
            if node.get("status") == "UNKNOWN" or node.get("parent_time_seconds") is None:
                leaves.append({
                    "status": "UNKNOWN",
                    "stopped_at_domain": dom,
                    "reason": node.get("reason") or "missing scoped mapping edge",
                    "time_seconds": None,
                    "path": [{"domain": dom, "edge_id": node.get("id"), "status": "UNKNOWN", "reason": node.get("reason")}],
                })
                continue
            parent = node["parent"]
            p_dom = parent["domain"]
            p_t = _number(node["parent_time_seconds"])
            step = {
                "from_domain": dom,
                "to_domain": p_dom,
                "edge_id": node.get("id"),
                "role": node.get("role"),
                "status": node.get("status"),
                "transform": node.get("transform", {}).get("kind"),
                "time_seconds": str(p_t),
                "blend_weight": node.get("blend_weight"),
                "source_pts": node.get("source_pts"),
                **_query_evidence(node),
            }
            if p_dom == to_domain:
                leaves.append({"status": node.get("status"), "domain": p_dom, "time_seconds": str(p_t), "sha256": parent.get("sha256"), "path": [step]})
            elif p_dom in DOMAIN_ORDER and DOMAIN_ORDER.index(p_dom) < DOMAIN_ORDER.index(to_domain):
                sub = walk(p_dom, p_t, parent.get("sha256"))
                for item in sub:
                    leaves.append({**item, "path": [step, *item["path"]]})
            else:
                leaves.append({
                    "status": "UNKNOWN",
                    "stopped_at_domain": p_dom,
                    "reason": f"upstream terminated at {p_dom} before {to_domain}",
                    "time_seconds": None,
                    "path": [step],
                })
        return leaves

    results = walk(from_domain, t, asset_hash)
    resolved = [r for r in results if r.get("status") != "UNKNOWN"]
    return {
        "direction": "REVERSE",
        "stream": stream,
        "from_domain": from_domain,
        "to_domain": to_domain,
        "query_time_seconds": str(t),
        "status": "RESOLVED" if resolved else "UNKNOWN",
        "matches": results,
    }


def query_time_mapping_forward(mapping, time_seconds, *, from_domain="RAW", to_domain="MASTER", stream="video", asset_hash=None):
    """正向查询（如 RAW -> POOL -> PROGRAM -> MASTER）：返回所有命中的下游时间坐标或明确 UNKNOWN。"""
    if from_domain not in DOMAIN_ORDER or to_domain not in DOMAIN_ORDER:
        raise ValueError("unknown mapping domain")
    if stream not in STREAMS:
        raise ValueError("invalid stream")
    if DOMAIN_ORDER.index(from_domain) <= DOMAIN_ORDER.index(to_domain):
        raise ValueError("forward query requires from_domain closer to SOURCE/RAW than to_domain")
    t = _number(time_seconds)

    def walk(dom, cur_t, cur_hash):
        steps = _forward_step(mapping, dom, stream, cur_t, cur_hash, to_domain=to_domain)
        if not steps:
            return [{
                "status": "UNKNOWN",
                "stopped_at_domain": dom,
                "reason": f"no verified forward edge from {dom} at {cur_t}s (omitted, dropped, or undeclared)",
                "time_seconds": None,
                "path": [],
            }]
        leaves = []
        for st in steps:
            nxt_dom = st["to_domain"]
            nxt_t = _number(st["child_time_seconds"])
            if nxt_dom == to_domain:
                leaves.append({
                    "status": "OCCLUDED_BY_OVERLAY" if st.get("occluded_by") else st["status"],
                    "domain": nxt_dom,
                    "time_seconds": str(nxt_t),
                    "sha256": st.get("child_sha256"),
                    "occluded_by": st.get("occluded_by"),
                    "path": [st],
                })
            else:
                for item in walk(nxt_dom, nxt_t, st.get("child_sha256")):
                    if st.get("occluded_by") and item["status"] != "UNKNOWN":
                        item = {**item, "status": "OCCLUDED_BY_OVERLAY", "occluded_by": st["occluded_by"]}
                    leaves.append({**item, "path": [st, *item["path"]]})
        return leaves

    results = walk(from_domain, t, asset_hash)
    visible = any(r.get("status") in ("DECLARED", "EVIDENCE_REFERENCED") for r in results)
    covered = any(r.get("status") == "OCCLUDED_BY_OVERLAY" for r in results)
    return {
        "direction": "FORWARD",
        "stream": stream,
        "from_domain": from_domain,
        "to_domain": to_domain,
        "query_time_seconds": str(t),
        "status": "RESOLVED" if visible else ("OCCLUDED_BY_OVERLAY" if covered else "UNKNOWN"),
        "matches": results,
    }


def query_time_mapping(mapping, time_seconds, *, from_domain, to_domain, stream="video", asset_hash=None):
    """统一四层双向查询入口（RAW <-> POOL <-> PROGRAM <-> MASTER）。"""
    if from_domain not in DOMAIN_ORDER or to_domain not in DOMAIN_ORDER or stream not in STREAMS:
        raise ValueError("invalid mapping domain or stream")
    if asset_hash is not None and not _hash(asset_hash):
        raise ValueError("invalid asset SHA256")
    if from_domain == to_domain:
        t = _number(time_seconds)
        return {
            "direction": "IDENTITY",
            "stream": stream,
            "from_domain": from_domain,
            "to_domain": to_domain,
            "query_time_seconds": str(t),
            "status": "RESOLVED",
            "matches": [{"status": "IDENTITY", "domain": to_domain, "time_seconds": str(t), "path": []}],
        }
    if DOMAIN_ORDER.index(from_domain) < DOMAIN_ORDER.index(to_domain):
        return query_time_mapping_reverse(mapping, time_seconds, from_domain=from_domain, to_domain=to_domain, stream=stream, asset_hash=asset_hash)
    return query_time_mapping_forward(mapping, time_seconds, from_domain=from_domain, to_domain=to_domain, stream=stream, asset_hash=asset_hash)


def _subtitle_spans(mapping, start, end, src, dst, stream, asset=None):
    """Map both boundaries using the *same* affine edge per half-open piece."""
    if src == dst:
        return [(start, end)]
    first, last = DOMAIN_ORDER.index(src), DOMAIN_ORDER.index(dst)
    reverse = first < last
    origin, target = ("output", "parent") if reverse else ("parent", "output")
    groups = [mapping["edges"][src]] if reverse else mapping["edges"].values()
    candidates = []
    for group in groups:
        for edge in group:
            entry = edge[origin]
            if (entry["domain"] != src or entry["stream"] != stream or not entry["interval"]
                    or (asset is not None and entry["sha256"] != asset)):
                continue
            left, right = map(_number, entry["interval"])
            if left < end and start < right:
                candidates.append((max(start, left), min(end, right), edge))
    pieces, cursor = [], start
    for left, right, edge in sorted(candidates, key=lambda item: item[0]):
        parent, transform = edge[target], edge["transform"]
        if (cursor != left or edge["status"] not in ("DECLARED", "EVIDENCE_REFERENCED")
                or transform["kind"] not in ("LINEAR", "SPEED")
                or not parent["sha256"] or parent["stream"] != stream):
            raise ValueError("ambiguous, discontinuous or unsupported subtitle mapping")
        rate = _number(transform["rate"])
        step = DOMAIN_ORDER.index(parent["domain"])
        if rate <= 0 or not (first < step <= last if reverse else last <= step < first):
            raise ValueError("subtitle mapping leaves requested domains")
        scale = rate if reverse else 1 / rate
        anchor = _number(edge[origin]["interval"][0])
        low, high = map(_number, parent["interval"])
        a, b = low + (left - anchor) * scale, low + (right - anchor) * scale
        if not low <= a < b <= high:
            raise ValueError("subtitle outside target interval")
        if not reverse and stream == "video" and parent["domain"] == "PROGRAM":
            for other in mapping["edges"]["PROGRAM"]:
                overlay = other["output"]["interval"]
                if (other is not edge and other.get("role") in ("BROLL", "TRANSITION")
                        and overlay and _number(overlay[0]) < b and _number(overlay[1]) > a):
                    raise ValueError("covered primary picture")
        pieces.extend(_subtitle_spans(mapping, a, b, parent["domain"], dst, stream, parent["sha256"]))
        cursor = right
    if cursor != end:
        raise ValueError("unmapped subtitle interval")
    return pieces


def project_subtitles_between_domains(mapping, subtitles, *, from_domain="PROGRAM", to_domain="POOL", stream="audio"):
    """Split cues at every edit. An unmapped gap or ambiguous parent invalidates the cue."""
    projected = []
    for sub in subtitles:
        common = {"id": sub.get("id"), "from_domain": from_domain, "to_domain": to_domain,
                  "text": sub.get("text", "")}
        try:
            span = _interval(sub["start"], sub["end"])
            if not span or from_domain not in DOMAIN_ORDER or to_domain not in DOMAIN_ORDER or stream not in STREAMS:
                raise ValueError("invalid subtitle interval or domain")
            pieces = _subtitle_spans(mapping, *span, from_domain, to_domain, stream, sub.get("asset_hash"))
            for index, (left, right) in enumerate(pieces):
                item = {**common, "status": "PROJECTED", "start": str(left), "end": str(right)}
                if len(pieces) > 1:
                    item.update(part=index + 1, parts=len(pieces))
                projected.append(item)
        except (KeyError, ValueError, TypeError, IndexError, ZeroDivisionError) as exc:
            projected.append({**common, "status": "UNKNOWN", "reason": str(exc)})
    return projected
