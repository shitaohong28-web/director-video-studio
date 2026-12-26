"""Source PCM, AAC production and presentation-clock evidence for P0 audio."""
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile
import uuid

import chunk_cache as cache
from t05_audio_observation import AudioObservationError, observe_aac, observe_pcm, source_stream


VERSION = "t05-program-aac-2"
LEGACY_VERSION = "t05-source-cut-aac-1"
LEGACY_SOURCE_CUT_CODE = "f8eb56d3ec464481b293dc87fea4ed0a598e38da8824cc58e315c6a4f3135e3e"
NATIVE_MIX_CODE = "008eccbbd0116c04b188a258491879b78dafd761d27951f452beb6fe6df53c33"
# This producer used identical primary PCM/AAC and single-pass recipes.
# Only a fully closed, byte-verified slot may be read under its identity.
PRIOR_ENCODER = "fb198b8d090b3cb1b7b90f27545c460063bfd09fa6aabf29a38f9d686f822105"
PRIOR_RETRY = "7aad074a474bb7bbad7c5cee875d0ea57d668b0b89fc326d5b1c87d76f8b582c"


def _error(detail):
    return cache.ChunkCacheError(f"T05 AUDIO_UNKNOWN: {detail}")


def receipt_path(output):
    return output.with_name(output.name + ".audio-contract.json")


def publication_inputs(project):
    return tuple(cache.mux_file_hash(project / name) for name in (cache.PLAN_NAME, cache.STATE_NAME))


def _measure(function, path, *, timeout=None):
    from media_policy import require_isolated
    from workflow_orchestrator import resolve_executable

    require_isolated()
    def bounded(command, *, capture):
        return cache.run(resolve_executable(command), capture=capture,
                         timeout=cache.decode_timeout_policy(timeout)["seconds"])
    try:
        return function(path, runner=bounded)
    except subprocess.TimeoutExpired as exc:
        raise _error(f"audio measurement timed out at {path}: {exc.timeout}s") from exc
    except AudioObservationError as exc:
        raise _error(str(exc)) from exc


def _tool_key():
    from workflow_orchestrator import resolve_executable

    tools = {}
    for key in ("ffmpeg", "ffprobe"):
        executable = Path(resolve_executable([key])[0])
        if not executable.is_absolute() or not executable.is_file():
            raise _error(f"{key} actual executable identity unavailable")
        tools[key] = {"path": str(executable), "sha256": cache.digest_file(executable)}
    return {**tools, "contract_code": cache.digest_file(Path(__file__)),
            "observer_code": cache.digest_file(Path(__file__).with_name("t05_audio_observation.py")),
            "environment": cache.renderer_environment()}


def contract(project, plan, *, timeout=None):
    from video_workflow import active_keep_segments, audio_plan_hash, verify_cut_protection
    from t04_contract import SamplingContractError, require_cut_clock

    try:
        require_cut_clock({"segments": plan.get("segments", [])})
    except SamplingContractError as exc:
        raise _error(str(exc)) from exc
    overlays = timed_inputs(plan)
    manifest_path = project / "source_manifest.json"
    registered = cache.read_json(manifest_path) if manifest_path.is_file() else {}
    embedded = pool_mix_binding(plan, registered)
    if embedded:
        _check_prepared(project, embedded)
        overlays = {}
    source = cache.source_path(project, plan)
    source_hash = cache.digest_file(source)
    if plan.get("source_hash") != source_hash:
        raise _error("source bytes do not match the registered audio Plan")
    stream = _measure(source_stream, source, timeout=timeout)
    if stream.get("start_pts") != 0 or stream["effective_start_sample"] != 0:
        raise _error("source-cut AAC requires an observed zero source-audio origin")
    rate = stream["sample_rate"]
    segments = active_keep_segments(plan)
    if not segments:
        raise _error("the Plan has no kept audio intervals")
    cursor = Fraction(0)
    cuts, filters = [], []
    for index, row in enumerate(segments):
        verify_cut_protection(row)
        spec = row["spec"]
        if (row.get("source", "edit") != "edit" or row.get("layer", "primary") != "primary"
                or set(spec) - {"input_id", "in_sec", "out_sec"}):
            raise _error("only direct primary source cuts are supported")
        references = [ref for ref in plan.get("references", []) if ref.get("id") == spec.get("input_id")]
        if plan.get("references") and (len(references) != 1 or not references[0].get("source")
                or cache.resolve_path(project, references[0]["source"]).resolve() != source.resolve()):
            raise _error("kept audio references an unbound source")
        try:
            start, end = (Fraction(str(spec[key])) for key in ("in_sec", "out_sec"))
            length = end - start
            program_start = Fraction(str(row.get("program_in_sec", cursor)))
            target = Fraction(str(row.get("target_sec", length)))
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            raise _error("invalid rational audio interval") from exc
        if not 0 <= start < end or target != length or program_start != cursor:
            raise _error("audio cuts must cover a contiguous Program with unchanged speed")
        first = sample_boundary(start, rate)
        program_first = sample_boundary(cursor, rate)
        program_end = sample_boundary(cursor + length, rate)
        stop = first + program_end - program_first
        if first == stop or stop > stream["effective_end_sample"]:
            raise _error("a kept interval is empty or exceeds observed source audio")
        if abs(stop - end * rate) > 1:
            raise _error("source cut cannot preserve the shared Program boundary")
        cuts.append({"segment": row.get("id"), "source_samples": [first, stop],
                     "program_samples": [program_first, program_end]})
        filters.append(f"[0:{stream['stream_index']}]asettb=1/{rate},"
                       f"atrim=start_pts={first}:end_pts={stop},asetpts=PTS-STARTPTS[a{index}]")
        cursor += length
    if embedded:
        _require_embedded_coverage(plan, embedded, cuts, rate)
    labels = "".join(f"[a{i}]" for i in range(len(cuts)))
    filters.append(f"{labels}concat=n={len(cuts)}:v=0:a=1" + ("[base]" if overlays else "[outa]"))
    mix = _mix(project, overlays, stream, program_end, filters, timeout)
    return source, {"version": VERSION, "plan_schema": plan.get("schema_version", plan.get("master_edit_plan_version")),
                    "audio_plan_sha256": audio_plan_hash(plan), "source_sha256": source_hash,
                    "source_stream": stream, "cuts": cuts, "filter": ";".join(filters),
                    "sample_unit": "one sample per channel", "boundary_rounding": "nearest-half-up-global",
                    "program": {"start_sample": 0, "end_sample": program_end,
                                "sample_rate": rate, "channel_layout": stream["channel_layout"],
                                "channels": stream["channels"]},
                    "pcm_codec": "pcm_f32le", "aac_codec": "aac", "aac_bitrate": "128k",
                    "resampling": "swr" if any(r["stream"]["sample_rate"] != rate for r in mix) else "native-rate",
                    "mixing": "pool-embedded-v1" if embedded else "timed-linear-v1" if mix else "none",
                    **({"embedded_audio": embedded, "manifest_path": str(manifest_path)} if embedded else {}),
                    "overlays": mix, "tools": _tool_key()}


