"""AI Video Director: durable orchestration over the existing P0/P1/OVS engines.

Semantic work runs in the invoking Codex Director via the project skill. No hidden
LLM service, media downloader, TTS provider, or replacement editing engine.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import struct
import zlib
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

VERSION = "1.0.0"
MODULE = Path(__file__).resolve().parent
WORKSPACE = Path(os.environ.get("VIDEO_DIRECTOR_WORKSPACE", str(MODULE.parents[1])))
JOBS = Path(os.environ.get("VIDEO_DIRECTOR_JOBS", str(MODULE / "jobs")))
STATES = {"NEW", "RESEARCHING", "RESEARCH_READY", "SOURCE_BLOCKED", "SOURCE_READY",
          "PLANNING", "RENDERING", "QA_CHECKING", "WAITING_HUMAN_REVIEW", "REVISING", "FINALIZED", "FAILED"}
for _extra_dir in (WORKSPACE / "modules/video-reviewer-agent", WORKSPACE / "tools"):
    if str(_extra_dir) not in sys.path:
        sys.path.insert(0, str(_extra_dir))
import video_workflow as p0
import chunk_cache as chunks
import revision_transaction as revision_tx
from t04_contract import SamplingContractError, require_no_full_render
from revision_write_fence import Operation, metadata_write_scope, has_revision_writer, managed_marker, require_write, revision_lineage
from workflow_orchestrator import (Meter, stage_contract, heavy_slot, ResourceBusy, consume_revision,
                                   profiled_run, CANDIDATE_QA_CONTRACT, is_local_test_manifest)
from studio_profiles import record as record_profile, home as profile_home
from director_job_lock import DirectorError, lock
JOBS = Path(os.environ.get("VIDEO_DIRECTOR_JOBS", str(profile_home() / "jobs/director")))
FREEZE_INTENT = "qa/final_freeze_intent.json"
FREEZE_RECEIPT = "qa/final_freeze.json"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def freeze_started(job, manifest, state):
    """Snapshot, Range and human actions must agree on partially frozen jobs."""
    return bool(manifest.get("state") == "FINALIZED" or manifest.get("freeze")
                or "freeze_delivery" in manifest or (job / FREEZE_INTENT).exists()
                or isinstance(state, dict) and (state.get("final_master_frozen")
                                                or state.get("status") == "FINAL_MASTER"))


def manifest_io(path, operation):
    """Bridge brief Windows share conflicts while replacing the Job manifest."""
    if os.name != 'nt' or path.name != 'job_manifest.json':
        return operation()
    for delay in (.01, .02, .04, .08):
        try:
            return operation()
        except PermissionError as exc:
            if getattr(exc,'winerror',None) not in (None, 5, 32, 33):
                raise
            time.sleep(delay)
    return operation()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write(path, obj):
    p0.write_json(Path(path), obj)


def digest(obj):
    return p0.sha256_json(obj)


def filehash(path):
    return p0.sha256_file(Path(path))


def require_local_media_isolation():
    reviewer_dir=str(WORKSPACE/"modules/video-reviewer-agent")
    if reviewer_dir not in sys.path: sys.path.insert(0,reviewer_dir)
    from media_policy import require_isolated
    return require_isolated()


def research_reading_status(research):
    # Timecode coverage from a file importer is not a Director's reading.
    return None if (research.get("meta") or {}).get("origin") == "local_user_import" else True


def normalize_url(raw):
    raw = raw.strip()
    # A local archive has no guaranteed public URL. Bind the exact bytes instead.
    if re.fullmatch(r"local://sha256/[0-9a-f]{64}", raw):
        return raw, {"platform": "local_test", "video_id": None, "sha256": raw.rsplit("/", 1)[1]}
    if "://" not in raw:
        raw = "https://" + raw
    u = urlsplit(raw)
    if u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password:
        raise DirectorError("需要无凭证的具体 http(s) 视频 URL")
    host = u.hostname.lower()
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
        vid = u.path.strip("/") if host == "youtu.be" else parse_qs(u.query).get("v", [""])[0]
        if u.path.startswith(("/shorts/", "/embed/", "/live/")):
            vid = u.path.split("/")[2]
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            raise DirectorError("youtube.com 是首页；需要 watch?v=... 或 youtu.be/... 的具体视频链接")
        return "https://www.youtube.com/watch?v=" + vid, {"platform": "youtube", "video_id": vid}
    if u.path in {"", "/"}:
        raise DirectorError("需要具体视频 URL，不能使用平台首页")
    # Preserve signed query parameters and path case; only fragments are irrelevant.
    url = urlunsplit((u.scheme.lower(), u.netloc.lower(), u.path, u.query, ""))
    return url, {"platform": "provided_url", "video_id": None}



def resolve_job(value):
    path = Path(value).absolute()
    if not path.is_dir():
        path = JOBS / value
    if not (path / "job_manifest.json").is_file():
        raise DirectorError("Job 不存在: " + str(path))
    return path


class AsrRecoveryBlocked(DirectorError):
    """The cached ASR command cannot replace the current failure evidence."""


class Director:
    def __init__(self, job, *, read_only=False):
        self.job = job
        manifest = job / "job_manifest.json"
        self.m = manifest_io(manifest, lambda: read(manifest))
        if self.m.get("schema_version") != 1 or self.m.get("state") not in STATES:
            raise DirectorError("Job Manifest 版本或状态非法")
        if (not read_only and self.m["state"] != "FINALIZED" and "intake" not in self.m["stages"]
                and not p0.load_state(job).get("final_master_frozen")):
            self.m["stages"]["intake"]={"input":{"url":self.m["source_url"]},"outputs":[str(job/"job_manifest.json")],
                "status":"DONE","error":None,"evidence":[self.m["identity"]],"dependencies":[],"cache_key":digest({"url":self.m["source_url"]}),
                "checkpoint":"existing_job_intake_restored","result":{"job":str(job)},"attempts":0}
            self.save()
        self._sync_loaded_plan_token()

    def _plan_version_token(self, manifest=None):
        data = self.m if manifest is None else manifest
        return (data.get("plan_revision"), (data.get("stages") or {}).get("plan", {}).get("cache_key"))

    def _sync_loaded_plan_token(self):
        self._loaded_plan_token = self._plan_version_token(self.m)

    def save(self):
        self.m["updated_at"] = now()
        manifest = self.job / "job_manifest.json"
        manifest_io(manifest, lambda: write(manifest, self.m))
        self._sync_loaded_plan_token()

    def event(self, action, **details):
        self.m.setdefault("audit", []).append({"at": now(), "action": action, **details})
        self.save()

    def state(self, state, reason):
        old = self.m["state"]
        if old == "FINALIZED" and state != old:
            raise DirectorError("已冻结；修改需要明确创建新版本 Job")
        self.m["state"] = state
        self.event("state", previous=old, current=state, reason=reason)

    def mutable(self):
        if self.m.get('operator_hold', {}).get('active'):
            raise DirectorError('USER_HOLD_DUPLICATE_TOPIC: production is paused by the user')
        if self.m["state"] == "FINALIZED" or p0.load_state(self.job).get("final_master_frozen"):
            raise DirectorError("FINAL_MASTER 已冻结；禁止普通恢复修改")

    def certify_current_candidate(self, candidate):
        if managed_marker(self.job) and not has_revision_writer(self.job):
            return chunks.require_project_certification(self.job, candidate=candidate, read_only=True)
        return chunks.require_project_certification(self.job, candidate=candidate)

    def require_candidate_certification(self, candidate=None, *, read_only=False):
        """Keep every cached/recovered candidate behind the same P0 gate."""
        candidate = Path(candidate) if candidate is not None else self.job / "REVIEW_MASTER.mp4"
        if not candidate.is_absolute(): candidate = self.job / candidate
        candidate = candidate.resolve()
        read_only = read_only or bool(managed_marker(self.job) and not has_revision_writer(self.job))
        try:
            if candidate != (self.job / "REVIEW_MASTER.mp4").resolve():
                raise DirectorError("P0_CANDIDATE_OUTSIDE_JOB: 只能恢复本 Job 的 REVIEW_MASTER.mp4")
            result = (chunks.require_project_certification(self.job, candidate=candidate, read_only=True)
                      if read_only else self.certify_current_candidate(candidate))
        except Exception as exc:
            if read_only:
                raise
            error = {"at": now(), "type": type(exc).__name__, "message": str(exc)}
            self.m["p0_certification"] = {"status": "BLOCKED", "candidate": str(candidate),
                "contract_version": chunks.P0_CONTRACT_VERSION, "error": error}
            self.m["last_error"] = error
            self.m["next_action"] = {"kind": "P0_CERTIFICATION_BLOCKED", "candidate": str(candidate),
                "reason": str(exc), "automatic_render": False,
                "required_action": "保留当前候选与认证证据，修复具体 Chunk/边界/帧数问题后显式恢复"}
            self.state("FAILED", str(exc))
            raise
        if result.get("status") == "FROZEN_READ_ONLY":
            raise DirectorError("FROZEN_READ_ONLY: 已冻结工程只能读取既有结果，不能推进认证或审核")
        if read_only:
            return result
        self.m["p0_certification"] = {"status": "CERTIFIED", "candidate": str(candidate),
            "contract_version": chunks.P0_CONTRACT_VERSION, "evidence": result}
        self.save()
        return result

    def bind_runtime(self, runtime):
        self.mutable()
        if (not isinstance(runtime, dict) or set(runtime) != {"agent_id", "thread_id"}
                or runtime.get("agent_id") != "/root"
                or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", runtime.get("thread_id", ""))):
            raise DirectorError("运行身份必须为实际根 Agent 与原生聊天 ID")
        studio = self.m.get("studio_task")
        prior = studio.get("director_runtime") if studio else self.m.get("director_runtime")
        if prior and prior != runtime:
            raise DirectorError("已绑定另一 Director；需要显式交接，不能覆盖审核身份")
        if studio is not None:
            studio["director_runtime"] = runtime
        else:
            self.m["director_runtime"] = runtime
        self.m["authority_contract"] = 2
        self.event("director_runtime_bound", runtime=runtime)
        return runtime

    def blocked(self,name,inputs,outputs,reason,dependencies=()):
        self.m["stages"][name]={"input":inputs,"outputs":list(map(str,outputs)),"status":"BLOCKED",
                 "error":{"type":"RequiredInput","message":reason,"at":now()},"evidence":[],
                 "dependencies":list(dependencies),"cache_key":digest(inputs),"checkpoint":"waiting_for_required_input","attempts":0}
        self.save()

    def record_plan(self,plan):
        semantic=copy.deepcopy(plan)
        semantic.pop("updated_at",None)
        for s in semantic.get("segments",[]):
            if s.get("evidence"):s["evidence"].pop("cut_basis",None)
            if s.get("evidence")=={}:s.pop("evidence",None)
        def record():
            output=self.job/"history"/("plan-"+digest(semantic)[:24]+".json")
            write(output,semantic)
            return {"canonical":str(self.job/p0.PLAN_NAME),"semantic_hash":digest(semantic)},[output],[{"kind":"Director semantic plan","canonical":str(self.job/p0.PLAN_NAME)}]
        return self.stage("plan",{"plan_semantic_hash":digest(semantic)},record,
                          ["asset_prepare"] if self.m.get("studio_task") else ["research","source"])

    def stage(self, name, inputs, fn, dependencies=(), *, pre_hit=None):
        meter = Meter()
        key = digest({"version": VERSION, "stage": name, "inputs": inputs})
        old = self.m["stages"].get(name, {})
        if name == "audio_master" and old.get("status")=="DONE" and any(
                not Path(p).resolve().is_relative_to(self.job.resolve())
                for p in [*old.get("outputs",[]),old.get("result",{}).get("path","")]):
            # Older READY clones recorded absolute output paths in their parent.
            # Never use those files as the new Job's audio stage.
            old = {}
        hashes = old.get("output_hashes", {})
        intact = bool(old.get("outputs")) and set(old["outputs"]) == set(hashes) and all(
            Path(p).is_file() and filehash(p) == h for p, h in hashes.items())
        if old.get("status") == "DONE" and old.get("cache_key") == key and intact:
            if pre_hit is not None:
                try:
                    pre_hit()
                except Exception as e:
                    old.update(status="FAILED", error={"type": type(e).__name__, "message": str(e), "at": now()},
                               checkpoint="cache_certification_blocked", metrics=meter.end())
                    old["contract"] = stage_contract(self.m["job_id"], name, old, key, old["metrics"])
                    self.m["failed_stage"] = name
                    self.event("stage_failed", stage=name, error=old["error"], cache_key=key, checkpoint=old["checkpoint"])
                    self.state("FAILED", str(e))
                    raise
            old["metrics"] = meter.end(hit=True)
            old["contract"] = stage_contract(self.m["job_id"], name, old, key, old["metrics"])
            self.event("cache_hit", stage=name, cache_key=key)
            return old["result"]
        if old.get("cache_key") == key and old.get("attempts", 0) >= 3:
            raise DirectorError(f"STOP RULE: {name} 同一输入已经失败三次；保留根因，先修依赖再恢复")
        record = {"input": inputs, "outputs": [], "status": "RUNNING", "error": None,
                  "evidence": [], "dependencies": list(dependencies), "cache_key": key,
                  "checkpoint": "started", "started_at": now(),
                  "attempts": (old.get("attempts", 0) if old.get("cache_key") == key else 0) + 1}
        record["retry_count"] = old.get("attempts",0) if old.get("cache_key")==key else 0
        self.m["stages"][name] = record
        self.save()
        try:
            with heavy_slot(name) if name in {"render", "audio_master", "asr", "qa"} else contextlib.nullcontext():
                result, outputs, evidence = fn()
            record.update(status="DONE", result=result, outputs=list(map(str, outputs)),
                          output_hashes={str(p): filehash(p) for p in outputs}, evidence=evidence,
                          checkpoint="committed", completed_at=now(), attempts=0)
            record["metrics"] = meter.end(outputs)
            record["metrics"]["failure_retries"] = record["retry_count"]
            record["execution_history"] = old.get("execution_history", []) + [record["metrics"]]
            record["contract"] = stage_contract(self.m["job_id"], name, record, key)
            if self.m.get("failed_stage")==name:self.m.pop("failed_stage",None)
            self.event("stage_done", stage=name, cache_key=key)
            return result
        except ResourceBusy as e:
            record.update(status="WAITING_RESOURCE", checkpoint="resume_this_stage_after_heavy_slot", attempts=max(0, record["attempts"]-1), metrics=meter.end())
            record["contract"] = stage_contract(self.m["job_id"], name, record, key)
            self.m["next_action"] = {"kind":"RESOURCE_WAIT", "stage":name, "reason":str(e)}
            self.save()
            raise
        except Exception as e:
            record.update(status="FAILED", error={"type": type(e).__name__, "message": str(e), "at": now()},
                          checkpoint="resume_this_stage")
            record["metrics"] = meter.end()
            record["metrics"]["failure_retries"] = record["retry_count"]
            record["contract"] = stage_contract(self.m["job_id"], name, record, key)
            self.m["failed_stage"] = name
            self.event("stage_failed",stage=name,error=record["error"],cache_key=key,checkpoint=record["checkpoint"])
            self.state("FAILED", str(e))
            raise

    def research(self, explicit=None):
        self.mutable()
        selected = Path(explicit) if explicit else None
        if selected is None:
            existing = self.m.get("research_origin")
            if existing and Path(existing).is_file():
                selected = Path(existing)
            else:
                root = WORKSPACE / "modules/browser-video-research/data"
                for path in sorted(root.glob("*/run.json")):
                    r = read(path)
                    if normalize_url(r["meta"]["source_url"])[0] == self.m["source_url"]:
                        selected = path
                        break
        if selected is None:
            self.blocked("research",{"source_url":self.m["source_url"]},[],"尚需浏览器研究证据",["intake"])
            self.state("RESEARCHING", "调用 $browser-video-research，复用缓存；现场只用人工交接后的 Edge")
            self.m["next_action"] = {"kind": "DIRECTOR_RESEARCH", "skill": "$browser-video-research",
                                     "source_url": self.m["source_url"], "browser_open_requested": self.m.get("browser_open_requested", False), "browser": "Microsoft Edge", "human_first": True}
            self.save()
            return False
        r = read(selected)
        if normalize_url(r["meta"]["source_url"])[0] != self.m["source_url"]:
            raise DirectorError("研究源身份不一致，禁止复用其他上传版本时间码")
        if self.m["identity"]["video_id"] and r["meta"].get("video_id") != self.m["identity"]["video_id"]:
            raise DirectorError("研究 video_id 不一致")
        transcript = r.get("transcript", {}).get("segments", [])
        if not transcript or not r.get("analysis", {}).get("overview"):
            raise DirectorError("研究缺字幕或完整内容理解")
        duration = float(r["meta"]["duration_seconds"])
        cursor = 0.
        for row in sorted(r["analysis"].get("coverage", []), key=lambda x: x["start"]):
            if float(row["start"]) > cursor + 1:
                raise DirectorError("全文理解 coverage 有缺口")
            cursor = max(cursor, float(row["end"]))
        if cursor < duration - 1:
            raise DirectorError("全文理解 coverage 不完整")
        self.m["research_origin"] = str(selected.absolute())
        def execute():
            snap = self.job / "research/run.json"
            write(snap, r)  # retain null audio and human approval; never promote boundaries
            report = self.job / "research/research_report.md"
            original = selected.parent / "research_report.md"
            if original.is_file():
                shutil.copy2(original, report)
            else:
                report.write_text("# 视频研究\n\n" + r["analysis"]["overview"] + "\n\n来源: " + self.m["source_url"], "utf-8")
            write(self.job / "research/clips.json", r.get("clips", []))
            summary = {"research_sha256": filehash(snap), "origin": str(selected.absolute()),
                       "transcript_segments": len(transcript), "chapters": len(r["meta"].get("chapters", [])),
                       "candidates": len(r.get("clips", [])),
                       "browser_verified": sum(c.get("browser_verified") is True for c in r.get("clips", [])),
                       "audio_verified": sum(c.get("audio_verified") is True for c in r.get("clips", [])),
                       "human_approved": sum(c.get("human_approved") is True for c in r.get("clips", [])),
                       "full_transcript_understood": research_reading_status(r), "full_audio_heard": None}
            return summary, [snap, report, self.job / "research/clips.json"], [{"kind": "existing_research", "path": str(selected)}]
        self.stage("research", {"source_url": self.m["source_url"], "origin_sha256": filehash(selected)}, execute)
        self.state("RESEARCH_READY", "已有研究已按同源身份导入；听音/批准保持独立")
        return True

    def source(self):
        self.mutable()
        path = self.job / "source_manifest.json"
        if not path.exists():
            registries=[Path(os.environ.get("VIDEO_SOURCE_REGISTRY", str(MODULE / "source_registry.json")))]
            if os.environ.get("VIDEO_SOURCE_REGISTRY_FALLBACK"):
                registries.append(Path(os.environ["VIDEO_SOURCE_REGISTRY_FALLBACK"]))
            for registry in registries:
                if not registry.exists(): continue
                entry = read(registry).get(self.m["source_url"])
                if entry:
                    write(path, entry)
                    break
        if not path.exists():
            self.state("SOURCE_BLOCKED", "无已确认授权的本地可编辑媒体；禁止伪造或绕平台取得媒体")
            write(path, {"schema_version": 1, "source_url": self.m["source_url"], "status": "BLOCKED",
                         "media_path": None, "rights": None, "requested_mode": "browser_live_playback", "error": "HUMAN_EDGE_HANDOFF_REQUIRED"})
            self.m["next_action"] = {"kind": "HUMAN_BROWSER_HANDOFF", "browser": "Microsoft Edge", "source_url": self.m["source_url"], "required": "在专用 Edge 亲自打开视频、登录/验证，正常播放后回复接管；来源授权在未声明时仍须确认"}
            self.blocked("source",{"source_url":self.m["source_url"]},[path],"NO_AUTHORIZED_EDITABLE_SOURCE",["research"])
            self.save()
            return False
        source = read(path)
        if not source.get("media_path"):
            if (source.get("capture_evidence") or {}).get("preview"):
                from source_review import request_source_review
                action = request_source_review(self.job, source)
                self.m["source_review"] = {"workflow": action["workflow"], "sample": action["sample"],
                    "source_context": action["source_context"], "review_type": "SOURCE_QUALITY_REVIEW"}
                self.m["next_action"] = action
                self.blocked("source", {"source_url": self.m["source_url"], "source_review": self.m["source_review"]},
                    [path], "HUMAN_SOURCE_REVIEW_REQUIRED" if action.get("independent_review_completed") else "INDEPENDENT_SOURCE_REVIEW_PENDING", ["research"])
                self.state("SOURCE_BLOCKED", "Source sample is scheduled for independent review; full source remains unregistered")
                return False
            rights = source.get("rights") or {}
            declared = rights.get("editable") is True and bool(rights.get("basis"))
            live = source.get("requested_mode") == "browser_live_playback"
            reason = (source.get("error") or "LIVE_CAPTURE_NOT_READY") if live else (
                "MEDIA_LOCATION_MISSING" if declared else source.get("error", "NO_AUTHORIZED_EDITABLE_SOURCE"))
            required = "同步网页画面与原声的实时采集通道" if live else (
                "可编辑媒体文件路径" if declared else "授权本地视频路径与许可说明")
            handoff_path = self.job / "browser_handoff.json"
            handoff = read(handoff_path) if handoff_path.exists() else {}
            waiting_edge = live and handoff.get("status") != "ACTIVE"
            if waiting_edge:
                reason = (handoff.get("error") or {}).get("message") or "HUMAN_EDGE_HANDOFF_REQUIRED"
                required = "用户在专用 Edge 亲自打开目标视频并回复接管；不自动导航或重试"
            self.m["next_action"] = {"kind": "HUMAN_BROWSER_HANDOFF" if waiting_edge else ("DIRECTOR_SOURCE_CAPTURE" if live else "USER_SOURCE"),
                "rights_declared": declared, "required": required, "browser": "Microsoft Edge", "human_first": True,
                "source_url": self.m["source_url"], "handoff_path": str(handoff_path)}
            self.blocked("source",{"source_url":self.m["source_url"],"rights":rights,
                "requested_mode":source.get("requested_mode"),"capture_evidence":source.get("capture_evidence")},
                [path],reason,["research"])
            self.state("SOURCE_BLOCKED", reason)
            return False
        media = Path(source["media_path"])
        if not media.is_file():
            raise DirectorError("登记源不存在: " + str(media))
        if normalize_url(source["source_url"])[0] != self.m["source_url"]:
            raise DirectorError("源登记 URL 不一致")
        rights = source.get("rights", {})
        if rights.get("editable") is not True or not rights.get("basis"):
            self.state("SOURCE_BLOCKED", "媒体权利未确认")
            return False
        actual = filehash(media)
        if self.is_local_test() and self.m["source_url"] != "local://sha256/" + actual:
            raise DirectorError("LOCAL_TEST_SOURCE_MISMATCH")
        if actual != source.get("sha256"):
            raise DirectorError("源 SHA256 已变化；须重新登记，保留旧计划与证据")
        def execute():
            require_local_media_isolation()
            probe = chunks.probe(media)
            if not probe["has_audio"] or min(probe["width"], probe["height"]) < 720:
                raise DirectorError("源缺音频或低于正式候选 720p 画质底线")
            if not source.get("timebase", {}).get("verified"):
                raise DirectorError("本地媒体与研究源时间轴尚未确认；不能直接套用浏览器时间码")
            source.update(status="READY", probe=probe)
            write(path, source)
            return source, [path], [rights, source["timebase"]]
        self.stage("source", {"source_sha256": actual, "rights": rights, "timebase": source.get("timebase")}, execute, ["research"])
        self.state("SOURCE_READY", "授权、实际媒体、画质与时间轴已确认")
        return True

    def register(self, media, rights, timebase, transcript=None, words=None):
        self.mutable()
        media = Path(media).absolute()
        if not media.is_file():
            raise DirectorError("本地媒体不存在")
        if rights.get("editable") is not True or not rights.get("basis"):
            raise DirectorError("许可必须明确 editable=true 与 basis")
        from studio_pipeline import production_rights
        if not self.is_local_test() and not production_rights(rights):
            raise DirectorError("PRODUCTION_RIGHTS_REQUIRED: invalid or trial-only source permission")
        if self.is_local_test() and (rights.get("scope") != "isolated_test"
                or self.m["source_url"] != "local://sha256/" + filehash(media)):
            raise DirectorError("LOCAL_TEST_SOURCE_MISMATCH")
        captured = timebase.get("kind") == "browser_capture"
        if not timebase.get("verified") or not timebase.get("evidence"):
            raise DirectorError("须记录本地与 URL 同源时间轴的真实依据")
        if captured:
            capture = read(timebase["capture_manifest_path"])
            if normalize_url(capture["source_url"])[0] != self.m["source_url"] or capture["media_sha256"] != filehash(media):
                raise DirectorError("采集来源或媒体 hash 不一致")
            human = capture.get("human_sync_review", {})
            if capture.get("technical_pass") is not True or human.get("origin") != "human_user" or human.get("pass") is not True or not human.get("statement"):
                raise DirectorError("真实采集技术/真人声画验收未通过")
            if not 0 <= float(capture["source_start"]) < float(capture["source_end"]):
                raise DirectorError("采集 URL 源区间非法")
        elif float(timebase.get("offset_seconds", 0)) != 0:
            raise DirectorError("偏移源须先确认时间轴；禁止直接套用浏览器时间码")
        s = {"schema_version": 1, "source_url": self.m["source_url"], "status": "REGISTERED",
             "media_path": str(media), "sha256": filehash(media), "bytes": media.stat().st_size,
             "rights": rights, "timebase": timebase, "registered_at": now(),
             "transcript_path": str(Path(transcript).absolute()) if transcript else None,
             "words_path": str(Path(words).absolute()) if words else None}
        if self.m.get('selection'):
            from topic_guard import require
            require(self.m['selection'], source_url=self.m['source_url'], media_hashes=[s['sha256']], exclude=self.job)
        old = self.job / "source_manifest.json"
        if old.exists():
            old_s = read(old)
            if old_s == s:
                return
            write(self.job / "history" / ("source-" + digest(old_s)[:16] + ".json"), old_s)
        write(old, s)
        registry = Path(os.environ.get("VIDEO_SOURCE_REGISTRY", str(MODULE / "source_registry.json")))
        with lock(registry.parent):
            entries = read(registry) if registry.exists() else {}
            entries[self.m["source_url"]] = s
            write(registry, entries)
        self.event("source_registered", sha256=s["sha256"], rights=rights, timebase=timebase)

    def asr(self, *, asr_audio_sha256=None):
        source = read(self.job / "source_manifest.json")
        media = Path(source["media_path"])
        sha = source["sha256"]
        local = self.job / "cache/asr" / sha
        if (local / "metadata.json").exists():
            return p0.command_cache_asr(argparse.Namespace(project=str(self.job), source=str(media), force=False, segments=None, words=None))
        segments = source.get("transcript_path")
        words = source.get("words_path")
        if not segments:
            r = read(self.job / "research/run.json")
            rows = r["transcript"]["segments"]
            normalized = [{"start": float(row.get("start", row.get("seconds", 0))),
                           "end": float(row.get("end", rows[i+1].get("start", rows[i+1].get("seconds", 0)) if i+1 < len(rows) else r["meta"]["duration_seconds"])),
                           "text": row["text"]} for i, row in enumerate(rows)]
            segments = str(self.job / "research/source_segments.json")
            write(segments, normalized)
        return p0.command_cache_asr(argparse.Namespace(project=str(self.job), source=str(media), force=False,
                      segments=segments, words=words, timeline_plan=None, language="original",
                      asr_audio_sha256=asr_audio_sha256))

    def transcribe(self):
        # Explicit command only on cache MISS and caption absence; never implicit in render.
        if self.m.get("operator_hold", {}).get("active"):
            raise AsrRecoveryBlocked("USER_HOLD_DUPLICATE_TOPIC: production is paused by the user")
        self.mutable()
        checkpoint = self.m.get("asr_registration")
        state = self.m.get("state")
        if not isinstance(state, str) or not state.strip():
            raise DirectorError("JOB_MANIFEST_CORRUPT: missing job state")
        if state == "FAILED" and not checkpoint:
            raise AsrRecoveryBlocked("ASR_RECOVERY_BLOCKED: no owned ASR registration for the current failure")
        if self.m.get("studio_task"):
            if checkpoint:
                raise AsrRecoveryBlocked("ASR_RECOVERY_BLOCKED: Director Job type changed")
            from studio_pipeline import transcribe_assets
            return transcribe_assets(self)
        try:
            source = read(revision_tx.require_local(self.job.resolve(), "source_manifest.json"))
            media = Path(source["media_path"])
            cache = self.job / "cache/asr" / source["sha256"]
        except (OSError, ValueError, KeyError) as exc:
            if checkpoint:
                raise AsrRecoveryBlocked("ASR_RECOVERY_BLOCKED: registered source manifest changed") from exc
            raise
        if checkpoint or (cache / "metadata.json").is_file():
            return self.transcribe_cached(source, media, checkpoint)
        cli = Path(os.environ.get("VIDEO_WHISPER_CLI", str(WORKSPACE.parent / "Orkas-VideoStudio.runtime/whisper/bin/whisper-cli.exe")))
        model = Path(os.environ.get("VIDEO_WHISPER_MODEL", str(WORKSPACE.parent / "Orkas-VideoStudio.runtime/whisper/models/ggml-small.bin")))
        if not cli.is_file() or not model.is_file():
            raise DirectorError("本地 Whisper 运行时不存在")
        try:
            timeout = int(os.environ.get("VIDEO_ASR_TIMEOUT", "600"))
            threads = int(os.environ.get("VIDEO_WHISPER_THREADS", "2"))
        except ValueError as e:
            raise DirectorError("ASR timeout and threads must be integers") from e
        if not 1 <= timeout <= 1800: raise DirectorError("ASR timeout must be within 1..1800 seconds")
        if not 1 <= threads <= 8: raise DirectorError("ASR threads must be within 1..8")
        key = {"source_sha256": source["sha256"], "model_sha256": filehash(model), "whisper_sha256":filehash(cli), "threads":threads}
        def execute():
            from whisper_paths import workspace, copy_results
            staging=workspace(self.job/"research",digest(key))
            wav = staging / "input.wav"
            self.command(["ffmpeg", "-v", "error", "-nostdin", "-y", "-threads", "2", "-protocol_whitelist", "file,pipe", "-i", str(media), "-vn", "-ac", "1", "-ar", "16000", str(wav)], "extract_asr_audio", timeout=min(timeout,120))
            prefix = staging / "whisper"
            self.command([str(cli), "-m", str(model), "-f", str(wav), "-l", "auto", "-t", str(threads), "-osrt", "-ojf", "-of", str(prefix)], "whisper", timeout=timeout)
            copy_results(prefix,self.job/"research/whisper")
            prefix=self.job/"research/whisper"
            source["transcript_path"] = str(prefix) + ".srt"
            source["words_path"] = str(prefix) + ".json"
            write(self.job / "source_manifest.json", source)
            if filehash(media) != source["sha256"]:
                raise DirectorError("ASR source SHA256 changed during transcription")
            result = self.asr(asr_audio_sha256=filehash(wav))
            result["whisper_executed"] = True
            return result, [cache / "metadata.json", cache / "segments.json", cache / "words.json"], [{"tool": str(cli), **key}]
        return self.stage("asr", key, execute, ["source"])

    def transcribe_cached(self, source, media, checkpoint):
        """Recover only a verified cached-ASR registration owned by this Job."""
        from uuid import uuid4

        def manifest_guard():
            return digest({k: v for k, v in self.m.items() if k not in {"updated_at", "asr_registration"}})

        if checkpoint and (checkpoint.get("guard") != manifest_guard()
                           or self.m["state"] not in {"SOURCE_READY", "FAILED"}):
            raise AsrRecoveryBlocked("ASR_RECOVERY_BLOCKED: Job or latest failure changed")
        active = None
        args = argparse.Namespace(project=str(self.job), source=str(media), force=False, segments=None, words=None)

        def prepare(target, metadata, complete):
            nonlocal active
            if not checkpoint and (self.m["state"] != "SOURCE_READY" or self.m.get("failed_stage") or complete):
                return
            if p0.load_state(self.job)["status"] not in {"INGESTED", "TRANSCRIBED"}:
                if checkpoint:
                    raise AsrRecoveryBlocked("ASR_RECOVERY_BLOCKED: P0 advanced beyond ASR")
                return
            rights = source.get("rights") or {}
            word_evidence = metadata.get("word_evidence") or {}
            registration = metadata.get("registration") or {}
            if (rights.get("editable") is not True or not rights.get("basis")
                    or rights.get("revoked") or source.get("status") not in {None, "REGISTERED", "READY"}
                    or not metadata.get("words_count") or not metadata.get("artifact_sha256")
                    or not word_evidence.get("input_sha256") or not word_evidence.get("audio_sha256")
                    or registration.get("job") != str(self.job.resolve())
                    or registration.get("job_id") != self.m["job_id"]
                    or registration.get("source_sha256") != source["sha256"]):
                if checkpoint:
                    raise AsrRecoveryBlocked("ASR_RECOVERY_BLOCKED: authorization or word evidence changed")
                return
            whisper = WORKSPACE.parent / "Orkas-VideoStudio.runtime/whisper"
            executables = {"VIDEO_WHISPER_CLI": whisper / "bin/whisper-cli.exe",
                           "VIDEO_WHISPER_MODEL": whisper / "models/ggml-small.bin"}
            config = {"threads": os.environ.get("VIDEO_WHISPER_THREADS", "2"),
                      "timeout": os.environ.get("VIDEO_ASR_TIMEOUT", "600")}
            for setting, default in executables.items():
                path = Path(os.environ.get(setting, str(default))).resolve()
                config[setting] = {"path": str(path), "sha256": filehash(path) if path.is_file() else None}
            binding = {
                "job": str(self.job.resolve()),
                "job_id": self.m["job_id"],
                "source_manifest": filehash(self.job / "source_manifest.json"),
                "source_sha256": source["sha256"],
                "cache": str(target),
                "metadata": filehash(target / "metadata.json"),
                "words": metadata["artifact_sha256"]["words.json"],
                "audio": word_evidence["audio_sha256"],
                "config": config,
            }
            if checkpoint:
                if checkpoint.get("binding") != binding:
                    raise AsrRecoveryBlocked("ASR_RECOVERY_BLOCKED: source, ASR configuration or cache changed")
                active = checkpoint
            else:
                active = {"attempt_id": uuid4().hex, "phase": "register_transcript_cache",
                          "binding": binding, "guard": manifest_guard()}
                self.m["asr_registration"] = active
                self.save()

        try:
            result = p0.command_cache_asr(args, before_registration=prepare)
        except Exception as exc:
            # Errors before identity validation, including permission failures,
            # cannot acquire this registration checkpoint.
            if active is None or isinstance(exc, (PermissionError, AsrRecoveryBlocked)):
                if checkpoint:
                    raise AsrRecoveryBlocked(f"ASR_RECOVERY_BLOCKED: {exc}") from exc
                if active is not None:
                    self.m.pop("asr_registration")
                    self.save()
                raise
            if self.m["state"] != "FAILED":
                error = {"at": now(), "type": type(exc).__name__, "message": str(exc)}
                failure = {"at": now(), "action": "asr_registration_interrupted",
                           "stage": "asr", "attempt_id": active["attempt_id"], "error": error}
                self.m.setdefault("audit", []).append(failure)
                self.m.update(state="FAILED", failed_stage="asr", last_error=error)
                active["guard"] = manifest_guard()
                self.save()
            raise AsrRecoveryBlocked(f"ASR registration interrupted: {exc}") from exc

        if active is not None:
            self.m.pop("asr_registration")
            if checkpoint:
                # SOURCE_READY is the Director's pre-plan state. TRANSCRIBED is
                # recorded by the existing P0 commit in STATE.json.
                self.m["state"] = "SOURCE_READY"
                self.m.pop("failed_stage", None)
                self.m.setdefault("audit", []).append({
                    "at": now(), "action": "asr_registration_recovered", "stage": "asr",
                    "attempt_id": active["attempt_id"], "binding": active["binding"],
                    "cache": "HIT", "p0_state": "TRANSCRIBED", "whisper_executed": False,
                })
                result["director_recovery"] = {"attempt_id": active["attempt_id"], "state": "SOURCE_READY"}
            try:
                self.save()
            except OSError as exc:
                raise AsrRecoveryBlocked(f"ASR Job registration remains pending: {exc}") from exc
        return result

    def command(self, argv, label, timeout=None):
        require_local_media_isolation()
        self.event("command", label=label, argv=argv)
        log = self.job / "work/logs" / (label + "-" + str(len(self.m["audit"])) + ".txt")
        log.parent.mkdir(parents=True, exist_ok=True)
        try:
            process = profiled_run(argv, cwd=self.job, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as e:
            def text(value): return value.decode("utf-8",errors="replace") if isinstance(value,bytes) else (value or "")
            log.write_text(text(e.stdout) + "\n" + text(e.stderr), "utf-8")
            self.event("command_result", label=label, exit_code=None, log=str(log), timed_out=True, timeout_seconds=timeout)
            raise
        log.write_text(process.stdout + "\n" + process.stderr, "utf-8")
        self.event("command_result", label=label, exit_code=process.returncode, log=str(log), metrics=process.metrics)
        if process.returncode:
            raise DirectorError(f"{label} 失败 ({process.returncode}): {process.stderr[-1800:]}")
        return process.stdout

    def validate(self, plan, *, material_preview=False):
        draft_only = (plan.get("draft_provenance") or {}).get("material_preview_only") is True
        if draft_only != material_preview or (material_preview and self.m.get("studio_task")):
            raise DirectorError("MATERIAL_PREVIEW_ONLY: 原声预览不能作为已完成导演审阅的制作计划")
        if self.m.get("studio_task"):
            from studio_assets import validate_asset_plan
            return validate_asset_plan(self, plan)
        from studio_preview_evidence import check_material_if_present
        try:
            check_material_if_present(self, plan)
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise DirectorError("MATERIAL_REVIEW_MISMATCH: " + str(exc)) from exc
        errors = p0.validate_plan(plan)
        if errors:
            raise DirectorError("Plan 非法: " + "; ".join(errors))
        source_manifest_path = self.job / "source_manifest.json"
        research_run_path = self.job / "research/run.json"
        missing_evidence = [
            name for name, p in (("source_manifest.json", source_manifest_path), ("research/run.json", research_run_path))
            if not p.is_file()
        ]
        if missing_evidence:
            raise DirectorError("MISSING_REQUIRED_EVIDENCE: 缺少关键依据 " + ", ".join(missing_evidence))
        source = read(source_manifest_path)
        if plan.get("source_hash") != source["sha256"] or plan.get("research_hash") != filehash(research_run_path):
            raise DirectorError("Plan 的 source_hash / research_hash 与当前依赖不一致")
        for seg in plan.get("segments", []):
            if p0.decision_for_segment(seg) == "DELETE":
                reason = str(seg.get("reason") or seg.get("editorial_reason") or "").strip()
                if not reason:
                    raise DirectorError(f"MISSING_DELETE_REASON: DELETE 段 {seg.get('id')} 缺少删段理由")
        if Path(plan.get("source", "")).absolute() != Path(source["media_path"]).absolute():
            raise DirectorError("Plan 的实际源路径与登记不一致")
        story = plan.get("story", {})
        if (not all(story.get(k) for k in ("one_big_question", "one_big_answer"))
                or (not material_preview and not story.get("full_source_understood"))):
            raise DirectorError("Plan 缺叙事主轴或完整原片理解依据")
        if material_preview and (story.get("full_source_understood") is not False
                or plan["draft_provenance"].get("human_review_required") is not True
                or not plan.get("structural_options")
                or read(research_run_path).get("meta",{}).get("origin") != "local_user_import"):
            raise DirectorError("MATERIAL_PREVIEW_ONLY: 仅限登记的未审本地访谈草稿")
        cursor = Fraction(0)
        source_duration = p0.parse_rational(source["probe"]["duration"])
        if plan.get("structural_options") and (plan.get("workflow") or {}).get("content_profile") != "interview":
            raise DirectorError("INTERVIEW_PROFILE_REQUIRED: 双结构访谈须使用访谈审片流程")
        quote_rows = None
        research_doc = read(research_run_path)
        if plan.get("structural_options") and source.get("timebase", {}).get("kind") != "browser_capture":
            import plan_drafter
            try:
                plan_drafter.check_speech_cuts(self.job, plan)
                quote_rows = plan_drafter.quote_evidence(self.job, source, research_doc, plan)
            except plan_drafter.PlanDraftError as exc:
                raise DirectorError(str(exc)) from exc
        previous_end = None
        for segment in p0.active_keep_segments(plan):
            p0.verify_cut_protection(segment)
            start = p0.parse_rational(segment["spec"]["in_sec"])
            end = p0.parse_rational(segment["spec"]["out_sec"])
            if end > source_duration + Fraction(3, 100):
                raise DirectorError("剪口超过实际源时长")
            if abs(p0.parse_rational(segment["program_in_sec"]) - cursor) > Fraction(1, 1000):
                raise DirectorError("输出时间轴不连续")
            if not segment.get("original_quote") or not segment.get("purpose") or not segment.get("semantic_basis"):
                raise DirectorError("KEEP 必须有原话、用途及语义依据")
            research_rows=research_doc["transcript"]["segments"]
            if source.get("timebase", {}).get("kind") == "browser_capture":
                # Editing/subtitle times are local captured-media times. Do not
                # pretend that a short recording begins at URL time zero.
                capture = read(source["timebase"]["capture_manifest_path"])
                cap_start = p0.parse_rational(capture["source_start"])
                cap_end = p0.parse_rational(capture["source_end"])
                url_text = " ".join(str(row["text"]) for row in research_rows if cap_start - 1 <= p0.parse_rational(row.get("start", row.get("seconds", 0))) <= cap_end + 1)
                if " ".join(str(segment["original_quote"]).split()) not in " ".join(url_text.split()):
                    raise DirectorError("采集原话与既有同源研究不一致")
                research_rows = read(source["transcript_path"])
            evidence_text = (quote_rows[segment["id"]] if quote_rows is not None else
                             " ".join(str(row["text"]) for row in research_rows
                                      if start <= p0.parse_rational(row.get("start",row.get("seconds",0))) < end))
            if quote_rows is None and not evidence_text and previous_end == start:
                evidence_text = " ".join(str(row["text"]) for row in research_rows
                    if "end" in row and p0.parse_rational(row.get("start", row.get("seconds", 0))) < start
                    < p0.parse_rational(row["end"]))
            previous_end = end
            if " ".join(str(segment["original_quote"]).split()) not in " ".join(evidence_text.split()):
                raise DirectorError("original_quote 不在同源候选字幕区间；禁止伪造原话")
            seg_len = end - start
            cursor += seg_len
            if abs(p0.parse_rational(segment["target_sec"]) - seg_len) > Fraction(1, 1000):
                raise DirectorError("target_sec 与源剪口时长不一致")
        if not cursor:
            raise DirectorError("Plan 没有可渲染的 KEEP")
        for entity in plan.get("entities", []):
            if entity.get("type") == "NARRATION" and not entity.get("produced_path"):
                raise DirectorError("旁白服务/音源未完成，禁止伪造配音完成")
            if entity.get("type") == "SUBTITLE":
                sub_start = p0.parse_rational(entity["start"])
                sub_end = p0.parse_rational(entity["end"])
                if not (0 <= sub_start < sub_end <= cursor + Fraction(1, 1000)):
                    raise DirectorError("字幕时间越界")
                if any(c in entity.get("text", "") for c in ("{", "}", "\\")):
                    raise DirectorError("字幕只接受纯文本；ASS 控制符须在明确设计的字幕轨中处理")
        return float(cursor)

    def import_plan(self, path):
        require_write(self.job)
        p0.require_no_pending_patch_recovery(self.job)
        self.mutable()
        plan = read(path)
        if self.m.get('selection'):
            from topic_guard import require
            require(self.m['selection'], source_url=self.m['source_url'],
                    media_hashes=[plan.get('source_hash')], exclude=revision_lineage(self.job))
        self.validate(plan)
        from cinematic import require as require_creative_plan
        require_creative_plan(self,plan)
        old = self.job / p0.PLAN_NAME
        if old.exists() and read(old) == plan:
            return {"cache": "HIT"}
        if old.exists():
            write(self.job / "history" / ("plan-" + filehash(old)[:16] + ".json"), read(old))
        write(old, plan)
        write(self.job / "history" / ("plan-" + filehash(old)[:16] + ".json"), plan)
        self.record_plan(plan)
        self.m.pop("approval", None)
        self.m.pop("review", None)
        self.m["plan_revision"] = int(plan.get("patch_revision", 0))
        self.state("PLANNING", "Director 生成版本化 MASTER_EDIT_PLAN")
        self.event("plan_imported", plan_sha256=filehash(old))
        return {"plan": str(old)}

    def preparation(self):
        require_local_media_isolation()
        if self.m.get("studio_task"):
            from studio_pipeline import prepare_timeline
            return prepare_timeline(self)
        plan = read(self.job / p0.PLAN_NAME)
        self.validate(plan)
        from cinematic import require as require_creative_plan
        require_creative_plan(self,plan)
        self.record_plan(plan)
        self.asr()
        state = p0.load_state(self.job)
        if p0.STATES.index(state["status"]) < p0.STATES.index("PLANNED"):
            p0.advance_state(self.job, "PLANNED", "Director plan imported")
        audio_key = p0.audio_plan_hash(plan)
        def execute():
            result = p0.command_audio_preview(argparse.Namespace(project=str(self.job), output=None))
            return result, [Path(result["output"]), Path(result["audio_receipt"])], [{"audio_plan_hash": audio_key, "tool": "video_workflow.audio-preview"}]
        from t05_audio_contract import require_current
        self.stage("audio_preview", {"audio_plan_hash": audio_key,
                   "contract": filehash(WORKSPACE / "tools/t05_audio_contract.py")}, execute, ["source", "plan"],
                   pre_hit=lambda: require_current(self.job,plan))
        # Reuse cut audit if audio/cut dependencies are unchanged. Audit adds evidence to Plan.
        def audit():
            r = p0.command_audit_cuts(argparse.Namespace(project=str(self.job)))
            if r["cut_checks"]:
                raise DirectorError("剪口有未解决 CHECK；Director 应按具体边界修复，禁止强行渲染")
            out = self.job / "qa/cut_audit.json"
            write(out, r)
            return r, [out], [{"tool": "video_workflow.audit-cuts", "audio_listening": None}]
        self.stage("cuts", {"audio_plan_hash": audio_key, "cut_contract": 2}, audit, ["audio_preview"])
        # 重新读取经 cuts 落盘 cut_basis 后的最新计划，确保后续 QA 与哈希一致
        plan = read(self.job / p0.PLAN_NAME)
        # This is an audio/pre-render gate, distinct from complete candidate QA.
        # Delta subtitle/visual checks must not be auto-promoted or overwritten by P0 audio QA.
        qa_path = self.job / p0.QA_NAME
        cur_plan_hash = digest(plan)
        existing_qa = read(qa_path) if qa_path.is_file() else None
        cur_state = p0.load_state(self.job)
        preserve_scoped_qa = (
            isinstance(existing_qa, dict)
            and existing_qa.get("mode") in {"delta", "full"}
            and (existing_qa.get("plan_hash") == cur_plan_hash or bool(cur_state.get("dirty_scopes")))
        )
        if not preserve_scoped_qa:
            write(qa_path, {
                "schema_version": 1, "mode": "pre_render", "plan_hash": cur_plan_hash,
                "checks": {}, "metrics": {},
                "pending_human": ["full_candidate_semantics", "perceived_sync"],
            })
            p0.command_qa_audio(argparse.Namespace(project=str(self.job)))
        plan = read(self.job / p0.PLAN_NAME)
        preview = plan.get("readiness", {}).get("human_material_preview")
        preview_origin = preview.get("origin") if preview else None
        origin_ok = preview_origin == "human_user" or (self.m.get("test_only") is True and preview_origin == "test_fixture")
        if not preview or preview.get("pass") is not True or not preview.get("evidence") or not origin_ok:
            if not p0._is_non_dialogue_plan(self.job, plan):
                audio_path,_ = require_current(self.job,plan)
                self.state("PLANNING","素材观看/听音证据不足，保留人工门槛")
                self.m["next_action"] = {"kind": "HUMAN_MATERIAL_PREVIEW", "audio": str(audio_path),
                                          "reason": "现有质量门槛要求真实素材观看/听音；自动技术证据不能替代"}
                self.save()
                return False
        if not preserve_scoped_qa:
            qa = p0.read_json(qa_path)
            # The audio probe does not establish the independent human preview.
            if preview and preview.get("pass") is True and origin_ok:
                qa["checks"]["human_material_preview"] = "PASS"
                qa["material_preview_evidence"] = preview
            elif p0._is_non_dialogue_plan(self.job, plan):
                qa["checks"]["speech_semantics"] = "NOT_REQUIRED"
            p0.write_json(qa_path, qa)
            stop, blockers = p0.scoped_stop_decision(self.job, p0.load_state(self.job), qa)
            if not stop:
                raise DirectorError("Audio-first Gate 未通过: " + ", ".join(blockers))
            for target in ("AUDIO_LOCKED", "STORY_LOCKED", "VISUAL_LOCKED"):
                if p0.STATES.index(p0.load_state(self.job)["status"]) < p0.STATES.index(target):
                    p0.command_transition(argparse.Namespace(project=str(self.job), to=target, reason="Director evidence: audio QA + material preview"))
        return True

    def patch(self, payload, *, expected_plan_hash=None, expected_revision=None, idempotency_key=None):
        require_write(self.job)
        self.mutable()
        with lock(self.job):
            p0.require_no_pending_patch_recovery(self.job)
            manifest_path = self.job / "job_manifest.json"
            disk_manifest = manifest_io(manifest_path, lambda: read(manifest_path))
            disk_token = self._plan_version_token(disk_manifest)
            if (
                getattr(self, "_loaded_plan_token", None) is not None
                and disk_token != self._loaded_plan_token
                and expected_plan_hash is None
                and expected_revision is None
                and not (isinstance(payload, dict) and ("expected_plan_hash" in payload or "expected_revision" in payload or "idempotency_key" in payload))
            ):
                raise DirectorError(
                    f"PLAN_VERSION_CONFLICT: Job 计划已在外部更新 (loaded={self._loaded_plan_token}, disk={disk_token})；请重新读取最新版本后再提交修改"
                )
            self.m = disk_manifest
            self._sync_loaded_plan_token()
            self.mutable()
            if isinstance(payload, dict) and payload.get("op") == "replace_subtitle":
                plan = read(self.job / p0.PLAN_NAME)
                target = p0.locate(plan, "entities", str(payload.get("subtitle_id")))
                if target.get("text") == payload.get("text"):
                    return {"cache": "HIT", "no_change": True}
            result = p0.apply_patch_commit(
                self.job,
                payload,
                validator=self.validate,
                expected_plan_hash=expected_plan_hash,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                audit_source="director",
            )
            self.m = manifest_io(manifest_path, lambda: read(manifest_path))
            self._sync_loaded_plan_token()
            return result

    def full_render(self, plan, output):
        """Existing OVS full render fallback; unsupported effects stop explicitly."""
        require_write(self.job, output)
        if "content_sync" in plan:
            raise DirectorError("T19 content sync UNKNOWN: declared anchors require the staged assembly route")
        try:
            require_no_full_render(plan)
        except SamplingContractError as exc:
            raise DirectorError(str(exc)) from exc
        if plan != chunks.load_plan(self.job):
            raise DirectorError("Full Render Plan changed after route selection")
        if chunks.select_render_mode(self.job).get("source_sampling"):
            raise DirectorError("T04 G0 UNSUPPORTED: Full Render cannot certify source sampling")
        unsupported = [e for e in plan.get("entities", []) if e["type"] not in {"SUBTITLE", "BROLL"}]
        unsupported += [s for s in p0.active_keep_segments(plan) if s.get("source")!="edit" or set(s["spec"])-{"input_id","in_sec","out_sec"}]
        if unsupported or any(plan.get("tracks", {}).get(role) for role in ("music","narration","audio")):
            raise DirectorError("FULL_RENDER 要求现有 stage-assemble 执行音频/设计层；已记录 handoff，不能静默丢层")
        partdir = self.job / "work/full-render"
        partdir.mkdir(parents=True, exist_ok=True)
        parts = []
        for s in p0.active_keep_segments(plan):
            part = partdir / (s["id"] + ".mp4")
            self.command(chunks.ovs_command("edit", "trim", plan["source"], "--start", str(s["spec"]["in_sec"]),
                       "--end", str(s["spec"]["out_sec"]), "--out", str(part)), "full_trim")
            parts.append(str(part))
        if any("," in path for path in parts):
            raise DirectorError("OVS concat 输入路径含逗号，不支持；保留工程等待路径修复")
        base = partdir / "primary.mp4"
        self.command(chunks.ovs_command("edit", "concat", "--inputs", ",".join(parts), "--out", str(base)), "full_concat")
        if any(e["type"] == "BROLL" for e in plan.get("entities", [])):
            raise DirectorError("复杂 B-roll Full Render 交给 stage-assemble；不降级忽略")
        ass = self.export_subtitles(plan)
        if plan.get("entities") or plan.get("tracks", {}).get("captions"):
            self.command(chunks.ovs_command("edit", "burnsubs", str(base), "--srt", str(ass), "--out", str(output)), "full_burnsubs")
        else:
            shutil.copy2(base, output)
        return {"RENDER_MODE": "FULL_RENDER", "output": str(output)}

    def export_subtitles(self, plan):
        doc = chunks.subtitle_document(self.job, plan)
        out = self.job / "subtitles/program.ass"
        out.parent.mkdir(parents=True, exist_ok=True)
        chunks.localized_ass(doc, 0, chunks.timeline_duration(plan), out)
        rows = [{"id": e.get("entity_id"), "start": e["start"], "end": e["end"], "text": e["fields"][-1]} for e in doc["events"]]
        write(self.job / "subtitles/program.json", rows)
        # The independent Reviewer consumes paired dialogue, not the ASS event log.
        pairs = {}
        singles = []
        for index, event in enumerate(doc["events"], 1):
            eid = str(event.get("entity_id") or "")
            suffix = eid.rsplit("_", 1)[-1]
            if suffix not in {"ZH", "EN"} or "_" not in eid:
                singles.append({"id": eid or f"cue-{index}", "start": event["start"],
                                "end": event["end"], "text": event["fields"][-1].replace("\\N", "\n")})
                continue
            key = eid.rsplit("_", 1)[0]
            pair = pairs.setdefault(key, {"id": key, "start": event["start"],
                "end": event["end"], "en": "", "zh": ""})
            pair[suffix.lower()] = event["fields"][-1].replace("\\N", "\n")
            pair["start"] = min(pair["start"], event["start"])
            pair["end"] = max(pair["end"], event["end"])
        write(self.job / "subtitles/semantic-pairs.json",
              sorted([*pairs.values(), *singles], key=lambda cue: (cue["start"], cue["id"])))
        return out

    def render(self):
        require_write(self.job)
        require_local_media_isolation()
        self.mutable()
        plan = read(self.job / p0.PLAN_NAME)
        self.validate(plan)
        from cinematic import require as require_creative_plan
        require_creative_plan(self,plan)
        selection = chunks.select_render_mode(self.job)
        p0.command_gate(argparse.Namespace(project=str(self.job), operation="final_render"))
        self.state("RENDERING", "复用现有引擎；只渲染 DIRTY Chunk")
        target = self.job / "REVIEW_MASTER.mp4"
        engine = {"p0": filehash(WORKSPACE / "tools/video_workflow.py"), "chunks": filehash(WORKSPACE / "tools/chunk_cache.py")}
        engine["audio_contract"] = filehash(WORKSPACE / "tools/t05_audio_contract.py")
        engine["audio_observer"] = filehash(WORKSPACE / "tools/t05_audio_observation.py")
        if selection.get("source_sampling"):
            engine.update(sampling_contract=filehash(WORKSPACE / "tools/t04_contract.py"),
                          sampling_observer=filehash(WORKSPACE / "tools/t04_sampling.py"))
        interrupted = self.m.get("stages", {}).get("render", {})
        prior_review = dict(self.m.get("review", {}))
        def execute():
            if managed_marker(self.job):
                journal = revision_tx.load(self.job)
                if journal and journal.get("candidate"):
                    from t05_audio_contract import candidate_audio, verify_mux_audio
                    _, audio_receipt = candidate_audio(self.job, plan, target)
                    staged = target if target.is_file() and filehash(target) == journal["candidate"]["sha256"] else self.job / revision_tx.STAGED
                    if not staged.is_file() or filehash(staged) != journal["candidate"]["sha256"]:
                        raise DirectorError("T05 managed recovery has no matching candidate bytes")
                    verify_mux_audio(staged,audio_receipt)
                    revision_tx.install_candidate(self.job)
                    self.require_candidate_certification(target)
                    ass = self.export_subtitles(plan)
                    outputs = [target, self.job / "subtitles/program.json", self.job / "subtitles/semantic-pairs.json"]
                    if ass.is_file(): outputs.append(ass)
                    return {"RENDER_MODE":"RECOVERED_COMMITTED_REVIEW","output":str(target)}, outputs, [
                        {"kind":"candidate_transaction_recovered","transaction_id":journal["transaction_id"]}]
            # A process may have committed its exact candidate and then failed
            # while registering a non-required subtitle artifact. Reconcile the
            # bytes against the same plan/engine instead of encoding again.
            if (interrupted.get("status") == "FAILED" and prior_review.get("plan_hash") == digest(plan)
                and interrupted.get("input", {}).get("engine") == engine and target.is_file()
                and prior_review.get("sha256") == filehash(target)):
                self.require_candidate_certification(target)
                ass = self.export_subtitles(plan)
                outputs = [target, self.job / "subtitles/program.json", self.job / "subtitles/semantic-pairs.json"]
                if ass.is_file(): outputs.append(ass)
                return {"RENDER_MODE": "RECOVERED_COMMITTED_REVIEW", "output": str(target)}, outputs, [
                    {"kind": "candidate_commit_recovered", "media_sha256": prior_review["sha256"],
                     "plan_hash": digest(plan), "technical_qa": "still required"}]
            silent = self.m.get("studio_task", {}).get("brief", {}).get("audio_policy") == "intentional_silence"
            if not silent and "content_sync" in plan:
                raise DirectorError("Declared source pulse evidence cannot authorize a transformed audio master")
            if target.exists():
                historical = self.job / "history/reviews" / (filehash(target) + ".mp4")
                historical.parent.mkdir(parents=True, exist_ok=True)
                if not historical.exists():
                    shutil.copy2(target, historical)
            # Chunk mux keeps an output-bound recovery receipt. Full Render owns a different work file.
            pending_name = "REVIEW_CHUNK_PENDING.mp4" if selection["render_mode"] == "CHUNK_CACHE" else "REVIEW_PENDING.mp4"
            pending = self.job / "work" / pending_name
            pending.parent.mkdir(parents=True, exist_ok=True)
            if selection["render_mode"] == "CHUNK_CACHE":
                r = p0.command_render_auto(argparse.Namespace(project=str(self.job), output=str(pending),
                                                             target_duration=20., max_duration=30.))
                if r["RENDER_MODE"] != "CHUNK_CACHE":
                    raise DirectorError("Render route changed after Director selected Chunk Cache")
            else:
                self.event("full_render_fallback", reason=selection["reason"])
                r = self.full_render(plan, pending)
            from t05_audio_contract import (candidate_audio, normalized_audio, require_current,
                                             verify_mux_audio, mux_input_snapshot)
            normalized = self.job / "work/REVIEW_NORMALIZED.mp4"
            parent, parent_record = require_current(self.job, plan)
            if selection["render_mode"] == "CHUNK_CACHE":
                verify_mux_audio(pending, parent_record)
            report = self.job / "qa/audio_normalization.json"

            def normalize_audio():
                if silent:
                    audio = parent
                    evidence = {"audio_policy": "intentional_silence", "normalization": "NOT_REQUIRED",
                                "reason": "Preserve authored track with no gain or new audio"}
                else:
                    audio, _, evidence = normalized_audio(self.job, plan, create=True)
                write(report, evidence)
                return {"path": str(audio), "repair_used": False}, [audio, report], [evidence]

            def recheck_master():
                audio, record = candidate_audio(self.job, plan, target)
                verify_mux_audio(audio, record)

            audio_result = self.stage("audio_master", {
                "audio_plan_hash": p0.audio_plan_hash(plan), "engine": engine,
                "normalization_contract": 2 if silent else 3,
                "parent": chunks.digest_json(parent_record)}, normalize_audio, ["audio_preview"],
                pre_hit=recheck_master)
            final_audio = Path(audio_result["path"])
            if silent:
                effective_audio = parent_record
            else:
                bound_audio, effective_audio = candidate_audio(self.job, plan, target)
                if bound_audio != final_audio:
                    raise DirectorError("T05 normalized audio changed before mux")
                snapshot = mux_input_snapshot(self.job, final_audio, effective_audio)
            if silent and selection["render_mode"] == "CHUNK_CACHE":
                shutil.copyfile(pending, normalized)
            elif selection["render_mode"] == "CHUNK_CACHE":
                manifest = read(self.job / chunks.MANIFEST_REL)
                video = (chunks.resolve_path(self.job, manifest["chunks"][0]["output"])
                         if chunks.sampling_contract(manifest) else self.job / "cache/chunks/assembled-video.mp4")
                # Keep the verified mux slot in place for crash recovery. Only a copy
                # of those exact bytes participates in the Director's installation.
                master_slot = self.job / "work/REVIEW_MASTER_MUX.mp4"
                chunks.assemble_mux(self.job, master_slot, video, final_audio, manifest, master_audio=True)
                shutil.copyfile(master_slot, normalized)
                if filehash(normalized) != filehash(master_slot):
                    raise DirectorError("Master slot changed during publication")
            else:
                rate = effective_audio["aac"]["effective_pcm"]["sample_rate"]
                self.command(["ffmpeg", "-v", "error", "-nostdin", "-y", "-copyts", "-i", str(pending),
                              "-i", str(final_audio), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                              "-avoid_negative_ts", "disabled", "-movie_timescale", str(math.lcm(rate, 90000)),
                              "-movflags", "+faststart", str(normalized)], "mux_cached_audio")
            verify_mux_audio(normalized, effective_audio)
            if not silent and snapshot != mux_input_snapshot(self.job, final_audio, effective_audio):
                raise DirectorError("T05 normalized audio changed during mux")
            if managed_marker(self.job) and revision_tx.load(self.job):
                revision_tx.install_candidate(self.job)
            else:
                normalized.replace(target)
            # A newly muxed candidate must pass before review identity or a DONE
            # render stage is committed; the outer guard also covers cache hits.
            self.require_candidate_certification(target)
            ass = self.export_subtitles(plan)
            r["output"] = str(target)
            self.m["review"] = {"path": str(target), "sha256": filehash(target), "plan_hash": digest(plan),
                                "patch_revision": plan.get("patch_revision", 0), "created_at": now()}
            outputs = [target, self.job / "subtitles/program.json", self.job / "subtitles/semantic-pairs.json"]
            if ass.is_file(): outputs.append(ass)
            return r, outputs, [{"tool": "video_workflow.render", "selection": selection, "engine": engine,
                                  "subtitle_artifact": str(ass) if ass.is_file() else "NOT_REQUIRED"}]
        result = self.stage("render", {"plan_hash": digest(plan), "engine": engine, "source_sha256": plan["source_hash"],"mux_contract":3,
            "p0_contract": chunks.P0_CONTRACT_VERSION}, execute, ["audio_preview", "cuts"],
            pre_hit=lambda: self.require_candidate_certification(target))
        # Retain a final guard for the exact candidate before restoring identity;
        # pre_hit and execute certify before any HIT/DONE accounting is committed.
        self.require_candidate_certification(target)
        # cache-hit restore has the same exact review identity
        self.m["review"] = {"path": str(target), "sha256": filehash(target), "plan_hash": digest(plan),
                            "patch_revision": plan.get("patch_revision", 0), "created_at": self.m.get("review", {}).get("created_at", now())}
        state = p0.load_state(self.job)
        state.setdefault("artifacts", {})["final_candidate"] = "REVIEW_MASTER.mp4"
        p0.save_state(self.job, state)
        self.save()
        return result

    def verify_qa_frame(self, path, width, height):
        data = path.read_bytes()
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            raise DirectorError("QA_IMAGE_INVALID: expected PNG: "+str(path))
        offset = 8
        while offset+12 <= len(data):
            size, kind = struct.unpack_from(">I4s",data,offset)
            end = offset+12+size
            if end>len(data) or zlib.crc32(data[offset+4:end-4]) != struct.unpack_from(">I",data,end-4)[0]:
                break
            if offset==8 and (kind!=b"IHDR" or size!=13 or struct.unpack_from(">II",data,offset+8)!=(width,height)):
                raise DirectorError("QA_IMAGE_INVALID: unexpected PNG dimensions: "+str(path))
            if kind==b"IEND":
                if size==0 and end==len(data):
                    self.command(["ffmpeg","-v","error","-xerror","-i",str(path),
                                  "-map","0:v:0","-f","null",os.devnull],"qa_frame_decode")
                    return
                break
            offset=end
        raise DirectorError("QA_IMAGE_INVALID: incomplete PNG: "+str(path))

    def preserve_invalid_qa_frame(self, path):
        if not path.is_file():
            return
        evidence=path.parent/"rejected"/(path.name+"-"+filehash(path))
        evidence=revision_tx.require_local(self.job.resolve(),evidence.relative_to(self.job.resolve()).as_posix())
        require_write(self.job,path,evidence)
        evidence.parent.mkdir(exist_ok=True)
        if not evidence.exists():
            os.link(path,evidence)
        if filehash(evidence)!=filehash(path):
            raise DirectorError("QA_IMAGE_INVALID: conflicting diagnostic evidence")
        path.unlink()

    def extract_qa_frame(self, media, path, at, info):
        path=revision_tx.require_local(self.job.resolve(),path.relative_to(self.job).as_posix())
        staged=path.with_name("."+path.stem+".pending.png")
        staged=revision_tx.require_local(self.job.resolve(),staged.relative_to(self.job.resolve()).as_posix())
        require_write(self.job,path,staged)
        path.parent.mkdir(parents=True,exist_ok=True)
        if staged.exists():
            self.preserve_invalid_qa_frame(staged)
        if path.exists():
            try:
                self.verify_qa_frame(path,info["width"],info["height"])
            except Exception:
                self.preserve_invalid_qa_frame(path)
                raise
            return
        try:
            self.command(["ffmpeg","-v","error","-y","-ss",str(at),"-i",str(media),
                          "-vf","format=rgb24","-frames:v","1",str(staged)],"qa_frame")
            self.verify_qa_frame(staged,info["width"],info["height"])
            os.replace(staged,path)
        except Exception:
            self.preserve_invalid_qa_frame(staged)
            raise

    @staticmethod
    def qa_subtitles(job, plan):
        # ASS layers and later Plan additions retain their render order on disk.
        # Timing, gaps and the continuity scan share a stable chronological view.
        events = chunks.subtitle_document(job, plan)["events"]
        return sorted(events, key=lambda cue: cue["start"])

    @staticmethod
    def interview_qa_identity(job):
        import interview_signals
        import subtitle_guard
        from t19_content_sync import SEGMENT_SYNC_VERSION
        import editorial_auto_review
        return dict(interview_screen_version=interview_signals.implementation(),
                   editorial_engine_sha256=filehash(Path(editorial_auto_review.__file__)),
                   segment_sync_version=SEGMENT_SYNC_VERSION,
                   subtitle_audit_sha256=filehash(Path(subtitle_guard.__file__)),
                   source_manifest_sha256=filehash(job / "source_manifest.json"),
                   plan_file_sha256=filehash(job / p0.PLAN_NAME))

    @staticmethod
    def measure_interview(job, plan, report, cues, music_spans, previous_qa=None):
        """Measure an exact local edition. No state or publication writes here."""
        require_local_media_isolation()
        import interview_signals
        import subtitle_guard
        from t19_content_sync import measure_job_segment_sync
        import editorial_auto_review

        job = Path(job).resolve()
        media = revision_tx.require_local(job, "REVIEW_MASTER.mp4")
        out = revision_tx.require_local(job, "qa/automated.json")
        previous_qa = previous_qa or {}
        info, checks = report["probe"], report["checks"]
        if report["plan_hash"] != digest(plan) or report["review_sha256"] != filehash(media):
            raise DirectorError("Interview QA edition changed")
        current = subtitle_guard.audit_subtitles(job, plan)
        report["subtitle_dialogue_audit"] = current
        checks["subtitle_dialogue_errors"] = "FAIL" if current["error_count"] else "PASS"
        if current["dialogue_audit"]["mix_audit"]["status"] == "UNKNOWN":
            report["pending_human"].append("对白与伴奏相对响度缺少独立测量，需人工复听")
        sync = measure_job_segment_sync(job, plan, report["review_sha256"])
        report["segment_content_sync"] = sync
        checks["segment_content_sync"] = sync["gate"]
        report["automated_pass"] = all(v in {"PASS", "NOT_REQUIRED"} for v in checks.values())
        report["music_only_spans"] = music_spans
        keeps = list(p0.active_keep_segments(plan))
        rate = Fraction(info["fps_rational"])
        cuts = [{"frame": interview_signals._frames(s["program_in_sec"], rate),
                 "cut_why": s.get("cut_why", s.get("purpose"))} for s in keeps[1:]]
        result = interview_signals.screen(media, info, keeps, cues, report["review_sha256"],
            cut_context=cuts, music_spans=music_spans,
            broll_items=[e for e in plan.get("entities", []) if e["type"] == "BROLL"])
        report["cut_continuity"] = result
        frame_check = editorial_auto_review.measure_picture(
            job, plan, media, info, report["review_sha256"], result["total_frames"])
        report["frame_comparison"] = frame_check
        checks["source_picture"] = frame_check["status"]
        if (plan.get("draft_provenance") or {}).get("auditioned_material") is True:
            report["caption_pixels"] = interview_signals.measure_burned_captions(
                job, plan, media, info, report["review_sha256"], result["total_frames"])
            checks["caption_pixels"] = report["caption_pixels"]["status"]
        cut_audit_path = job / "qa/cut_audit.json"
        cut_audit_doc = read(cut_audit_path) if cut_audit_path.is_file() else None
        prev_auto_rev = None
        # A missing issue can count as resolved only against the preceding
        # registered report. An arbitrary file found in qa/ is not a baseline.
        if (out.is_file() and previous_qa.get("output_hashes", {}).get(str(out)) == filehash(out)):
            prev_doc = read(out)
            recorded = prev_doc.get("auto_review", {})
            if (recorded and recorded.get("engine_version") == editorial_auto_review.VERSION
                    and prev_doc.get("plan_hash") == recorded.get("plan_hash")
                    and prev_doc.get("review_sha256") == recorded.get("media_sha256")
                    and recorded.get("source_sha256") == plan.get("source_hash")
                    and (prev_doc["plan_hash"],prev_doc["review_sha256"]) != (report["plan_hash"],report["review_sha256"])):
                prev_auto_rev = recorded
        auto_rev = editorial_auto_review.build_auto_review_report(
            job,
            plan,
            media_sha256=report["review_sha256"],
            automated_qa=report,
            cut_continuity_doc=result,
            frame_comparison=frame_check,
            subtitle_audit=report.get("subtitle_dialogue_audit"),
            segment_sync=report.get("segment_content_sync"),
            cut_audit=cut_audit_doc,
            previous_report=prev_auto_rev,
        )
        report["auto_review"] = auto_rev
        checks["editorial_review"] = ("PASS" if auto_rev["status"] in {"PASS", "REVIEW_ADVISORIES"}
                                      else "FAIL" if auto_rev["status"] == "FAIL" else "UNKNOWN")
        report["automated_pass"] = all(v in {"PASS","NOT_REQUIRED"} for v in checks.values())
        return report

    def qa(self, final=False):
        require_local_media_isolation()
        self.mutable()
        media = self.job / "REVIEW_MASTER.mp4"
        plan = read(self.job / p0.PLAN_NAME)
        if not media.is_file():
            raise DirectorError("REVIEW_MASTER 不存在，禁止报告渲染成功")
        self.require_candidate_certification(media)
        self.state("QA_CHECKING", "技术 QA 与听音/审美状态分开")
        key = {"review_sha256": filehash(media), "plan_hash": digest(plan), "scope": "complete_candidate", "qa_contract": CANDIDATE_QA_CONTRACT,
            "p0_contract": chunks.P0_CONTRACT_VERSION}
        scan_edit = (plan.get("workflow") or {}).get("content_profile") == "interview"
        previous_qa = self.m.get("stages", {}).get("qa") or {}
        if scan_edit:
            import interview_signals
            import editorial_auto_review
            key.update(self.interview_qa_identity(self.job))
        def execute():
            if managed_marker(self.job) and revision_tx.load(self.job):
                checkpoint = revision_tx.publish(self.job, "qa")
                if checkpoint:
                    report = read(self.job / revision_tx.QA[0])
                    if any(report.get(field) != value for field,value in key.items()):
                        raise DirectorError("REVISION_TRANSACTION_BLOCKED: QA identity mismatch")
                    frames = [revision_tx.require_local(self.job.resolve(),
                              Path(frame["path"]).relative_to(self.job).as_posix()) for frame in report["frames"]]
                    for frame in frames:
                        self.verify_qa_frame(frame,report["probe"]["width"],report["probe"]["height"])
                    return report, [self.job / name for name in revision_tx.QA]+frames, [
                        {"kind":"qa_transaction_recovered","transaction_id":checkpoint["id"]}]
            info = chunks.probe(media)
            expected = self.validate(plan)
            checks = {}
            checks["decode"] = "PASS" if self.command(["ffmpeg", "-v", "error", "-xerror", "-i", str(media), "-f", "null", "NUL" if os.name == "nt" else "/dev/null"], "full_decode") is not None else "FAIL"
            checks["resolution"] = "PASS" if min(info["width"], info["height"]) >= 720 else "FAIL"
            checks["duration"] = "PASS" if abs(info["duration"]-expected) <= max(.15, 2/info["fps"]) else "FAIL"
            checks["av_technical_sync"] = "PASS" if info["has_audio"] and abs(info["audio_duration"]-info["video_duration"]) <= .15 else "FAIL"
            source_info = read(self.job / "source_manifest.json")["probe"]
            checks["aspect_fps"] = "PASS" if abs(info["width"]/info["height"]-source_info["width"]/source_info["height"]) < .01 and abs(info["fps"]-source_info["fps"]) < .01 else "FAIL"
            analysis = self.command(["ffmpeg", "-hide_banner", "-i", str(media), "-vf", "blackdetect=d=0.033:pix_th=0.02,freezedetect=n=-55dB:d=1", "-af", "silencedetect=n=-50dB:d=1", "-f", "null", "NUL" if os.name == "nt" else "/dev/null"], "signal_scan")
            log = Path(self.m["audit"][-1]["log"]).read_text("utf-8")
            black = [{"start": float(a), "end": float(b)} for a,b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", log)]
            freeze = [float(x) for x in re.findall(r"freeze_start: ([\d.]+)", log)]
            checks["black_frames"] = "FAIL" if black else "PASS"
            # A stable interview or authored still is not a defective freeze by inference.
            cues = self.qa_subtitles(self.job, plan)
            checks["subtitle_timing"] = "PASS" if all(0 <= x["start"] < x["end"] <= expected+.01 for x in cues) else "FAIL"
            non_dialogue = p0._is_non_dialogue_plan(self.job, plan)
            cache_segments = [] if non_dialogue else read(self.job / "cache/asr" / plan["source_hash"] / "segments.json")
            gaps = []
            music_spans = []
            for s in p0.active_keep_segments(plan):
                a = float(p0.parse_rational(s["spec"]["in_sec"]))
                b = float(p0.parse_rational(s["spec"]["out_sec"]))
                prog_in = float(p0.parse_rational(s["program_in_sec"]))
                for speech in cache_segments:
                    left,right = max(a,float(speech["start"])),min(b,float(speech["end"]))
                    if right <= left or not speech.get("text", "").strip():
                        continue
                    left,right = left-a+prog_in,right-a+prog_in
                    if scan_edit:
                        music = interview_signals.music_only_span(speech, left, right)
                        if music is not None:
                            music_spans.append(music)
                            continue
                    covered = left
                    for cue in sorted(cues,key=lambda c:c["start"]):
                        if cue["end"] <= covered:continue
                        if cue["start"] > covered+.12:break
                        covered = max(covered,cue["end"])
                        if covered >= right-.12:break
                    if covered < right-.12:
                        gaps.append({"start": left, "end": right, "covered_until": covered})
            checks["subtitle_coverage"] = "FAIL" if gaps else "PASS"
            silent_brief = self.m.get("studio_task", {}).get("brief", {}).get("audio_policy") == "intentional_silence"
            if silent_brief:
                self.command(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(media), "-vn",
                              "-af", "volumedetect", "-f", "null", "NUL" if os.name == "nt" else "/dev/null"],
                             "measure_authored_silence", timeout=60)
                silence_log = Path(self.m["audit"][-1]["log"]).read_text("utf-8")
                sample_values = re.findall(r"n_samples:\s*(\d+)", silence_log)
                peak_values = re.findall(r"max_volume:\s*(-?inf|[-\d.]+)\s*dB", silence_log)
                loud = {"applicability": "NOT_REQUIRED", "method": "FFmpeg volumedetect sample peak",
                        "n_samples": int(sample_values[-1]) if sample_values else 0,
                        "max_volume_dbfs": peak_values[-1] if peak_values else None,
                        "integrated_lufs": None, "reason": "explicit authored silence; no LUFS claimed"}
            else:
                loudraw = self.command(chunks.ovs_command("edit", "loudness", str(media)), "measure_loudness")
                try:
                    loud = json.loads(loudraw)
                except json.JSONDecodeError:
                    loud = {"raw": loudraw, "status": "UNVERIFIED"}
            # OVS fields are read from measured output; never invent zero errors.
            measurement = loud.get("measurement", loud.get("result", loud))
            i_val = measurement.get("input_i", measurement.get("integrated_lufs", measurement.get("integratedLufs")))
            peak = measurement.get("input_tp", measurement.get("true_peak_dbfs", measurement.get("truePeakDbfs")))
            checks["loudness"] = "PASS" if i_val is not None and peak is not None and -16 <= float(i_val) <= -12 and float(peak) <= -1 else "PENDING"
            if i_val is not None and peak is not None and (float(peak) > -1 or not -16 <= float(i_val) <= -12):
                checks["loudness"] = "FAIL"
            if silent_brief:
                checks["loudness"] = "NOT_REQUIRED"
                sample_peak = loud.get("max_volume_dbfs")
                checks["authored_silence"] = "PASS" if loud["n_samples"] > 0 and sample_peak is not None and float(sample_peak) <= -90 else "FAIL"
            contact = []
            times = {0.,max(0,min(expected,info["video_duration"])-1/info["fps"])}
            for cue in cues:times.add(round((cue["start"]+cue["end"])/2,3))
            for s in p0.active_keep_segments(plan):times.add(float(p0.parse_rational(s["program_in_sec"])))
            # Entire cue coverage with frames; semantic decisions remain Director/human tasks.
            for index, t in enumerate(sorted(times)):
                cache_manifest=self.job/chunks.MANIFEST_REL
                chunk_identity=None
                if cache_manifest.exists():
                    matched=next((c for c in read(cache_manifest)["chunks"] if float(p0.parse_rational(c["timeline_start"])) <= t < float(p0.parse_rational(c["timeline_end"]))),None)
                    chunk_identity=matched.get("output_hash") if matched else None
                frame_key=digest({"picture":chunk_identity or key["review_sha256"],"time":t})[:16]
                path = self.job / "qa/frames" / (f"{frame_key}-{t:.3f}.png")
                self.extract_qa_frame(media,path,t,info)
                contact.append({"at":t,"path":str(path),"sha256":filehash(path)})
            checks["first_last_frames"]="PASS"
            report = {"schema_version": 1, "at":now(), **key, "probe":info,"checks":checks,
                      "black_ranges":black,"freeze_candidates":freeze,"subtitle_gaps":gaps,"loudness":loud,"frames":contact,
                      "pending_human":["完整连续观看", "感知音画同步", "剪口听音与节奏", "闪帧/跳切与视觉语义", "字幕大小位置断句/双语语义", "事实与许可"],
                      "automated_pass":all(s in {"PASS", "NOT_REQUIRED"} for s in checks.values()), "human_review":"PENDING"}
            if scan_edit:
                self.measure_interview(self.job, plan, report, cues, music_spans, previous_qa)
            out = self.job / "qa/automated.json"
            md = self.job / "qa_report.md"
            markdown = ("# REVIEW_MASTER QA\n\n" + "\n".join(f"- {k}: {v}" for k,v in checks.items()) +
                          "\n\n技术同步只检查时间戳/时长，不证明真人嘴形同步。\n\n待人工: " + "、".join(report["pending_human"]) +
                          "\n\n时间戳素材审核:\n" + "\n".join(f"- {float(p0.parse_rational(s['program_in_sec'])):.3f}s: {s['id']}；源 {float(p0.parse_rational(s['spec']['in_sec'])):.3f}–{float(p0.parse_rational(s['spec']['out_sec'])):.3f}s；{s['purpose']}" for s in p0.active_keep_segments(plan)))
            if scan_edit:
                result = report["cut_continuity"]
                frame_check = report["frame_comparison"]
                auto_rev = report["auto_review"]
                markdown += f"\n原片画面对照已覆盖 {frame_check.get('compared_primary_frames',0)}/{result['total_frames']} 帧。自动初检为 {auto_rev['status']}。\n"
                if "caption_pixels" in report:
                    cap = report["caption_pixels"]
                    markdown += f"已抽查 {len(cap['samples'])} 条字幕。{cap['scope']}\n"
                    for row in cap["samples"]:
                        if row["status"] != "PASS":
                            markdown += f"- {row['cue']} 第 {row['frame']} 帧字形或描边不符，请核对烧录结果。\n"
                if auto_rev["status"] == "REVIEW_ADVISORIES":
                    report["pending_human"].append("复听审片建议列出的时间段，并检查字幕可读性")
                markdown += "\n\n## 剪口与字幕连续性\n\n"
                markdown += f"已检查 {result['total_frames']} 帧，发现 {len(result['findings'])} 处需复看片段；自动审片聚合 {auto_rev['counts']['grouped_total']} 组（原始 {auto_rev['counts']['raw_total']} 条，FAIL={auto_rev['counts']['fail']}）。技术筛查不代替完整看听。\n"
                if auto_rev.get("resolution_diff"):
                    rd = auto_rev["resolution_diff"]
                    markdown += f"\n返工对照中已解决 {rd['resolved_count']} 项，仍待处理 {rd['remaining_count']} 项，未复核 {rd['unverified_count']} 项，新增 {rd['new_count']} 项。\n"
                for point in result["joins"]:
                    markdown += (f"\n- 第 {point['f']} 帧，前后镜头各有约 "
                                 f"{point['before_frames']} 帧和 {point['after_frames']} 帧。")
                for finding in result["findings"]:
                    markdown += (f"\n- {finding['code']} 从第 {finding['start_frame']} 帧"
                                 f"到第 {finding['end_frame'] - 1} 帧。")
            if managed_marker(self.job) and revision_tx.load(self.job):
                frames = [Path(frame["path"]).relative_to(self.job).as_posix() for frame in contact]
                revision_tx.publish(self.job, "qa",
                    {revision_tx.QA[0]:revision_tx.json_text(report), revision_tx.QA[1]:markdown},
                    dependencies=(revision_tx.MEDIA, revision_tx.PLAN, revision_tx.P0, *frames))
            else:
                write(out, report)
                md.write_text(markdown, "utf-8")
            return report, [out, md, *[Path(f["path"]) for f in contact]], [{"tools":["ffmpeg","ffprobe","ovs edit loudness"],"not_listened":True}]
        def verify_cached_frames():
            report=read(self.job/"qa/automated.json")
            if not report.get("frames"):
                raise DirectorError("QA_IMAGE_INVALID: missing cached frame evidence")
            for row in report["frames"]:
                path=revision_tx.require_local(self.job.resolve(),Path(row["path"]).relative_to(self.job).as_posix())
                self.verify_qa_frame(path,report["probe"]["width"],report["probe"]["height"])
        result = self.stage("qa", key, execute, ["render"], pre_hit=verify_cached_frames)
        if scan_edit and result.get("automated_pass"):
            editorial_auto_review.verify_job_editorial_pass(self.job, result)
        if not result["automated_pass"]:
            self.m["next_action"] = {"kind":"DIRECTOR_LOCAL_REPAIR","failures":[k for k,v in result["checks"].items() if v not in {"PASS", "NOT_REQUIRED"}],"evidence":str(self.job/"qa/automated.json")}
            self.state("FAILED", "自动 QA 有真实失败/待验证项；按具体范围修复")
            self.delivery()
            return result
        self.state("WAITING_HUMAN_REVIEW", "可播放候选已完成技术 QA，等待用户对具体版本连续观看审批")
        self.m["next_action"] = {"kind":"HUMAN_REVIEW",**self.m["review"],"qa_report":str(self.job/"qa_report.md")}
        if not final and not self.m.get("test_only"):
            self.m["independent_review"] = {"status":"INDEPENDENT_REVIEW_PENDING", "independent_review_completed":False, "media_sha256":self.m["review"]["sha256"]}
            self.m["next_action"]["independent_review_status"] = "INDEPENDENT_REVIEW_PENDING"
        # Reviewer is an independent read-only agent. Managed revisions are reviewed by their owning coordinator.
        if not final and not self.m.get("test_only") and not self.m.get("reviewer_managed_revision"):
            import importlib.util
            reviewer_path = WORKSPACE / "modules/video-reviewer-agent/reviewer.py"
            if reviewer_path.is_file():
                self.save()
                reviewer_dir = str(reviewer_path.parent)
                if reviewer_dir not in sys.path:
                    sys.path.insert(0, reviewer_dir)
                spec = importlib.util.spec_from_file_location("independent_video_reviewer", reviewer_path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                pilot = "review-only-pilot" in str(self.job).lower()
                workflow = module.handoff(self.job, allow_revisions=not pilot, pilot=pilot)
                self.m["independent_review"] = {"status":"INDEPENDENT_REVIEW_PENDING", "independent_review_completed":False, "media_sha256":self.m["review"]["sha256"], "workflow":str(workflow)}
                self.m["next_action"] = {"kind":"VIDEO_REVIEWER_DISPATCH", "workflow":str(workflow), "command":[sys.executable, str(WORKSPACE / "tools/workflow_orchestrator.py"), "advance", "--workflow", str(workflow)]}
            else:
                self.m["independent_review"] = {"status":"INDEPENDENT_REVIEWER_UNAVAILABLE", "independent_review_completed":False, "error":"Reviewer module missing"}
                self.m["next_action"]["independent_review_status"] = "INDEPENDENT_REVIEWER_UNAVAILABLE"
        self.save()
        self.delivery()
        return result

    @contextlib.contextmanager
    def human_candidate_scope(self, operation, approval, *, frozen=False):
        from studio_pipeline import verify_final_authority
        marker=managed_marker(self.job)
        if not marker:
            verify_final_authority(self,approval,**({"frozen":True} if frozen else {}))
            yield
            return
        from media import lock
        from workflow_orchestrator import registered_managed_workflow
        workflow=Path(marker.get('authority',{}).get('workflow','')).resolve()
        with lock(workflow,create=False):
            if registered_managed_workflow(self.job,self.job/'REVIEW_MASTER.mp4',workflow)!=workflow:
                raise DirectorError("Current candidate is not owned by the approving workflow")
            if self.m.get("independent_review",{}).get("workflow")!=str(workflow):
                raise DirectorError("Independent evidence is bound to a different workflow")
            verify_final_authority(self,approval,**({"frozen":True} if frozen else {}))
            with metadata_write_scope(self.job,operation):
                yield

    def is_local_test(self):
        return is_local_test_manifest(self.m)

    def _bound_review_path(self, record, plan_hash):
        """Return only this job's exact review file for the current plan."""
        if (not isinstance(record, dict) or not plan_hash or record.get('plan_hash') != plan_hash
                or not isinstance(record.get('sha256'), str)
                or not re.fullmatch('[a-f0-9]{64}', record['sha256'])
                or not isinstance(record.get('path'), str) or not record['path']):
            return None
        try:
            path = (self.job / record['path']).resolve()
            if path != self.job.resolve() / 'REVIEW_MASTER.mp4' or not path.is_file():
                return None
        except (ValueError, RuntimeError, OSError):
            return None
        return path

    def approve(self, approval):
        if self.is_local_test():
            raise DirectorError("ISOLATED_TEST_NO_FINAL")
        self.mutable()
        if self.m["state"] != "WAITING_HUMAN_REVIEW":
            raise DirectorError("只有 WAITING_HUMAN_REVIEW 的具体候选可批准")
        r = self.m["review"]
        plan = read(self.job / p0.PLAN_NAME)
        for k in ("review_sha256", "plan_hash"):
            expected = r["sha256"] if k == "review_sha256" else digest(plan)
            if approval.get(k) != expected:
                raise DirectorError("批准针对旧版本或缺少精确 hash: " + k)
        if approval.get("origin") != "human_user" or approval.get("decision") != "approve" or approval.get("watched_full") is not True or not approval.get("statement"):
            raise DirectorError("必须是真实用户对完整具体版本的明确批准，模型不能自批")
        if not self._bound_review_path(r, digest(plan)) or filehash(self.job/"REVIEW_MASTER.mp4") != r["sha256"]:
            raise DirectorError("审核媒体已变化")
        with self.human_candidate_scope(Operation.CANDIDATE_APPROVE,approval):
            self.m["approval"] = {**approval,"at":now()}
            self.event("human_approval", approval=self.m["approval"])

    def finalize(self):
        with lock(self.job):
            p0.require_no_pending_patch_recovery(self.job)
            self.m = read(self.job/"job_manifest.json")
            if self.is_local_test():
                raise DirectorError("ISOLATED_TEST_NO_FINAL")
            if self.m["state"] == "FINALIZED":
                if (self.m.get("freeze") or {}).get("transaction_id") or (self.job/FREEZE_INTENT).exists():
                    self._verify_committed_receipt()
                    if not isinstance(self.m.get("freeze_delivery"), dict):
                        raise DirectorError("FINAL_DELIVERY_BLOCKED: missing report journal")
                    pending=self._freeze_delivery_pending()
                    if not self._freeze_delivery_committed() or pending is not None and pending.exists():
                        with self.human_candidate_scope(Operation.CANDIDATE_FREEZE, self.m["approval"], frozen=True):
                            self.delivery()
                else:
                    # No transaction exists for legacy jobs. Verify both masters
                    # and their plan bindings instead of replaying a status label.
                    self._require_frozen_replay()
                return self.m["freeze"]
            if self.m.get("operator_hold", {}).get("active"):
                self.mutable()
            approved = self.m.get("approval")
            if (not approved or approved.get("origin") != "human_user"
                    or approved.get("decision") != "approve" or approved.get("watched_full") is not True
                    or not approved.get("statement")):
                raise DirectorError("HUMAN REVIEW 未批准；禁止生成 FINAL_MASTER")
            if p0.load_state(self.job).get("final_master_frozen"):
                intent, receipt = self._frozen_receipt(approved)
                with self.human_candidate_scope(Operation.CANDIDATE_FREEZE, approved, frozen=True):
                    return self._commit_freeze_receipt(approved, intent, receipt)
            self.mutable()
            with self.human_candidate_scope(Operation.CANDIDATE_FREEZE,approved):
                return self._freeze_approved(approved)

    def _freeze_inputs(self, approved):
        job = self.job.resolve()
        review = revision_tx.require_local(job, revision_tx.MEDIA)
        plan = revision_tx.require_local(job, p0.PLAN_NAME)
        qa = revision_tx.require_local(job, revision_tx.QA[0])
        marker = managed_marker(job) or {}
        authority = marker.get("authority", {})
        binding = {
            "job":str(job), "job_id":self.m["job_id"],
            "revision_id":self.m.get("managed_revision_id"),
            "round_id":authority.get("revision",0), "workflow":self.m.get("independent_review",{}).get("workflow"),
            "revision_authorization_id":authority.get("authorization_id"),
            "candidate_sha256":filehash(review), "plan_hash":digest(read(plan)),
            "plan_file_sha256":filehash(plan), "qa_sha256":filehash(qa), "approval_sha256":digest(approved),
            "p0_candidate_sha256":filehash(revision_tx.require_local(job,revision_tx.P0)),
            "chunk_manifest_present":revision_tx.require_local(job,chunks.MANIFEST_REL.as_posix()).is_file(),
        }
        if (binding["candidate_sha256"] != approved["review_sha256"]
                or binding["plan_hash"] != approved["plan_hash"]
                or self.m["review"]["sha256"] != binding["candidate_sha256"]
                or self.m["review"]["plan_hash"] != binding["plan_hash"]
                or authority and (authority.get("managed_revision_id") != binding["revision_id"]
                                  or authority.get("target_job_id") != binding["job_id"])):
            raise DirectorError("FINAL_FREEZE_BLOCKED: approval or candidate identity changed")
        return binding

    def _frozen_receipt(self, approved):
        job = self.job.resolve()
        path = revision_tx.require_local(job, FREEZE_INTENT)
        if not path.is_file():
            raise DirectorError("FINAL_FREEZE_BLOCKED: frozen P0 state has no prepared intent")
        intent = read(path)
        txn_id = intent["transaction_id"]
        state = p0.load_state(job)
        if (intent["inputs"] != self._freeze_inputs(approved)
                or txn_id != digest({k:v for k,v in intent.items() if k != "transaction_id"})
                or state.get("status") != "FINAL_MASTER" or state.get("final_master_frozen") is not True
                or state.get("final_freeze_transaction_id") != txn_id
                or state.get("final_master_hash") != approved["review_sha256"]
                or state.get("final_plan_hash") != approved["plan_hash"]
                or state.get("artifacts", {}).get("final_master") != "FINAL_MASTER.mp4"
                or sum(row.get("to") == "FINAL_MASTER" and row.get("transaction_id") == txn_id
                       for row in state.get("history", [])) != 1):
            raise DirectorError("FINAL_FREEZE_BLOCKED: P0 event conflicts with prepared freeze")
        final = revision_tx.require_local(job, "FINAL_MASTER.mp4")
        if filehash(final) != approved["review_sha256"]:
            raise DirectorError("FINAL_FREEZE_BLOCKED: frozen candidate SHA256 changed")
        qa = read(revision_tx.require_local(job,p0.QA_NAME))
        if qa.get("human_qa") != "PASS" or qa.get("human_evidence") != approved:
            raise DirectorError("FINAL_FREEZE_BLOCKED: original frozen QA approval changed")
        manifest = revision_tx.require_local(job, chunks.MANIFEST_REL.as_posix())
        manifest_hash = None
        if manifest.exists():
            value = read(manifest)
            frozen = value.get("final_revision",{})
            if (value.get("frozen") is not True or frozen.get("transaction_id") != txn_id
                    or frozen.get("final_master_hash") != approved["review_sha256"]
                    or frozen.get("plan_hash") != approved["plan_hash"]
                    or frozen.get("patch_revision") != state["final_patch_revision"]
                    or Path(frozen.get("final_master","")).resolve() != final):
                raise DirectorError("FINAL_FREEZE_BLOCKED: frozen Chunk manifest conflict")
            manifest_hash = filehash(manifest)
        if manifest_hash != state.get("final_chunk_manifest_sha256"):
            raise DirectorError("FINAL_FREEZE_BLOCKED: frozen Chunk manifest bytes changed")
        receipt = {"path":str(final),"sha256":approved["review_sha256"],"review_sha256":approved["review_sha256"],
                   "byte_identical":True,"plan_hash":approved["plan_hash"],
                   "patch_revision":state["final_patch_revision"],"method":intent["method"],
                   "at":intent["at"],"global_delta":"NO GLOBAL DELTA",
                   "chunk_manifest_sha256":manifest_hash,"transaction_id":txn_id}
        return intent, receipt

    @staticmethod
    def _receipt_sha256(receipt):
        return revision_tx.digest_bytes(revision_tx.json_text(receipt).replace("\n",os.linesep).encode("utf-8"))

    def _verify_committed_receipt(self):
        _, receipt = self._frozen_receipt(self.m["approval"])
        path = revision_tx.require_local(self.job.resolve(), FREEZE_RECEIPT)
        if (self.m["freeze"] != receipt or not path.is_file()
                or filehash(path) != self._receipt_sha256(receipt)):
            raise DirectorError("FINAL_FREEZE_BLOCKED: committed receipt missing or changed")

    def _require_frozen_replay(self):
        """A historical state label cannot stand in for the current files."""
        try:
            self._verify_frozen_delivery(p0.load_state(self.job), self.m.get("review"),
                                         digest(read(self.job / p0.PLAN_NAME)))
        except DirectorError:
            raise
        except (OSError, KeyError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
            raise DirectorError("FINAL_FREEZE_BLOCKED: incomplete replay evidence") from exc

    def _verify_frozen_delivery(self, state, review, plan_hash):
        """Inspect the existing freeze only. Recovery and writes belong exclusively to finalize()."""
        if (self.m["state"] != "FINALIZED" or self.is_local_test() or self.m.get("test_only")
                or not isinstance(state, dict) or not isinstance(review, dict)
                or not self._bound_review_path(review, plan_hash)):
            raise DirectorError("FINAL_FREEZE_BLOCKED: missing frozen candidate or invalid scope")
        job = self.job.resolve()
        freeze = self.m.get("freeze")
        final = revision_tx.require_local(job, "FINAL_MASTER.mp4")
        if (not isinstance(freeze, dict) or not isinstance(freeze.get("path"), str)
                or (job / freeze["path"]).resolve() != final or not final.is_file()
                or freeze.get("sha256") != review["sha256"]
                or freeze.get("plan_hash") != plan_hash or state.get("final_master_frozen") is not True
                or state.get("status") != "FINAL_MASTER" or state.get("dirty_scopes") != []
                or state.get("final_master_hash") != review["sha256"] or state.get("final_plan_hash") != plan_hash
                or (job / state["artifacts"]["final_master"]).resolve() != final):
            raise DirectorError("FINAL_FREEZE_BLOCKED: FINAL_MASTER, Plan or frozen state does not match")
        if ("transaction_id" in freeze or "final_freeze_transaction_id" in state
                or "freeze_delivery" in self.m or (job / FREEZE_INTENT).exists()):
            self._verify_committed_receipt()
            if not isinstance(self.m.get("freeze_delivery"), dict):
                raise DirectorError("FINAL_DELIVERY_BLOCKED: missing report journal")
            pending = self._freeze_delivery_pending()
            if not self._freeze_delivery_committed() or (pending is not None and pending.exists()):
                raise DirectorError("FINAL_DELIVERY_BLOCKED: report commit pending")
        else:
            # Pre-transaction Jobs had no intent or journal. Require the original
            # byte-identical master plus both independent bindings in P0 and Director.
            if (filehash(job / revision_tx.MEDIA) != review["sha256"] or filehash(final) != review["sha256"]
                    or freeze.get("review_sha256", review["sha256"]) != review["sha256"]
                    or freeze.get("byte_identical", True) is not True):
                raise DirectorError("FINAL_FREEZE_BLOCKED: legacy master changed")
            legacy_path = revision_tx.require_local(job, FREEZE_RECEIPT)
            if legacy_path.exists() and read(legacy_path) != freeze:
                raise DirectorError("FINAL_FREEZE_BLOCKED: legacy receipt changed")

    def _commit_freeze_receipt(self, approved, intent, receipt):
        if self._frozen_receipt(approved) != (intent,receipt):
            raise DirectorError("FINAL_FREEZE_BLOCKED: frozen proof changed before receipt commit")
        final = Path(receipt["path"])
        path = revision_tx.require_local(self.job.resolve(), FREEZE_RECEIPT)
        if not path.exists():
            write(path,receipt)
        if filehash(path) != self._receipt_sha256(receipt):
            raise DirectorError("FINAL_FREEZE_BLOCKED: existing freeze receipt conflicts")
        self.m["freeze"] = receipt
        self.m["stages"]["finalization"]={"input":{"approval":approved,"plan_hash":receipt["plan_hash"]},
               "outputs":[str(final),str(path)],"status":"DONE","error":None,"evidence":[approved,receipt],
               "dependencies":["qa","render"],"cache_key":digest(approved),"checkpoint":"byte_identical_frozen",
               "output_hashes":{str(final):receipt["sha256"]},"completed_at":intent["at"],"attempts":0}
        output = revision_tx.require_local(self.job.resolve(), "delivery_report.md")
        # Persist the exact before and expected bytes with the frozen state.
        # A resumed run can complete this report without another P0 transition.
        previous_state = self.m["state"]
        self.m["state"] = "FINALIZED"
        index = revision_tx.require_local(self.job.resolve(), "delivery_manifest.json")
        self.m["freeze_delivery"] = {
            "transaction_id": receipt["transaction_id"],
            "staging_name": f".delivery-{receipt['transaction_id']}.pending",
            "freeze_receipt_sha256": self._receipt_sha256(receipt),
            "previous_sha256": filehash(output) if output.is_file() else None,
            "report_format": 3,
            "report_sha256": revision_tx.digest_bytes(self._delivery_bytes(freeze_format=3)),
            "previous_index_sha256": filehash(index) if index.is_file() else None,
            "index_sha256": self._receipt_sha256(self._frozen_index()),
        }
        self.event("state", previous=previous_state, current="FINALIZED",
                   reason="人工批准、最终 QA、byte-identical SHA256 Freeze 完成")
        self.delivery()
        return receipt

    def _prepare_freeze_qa(self, approved, qa):
        """Check the scope record and its merged form before creating a master."""
        try:
            state = p0.load_state(self.job)
            q = p0.read_json(revision_tx.require_local(self.job.resolve(), p0.QA_NAME))
            valid, reasons = p0.scoped_stop_decision(self.job, state, q)
            if (not valid or state.get("dirty_scopes") != [] or q.get("plan_hash") != approved["plan_hash"]
                    or q.get("mode") not in p0.VALID_QA_MODES or not q.get("checks")):
                raise ValueError("missing or stale scoped QA " + str(reasons))
            from workflow_orchestrator import _check_fields
            checks, _ = _check_fields(qa["checks"])
            q["checks"] = {**q["checks"], **checks}
            q["human_qa"] = "PASS"
            q["human_evidence"] = approved
            q["metrics"]["visual_qa"] = "PASS"
            valid, reasons = p0.scoped_stop_decision(self.job, state, q)
            if not valid:
                raise ValueError(str(reasons))
            return q
        except (KeyError, OSError, TypeError, AttributeError, ValueError, RuntimeError) as exc:
            raise DirectorError("FINAL_FREEZE_BLOCKED: QA " + str(exc)) from exc

    def _freeze_approved(self, approved):
        if managed_marker(self.job):
            require_local_media_isolation()
            from workflow_orchestrator import CANDIDATE_QA_CONTRACT, require_candidate_qa_checks, verify_qa_frame_bindings
            qa = read(self.job / "qa/automated.json")
            if (qa.get("review_sha256") != approved["review_sha256"] or qa.get("plan_hash") != approved["plan_hash"]
                    or qa.get("scope") != "complete_candidate" or qa.get("qa_contract") != CANDIDATE_QA_CONTRACT
                    or qa.get("p0_contract") != chunks.P0_CONTRACT_VERSION):
                raise DirectorError("Current approved candidate has no complete QA")
            require_candidate_qa_checks(qa.get("checks"),silent=self.m.get("studio_task",{}).get("brief",{}).get("audio_policy")=="intentional_silence")
            verify_qa_frame_bindings(self.job,qa)
            if (read(self.job / p0.PLAN_NAME).get("workflow") or {}).get("content_profile") == "interview":
                from editorial_auto_review import verify_job_editorial_pass
                verify_job_editorial_pass(self.job, qa)
        else:
            qa = self.qa(final=True)
        if not qa["automated_pass"]:
            raise DirectorError("最终 QA 未通过")
        review = self.job / "REVIEW_MASTER.mp4"
        plan = read(self.job / p0.PLAN_NAME)
        if filehash(review) != approved["review_sha256"] or digest(plan) != approved["plan_hash"]:
            raise DirectorError("批准后依赖已变化；需要重新审核")
        q = self._prepare_freeze_qa(approved, qa)
        final = revision_tx.require_local(self.job.resolve(), "FINAL_MASTER.mp4")
        intent_path = revision_tx.require_local(self.job.resolve(), FREEZE_INTENT)
        require_write(self.job, final, intent_path, finalization=True)
        inputs = self._freeze_inputs(approved)
        if intent_path.is_file():
            intent = read(intent_path)
            if (intent["inputs"] != inputs or intent["transaction_id"] !=
                    digest({k:v for k,v in intent.items() if k != "transaction_id"})):
                raise DirectorError("FINAL_FREEZE_BLOCKED: prepared freeze identity conflict")
        else:
            if final.exists() and filehash(final)!=inputs["candidate_sha256"]:
                raise DirectorError("既存 FINAL_MASTER 与批准不一致；拒绝覆盖")
            intent = {"inputs":inputs,"at":now(),
                      "method":"resume_existing_identical" if final.exists() else "byte_identical_copy"}
            intent["transaction_id"] = digest(intent)
            write(intent_path,intent)
        if final.exists():
            if filehash(final) != approved["review_sha256"]:
                raise DirectorError("既存 FINAL_MASTER 与批准不一致；拒绝覆盖")
        else:
            # Copy isolates the frozen inode from a later external write to Review.
            from tempfile import NamedTemporaryFile
            with NamedTemporaryFile(dir=self.job,prefix=".final-pending-",delete=False) as dst:
                staged=Path(dst.name)
                try:
                    with review.open("rb") as src:
                        shutil.copyfileobj(src,dst,4*1024*1024)
                    dst.flush()
                    os.fsync(dst.fileno())
                    dst.close()
                    if filehash(staged)!=approved["review_sha256"]:
                        raise DirectorError("Final Freeze staged SHA256 mismatch")
                    os.link(staged,final)
                finally:
                    dst.close()
                    staged.unlink(missing_ok=True)
        if filehash(final) != approved["review_sha256"]:
            raise DirectorError("Final Freeze SHA256 不一致")
        write(self.job/p0.QA_NAME,q)
        state = p0.load_state(self.job)
        state.setdefault("artifacts",{})["final_candidate"] = "REVIEW_MASTER.mp4"
        state["artifacts"]["final_master"] = "FINAL_MASTER.mp4"
        state["dirty_scopes"] = []
        p0.save_state(self.job,state)
        for to in ("FINAL_CANDIDATE","QA_PASS","FINAL_MASTER"):
            if p0.STATES.index(p0.load_state(self.job)["status"]) < p0.STATES.index(to):
                p0.command_transition(argparse.Namespace(project=str(self.job),to=to,
                    reason="exact Review approved by human; full candidate QA reused",
                    freeze_transaction_id=intent["transaction_id"]))
        intent, receipt = self._frozen_receipt(approved)
        return self._commit_freeze_receipt(approved,intent,receipt)

    def _certify_delivery_candidate(self, candidate):
        # The local review packet seals the actual chunk manifest bytes.
        # Reporting must not refresh updated_at or rewrite certifications.
        return self.require_candidate_certification(candidate, read_only=True)

    def _delivery_bytes(self, *, freeze_format=None):
        # Only the commit/recovery path may reconstruct a historical journal.
        # A fresh read never reissues the old approval sentence.
        if self.m["state"] == "FINALIZED" and freeze_format is None:
            try:
                self._verify_frozen_delivery(p0.load_state(self.job), self.m.get("review"),
                                             digest(read(self.job / p0.PLAN_NAME)))
            except (KeyError, ValueError, AttributeError, TypeError, OSError, RuntimeError) as exc:
                return f"# AI Video Director\n\n交付状态: NOT_READY (FINAL_FREEZE_BLOCKED: {exc})\n".encode("utf-8")
        lines = [
            "# AI Video Director",
            "",
            f"Job: {self.m['job_id']}",
            "",
            f"状态: {self.m['state']}",
            "",
            f"来源: {self.m['source_url']}",
        ]
        plan_path = self.job / p0.PLAN_NAME
        plan_doc = None
        plan_hash = None
        if plan_path.is_file():
            try:
                plan_doc = read(plan_path)
                plan_hash = digest(plan_doc)
            except Exception:
                plan_doc = None
        state_doc = None
        try:
            state_doc = p0.load_state(self.job)
        except Exception:
            state_doc = None
        qa_path = self.job / p0.QA_NAME
        qa_doc = None
        if qa_path.is_file():
            try:
                qa_doc = read(qa_path)
            except Exception:
                qa_doc = None
        auto_qa_path = self.job / "qa/automated.json"
        auto_qa = None
        if auto_qa_path.is_file():
            try:
                auto_qa = read(auto_qa_path)
            except Exception:
                auto_qa = None

        if plan_doc is not None:
            lines.extend([
                "",
                f"计划版本: rev={int(plan_doc.get('patch_revision', 0))} | plan_hash={plan_hash}",
            ])

        certified = False
        review_rec = self.m.get("review") if isinstance(self.m.get("review"), dict) else None
        candidate = self._bound_review_path(review_rec, plan_hash)
        review_stale = bool(review_rec and candidate is None)
        if review_rec and not review_stale:
            lines.extend([
                "",
                f"REVIEW_MASTER: {review_rec['path']}",
                f"SHA256: {review_rec['sha256']}",
            ])
            certified = self.m["state"] == "FINALIZED" and filehash(candidate) == review_rec["sha256"]
            if self.m["state"] != "FINALIZED":
                # Reporting a prior failure must never replace its diagnosis with
                # a second raised certification error or dispatch another review.
                try:
                    if filehash(candidate) != review_rec["sha256"]:
                        raise DirectorError("REVIEW_IDENTITY_MISMATCH: 候选字节与交付登记的 SHA256 不一致")
                    result = self._certify_delivery_candidate(candidate)
                    certified = result.get("status") == "PASS"
                    lines.extend(["", "P0 Chunk/候选认证: " + ("CERTIFIED" if certified else "FROZEN_READ_ONLY；本次未进行认证")])
                except Exception as exc:
                    lines.extend(["", "P0 Chunk/候选认证: BLOCKED；不能作为已通过候选交付。", f"原因: {exc}"])
            if certified and plan_doc is not None:
                token = "REVIEW-" + review_rec["sha256"][:12] + "-" + plan_hash[:12]
                lines.extend([
                    "",
                    f"具体版本：{token}",
                    "隔离试剪仅供看听，禁止生成 FINAL。" if self.is_local_test() else
                    f"完整观看并确认后，用户批准原话：我已完整观看 {token}，批准生成 FINAL"
                    if freeze_format == 1 else "候选身份只用于定位本版。",
                ])
        elif review_stale:
            lines.extend([
                "",
                f"交付状态: NOT_READY (STALE_PLAN_MISMATCH: 候选绑定 {str(review_rec.get('plan_hash'))[:12]}，当前计划 {str(plan_hash)[:12]})",
                "当前计划尚无匹配候选，禁止沿用旧版候选或旧批准。",
            ])
        else:
            lines.extend([
                "",
                "交付状态: NOT_READY（当前计划尚无已绑定候选视频，请完成检查与渲染后再交付）",
            ])

        # 四维状态分离面板（技术 / 阅读 / 看听与独立审查原判 / 批准）
        if self.m["state"] == "FINALIZED":
            # Historical freeze journals hash this exact report. Never reinterpret them as a live gate.
            dirty_scopes = list((state_doc or {}).get("dirty_scopes", []))
            qa_checks = (qa_doc or {}).get("checks") if isinstance((qa_doc or {}).get("checks"), dict) else {}
            auto_checks = (auto_qa or {}).get("checks") if isinstance((auto_qa or {}).get("checks"), dict) else {}
            failed_or_pending = [
                f"{k}={v}" for k, v in sorted({**auto_checks, **qa_checks}.items())
                if v not in {"PASS", "NOT_REQUIRED"}
            ]
            if isinstance(qa_doc, dict):
                _, qa_blockers = p0.scoped_stop_decision(self.job, state_doc or {"dirty_scopes": dirty_scopes}, qa_doc)
            else:
                qa_blockers = ["QA_MISSING"] if dirty_scopes else []
            tech_status = (
                "PASS"
                if (not dirty_scopes and not failed_or_pending and not qa_blockers and (auto_qa or qa_doc))
                else ("FAIL_OR_PENDING" if (dirty_scopes or failed_or_pending or qa_blockers) else "NOT_RUN")
            )
            route = (self.m.get("independent_review") or {}).get("delivery_state") or "NOT_RUN"
            approved = self.m.get("approval") or {}
            approval_status = ("ISOLATED_TEST_NO_FINAL" if self.is_local_test() else
                               "APPROVED" if approved.get("origin") == "human_user" and approved.get("decision") == "approve"
                               else "PENDING_HUMAN_APPROVAL")
        else:
            audit, route, ready, blockers = self._delivery_panel(plan_hash, review_rec, state_doc, qa_doc, auto_qa, certified)
            tech_status, dirty_scopes = audit["status"], audit["dirty_scopes"]
            qa_blockers = audit["blockers"]
            failed_or_pending = [f"{k}={v}" for k, v in sorted(audit["failed_or_pending"].items())]
            approval_status = self._approval_status(review_rec, plan_hash, ready)
            if ready and not self.is_local_test() and not self.m.get("approval"):
                lines.append(f"完整观看并确认后，用户批准原话：我已完整观看 {token}，批准生成 FINAL")
            elif review_rec and approval_status != "APPROVED":
                lines.append(f"当前交付不可批准。审查状态 {route}。阻断项 {blockers}。")
        research_res = ((self.m.get("stages") or {}).get("research") or {}).get("result") or {}
        text_understood = research_res.get("full_transcript_understood")
        audio_heard = research_res.get("full_audio_heard")
        ind = self.m.get("independent_review") or {}
        raw_verdict = ind.get("reviewer_verdict") or ind.get("verdict") or "NOT_RUN"
        delivery_state = route
        hist_ind_note = ""
        if raw_verdict == "NOT_RUN":
            hist_reviews = self.m.get("historical_reviews") or []
            for hrow in reversed(hist_reviews):
                if isinstance(hrow, dict) and isinstance(hrow.get("independent_review"), dict):
                    h_ind = hrow["independent_review"]
                    h_verdict = h_ind.get("reviewer_verdict") or h_ind.get("verdict")
                    if h_verdict:
                        hist_ind_note = f" | 历史轮次保留: reviewer_verdict(原判)={h_verdict} (rev={hrow.get('plan_revision', '?')}, 不继承为当前通过)"
                        break
        lines.extend([
            "",
            "## 验收状态分离面板",
            f"- 技术检查 (Technical QA): {tech_status} | dirty_scopes={dirty_scopes or '[]'} | 未过/待检={failed_or_pending or '[]'} | blockers={qa_blockers or '[]'}",
            f"- 文本阅读 (Text/Evidence): full_transcript_understood={text_understood} | creative_contract={bool(self.m.get('cinematic_intelligence'))}",
            f"- 看听与独立审查 (Perception & Independent Review): full_audio_heard={audio_heard} | continuous_audiovisual_viewing=HUMAN_REQUIRED | delivery_state={delivery_state} | reviewer_verdict(原判)={raw_verdict}{hist_ind_note}",
            f"- 人工批准 (Human Approval): {approval_status}",
        ])

        # 按时间列出关键剪口与补充画面
        if isinstance(plan_doc, dict):
            keeps = p0.active_keep_segments(plan_doc)
            if keeps:
                lines.extend(["", "## 关键剪口时间线"])
                for seg in keeps:
                    spec = seg.get("spec") or {}
                    p_in = seg.get("program_in_sec", 0)
                    tgt = seg.get("target_sec", "?")
                    prot = seg.get("protect", [])
                    quote = str(seg.get("original_quote") or "").strip()[:60]
                    purpose = str(seg.get("purpose") or "").strip()
                    lines.append(
                        f"- `{seg.get('id')}` 节目 {p_in}s (+{tgt}s) <- 源 [{spec.get('in_sec')}..{spec.get('out_sec')}] | 保护区={prot} | 用途={purpose} | 原话=\"{quote}\""
                    )
            deletes = [s for s in plan_doc.get("segments", []) if p0.decision_for_segment(s) == "DELETE"]
            if deletes:
                lines.extend(["", "## 删段清单与理由"])
                for seg in deletes:
                    spec = seg.get("spec") or {}
                    reason = str(seg.get("reason") or seg.get("editorial_reason") or "未填写").strip()
                    lines.append(f"- `{seg.get('id')}` 源 [{spec.get('in_sec')}..{spec.get('out_sec')}] | 删段理由={reason}")
            brolls = [e for e in plan_doc.get("entities", []) if isinstance(e, dict) and e.get("type") == "BROLL"]
            if brolls:
                lines.extend(["", "## 补充画面 (B-roll)"])
                for br in brolls:
                    lines.append(
                        f"- `{br.get('id')}` [{br.get('start')}..{br.get('end')}] | source={br.get('source')} | effect={br.get('effect') or 'normal'} | 语义状态={br.get('semantic_review_status') or 'UNREVIEWED'} | 理由={br.get('reason') or '待补充'}"
                    )

        # 近期改动片段
        journal_path = self.job / p0.PATCH_LOG
        if journal_path.is_file():
            try:
                rows = [json.loads(ln) for ln in journal_path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
            except Exception:
                rows = []
            if rows:
                lines.extend(["", "## 改动与返工记录"])
                for row in rows[-10:]:
                    patch_obj = row.get("patch") or {}
                    target_id = patch_obj.get("segment_id") or patch_obj.get("subtitle_id") or patch_obj.get("id") or patch_obj.get("track") or "-"
                    lines.append(
                        f"- rev={row.get('revision', '?')} op={patch_obj.get('op')} target={target_id} scopes={row.get('qa_scopes', [])} hash={str(row.get('before', ''))[:8]}->{str(row.get('after', ''))[:8]}"
                    )

        # 观看要点
        watch_points = []
        if dirty_scopes:
            watch_points.append("存在未关闭增量检查项（" + ", ".join(dirty_scopes) + "），须补齐检查后重新评估，当前禁止批准 FINAL。")
        if any(s in dirty_scopes for s in ("cut_pronunciation", "audio_transition")) or (plan_doc and p0.active_keep_segments(plan_doc)):
            watch_points.append("核对每个 KEEP 剪口边界的口型衔接、起尾辅音与呼吸停顿，确认无截字爆音。")
        if plan_doc and p0._has_subtitles(plan_doc):
            watch_points.append("核对字幕进出点、断行与原声语义完全一致。")
        if plan_doc and p0._has_broll(plan_doc):
            watch_points.append("核对 B-roll 进出画与受访者原声语义一致、无掉帧抖动且原声未被修改。")
        if watch_points:
            lines.extend(["", "## 人工观看要点"])
            for pt in watch_points:
                lines.append(f"- {pt}")

        if self.m["state"] == "FINALIZED" and self.m.get("freeze"):
            lines.extend([
                "",
                f"FINAL_MASTER: {self.m['freeze']['path']}",
                f"SHA256: {self.m['freeze']['sha256']}",
            ])
            if self.m["freeze"].get("transaction_id"):
                lines.append(f"Freeze Transaction ID: {self.m['freeze']['transaction_id']}")
        lines.extend(["", "下一动作: " + json.dumps(self.m.get("next_action"), ensure_ascii=False)])
        if self.m.get("test_only"):
            lines.extend(["", "本 Job 是自制工程素材的技术验收，不代表正式作品或人工批准。"])
        return ("\n".join(lines) + "\n").replace("\n", os.linesep).encode("utf-8")

    def _delivery_panel(self, plan_hash, record, state, delta, auto, certified, *, sealed_only=False):
        from studio_pipeline import candidate_qa, review_status, HUMAN_ROUTES, verify_final_source
        audit = candidate_qa(self, plan_hash, record, state, delta, auto)
        if self.m.get("state") == "FINALIZED":
            return audit, "NOT_REVALIDATED", False, []
        blockers = []
        if (self.m.get("operator_hold") or {}).get("active"):
            blockers.append("OPERATOR_HOLD")
        if self.m.get("test_only"):
            blockers.append("TEST_ONLY_NO_FINAL")
        if freeze_started(self.job, self.m, state):
            blockers.append("FINAL_FREEZE_IN_PROGRESS")
        if sealed_only:
            return audit, "NOT_REVALIDATED", False, blockers + ["LIVE_REVALIDATION_REQUIRED"]
        if record and not certified:
            audit["status"] = "FAIL_OR_PENDING"
            audit["blockers"].append("CANDIDATE_CERTIFICATION_MISSING")
        route = review_status(self) if certified else "NOT_READY"
        if route == "TECHNICAL_BLOCKED" and route not in audit["blockers"]:
            audit["status"] = "FAIL_OR_PENDING"
            audit["blockers"].append(route)
        if (self.m["state"] != "WAITING_HUMAN_REVIEW" or not certified
                or audit["status"] != "PASS" or route not in HUMAN_ROUTES):
            blockers.append("REVIEW_GATE_NOT_READY")
        if not blockers and not self.is_local_test():
            try:
                verify_final_source(self)
            except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError) as exc:
                blockers.append("PRODUCTION_SOURCE_BLOCKED: " + str(exc))
        return audit, route, not blockers, blockers

    def _approval_status(self, review, plan_hash, verified):
        if self.is_local_test():
            return "ISOLATED_TEST_NO_FINAL"
        approval = self.m.get("approval")
        if (verified and review and isinstance(approval, dict) and approval.get("decision") == "approve"
                and approval.get("origin") == "human_user" and approval.get("watched_full") is True
                and approval.get("review_sha256") == review["sha256"]
                and approval.get("plan_hash") == plan_hash):
            from studio_pipeline import verify_human_event
            try:
                verify_human_event(self, approval)
                return "APPROVED"
            except (OSError, ValueError, AttributeError, KeyError, TypeError, RuntimeError):
                pass
        return "PENDING_HUMAN_APPROVAL"

    def delivery_manifest(self, *, verify_sealed_receipt_only=False):
        """生成结构化、机器可读的待人审交付清单（N70），绝不修改任何文件或美化状态。"""
        plan_path = self.job / p0.PLAN_NAME
        plan_doc = None
        plan_hash = None
        if plan_path.is_file():
            try:
                plan_doc = read(plan_path)
                plan_hash = digest(plan_doc)
            except Exception:
                plan_doc = None
        try:
            state_doc = p0.load_state(self.job)
        except Exception:
            state_doc = None
        qa_path = self.job / p0.QA_NAME
        def report_or_none(path):
            try:
                return read(path) if path.is_file() else None
            except (OSError, ValueError):
                return None
        qa_doc = report_or_none(qa_path)
        auto_qa_path = self.job / "qa/automated.json"
        auto_qa = report_or_none(auto_qa_path)

        review_info = copy.deepcopy(self.m.get("review")) if isinstance(self.m.get("review"), dict) else None
        candidate = self._bound_review_path(review_info, plan_hash)
        review_stale = bool(review_info and candidate is None)
        certified = False
        cert_status = "NOT_AVAILABLE"
        cert_error = None
        if self.m["state"] == "FINALIZED":
            try:
                self._verify_frozen_delivery(state_doc, review_info, plan_hash)
                certified, cert_status = True, "FINALIZED"
            except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError) as exc:
                cert_status = "BLOCKED"
                cert_error = "FINAL_FREEZE_BLOCKED: " + str(exc).removeprefix("FINAL_FREEZE_BLOCKED: ")
                review_info = None
        elif review_stale:
            cert_status = "STALE_PLAN_MISMATCH"
            cert_error = "候选身份不完整或计划版本不匹配"
            review_info = None
        elif review_info:
            try:
                if filehash(candidate) != review_info["sha256"]:
                    raise DirectorError("REVIEW_IDENTITY_MISMATCH")
                if verify_sealed_receipt_only:
                    # This path may run outside the media sandbox. Never launch
                    # a probe here or treat a saved receipt as current P0.
                    receipt_path = self.job / "qa/p0-candidate-certification.json"
                    if receipt_path.resolve() != self.job.resolve() / "qa/p0-candidate-certification.json":
                        raise DirectorError("P0_RECEIPT_PATH_MISMATCH")
                    receipt = read(receipt_path)
                    key = receipt.get("key") or {}
                    if (receipt.get("status") != "PASS" or key.get("output_sha256") != review_info["sha256"]
                            or (key.get("binding") or {}).get("plan_hash") != plan_hash
                            or not isinstance(state_doc, dict) or state_doc.get("dirty_scopes") != []):
                        raise DirectorError("P0_RECEIPT_OR_STATE_MISMATCH")
                    cert_status = "SEALED_BYTES_ONLY"
                else:
                    res = self._certify_delivery_candidate(candidate)
                    certified = res.get("status") == "PASS"
                    cert_status = "CERTIFIED" if certified else str(res.get("status", "UNKNOWN"))
            except Exception as exc:
                # Playback can verify file and plan independently. A historical
                # receipt cannot override a failed live dependency check.
                cert_status = "BLOCKED"
                cert_error = str(exc)

        candidate_token = None
        approval_phrases = []
        audit, route, ready, delivery_blockers = self._delivery_panel(
            plan_hash, review_info, state_doc, qa_doc, auto_qa, certified,
            sealed_only=verify_sealed_receipt_only and cert_status == "SEALED_BYTES_ONLY")
        if cert_error:
            delivery_blockers.append(cert_error)
        research_res = ((self.m.get("stages") or {}).get("research") or {}).get("result") or {}
        ind = self.m.get("independent_review") or {}
        approval = self.m.get("approval")
        approval_status = self._approval_status(review_info, plan_hash, ready or
                                                (certified and self.m["state"] == "FINALIZED"))

        if ready and not self.is_local_test():
            if not approval:
                candidate_token = f"REVIEW-{review_info['sha256'][:12]}-{plan_hash[:12]}"
                approval_phrases = [
                    f"我已完整观看 {candidate_token}，批准生成 FINAL",
                    f"I watched all of {candidate_token} and approve FINAL",
                ]
            elif approval_status != "APPROVED":
                delivery_blockers.append("EXISTING_APPROVAL_REVALIDATION_REQUIRED")
                ready = False

        subtitle_audit = None
        if isinstance(plan_doc, dict):
            try:
                import subtitle_guard

                subtitle_audit = subtitle_guard.audit_subtitles(self.job, plan_doc)
            except ImportError:
                subtitle_audit = None

        timeline_cuts = []
        deleted_segments = []
        broll_entities = []
        if isinstance(plan_doc, dict):
            for seg in p0.active_keep_segments(plan_doc):
                spec = seg.get("spec") or {}
                timeline_cuts.append({
                    "id": seg.get("id"),
                    "program_in_sec": seg.get("program_in_sec", 0),
                    "target_sec": seg.get("target_sec"),
                    "source_in_sec": spec.get("in_sec"),
                    "source_out_sec": spec.get("out_sec"),
                    "protect": seg.get("protect", []),
                    "purpose": seg.get("purpose"),
                    "original_quote": seg.get("original_quote"),
                })
            for seg in plan_doc.get("segments", []):
                if p0.decision_for_segment(seg) == "DELETE":
                    spec = seg.get("spec") or {}
                    deleted_segments.append({
                        "id": seg.get("id"),
                        "source_in_sec": spec.get("in_sec"),
                        "source_out_sec": spec.get("out_sec"),
                        "reason": seg.get("reason") or seg.get("editorial_reason"),
                    })
            for ent in plan_doc.get("entities", []):
                if isinstance(ent, dict) and ent.get("type") == "BROLL":
                    broll_entities.append({
                        "id": ent.get("id"),
                        "start": ent.get("start"),
                        "end": ent.get("end"),
                        "source": ent.get("source"),
                        "effect": ent.get("effect") or "normal",
                        "semantic_review_status": ent.get("semantic_review_status") or "UNREVIEWED",
                        "reason": ent.get("reason"),
                        "semantic_relation": ent.get("semantic_relation"),
                    })

        recent_patches = []
        journal_path = self.job / p0.PATCH_LOG
        if journal_path.is_file():
            try:
                recent_patches = [json.loads(ln) for ln in journal_path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()][-10:]
            except Exception:
                recent_patches = []

        stale_delivery_detected = False
        disk_dm_path = self.job / "delivery_manifest.json"
        if disk_dm_path.is_file() and plan_hash:
            try:
                disk_dm = read(disk_dm_path)
                if isinstance(disk_dm, dict) and disk_dm.get("plan_hash") and disk_dm.get("plan_hash") != plan_hash:
                    stale_delivery_detected = True
            except Exception:
                stale_delivery_detected = True
        if self.m["state"] == "FINALIZED" and certified:
            delivery_status = "FINALIZED"
        elif ready and approval_status == "APPROVED":
            delivery_status = "APPROVED"
        elif ready:
            delivery_status = "READY_FOR_HUMAN_REVIEW"
        else:
            delivery_status = "NOT_READY"

        return {
            "schema_version": 1,
            "job_id": self.m["job_id"],
            "state": self.m["state"],
            "source_url": self.m["source_url"],
            "delivery_status": delivery_status,
            "delivery_blockers": delivery_blockers,
            "stale_delivery_detected": stale_delivery_detected,
            "plan_revision": int(plan_doc.get("patch_revision", 0)) if isinstance(plan_doc, dict) else None,
            "plan_hash": plan_hash,
            "review": review_info,
            "certification": {"status": cert_status, "certified": certified, "error": cert_error},
            "candidate_token": candidate_token,
            "exact_approval_phrases": approval_phrases,
            "isolated_test": self.is_local_test(),
            "historical_deliveries": p0._list_historical_deliveries(self.job),
            "historical_reviews": copy.deepcopy(self.m.get("historical_reviews") or []),
            "dimensions": {
                "technical_qa": audit,
                "text_evidence": {
                    "full_transcript_understood": research_res.get("full_transcript_understood"),
                    "creative_contract_bound": bool(self.m.get("cinematic_intelligence")),
                },
                "perception_and_independent_review": {
                    "full_audio_heard": research_res.get("full_audio_heard"),
                    "continuous_audiovisual_viewing": "HUMAN_REQUIRED",
                    "delivery_state": route,
                    "recorded_delivery_state": ind.get("delivery_state") or "NOT_RUN",
                    "reviewer_verdict": ind.get("reviewer_verdict") or ind.get("verdict") or "NOT_RUN",
                },
                "human_approval": {
                    "status": approval_status,
                    "approved_at": approval.get("at") if approval_status == "APPROVED" else None,
                },
            },
            "subtitle_audit": subtitle_audit,
            "timeline_cuts": timeline_cuts,
            "deleted_segments": deleted_segments,
            "broll_entities": broll_entities,
            "recent_patches": recent_patches,
            "freeze": copy.deepcopy(self.m.get("freeze")) if delivery_status == "FINALIZED" else None,
            "next_action": copy.deepcopy(self.m.get("next_action")),
            "test_only": bool(self.m.get("test_only")),
        }

    def verify_approval_candidate(self, approval, user_text=None, *, verify_sealed_receipt_only=False):
        """只读预检人工批准负载与用户原话是否严格匹配当前候选版本，绝不修改状态或代替批准。"""
        checks = {}
        blockers = []
        if self.is_local_test():
            blockers.append("ISOLATED_TEST_NO_FINAL")
        if self.m.get("approval"):
            blockers.append("APPROVAL_ALREADY_RECORDED")
        if (self.m.get("operator_hold") or {}).get("active"):
            blockers.append("OPERATOR_HOLD")
        if self.m.get("test_only"):
            blockers.append("TEST_ONLY_NO_FINAL")
        if verify_sealed_receipt_only:
            blockers.append("LIVE_REVALIDATION_REQUIRED")
        if not isinstance(approval, dict):
            return {"eligible": False, "blockers": blockers + ["APPROVAL_NOT_OBJECT"], "checks": checks,
                    "candidate_token": None, "expected_statements": [], "read_only": True}

        checks["state_waiting_human"] = self.m.get("state") == "WAITING_HUMAN_REVIEW"
        if not checks["state_waiting_human"]:
            blockers.append(f"STATE_NOT_WAITING_HUMAN_REVIEW:{self.m.get('state')}")

        review = self.m["review"] if isinstance(self.m.get("review"), dict) else {}
        plan_path = self.job / p0.PLAN_NAME
        try:
            plan_hash = digest(read(plan_path)) if plan_path.is_file() else None
        except (OSError, ValueError):
            plan_hash = None
        review_sha = review.get("sha256")
        checks["review_hash_matches"] = bool(review_sha) and approval.get("review_sha256") == review_sha
        checks["plan_hash_matches"] = bool(plan_hash) and approval.get("plan_hash") == plan_hash
        if not checks["review_hash_matches"]:
            blockers.append("REVIEW_SHA256_MISMATCH")
        if not checks["plan_hash_matches"]:
            blockers.append("PLAN_HASH_MISMATCH")

        media_path = self._bound_review_path(review, plan_hash)
        try:
            checks["media_bytes_intact"] = media_path is not None and filehash(media_path) == review_sha
        except OSError:
            checks["media_bytes_intact"] = False
        if not checks["media_bytes_intact"]:
            blockers.append("REVIEW_MEDIA_MISSING_OR_CHANGED")

        checks["origin_human_user"] = approval.get("origin") == "human_user"
        checks["decision_approve"] = approval.get("decision") == "approve"
        checks["watched_full_true"] = approval.get("watched_full") is True
        if not checks["origin_human_user"]:
            blockers.append("ORIGIN_MUST_BE_HUMAN_USER")
        if not checks["decision_approve"]:
            blockers.append("DECISION_MUST_BE_APPROVE")
        if not checks["watched_full_true"]:
            blockers.append("WATCHED_FULL_REQUIRED")

        token = (f"REVIEW-{review_sha[:12]}-{plan_hash[:12]}"
                 if checks["media_bytes_intact"] and not self.is_local_test() else None)
        expected_statements = (
            {f"我已完整观看 {token}，批准生成 FINAL", f"I watched all of {token} and approve FINAL"}
            if token else set()
        )
        statement = str(approval.get("statement") or "").strip()
        checks["statement_exact_match"] = bool(expected_statements) and statement in expected_statements
        if not checks["statement_exact_match"]:
            blockers.append("STATEMENT_EXACT_TOKEN_MISMATCH")

        if user_text is not None:
            checks["user_text_exact_match"] = str(user_text).strip() == statement and checks["statement_exact_match"]
            if not checks["user_text_exact_match"]:
                blockers.append("USER_MESSAGE_MISMATCH_OR_QUOTED_NEGATED")

        try:
            state_doc = p0.load_state(self.job)
            checks["dirty_scopes_clear"] = state_doc.get("dirty_scopes") == []
            if not checks["dirty_scopes_clear"]:
                blockers.append("DIRTY_SCOPES_OPEN:" + ",".join(state_doc.get("dirty_scopes", [])))
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
            blockers.append("INVALID_P0_STATE")

        if not blockers:
            from studio_pipeline import HUMAN_ROUTES
            try:
                delta, auto = self.job / p0.QA_NAME, self.job / "qa/automated.json"
                qa, route, ready, gate_blockers = self._delivery_panel(
                    plan_hash, review, state_doc, read(delta) if delta.is_file() else None, read(auto), True)
                checks["current_qa"] = qa["status"] == "PASS"
                checks["human_route"] = route in HUMAN_ROUTES
                blockers.extend(gate_blockers)
                if ready:
                    # Only an isolated Director may perform a live dependency check.
                    # A workbench verification always stops before this call.
                    require_local_media_isolation()
                    cert = self.require_candidate_certification(media_path, read_only=True)
                    checks["current_certification"] = cert.get("status") == "PASS"
                    if not checks["current_certification"]:
                        blockers.append("CANDIDATE_CERTIFICATION_MISSING")
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
                blockers.append("REVIEW_GATE_NOT_READY: " + str(exc))

        return {
            "eligible": not blockers,
            "candidate_token": None if blockers else token,
            "expected_statements": [] if blockers else sorted(expected_statements),
            "checks": checks,
            "blockers": blockers,
            "read_only": True,
        }

    def _freeze_report_bytes(self):
        version = self.m["freeze_delivery"].get("report_format", 1)
        if type(version) is not int or version not in (1, 2, 3):
            raise DirectorError("FINAL_DELIVERY_BLOCKED: unknown report format")
        return self._delivery_bytes(freeze_format=version)

    def _frozen_index(self):
        """Stable on-disk locator only. Approval and availability are rechecked live."""
        receipt = self.m["freeze"]
        test = bool(self.m.get("test_only"))
        return {
            "schema_version":1, "kind":"FROZEN_DELIVERY_INDEX", "job_id":self.m["job_id"],
            "state":"FINALIZED", "delivery_status":"NOT_READY" if test else "FINALIZED",
            "plan_hash":receipt["plan_hash"], "plan_revision":receipt["patch_revision"],
            "test_only":test, "isolated_test":self.is_local_test(),
            "review":self.m.get("review"), "freeze":None if test else receipt,
            "transaction_id":receipt["transaction_id"], "requires_live_verification":True,
            "candidate_token":None, "exact_approval_phrases":[], "next_action":None,
        }

    def _freeze_index_committed(self):
        journal = self.m["freeze_delivery"]
        if journal.get("report_format", 1) < 3:
            if "index_sha256" in journal or "previous_index_sha256" in journal:
                raise DirectorError("FINAL_DELIVERY_BLOCKED: conflicting index version")
            return True
        index = revision_tx.require_local(self.job.resolve(), "delivery_manifest.json")
        expected = self._receipt_sha256(self._frozen_index())
        if journal.get("index_sha256") != expected or "previous_index_sha256" not in journal:
            raise DirectorError("FINAL_DELIVERY_BLOCKED: index transaction mismatch")
        current = filehash(index) if index.is_file() else None
        if current == expected:
            return True
        if current != journal["previous_index_sha256"]:
            raise DirectorError("FINAL_DELIVERY_BLOCKED: existing index bytes conflict")
        return False

    def _freeze_delivery_committed(self):
        return self._freeze_report_committed() and self._freeze_index_committed()

    def _freeze_report_committed(self):
        output = revision_tx.require_local(self.job.resolve(), "delivery_report.md")
        journal = self.m["freeze_delivery"]
        receipt = self.m["freeze"]
        if (journal["transaction_id"] != receipt["transaction_id"]
                or journal["freeze_receipt_sha256"] != self._receipt_sha256(receipt)
                or journal["report_sha256"] != revision_tx.digest_bytes(self._freeze_report_bytes())):
            raise DirectorError("FINAL_DELIVERY_BLOCKED: freeze and report transaction mismatch")
        current = filehash(output) if output.is_file() else None
        if current == journal["report_sha256"]:
            return True
        if current != journal["previous_sha256"]:
            raise DirectorError("FINAL_DELIVERY_BLOCKED: existing report bytes conflict")
        return False

    def _freeze_delivery_pending(self):
        journal=self.m["freeze_delivery"]
        name=journal.get("staging_name")
        if name is None:
            return None
        expected=f".delivery-{self.m['freeze']['transaction_id']}.pending"
        if name!=expected:
            raise DirectorError("FINAL_DELIVERY_BLOCKED: staging owner mismatch")
        return revision_tx.require_local(self.job.resolve(),name)

    def delivery(self):
        from revision_write_fence import require_path_write
        output = revision_tx.require_local(self.job.resolve(), "delivery_report.md")
        journal=self.m.get("freeze_delivery")
        if not journal:
            if self.m["state"] == "FINALIZED" or p0.load_state(self.job).get("final_master_frozen"):
                # A legacy freeze has no pending delivery transaction to finish.
                return
            require_path_write(output)
            manifest_out = revision_tx.require_local(self.job.resolve(), "delivery_manifest.json")
            new_dm = self.delivery_manifest()
            if manifest_out.is_file():
                try:
                    prev_dm = read(manifest_out)
                    if isinstance(prev_dm, dict) and prev_dm.get("plan_hash") and prev_dm.get("plan_hash") != new_dm.get("plan_hash"):
                        p0._archive_existing_delivery(
                            self.job,
                            old_rev=prev_dm.get("plan_revision"),
                            old_plan_hash=prev_dm.get("plan_hash"),
                        )
                        new_dm["historical_deliveries"] = p0._list_historical_deliveries(self.job)
                except Exception:
                    pass
            output.write_bytes(self._delivery_bytes())
            write(manifest_out, new_dm)
            return
        with lock(self.job):
            committed=self._freeze_report_committed()
            indexed=self._freeze_index_committed()
            pending=self._freeze_delivery_pending()
            if committed and indexed and (pending is None or not pending.exists()):
                return
            require_path_write(output)
            payload=self._freeze_report_bytes()
            if pending is None:
                # Older unfinished B.6 journal has no ownership for its random
                # temp names. Claim only an unoccupied transaction-specific slot.
                name=f".delivery-{journal['transaction_id']}.pending"
                pending=revision_tx.require_local(self.job.resolve(),name)
                if pending.exists():
                    raise DirectorError("FINAL_DELIVERY_BLOCKED: unowned staging file")
                journal["staging_name"]=name
                self.save()
            if pending.exists() and not payload.startswith(pending.read_bytes()):
                raise DirectorError("FINAL_DELIVERY_BLOCKED: staging bytes conflict")
            if not committed:
                if not pending.is_file() or filehash(pending)!=journal["report_sha256"]:
                    with pending.open("wb") as handle:
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
                if filehash(pending)!=journal["report_sha256"]:
                    raise DirectorError("FINAL_DELIVERY_BLOCKED: staged report SHA256 mismatch")
                if not self._freeze_report_committed():
                    if not output.exists():
                        os.link(pending,output)
                    else:
                        pending.replace(output)
            if not self._freeze_report_committed():
                raise DirectorError("FINAL_DELIVERY_BLOCKED: report not committed")
            if not self._freeze_index_committed():
                write(revision_tx.require_local(self.job.resolve(), "delivery_manifest.json"), self._frozen_index())
            if not self._freeze_delivery_committed():
                raise DirectorError("FINAL_DELIVERY_BLOCKED: frozen index not committed")
            try:
                pending.unlink(missing_ok=True)
            except OSError as exc:
                raise DirectorError("FINAL_DELIVERY_BLOCKED: temporary cleanup failed") from exc

    def resume(self, research=None):
        # One local interview job, one observation lifetime. Never trust a
        # candidate output or a path supplied only by an unverified Plan.
        registered = self.job / "source_manifest.json"
        master = self.job / p0.PLAN_NAME
        if (self.is_local_test() and self.m.get("state") != "FINALIZED"
                and not (self.m.get("operator_hold") or {}).get("active")
                and registered.is_file() and master.is_file()):
            require_local_media_isolation()
            from t04_sampling import source_observation_scope
            source = read(registered)
            if (source["sha256"] != read(master)["source_hash"]
                    or self.m["source_url"] != "local://sha256/" + source["sha256"]):
                raise DirectorError("LOCAL_TEST_SOURCE_MISMATCH")
            with source_observation_scope({Path(source["media_path"]).resolve():source["sha256"]}, runner=chunks.run):
                return self._resume(research)
        return self._resume(research)

    def _inspect_issued_local_review(self):
        """Read an issued local review in place. Only its Coordinator may advance it."""
        import workflow_orchestrator as flow
        vr = flow.reviewer_module()
        review = self.m.get('review') or {}
        independent = self.m.get('independent_review') or {}
        action = self.m.get('next_action') or {}
        plan = self.job / p0.PLAN_NAME
        source = self.job / 'source_manifest.json'
        def blocked(reason):
            return {'kind':'LOCAL_REVIEW_BLOCKED','reason':str(reason),'automatic_render':False,
                    'executable_now':False,'independent_review_completed':False}
        try:
            from studio_preview_evidence import check_material_if_present
            authored = read(plan)
            check_material_if_present(self, authored)
            path = self._bound_review_path(review, digest(authored))
            if (not path or filehash(path) != review['sha256']
                    or independent.get('media_sha256') != review['sha256']
                    or not independent.get('workflow') or action.get('workflow') != independent['workflow']
                    or p0.load_state(self.job).get('dirty_scopes')):
                return blocked('REVIEW_BINDING_MISMATCH')
            folder = Path(independent['workflow']).resolve()
            if independent.get('status') == 'INDEPENDENT_REVIEW_PENDING':
                if action.get('kind') != 'VIDEO_REVIEWER_DISPATCH':
                    return blocked('REVIEW_DISPATCH_MISMATCH')
                with vr.lock(folder,create=False):
                    state=read(folder/'workflow.json')
                    current=state['rounds'][-1]
                    owner=current.get('director_job') or state['director_job']
                    if (Path(owner).resolve()!=self.job.resolve() or Path(current['media']).resolve()!=path
                            or current['media_sha256']!=review['sha256'] or state.get('pilot')):
                        return blocked('REVIEW_WORKFLOW_MISMATCH')
                    flow.ensure_review_dependencies(state,require_existing=True)
                    coord=state.get('coordination') or {}
                    pending=coord.get('pending')
                    if pending:
                        entry=coord['dispatches'][pending]
                        flow.verify_artifacts(entry['task']['inputs'])
                        flow.require_dispatch_prerequisites(folder,state,entry,vr)
                        if entry['status']!='READY':
                            return {'kind':'REVIEW_IN_PROGRESS','status':entry['status'],
                                    'workflow':str(folder),'task_id':pending,'executable_now':False}
            else:
                if (independent.get('plan_sha256')!=filehash(plan) or not source.is_file()
                        or independent.get('source_manifest_sha256')!=filehash(source)
                        or independent.get('independent_review_completed') is not True):
                    return blocked('REVIEW_DEPENDENCY_MISMATCH')
                proof=vr.independent_review_evidence(folder,with_snapshot=True)
                snapshot=proof.get('snapshot') or {}
                if (proof.get('status')!='INDEPENDENT_REVIEW_COMPLETE'
                        or proof.get('media_sha256')!=review['sha256'] or not proof.get('report_sha256')
                        or proof.get('report_sha256')!=independent.get('report_sha256')
                        or snapshot.get('report',{}).get('verdict')!=independent.get('status')
                        or snapshot.get('delivery',{}).get('state')!=independent.get('delivery_state')
                        or action.get('delivery_state')!=independent.get('delivery_state')
                        or action.get('review')!=review or action.get('report')!=independent.get('report')
                        or action.get('kind') not in ('HUMAN_REVIEW','TECHNICAL_BLOCKED')):
                    return blocked(proof.get('reason','INDEPENDENT_REVIEW_UNVERIFIED'))
        except (KeyError, IndexError, ValueError, OSError, TypeError, RuntimeError) as exc:
            return blocked(exc)
        result = self.require_candidate_certification(path,read_only=True)
        if result.get('status')!='PASS':
            return blocked('CURRENT_CERTIFICATION_UNAVAILABLE')
        if action.get("kind") == "HUMAN_REVIEW" and not self._current_human_action(review, independent):
            return blocked("REVIEW_REVALIDATION_REQUIRED")
        return action

    def _current_human_action(self, review, independent):
        """Use the same live eligibility checks on every already-issued human route."""
        action = self.m["next_action"]
        try:
            _, route, ready, _ = self._delivery_panel(
                digest(read(self.job / p0.PLAN_NAME)), review, p0.load_state(self.job),
                read(self.job / p0.QA_NAME), read(self.job / "qa/automated.json"), True)
            return (ready and action.get("kind") == "HUMAN_REVIEW" and action.get("delivery_state") == route
                    and action.get("workflow") == independent["workflow"]
                    and action.get("report") == independent["report"] and action.get("review") == review)
        except (KeyError, ValueError, OSError, TypeError, AttributeError, RuntimeError):
            return False

    def _resume(self, research=None):
        p0.require_no_pending_patch_recovery(self.job)
        if self.m.get('operator_hold', {}).get('active'):
            return self.m['next_action']
        if self.m["state"] == "FINALIZED":
            if (self.m.get("freeze") or {}).get("transaction_id"):
                freeze = self.finalize()
            else:
                try:
                    self._require_frozen_replay()
                except DirectorError:
                    return {"state":"FINALIZED", "kind":"FINAL_REVALIDATION_REQUIRED",
                            "delivery_status":"NOT_READY", "render_executed":False, "executable_now":False}
                freeze = self.m["freeze"]
            return {"state":"FINALIZED","freeze":freeze,"delivery_status":"FINALIZED","render_executed":False}
        if self.m.get("approval") and p0.load_state(self.job).get("final_master_frozen"):
            return self.finalize()
        if (self.m.get('selection_guard') or {}).get('status') == 'SELECTION_IDENTITY_REQUIRED':
            return {'kind': 'TOPIC_SELECTION_REQUIRED', 'reason': 'Declare subject/topic and run topic-check before production'}
        if self.m.get("next_action", {}).get("kind") == "P0_CERTIFICATION_BLOCKED":
            # A failed certificate cannot silently fall through to rerendering on
            # the next resume. Revalidate the same bytes before any other work.
            failure_evidence = self.m.get("p0_certification", {}).get("error") or self.m.get("last_error")
            self.require_candidate_certification(self.m["next_action"]["candidate"])
            candidate = (self.job / "REVIEW_MASTER.mp4").resolve()
            plan_path = self.job / p0.PLAN_NAME
            plan = read(plan_path)
            self.m["review"] = {"path": str(candidate), "sha256": filehash(candidate), "plan_hash": digest(plan),
                "patch_revision": plan.get("patch_revision", 0), "created_at": now()}
            self.m.pop("approval", None)
            independent = self.m.get("independent_review", {})
            source = self.job / "source_manifest.json"
            if (independent.get("media_sha256") != self.m["review"]["sha256"]
                    or independent.get("plan_sha256") != filehash(plan_path)
                    or independent.get("source_manifest_sha256") != (filehash(source) if source.is_file() else None)):
                self.m.pop("independent_review", None)
            state = p0.load_state(self.job)
            state.setdefault("artifacts", {})["final_candidate"] = "REVIEW_MASTER.mp4"
            p0.save_state(self.job, state)
            self.m["next_action"] = {"kind": "DIRECTOR_QA_REQUIRED", "candidate": str(candidate)}
            self.event("p0_candidate_recovered", review=self.m["review"], failure_evidence=failure_evidence)
            return self.qa()
        if self.m.get("approval"):
            return self.finalize()
        independent=self.m.get("independent_review",{})
        if self.m['state']=='WAITING_HUMAN_REVIEW' and self.is_local_test():
            return self._inspect_issued_local_review()
        if self.m["state"]=="WAITING_HUMAN_REVIEW" and independent.get("delivery_state") in {"READY_FOR_HUMAN_REVIEW","HUMAN_REVIEW_REQUIRED","TECHNICAL_BLOCKED"}:
            review=self.m.get("review",{}); path=Path(review.get("path",str(self.job/"REVIEW_MASTER.mp4")))
            self.require_candidate_certification(path)
            source=self.job/"source_manifest.json"
            source_hash=filehash(source) if source.is_file() else None
            if independent.get("plan_sha256")==filehash(self.job/p0.PLAN_NAME) and independent.get("source_manifest_sha256")==source_hash and path.is_file() and filehash(path)==independent.get("media_sha256"):
                if independent.get("workflow"):
                    from workflow_orchestrator import reviewer_module
                    proof=reviewer_module().independent_review_evidence(independent["workflow"])
                    if proof["status"]=="INDEPENDENT_REVIEW_COMPLETE":
                        action = self.m["next_action"]
                        if independent.get("delivery_state") == action.get("kind") == "TECHNICAL_BLOCKED":
                            return action
                        if self._current_human_action(review, independent):
                            return action
                        return {"kind":"REVIEW_REVALIDATION_REQUIRED","executable_now":False,
                                "automatic_render":False,"workflow":independent["workflow"]}
                    # Unverified review is a dispatch problem, never a reason to
                    # replay completed research/render/QA for the same candidate.
                    workflow=reviewer_module().handoff(self.job,allow_revisions=True)
                    advance_cmd=[sys.executable,str(WORKSPACE/"tools/workflow_orchestrator.py"),"advance","--workflow",str(workflow)]
                    self.m["next_action"]={"kind":"VIDEO_REVIEWER_DISPATCH","phase":"DISPATCH_REVIEWER","executable_now":True,
                        "workflow":str(workflow),"independent_review_completed":False,"reason":proof.get("reason"),
                        "command":advance_cmd,
                        "steps":[{"step":"dispatch_independent_reviewer","status":"READY","executable_now":True,
                                  "description":"派发或推进独立审查工作流完成原生审查","command":advance_cmd}]}
                    self.save()
                    return self.m["next_action"]
        if self.m.get("studio_task"):
            from studio_pipeline import resume_assets
            return resume_assets(self)
        if not self.research(research):
            self.delivery()
            return self.m["next_action"]
        if not self.source():
            self.delivery()
            return self.m.get("next_action",{"kind":"USER_SOURCE"})
        path = self.job/p0.PLAN_NAME
        if not path.is_file():
            self.state("PLANNING","Director 根据全文研究生成叙事及主 Plan")
            plan_cmd=[sys.executable,str(Path(__file__).resolve()),"plan","--job",str(self.job),"--file",str(path)]
            self.m["next_action"] = {"kind":"DIRECTOR_STORY_PLAN","phase":"AUTHOR_PLAN","executable_now":False,
                "research":str(self.job/"research/run.json"),"source":str(self.job/"source_manifest.json"),"plan":str(path),
                "command":plan_cmd,
                "steps":[{"step":"author_master_plan","status":"REQUIRED","executable_now":False,
                          "description":"根据研究报告与素材登记生成 MASTER_EDIT_PLAN.json"},
                         {"step":"import_plan","status":"NEXT_AFTER_AUTHOR","executable_now":False,
                          "description":"将生成的计划导入 Director 并执行校验","command":plan_cmd}]}
            self.save()
            return self.m["next_action"]
        if not self.preparation():
            self.delivery()
            return self.m["next_action"]
        # preparation may set transient cut dirtiness; only validated checks can clear it.
        state = p0.load_state(self.job)
        plan = read(path)
        qa_path = self.job / p0.QA_NAME
        qa_doc = read(qa_path) if qa_path.is_file() else None
        if not qa_path.is_file() or (isinstance(qa_doc, dict) and qa_doc.get("plan_hash") != digest(plan) and state.get("dirty_scopes")):
            action = p0.build_delta_qa_next_action(self.job, plan, state, qa_doc, blockers=["QA_MISSING_OR_STALE"])
            self.m["next_action"] = action
            self.save()
            raise DirectorError(f"Delta QA 缺失或已过期，请先生成增量 QA ({action['phase']})")
        if (qa_doc or {}).get("mode") == "delta" and state.get("dirty_scopes"):
            from subtitle_recheck import measure
            measure(self)
        gate = p0.command_stop_check(argparse.Namespace(project=str(self.job)))
        if not gate["stop"]:
            state = p0.load_state(self.job)
            qa_doc = read(qa_path) if qa_path.is_file() else None
            self.m["next_action"] = p0.build_delta_qa_next_action(self.job, plan, state, qa_doc, blockers=gate["blockers"])
            self.save()
            raise DirectorError(f"Delta QA 未完成 {gate['blockers']}")
        self.render()
        return self.qa()


