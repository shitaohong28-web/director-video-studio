"""Verify one caption reflow using the existing patch journal and render cache.

No wording, timing, audio or visual edit is auto-approved here. Only an
already accepted layout change may advance to full candidate QA.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path

import video_workflow as wf

SCOPES = {"sanity", "subtitle_text", "subtitle_sync"}


def _matches_reflow(before, plan, patch):
    if patch.get("op") != "replace_subtitle" or not patch.get("subtitle_id"):
        return False
    old = copy.deepcopy(before)
    targets = [e for e in old.get("entities", []) if e.get("type") == "SUBTITLE"
               and e.get("id") == patch["subtitle_id"]]
    if len(targets) != 1 or not isinstance(patch.get("text"), str):
        return False
    orig, replacement = targets[0].get("text", ""), patch["text"]
    # Preserve spaces within words and punctuation. A newline may replace
    # one inter-word space or sit between two continuous CJK characters.
    def comparable(line):
        line = re.sub(r"(?<=[\u3400-\u9fff，。！？、])\n(?=[\u3400-\u9fff])", "", line)
        return line.replace("\n", " ")
    if orig == replacement or comparable(orig) != comparable(replacement):
        return False
    targets[0]["text"] = replacement
    old["patch_revision"] = int(old.get("patch_revision", 0)) + 1
    old["updated_at"] = plan.get("updated_at")
    return old == plan


def pending_reflow(job, manifest, plan, qa):
    """Require a single observed edit against the recorded previous candidate."""
    from revision_transaction import require_local
    if (not isinstance(qa, dict) or qa.get("mode") != "delta" or qa.get("plan_hash") != wf.sha256_json(plan)
            or qa.get("metrics", {}).get("render_decode") != "PENDING"
            or set(qa.get("checks", {})) != SCOPES or set(qa.get("checks", {}).values()) != {"PENDING"}
            or set(qa.get("changed_scopes", [])) != SCOPES
            or set(wf.load_state(job).get("dirty_scopes", [])) != SCOPES):
        return None
    wf.require_no_pending_patch_recovery(job)
    old = (manifest.get("stages") or {}).get("qa") or {}
    path = require_local(job, "qa/automated.json")
    if not path.is_file() or old.get("output_hashes", {}).get(str(path)) != wf.sha256_file(path):
        return None
    result = wf.read_json(path)
    history = wf._load_patch_journal(require_local(job, wf.PATCH_LOG))
    if not history or result.get("automated_pass") is not True:
        return None
    entry = history[-1]
    if (entry["after"] != qa["plan_hash"] or entry["before"] != result["plan_hash"]
            or entry["revision"] != plan["patch_revision"] or not result.get("plan_file_sha256")):
        return None
    before_path = require_local(job, "history/plan-" + result["plan_file_sha256"][:16] + ".json")
    if not before_path.is_file():
        return None
    before = wf.read_json(before_path)
    if wf.sha256_json(before) != entry["before"] or not _matches_reflow(before, plan, entry["patch"]):
        return None
    return entry


def measure(director):
    """Call under Director lock, after preparation. Leave pending on uncertainty."""
    from media_policy import require_isolated
    import chunk_cache as chunks
    import subtitle_guard
    from t05_audio_contract import require_current
    from cinematic import require as require_creative_plan
    from revision_transaction import require_local
    require_isolated()
    job = director.job
    wf.require_write(job)
    director.mutable()
    plan = wf.load_master(job)
    qa_file = require_local(job, wf.QA_NAME)
    if not qa_file.is_file():
        return None
    sha = wf.sha256_file(qa_file)
    qa = wf.read_json(qa_file)
    entry = pending_reflow(job, director.m, plan, qa)
    if not entry or not plan.get("chunk_cache", {}).get("enabled"):
        return None
    require_creative_plan(director, plan)
    audio_path, _ = require_current(job, plan)
    director.validate(plan)
    sanity = wf.validate_plan(plan)
    audit = subtitle_guard.audit_subtitles(job, plan)
    if sanity or audit["error_count"]:
        raise ValueError(f"Reflow blocked: plan={sanity}, subtitle errors={audit['error_count']}")
    cues = director.qa_subtitles(job, plan)
    sid = entry["patch"]["subtitle_id"]
    target = next(e for e in plan["entities"] if e.get("id") == sid)
    matching = [e for e in cues if e.get("entity_id") == sid]
    if len(matching) != 1:
        raise ValueError("Reflow target missing or duplicated in subtitle track")
    cue = matching[0]
    if (abs(cue["start"] - float(wf.parse_rational(target["start"]))) > 0.011
            or abs(cue["end"] - float(wf.parse_rational(target["end"]))) > 0.011
            or cue["fields"][-1].replace("\\N","\n") != target["text"]):
        raise ValueError("Reflow text or presentation time did not reach the rendered subtitle track")

    delta = chunks.render_all(job)
    cache = wf.read_json(job / chunks.MANIFEST_REL)
    observations = []
    for row in cache["chunks"]:
        chunks.validate_chunk_contract(job, cache, row)
        output = chunks.resolve_path(job, row["output"])
        director.command(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(output),
                          "-map", "0:v:0", "-f", "null", "-"], "reflow_decode_" + row["chunk_id"])
        digest = wf.sha256_file(output)
        if digest != row["output_hash"]:
            raise ValueError("Chunk changed during reflow verification")
        observations.append({"id": row["chunk_id"], "sha256": digest})
    if not observations or len(observations) != delta["metrics"]["total_chunks"]:
        raise ValueError("Missing reflow decode evidence")
    if (wf.sha256_file(qa_file) != sha or wf.load_master(job) != plan
            or pending_reflow(job, director.m, plan, qa) != entry):
        raise ValueError("Candidate changed during reflow checks")
    qa["subtitle_recheck"] = {
        "before": entry["before"], "after": entry["after"], "target_id": sid,
        "audio_sha256": wf.sha256_file(audio_path), "subtitle_audit": audit,
        "cue_range": [cue["start"],cue["end"]], "chunk_observations": observations,
        "cache_logs": delta["logs"], "cache_counts": delta["metrics"],
    }
    qa["checks"]["sanity"] = "PASS" if not sanity else "FAIL"
    qa["checks"]["subtitle_text"] = "PASS" if audit["error_count"] == 0 else "FAIL"
    qa["checks"]["subtitle_sync"] = "PASS" if matching else "FAIL"
    qa["metrics"]["render_decode"] = "PASS" if observations else "PENDING"
    qa["metrics"]["subtitle_errors"] = audit["error_count"]
    wf.write_json(qa_file, qa)
    return qa["subtitle_recheck"]