def sample_boundary(seconds, rate):
    return math.floor(Fraction(str(seconds)) * rate + Fraction(1, 2))


def timed_inputs(plan):
    """Resolve track rows and their Plan-import entity mirrors exactly once."""
    tracks = plan.get("tracks") or {}
    rows = {}
    for key in ("music", "narration", "audio"):
        raw = tracks.get(key) or []
        if isinstance(raw, dict):
            if "segments" in raw and (set(raw) != {"segments"} or not raw["segments"]):
                raise _error("unsupported or empty segmented audio track")
            raw = raw.get("segments", [raw])
        if not isinstance(raw, list):
            raise _error("invalid timed audio track")
        for i, row in enumerate(raw, 1):
            if not isinstance(row, dict):
                raise _error("invalid timed audio row")
            default = f"NARRATION_{i:03d}" if key == "narration" else row.get("asset_id", "AUDIO_MUSIC" if key == "music" else f"AUDIO_{i:03d}")
            ident = row.get("id", default)
            if not isinstance(ident, str) or not ident or ident in rows:
                raise _error("duplicate or missing timed audio identity")
            rows[ident] = row
    seen = set()
    for row in plan.get("entities", []):
        if row.get("type") not in {"NARRATION", "AUDIO"}:
            continue
        ident = row.get("id")
        if not isinstance(ident, str) or not ident or ident in seen:
            raise _error("duplicate or missing timed audio entity")
        seen.add(ident)
        if ident in rows:
            original = rows[ident]
            mirror = {"id": ident, "type": "AUDIO", "source": original.get("path"), "gain": original.get("volume")}
            if not (ident == "AUDIO_MUSIC" and row == mirror) and row != {"id": ident, "type": row["type"], **original}:
                raise _error("audio track and entity disagree")
        else:
            rows[ident] = row
    for ident,row in rows.items():
        if "start_sec" in row or "duration" in row:
            if "start" in row or "end" in row or "duration" not in row:
                raise _error("conflicting timed audio placement")
            row = dict(row)
            try:
                row["start"] = str(Fraction(str(row.pop("start_sec", 0))))
                row["end"] = str(Fraction(row["start"]) + Fraction(str(row.pop("duration"))))
            except (ValueError, ZeroDivisionError) as exc:
                raise _error("invalid timed asset placement") from exc
            rows[ident] = row
    return rows


def pool_tracks(mapping):
    """Single projection for the Plan and the prepared Pool recipe."""
    tracks = {}
    for row in mapping:
        tracks.setdefault(row["role"], {"segments": []})["segments"].append({
            "asset_id": row["asset_id"], "path": row["prepared_path"], "sha256": row["prepared_sha256"],
            "input_sha256": row["input_sha256"], "start_sec": row["program_in_sec"],
            "duration": row["duration"], "gain": row["gain"], "role": row["role"], "rights": row["rights"],
            "content_profile": row["content_profile"]})
    return tracks


def pool_mix_binding(plan, registered):
    """A track already present in the transcribed Pool must never be applied a second time."""
    pending = timed_inputs(plan) if plan.get("asset_task_hash") else {}
    profile = registered.get("content_profile", plan.get("workflow", {}).get("content_profile"))
    speech = pending and (profile != "non_dialogue" or bool(plan.get("tracks", {}).get("narration"))
                          or any(r.get("role") == "narration" or r.get("content_profile", profile) != "non_dialogue"
                                 for r in pending.values()))
    if not (speech or registered.get("audio_tracks_embedded") or "embedded_audio" in registered or
            "embedded_audio_sha256" in plan):
        return None
    proof = registered.get("embedded_audio")
    mapping = registered.get("audio_mapping")
    if (registered.get("audio_tracks_embedded") is not True or not isinstance(proof, dict)
            or proof.get("version") != "pool-embedded-v1" or not mapping
            or proof.get("mapping_sha256") != cache.digest_json(mapping)
            or proof.get("source_sha256") != registered.get("sha256")
            or registered.get("sha256") != plan.get("source_hash")
            or proof.get("task_hash") != plan.get("asset_task_hash")
            or proof.get("task_hash") != registered.get("task_hash")
            or type(proof.get("samples")) is not int or proof["samples"] <= 0
            or plan.get("embedded_audio_sha256") != cache.digest_json(proof)):
        raise _error("embedded Pool mix is not bound to this Plan; prepare the Pool again")
    tracks = pool_tracks(mapping)
    expected = timed_inputs({"tracks": tracks})
    actual = {k: v for k, v in plan.get("tracks", {}).items() if k in ("narration", "music", "audio")}
    if (not expected or cache.digest_json(tracks) != cache.digest_json(actual)
            or timed_inputs(plan) != expected or len(proof.get("inputs", [])) != len(expected)):
        raise _error("embedded tracks changed; create a new Pool and speech binding")
    for (ident, row), entry in zip(expected.items(), proof["inputs"]):
        if (entry["id"] != ident or entry["sha256"] != row["sha256"] or entry["path"] != row["path"]
                or entry["program_samples"] != [sample_boundary(row[k], 48000) for k in ("start", "end")]
                or entry["gain"] != str(Fraction(str(row["gain"])))
                or (row["gain"] == 0 and (row["role"] == "narration" or row["content_profile"] != "non_dialogue"))):
            raise _error("embedded input disagrees with the Pool recipe")
    return proof


