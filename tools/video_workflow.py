from __future__ import annotations

import argparse
from director_job_lock import DirectorError as _JobLockError, lock as job_lock
from revision_write_fence import has_revision_writer, managed_marker, require_path_write, require_write
import copy
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any


PLAN_NAME = "MASTER_EDIT_PLAN.json"
STATE_NAME = "STATE.json"
QA_NAME = "QA.json"
PATCH_LOG = "PATCHES.jsonl"
MANIFEST_NAME = "job_manifest.json"
RECOVERY_SENTINEL = ".patch_recovery_required.json"
VALID_QA_MODES = {"pre_render", "delta", "full"}
PATCH_META_KEYS = {"expected_plan_hash", "expected_revision", "idempotency_key"}
STATES = [
    "INGESTED",
    "TRANSCRIBED",
    "PLANNED",
    "AUDIO_LOCKED",
    "STORY_LOCKED",
    "VISUAL_LOCKED",
    "FINAL_CANDIDATE",
    "QA_PASS",
    "FINAL_MASTER",
]
DECISIONS = {"KEEP", "DELETE", "CHECK"}
ENTITY_TYPES = {"NARRATION", "BROLL", "SUBTITLE", "AUDIO"}
PATCH_SCOPES = {
    "replace_broll": ["broll_semantic", "coverage", "visual_continuity", "sanity"],
    "replace_subtitle": ["subtitle_text", "subtitle_sync", "sanity"],
    "set_audio_gain": ["loudness", "peak", "audio_transition", "sanity"],
    "move_narration": ["narration_timing", "dialogue_conflict", "subtitle_sync", "sanity"],
    "update_cut_boundary": ["cut_pronunciation", "semantic_continuity", "subtitle_mapping", "audio_transition", "sanity"],
    "replace_asset": ["asset_decode", "coverage", "visual_continuity", "sanity"],
}


class WorkflowError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkflowError(f"无法读取 JSON: {path}: {exc}") from exc