def intake(url, jobs=JOBS, selection=None, strict_selection=True):
    url, identity = normalize_url(url)
    jid = "vd-" + hashlib.sha256(url.encode()).hexdigest()[:24]
    job = Path(jobs)/jid
    if not (job/'job_manifest.json').is_file():
        from topic_guard import assess, require, TopicSelectionError
        guard = require(selection, source_url=url)
        if guard['matches'] and guard['status'] != 'CLEAR':
            raise TopicSelectionError(json.dumps(guard, ensure_ascii=False))
    else:
        guard = None
    job.mkdir(parents=True,exist_ok=True)
    if not (job/"job_manifest.json").exists():
        write(job/"job_manifest.json",{"schema_version":1,"agent":"AI Video Director","version":VERSION,"job_id":jid,
              "source_url":url,"identity":identity,"state":"NEW","created_at":now(),"stages":{},"audit":[],
              "production_mode":"VIDEO_PRODUCTION","authority_contract":2,"director_runtime":None,"creative_contract_version":3,
              "next_action":{"kind":"DIRECTOR_RESEARCH"}})
        p0.save_state(job,p0.load_state(job))
        initial=read(job/"job_manifest.json")
        initial['selection'] = selection
        initial['selection_guard'] = guard
        if guard['status'] != 'CLEAR':
            initial['next_action'] = {'kind': 'TOPIC_SELECTION_REQUIRED'}
        initial["stages"]["intake"]={"input":{"url":url},"outputs":[str(job/"job_manifest.json")],"status":"DONE","error":None,
               "evidence":[identity],"dependencies":[],"cache_key":digest({"url":url}),"checkpoint":"job_created","result":{"job":str(job)},"attempts":0}
        write(job/"job_manifest.json",initial)
        initial['profile_snapshot'] = record_profile(job, mode='documentary')
        write(job/'job_manifest.json', initial)
        for d in ("research","subtitles","qa","history","work"):(job/d).mkdir(exist_ok=True)
    else:
        if read(job/"job_manifest.json")["source_url"] != url:
            raise DirectorError("Job ID 冲突")
    return job