def _require_embedded_coverage(plan, proof, cuts, rate):
    spans = [c["source_samples"] for c in cuts]
    if rate != 48000 or any(b > proof["samples"] for a, b in spans):
        raise _error("embedded Pool sample clock changed")
    if "speech_evidence" in plan and spans != [[0, proof["samples"]]]:
        raise _error("speech-bearing cuts require remapped transcripts")
    for entry in proof["inputs"]:
        start, stop = entry["program_samples"]
        hits = [(a, b) for a, b in spans if a < stop and start < b]
        if len(hits) != 1 or hits[0][0] > start or hits[0][1] < stop:
            raise _error("cut would omit, split or repeat an embedded track")


def _check_prepared(project, proof):
    for row in proof["inputs"]:
        path = Path(row["path"]).resolve(strict=True)
        if not path.is_relative_to(project.resolve()) or cache.digest_file(path) != row["sha256"]:
            raise _error("prepared Pool input changed")


def prepare_pool_mix(project, base, output, mapping, duration, task_hash, timeout):
    """Mix against the prepared 48 kHz stereo clock before source-keyed speech analysis."""
    rows = timed_inputs({"tracks": pool_tracks(mapping)})
    end = sample_boundary(duration, 48000)
    stream = _measure(source_stream, base, timeout=timeout)
    if (not rows or stream["sample_rate"] != 48000 or stream["channel_layout"] != "stereo"
            or stream["effective_start_sample"] != 0 or stream["effective_end_sample"] < end):
        raise _error("incomplete or unexpected prepared Pool audio clock")
    filters = [f"[0:{stream['stream_index']}]atrim=end_sample={end},asetpts=PTS-STARTPTS[base]"]
    inputs = _mix(project, rows, stream, end, filters, timeout)
    args = ["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-y", "-i", str(base),
            *(arg for row in inputs for arg in ("-i", row["path"])), "-filter_complex", ";".join(filters),
            "-map", "0:v:0", "-map", "[outa]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-movie_timescale", "48000", str(output)]
    return args, {"version": "pool-embedded-v1", "task_hash": task_hash, "base_sha256": cache.digest_file(base),
                  "inputs": inputs, "mapping_sha256": cache.digest_json(mapping), "command": args,
                  "tools": _tool_key(), "samples": end}


def _conversion(source, target):
    origin, dest = source["channel_layout"], target["channel_layout"]
    if origin == dest and source["sample_rate"] == target["sample_rate"]:
        return []
    for stream in (source, target):
        if (stream["sample_rate"] not in (44100, 48000) or stream["channel_layout"] not in ("mono", "stereo")
                or stream.get("channels") != {"mono": 1, "stereo": 2}[stream["channel_layout"]]):
            raise _error("unqualified audio rate or channel conversion")
    chain = ["aformat=sample_fmts=fltp"]
    if origin != dest:
        chain.append("pan=stereo|c0=c0|c1=c0" if dest == "stereo" else "pan=mono|c0=0.5*c0+0.5*c1")
    if source["sample_rate"] != target["sample_rate"]:
        chain.append(f"aresample={target['sample_rate']}:async=0:first_pts=0")
    return chain