def write_json(path: Path, value: Any) -> None:
    require_path_write(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent,prefix=".workflow-",delete=False,
                            mode="w",encoding="utf-8") as handle:
        temporary = Path(handle.name)
        try:
            handle.write(json.dumps(value,ensure_ascii=False,indent=2)+"\n")
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def project_path(project: str | Path) -> Path:
    # Keep mapped-drive/junction paths intact. Resolving them back to a target
    # containing non-ASCII characters can corrupt argv in detached Windows jobs.
    path = Path(project).absolute()
    if not path.is_dir():
        raise WorkflowError(f"项目目录不存在: {path}")
    return path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_json(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def audio_plan_hash(plan: dict[str, Any]) -> str:
    """Hash only fields that change the source-dialogue preview."""
    relevant = {
        "source_hash": plan.get("source_hash"),
        "segments": [
            {
                "id": row.get("id"),
                "order": row.get("order"),
                "decision": decision_for_segment(row),
                "spec": row.get("spec"),
                "protect": row.get("protect", []),
            }
            for row in plan.get("segments", [])
        ],
    }
    tracks = plan.get("tracks") or {}
    audio_tracks = {
        key: tracks.get(key)
        for key in ("narration", "music", "audio")
        if tracks.get(key)
    }
    audio_entities = [
        row for row in plan.get("entities", []) if row.get("type") in {"NARRATION", "AUDIO"}
    ]
    if audio_tracks:
        relevant["audio_tracks"] = audio_tracks
    if "embedded_audio_sha256" in plan:
        relevant["embedded_audio_sha256"] = plan["embedded_audio_sha256"]
    if audio_entities:
        relevant["audio_entities"] = audio_entities
    return sha256_json(relevant)


def load_state(project: Path) -> dict[str, Any]:
    path = project / STATE_NAME
    if path.exists():
        state = read_json(path)
    else:
        state = {
            "schema_version": 1,
            "status": "INGESTED",
            "history": [],
            "artifacts": {},
            "dirty_scopes": [],
        }
    if state.get("status") not in STATES:
        raise WorkflowError(f"未知项目状态: {state.get('status')}")
    return state


def save_state(project: Path, state: dict[str, Any]) -> None:
    require_write(project, project / STATE_NAME, finalization=True)
    state["updated_at"] = utc_now()
    write_json(project / STATE_NAME, state)


def advance_state(project: Path, target: str, reason: str, allow_skip: bool = False) -> dict[str, Any]:
    if target not in STATES:
        raise WorkflowError(f"未知目标状态: {target}")
    state = load_state(project)
    current_i = STATES.index(state["status"])
    target_i = STATES.index(target)
    if target_i < current_i:
        raise WorkflowError(f"禁止状态回退: {state['status']} -> {target}")
    if target_i > current_i + 1 and not allow_skip:
        raise WorkflowError(f"禁止跳过 Gate: {state['status']} -> {target}")
    if target_i != current_i:
        state.setdefault("history", []).append({"from": state["status"], "to": target, "at": utc_now(), "reason": reason})
        state["status"] = target
    save_state(project, state)
    return state


def source_from_plan(project: Path, plan: dict[str, Any]) -> Path:
    raw = plan.get("source")
    if not raw:
        refs = plan.get("references") or []
        required = next((item for item in refs if item.get("required")), refs[0] if refs else None)
        raw = required.get("source") if required else None
    if not raw:
        raise WorkflowError("Plan 没有 source，也没有可用 reference.source")
    path = Path(str(raw))
    return path if path.is_absolute() else (project / path).resolve()


def _spoken_text(text):
    """Compare lexical content without counting Whisper controls or punctuation."""
    if not isinstance(text, str):
        raise WorkflowError("PROGRAM_WORD_UNKNOWN: invalid segment text")
    cleaned = re.sub(r"\[_[^\]]*\]|<\|[^>]*\|>", "", text)
    return "".join(ch for ch in cleaned.casefold() if ch.isalnum())


def _check_program_content(segment, words):
    expected = _spoken_text(segment.get("text", ""))
    if expected and expected != "".join(_spoken_text(w.get("word", w.get("text", ""))) for w in words):
        raise WorkflowError("PROGRAM_WORD_UNKNOWN: timed words do not cover the segment text")


def whisper_timed_words(transcription, *, program=False):
    """Join subword pieces using Whisper's lexical boundaries and measured offsets."""
    words=[]
    for segment in transcription:
        if not isinstance(segment,dict):
            if program:
                raise WorkflowError("PROGRAM_WORD_UNKNOWN: invalid Whisper segment")
            continue
        first = len(words)
        groups=[]
        for token in segment.get("tokens",[]):
            text=token.get("text","")
            if program:
                if not isinstance(text, str):
                    raise WorkflowError("PROGRAM_WORD_UNKNOWN: invalid Whisper token")
                if not text or re.fullmatch(r"\s*(?:\[_[^\]]*\]|<\|[^>]*\|>)\s*", text):
                    continue
            elif not isinstance(text,str) or not text or text.startswith("[_"):
                continue
            if not groups or text[0].isspace():
                groups.append([])
            groups[-1].append(token)
        for group in groups:
            word="".join(t["text"] for t in group).strip()
            lexical=[t for t in group if any(ch.isalnum() for ch in t["text"])]
            if not lexical or (not program and len(word.split()) != 1):
                continue
            spans=[(t.get("offsets",{}).get("from"),t.get("offsets",{}).get("to")) for t in lexical]
            if len(word.split()) != 1 or any(type(a) is not int or type(b) is not int or not 0<=a<b for a,b in spans):
                if program:
                    raise WorkflowError("PROGRAM_WORD_UNKNOWN: missing or invalid lexical token offsets")
                continue
            start,end=spans[0][0],spans[-1][1]
            boundary=segment.get("offsets",{})
            if (not boundary.get("from",0)<=start<end<=boundary.get("to",end)
                    or any(a[1]>b[0] for a,b in zip(spans,spans[1:]))):
                if program:
                    raise WorkflowError("PROGRAM_WORD_UNKNOWN: inconsistent lexical token offsets")
                continue
            words.append({"start":Fraction(start,1000) if program else start/1000,
                          "end":Fraction(end,1000) if program else end/1000,"word":word})
        if program:
            _check_program_content(segment, words[first:])
    return words


def flatten_words(payload: Any, *, program: bool = False) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        candidates = payload
    elif isinstance(payload, dict) and isinstance(payload.get("words"), list):
        candidates = payload["words"]
    elif isinstance(payload, dict) and isinstance(payload.get("segments"), list):
        candidates = []
        for segment in payload["segments"]:
            rows = segment.get("words", [])
            if program:
                _check_program_content(segment, rows)
            candidates.extend(rows)
    elif isinstance(payload,dict) and isinstance(payload.get("transcription"),list):
        candidates=whisper_timed_words(payload["transcription"], program=program)
    else:
        return []
    if program and isinstance(payload, dict):
        _check_program_content(payload, candidates)
    result = []
    for word in candidates:
        if program:
            # Keep the input clock intact until the entire word has one owner.
            text = word.get("word", word.get("text")) if isinstance(word, dict) else None
            if not isinstance(text, str) or not text.strip():
                raise WorkflowError("PROGRAM_WORD_UNKNOWN: invalid word record")
            if not _spoken_text(text):
                continue
            result.append({"start": word.get("start"), "end": word.get("end"), "word": text})
            continue
        try:
            if "segment_id" in word:
                # Mapped intervals may have exact fractional endpoints in the cache.
                start, end = float(parse_rational(word["start"])), float(parse_rational(word["end"]))
            else:
                start, end = float(word["start"]), float(word["end"])
        except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
            continue
        if math.isfinite(start) and math.isfinite(end) and end > start:
            result.append({"start": start, "end": end, "word": str(word.get("word", word.get("text", "")))})
    return result


def _program_cuts(plan):
    """Canonical primary windows shared by mapping and cache validation."""
    from t04_contract import SamplingContractError, require_cut_clock

    if not isinstance(plan, dict) or not isinstance(plan.get("segments"), list):
        raise WorkflowError("PROGRAM_WORD_UNKNOWN: invalid timeline")
    windows = []
    ids = set()
    try:
        require_cut_clock({"segments": plan["segments"]})
        for seg in plan["segments"]:
            if seg.get("layer", "primary") != "primary" or decision_for_segment(seg) == "DELETE":
                continue
            sid = seg.get("id")
            if (decision_for_segment(seg) != "KEEP" or type(sid) not in (str, int)
                    or not str(sid).strip() or str(sid) in ids):
                raise WorkflowError("PROGRAM_WORD_UNKNOWN: unresolved or ambiguous primary cut")
            ids.add(str(sid))
            spec = seg["spec"]
            if seg.get("source", "edit") != "edit" or set(spec) - {"input_id", "in_sec", "out_sec"}:
                raise WorkflowError(f"PROGRAM_WORD_UNKNOWN: unsupported source cut {sid}")
            source_in = parse_rational(spec["in_sec"])
            duration = parse_rational(spec["out_sec"]) - source_in
            start = parse_rational(seg["program_in_sec"])
            stop = start + duration
            if (source_in < 0 or start < 0 or duration <= 0
                    or parse_rational(seg.get("target_sec", duration)) != duration
                    or parse_rational(seg.get("program_out_sec", stop)) != stop):
                raise WorkflowError(f"PROGRAM_WORD_UNKNOWN: inconsistent cut clock {sid}")
            windows.append((start, stop, source_in - start, sid))
    except (SamplingContractError, AttributeError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise WorkflowError(f"PROGRAM_WORD_UNKNOWN: invalid cut clock: {exc}") from exc
    windows.sort(key=lambda window: window[0])
    if not windows or any(left[1] > right[0] for left, right in zip(windows, windows[1:])):
        raise WorkflowError("PROGRAM_WORD_UNKNOWN: missing or overlapping primary cuts")
    return windows


def _program_binding(project, source, digest, plan):
    """Bind effective cuts to the registered input, independent of editorial notes."""
    windows = _program_cuts(plan)
    expected = source.resolve()

    def matches(path):
        return isinstance(path, str) and bool(path.strip()) and (project / path).resolve() == expected

    refs = plan.get("references", [])
    if (plan.get("source_hash", digest) != digest or ("source" in plan and not matches(plan["source"]))
            or not isinstance(refs, list) or any(not isinstance(ref, dict) for ref in refs)
            or (refs and "source" not in plan and source_from_plan(project, plan).resolve() != expected)):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: timeline source identity differs")
    primary = [s for s in plan["segments"] if s.get("layer", "primary") == "primary"
               and decision_for_segment(s) == "KEEP"]
    for row in primary:
        input_id = row["spec"].get("input_id")
        if refs:
            selected = [ref for ref in refs if ref.get("id") == input_id]
            if (type(input_id) not in (str, int) or not str(input_id).strip() or len(selected) != 1
                    or not matches(selected[0].get("source"))
                    or any(selected[0].get(k, digest) != digest for k in ("sha256", "source_hash"))):
                raise WorkflowError("ASR_REGISTRATION_BLOCKED: primary word input differs from source")
    try:
        ordered = sorted(primary, key=lambda row: int(row.get("order", 0)))
    except (TypeError, ValueError, OverflowError) as exc:
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: invalid primary word order") from exc
    geometry = {"source": os.path.normcase(str(expected)), "sha256": digest,
                "inputs": [[row["id"], row["spec"].get("input_id")] for row in ordered],
                "cuts": [[sid, str(start), str(stop), str(offset)] for start, stop, offset, sid in windows]}
    return sha256_json(geometry), windows


def remap_program_words(plan: dict[str, Any], words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map whole [start, end) words through disjoint, unit-speed primary cuts."""
    from bisect import bisect_right

    windows = _program_cuts(plan)

    mapped = []
    starts = [window[0] for window in windows]
    for index, word in enumerate(words):
        try:
            start, end = parse_rational(word["start"]), parse_rational(word["end"])
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            raise WorkflowError(f"PROGRAM_WORD_UNKNOWN: invalid word {index}") from exc
        owner = bisect_right(starts, start) - 1
        if owner < 0 or not start < end <= windows[owner][1]:
            raise WorkflowError(f"PROGRAM_WORD_UNKNOWN: word {index} crosses or lies outside a primary cut")
        _, _, offset, sid = windows[owner]
        mapped.append({**word, "start": format_rational(start + offset),
                       "end": format_rational(end + offset), "segment_id": sid})
    return mapped


def parse_srt(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    pattern = re.compile(r"(?m)^\s*\d+\s*\r?\n(\d\d:\d\d:\d\d[,\.]\d+)\s*-->\s*(\d\d:\d\d:\d\d[,\.]\d+)\s*\r?\n(.*?)(?=\r?\n\s*\r?\n|\Z)", re.S)

    def seconds(raw: str) -> float:
        h, m, s = raw.replace(",", ".").split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)

    return [{"start": seconds(a), "end": seconds(b), "text": " ".join(t.split())} for a, b, t in pattern.findall(text)]


def cache_dir(project: Path, source_hash: str) -> Path:
    return project / "cache" / "asr" / source_hash


def command_cache_asr(args: argparse.Namespace, *, before_registration=None) -> dict[str, Any]:
    project = project_path(args.project)
    from revision_transaction import require_local
    require_write(project,require_local(project.resolve(),".director.lock"))
    from director_job_lock import lock
    with lock(project):
        return _cache_asr(project,args,before_registration=before_registration)


def _asr_job_identity(project: Path, source: Path, digest: str) -> dict:
    from revision_transaction import require_local
    root=project.resolve()
    manifest_path=require_local(root,"job_manifest.json")
    manifest=read_json(manifest_path) if manifest_path.is_file() else {}
    source_path=require_local(root,"source_manifest.json")
    if source_path.is_file():
        registered=read_json(source_path)
        if (registered.get("sha256")!=digest
                or Path(registered.get("media_path","")).resolve()!=source.resolve()):
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: current Job source identity differs")
    if manifest.get("operator_hold",{}).get("active"):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: Job is on hold")
    return {"job":str(root),"job_id":manifest.get("job_id") or str(root),"source_sha256":digest}


def _asr_state_identity(project, target, digest, state):
    relative=str(target.relative_to(project))
    if not isinstance(state,dict) or not isinstance(state.get("artifacts",{}),dict):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: invalid Job state")
    artifacts=state.get("artifacts",{})
    prior=artifacts.get("transcript_cache")
    if (prior and Path(prior)!=Path(relative)) or state.get("source_hash") not in (None,digest):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: existing Job registration conflicts")
    index=STATES.index(state["status"])
    complete=bool(prior and state.get("source_hash")==digest and index>=STATES.index("TRANSCRIBED"))
    return relative,prior,index,complete


def _check_asr_counts(metadata, words, segments):
    if (not isinstance(words,list) or not isinstance(segments,list)
            or metadata.get("words_count",len(words))!=len(words)
            or metadata.get("segments_count",len(segments))!=len(segments)):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: audio or ASR evidence identity differs")


def _check_asr_identity(project, target, source, job, prior, metadata, requested_audio, *, evidence_hashes=None):
    """Use the same registration identities for writes and sealed text-only reads."""
    from revision_transaction import require_local
    digest=job["source_sha256"]
    evidence=metadata.get("word_evidence") or {}
    if not isinstance(evidence,dict):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: invalid word evidence")
    audio=evidence.get("audio_sha256")
    if ((requested_audio is not None and requested_audio!=audio)
            or (evidence and evidence.get("source_sha256")!=digest)):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: audio or ASR evidence identity differs")
    binding=metadata.get("registration")
    expected={**job,"asr_audio_sha256":audio}
    # The text-only reader cannot resolve or stat the registered media. It
    # requires an explicit registration even for a same-path legacy cache.
    sealed=evidence_hashes is not None
    def same_source(record):
        path=Path(record.get("source",""))
        return path==source if sealed else path.resolve()==source.resolve()
    if sealed and (not isinstance(binding,dict) or not binding.get("job_id")
            or not Path(binding.get("job","")).is_absolute()
            or not Path(metadata.get("source","")).is_absolute()
            or binding.get("source_sha256")!=digest or binding.get("asr_audio_sha256")!=audio
            or not isinstance(audio,str) or not re.fullmatch("[0-9a-f]{64}",audio)
            or not re.fullmatch("[0-9a-f]{64}",evidence.get("input_sha256",""))
            or evidence.get("format") not in ("timed_words","whisper_cpp_token_offsets")
            or type(evidence.get("parsed_count")) is not int or evidence["parsed_count"]<=0
            or evidence["parsed_count"]!=metadata.get("words_count")
            or type(metadata.get("segments_count")) is not int):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: missing registered word evidence")
    if sealed:
        needs_rebind = binding!=expected or not same_source(metadata)
    else:
        needs_rebind = binding!=expected and (binding is not None or not same_source(metadata))
    if needs_rebind:
        path=require_local(project.resolve(),(target/"target-binding.json").relative_to(project).as_posix())
        rebound=read_json(path) if path.is_file() else {}
        if (not isinstance(rebound,dict) or rebound.get("job_id")!=job["job_id"] or rebound.get("source_sha256")!=digest
                or not same_source(rebound)
                or rebound.get("asr_audio_sha256")!=audio
                or (sealed and rebound.get("evidence")!=evidence_hashes)
                or rebound.get("original_asr_metadata_sha256")!=(
                    evidence_hashes["metadata.json"] if sealed else sha256_file(target/"metadata.json"))):
            if binding is not None or metadata.get("artifact_sha256") or not prior:
                raise WorkflowError("ASR_REGISTRATION_BLOCKED: evidence belongs to a different Job")
    return audio


def read_registered_asr(project, source, job_id, plan_evidence=None):
    """Read an already committed source cache without registering it or opening media."""
    from revision_transaction import require_local
    project=project.resolve()
    digest=source["sha256"]
    if (not re.fullmatch("[0-9a-f]{64}",digest) or not isinstance(job_id,str) or not job_id.strip()
            or not Path(source.get("media_path","")).is_absolute()):
        raise WorkflowError("Invalid ASR source or Job")
    target=cache_dir(project,digest)
    paths=_asr_cache_paths(project,target)
    if not paths["metadata.json"].is_file() or not paths["segments.json"].is_file():
        return None
    state=read_json(require_local(project,STATE_NAME))
    _,prior,_,complete=_asr_state_identity(project,target,digest,state)
    if not complete or state.get("job_id",job_id)!=job_id:
        raise WorkflowError("ASR cache registration is not complete")
    # Hash and parse each JSON payload from the same bytes. No second read
    # of the transcript between its hash check and selection of excerpts.
    raw=paths["metadata.json"].read_bytes()
    metadata=json.loads(raw.decode("utf-8-sig"))
    hashes=metadata.get("artifact_sha256") if isinstance(metadata,dict) else None
    if (not isinstance(hashes,dict) or set(hashes)!=set(paths)-{"metadata.json"}
            or metadata.get("source_hash")!=digest or metadata.get("source_size")!=source.get("bytes")):
        raise WorkflowError("ASR cache metadata mismatch")
    evidence={"metadata.json":hashlib.sha256(raw).hexdigest(),
              "segments.json":hashes["segments.json"],"words.json":hashes["words.json"]}
    if plan_evidence is not None and plan_evidence!=evidence:
        raise WorkflowError("ASR Plan evidence mismatch")
    job={"job":str(project),"job_id":job_id,"source_sha256":digest}
    audio=_check_asr_identity(project,target,Path(source["media_path"]),job,prior,metadata,None,
                              evidence_hashes=evidence)
    rows={}
    for name,expected in hashes.items():
        if name in ("segments.json","words.json"):
            raw=paths[name].read_bytes()
            actual=hashlib.sha256(raw).hexdigest()
        else:
            actual=sha256_file(paths[name])
        if actual!=expected:
            raise WorkflowError("ASR cache artifact identity mismatch")
        if name in ("segments.json","words.json"):
            rows[name]=json.loads(raw.decode("utf-8-sig"))
    _check_asr_counts(metadata,rows["words.json"],rows["segments.json"])
    return rows["segments.json"],evidence["segments.json"],audio


def _asr_registration(project, target, source, job, state, metadata, requested_audio, before_registration=None,
                      *, timeline=None):
    from revision_transaction import require_local
    digest=job["source_sha256"]
    relative,prior,index,complete=_asr_state_identity(project,target,digest,state)
    current, _, words = _read_asr_cache(project, source, plan=timeline, expected_metadata=metadata)
    if current != digest:
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: source changed during cache lookup")
    segments=read_json(target/"segments.json")
    _check_asr_counts(metadata,words,segments)
    _check_asr_identity(project,target,source,job,prior,metadata,requested_audio)
    if before_registration is not None:
        before_registration(target, metadata, complete)
    if not complete:
        if state.get("final_master_frozen") or state["status"]=="FINAL_MASTER":
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: frozen Job")
        if not metadata.get("artifact_sha256"):
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: incomplete cache has no artifact hashes")
        state["status"]=STATES[max(index,STATES.index("TRANSCRIBED"))]
        state.setdefault("artifacts",{})["transcript_cache"]=relative
        state["source_hash"]=digest
        # The metadata is the durable input to this state commit. A crash
        # retries the same owned slot without another transcript write.
        metadata_hash=sha256_file(target/"metadata.json")
        pending=require_local(project.resolve(),f".asr-state-{metadata_hash}.pending")
        output=require_local(project.resolve(),STATE_NAME)
        require_write(project,pending,output)
        state["updated_at"]=max(state.get("updated_at") or "",metadata["created_at"])
        payload=(json.dumps(state,ensure_ascii=False,indent=2)+"\n").replace("\n",os.linesep).encode()
        if pending.exists() and not payload.startswith(pending.read_bytes()):
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: staging bytes conflict")
        if not pending.is_file() or pending.read_bytes()!=payload:
            with pending.open("wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        if pending.read_bytes()!=payload:
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: staged state bytes changed")
        pending.replace(output)
    return len(words)


def _cache_asr(project: Path, args: argparse.Namespace, *, before_registration=None) -> dict[str, Any]:
    require_write(project)
    source = Path(args.source).resolve()
    if not source.is_file():
        raise WorkflowError(f"源素材不存在: {source}")
    digest = sha256_file(source)
    target = cache_dir(project, digest)
    from revision_transaction import require_local
    destinations = [target/name for name in
                    ("metadata.json","segments.json","words.json","transcript.txt","language.json")]
    for destination in destinations:
        require_local(project.resolve(),destination.relative_to(project).as_posix())
    require_write(project,*destinations)
    job=_asr_job_identity(project,source,digest)
    state=load_state(project)
    metadata_path = target / "metadata.json"
    requested_audio=getattr(args,"asr_audio_sha256",None)
    if requested_audio is not None and (not isinstance(requested_audio,str) or
                                        not re.fullmatch("[0-9a-f]{64}",requested_audio)):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: invalid audio SHA256")
    timeline_path = getattr(args, "timeline_plan", None)
    timeline = None
    if timeline_path:
        try:
            timeline_raw = Path(timeline_path).read_bytes()
            timeline_sha = hashlib.sha256(timeline_raw).hexdigest()
            timeline = json.loads(timeline_raw.decode("utf-8-sig"), parse_float=str)
            if not isinstance(timeline, dict):
                raise WorkflowError("ASR_REGISTRATION_BLOCKED: invalid timeline Plan")
        except (OSError, ValueError) as exc:
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: cannot read timeline Plan") from exc
    if metadata_path.exists() and not args.force:
        metadata=read_json(metadata_path)
        evidence = metadata.get("word_evidence") or {}
        if not isinstance(evidence, dict) or ("timeline_plan_sha256" in evidence) != bool(timeline_path):
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: word timeline differs from cache")
        if timeline_path and args.words:
            try:
                supplied_sha = sha256_file(Path(args.words))
            except OSError as exc:
                raise WorkflowError("ASR_REGISTRATION_BLOCKED: cannot verify program words") from exc
            if supplied_sha != evidence.get("input_sha256"):
                raise WorkflowError("ASR_REGISTRATION_BLOCKED: program words differ from cache")
        word_count=_asr_registration(project,target,source,job,state,metadata,requested_audio,before_registration,
                                     timeline=timeline)
        return {"cache":"HIT","source_hash":digest,"path":str(target),"whisper_executed":False,
                "words":word_count,"word_level_status":metadata.get("word_level_status",
                "AVAILABLE" if word_count else "WORD_LEVEL_UNAVAILABLE")}
    if (state.get("final_master_frozen") or state["status"]=="FINAL_MASTER"
            or state.get("source_hash") not in (None,digest)
            or state.get("artifacts",{}).get("transcript_cache") not in
               (None,str(target.relative_to(project)))):
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: current Job state conflicts")

    if timeline_path and not args.words:
        raise WorkflowError("ASR_REGISTRATION_BLOCKED: --timeline-plan requires program words")
    if not args.segments and not args.words:
        raise WorkflowError("缓存未命中；必须提供已有 --segments/--words，或由外部 Whisper 生成后再注册")
    segments: list[dict[str, Any]] = []
    if args.segments:
        seg_path = Path(args.segments).resolve()
        segments = parse_srt(seg_path) if seg_path.suffix.lower() == ".srt" else (read_json(seg_path).get("segments", read_json(seg_path)) if isinstance(read_json(seg_path), dict) else read_json(seg_path))
    words: list[dict[str, Any]] = []
    word_evidence=None
    if args.words:
        raw_path=Path(args.words).resolve()
        raw=raw_path.read_bytes()
        try:
            payload=json.loads(raw.decode("utf-8-sig"), parse_float=str if timeline_path else float)
            words = flatten_words(payload, program=bool(timeline_path))
            if timeline_path:
                if not words:
                    raise WorkflowError("PROGRAM_WORD_UNKNOWN: no timed program words")
                geometry_sha, _ = _program_binding(project, source, digest, timeline)
                words = remap_program_words(timeline, words)
        except (AttributeError, TypeError, ValueError) as exc:
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: invalid words or timeline Plan") from exc
        word_evidence={"input_sha256":hashlib.sha256(raw).hexdigest(),"source_sha256":digest,
                       "audio_sha256":getattr(args,"asr_audio_sha256",None),
                       "parsed_count":len(words),
                       "format":"whisper_cpp_token_offsets" if isinstance(payload,dict) and "transcription" in payload else "timed_words"}
        if timeline_path:
            word_evidence["timeline_plan_sha256"] = timeline_sha
            word_evidence["timeline_geometry_sha256"] = geometry_sha
    transcript = "\n".join(str(row.get("text", "")).strip() for row in segments if str(row.get("text", "")).strip())
    if sha256_file(source) != digest:
        raise WorkflowError("ASR source changed before registration")
    write_json(target / "segments.json", segments)
    write_json(target / "words.json", words)
    (target / "transcript.txt").write_text(transcript + ("\n" if transcript else ""), encoding="utf-8")
    write_json(target / "language.json", {"language": args.language})
    metadata = {
        "schema_version": 1,
        "source": str(source),
        "source_hash": digest,
        "source_size": source.stat().st_size,
        "source_mtime_ns": source.stat().st_mtime_ns,
        "created_at": utc_now(),
        "registered_from_existing_transcript": True,
        "whisper_executed": False,
        "segments_count": len(segments),
        "words_count": len(words),
        "complete_source_words": bool(words) and not timeline_path and
                                 (word_evidence or {}).get("format")!="whisper_cpp_token_offsets",
        "word_level_status": "AVAILABLE" if words else "WORD_LEVEL_UNAVAILABLE",
        "word_evidence":word_evidence,
        "registration":{**job,"asr_audio_sha256":(word_evidence or {}).get("audio_sha256")},
        "artifact_sha256":{name:sha256_file(target/name) for name in
                           ("segments.json","words.json","transcript.txt","language.json")},
    }
    write_json(metadata_path, metadata)
    _asr_registration(project,target,source,job,state,metadata,requested_audio,before_registration,
                      timeline=timeline)
    return {"cache": "REGISTERED", "source_hash": digest, "path": str(target), "whisper_executed": False,
            "words": len(words), "segments": len(segments), "word_level_status":metadata["word_level_status"]}


def _asr_cache_paths(project, target):
    from revision_transaction import require_local
    required = ["metadata.json", "segments.json", "words.json", "transcript.txt", "language.json"]
    root=project.resolve()
    return {name:require_local(root,(target/name).relative_to(project).as_posix()) for name in required}


def _read_asr_cache(project, source, *, plan=None, expected_metadata=None):
    """Read and validate exactly the word bytes that the caller will consume."""
    digest = sha256_file(source)
    target = cache_dir(project, digest)
    required = _asr_cache_paths(project,target)
    if not all(path.is_file() for path in required.values()):
        raise WorkflowError(f"ASR cache MISS: {digest}；禁止隐式重复 Whisper，请先运行 cache-asr")
    metadata = read_json(target / "metadata.json")
    if ((expected_metadata is not None and metadata != expected_metadata)
            or metadata.get("source_hash") != digest or metadata.get("source_size") != source.stat().st_size):
        raise WorkflowError("ASR cache 损坏或与源素材不一致")
    raw = required["words.json"].read_bytes()
    try:
        words = json.loads(raw.decode("utf-8-sig"))
    except ValueError as exc:
        raise WorkflowError("ASR cache invalid words") from exc
    if not isinstance(words, list) or any(not isinstance(word, dict) for word in words):
        raise WorkflowError("ASR cache invalid word records")
    hashes=metadata.get("artifact_sha256")
    if hashes is not None and (not isinstance(hashes, dict) or set(hashes)!=set(required)-{"metadata.json"} or
            any((hashlib.sha256(raw).hexdigest() if name == "words.json" else sha256_file(required[name]))
                != expected for name,expected in hashes.items()) or len(words)!=metadata.get("words_count")):
        raise WorkflowError("ASR cache artifact identity mismatch")
    evidence = metadata.get("word_evidence") or {}
    if not isinstance(evidence, dict):
        raise WorkflowError("ASR cache invalid word evidence")
    if (any("segment_id" in w for w in words) or "timeline_plan_sha256" in evidence
            or "timeline_geometry_sha256" in evidence):
        if (not hashes or not words or metadata.get("complete_source_words") is not False
                or evidence.get("source_sha256") != digest or evidence.get("parsed_count") != len(words)
                or not all(isinstance(evidence.get(key), str) and re.fullmatch("[0-9a-f]{64}", evidence[key])
                           for key in ("input_sha256", "timeline_plan_sha256", "timeline_geometry_sha256"))):
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: unbound program words; re-register with --timeline-plan")
        if plan is None:
            from revision_transaction import require_local
            plan = read_json(require_local(project.resolve(), PLAN_NAME))
        binding, windows = _program_binding(project, source, digest, plan)
        if binding != evidence["timeline_geometry_sha256"]:
            raise WorkflowError("ASR_REGISTRATION_BLOCKED: word timeline geometry differs from cache")
        bounds = {sid: (start + offset, stop + offset) for start, stop, offset, sid in windows}
        for row in words:
            try:
                lower, upper = bounds[row["segment_id"]]
                start, end = parse_rational(row["start"]), parse_rational(row["end"])
            except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
                raise WorkflowError("ASR_REGISTRATION_BLOCKED: unbound word owner or interval") from exc
            if (type(row["segment_id"]) not in (str, int) or not lower <= start < end <= upper
                    or not _spoken_text(row.get("word", ""))):
                raise WorkflowError("ASR_REGISTRATION_BLOCKED: mapped word outside its cut")
    return digest, target, words


def find_cache(project: Path, source: Path) -> tuple[str, Path]:
    digest, target, _ = _read_asr_cache(project, source)
    return digest, target


def _plan_word_groups(project, source, plan):
    digest, target, rows = _read_asr_cache(project, source, plan=plan)
    groups = {}
    for row in rows:
        groups.setdefault(row.get("segment_id"), []).append(row)
    # Native source words apply to every occurrence. Mapped words belong to one.
    for sid, group in groups.items():
        groups[sid] = flatten_words(group)
        if sid is not None and len(groups[sid]) != len(group):
            raise WorkflowError("PROGRAM_WORD_UNKNOWN: mapped interval lost at source-clock precision")
    return digest, target, groups


def decision_for_segment(segment: dict[str, Any]) -> str:
    raw = str(segment.get("decision", segment.get("edit_decision", "KEEP"))).upper()
    return raw if raw in DECISIONS else "CHECK"


def parse_rational(value: Any) -> Fraction:
    """将整数、有限浮点数或有理数字符串严格解析为精确 Fraction。"""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"非法时间数值: {value!r}")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"非有限时间数值: {value!r}")
        return Fraction(str(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("空时间字符串")
        return Fraction(text)
    raise ValueError(f"不支持的时间类型: {type(value).__name__}")


def format_rational(value: Fraction, *, preserve_style_from: Any = None, max_decimals: int = 6) -> float | str:
    """有限十进制小数保持 float（兼容既有 JSON 契约），无限小数保持精确有理数字符串。"""
    scale = 10 ** max_decimals
    if isinstance(preserve_style_from, str) and "/" in preserve_style_from:
        return str(value)
    if (value * scale).denominator == 1:
        return float(value)
    return str(value)


def protection_for_segment(segment: dict[str, Any], words: list[dict[str, Any]]) -> list[list[float]]:
    spec = segment.get("spec") or {}
    start, end = float(parse_rational(spec.get("in_sec", 0))), float(parse_rational(spec.get("out_sec", 0)))
    own = [word for word in words if word["end"] > start and word["start"] < end]
    if not own:
        return []
    first, last = own[0], own[-1]
    # Protection represents proven voiced material; validation forbids a cut
    # from crossing it. Small exterior handles preserve consonant attack/tail.
    return [[round(max(start, first["start"] - 0.04), 6), round(min(end, last["end"] + 0.08), 6)]]


def validate_plan(plan: dict[str, Any]) -> list[str]:
    from t04_contract import SamplingContractError, declared_sampling

    errors = []
    try:
        declared_sampling(plan)
    except SamplingContractError as exc:
        errors.append(str(exc))
    ids = set()
    for index, segment in enumerate(plan.get("segments", [])):
        sid = str(segment.get("id", ""))
        if not sid or sid in ids:
            errors.append(f"segments[{index}] id 缺失或重复")
        ids.add(sid)
        decision = decision_for_segment(segment)
        if decision not in DECISIONS:
            errors.append(f"{sid}: 非法 decision {decision}")
        spec = segment.get("spec") or {}
        try:
            start, end = parse_rational(spec["in_sec"]), parse_rational(spec["out_sec"])
            if start < 0 or end <= start:
                errors.append(f"{sid}: 非法剪口 {start}..{end}")
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            if decision != "DELETE":
                errors.append(f"{sid}: 缺少 spec.in_sec/out_sec")
            continue
        for protect in segment.get("protect", []):
            try:
                if not isinstance(protect, list) or len(protect) != 2:
                    raise ValueError("protect must be pair")
                p_start, p_end = parse_rational(protect[0]), parse_rational(protect[1])
                if p_start < start or p_end > end or p_end <= p_start:
                    errors.append(f"{sid}: PROTECT 越界或非法 {protect}")
            except (TypeError, ValueError, ZeroDivisionError):
                errors.append(f"{sid}: PROTECT 越界或非法 {protect}")
    for entity in plan.get("entities", []):
        if entity.get("type") not in ENTITY_TYPES:
            errors.append(f"entity {entity.get('id')}: 非法 type {entity.get('type')}")
            continue
        if entity.get("type") == "SUBTITLE" and ("start" in entity or "end" in entity):
            sid = str(entity.get("id", ""))
            if not isinstance(entity.get("text"), str) or not entity["text"].strip():
                errors.append(f"entity {sid}: 字幕文本不能为空")
            try:
                s_val = parse_rational(entity.get("start"))
                e_val = parse_rational(entity.get("end"))
                if s_val < 0 or e_val <= s_val:
                    errors.append(f"entity {sid}: 字幕时间非法或倒挂 {s_val}..{e_val}")
            except (TypeError, ValueError, ZeroDivisionError):
                errors.append(f"entity {sid}: 字幕起止时间解析失败")
    return errors


def command_migrate_plan(args: argparse.Namespace) -> dict[str, Any]:
    project = project_path(args.project)
    require_write(project)
    if (project / STATE_NAME).exists() and load_state(project)["status"] == "FINAL_MASTER":
        raise WorkflowError("FINAL_MASTER 已冻结；禁止重新迁移主 Plan")
    previous_master_path = project / PLAN_NAME
    previous_master = read_json(previous_master_path) if previous_master_path.exists() else None
    legacy_path = Path(args.plan).resolve() if args.plan else project / "plan.json"
    if not legacy_path.is_file():
        raise WorkflowError(f"现有 Plan 不存在: {legacy_path}")
    existing = read_json(legacy_path)
    master = copy.deepcopy(existing)
    source = source_from_plan(project, master)
    digest, cached, word_groups = _plan_word_groups(project, source, master)
    master["master_edit_plan_version"] = 1
    master["source"] = str(source.relative_to(project)) if source.is_relative_to(project) else str(source)
    master["source_hash"] = digest
    master["legacy_plan"] = str(legacy_path.relative_to(project)) if legacy_path.is_relative_to(project) else str(legacy_path)
    master["workflow"] = {
        "primary_line": "edit",
        "delivery": "source_led",
        "plan_is_source_of_truth": True,
        "asr_cache": str(cached.relative_to(project)),
    }
    role_compat = {"opening": "hook", "ending": "cta"}
    for segment in master.get("segments", []):
        if segment.get("role") in role_compat:
            segment["legacy_role"] = segment["role"]
            segment["role"] = role_compat[segment["role"]]
        segment["decision"] = decision_for_segment(segment)
        words = word_groups.get(segment.get("id"), word_groups.get(None, []))
        segment.setdefault("protect", protection_for_segment(segment, words))
        segment.setdefault("reason", segment.get("editorial_reason", "从兼容 plan 迁移"))
    segments_by_id = {str(row.get("id")): row for row in master.get("segments", [])}
    for reference in master.get("references", []):
        reference.setdefault("intent_basis", "user")
        reference.setdefault("roles", ["content", "identity", "motion", "timing", "audio"])
        reference.setdefault("may_change", ["trim", "order", "scale", "subtitle burn-in"])
        if not reference.get("temporal_anchors"):
            anchors = []
            for segment_id in reference.get("target_segment_ids", []):
                segment = segments_by_id.get(str(segment_id), {})
                spec = segment.get("spec") or {}
                if "in_sec" in spec and "out_sec" in spec:
                    anchors.append({
                        "source_start_sec": spec["in_sec"],
                        "source_end_sec": spec["out_sec"],
                        "target_segment_id": segment_id,
                    })
            reference["temporal_anchors"] = anchors
    entities = master.setdefault("entities", [])
    tracks = master.setdefault("tracks", {})
    captions = tracks.get("captions") if isinstance(tracks, dict) else None
    if isinstance(captions, dict) and captions.get("source"):
        captions.setdefault("from", str(captions["source"]))
        if not any(row.get("id") == "SUBTITLE_TRACK" for row in entities):
            entities.append({
                "id": "SUBTITLE_TRACK",
                "type": "SUBTITLE",
                "source": captions["source"],
                "sync_basis": captions.get("sync_basis", "existing_project_timing"),
            })
    narration = tracks.get("narration") if isinstance(tracks, dict) else None
    if isinstance(narration, dict):
        for index, line in enumerate(narration.get("segments", []), 1):
            entity_id = str(line.get("id", f"NARRATION_{index:03d}"))
            if not any(row.get("id") == entity_id for row in entities):
                entities.append({"id": entity_id, "type": "NARRATION", **line})
    music = tracks.get("music") if isinstance(tracks, dict) else None
    if isinstance(music, dict) and music.get("path") and not any(row.get("id") == "AUDIO_MUSIC" for row in entities):
        entities.append({"id": "AUDIO_MUSIC", "type": "AUDIO", "source": music["path"], "gain": music.get("volume")})
    master.setdefault("patch_revision", 0)
    errors = validate_plan(master)
    if errors:
        raise WorkflowError("MASTER_EDIT_PLAN 校验失败:\n- " + "\n- ".join(errors))
    write_json(project / PLAN_NAME, master)
    state = load_state(project)
    state["status"] = STATES[max(STATES.index(state["status"]), STATES.index("PLANNED"))]
    state.setdefault("artifacts", {})["master_edit_plan"] = PLAN_NAME
    state["plan_hash"] = sha256_json(master)
    if (
        previous_master
        and state.get("artifacts", {}).get("audio_preview")
        and audio_plan_hash(previous_master) == audio_plan_hash(master)
    ):
        state["audio_preview_plan_hash"] = audio_plan_hash(master)
    save_state(project, state)
    return {"plan": str(project / PLAN_NAME), "segments": len(master.get("segments", [])), "protected_segments": sum(bool(row.get("protect")) for row in master.get("segments", [])), "source_hash": digest}


def load_master(project: Path) -> dict[str, Any]:
    path = project / PLAN_NAME
    if not path.is_file():
        raise WorkflowError(f"缺少 {PLAN_NAME}")
    plan = read_json(path)
    errors = validate_plan(plan)
    if errors:
        raise WorkflowError("Plan 校验失败:\n- " + "\n- ".join(errors))
    return plan


def active_keep_segments(plan: dict[str, Any]) -> list[dict[str, Any]]:
    checks = [row.get("id") for row in plan.get("segments", []) if decision_for_segment(row) == "CHECK"]
    if checks:
        raise WorkflowError("存在未解决 CHECK，禁止自动剪辑: " + ", ".join(map(str, checks)))
    return sorted([row for row in plan.get("segments", []) if decision_for_segment(row) == "KEEP"], key=lambda row: int(row.get("order", 0)))


def verify_cut_protection(segment: dict[str, Any]) -> None:
    spec = segment["spec"]
    start, end = Fraction(str(spec["in_sec"])), Fraction(str(spec["out_sec"]))
    for p_start, p_end in segment.get("protect", []):
        ps, pe = Fraction(str(p_start)), Fraction(str(p_end))
        if ps < start < pe or ps < end < pe:
            raise WorkflowError(f"{segment['id']} 剪口侵入 PROTECT {p_start}..{p_end}")


def run(command: list[str]) -> None:
    try:
        subprocess.run(command, check=True)
    except FileNotFoundError as exc:
        raise WorkflowError(f"找不到命令: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        raise WorkflowError(f"命令执行失败 ({exc.returncode}): {' '.join(command[:8])}") from exc


def command_audio_preview(args: argparse.Namespace) -> dict[str, Any]:
    from chunk_cache import ChunkCacheError
    from t05_audio_contract import produce, publication_inputs, receipt_path

    project = project_path(args.project)
    require_write(project)
    require_no_pending_patch_recovery(project)
    publication = publication_inputs(project)
    plan = load_master(project)
    source = source_from_plan(project, plan)
    manifest_path = project / "job_manifest.json"
    manifest = read_json(manifest_path) if manifest_path.is_file() else {}
    explicit_non_dialogue = (plan.get("workflow", {}).get("content_profile") == "non_dialogue"
        and manifest.get("studio_task", {}).get("brief", {}).get("content_profile") == "non_dialogue"
        and manifest.get("studio_task", {}).get("task_hash") == plan.get("asset_task_hash"))
    if not explicit_non_dialogue:
        find_cache(project, source)  # hard speech-cache gate; never invoke Whisper here
    segments = active_keep_segments(plan)
    if not segments:
        raise WorkflowError("没有 KEEP 段落")
    for segment in segments:
        verify_cut_protection(segment)
    requested = Path(args.output).absolute() if args.output else None
    try:
        output, record, hit = produce(project, plan, requested)
    except ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc
    pcm = record["aac"]["effective_pcm"]
    duration = pcm["sample_count"] / pcm["sample_rate"]
    state = load_state(project)
    if publication_inputs(project) != publication:
        raise WorkflowError("T05 audio Plan or STATE changed before preview registration")
    state.setdefault("artifacts", {})["audio_preview"] = str(output.relative_to(project)) if output.is_relative_to(project) else str(output)
    state["audio_preview_plan_hash"] = audio_plan_hash(plan)
    state["dirty_scopes"] = sorted(set(state.get("dirty_scopes", [])) | {"audio", "cut", "semantic"})
    save_state(project, state)
    return {"output": str(output), "duration_sec": duration, "segments": len(segments),
            "audio_receipt": str(receipt_path(output)), "audio_cache_hit": hit,
            "asr_reused": not explicit_non_dialogue, "speech_asr": "NOT_REQUIRED_NON_DIALOGUE" if explicit_non_dialogue else "REUSED", "whisper_executed": False}


def probe_duration(path: Path) -> float:
    proc = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)], check=True, capture_output=True, text=True)
    return round(float(proc.stdout.strip()), 3)


def video_fps(path: Path) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=avg_frame_rate", "-of", "default=nw=1:nk=1", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    raw = proc.stdout.strip()
    if "/" in raw:
        numerator, denominator = raw.split("/", 1)
        return float(numerator) / float(denominator)
    return float(raw)


def boundary_audio_metrics(source: Path, at: float) -> dict[str, Any]:
    start = max(0.0, at - 0.08)
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start:.6f}", "-i", str(source), "-t", "0.16", "-vn", "-af", "volumedetect", "-f", "null", "NUL"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise WorkflowError(f"无法分析剪口音频能量: {at:.6f}")
    mean_match = re.search(r"mean_volume:\s*(-?(?:inf|\d+(?:\.\d+)?))\s*dB", proc.stderr, re.I)
    max_match = re.search(r"max_volume:\s*(-?(?:inf|\d+(?:\.\d+)?))\s*dB", proc.stderr, re.I)

    def level(match: re.Match[str] | None) -> float:
        if not match or match.group(1).lower() == "-inf":
            return -120.0
        return float(match.group(1))

    mean_db, max_db = level(mean_match), level(max_match)
    return {"window_sec": 0.16, "mean_db": mean_db, "max_db": max_db, "silence": max_db <= -45.0}


def command_audit_cuts(args: argparse.Namespace) -> dict[str, Any]:
    project = project_path(args.project)
    require_write(project)
    if load_state(project)["status"] == "FINAL_MASTER":
        raise WorkflowError("FINAL_MASTER 已冻结；禁止改写剪口证据")
    plan = load_master(project)
    source = source_from_plan(project, plan)
    _, _, word_groups = _plan_word_groups(project, source, plan)
    fps = video_fps(source)
    checks = 0
    boundaries_count = 0
    keeps = active_keep_segments(plan)
    joins = set()
    for i, (left, right) in enumerate(zip(keeps, keeps[1:])):
        ls, rs = left["spec"], right["spec"]
        if (left.get("source") == right.get("source") and ls.get("input_id") == rs.get("input_id")
                and parse_rational(ls["out_sec"]) == parse_rational(rs["in_sec"])
                and "program_in_sec" in left and "program_in_sec" in right
                and parse_rational(left["program_in_sec"]) + parse_rational(ls["out_sec"])
                - parse_rational(ls["in_sec"]) == parse_rational(right["program_in_sec"])):
            joins.update(((i, "out"), (i+1, "in")))
    for i, segment in enumerate(keeps):
        spec = segment["spec"]
        words = word_groups.get(segment.get("id"), word_groups.get(None, []))
        evidence = segment.setdefault("evidence", {})
        cut_basis = {"semantic_decision": "KEEP", "fps": round(fps, 6), "boundaries": {}}
        for label, at in (("in", float(parse_rational(spec["in_sec"]))), ("out", float(parse_rational(spec["out_sec"])))):
            frame_index = round(at * fps)
            frame_time = frame_index / fps
            clearance = min(
                (min(abs(at - word["start"]), abs(at - word["end"])) for word in words),
                default=999.0,
            )
            exact = parse_rational(spec[label + "_sec"])
            intrudes = any(parse_rational(a) < exact < parse_rational(b) for a, b in segment.get("protect", []))
            continuous = (i, label) in joins
            inside = any(w["start"] < at < w["end"] and _spoken_text(w.get("word", ""))
                         for w in words)
            audio = boundary_audio_metrics(source, at)
            safe = continuous or (not intrudes and not inside and (audio["silence"] or clearance >= 0.04))
            if not safe:
                checks += 1
            boundaries_count += 1
            cut_basis["boundaries"][label] = {
                "requested_sec": at,
                "nearest_frame_sec": round(frame_time, 6),
                "frame_error_sec": round(abs(at - frame_time), 6),
                "word_clearance_sec": round(clearance, 6),
                "continuous_source": continuous,
                "inside_spoken_word": inside,
                "protect_intrusion": intrudes,
                "audio": audio,
                "safe": safe,
            }
        evidence["cut_basis"] = cut_basis
    write_json(project / PLAN_NAME, plan)
    state = load_state(project)
    state["plan_hash"] = sha256_json(plan)
    state["cut_audit"] = {"at": utc_now(), "boundaries": boundaries_count, "checks": checks, "fps": fps}
    state["dirty_scopes"] = sorted(set(state.get("dirty_scopes", [])) | {"cut"})
    save_state(project, state)
    return {"boundaries": boundaries_count, "cut_checks": checks, "fps": round(fps, 6), "plan": str(project / PLAN_NAME)}


def locate(plan: dict[str, Any], collection: str, item_id: str) -> dict[str, Any]:
    item = next((row for row in plan.get(collection, []) if str(row.get("id")) == item_id), None)
    if item is None:
        raise WorkflowError(f"找不到 {collection} id={item_id}")
    return item


TIMELINE_START_KEYS = ("start", "start_sec", "timeline_start")
TIMELINE_END_KEYS = ("end", "end_sec", "timeline_end")
TIMELINE_DURATION_KEYS = ("duration", "target_sec")


def timeline_start_key(item: dict[str, Any]) -> str | None:
    return next((key for key in TIMELINE_START_KEYS if item.get(key) is not None), None)


def _prepared_broll_fps(entity: dict[str, Any], plan: dict[str, Any] | None = None, project: Path | None = None) -> Fraction | None:
    """获取 prepared_sampling B-roll 声明的目标帧率（按 prepared_sampling -> 收据 -> Plan timing_contract 顺序）。"""
    ref = entity.get("prepared_sampling")
    if not isinstance(ref, dict):
        return None
    raw_fps = ref.get("fps")
    if raw_fps is None and project is not None and ref.get("path"):
        try:
            rec_path = (project / str(ref["path"])).resolve()
            if rec_path.is_file() and rec_path.is_relative_to(project.resolve()):
                rec = read_json(rec_path)
                raw_fps = rec.get("fps") or (rec.get("sampling") or {}).get("target", {}).get("fps")
        except Exception:
            raw_fps = None
    if raw_fps is None and isinstance(plan, dict):
        cc_cfg = plan.get("chunk_cache") or {}
        tc = cc_cfg.get("timing_contract") or {}
        rs = cc_cfg.get("render_settings") or {}
        raw_fps = tc.get("fps") or rs.get("fps_rational") or rs.get("fps")
    if raw_fps is None:
        return None
    try:
        if isinstance(raw_fps, dict) and "num" in raw_fps and "den" in raw_fps:
            return Fraction(int(raw_fps["num"]), int(raw_fps["den"]))
        return parse_rational(raw_fps)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _exact_item_value(value: Any, rate: Fraction | None) -> Fraction:
    if rate is not None:
        from broll_sampling import _time
        return _time(value, rate)
    return parse_rational(value)


def item_placement(item: dict[str, Any], *, rate: Fraction | None = None) -> tuple[Fraction, Fraction] | None:
    """统一解析实体的 [start, end) 精确有理数区间，兼容 start/end、start_sec/duration、timeline_start/target_sec。"""
    start_key = timeline_start_key(item)
    if start_key is None:
        return None
    try:
        start = _exact_item_value(item[start_key], rate)
        end_key = next((key for key in TIMELINE_END_KEYS if item.get(key) is not None), None)
        if end_key is not None:
            end = _exact_item_value(item[end_key], rate)
        else:
            dur_key = next((key for key in TIMELINE_DURATION_KEYS if item.get(key) is not None), None)
            if dur_key is None:
                return None
            end = start + _exact_item_value(item[dur_key], rate)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return (start, end) if 0 <= start < end else None


def shift_timeline_item(item: dict[str, Any], at: Fraction, delta: Fraction, *, preserve_duration: bool = False, rate: Fraction | None = None) -> None:
    """Shift a placed item. Timed audio and prepared B-roll keep exact duration."""
    start_key = timeline_start_key(item)
    if start_key is None:
        return
    start = _exact_item_value(item[start_key], rate)
    end_key = next((key for key in TIMELINE_END_KEYS if item.get(key) is not None), None)
    margin = Fraction(1, 10**9)
    if start >= at - margin:
        keys = (start_key, end_key) if end_key else (start_key,)
    elif not preserve_duration and end_key and _exact_item_value(item[end_key], rate) > at + margin:
        keys = (end_key,)
    else:
        return
    for key in keys:
        old = item[key]
        value = _exact_item_value(old, rate) + delta
        if preserve_duration:
            if rate is not None and type(old) is float:
                from broll_sampling import _time
                as_float = float(value)
                item[key] = as_float if _time(as_float, rate) == value else str(value)
            else:
                item[key] = format_rational(value, preserve_style_from=old)
        else:
            item[key] = format_rational(value)


def audio_track_items(plan: dict[str, Any]):
    """Yield persisted timed audio rows with the identities used by the mixer."""
    tracks = plan.get("tracks") or {}
    for name in ("music", "narration", "audio"):
        track = tracks.get(name) or []
        rows = track.get("segments", [track]) if isinstance(track, dict) else track
        for index, row in enumerate(rows, 1):
            if name == "narration":
                default = f"NARRATION_{index:03d}"
            else:
                default = row.get("asset_id", "AUDIO_MUSIC" if name == "music" else f"AUDIO_{index:03d}")
            yield row.get("id", default), row


def record_timeline_offset(plan: dict[str, Any], at: Fraction, delta: Fraction) -> None:
    """Record the offset required by file-backed timeline tracks such as ASS."""
    plan.setdefault("timeline_offsets", []).append({
        "at_sec": format_rational(at),
        "delta_sec": format_rational(delta),
        "reason": "update_cut_boundary",
    })


def apply_patch_to_plan(plan: dict[str, Any], patch: dict[str, Any], *, project: Path | None = None) -> list[str]:
    op = patch.get("op")
    if op not in PATCH_SCOPES:
        raise WorkflowError(f"不支持 Patch op: {op}")
    if "embedded_audio_sha256" in plan and op in {"set_audio_gain", "move_narration"}:
        raise WorkflowError("已混入素材池的声音需要重新准备素材池并核对语音证据")
    if op == "update_cut_boundary":
        segment = locate(plan, "segments", str(patch.get("segment_id")))
        old = copy.deepcopy(segment["spec"])
        old_in = parse_rational(old["in_sec"])
        old_out = parse_rational(old["out_sec"])
        old_duration = old_out - old_in
        segment_program_start = parse_rational(segment.get("program_in_sec", 0))
        try:
            new_in = parse_rational(patch["new_start"]) if "new_start" in patch else old_in
            new_out = parse_rational(patch["new_end"]) if "new_end" in patch else old_out
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            raise WorkflowError(f"{segment['id']} 非法剪口数值") from exc
        if new_in < 0 or new_out <= new_in:
            raise WorkflowError(f"{segment['id']} 非法剪口边界 {new_in}..{new_out}")
        candidate_spec = copy.deepcopy(old)
        if "new_start" in patch:
            candidate_spec["in_sec"] = format_rational(new_in, preserve_style_from=patch["new_start"])
        if "new_end" in patch:
            candidate_spec["out_sec"] = format_rational(new_out, preserve_style_from=patch["new_end"])
        # 前置校验保护区与跨切口 prepared B-roll，失败时保证原 Plan 零修改、零类型变化
        verify_cut_protection({**segment, "spec": candidate_spec})
        new_duration = new_out - new_in
        delta = new_duration - old_duration
        old_program_end = segment_program_start + old_duration
        margin = Fraction(1, 10**9)
        if (new_in, new_out) != (old_in, old_out):
            for entity in plan.get("entities", []):
                join = entity.get("primary_join")
                if not isinstance(join, dict):
                    continue
                if (segment["id"] in (join.get("left_id"), join.get("right_id"))
                        or (delta and parse_rational(entity["end"]) > old_program_end)):
                    raise WorkflowError("剪口或其前序时长有变化，请移除并重新准备主轨叠化")
        if abs(delta) > margin:
            for entity in plan.get("entities", []):
                if entity.get("type") == "BROLL" and "prepared_sampling" in entity:
                    b_rate = _prepared_broll_fps(entity, plan, project)
                    placed = item_placement(entity, rate=b_rate)
                    if placed is None:
                        raise WorkflowError(f"prepared B-roll {entity.get('id')} 缺少合法时间区间")
                    b_start, b_end = placed
                    if b_start < old_program_end - margin and b_end > old_program_end + margin:
                        raise WorkflowError(
                            f"prepared B-roll {entity.get('id')} spans modified cut boundary; re-prepare required"
                        )
        # Never keep an old text alignment when a cut removes or truncates its source words.
        turns = plan.get("dialogue_turns") or []
        shifted = []
        if turns and (new_in, new_out) != (old_in, old_out):
            for turn in turns:
                a, b = parse_rational(turn["start"]), parse_rational(turn["end"])
                if b <= segment_program_start:
                    continue
                if a >= old_program_end:
                    offset = delta
                elif (a < segment_program_start or b > old_program_end
                      or a - segment_program_start + old_in < new_in
                      or b - segment_program_start + old_in > new_out):
                    raise WorkflowError("DIALOGUE_REALIGN_REQUIRED: 剪口改变对白覆盖，请从原文重建话轮和字幕")
                else:
                    offset = old_in - new_in
                    if offset and any(e.get("type") == "SUBTITLE" for e in plan.get("entities", [])):
                        raise WorkflowError("DIALOGUE_REALIGN_REQUIRED: 改变入点须一同重建字幕")
                if offset:
                    shifted.append((turn, format_rational(a + offset), format_rational(b + offset)))
        # 全部校验通过后再原子应用变更
        for turn, a, b in shifted:
            turn.update(start=a, end=b)
        segment["spec"] = candidate_spec
        segment["target_sec"] = format_rational(new_duration, preserve_style_from=segment.get("target_sec"))
        if abs(delta) > margin:
            for later in plan.get("segments", []):
                if later is not segment and parse_rational(later.get("program_in_sec", -1)) > segment_program_start:
                    later["program_in_sec"] = format_rational(
                        parse_rational(later["program_in_sec"]) + delta,
                        preserve_style_from=later.get("program_in_sec"),
                    )
            embedded = "embedded_audio_sha256" in plan
            audio_items = {} if embedded else {id(row): row for _, row in audio_track_items(plan)}
            for entity in plan.get("entities", []):
                if entity.get("type") in {"NARRATION", "AUDIO"}:
                    if not embedded:
                        audio_items[id(entity)] = entity
                elif entity.get("type") == "BROLL" and "prepared_sampling" in entity:
                    b_rate = _prepared_broll_fps(entity, plan, project)
                    shift_timeline_item(entity, old_program_end, delta, preserve_duration=True, rate=b_rate)
                else:
                    shift_timeline_item(entity, old_program_end, delta)
            for row in audio_items.values():
                shift_timeline_item(row, old_program_end, delta, preserve_duration=True)
            for boundary in plan.get("safe_boundaries", []):
                if isinstance(boundary, dict) and boundary.get("time") is not None and parse_rational(boundary["time"]) >= old_program_end - margin:
                    boundary["time"] = format_rational(parse_rational(boundary["time"]) + delta, preserve_style_from=boundary.get("time"))
            record_timeline_offset(plan, old_program_end, delta)
            if "total_target_sec" in plan:
                plan["total_target_sec"] = format_rational(
                    parse_rational(plan["total_target_sec"]) + delta,
                    preserve_style_from=plan.get("total_target_sec"),
                )
    elif op == "replace_broll":
        item = locate(plan, "entities", str(patch.get("segment_id")))
        if item.get("type") != "BROLL":
            raise WorkflowError("目标不是 BROLL")
        new_source = patch.get("source")
        if not isinstance(new_source, str) or not new_source.strip():
            raise WorkflowError("replace_broll 缺少合法 source")
        from t04_contract import CLOCK_ALIASES, picture_clock_issue
        if (CLOCK_ALIASES | {"time_transform", "in_sec", "out_sec", "parents"}).intersection(patch):
            raise WorkflowError("BROLL_SAMPLING_MISMATCH: 补充画面时钟需重新准备")
        candidate = copy.deepcopy(item)
        same_source = new_source == item.get("source")
        candidate["source"] = new_source
        if patch.get("prepared_sampling") is not None:
            candidate["prepared_sampling"] = copy.deepcopy(patch["prepared_sampling"])
        elif not same_source:
            candidate.pop("prepared_sampling", None)
        elif "prepared_sampling" in patch and "prepared_sampling" in item:
            raise WorkflowError("BROLL_SAMPLING_MISMATCH: 同一预处理画面不能删除原有来源凭证")
        for field in ("effect", "second", "second_in", "source_in", "primary_join", "reason",
                      "semantic_relation", "source_basis", "timing_basis", "evidence_ids"):
            if field in patch:
                if patch[field] is None:
                    candidate.pop(field, None)
                else:
                    candidate[field] = copy.deepcopy(patch[field])
        issue = picture_clock_issue(candidate)
        if issue:
            code = "BROLL_SAMPLING_MISMATCH" if "prepared_sampling" in candidate else "BROLL_PREPARED_SAMPLING_REQUIRED"
            raise WorkflowError(f"{code}: {issue}")
        if project is not None and "prepared_sampling" in candidate:
            from broll_sampling import validate
            from chunk_cache import ChunkCacheError
            try:
                config = plan.get("chunk_cache") or {}
                timing = config.get("timing_contract") or {}
                settings = config.get("render_settings") or {}
                fps = timing.get("fps") or settings.get("fps_rational") or settings.get("fps")
                validate(project, candidate, fps, plan=plan)
            except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
                    ZeroDivisionError, ChunkCacheError) as error:
                raise WorkflowError(f"BROLL_SAMPLING_MISMATCH: {error}") from error
        has_semantic = all(str(candidate.get(key) or "").strip() for key in ("semantic_relation", "reason"))
        candidate["semantic_review_status"] = "EXPLAINED_PENDING_VISUAL_QA" if has_semantic else "PENDING_SEMANTIC_REVIEW"
        item.clear()
        item.update(candidate)
    elif op == "replace_subtitle":
        item = locate(plan, "entities", str(patch.get("subtitle_id")))
        if item.get("type") != "SUBTITLE":
            raise WorkflowError("目标不是 SUBTITLE")
        item["text"] = patch["text"]
    elif op == "set_audio_gain":
        track = str(patch.get("track"))
        tracks = plan.setdefault("tracks", {})
        current = tracks.setdefault(track, {})
        if not isinstance(current, dict):
            raise WorkflowError(f"track {track} 不是对象，无法局部设置 gain")
        current["gain_db"] = float(patch["value"])
    elif op == "move_narration":
        item = locate(plan, "entities", str(patch.get("id")))
        if item.get("type") != "NARRATION":
            raise WorkflowError("目标不是 NARRATION")
        matches = [row for identifier, row in audio_track_items(plan) if identifier == item["id"]]
        if len(matches) > 1:
            raise WorkflowError(f"旁白轨道身份重复: {item['id']}")
        placement = matches[0] if matches else item
        key = timeline_start_key(placement)
        new_start_val = parse_rational(patch["new_start"])
        if new_start_val < 0:
            raise WorkflowError(f"旁白起始时间非法: {new_start_val}")
        placed_before = item_placement(placement)
        if placed_before is not None:
            dur = placed_before[1] - placed_before[0]
        else:
            dur = parse_rational(placement.get("duration", 0))
        new_end_val = new_start_val + dur
        allow_overlap = bool(
            patch.get("allow_dialogue_overlap")
            or item.get("allow_dialogue_overlap")
            or placement.get("allow_dialogue_overlap")
            or item.get("mix_mode") == "ducking_approved"
            or placement.get("mix_mode") == "ducking_approved"
        )
        if not allow_overlap and dur > 0:
            margin = Fraction(1, 10**9)
            for seg in active_keep_segments(plan):
                spec = seg.get("spec") or {}
                if "in_sec" not in spec or "out_sec" not in spec:
                    continue
                seg_in = parse_rational(spec["in_sec"])
                seg_prog_in = parse_rational(seg.get("program_in_sec", 0))
                for prot in seg.get("protect", []):
                    if not isinstance(prot, list) or len(prot) != 2:
                        continue
                    p_prog_start = seg_prog_in + (parse_rational(prot[0]) - seg_in)
                    p_prog_end = seg_prog_in + (parse_rational(prot[1]) - seg_in)
                    if new_start_val < p_prog_end - margin and new_end_val > p_prog_start + margin:
                        raise WorkflowError(
                            f"DIALOGUE_TRACK_CONFLICT: 旁白 {item['id']} [{new_start_val}..{new_end_val}] "
                            f"与采访保护区 {seg.get('id')} [{p_prog_start}..{p_prog_end}] 重叠"
                        )
        if key is None:
            key = "start_sec" if "duration" in placement else "start"
            placement[key] = 0.0
        start = Fraction(str(placement[key]))
        shift_timeline_item(placement, start, new_start_val - start, preserve_duration=True)
        if placement is not item:
            for key in (*TIMELINE_START_KEYS, *TIMELINE_END_KEYS, "duration"):
                if key in placement:
                    item[key] = placement[key]
                else:
                    item.pop(key, None)
    elif op == "replace_asset":
        item_id = str(patch.get("id"))
        item = locate(plan, "entities", item_id)
        item["source"] = patch["source"]
    plan["patch_revision"] = int(plan.get("patch_revision", 0)) + 1
    plan["updated_at"] = utc_now()
    return PATCH_SCOPES[op]


def require_no_pending_patch_recovery(project: Path) -> None:
    sentinel = project / RECOVERY_SENTINEL
    if sentinel.is_file():
        detail = ""
        try:
            info = json.loads(sentinel.read_text(encoding="utf-8-sig"))
            reason = info.get("reason") or info.get("error") or ""
            if reason:
                detail = f" ({reason})"
        except Exception:
            detail = ""
        raise WorkflowError(
            f"PATCH_RECOVERY_REQUIRED: 上次补丁提交中断且未完成恢复{detail}；禁止继续执行，请先检查并恢复一致状态: {sentinel}"
        )


def _read_manifest_if_present(project: Path | None) -> dict[str, Any] | None:
    if project is None:
        return None
    path = project / MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        data = read_json(path)
    except WorkflowError:
        return None
    return data if isinstance(data, dict) else None


def _has_subtitles(plan: dict[str, Any]) -> bool:
    captions = (plan.get("tracks") or {}).get("captions")
    if isinstance(captions, dict):
        if any(captions.get(key) for key in ("source", "path", "events", "items")):
            return True
    elif captions:
        return True
    return any(isinstance(row, dict) and row.get("type") == "SUBTITLE" for row in plan.get("entities", []))


def _has_narration(plan: dict[str, Any]) -> bool:
    narration = (plan.get("tracks") or {}).get("narration")
    if narration:
        return True
    return any(isinstance(row, dict) and row.get("type") == "NARRATION" for row in plan.get("entities", []))


def _has_broll(plan: dict[str, Any]) -> bool:
    return any(isinstance(row, dict) and row.get("type") == "BROLL" for row in plan.get("entities", []))


def _has_audio_content(plan: dict[str, Any]) -> bool:
    if active_keep_segments(plan):
        return True
    if any(audio_track_items(plan)):
        return True
    return any(isinstance(row, dict) and row.get("type") in {"NARRATION", "AUDIO"} for row in plan.get("entities", []))


def _is_non_dialogue_plan(project: Path | None, plan: dict[str, Any]) -> bool:
    if _has_narration(plan):
        return False
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    if workflow.get("content_profile") == "non_dialogue":
        return True
    manifest = _read_manifest_if_present(project)
    if manifest:
        brief = ((manifest.get("studio_task") or {}).get("brief") or {})
        if isinstance(brief, dict) and brief.get("content_profile") == "non_dialogue":
            return True
    return False


def _is_intentional_silence_plan(project: Path | None, plan: dict[str, Any]) -> bool:
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    if workflow.get("audio_policy") == "intentional_silence":
        return True
    manifest = _read_manifest_if_present(project)
    if manifest:
        brief = ((manifest.get("studio_task") or {}).get("brief") or {})
        if isinstance(brief, dict) and brief.get("audio_policy") == "intentional_silence":
            return True
    return False


def _is_qa_status(value: Any, allowed: set[str]) -> bool:
    return isinstance(value, str) and value in allowed


def _is_exact_zero(value: Any) -> bool:
    return type(value) is int and value == 0


def _safe_str_scope_set(raw: Any) -> tuple[set[str], bool]:
    if raw is None:
        return set(), True
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        return set(), False
    return set(raw), True


def _check_exemption_blockers(
    project: Path | None,
    plan: dict[str, Any] | None,
    qa: dict[str, Any],
    dirty: set[str] | None = None,
) -> list[str]:
    checks = qa.get("checks")
    if not isinstance(checks, dict):
        return []
    blockers: list[str] = []
    if _is_qa_status(checks.get("sanity"), {"NOT_REQUIRED"}):
        blockers.append("QA_EXEMPTION_UNSUPPORTED:sanity")
    if plan is None:
        return blockers
    has_subs = _has_subtitles(plan)
    has_narr = _has_narration(plan)
    has_broll = _has_broll(plan)
    has_audio = _has_audio_content(plan)
    non_dialogue = _is_non_dialogue_plan(project, plan)
    intentional_silence = _is_intentional_silence_plan(project, plan)
    for name, status in sorted(checks.items(), key=lambda item: str(item[0])):
        if not isinstance(name, str) or not _is_qa_status(status, {"NOT_REQUIRED"}) or name == "sanity":
            continue
        if name in {"subtitle_mapping", "subtitle_text", "subtitle_sync"}:
            if has_subs:
                blockers.append(f"QA_EXEMPTION_UNSUPPORTED:{name}")
        elif name in {"cut_pronunciation", "semantic_continuity", "speech_semantics", "semantic"}:
            if not non_dialogue:
                blockers.append(f"QA_EXEMPTION_UNSUPPORTED:{name}")
        elif name == "loudness":
            if has_audio and not intentional_silence:
                blockers.append(f"QA_EXEMPTION_UNSUPPORTED:{name}")
        elif name in {"audio_transition", "audio_decode", "audio_duration", "audio", "peak"}:
            if has_audio and not intentional_silence:
                blockers.append(f"QA_EXEMPTION_UNSUPPORTED:{name}")
        elif name in {"narration_timing", "dialogue_conflict"}:
            if has_narr:
                blockers.append(f"QA_EXEMPTION_UNSUPPORTED:{name}")
        elif name == "broll_semantic":
            if has_broll:
                blockers.append(f"QA_EXEMPTION_UNSUPPORTED:{name}")
        elif name in {"coverage", "visual_continuity", "asset_decode"}:
            if has_broll or active_keep_segments(plan):
                blockers.append(f"QA_EXEMPTION_UNSUPPORTED:{name}")
        else:
            exemptions = qa.get("exemptions") if isinstance(qa.get("exemptions"), dict) else {}
            if not exemptions.get(name):
                blockers.append(f"QA_EXEMPTION_UNSUPPORTED:{name}")
    metrics = qa.get("metrics") if isinstance(qa.get("metrics"), dict) else {}
    if dirty and metrics.get("visual_qa") == "NOT_REQUIRED":
        if any(scope in dirty for scope in ("broll_semantic", "visual_continuity", "coverage")) and (has_broll or active_keep_segments(plan)):
            blockers.append("QA_EXEMPTION_UNSUPPORTED:visual_qa")
    return blockers


def _director_script_path() -> Path:
    return Path(__file__).resolve().parent.parent / "modules/video-director-agent/director.py"


def _workflow_script_path() -> Path:
    return Path(__file__).resolve()


def _delta_qa_payload(project: Path, plan: dict[str, Any], scopes: list[str]) -> dict[str, Any]:
    ordered_scopes = sorted(set(scopes))
    checks = {scope: "PENDING" for scope in ordered_scopes}
    checks["sanity"] = "PENDING"
    return {
        "schema_version": 1,
        "mode": "delta",
        "generated_at": utc_now(),
        "plan_hash": sha256_json(plan),
        "changed_scopes": ordered_scopes,
        "checks": checks,
        "metrics": {
            "semantic_checks": 0,
            "cut_checks": 0,
            "subtitle_errors": 0,
            "missing_assets": 0,
            "audio_errors": 0,
            "render_decode": "PENDING",
            "visual_qa": "PENDING" if any(scope in ordered_scopes for scope in ("broll_semantic", "visual_continuity", "coverage")) else "NOT_REQUIRED",
        },
    }


def build_resume_next_action(project: Path, state: dict[str, Any], plan_hash: str | None = None) -> dict[str, Any]:
    resume_cmd = [sys.executable, str(_director_script_path()), "resume", "--job", str(project)]
    return {
        "kind": "DIRECTOR_RESUME",
        "phase": "RESUME",
        "executable_now": True,
        "plan_hash": plan_hash or state.get("plan_hash"),
        "dirty_scopes": list(state.get("dirty_scopes", [])),
        "command": resume_cmd,
        "resume_command": resume_cmd,
        "steps": [
            {
                "step": "resume_director",
                "status": "READY",
                "executable_now": True,
                "description": "增量 QA 已关闭，可直接恢复 Director 流程",
                "command": resume_cmd,
            }
        ],
    }


def build_delta_qa_next_action(
    project: Path,
    plan: dict[str, Any] | None,
    state: dict[str, Any],
    qa: dict[str, Any] | None,
    blockers: list[str] | None = None,
) -> dict[str, Any]:
    plan_hash = sha256_json(plan) if isinstance(plan, dict) else state.get("plan_hash")
    plan_rev = int(plan.get("patch_revision", 0)) if isinstance(plan, dict) else None
    dirty = sorted(set(state.get("dirty_scopes", [])))
    qa_path = project / QA_NAME
    delta_cmd = [sys.executable, str(_workflow_script_path()), "delta-qa", "--project", str(project)]
    stop_cmd = [sys.executable, str(_workflow_script_path()), "stop-check", "--project", str(project)]
    resume_cmd = [sys.executable, str(_director_script_path()), "resume", "--job", str(project)]
    need_generate = (
        not isinstance(qa, dict)
        or not isinstance(qa.get("mode"), str)
        or qa.get("mode") not in VALID_QA_MODES
        or (plan_hash is not None and qa.get("plan_hash") != plan_hash)
    )
    checks = qa.get("checks") if isinstance(qa, dict) and isinstance(qa.get("checks"), dict) else {}
    metrics = qa.get("metrics") if isinstance(qa, dict) and isinstance(qa.get("metrics"), dict) else {}
    pending_checks = sorted(
        str(scope) for scope in (set(dirty) | {str(k) for k in checks})
        if not _is_qa_status(checks.get(scope), {"PASS", "NOT_REQUIRED"})
    )
    failed_checks = sorted(str(scope) for scope, status in checks.items() if _is_qa_status(status, {"FAIL"}))
    exemption_blockers = _check_exemption_blockers(project, plan, qa, set(dirty)) if isinstance(qa, dict) else []
    required_metrics: list[str] = []
    if not _is_qa_status(metrics.get("render_decode"), {"PASS"}):
        required_metrics.append("render_decode")
    if not _is_qa_status(metrics.get("visual_qa"), {"PASS", "NOT_REQUIRED"}) or "QA_EXEMPTION_UNSUPPORTED:visual_qa" in exemption_blockers:
        required_metrics.append("visual_qa")
    for key in ("semantic_checks", "cut_checks", "subtitle_errors", "missing_assets", "audio_errors"):
        val = metrics.get(key)
        if val is not None and not _is_exact_zero(val):
            required_metrics.append(key)
    material_preview_required = (
        isinstance(plan, dict)
        and not _is_non_dialogue_plan(project, plan)
        and "human_material_preview" not in (plan.get("readiness") or {})
    )
    has_evidence_gaps = bool(pending_checks or failed_checks or exemption_blockers or required_metrics)
    if need_generate:
        phase = "GENERATE_DELTA_QA"
        executable_now = True
        primary_command = delta_cmd
        steps = [
            {
                "step": "generate_delta_qa",
                "status": "REQUIRED",
                "executable_now": True,
                "description": "QA.json 缺失、模式非法或与当前计划版本不匹配，先生成增量 QA 清单",
                "command": delta_cmd,
            },
            {
                "step": "collect_evidence",
                "status": "PENDING",
                "executable_now": False,
                "description": "按新生成的 QA.json 补齐受影响范围的实测与人工核查依据",
                "pending_checks": sorted(set(dirty) | {"sanity"}),
                "material_preview_required": material_preview_required,
            },
            {
                "step": "verify_stop_check",
                "status": "PENDING",
                "executable_now": False,
                "description": "证据齐备后运行 stop-check 关闭 dirty_scopes",
                "command": stop_cmd,
            },
            {
                "step": "resume_director",
                "status": "PENDING",
                "executable_now": False,
                "description": "门禁关闭后恢复 Director 流程",
                "command": resume_cmd,
            },
        ]
    elif has_evidence_gaps:
        phase = "COLLECT_EVIDENCE"
        executable_now = False
        primary_command = stop_cmd
        evidence_step: dict[str, Any] = {
            "step": "collect_evidence",
            "status": "REQUIRED",
            "executable_now": False,
            "description": "先补齐受影响范围的实测/核查依据并写入 QA.json，再执行 stop-check（切勿未补依据反复运行 stop-check）",
            "pending_checks": pending_checks,
            "failed_checks": failed_checks,
            "unsupported_exemptions": [item.split(":", 1)[1] for item in exemption_blockers if ":" in item],
            "required_metrics": required_metrics,
            "material_preview_required": material_preview_required,
        }
        if state.get("artifacts", {}).get("audio_preview"):
            evidence_step["audio_qa_command"] = [sys.executable, str(_workflow_script_path()), "qa-audio", "--project", str(project)]
        steps = [
            {
                "step": "generate_delta_qa",
                "status": "DONE",
                "executable_now": False,
                "description": "已生成绑定当前 plan_hash 的 QA.json",
                "command": delta_cmd,
            },
            evidence_step,
            {
                "step": "verify_stop_check",
                "status": "NEXT_AFTER_EVIDENCE",
                "executable_now": False,
                "description": "补齐上述依据后运行 stop-check 校验并关闭 dirty_scopes",
                "command": stop_cmd,
            },
            {
                "step": "resume_director",
                "status": "NEXT_AFTER_STOP_CHECK",
                "executable_now": False,
                "description": "stop-check 通过后恢复 Director",
                "command": resume_cmd,
            },
        ]
    else:
        phase = "VERIFY_AND_CLOSE"
        executable_now = True
        primary_command = stop_cmd
        steps = [
            {
                "step": "generate_delta_qa",
                "status": "DONE",
                "executable_now": False,
                "description": "QA.json 已绑定当前 plan_hash",
                "command": delta_cmd,
            },
            {
                "step": "collect_evidence",
                "status": "DONE",
                "executable_now": False,
                "description": "所有受影响检查项与指标均已满足",
                "pending_checks": [],
                "required_metrics": [],
                "material_preview_required": material_preview_required,
            },
            {
                "step": "verify_stop_check",
                "status": "READY",
                "executable_now": True,
                "description": "可直接执行 stop-check 校验并关闭 dirty_scopes",
                "command": stop_cmd,
            },
            {
                "step": "resume_director",
                "status": "NEXT_AFTER_STOP_CHECK",
                "executable_now": False,
                "description": "stop-check 通过后恢复 Director",
                "command": resume_cmd,
            },
        ]
    action: dict[str, Any] = {
        "kind": "DELTA_QA_REQUIRED",
        "phase": phase,
        "executable_now": executable_now,
        "plan_hash": plan_hash,
        "plan_revision": plan_rev,
        "dirty_scopes": dirty,
        "qa_path": str(qa_path),
        "command": primary_command,
        "generate_command": delta_cmd,
        "verify_command": stop_cmd,
        "resume_command": resume_cmd,
        "steps": steps,
    }
    if blockers is not None:
        action["blockers"] = list(blockers)
    return action


def _semantic_plan_copy(plan: dict[str, Any]) -> dict[str, Any]:
    semantic = copy.deepcopy(plan)
    semantic.pop("updated_at", None)
    for row in semantic.get("segments", []):
        if isinstance(row, dict) and row.get("evidence"):
            row["evidence"].pop("cut_basis", None)
            if row["evidence"] == {}:
                row.pop("evidence", None)
    return semantic


def _write_bytes_atomic(path: Path, payload: bytes) -> None:
    require_path_write(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".workflow-", delete=False, mode="wb") as handle:
        temporary = Path(handle.name)
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def _rollback_transaction(snapshots: dict[Path, bytes | None], created: list[Path]) -> list[str]:
    failures: list[str] = []
    for path in reversed(created):
        if path in snapshots:
            continue
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            failures.append(f"unlink {path}: {exc}")
    for path, raw in reversed(list(snapshots.items())):
        try:
            if raw is None:
                if path.exists():
                    path.unlink()
            else:
                _write_bytes_atomic(path, raw)
        except Exception as exc:
            failures.append(f"restore {path}: {exc}")
    return failures


def _load_patch_journal(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _canonical_patch_body(patch: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in patch.items() if k not in PATCH_META_KEYS}


def _sync_director_manifest_next_action(project: Path, next_action: dict[str, Any]) -> None:
    manifest_path = project / MANIFEST_NAME
    if not manifest_path.is_file():
        return
    if managed_marker(project) and not has_revision_writer(project):
        return
    manifest = read_json(manifest_path)
    if manifest.get("state") == "FINALIZED":
        return
    manifest["next_action"] = next_action
    manifest["updated_at"] = utc_now()
    write_json(manifest_path, manifest)


DELIVERY_REPORT_NAME = "delivery_report.md"
DELIVERY_MANIFEST_NAME = "delivery_manifest.json"


def _archive_existing_delivery(
    project: Path,
    *,
    old_rev: int | None,
    old_plan_hash: str | None,
    created_files: list[Path] | None = None,
) -> dict[str, str]:
    """将根目录旧交付报告/清单无损归档至 history/delivery/，绝不销毁历史证据（N83）。"""
    archived: dict[str, str] = {}
    rep_path = project / DELIVERY_REPORT_NAME
    man_path = project / DELIVERY_MANIFEST_NAME
    if not rep_path.is_file() and not man_path.is_file():
        return archived
    hist_dir = project / "history/delivery"
    hist_dir.mkdir(parents=True, exist_ok=True)
    tag_rev = f"rev{old_rev}" if old_rev is not None else "rev_unknown"
    tag_hash = str(old_plan_hash)[:12] if old_plan_hash else "nohash"
    if man_path.is_file():
        try:
            old_man = read_json(man_path)
            if isinstance(old_man, dict):
                if old_man.get("plan_revision") is not None:
                    tag_rev = f"rev{old_man['plan_revision']}"
                if old_man.get("plan_hash"):
                    tag_hash = str(old_man["plan_hash"])[:12]
        except Exception:
            pass
    for kind, src, ext in (("report", rep_path, "md"), ("manifest", man_path, "json")):
        if not src.is_file():
            continue
        raw = src.read_bytes()
        raw_sha = hashlib.sha256(raw).hexdigest()[:8]
        dst = hist_dir / f"delivery_{kind}-{tag_rev}-{tag_hash}-{raw_sha}.{ext}"
        if not dst.exists():
            _write_bytes_atomic(dst, raw)
            if created_files is not None:
                created_files.append(dst)
        archived[kind] = dst.relative_to(project).as_posix()
    return archived


def _list_historical_deliveries(project: Path) -> list[dict[str, Any]]:
    hist_dir = project / "history/delivery"
    if not hist_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for hp in sorted(hist_dir.glob("delivery_manifest-*.json")):
        try:
            hd = read_json(hp)
            if isinstance(hd, dict):
                rows.append({
                    "archive_path": hp.relative_to(project).as_posix(),
                    "plan_revision": hd.get("plan_revision"),
                    "plan_hash": hd.get("plan_hash"),
                    "review": hd.get("review"),
                    "delivery_status": hd.get("delivery_status", "HISTORICAL"),
                })
        except Exception:
            continue
    return rows


def _invalidate_stale_delivery(
    project: Path,
    *,
    old_rev: int | None,
    old_plan_hash: str | None,
    plan: dict[str, Any],
    manifest: dict[str, Any],
    dirty_scopes: list[str],
    reason: str,
    created_files: list[Path] | None = None,
) -> dict[str, str]:
    """修改/撤回/恢复后立即归档旧交付，并以绑定当前版本的 NOT_READY 交付占位覆盖根目录文件（N83）。"""
    rep_path = project / DELIVERY_REPORT_NAME
    man_path = project / DELIVERY_MANIFEST_NAME
    if not rep_path.is_file() and not man_path.is_file():
        return {}
    archived = _archive_existing_delivery(
        project,
        old_rev=old_rev,
        old_plan_hash=old_plan_hash,
        created_files=created_files,
    )
    new_hash = sha256_json(plan)
    new_rev = int(plan.get("patch_revision", 0))
    now_ts = utc_now()
    hist_deliveries = _list_historical_deliveries(project)
    superseded_manifest = {
        "schema_version": 1,
        "job_id": manifest.get("job_id"),
        "state": manifest.get("state"),
        "source_url": manifest.get("source_url"),
        "delivery_status": "NOT_READY",
        "stale_delivery_detected": False,
        "superseded_reason": reason,
        "superseded_at": now_ts,
        "superseded_previous": {
            "plan_revision": old_rev,
            "plan_hash": old_plan_hash,
            "archived_files": archived,
        },
        "plan_revision": new_rev,
        "plan_hash": new_hash,
        "review": None,
        "certification": {
            "status": "NOT_AVAILABLE",
            "certified": False,
            "error": reason,
        },
        "candidate_token": None,
        "exact_approval_phrases": [],
        "dimensions": {
            "technical_qa": {
                "status": "FAIL_OR_PENDING" if dirty_scopes else "NOT_RUN",
                "dirty_scopes": list(dirty_scopes),
                "failed_or_pending": {s: "PENDING" for s in dirty_scopes},
                "blockers": ["CANDIDATE_NOT_READY_FOR_CURRENT_PLAN"],
            },
            "text_evidence": {
                "full_transcript_understood": (((manifest.get("stages") or {}).get("research") or {}).get("result") or {}).get("full_transcript_understood"),
                "creative_contract_bound": bool(manifest.get("cinematic_intelligence")),
            },
            "perception_and_independent_review": {
                "full_audio_heard": (((manifest.get("stages") or {}).get("research") or {}).get("result") or {}).get("full_audio_heard"),
                "continuous_audiovisual_viewing": "HUMAN_REQUIRED",
                "delivery_state": "NOT_RUN",
                "reviewer_verdict": "NOT_RUN",
            },
            "human_approval": {
                "status": "PENDING_HUMAN_APPROVAL",
                "approved_at": None,
            },
        },
        "historical_deliveries": hist_deliveries,
        "next_action": copy.deepcopy(manifest.get("next_action")),
        "test_only": bool(manifest.get("test_only")),
    }
    report_lines = [
        "# AI Video Director",
        "",
        f"Job: {manifest.get('job_id')}",
        "",
        f"状态: {manifest.get('state')} (当前候选未就绪 / NOT_READY)",
        "",
        f"来源: {manifest.get('source_url')}",
        "",
        f"计划版本: rev={new_rev} | plan_hash={new_hash}",
        "",
        f"交付状态: NOT_READY — {reason}",
        "当前无绑定本版计划的候选视频，旧版交付报告、候选引用与批准已作废并归档至历史目录（绝不继承给当前版本）。",
        f"已归档历史交付: {json.dumps(archived, ensure_ascii=False)}",
        "",
        "## 验收状态分离面板",
        f"- 技术检查 (Technical QA): {'FAIL_OR_PENDING' if dirty_scopes else 'NOT_RUN'} | dirty_scopes={dirty_scopes or '[]'}",
        "- 看听与独立审查 (Perception & Independent Review): continuous_audiovisual_viewing=HUMAN_REQUIRED | delivery_state=NOT_RUN | reviewer_verdict(原判)=NOT_RUN",
        "- 人工批准 (Human Approval): PENDING_HUMAN_APPROVAL",
        "",
        "下一动作: " + json.dumps(manifest.get("next_action"), ensure_ascii=False),
    ]
    write_json(man_path, superseded_manifest)
    _write_bytes_atomic(rep_path, ("\n".join(report_lines) + "\n").replace("\n", os.linesep).encode("utf-8"))
    return archived


def _maybe_director_validate(project: Path, candidate: dict[str, Any], manifest: dict[str, Any]) -> None:
    if manifest.get("schema_version") != 1 or not isinstance(manifest.get("state"), str):
        return
    source_manifest = project / "source_manifest.json"
    research_run = project / "research/run.json"
    if not manifest.get("studio_task") and not (source_manifest.is_file() and research_run.is_file()):
        return
    director_dir = str(_director_script_path().parent)
    if director_dir not in sys.path:
        sys.path.insert(0, director_dir)
    try:
        import director as vd
    except ImportError:
        return
    if manifest.get("state") not in vd.STATES:
        return
    d = vd.Director(project)
    try:
        d.validate(candidate)
    except vd.DirectorError as exc:
        raise WorkflowError(str(exc)) from exc


def apply_patch_commit(
    project: Path,
    patch: dict[str, Any],
    *,
    validator: Any = None,
    expected_plan_hash: str | None = None,
    expected_revision: int | None = None,
    idempotency_key: str | None = None,
    audit_source: str = "video_workflow",
) -> dict[str, Any]:
    project = project_path(project)
    require_write(project)
    if not isinstance(patch, dict):
        raise WorkflowError("Patch 必须是 JSON 对象")
    expected_hash = expected_plan_hash if expected_plan_hash is not None else patch.get("expected_plan_hash")
    expected_rev = expected_revision if expected_revision is not None else patch.get("expected_revision")
    idem_key = idempotency_key if idempotency_key is not None else patch.get("idempotency_key")
    clean_patch = _canonical_patch_body(patch)
    try:
        lock_ctx = job_lock(project)
    except Exception as exc:
        raise WorkflowError(str(exc)) from exc
    try:
        with lock_ctx:
            require_no_pending_patch_recovery(project)
            state = load_state(project)
            if state["status"] == "FINAL_MASTER" or state.get("final_master_frozen"):
                raise WorkflowError("FINAL_MASTER 已冻结；如需修改必须创建新的项目版本")
            manifest_path = project / MANIFEST_NAME
            has_manifest = manifest_path.is_file()
            manifest = read_json(manifest_path) if has_manifest else None
            if has_manifest:
                if (manifest.get("operator_hold") or {}).get("active"):
                    raise WorkflowError("USER_HOLD_DUPLICATE_TOPIC: production is paused by the user")
                if manifest.get("state") == "FINALIZED":
                    raise WorkflowError("FINAL_MASTER 已冻结；如需修改必须创建新的项目版本")
            journal_path = project / PATCH_LOG
            existing_journal = _load_patch_journal(journal_path)
            if idem_key is not None:
                idem_str = str(idem_key)
                for row in reversed(existing_journal):
                    if row.get("idempotency_key") == idem_str:
                        if _canonical_patch_body(row.get("patch", {})) != clean_patch:
                            raise WorkflowError(f"IDEMPOTENCY_KEY_CONFLICT: {idem_str} 已被不同 Patch 使用")
                        current_plan = load_master(project)
                        return {
                            "applied": clean_patch.get("op"),
                            "revision": int(row.get("revision", current_plan.get("patch_revision", 0))),
                            "qa_scopes": list(row.get("qa_scopes", [])),
                            "plan_hash": row.get("after"),
                            "idempotent_replay": True,
                            "chunk_impact": None,
                        }
            plan = load_master(project)
            before_plan = copy.deepcopy(plan)
            before = sha256_json(plan)
            current_rev = int(plan.get("patch_revision", 0))
            if expected_hash is not None and str(expected_hash) != before:
                raise WorkflowError(
                    f"PLAN_VERSION_CONFLICT: expected_plan_hash={expected_hash} actual={before}"
                )
            if expected_rev is not None and int(expected_rev) != current_rev:
                raise WorkflowError(
                    f"PLAN_VERSION_CONFLICT: expected_revision={expected_rev} actual={current_rev}"
                )
            scopes = apply_patch_to_plan(plan, clean_patch, project=project)
            audio_changed = audio_plan_hash(plan) != audio_plan_hash(before_plan)
            if audio_changed and isinstance(plan.get("readiness"), dict):
                plan["readiness"].pop("human_material_preview", None)
            errors = validate_plan(plan)
            if errors:
                raise WorkflowError("Patch 后 Plan 非法:\n- " + "\n- ".join(errors))
            if validator is not None:
                validator(plan)
            elif has_manifest:
                _maybe_director_validate(project, plan, manifest)
            after = sha256_json(plan)
            if before == after:
                raise WorkflowError("Patch 没有产生实际变化")

            # 在内存准备完整提交物与旧字节快照，确保单次原子落盘与失败完整回滚
            plan_path = project / PLAN_NAME
            state_path = project / STATE_NAME
            qa_path = project / QA_NAME
            delivery_rep_path = project / DELIVERY_REPORT_NAME
            delivery_man_path = project / DELIVERY_MANIFEST_NAME
            snapshots: dict[Path, bytes | None] = {}
            tracked = [plan_path, journal_path, state_path]
            if has_manifest:
                tracked.extend([qa_path, manifest_path, delivery_rep_path, delivery_man_path])
            for target in tracked:
                snapshots[target] = target.read_bytes() if target.is_file() else None
            created_files: list[Path] = []

            record: dict[str, Any] = {
                "at": utc_now(),
                "patch": clean_patch,
                "before": before,
                "after": after,
                "revision": int(plan.get("patch_revision", 0)),
                "qa_scopes": list(scopes),
                "source": audit_source,
            }
            if idem_key is not None:
                record["idempotency_key"] = str(idem_key)
            existing_raw = snapshots[journal_path].decode("utf-8-sig") if snapshots[journal_path] is not None else ""
            if existing_raw and not existing_raw.endswith("\n"):
                existing_raw += "\n"
            new_journal_bytes = (existing_raw + json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")

            next_state = copy.deepcopy(state)
            next_state["plan_hash"] = after
            next_state["plan_revision"] = int(plan.get("patch_revision", 0))
            next_state["dirty_scopes"] = sorted(set(next_state.get("dirty_scopes", [])) | set(scopes))
            next_state["stop_rule"] = {"stop": False, "reason": "new_patch"}
            if audio_changed and isinstance(next_state.get("artifacts"), dict):
                # 音频计划变化后解除旧版 audio_preview 绑定（旧文件保留不删），避免后续新计划重算音频时触发 T05 旧事务冲突
                next_state["artifacts"].pop("audio_preview", None)

            new_qa = _delta_qa_payload(project, plan, next_state["dirty_scopes"]) if has_manifest else None

            try:
                if has_manifest:
                    before_plan_file_hash = sha256_file(plan_path)
                    hist_before = project / "history" / ("plan-" + before_plan_file_hash[:16] + ".json")
                    if not hist_before.exists():
                        write_json(hist_before, before_plan)
                        created_files.append(hist_before)
                    patch_copy = project / "patches" / (sha256_json(clean_patch)[:16] + ".json")
                    if not patch_copy.exists():
                        write_json(patch_copy, clean_patch)
                        created_files.append(patch_copy)

                write_json(plan_path, plan)
                _write_bytes_atomic(journal_path, new_journal_bytes)
                save_state(project, next_state)

                if has_manifest:
                    write_json(qa_path, new_qa)
                    semantic = _semantic_plan_copy(plan)
                    semantic_hash = sha256_json(semantic)
                    hist_semantic = project / "history" / ("plan-" + semantic_hash[:24] + ".json")
                    if not hist_semantic.exists():
                        write_json(hist_semantic, semantic)
                        created_files.append(hist_semantic)
                    stage_inputs = {"plan_semantic_hash": semantic_hash}
                    stage_key = sha256_json({
                        "version": manifest.get("version", "1.0.0"),
                        "stage": "plan",
                        "inputs": stage_inputs,
                    })
                    now_ts = utc_now()
                    next_manifest = copy.deepcopy(manifest)
                    prev_state = next_manifest.get("state")
                    next_manifest["state"] = "REVISING"
                    next_manifest.pop("approval", None)
                    old_review = next_manifest.pop("review", None)
                    old_ind = next_manifest.pop("independent_review", None)
                    if old_review or old_ind:
                        hist_rev_list = next_manifest.setdefault("historical_reviews", [])
                        hist_rev_list.append({
                            "superseded_at": now_ts,
                            "plan_revision": current_rev,
                            "plan_hash": before,
                            "review": old_review,
                            "independent_review": old_ind,
                        })
                    next_manifest["plan_revision"] = int(plan.get("patch_revision", 0))
                    next_manifest.setdefault("stages", {})["plan"] = {
                        "input": stage_inputs,
                        "outputs": [str(hist_semantic)],
                        "status": "DONE",
                        "error": None,
                        "evidence": [{"kind": "Director semantic plan", "canonical": str(plan_path)}],
                        "dependencies": ["asset_prepare"] if next_manifest.get("studio_task") else ["research", "source"],
                        "cache_key": stage_key,
                        "checkpoint": "committed",
                        "completed_at": now_ts,
                        "attempts": 0,
                        "result": {"canonical": str(plan_path), "semantic_hash": semantic_hash},
                        "output_hashes": {str(hist_semantic): sha256_file(hist_semantic)},
                    }
                    next_manifest["next_action"] = build_delta_qa_next_action(project, plan, next_state, new_qa)
                    audit = next_manifest.setdefault("audit", [])
                    audit.append({
                        "at": now_ts,
                        "action": "state",
                        "previous": prev_state,
                        "current": "REVISING",
                        "reason": "Patch 已提交，等待受影响范围增量 QA",
                    })
                    audit.append({
                        "at": now_ts,
                        "action": "patch",
                        "source": audit_source,
                        "payload": clean_patch,
                        "result": {
                            "applied": clean_patch["op"],
                            "revision": int(plan.get("patch_revision", 0)),
                            "qa_scopes": list(scopes),
                            "plan_hash": after,
                        },
                    })
                    next_manifest["updated_at"] = now_ts
                    write_json(manifest_path, next_manifest)
                    _invalidate_stale_delivery(
                        project,
                        old_rev=current_rev,
                        old_plan_hash=before,
                        plan=plan,
                        manifest=next_manifest,
                        dirty_scopes=next_state["dirty_scopes"],
                        reason=f"计划已更新至 rev={int(plan.get('patch_revision', 0))} ({clean_patch.get('op')})，旧版交付与批准已作废",
                        created_files=created_files,
                    )
            except Exception as exc:
                rollback_errors = _rollback_transaction(snapshots, created_files)
                if rollback_errors:
                    try:
                        write_json(project / RECOVERY_SENTINEL, {
                            "schema_version": 1,
                            "at": utc_now(),
                            "reason": "patch_commit_and_rollback_failed",
                            "error": f"{type(exc).__name__}: {exc}",
                            "rollback_errors": rollback_errors,
                            "before_plan_hash": before,
                            "attempted_plan_hash": after,
                        })
                    except Exception:
                        pass
                    raise WorkflowError(
                        f"PATCH_RECOVERY_REQUIRED: 补丁提交中断且自动回滚失败: {exc}; rollback={rollback_errors}"
                    ) from exc
                raise

            chunk_impact = None
            try:
                from chunk_cache import mark_patch_dirty

                chunk_impact = mark_patch_dirty(project, clean_patch, before_plan, plan)
            except ImportError:
                pass
            return {
                "applied": clean_patch["op"],
                "revision": int(plan.get("patch_revision", 0)),
                "qa_scopes": list(scopes),
                "plan_hash": after,
                "audio_changed": audio_changed,
                "chunk_impact": chunk_impact,
            }
    except _JobLockError as exc:
        raise WorkflowError(f"CONCURRENT_WRITE_CONFLICT: {exc}") from exc


def command_apply_patch(args: argparse.Namespace) -> dict[str, Any]:
    project = project_path(args.project)
    require_write(project)
    patch = read_json(Path(args.patch).resolve())
    return apply_patch_commit(
        project,
        patch,
        expected_plan_hash=getattr(args, "expected_plan_hash", None),
        expected_revision=getattr(args, "expected_revision", None),
        idempotency_key=getattr(args, "idempotency_key", None),
        audit_source="video_workflow",
    )


def command_delta_qa(args: argparse.Namespace) -> dict[str, Any]:
    project = project_path(args.project)
    require_write(project)
    try:
        with job_lock(project):
            require_no_pending_patch_recovery(project)
            state = load_state(project)
            plan = load_master(project)
            scopes = sorted(set(state.get("dirty_scopes", [])))
            if args.change:
                unknown = [item for item in args.change if item not in PATCH_SCOPES]
                if unknown:
                    raise WorkflowError("未知变更类型: " + ", ".join(unknown))
                scopes = sorted(set(scopes) | {scope for change in args.change for scope in PATCH_SCOPES[change]})
            qa = _delta_qa_payload(project, plan, scopes)
            write_json(project / QA_NAME, qa)
            if (project / MANIFEST_NAME).is_file():
                _sync_director_manifest_next_action(project, build_delta_qa_next_action(project, plan, state, qa))
            return {"qa": str(project / QA_NAME), "checks": sorted(qa["checks"]), "full_qa": False}
    except _JobLockError as exc:
        raise WorkflowError(f"CONCURRENT_WRITE_CONFLICT: {exc}") from exc


def command_qa_audio(args: argparse.Namespace) -> dict[str, Any]:
    from chunk_cache import ChunkCacheError, mux_file_hash
    from t05_audio_contract import mux_input_snapshot, publication_inputs, require_audio

    project = project_path(args.project)
    require_write(project)
    require_no_pending_patch_recovery(project)
    publication = publication_inputs(project)
    qa_path = project / QA_NAME
    qa_stamp = mux_file_hash(qa_path)
    state = load_state(project)
    raw = state.get("artifacts", {}).get("audio_preview")
    if not raw:
        raise WorkflowError("STATE 中没有 audio_preview")
    audio = Path(raw)
    if not audio.is_absolute():
        audio = project / audio
    plan = load_master(project)
    try:
        audio, receipt = require_audio(project, plan, audio)
        audio_stamp = mux_input_snapshot(project, audio, receipt)
    except ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc
    pcm = receipt["aac"]["effective_pcm"]
    duration = pcm["sample_count"] / pcm["sample_rate"]
    keep_segments = active_keep_segments(plan)
    for segment in keep_segments:
        verify_cut_protection(segment)
    expected = float(sum((parse_rational(row["spec"]["out_sec"]) - parse_rational(row["spec"]["in_sec"]) for row in keep_segments), Fraction(0)))
    cut_checks = 0
    for segment in keep_segments:
        boundaries = segment.get("evidence", {}).get("cut_basis", {}).get("boundaries", {})
        if set(boundaries) != {"in", "out"}:
            cut_checks += 1
        else:
            cut_checks += sum(not bool(item.get("safe")) for item in boundaries.values())
    errors = 0 if abs(duration - expected) <= max(0.25, len(plan.get("segments", [])) * 0.03) else 1
    qa = read_json(qa_path) if qa_path.exists() else {"schema_version": 1, "mode": "delta",
        "plan_hash": sha256_json(plan), "checks": {}, "metrics": {}}
    if qa.get("mode") == "delta" and qa.get("plan_hash") != sha256_json(plan):
        raise WorkflowError("Delta QA 与当前 Plan 不匹配，请重新生成受影响的检查范围")
    if qa.get("mode") == "pre_render":
        qa["plan_hash"] = sha256_json(plan)
    qa.setdefault("checks", {})["audio_decode"] = "PASS"
    qa["checks"]["audio_duration"] = "PASS" if not errors else "FAIL"
    # This measurement only establishes technical decode and timing. Keep
    # listening, story, peak and loudness checks for their respective reviewers.
    if qa["checks"].get("audio") == "PENDING":
        qa["checks"]["audio"] = "FAIL" if errors else "PASS"
    metrics = qa.setdefault("metrics", {})
    metrics.update({"audio_errors": errors, "cut_checks": cut_checks})
    if qa.get("mode") == "pre_render":
        metrics["render_decode"] = "PASS"
    for key in ("semantic_checks", "subtitle_errors", "missing_assets"):
        metrics.setdefault(key, 0)
    metrics.setdefault("visual_qa", "NOT_REQUIRED")
    qa["audio"] = {"path": str(audio), "duration_sec": duration, "expected_sec": round(expected, 3)}
    if "cut" in qa["checks"]:
        qa["checks"]["cut"] = "PASS" if cut_checks == 0 else "FAIL"
    try:
        if (publication_inputs(project) != publication or mux_file_hash(qa_path) != qa_stamp
                or mux_input_snapshot(project, audio, receipt) != audio_stamp):
            raise WorkflowError("T05 audio or Plan changed before QA registration")
    except ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc
    write_json(qa_path, qa)
    return {"audio_decode": "PASS", "duration": duration, "expected": round(expected, 3), "audio_errors": errors, "cut_checks": cut_checks}


def stop_decision(
    qa: dict[str, Any],
    *,
    plan: dict[str, Any] | None = None,
    project: Path | None = None,
    dirty: set[str] | None = None,
) -> tuple[bool, list[str]]:
    if not isinstance(qa, dict):
        return False, ["QA_INVALID_STRUCTURE"]
    blockers: list[str] = []
    mode = qa.get("mode")
    if mode is not None and (not isinstance(mode, str) or mode not in VALID_QA_MODES):
        blockers.append(f"QA_INVALID_MODE:{mode if isinstance(mode, str) else type(mode).__name__}")
    metrics = qa.get("metrics")
    if not isinstance(metrics, dict):
        blockers.append("QA_METRICS_MISSING")
        metrics = {}
    for key in ("semantic_checks", "cut_checks", "subtitle_errors", "missing_assets", "audio_errors"):
        val = metrics.get(key)
        if not _is_exact_zero(val):
            blockers.append(f"{key}={val if isinstance(val, (int, float, str, bool)) or val is None else type(val).__name__}")
    render_dec = metrics.get("render_decode")
    if not _is_qa_status(render_dec, {"PASS"}):
        blockers.append(
            f"render_decode={render_dec}"
            if isinstance(render_dec, str) or render_dec is None
            else f"QA_METRIC_INVALID_TYPE:render_decode:{type(render_dec).__name__}"
        )
    visual_qa = metrics.get("visual_qa")
    if not _is_qa_status(visual_qa, {"PASS", "NOT_REQUIRED"}):
        blockers.append(
            f"visual_qa={visual_qa}"
            if isinstance(visual_qa, str) or visual_qa is None
            else f"QA_METRIC_INVALID_TYPE:visual_qa:{type(visual_qa).__name__}"
        )
    checks_present = "checks" in qa
    raw_checks = qa.get("checks", {})
    if not isinstance(raw_checks, dict):
        blockers.append(f"QA_CHECKS_INVALID:{type(raw_checks).__name__}")
        checks: dict[str, Any] = {}
    else:
        checks = raw_checks
    for name, status in checks.items():
        if not isinstance(name, str):
            blockers.append(f"QA_CHECK_KEY_INVALID:{type(name).__name__}")
            continue
        if not _is_qa_status(status, {"PASS", "NOT_REQUIRED"}):
            blockers.append(
                f"check:{name}={status}"
                if isinstance(status, str) or status is None
                else f"QA_CHECK_INVALID_TYPE:{name}:{type(status).__name__}"
            )
    if mode == "full":
        if not checks_present or not checks:
            blockers.append("QA_CHECKS_MISSING")
        elif "sanity" not in checks:
            blockers.append("QA_REQUIRED_CHECK_MISSING:sanity")
    if plan is None and project is not None and (project / PLAN_NAME).is_file():
        plan = load_master(project)
    if plan is not None:
        expected_hash = sha256_json(plan)
        qa_hash = qa.get("plan_hash")
        must_bind_hash = (mode in {"full", "delta"}) or ("plan_hash" in qa)
        if must_bind_hash and (not isinstance(qa_hash, str) or qa_hash != expected_hash):
            blockers.append("QA_PLAN_MISMATCH")
    blockers.extend(_check_exemption_blockers(project, plan, qa, dirty))
    # 去重保序
    deduped = list(dict.fromkeys(blockers))
    return not deduped, deduped


def command_prepare_broll(args: argparse.Namespace) -> dict[str, Any]:
    from broll_sampling import prepare
    from chunk_cache import ChunkCacheError
    from t04_sampling import SamplingError
    project = project_path(args.project)
    require_write(project)
    try:
        return prepare(project,args.source,args.id,args.start,args.end,args.fps,args.source_in,
                       effect=getattr(args,"effect",None),second=getattr(args,"second",None),
                       second_in=getattr(args,"second_in","0"))
    except (ChunkCacheError, SamplingError, OSError) as exc:
        raise WorkflowError(str(exc)) from exc


def command_prepare_cut_dissolve(args: argparse.Namespace) -> dict[str, Any]:
    from broll_sampling import prepare_cut_dissolve
    from chunk_cache import ChunkCacheError
    from t04_sampling import SamplingError
    project = project_path(args.project)
    require_write(project)
    try:
        return prepare_cut_dissolve(project, read_json(project / PLAN_NAME), left_id=args.left_id,
                                    right_id=args.right_id, frames=args.frames, fps=args.fps, identifier=args.id)
    except (ChunkCacheError, SamplingError, ValueError, KeyError, TypeError, OSError) as exc:
        raise WorkflowError(str(exc)) from exc


def scoped_stop_decision(project, state, qa):
    project = Path(project)
    dirty, dirty_ok = _safe_str_scope_set((state or {}).get("dirty_scopes", []) if isinstance(state, dict) else [])
    plan = load_master(project) if (project / PLAN_NAME).is_file() else None
    _, blockers = stop_decision(qa, plan=plan, project=project, dirty=dirty)
    if not dirty_ok:
        blockers.append("QA_DIRTY_SCOPES_INVALID")
    if not isinstance(qa, dict):
        return False, list(dict.fromkeys(blockers))
    checks = qa.get("checks") if isinstance(qa.get("checks"), dict) else {}
    mode = qa.get("mode")
    if dirty or mode in {"delta", "full"} or (mode is not None and (not isinstance(mode, str) or mode not in VALID_QA_MODES)):
        if plan is not None:
            qa_hash = qa.get("plan_hash")
            if not isinstance(qa_hash, str) or qa_hash != sha256_json(plan):
                blockers.append("QA_PLAN_MISMATCH")
        if mode is None:
            blockers.append("QA_MODE_MISSING")
            covered: set[str] = set()
        elif not isinstance(mode, str) or mode not in VALID_QA_MODES:
            covered = set()
        elif mode == "pre_render":
            covered = set()
            if _is_qa_status(checks.get("audio_decode"), {"PASS"}) and _is_qa_status(checks.get("audio_duration"), {"PASS"}):
                covered.update(("audio", "cut"))
            if _is_qa_status(checks.get("human_material_preview"), {"PASS"}) or (
                _is_qa_status(checks.get("speech_semantics"), {"NOT_REQUIRED"})
                and (plan is None or _is_non_dialogue_plan(project, plan))
            ):
                covered.add("semantic")
        elif mode == "delta":
            raw_scopes = qa.get("changed_scopes")
            if not isinstance(raw_scopes, list) or not all(isinstance(item, str) for item in raw_scopes):
                blockers.append("QA_CHANGED_SCOPES_INVALID")
                covered = set()
            else:
                changed_set = set(raw_scopes)
                if not changed_set.issubset(checks):
                    blockers.append("QA_CHECKS_MISSING")
                if dirty and "sanity" not in checks:
                    if "QA_CHECKS_MISSING" not in blockers:
                        blockers.append("QA_CHECKS_MISSING")
                covered = {k for k in changed_set.intersection(checks) if _is_qa_status(checks.get(k), {"PASS", "NOT_REQUIRED"})}
        else:
            # mode == "full"
            covered = {k for k, v in checks.items() if isinstance(k, str) and _is_qa_status(v, {"PASS", "NOT_REQUIRED"})}
        if dirty - covered:
            blockers.append("QA_SCOPES_MISSING:" + ",".join(sorted(dirty - covered)))
    deduped = list(dict.fromkeys(blockers))
    return not deduped, deduped


def command_stop_check(args: argparse.Namespace) -> dict[str, Any]:
    project = project_path(args.project)
    require_write(project)
    try:
        with job_lock(project):
            require_no_pending_patch_recovery(project)
            qa = read_json(project / QA_NAME)
            state = load_state(project)
            stop, blockers = scoped_stop_decision(project, state, qa)
            state["stop_rule"] = {"stop": stop, "checked_at": utc_now(), "blockers": blockers}
            if stop:
                state["dirty_scopes"] = []
            save_state(project, state)
            if (project / MANIFEST_NAME).is_file():
                plan = load_master(project) if (project / PLAN_NAME).is_file() else None
                next_action = (
                    build_resume_next_action(project, state, sha256_json(plan) if plan is not None else None)
                    if stop
                    else build_delta_qa_next_action(project, plan, state, qa, blockers=blockers)
                )
                _sync_director_manifest_next_action(project, next_action)
            return {"stop": stop, "blockers": blockers, "reason": "no_new_issues" if stop else "qa_blockers"}
    except _JobLockError as exc:
        raise WorkflowError(f"CONCURRENT_WRITE_CONFLICT: {exc}") from exc


def command_gate(args: argparse.Namespace) -> dict[str, Any]:
    project = project_path(args.project)
    require_no_pending_patch_recovery(project)
    state = load_state(project)
    minimum = {
        "audio_preview": "PLANNED",
        "broll_or_complex_visual": "STORY_LOCKED",
        "video_proxy": "STORY_LOCKED",
        "final_render": "VISUAL_LOCKED",
        "name_final_master": "QA_PASS",
    }[args.operation]
    allowed = STATES.index(state["status"]) >= STATES.index(minimum)
    if args.operation in {"final_render", "name_final_master"} and state.get("dirty_scopes"):
        allowed = False
    result = {"operation": args.operation, "status": state["status"], "minimum": minimum, "allowed": allowed}
    if state.get("dirty_scopes"):
        result["dirty_scopes"] = state["dirty_scopes"]
    if not allowed:
        raise WorkflowError(json.dumps(result, ensure_ascii=False))
    return result


def command_transition(args: argparse.Namespace) -> dict[str, Any]:
    from chunk_cache import ChunkCacheError
    from t05_audio_contract import mux_input_snapshot, publication_inputs

    project = project_path(args.project)
    target = args.to
    require_write(project, project / STATE_NAME,
                  finalization=target in {'FINAL_CANDIDATE','QA_PASS','FINAL_MASTER'})
    require_no_pending_patch_recovery(project)
    publication = publication_inputs(project)
    audio_input = None
    state = load_state(project)
    required = {
        "AUDIO_LOCKED": "audio_preview",
        "STORY_LOCKED": "audio_preview",
        "FINAL_CANDIDATE": "final_candidate",
        "FINAL_MASTER": "final_master",
    }.get(target)
    if required and required not in state.get("artifacts", {}):
        raise WorkflowError(f"进入 {target} 前缺少 artifact: {required}")
    if target in {"AUDIO_LOCKED", "STORY_LOCKED"}:
        from t05_audio_contract import require_audio

        plan = load_master(project)
        if state.get("audio_preview_plan_hash") != audio_plan_hash(plan):
            raise WorkflowError("Audio Preview 已过期；当前 MASTER_EDIT_PLAN 的音频相关字段已变化")
        try:
            audio_path, audio_receipt = require_audio(project, plan, state["artifacts"]["audio_preview"])
            audio_input = audio_path, audio_receipt, mux_input_snapshot(project, audio_path, audio_receipt)
        except ChunkCacheError as exc:
            raise WorkflowError(str(exc)) from exc
    if target in {"AUDIO_LOCKED", "QA_PASS", "FINAL_MASTER"}:
        qa_path = project / QA_NAME
        if not qa_path.exists():
            raise WorkflowError(f"进入 {target} 前缺少 {QA_NAME}")
        stop, blockers = scoped_stop_decision(project, state, read_json(qa_path))
        if not stop:
            raise WorkflowError(f"QA 未通过: {', '.join(blockers)}")
        if target == "FINAL_MASTER":
            qa = read_json(qa_path)
            human_qa = qa.get("human_qa", (qa.get("checks") or {}).get("human_qa"))
            if str(human_qa).upper() != "PASS":
                raise WorkflowError("进入 FINAL_MASTER 前必须记录 human_qa=PASS")
            master_raw = state.get("artifacts", {}).get("final_master")
            master = Path(master_raw) if master_raw else None
            master = (master.resolve() if master and master.is_absolute() else (project / master).resolve()) if master else None
            if not master or not master.is_file():
                raise WorkflowError(f"进入 FINAL_MASTER 前母版文件不存在: {master}")
            load_master(project)
    if target in {"FINAL_CANDIDATE", "QA_PASS", "FINAL_MASTER"}:
        import chunk_cache
        from t04_contract import SamplingContractError

        if not (project / PLAN_NAME).is_file():
            raise WorkflowError(f"T04 G0 UNKNOWN: {target} requires the current Master Edit Plan")
        try:
            name = "final_master" if target == "FINAL_MASTER" else "final_candidate"
            artifact = state.get("artifacts", {}).get(name)
            if not artifact:
                raise WorkflowError(f"P0 UNKNOWN: {target} requires {name} bytes")
            media = chunk_cache.resolve_path(project, artifact)
            chunk_cache.require_cache_targets(project, [media], writable=False)
            verified = chunk_cache.require_project_certification(project, candidate=media, read_only=True)
            if verified.get("status") != "PASS":
                raise WorkflowError(f"P0 UNKNOWN: {target} requires current candidate certification")
        except (chunk_cache.ChunkCacheError, SamplingContractError) as exc:
            raise WorkflowError(str(exc)) from exc
    try:
        if (publication_inputs(project) != publication or audio_input
                and mux_input_snapshot(project, audio_input[0], audio_input[1]) != audio_input[2]):
            raise WorkflowError("T05 audio or Plan changed before state transition")
    except ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc
    transaction_id = getattr(args, "freeze_transaction_id", None)
    if target == "FINAL_MASTER" and transaction_id:
        if state["status"] != "QA_PASS":
            raise WorkflowError("冻结事务只能从 QA_PASS 提交")
        freeze_final_master(project, transaction_id=transaction_id, reason=args.reason)
        return {"status": "FINAL_MASTER"}
    result = advance_state(project, target, args.reason)
    if target == "FINAL_MASTER":
        freeze_final_master(project)
        result = load_state(project)
    return {"status": result["status"]}


def freeze_final_master(project: Path, *, transaction_id: str | None = None, reason: str = "") -> None:
    require_write(project, project / STATE_NAME, finalization=True)
    import chunk_cache

    state = load_state(project)
    master_raw = state.get("artifacts", {}).get("final_master")
    if not master_raw:
        raise WorkflowError("FINAL_MASTER 冻结失败：缺少 final_master artifact")
    master = Path(master_raw)
    master = master.resolve() if master.is_absolute() else (project / master).resolve()
    if not master.is_file():
        raise WorkflowError(f"FINAL_MASTER 冻结失败：文件不存在 {master}")
    plan = load_master(project)
    state["final_master_frozen"] = True
    state["final_plan_hash"] = sha256_json(plan)
    state["final_master_hash"] = chunk_cache.digest_file(master)
    state["final_patch_revision"] = int(plan.get("patch_revision", 0))
    if transaction_id is None:
        save_state(project, state)
    else:
        state["status"] = "FINAL_MASTER"
        state["final_freeze_transaction_id"] = transaction_id
        state.setdefault("history", []).append({
            "from": "QA_PASS", "to": "FINAL_MASTER", "at": utc_now(), "reason": reason,
            "transaction_id": transaction_id,
        })
    manifest_path = project / chunk_cache.MANIFEST_REL
    if manifest_path.is_file():
        manifest = read_json(manifest_path)
        existing = manifest.get("final_revision", {})
        was_frozen = manifest.get("frozen") is True
        manifest["final_revision"] = {
            "frozen_at": existing.get("frozen_at") if manifest.get("frozen") and transaction_id else utc_now(),
            "plan_hash": state["final_plan_hash"],
            "patch_revision": state["final_patch_revision"],
            "final_master": str(master),
            "final_master_hash": state["final_master_hash"],
        }
        manifest["frozen"] = True
        if transaction_id is not None:
            manifest["final_revision"]["transaction_id"] = transaction_id
        if transaction_id is not None and was_frozen:
            if existing != manifest["final_revision"]:
                raise WorkflowError("冻结 Chunk manifest 与待提交事务不一致")
        else:
            write_json(manifest_path, manifest)
        if transaction_id is not None:
            state["final_chunk_manifest_sha256"] = sha256_file(manifest_path)
    if transaction_id is not None:
        save_state(project, state)


def diagnose_project(project: Path) -> dict[str, Any]:
    """只读健康诊断：核验哨兵状态、五方哈希一致性、门禁脏范围与字幕可读性，绝不修改任何文件。"""
    project = project_path(project)
    issues: list[dict[str, Any]] = []
    sentinel_path = project / RECOVERY_SENTINEL
    sentinel_data = None
    if sentinel_path.is_file():
        try:
            sentinel_data = read_json(sentinel_path)
        except WorkflowError as exc:
            sentinel_data = {"corrupt": True, "error": str(exc)}
        issues.append({
            "severity": "CRITICAL",
            "code": "PATCH_RECOVERY_REQUIRED",
            "detail": f"检测到未恢复补丁中断哨兵: {sentinel_path.name}",
        })

    plan_path = project / PLAN_NAME
    plan: dict[str, Any] | None = None
    plan_hash: str | None = None
    plan_errors: list[str] = []
    if plan_path.is_file():
        try:
            plan = read_json(plan_path)
            plan_hash = sha256_json(plan)
            plan_errors = validate_plan(plan)
            if plan_errors:
                issues.append({"severity": "ERROR", "code": "PLAN_INVALID", "detail": "; ".join(plan_errors[:5])})
        except WorkflowError as exc:
            issues.append({"severity": "CRITICAL", "code": "PLAN_CORRUPT", "detail": str(exc)})
    else:
        issues.append({"severity": "INFO", "code": "PLAN_MISSING", "detail": f"尚未生成 {PLAN_NAME}"})

    state_path = project / STATE_NAME
    state: dict[str, Any] | None = None
    try:
        state = load_state(project)
    except WorkflowError as exc:
        issues.append({"severity": "CRITICAL", "code": "STATE_CORRUPT", "detail": str(exc)})

    journal_path = project / PATCH_LOG
    journal_rows: list[dict[str, Any]] = []
    if journal_path.is_file():
        try:
            journal_rows = _load_patch_journal(journal_path)
            if journal_rows and plan_hash is not None and journal_rows[-1].get("after") != plan_hash:
                issues.append({
                    "severity": "ERROR",
                    "code": "JOURNAL_PLAN_HASH_MISMATCH",
                    "detail": f"PATCHES.jsonl 末条 after={str(journal_rows[-1].get('after'))[:12]} 与磁盘 Plan={plan_hash[:12]} 不一致",
                })
        except Exception as exc:
            issues.append({"severity": "ERROR", "code": "JOURNAL_CORRUPT", "detail": str(exc)})

    if plan_hash is not None and state is not None:
        st_hash = state.get("plan_hash")
        if (st_hash and st_hash != plan_hash) or (journal_rows and st_hash != plan_hash):
            issues.append({
                "severity": "ERROR",
                "code": "STATE_PLAN_HASH_MISMATCH",
                "detail": f"STATE.plan_hash={str(st_hash)[:12]} 与磁盘 Plan={plan_hash[:12]} 不一致",
            })

    qa_path = project / QA_NAME
    qa_doc: dict[str, Any] | None = None
    qa_blockers: list[str] = []
    if qa_path.is_file():
        try:
            qa_doc = read_json(qa_path)
            if state is not None:
                _, qa_blockers = scoped_stop_decision(project, state, qa_doc)
                if qa_blockers:
                    issues.append({"severity": "WARN", "code": "QA_BLOCKERS_OPEN", "detail": ", ".join(qa_blockers)})
        except WorkflowError as exc:
            issues.append({"severity": "ERROR", "code": "QA_CORRUPT", "detail": str(exc)})
    elif state is not None and state.get("dirty_scopes"):
        issues.append({"severity": "WARN", "code": "QA_MISSING_FOR_DIRTY_SCOPES", "detail": ",".join(state["dirty_scopes"])})

    manifest_path = project / MANIFEST_NAME
    manifest: dict[str, Any] | None = None
    if manifest_path.is_file():
        try:
            manifest = read_json(manifest_path)
            if plan is not None and manifest.get("schema_version") == 1:
                semantic = _semantic_plan_copy(plan)
                expected_stage_key = sha256_json({
                    "version": manifest.get("version", "1.0.0"),
                    "stage": "plan",
                    "inputs": {"plan_semantic_hash": sha256_json(semantic)},
                })
                recorded_key = ((manifest.get("stages") or {}).get("plan") or {}).get("cache_key")
                if recorded_key and recorded_key != expected_stage_key:
                    issues.append({
                        "severity": "ERROR",
                        "code": "MANIFEST_PLAN_STAGE_STALE",
                        "detail": "job_manifest.json stages.plan.cache_key 与当前磁盘 Plan 语义哈希不一致",
                    })
                deliv_man_path = project / DELIVERY_MANIFEST_NAME
                if deliv_man_path.is_file() and plan_hash is not None:
                    try:
                        dm = read_json(deliv_man_path)
                        if isinstance(dm, dict) and dm.get("plan_hash") and dm.get("plan_hash") != plan_hash:
                            issues.append({
                                "severity": "WARN",
                                "code": "DELIVERY_MANIFEST_STALE",
                                "detail": f"delivery_manifest.json 绑定 plan_hash={str(dm.get('plan_hash'))[:12]}，与当前 Plan={plan_hash[:12]} 不一致",
                            })
                    except Exception:
                        issues.append({"severity": "WARN", "code": "DELIVERY_MANIFEST_CORRUPT", "detail": "delivery_manifest.json 无法解析"})
        except WorkflowError as exc:
            issues.append({"severity": "CRITICAL", "code": "MANIFEST_CORRUPT", "detail": str(exc)})

    subtitle_audit = None
    if plan is not None:
        try:
            import subtitle_guard

            subtitle_audit = subtitle_guard.audit_subtitles(project, plan)
            if subtitle_audit.get("error_count", 0) > 0:
                issues.append({
                    "severity": "ERROR",
                    "code": "SUBTITLE_HARD_ERRORS",
                    "detail": f"检测到 {subtitle_audit['error_count']} 处字幕硬错误",
                })
            elif subtitle_audit.get("warning_count", 0) > 0:
                issues.append({
                    "severity": "WARN",
                    "code": "SUBTITLE_QUALITY_WARNINGS",
                    "detail": f"检测到 {subtitle_audit['warning_count']} 处字幕可读性/重叠告警",
                })
        except ImportError:
            pass

    if any(i["code"] == "PATCH_RECOVERY_REQUIRED" for i in issues):
        health = "RECOVERY_REQUIRED"
        recommended = {
            "kind": "RECOVER_PATCH_REQUIRED",
            "command": [
                sys.executable, str(_workflow_script_path()), "recover-patch",
                "--project", str(project), "--strategy", "restore-last-consistent",
            ],
        }
    elif any(i["severity"] == "CRITICAL" for i in issues):
        health = "CORRUPT"
        recommended = {"kind": "MANUAL_INSPECTION_REQUIRED", "issues": issues}
    elif any(i["severity"] in {"ERROR", "WARN"} for i in issues):
        health = "NEEDS_ATTENTION"
        recommended = (
            build_delta_qa_next_action(project, plan, state or {"dirty_scopes": []}, qa_doc, blockers=qa_blockers)
            if (state and state.get("dirty_scopes"))
            else {"kind": "RESOLVE_DIAGNOSTIC_ISSUES", "issues": issues}
        )
    else:
        health = "HEALTHY"
        recommended = build_resume_next_action(project, state or {"dirty_scopes": []}, plan_hash=plan_hash)

    return {
        "schema_version": 1,
        "project": str(project),
        "health": health,
        "sentinel_present": sentinel_path.is_file(),
        "sentinel": sentinel_data,
        "plan_hash": plan_hash,
        "plan_revision": int(plan.get("patch_revision", 0)) if isinstance(plan, dict) else None,
        "state_status": state.get("status") if isinstance(state, dict) else None,
        "dirty_scopes": list(state.get("dirty_scopes", [])) if isinstance(state, dict) else [],
        "journal_entries": len(journal_rows),
        "qa_blockers": qa_blockers,
        "subtitle_audit": subtitle_audit,
        "issues": issues,
        "recommended_action": recommended,
    }


def command_doctor(args: argparse.Namespace) -> dict[str, Any]:
    return diagnose_project(project_path(args.project))


def _find_consistent_plan_snapshot(project: Path, target_hash: str | None) -> tuple[dict[str, Any], Path] | None:
    candidates: list[Path] = []
    history_dir = project / "history"
    if history_dir.is_dir():
        candidates.extend(sorted(history_dir.glob("plan-*.json"), key=lambda p: p.stat().st_mtime, reverse=True))
    plan_path = project / PLAN_NAME
    if plan_path.is_file():
        candidates.insert(0, plan_path)
    for cand in candidates:
        try:
            doc = read_json(cand)
        except WorkflowError:
            continue
        if not isinstance(doc, dict) or validate_plan(doc):
            continue
        if target_hash is None or sha256_json(doc) == target_hash:
            return doc, cand
    return None


def command_recover_patch(args: argparse.Namespace) -> dict[str, Any]:
    project = project_path(args.project)
    require_write(project)
    strategy = getattr(args, "strategy", "verify-only") or "verify-only"
    if strategy not in {"verify-only", "restore-last-consistent"}:
        raise WorkflowError(f"不支持的恢复策略: {strategy}")
    try:
        with job_lock(project):
            sentinel_path = project / RECOVERY_SENTINEL
            state = load_state(project)
            if state["status"] == "FINAL_MASTER" or state.get("final_master_frozen"):
                raise WorkflowError("FINAL_MASTER 已冻结；禁止执行补丁恢复写入")
            manifest_path = project / MANIFEST_NAME
            has_manifest = manifest_path.is_file()
            manifest = read_json(manifest_path) if has_manifest else None
            if has_manifest and manifest.get("state") == "FINALIZED":
                raise WorkflowError("FINAL_MASTER 已冻结；禁止执行补丁恢复写入")

            diag_before = diagnose_project(project)
            if not sentinel_path.is_file() and diag_before["health"] == "HEALTHY":
                return {
                    "recovered": False,
                    "status": "ALREADY_CONSISTENT",
                    "strategy": strategy,
                    "plan_hash": diag_before["plan_hash"],
                }

            blocking_codes = {
                "PLAN_CORRUPT", "PLAN_INVALID", "STATE_CORRUPT", "STATE_PLAN_HASH_MISMATCH",
                "JOURNAL_CORRUPT", "JOURNAL_PLAN_HASH_MISMATCH", "MANIFEST_CORRUPT", "MANIFEST_PLAN_STAGE_STALE",
            }
            structural_issues = [i for i in diag_before["issues"] if i["code"] in blocking_codes]

            if strategy == "verify-only":
                if structural_issues or diag_before["plan_hash"] is None:
                    raise WorkflowError(
                        "PATCH_RECOVERY_FAILED: verify-only 发现结构不一致，拒绝清除哨兵: "
                        + "; ".join(f"{i['code']}({i['detail']})" for i in structural_issues or [{"code": "PLAN_MISSING", "detail": "缺少主 Plan"}])
                    )
                if sentinel_path.is_file():
                    sentinel_path.unlink()
                return {
                    "recovered": True,
                    "status": "VERIFIED_AND_CLEARED",
                    "strategy": strategy,
                    "plan_hash": diag_before["plan_hash"],
                    "sentinel_removed": True,
                }

            # restore-last-consistent: 定位已验证的最近一致 Plan 快照并先备份损坏现场
            sentinel_info = diag_before.get("sentinel") if isinstance(diag_before.get("sentinel"), dict) else {}
            target_hashes: list[str | None] = []
            if sentinel_info.get("before_plan_hash"):
                target_hashes.append(str(sentinel_info["before_plan_hash"]))
            journal_path = project / PATCH_LOG
            journal_rows: list[dict[str, Any]] = []
            if journal_path.is_file():
                try:
                    journal_rows = _load_patch_journal(journal_path)
                    for row in reversed(journal_rows):
                        if row.get("after"):
                            target_hashes.append(str(row["after"]))
                        if row.get("before"):
                            target_hashes.append(str(row["before"]))
                except Exception:
                    journal_rows = []
            target_hashes.append(None)

            chosen = None
            for h in target_hashes:
                chosen = _find_consistent_plan_snapshot(project, h)
                if chosen is not None:
                    break
            if chosen is None:
                raise WorkflowError("PATCH_RECOVERY_FAILED: 找不到任何通过校验的一致历史 Plan 快照，拒绝盲目清除哨兵")
            restored_plan, snapshot_source = chosen
            restored_hash = sha256_json(restored_plan)

            backup_dir = project / "history" / ("recovery-backup-" + utc_now().replace(":", "").replace("-", "").replace("+", "_"))
            backup_dir.mkdir(parents=True, exist_ok=True)
            for name in (PLAN_NAME, STATE_NAME, QA_NAME, PATCH_LOG, MANIFEST_NAME, RECOVERY_SENTINEL):
                src_f = project / name
                if src_f.is_file():
                    shutil.copy2(src_f, backup_dir / name)

            write_json(project / PLAN_NAME, restored_plan)
            # 清理 journal 中超出恢复点的孤立行，保留完整可追溯记录
            trimmed_rows = [r for r in journal_rows if r.get("after") == restored_hash or r.get("before") != restored_hash]
            if journal_rows and (not trimmed_rows or trimmed_rows[-1].get("after") != restored_hash):
                trimmed_rows.append({
                    "at": utc_now(),
                    "patch": {"op": "recover_patch", "strategy": strategy, "snapshot": str(snapshot_source.name)},
                    "before": sentinel_info.get("attempted_plan_hash") or diag_before.get("plan_hash"),
                    "after": restored_hash,
                    "revision": int(restored_plan.get("patch_revision", 0)),
                    "qa_scopes": ["sanity"],
                    "source": "recover_patch",
                })
            if trimmed_rows:
                _write_bytes_atomic(
                    journal_path,
                    ("\n".join(json.dumps(r, ensure_ascii=False) for r in trimmed_rows) + "\n").encode("utf-8"),
                )

            next_state = copy.deepcopy(state)
            next_state["plan_hash"] = restored_hash
            next_state["plan_revision"] = int(restored_plan.get("patch_revision", 0))
            next_state["dirty_scopes"] = sorted(set(next_state.get("dirty_scopes", [])) | {"sanity"})
            next_state["stop_rule"] = {"stop": False, "reason": "recovered_patch_requires_verification"}
            save_state(project, next_state)

            new_qa = _delta_qa_payload(project, restored_plan, next_state["dirty_scopes"])
            write_json(project / QA_NAME, new_qa)

            if has_manifest and isinstance(manifest, dict):
                semantic = _semantic_plan_copy(restored_plan)
                sem_hash = sha256_json(semantic)
                hist_sem = project / "history" / ("plan-" + sem_hash[:24] + ".json")
                if not hist_sem.exists():
                    write_json(hist_sem, semantic)
                stage_inputs = {"plan_semantic_hash": sem_hash}
                stage_key = sha256_json({
                    "version": manifest.get("version", "1.0.0"),
                    "stage": "plan",
                    "inputs": stage_inputs,
                })
                now_ts = utc_now()
                manifest["plan_revision"] = int(restored_plan.get("patch_revision", 0))
                manifest["state"] = "REVISING" if manifest.get("state") == "WAITING_HUMAN_REVIEW" else manifest.get("state", "REVISING")
                manifest.pop("approval", None)
                manifest.pop("review", None)
                manifest.pop("independent_review", None)
                manifest.setdefault("stages", {})["plan"] = {
                    "input": stage_inputs,
                    "outputs": [str(hist_sem)],
                    "status": "DONE",
                    "error": None,
                    "evidence": [{"kind": "Director semantic plan (recovered)", "canonical": str(project / PLAN_NAME)}],
                    "dependencies": ["asset_prepare"] if manifest.get("studio_task") else ["research", "source"],
                    "cache_key": stage_key,
                    "checkpoint": "recovered",
                    "completed_at": now_ts,
                    "attempts": 0,
                    "result": {"canonical": str(project / PLAN_NAME), "semantic_hash": sem_hash},
                    "output_hashes": {str(hist_sem): sha256_file(hist_sem)},
                }
                manifest["next_action"] = build_delta_qa_next_action(project, restored_plan, next_state, new_qa)
                manifest.setdefault("audit", []).append({
                    "at": now_ts,
                    "action": "patch_recovered",
                    "strategy": strategy,
                    "snapshot_source": str(snapshot_source),
                    "backup_dir": str(backup_dir),
                    "restored_plan_hash": restored_hash,
                })
                manifest["updated_at"] = now_ts
                write_json(manifest_path, manifest)
                _invalidate_stale_delivery(
                    project,
                    old_rev=diag_before.get("plan_revision"),
                    old_plan_hash=diag_before.get("plan_hash"),
                    plan=restored_plan,
                    manifest=manifest,
                    dirty_scopes=next_state["dirty_scopes"],
                    reason=f"已通过 {strategy} 恢复一致快照 rev={int(restored_plan.get('patch_revision', 0))}，旧交付与批准已作废",
                )

            if sentinel_path.is_file():
                sentinel_path.unlink()

            return {
                "recovered": True,
                "status": "RESTORED_AND_CLEARED",
                "strategy": strategy,
                "restored_plan_hash": restored_hash,
                "snapshot_source": str(snapshot_source),
                "backup_dir": str(backup_dir),
                "dirty_scopes": next_state["dirty_scopes"],
                "sentinel_removed": True,
            }
    except _JobLockError as exc:
        raise WorkflowError(f"CONCURRENT_WRITE_CONFLICT: {exc}") from exc


def command_status(args: argparse.Namespace) -> dict[str, Any]:
    project = project_path(args.project)
    state = load_state(project)
    plan = project / PLAN_NAME
    qa = project / QA_NAME
    return {
        "state": state,
        "plan_valid": not validate_plan(read_json(plan)) if plan.exists() else False,
        "qa_stop": scoped_stop_decision(project, state, read_json(qa))[0] if qa.exists() else False,
    }


def command_chunk_plan(args: argparse.Namespace) -> dict[str, Any]:
    import chunk_cache

    project = project_path(args.project)
    overrides = {key: value for key in ("width", "height", "fps") if (value := getattr(args, key)) is not None}
    try:
        manifest = chunk_cache.create_manifest(project, args.target_duration, args.max_duration, overrides)
    except chunk_cache.ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc
    return {
        "manifest": str(project / chunk_cache.MANIFEST_REL),
        "total_chunks": len(manifest["chunks"]),
        "total_duration": chunk_cache.timeline_duration(load_master(project)),
    }


def command_chunk_render(args: argparse.Namespace) -> dict[str, Any]:
    import chunk_cache

    try:
        result = chunk_cache.render_all(project_path(args.project), use_cache=not args.no_cache)
    except chunk_cache.ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc
    metrics = result["metrics"]
    return {
        "RENDER_MODE": "CHUNK_CACHE",
        "总时长": metrics["total_duration"],
        "重渲时长": metrics["rendered_duration"],
        "复用时长": metrics["reused_duration"],
        "Chunk HIT": metrics["cache_hits"],
        "Chunk MISS": metrics["cache_misses"],
        "缓存复用率": metrics["duration_reuse_ratio"],
        "渲染耗时": metrics["render_time"],
        "Assemble 耗时": "PENDING",
    }


def command_chunk_assemble(args: argparse.Namespace) -> dict[str, Any]:
    import chunk_cache

    project = project_path(args.project)
    try:
        assembled = chunk_cache.assemble(project, Path(args.output).resolve())
    except chunk_cache.ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc
    manifest = read_json(project / chunk_cache.MANIFEST_REL)
    metrics = (manifest.get("last_render") or {}).get("metrics", {})
    return {
        "RENDER_MODE": "CHUNK_CACHE",
        "总时长": metrics.get("total_duration", assembled.get("duration")),
        "重渲时长": metrics.get("rendered_duration", 0.0),
        "复用时长": metrics.get("reused_duration", 0.0),
        "Chunk HIT": metrics.get("cache_hits", 0),
        "Chunk MISS": metrics.get("cache_misses", 0),
        "缓存复用率": metrics.get("duration_reuse_ratio", 0.0),
        "渲染耗时": metrics.get("render_time", 0.0),
        "Assemble 耗时": assembled["assemble_time"],
        "output": assembled["output"],
        "p0_qa": assembled,
    }


def command_chunk_status(args: argparse.Namespace) -> dict[str, Any]:
    import chunk_cache

    project = project_path(args.project)
    return read_json(project / chunk_cache.MANIFEST_REL)


def command_render_auto(args: argparse.Namespace) -> dict[str, Any]:
    import chunk_cache
    from t04_contract import SamplingContractError, require_no_full_render

    project = project_path(args.project)
    require_write(project)
    state = load_state(project)
    if state.get("status") == "FINAL_MASTER" or state.get("final_master_frozen"):
        raise WorkflowError("FINAL_MASTER 已冻结；没有明确的新版本请求时禁止自动 Render")
    output = Path(args.output).absolute()
    try:
        chunk_cache.validate_assemble_targets(project, output)
        selection = chunk_cache.select_render_mode(project)
        if selection["render_mode"] == "FULL_RENDER":
            require_no_full_render(chunk_cache.load_plan(project))
    except (chunk_cache.ChunkCacheError, SamplingContractError) as exc:
        raise WorkflowError(str(exc)) from exc
    if selection["render_mode"] == "FULL_RENDER":
        chunk_cache.update_cache_state(
            project,
            chunk_cache_enabled=False,
            chunk_cache_version=chunk_cache.CHUNK_CACHE_VERSION,
            total_chunks=0,
            cache_hits=0,
            cache_misses=0,
            dirty_duration=0.0,
            reused_duration=0.0,
            fallback_reason=selection["reason"],
            last_render_mode="FULL_RENDER",
        )
        return {"RENDER_MODE": "FULL_RENDER", "REASON": selection["reason"]}
    command_gate(argparse.Namespace(project=str(project), operation="final_render"))
    manifest_path = project / chunk_cache.MANIFEST_REL
    try:
        if not manifest_path.is_file():
            chunk_cache.create_manifest(project, args.target_duration, args.max_duration)
        render = chunk_cache.render_all(project)
        assembled = chunk_cache.assemble(project, output)
    except chunk_cache.ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc
    metrics = render["metrics"]
    return {
        "RENDER_MODE": "CHUNK_CACHE",
        "总时长": metrics["total_duration"],
        "重渲时长": metrics["rendered_duration"],
        "复用时长": metrics["reused_duration"],
        "Chunk HIT": metrics["cache_hits"],
        "Chunk MISS": metrics["cache_misses"],
        "缓存复用率": metrics["duration_reuse_ratio"],
        "渲染耗时": metrics["render_time"],
        "Assemble 耗时": assembled["assemble_time"],
        "output": assembled["output"],
        "p0_qa": assembled,
    }


def command_chunk_recertify(args: argparse.Namespace) -> dict[str, Any]:
    import chunk_cache
    try:
        return chunk_cache.require_project_certification(
            project_path(args.project), Path(args.candidate) if args.candidate else None,
            retry_request={"request_id": args.request_id, "reason": args.reason},
            decode_timeout_seconds=args.decode_timeout_seconds)
    except chunk_cache.ChunkCacheError as exc:
        raise WorkflowError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI 视频工作台 P0 控制层（兼容 Orkas plan.json）")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("cache-asr", help="按源 SHA256 注册或复用已有转录")
    p.add_argument("--project", required=True)
    p.add_argument("--source", required=True)
    p.add_argument("--segments")
    p.add_argument("--words")
    p.add_argument("--timeline-plan", help="words 属于剪后节目时，用此 Plan 映回源时间")
    p.add_argument("--language", default="unknown")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=command_cache_asr)

    p = sub.add_parser("migrate-plan", help="兼容扩展现有 plan.json")
    p.add_argument("--project", required=True)
    p.add_argument("--plan")
    p.set_defaults(func=command_migrate_plan)

    p = sub.add_parser("audio-preview", help="从 MASTER_EDIT_PLAN 生成真实音频预览")
    p.add_argument("--project", required=True)
    p.add_argument("--output")
    p.set_defaults(func=command_audio_preview)

    p = sub.add_parser("audit-cuts", help="用词级时间戳、能量/静音、语义和帧边界审计剪口")
    p.add_argument("--project", required=True)
    p.set_defaults(func=command_audit_cuts)

    p = sub.add_parser("apply-patch", help="局部修改 MASTER_EDIT_PLAN")
    p.add_argument("--project", required=True)
    p.add_argument("--patch", required=True)
    p.add_argument("--expected-plan-hash", help="可选：提交前要求当前 Plan SHA256 精确匹配")
    p.add_argument("--expected-revision", type=int, help="可选：提交前要求当前 patch_revision 精确匹配")
    p.add_argument("--idempotency-key", help="可选：幂等键，重复提交同内容安全返回不重复写入")
    p.set_defaults(func=command_apply_patch)

    p = sub.add_parser("delta-qa", help="按变更范围生成最小 QA")
    p.add_argument("--project", required=True)
    p.add_argument("--change", action="append", choices=sorted(PATCH_SCOPES))
    p.set_defaults(func=command_delta_qa)

    p = sub.add_parser("qa-audio", help="验证音频预览解码和时长")
    p.add_argument("--project", required=True)
    p.set_defaults(func=command_qa_audio)

    p = sub.add_parser("stop-check", help="应用 STOP RULE")
    p.add_argument("--project", required=True)
    p.set_defaults(func=command_stop_check)

    p = sub.add_parser("gate", help="检查昂贵操作是否达到状态门槛")
    p.add_argument("--project", required=True)
    p.add_argument("--operation", required=True, choices=["audio_preview", "broll_or_complex_visual", "video_proxy", "final_render", "name_final_master"])
    p.set_defaults(func=command_gate)

    p = sub.add_parser("transition", help="经验证后推进一个项目状态")
    p.add_argument("--project", required=True)
    p.add_argument("--to", required=True, choices=STATES)
    p.add_argument("--reason", required=True)
    p.set_defaults(func=command_transition)

    p = sub.add_parser("status", help="读取最小恢复状态")
    p.add_argument("--project", required=True)
    p.set_defaults(func=command_status)

    p = sub.add_parser("doctor", help="只读健康诊断：核对哨兵、五方哈希一致性、脏范围与字幕质量")
    p.add_argument("--project", required=True)
    p.set_defaults(func=command_doctor)

    p = sub.add_parser("recover-patch", help="安全校验并恢复中断的补丁事务与哨兵")
    p.add_argument("--project", required=True)
    p.add_argument("--strategy", choices=("verify-only", "restore-last-consistent"), default="verify-only")
    p.set_defaults(func=command_recover_patch)

    p = sub.add_parser("render", help="默认自动选择 Chunk Cache；不安全时交回现有 Full Render")
    p.add_argument("--project", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--target-duration", type=float, default=20.0)
    p.add_argument("--max-duration", type=float, default=30.0)
    p.set_defaults(func=command_render_auto)

    p = sub.add_parser("chunk-plan", help="按主 Plan 安全边界建立 Chunk manifest")
    p.add_argument("--project", required=True)
    p.add_argument("--target-duration", type=float, default=20.0)
    p.add_argument("--max-duration", type=float, default=30.0)
    p.add_argument("--width", type=int)
    p.add_argument("--height", type=int)
    p.add_argument("--fps", type=float)
    p.set_defaults(func=command_chunk_plan)

    p = sub.add_parser("chunk-render", help="只渲染 DIRTY Chunk，复用 CLEAN Chunk")
    p.add_argument("--project", required=True)
    p.add_argument("--no-cache", action="store_true", help="关闭缓存并渲染全部 Chunk；不影响原完整 Render 路径")
    p.set_defaults(func=command_chunk_render)

    p = sub.add_parser("chunk-assemble", help="兼容性检查后拼接 Chunk，并 mux 连续全局音频")
    p.add_argument("--project", required=True)
    p.add_argument("--output", required=True)
    p.set_defaults(func=command_chunk_assemble)

    p = sub.add_parser("prepare-broll", help="逐帧核对异帧率 B-roll，返回供 Director 放入 Plan 的实体")
    for flag in ("project","source","id","start","end","fps"):
        p.add_argument("--"+flag, required=True)
    p.add_argument("--source-in", default="0")
    p.add_argument("--effect", choices=("double","half","freeze","dissolve"),
                   help="仅处理画面，按原帧率准备二倍速、半速、定格或双素材溶解")
    p.add_argument("--second", help="溶解的第二段本地画面素材")
    p.add_argument("--second-in", default="0")
    p.set_defaults(func=command_prepare_broll)

    p = sub.add_parser("prepare-cut-dissolve", help="相邻主剪口等长叠化，保留主轨原声硬切，返回待导入的画面实体")
    for flag in ("project", "left-id", "right-id", "fps"):
        p.add_argument("--" + flag, required=True)
    p.add_argument("--frames", type=int, required=True, help="两边合计帧数，须为偶数")
    p.add_argument("--id")
    p.set_defaults(func=command_prepare_cut_dissolve)

    p = sub.add_parser("chunk-status", help="读取 Chunk manifest 与最近效率指标")
    p.add_argument("--project", required=True)
    p.set_defaults(func=command_chunk_status)
    p = sub.add_parser("chunk-recertify", help="显式重新解码认证；保留所有历史收据，不修改媒体")
    p.add_argument("--project", required=True)
    p.add_argument("--candidate")
    p.add_argument("--request-id", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--decode-timeout-seconds", type=float)
    p.set_defaults(func=command_chunk_recertify)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        result = args.func(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (WorkflowError, subprocess.CalledProcessError, ValueError, KeyError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