def parser():
    p=argparse.ArgumentParser(description="AI Video Director — 使用 $video-director 进行语义总控；CLI 执行确定性阶段")
    sub=p.add_subparsers(dest="action",required=True)
    s=sub.add_parser("intake-assets");s.add_argument("--file",required=True);s.add_argument("--jobs",default=str(JOBS))
    s=sub.add_parser('topic-check');s.add_argument('--selection');s.add_argument('--subject');s.add_argument('--topic');s.add_argument('--source-url');s.add_argument('--source-sha256')
    s=sub.add_parser('history-index');s.add_argument('--refresh',action='store_true')
    for action in ("run","intake"):
        s=sub.add_parser(action);s.add_argument("url");s.add_argument("--jobs",default=str(JOBS));s.add_argument("--research")
        s.add_argument('--selection', help='JSON subject/topic and optional explicit native-user repeat authorization')
    for action in ("resume","status","finalize","transcribe","doctor"):
        s=sub.add_parser(action);s.add_argument("--job",required=True)
    from time_mapping import DOMAIN_ORDER
    s=sub.add_parser("trace-time", help="只读查询分块审片版的画面和声音来源")
    s.add_argument("--job", required=True)
    s.add_argument("--at", action="append", required=True, help="整数、小数或分数秒，可重复")
    s.add_argument("--from-domain", choices=DOMAIN_ORDER, default="MASTER")
    s.add_argument("--to-domain", choices=DOMAIN_ORDER, default="RAW")
    s.add_argument("--stream", choices=("both", "video", "audio"), default="both")
    s.add_argument("--asset-sha256")
    s=sub.add_parser("recover-patch");s.add_argument("--job",required=True);s.add_argument("--strategy",choices=("verify-only","restore-last-consistent"),default="verify-only")
    s=sub.add_parser("draft-plan");s.add_argument("--job",required=True);s.add_argument("--brief",required=True);s.add_argument("--out",required=True)
    s=sub.add_parser("verify-approval");s.add_argument("--job",required=True);s.add_argument("--file",required=True);s.add_argument("--user-text")
    s=sub.add_parser("export-workbench");s.add_argument("--job",required=True);s.add_argument("--out")
    s=sub.add_parser("workbench");s.add_argument("--job",required=True);s.add_argument("--host",default="127.0.0.1");s.add_argument("--port",type=int,default=8765);s.add_argument("--allow-patch",action="store_true")
    for action in ("plan","patch","approve","research","bind-runtime","provider-preflight"):
        s=sub.add_parser(action);s.add_argument("--job",required=True);s.add_argument("--file",required=True)
    s=sub.add_parser('creative-plan');s.add_argument('--job',required=True);s.add_argument('--file',required=True);s.add_argument('--plan',required=True)
    s=sub.add_parser('creative-decisions');s.add_argument('--job',required=True);s.add_argument('--file',required=True);s.add_argument('--task',required=True)
    s=sub.add_parser("consume-revision");s.add_argument("--job",required=True);s.add_argument("--task",required=True);s.add_argument("--materialize",action="store_true");s.add_argument("--execute",action="store_true");s.add_argument("--finding-id",action="append",default=[]);s.add_argument("--execution-fence")
    s=sub.add_parser("source");s.add_argument("--job",required=True);s.add_argument("--media",required=True)
    s.add_argument("--rights",required=True);s.add_argument("--timebase",required=True);s.add_argument("--transcript");s.add_argument("--words")
    return p