def _mix(project, rows, stream, end, filters, timeout):
    rate = stream["sample_rate"]
    entries = []
    for index, (ident, row) in enumerate(rows.items(), 1):
        if (set(row) - {"id", "type", "path", "source", "start", "end", "in_sec", "gain", "volume",
                        "sha256", "text", "asset_id", "input_sha256", "role", "rights", "content_profile"}
                or ("path" in row and "source" in row)
                or ("gain" in row and "volume" in row)):
            raise _error("unsupported or ambiguous timed audio parameters")
        raw = row.get("path") or row.get("source")
        if not isinstance(raw, str) or not raw or raw.startswith(("//", "\\\\")) or "://" in raw:
            raise _error("a local timed audio source is required")
        path = cache.resolve_path(project, raw).resolve(strict=True)
        stamp = cache.digest_file(path)
        if "sha256" in row and row["sha256"] != stamp:
            raise _error("overlay bytes differ from Plan")
        source = _measure(source_stream, path, timeout=timeout)
        if source["effective_start_sample"] != 0:
            raise _error("a timed input must start at sample zero")
        chain = _conversion(source, stream)
        native = source["sample_rate"]
        try:
            placement = Fraction(str(row.get("start", 0)))
            offset = Fraction(str(row.get("in_sec", 0)))
            start = sample_boundary(placement, rate)
            stop = sample_boundary(row["end"], rate) if "end" in row else end
            first = sample_boundary(offset, rate)
            gain = Fraction(str(row.get("gain", row.get("volume", 1))))
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            raise _error("invalid overlay interval or linear gain") from exc
        last = first + stop - start
        # Resample from the common origin before trimming to retain filter history and phase.
        bounds = [sample_boundary(Fraction(t, rate), native) for t in (first, last)]
        if not (placement >= 0 and offset >= 0 and 0 <= start < stop <= end
                and 0 <= bounds[0] < bounds[1] <= source["effective_end_sample"]
                and (native == rate or (source["effective_end_sample"] >= 64
                     and last * native <= source["effective_end_sample"] * rate))
                and 0 <= gain <= 2):
            raise _error("overlay outside source/Program bounds or unsupported linear gain")
        entries.append({"id": ident, "path": str(path), "sha256": stamp, "stream": source,
                        "original_input_sha256": row.get("input_sha256"),
                        "source_samples": bounds, "program_samples": [start, stop], "gain": str(gain),
                        **({"conversion": chain, "converted_samples": [first, last]} if chain else {})})
        prefix = "".join(step + "," for step in chain)
        filters.append(f"[{index}:{source['stream_index']}]{prefix}atrim=start_sample={first}:end_sample={last},"
                       f"asetpts=PTS-STARTPTS,volume={float(gain):.17g},adelay={start}S:all=1[m{index}]")
    if entries:
        labels = "[base]" + "".join(f"[m{n}]" for n in range(1, len(entries)+1))
        filters.append(f"{labels}amix=inputs={len(entries)+1}:duration=first:normalize=0[outa]")
    return entries


def _slot(project, output):
    output = cache.resolve_path(project, output)
    if output.suffix.lower() != ".m4a":
        raise _error("the certified AAC producer requires an M4A target")
    sidecar = receipt_path(output)
    cache.require_cache_targets(project, [output, sidecar], writable=False)
    return output, sidecar


def _legacy_cut(binding):
    """Reconstruct only a matching deployed T05 recipe. All sample ranges and commands stay exact."""
    if binding.get("mixing") != "none" or binding.get("overlays") != [] or binding.get("version") != VERSION:
        return None
    old = {**binding, "version": LEGACY_VERSION, "boundary_rounding": "ceil-half-open",
           "tools": {**binding["tools"], "contract_code": LEGACY_SOURCE_CUT_CODE}}
    old.pop("overlays")
    return old


def _prior_encoder(binding, code):
    return {**binding, "tools": {**binding["tools"], "contract_code": code}}


def _resolve_slot(project, binding, output, global_audio):
    def default(recipe):
        key = cache.digest_json(recipe)
        return f"cache/chunks/global-audio-{key}.m4a" if global_audio else f"preview/audio/STORY_PREVIEW-{key}.m4a"
    target, sidecar = _slot(project, output or default(binding))
    if output is None and (target.exists() or sidecar.exists()):
        return target, sidecar, binding
    recipes = [_legacy_cut(binding)]
    if binding.get("mixing") in ("none", "timed-linear-v1") and not any(
            "conversion" in row for row in binding["overlays"]):
        recipes.insert(0, {**binding, "tools": {**binding["tools"], "contract_code": NATIVE_MIX_CODE}})
    if binding.get("version") == VERSION:
        recipes[:0] = [_prior_encoder(binding, code) for code in (PRIOR_RETRY, PRIOR_ENCODER)]
    for legacy in recipes:
        if not legacy:
            continue
        previous, prior = _slot(project, output or default(legacy))
        if previous.is_file() and prior.is_file():
            saved = cache.read_json(prior)
            if (saved.get("version") == legacy["version"] and saved.get("binding") == legacy
                    and saved.get("receipt", {}).get("status") == "PASS"):
                return previous, prior, legacy
    return target, sidecar, binding


def _source_unchanged(source, binding):
    tools = _tool_key()
    if binding.get("version") == LEGACY_VERSION and binding.get("mixing") == "none":
        tools["contract_code"] = LEGACY_SOURCE_CUT_CODE
    if (binding.get("version") == VERSION and binding["tools"].get("contract_code") == NATIVE_MIX_CODE
            and binding.get("mixing") in ("none", "timed-linear-v1")
            and not any("conversion" in row for row in binding["overlays"])):
        tools["contract_code"] = NATIVE_MIX_CODE
    previous = binding["tools"].get("contract_code")
    if previous in (PRIOR_ENCODER, PRIOR_RETRY):
        from dialogue_master import GAIN, LIMITED, CORRECTED
        if (binding.get("version") in (VERSION, GAIN, LIMITED)
                or binding.get("version") == CORRECTED and previous == PRIOR_RETRY):
            tools["contract_code"] = previous
    if cache.digest_file(source) != binding["source_sha256"] or tools != binding["tools"]:
        raise _error("source bytes or measuring tools changed during certification")
    if "embedded_audio" in binding:
        manifest = Path(binding["manifest_path"])
        if pool_mix_binding(cache.load_plan(manifest.parent), cache.read_json(manifest)) != binding["embedded_audio"]:
            raise _error("Pool mix evidence changed during certification")
        _check_prepared(manifest.parent, binding["embedded_audio"])
    for row in binding.get("overlays", []):
        if cache.digest_file(Path(row["path"])) != row["sha256"]:
            raise _error("timed audio input changed during certification")


def _require_program(observed, binding):
    pcm = observed["effective_pcm"]
    program = binding["program"]
    if (any(pcm.get(name) != value for name, value in program.items())
            or pcm.get("sample_count") != program["end_sample"] - program["start_sample"]):
        raise _error(f"decoded audio has the wrong Program sample interval: {pcm}")