def main():
    args=parser().parse_args()
    job=None
    managed=False
    read_action = args.action in {"status","doctor","verify-approval","export-workbench","workbench","draft-plan"}
    try:
        if args.action == 'trace-time':
            # Keep failures outside the mutable action/last_error path, even for managed jobs.
            from sync_inventory import trace_job_time
            result = trace_job_time(resolve_job(args.job), args.at, from_domain=args.from_domain,
                                    to_domain=args.to_domain, stream=args.stream, asset_hash=args.asset_sha256)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.action == 'history-index':
            from topic_guard import refresh_index
            from work_index import index_path, load_records
            data = refresh_index() if args.refresh else {'works': load_records()}
            print(json.dumps({'index': str(index_path()), 'works': len(data['works']),
                              'completed': sum(r['status'] == 'COMPLETED' for r in data['works']),
                              'media_opened': False}, ensure_ascii=False)); return 0
        if args.action == 'topic-check':
            from topic_guard import assess
            selection = read(args.selection) if args.selection else {'subject': args.subject, 'topic': args.topic}
            result = assess(selection, source_url=args.source_url, media_hashes=[args.source_sha256] if args.source_sha256 else [])
            print(json.dumps(result, ensure_ascii=False)); return 0 if result['status'] == 'CLEAR' else 2
        if args.action == "intake-assets":
            from studio_assets import intake_assets
            job = intake_assets(args.file, args.jobs, sys.modules[__name__], strict_selection=True)
        else:
            job=intake(args.url,args.jobs,read(args.selection) if args.selection else None,strict_selection=True) if args.action in {"run","intake"} else resolve_job(args.job)
        if args.action=="consume-revision":
            if args.execute:
                if not args.materialize: raise DirectorError('Explicit --materialize required with --execute')
                from evidence_revision import execute
                result=execute(job,args.task,args.finding_id,execution_fence=args.execution_fence)
            elif args.materialize:
                with lock(job,create=False):
                    result=consume_revision(job,args.task,True)
            else:
                result=consume_revision(job,args.task)
            print(json.dumps({"job":str(job),"result":result},ensure_ascii=False))
            return 0
        marker=job/'revision_task.receipt.json'
        managed=marker.is_file()
        if managed:
            managed=read(marker).get('workflow_kind')=='REVIEWER_REVISION'
        if args.action in {'status','doctor','verify-approval','export-workbench'}:
            guard = lock(job,create=False) if not managed and (job/".director.lock").is_file() else contextlib.nullcontext()
            with guard:
                if args.action=='status':
                    result=read(job/'job_manifest.json')
                elif args.action=='doctor':
                    result=p0.diagnose_project(job)
                elif args.action=='export-workbench':
                    if managed and not args.out:
                        raise DirectorError('SCOPED_REVISION_WRITE_BLOCKED: 受管目录导出离线审片包须指定外部 --out 路径')
                    import studio_workbench_export
                    result=studio_workbench_export.export_static_workbench(job,Path(args.out) if args.out else None)
                else:
                    result=Director(job, read_only=True).verify_approval_candidate(read(args.file),args.user_text)
            print(json.dumps({"job":str(job),"result":result},ensure_ascii=False))
            return 0
        if args.action=='workbench':
            import studio_workbench_server
            if managed and args.allow_patch:
                raise DirectorError('SCOPED_REVISION_WRITE_BLOCKED: 受管目录禁止开启 --allow-patch')
            srv=studio_workbench_server.StudioWorkbenchServer(args.host,args.port,single_job=job,allow_patch=args.allow_patch)
            bound_host,bound_port=srv.server_address[:2]
            print(json.dumps({"job":str(job),"url":f"http://{bound_host}:{bound_port}/","mode":"CONTROLLED_PATCH" if args.allow_patch else "READ_ONLY"},ensure_ascii=False),flush=True)
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                srv.server_close()
            return 0
        if managed and args.action not in {'creative-decisions','approve','finalize'}:
            raise DirectorError('SCOPED_REVISION_MANAGED_JOB: use the fenced revision executor')
        with lock(job):
            d=Director(job, read_only=read_action)
            if args.action in {"intake","intake-assets"}:result={"job":str(job),"job_id":d.m["job_id"],"state":d.m["state"]}
            elif args.action=="recover-patch":result=p0.command_recover_patch(argparse.Namespace(project=str(job),strategy=args.strategy))
            elif args.action=="draft-plan":
                import plan_drafter
                drafted=plan_drafter.draft_plan(job,read(args.brief))
                out_path=Path(args.out).resolve()
                write(out_path,drafted)
                result={"plan":str(out_path),"plan_hash":digest(drafted),"segments":len(drafted["segments"]),
                        "entities":len(drafted["entities"]),"auto_protected_pivots":len(drafted["draft_provenance"]["auto_protected_pivots"])}
            elif args.action=="run":result=d.resume(args.research)
            elif args.action=="resume":result=d.resume()
            elif args.action=="research":result=d.research(args.file)
            elif args.action=="bind-runtime":result=d.bind_runtime(read(args.file))
            elif args.action=="provider-preflight":
                from studio_pipeline import provider_preflight
                result=provider_preflight(d,read(args.file))
            elif args.action=="source":result=d.register(args.media,read(args.rights),read(args.timebase),args.transcript,args.words)
            elif args.action=="plan":result=d.import_plan(args.file)
            elif args.action=='creative-plan':
                from cinematic import record
                result=record(d,read(args.file),read(args.plan))
            elif args.action=='creative-decisions':
                from cinematic import decide
                result=decide(d,args.task,read(args.file))
            elif args.action=="patch":result=d.patch(read(args.file))
            elif args.action=="approve":result=d.approve(read(args.file));result=d.finalize()
            elif args.action=="finalize":result=d.finalize()
            elif args.action=="transcribe":result=d.transcribe()
            print(json.dumps({"job":str(job),"result":result},ensure_ascii=False))
        return 0
    except Exception as e:
        if not read_action and not isinstance(e, AsrRecoveryBlocked) and args.action not in {"consume-revision","creative-decisions"} and not managed and job and (job/"job_manifest.json").is_file():
            try:
                with lock(job):
                    snapshot = read(job / "job_manifest.json")
                    issued_local = (args.action in {"run", "resume"} and is_local_test_manifest(snapshot)
                                    and snapshot.get("state") == "WAITING_HUMAN_REVIEW")
                    if (not issued_local and snapshot.get("state") != "FINALIZED"
                            and not p0.load_state(job).get("final_master_frozen")):
                        d=Director(job)
                        d.m["last_error"]={"at":now(),"type":type(e).__name__,"message":str(e)}
                        if isinstance(e, ResourceBusy):
                            d.m["next_action"]={"kind":"RESOURCE_WAIT","reason":str(e)};d.save()
                        elif args.action in {"run","resume","transcribe"}:
                            d.state("FAILED",str(e))
                        else:
                            d.event("action_rejected",action_name=args.action,error=str(e))
                        d.delivery()
            except Exception:pass
        print(json.dumps({"error":str(e),"type":type(e).__name__,"job":str(job) if job else None},ensure_ascii=False),file=sys.stderr)
        return 1


if __name__=="__main__":
    if hasattr(sys.stdout,"reconfigure"):sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr,"reconfigure"):sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