def _transaction(sidecar, binding):
    stamp = cache.mux_file_hash(sidecar)
    if stamp is None:
        return stamp, None
    value = cache.read_json(sidecar)
    attempt = value.get("attempt")
    version = LEGACY_VERSION if binding.get("version") == LEGACY_VERSION else VERSION
    if (value.get("binding") != binding or value.get("version") != version
            or not isinstance(attempt, str) or len(attempt) != 32 or any(c not in "0123456789abcdef" for c in attempt)):
        raise _error(f"audio transaction or Plan conflict at {sidecar}")
    return stamp, value


def _paths(output, attempt):
    prefix = f".{output.name}.audio-{attempt}"
    return output.with_name(prefix + ".pcm.wav"), output.with_name(prefix + ".pending.m4a")


def _put(sidecar, before, value):
    cache.require_path_write(sidecar)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    expected = hashlib.sha256(payload).hexdigest()
    with NamedTemporaryFile(dir=sidecar.parent, prefix=".t05-receipt-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            if cache.mux_file_hash(sidecar) != before:
                raise _error("audio receipt changed during transaction")
            if before is None:
                _publish_absent(temporary, sidecar)
            else:
                temporary.replace(sidecar)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)
    if cache.mux_file_hash(sidecar) != expected:
        raise _error("audio receipt replaced after commit")
    return expected


def _publish_absent(staged, output):
    if os.name == "nt":
        staged.rename(output)
    else:
        os.link(staged, output)
        staged.unlink()


def _committed(project, output, binding, transaction, *, timeout=None):
    if not transaction or not transaction.get("receipt"):
        raise _error(f"no complete production receipt for {output}")
    pcm, _ = _paths(output, transaction["attempt"])
    cache.require_cache_targets(project, [pcm], writable=False)
    record = transaction["receipt"]
    if (cache.mux_file_hash(output) != transaction.get("aac_sha256")
            or cache.mux_file_hash(pcm) != transaction.get("pcm_sha256")
            or record.get("aac_sha256") != transaction.get("aac_sha256")
            or record.get("pcm_sha256") != transaction.get("pcm_sha256")
            or record.get("attempt") != transaction["attempt"]
            or record.get("binding_sha256") != cache.digest_json(binding)):
        raise _error("AAC, source PCM or receipt identity conflict")
    _require_execution(output, binding, transaction)
    observed = _measure(observe_aac, output, timeout=timeout)
    _require_program(observed, binding)
    if (record.get("status") != "PASS" or _evidence(observed) != record.get("aac")
            or transaction["input_pcm"] != record.get("input_pcm")):
        raise _error("actual AAC presentation or PCM differs from its receipt")
    return record


def _evidence(observation):
    return {k: v for k, v in observation.items() if k != "commands" and k != "command"}


def _run(command, *, timeout=None):
    result = cache.run(command, timeout=cache.decode_timeout_policy(timeout)["seconds"])
    if result.returncode or result.stderr.strip():
        raise _error("FFmpeg audio execution did not close successfully")
    return {"argv": list(result.args), "exit_code": result.returncode}


def _commands(source, binding, pcm, stage):
    prefix = [binding["tools"]["ffmpeg"]["path"], "-v", "error", "-nostdin", "-xerror", "-n"]
    inputs = [part for row in binding.get("overlays", []) for part in ("-i", row["path"])]
    return ([*prefix, "-copyts", "-i", str(source), *inputs, "-filter_complex", binding["filter"],
             "-map", "[outa]", "-c:a", "pcm_f32le", "-rf64", "auto", str(pcm)],
            [*prefix, "-i", str(pcm), "-map", "0:a:0", "-c:a", binding["aac_codec"],
             "-b:a", binding["aac_bitrate"], "-movie_timescale", str(binding["program"]["sample_rate"]), str(stage)])


def _require_execution(output, binding, transaction):
    try:
        pcm, stage = _paths(output, transaction["attempt"])
        # Copying an intact receipt preserves the original absolute command
        # paths. Require the exact recipe and staged filenames independently.
        executed_pcm, executed_aac = (transaction[name] for name in ("pcm_execution", "aac_execution"))
        pcm_argv, aac_argv = (row["argv"] for row in (executed_pcm, executed_aac))
        original_pcm, original_stage = Path(pcm_argv[-1]), Path(aac_argv[-1])
        source = Path(pcm_argv[pcm_argv.index("-i") + 1])
        expected = _commands(source, binding, original_pcm, original_stage)
        if ((pcm_argv, aac_argv) != expected or original_pcm.name != pcm.name or original_stage.name != stage.name
                or original_pcm.parent != original_stage.parent or executed_pcm.get("exit_code") != 0
                or executed_aac.get("exit_code") != 0):
            raise ValueError("recorded recipe differs")
        _require_program({"effective_pcm": transaction["input_pcm"]}, binding)
    except (KeyError, ValueError, TypeError, IndexError) as exc:
        raise _error("audio execution record is incomplete or conflicts with its contract") from exc


@cache.heavy_operation
def produce(project, plan, output=None, *, global_audio=False, timeout=None):
    """Publish a new AAC slot only after the observed producer transaction closes."""
    cache.ensure_not_frozen(project, "T05 AAC produce")
    publication = publication_inputs(project)
    if cache.load_plan(project) != plan:
        raise _error("current Plan differs from requested audio production")
    source, binding = contract(project, plan, timeout=timeout)
    return _produce(project, source, binding, output, publication, global_audio, timeout)


def _produce(project, source, binding, output, publication, global_audio, timeout):
    """One staged PCM/AAC transaction for direct cuts, timed mixes and derivatives."""
    output, sidecar, binding = _resolve_slot(project, binding, output, global_audio)
    cache.require_cache_targets(project, [output, sidecar])
    if output.resolve() == source.resolve():
        raise _error("AAC target aliases its source")
    stamp, transaction = _transaction(sidecar, binding)
    existing = cache.mux_file_hash(output)
    if existing:
        if not transaction or existing != transaction.get("aac_sha256"):
            raise _error("existing AAC has no matching transaction; preserve its bytes")
        record = _committed(project, output, binding, transaction, timeout=timeout)
        _source_unchanged(source, binding)
        if (cache.mux_file_hash(sidecar) != stamp or cache.mux_file_hash(output) != existing
                or publication_inputs(project) != publication):
            raise _error("AAC or receipt changed during cache verification")
        return output, record, True
    if binding["version"] == LEGACY_VERSION or binding["tools"]["contract_code"] in (NATIVE_MIX_CODE, PRIOR_ENCODER, PRIOR_RETRY):
        raise _error("cannot resume production under an earlier encoder identity")
    if transaction is None:
        transaction = {"version": VERSION, "attempt": uuid.uuid4().hex, "binding": binding}
        stamp = _put(sidecar, stamp, transaction)
    pcm, stage = _paths(output, transaction["attempt"])
    cache.require_cache_targets(project, [pcm, stage])
    wav_cmd, aac_cmd = _commands(source, binding, pcm, stage)
    if not transaction.get("pcm_sha256"):
        if cache.mux_file_hash(pcm) or cache.mux_file_hash(stage):
            raise _error("unbound audio production bytes; preserve for diagnosis")
        pcm_run = _run(wav_cmd, timeout=timeout)
        pcm_hash = cache.mux_file_hash(pcm)
        observed = _measure(observe_pcm, pcm, timeout=timeout)
        _require_program(observed, binding)
        _source_unchanged(source, binding)
        if not pcm_hash or cache.mux_file_hash(pcm) != pcm_hash:
            raise _error("actual encoding PCM changed during observation")
        transaction.update(pcm_sha256=pcm_hash, pcm_execution=pcm_run, input_pcm=observed["effective_pcm"])
        stamp = _put(sidecar, stamp, transaction)
    if cache.mux_file_hash(pcm) != transaction["pcm_sha256"]:
        raise _error("recorded encoding PCM changed")
    if not transaction.get("aac_sha256"):
        if cache.mux_file_hash(stage):
            raise _error("unbound staged AAC; preserve for diagnosis")
        aac_run = _run(aac_cmd, timeout=timeout)
        closed = cache.mux_file_hash(stage)
        if not closed or cache.mux_file_hash(pcm) != transaction["pcm_sha256"]:
            raise _error("AAC closed without its verified encoding input")
        transaction.update(aac_sha256=closed, aac_file_id=cache.mux_file_id(stage), aac_execution=aac_run)
        stamp = _put(sidecar, stamp, transaction)
    _require_execution(output, binding, transaction)
    closed = transaction["aac_sha256"]
    if cache.mux_file_hash(stage) != closed or cache.mux_file_id(stage) != transaction["aac_file_id"]:
        raise _error("staged AAC hash or ownership conflict")
    observed = _measure(observe_aac, stage, timeout=timeout)
    _require_program(observed, binding)
    record = {"status": "PASS", "attempt": transaction["attempt"], "binding_sha256": cache.digest_json(binding),
              "input_pcm": transaction["input_pcm"], "pcm_sha256": transaction["pcm_sha256"],
              "aac_sha256": closed, "aac": _evidence(observed)}
    if "receipt" in transaction:
        if transaction["receipt"] != record:
            raise _error("staged AAC does not match its sealed receipt")
    else:
        transaction["receipt"] = record
        stamp = _put(sidecar, stamp, transaction)
    _source_unchanged(source, binding)
    if (cache.mux_file_hash(sidecar) != stamp or cache.mux_file_hash(stage) != closed
            or cache.mux_file_id(stage) != transaction["aac_file_id"]
            or cache.mux_file_hash(pcm) != transaction["pcm_sha256"] or cache.mux_file_hash(output) is not None
            or publication_inputs(project) != publication):
        raise _error("audio publication CAS conflict")
    # Publish into an absent slot. Windows rename and POSIX hard link both
    # refuse a destination that appears after the comparison.
    _publish_absent(stage, output)
    return output, record, False


@cache.heavy_operation
def require_audio(project, plan, output, *, timeout=None):
    source, binding = contract(project, plan, timeout=timeout)
    output, sidecar, binding = _resolve_slot(project, binding, output, output is None)
    stamp, txn = _transaction(sidecar, binding)
    record = _committed(project, output, binding, txn, timeout=timeout)
    _source_unchanged(source, binding)
    if cache.mux_file_hash(sidecar) != stamp or cache.mux_file_hash(output) != record["aac_sha256"]:
        raise _error("AAC or receipt changed during verification")
    return output, record


@cache.heavy_operation
def require_current(project, plan, *, timeout=None):
    state = cache.load_state(project)
    raw = state.get("artifacts", {}).get("audio_preview")
    if raw:
        return require_audio(project, plan, raw, timeout=timeout)
    return require_audio(project, plan, None, timeout=timeout)


def clone_inputs(project, plan):
    output, _ = require_current(project, plan)
    sidecar = receipt_path(output)
    transaction = cache.read_json(sidecar)
    pcm, _ = _paths(output, transaction["attempt"])
    return tuple((item, cache.mux_file_hash(item)) for item in (output, sidecar, pcm))


def _verify_retry_snapshot(project, binding):
    """Recheck the first measured encode without decoding it a second time."""
    from dialogue_master import LIMITED, CORRECTED, verifies_limiter
    if binding.get("version") != CORRECTED:
        if "retry_probe" in binding or "post_gain_db" in binding:
            raise _error("unexpected retry evidence on the primary audio")
        return
    program = binding["program"]
    n = program["end_sample"] - program["start_sample"]
    if not verifies_limiter(binding, n):
        raise _error("invalid dialogue correction")
    probe = binding["retry_probe"]
    first, doc = _slot(project, f"cache/audio/MASTER-{probe['binding_sha256']}.m4a")
    raw = doc.read_bytes()
    txn = json.loads(raw)
    prior = txn["binding"]
    record = txn["receipt"]
    if (prior.get("version") != LIMITED or not verifies_limiter(prior,n)
            or any(prior.get(k) != binding.get(k) for k in ("program", "parent", "source_sha256", "measured"))
            or cache.digest_json(prior) != probe["binding_sha256"]
            or cache.digest_json(record) != probe["receipt_sha256"]
            or record.get("binding_sha256") != probe["binding_sha256"]
            or record.get("status") != "PASS" or record.get("attempt") != txn.get("attempt")):
        raise _error("retry parent or measurement changed")
    # Reuse the transaction format guard before deriving any file names.
    stamp, verified = _transaction(doc, prior)
    if verified != txn or stamp != hashlib.sha256(raw).hexdigest():
        raise _error("retry transaction changed")
    pcm, _ = _paths(first, txn["attempt"])
    cache.require_cache_targets(project, [pcm], writable=False)
    _require_execution(first, prior, txn)
    if (not probe["aac_sha256"] == record.get("aac_sha256") == txn.get("aac_sha256") == cache.mux_file_hash(first)
            or not record.get("pcm_sha256") or not record["pcm_sha256"] == txn.get("pcm_sha256") == cache.mux_file_hash(pcm)
            or cache.mux_file_hash(doc) != stamp):
        raise _error("first dialogue encode or PCM changed during normalization")


def mux_input_snapshot(project, audio, record):
    sidecar = receipt_path(audio)
    stamp = cache.mux_file_hash(sidecar)
    txn = cache.read_json(sidecar)
    pcm, _ = _paths(audio, txn["attempt"])
    cache.require_cache_targets(project, [pcm], writable=False)
    source = cache.source_path(project, cache.load_plan(project))
    if "parent" in txn["binding"]:
        parent = txn["binding"]["parent"]
        source = cache.resolve_path(project, parent["path"])
        cache.require_cache_targets(project, [source, receipt_path(source)], writable=False)
        parent_record = cache.read_json(receipt_path(source))["receipt"]
        if (cache.digest_json(parent_record) != parent["receipt_sha256"]
                or cache.mux_file_hash(receipt_path(source)) != parent["transaction_sha256"]
                or "parent" in cache.read_json(receipt_path(source))["binding"]):
            raise _error("invalid or changed normalization parent")
        mux_input_snapshot(project, source, parent_record)
    _source_unchanged(source, txn["binding"])
    _verify_retry_snapshot(project, txn["binding"])
    if (txn.get("receipt") != record or cache.mux_file_hash(sidecar) != stamp
            or cache.digest_json(txn["binding"]) != record["binding_sha256"]
            or cache.mux_file_hash(audio) != record["aac_sha256"]
            or cache.mux_file_hash(pcm) != record["pcm_sha256"]
            or cache.digest_file(source) != txn["binding"]["source_sha256"]):
        raise _error("G4 audio production inputs changed before publication")
    return stamp


def _loudness(path, tools, timeout):
    """Measure input LUFS and true peak. Never use filter output as evidence of the input."""
    from media_policy import require_isolated
    require_isolated()
    cmd = [tools["ffmpeg"]["path"], "-nostdin", "-hide_banner", "-xerror", "-i", str(path),
           "-map", "0:a:0", "-af", "loudnorm=I=-14:TP=-2:LRA=7:print_format=json", "-f", "null", "-"]
    result = cache.run(cmd, timeout=cache.decode_timeout_policy(timeout)["seconds"])
    if result.returncode != 0:
        raise _error(f"loudness measurement exited nonzero ({result.returncode})")
    try:
        measured = json.loads(result.stderr[result.stderr.rindex("{"):result.stderr.rindex("}")+1])
        values = {k: float(measured[k]) for k in ("input_i","input_tp")}
        if not all(math.isfinite(v) for v in values.values()):
            raise ValueError("nonfinite measurement")
    except (KeyError, ValueError, TypeError) as exc:
        raise _error("loudness is unmeasurable") from exc
    return {**values, "argv": cmd, "exit_code": result.returncode}


def _normalized_binding(project, parent, record, measured, *, dialogue=False):
    from dialogue_master import recipe
    pcm = record["aac"]["effective_pcm"]
    try:
        processing = recipe(measured["input_i"], measured["input_tp"], pcm["sample_count"], allow_limiter=dialogue)
    except ValueError as exc:
        raise _error(str(exc)) from exc
    program = {k: pcm[k] for k in ("start_sample","end_sample","sample_rate","channels","channel_layout")}
    return {**processing, "source_sha256": record["aac_sha256"],
            "parent": {"path": str(parent.relative_to(project)), "receipt_sha256": cache.digest_json(record),
                       "transaction_sha256": cache.mux_file_hash(receipt_path(parent)), "effective_pcm": pcm},
            "program": program, "measured": {k: measured[k] for k in ("input_i","input_tp")},
            "resampling": "none", "tools": _tool_key(),
            "aac_codec": "aac", "aac_bitrate": "256k", "pcm_codec": "pcm_f32le"}


def _master_slot(project, binding):
    from dialogue_master import GAIN, LIMITED, CORRECTED
    def paths(b):
        return _slot(project, f"cache/audio/MASTER-{cache.digest_json(b)}.m4a")
    audio, doc = paths(binding)
    if not audio.exists() and not doc.exists():
        versions = (PRIOR_RETRY,) if binding["version"] == CORRECTED else (PRIOR_RETRY, PRIOR_ENCODER)
        for version in versions if binding["version"] in (GAIN, LIMITED, CORRECTED) else ():
            old = _prior_encoder(binding, version)
            previous, sidecar = paths(old)
            if previous.is_file() and sidecar.is_file():
                # _transaction and _committed still verify all commands, hashes and sample counts.
                return previous, sidecar, old
    return audio, doc, binding


def _master_attempt(project, parent, binding, publication, create, timeout):
    output, sidecar, binding = _master_slot(project, binding)
    if create:
        output, record, _ = _produce(project, parent, binding, output, publication, False, timeout)
    else:
        _, txn = _transaction(sidecar, binding)
        record = _committed(project, output, binding, txn, timeout=timeout)
    measure = _loudness(output, binding["tools"], timeout)
    mux_input_snapshot(project, output, record)
    return output, record, binding, measure


def _level_ok(reading):
    return -16 <= reading["input_i"] <= -12 and reading["input_tp"] <= -1


def _normalized_result(project, parent, binding, publication, create, timeout):
    from dialogue_master import LIMITED, correction
    output, record, binding, final = _master_attempt(project, parent, binding, publication, create, timeout)
    if _level_ok(final):
        return output, record, binding, final
    # The first AAC is evidence only. Re-run from the exact parent, never from
    # the failed encode. The second recipe is a different, immutable slot.
    if binding["version"] == LIMITED:
        probe = dict(input_i=final["input_i"], input_tp=final["input_tp"],
                     binding_sha256=cache.digest_json(binding), aac_sha256=record["aac_sha256"],
                     receipt_sha256=cache.digest_json(record))
        try:
            adjusted = correction(binding, binding["program"]["end_sample"] - binding["program"]["start_sample"], probe)
        except ValueError as exc:
            raise _error(f"actual AAC outside delivery limits {final['input_i']} LUFS, {final['input_tp']} dBTP. {exc}") from exc
        adjusted["tools"] = _tool_key()
        output, record, binding, final = _master_attempt(project, parent, adjusted, publication, create, timeout)
        if _level_ok(final):
            return output, record, binding, final
    raise _error(f"actual AAC loudness or true peak exceeds delivery limits: {final['input_i']} LUFS, {final['input_tp']} dBTP")


@cache.heavy_operation
def normalized_audio(project, plan, *, create=False, timeout=None):
    """Resolve only the exact derivative of the *current* certified input."""
    if create:
        cache.ensure_not_frozen(project, "T05 loudness")
    publication = publication_inputs(project)
    if cache.load_plan(project) != plan:
        raise _error("Plan changed before normalization")
    parent, parent_record = require_current(project, plan, timeout=timeout)
    stamp = mux_input_snapshot(project, parent, parent_record)
    measured = _loudness(parent, _tool_key(), timeout)
    binding = _normalized_binding(project, parent, parent_record, measured,
                                  dialogue=plan.get("workflow", {}).get("content_profile") == "interview")
    output, record, binding, final = _normalized_result(project, parent, binding, publication, create, timeout)
    if stamp != mux_input_snapshot(project, parent, parent_record) or publication_inputs(project) != publication:
        raise _error("parent or Plan changed while normalizing")
    from dialogue_master import LIMITED, CORRECTED
    detail = {"processing": binding["version"], "filter": binding["filter"]} if binding["version"] in (LIMITED, CORRECTED) else {}
    if binding["version"] == CORRECTED:
        detail.update(post_gain_db=binding["post_gain_db"], retry_probe=binding["retry_probe"])
    return output, record, {**detail, "normalization_contract": 3, "input": measured, "output": final,
                            "gain_db": binding["gain_db"], "parent": binding["parent"],
                            "derivative_receipt_sha256": cache.digest_json(record),
                            "aac_sha256": record["aac_sha256"], "effective_pcm": record["aac"]["effective_pcm"]}


def candidate_audio(project, plan, candidate, *, timeout=None):
    """Candidate gates resolve Director's recorded choice, never guess from loose media."""
    manifest = project / "job_manifest.json"
    if candidate.name == "REVIEW_MASTER.mp4" and manifest.is_file():
        stage = cache.read_json(manifest).get("stages", {}).get("audio_master", {})
        if stage.get("input", {}).get("normalization_contract") == 3:
            if stage.get("status") != "DONE":
                raise _error("Director audio master stage is incomplete")
            path, record, evidence = normalized_audio(project, plan, timeout=timeout)
            report = cache.read_json(project / "qa/audio_normalization.json")
            if report != evidence or stage["input"].get("parent") != evidence["parent"]["receipt_sha256"]:
                raise _error("Director master audio evidence mismatch")
            return path, record
    return require_current(project, plan, timeout=timeout)


@cache.heavy_operation
def verify_mux_audio(candidate, record, *, timeout=None):
    before = cache.mux_file_hash(candidate)
    observed = _measure(observe_aac, candidate, timeout=timeout)
    effective = observed["effective_pcm"]
    if (effective != record["aac"]["effective_pcm"] or before is None
            or cache.mux_file_hash(candidate) != before):
        raise _error("G4 candidate AAC changed decoded content or effective sample placement")
    if observed["packets"]["presentation_identity"] != record["aac"]["packets"]["presentation_identity"]:
        raise _error("G4 candidate does not preserve certified AAC packet identity")
    return {"version": VERSION, "parent_receipt_sha256": cache.digest_json(record),
            "parent_aac_sha256": record["aac_sha256"], "candidate_sha256": before,
            "effective_pcm": effective, "priming": observed["priming"], "edit_list": observed["edit_list"]}
