"""Director 多 Agent 视频工作室本地可视化工作台后端服务（N72）。

安全红线：
1. 强制仅允许绑定本机回环地址（127.0.0.1 / localhost），拒绝 0.0.0.0 外网暴露；
2. 默认严格只读（allow_patch=False）；即使显式开启 --allow-patch，也强制要求：
   - 同源会话令牌 X-Studio-Token；
   - 精确 expected_plan_hash（防并发覆盖）；
   - 非冻结、非受管返工目录、无未恢复哨兵；
3. 绝不提供 approve / finalize / FFmpeg / FFprobe / Whisper / 外部网络触发接口，守住人工批准与隔离红线。
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import math
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

TOOLS_DIR = Path(__file__).resolve().parent
CODE_ROOT = TOOLS_DIR.parent
for extra in (TOOLS_DIR, CODE_ROOT / "modules/video-director-agent", CODE_ROOT / "modules/video-reviewer-agent"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

# Import this workbench's view before Director selects the Job's recorded
# workspace for its certification and native Reviewer dependencies.
import studio_workbench_export as exporter
import director as vd
import subtitle_guard
import video_workflow as p0

UI_DIR = TOOLS_DIR / "studio-ui"
ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_POST_BYTES = 512 * 1024


class WorkbenchConfigError(ValueError):
    pass


def _playback_summary(raw: bytes, media: Path, sha: str, plan: str, verdict: str) -> list[str]:
    """Strict, display-only projection of the pinned local reply. No approval semantics."""
    note = json.loads(raw.decode("utf-8-sig"))
    if (note["status"] != "ISOLATED_PLAYBACK_FEEDBACK" or note["scope"] != "local_isolated_trial_only"
            or note["self_reported_full_playback"] is not True or note["explicit_word_or_caption_assessment"] is not False
            or any(note[k] is not False for k in ("approved", "allow_final", "allow_publication", "allow_production"))
            or note["independent_verdict"] != verdict or note["review_sha256"] != sha or note["plan_hash"] != plan
            or note["review_token"] != f"REVIEW-{sha[:12]}-{plan[:12]}"):
        return []
    item = note["observed_item"]
    if item["type"] != "userMessage" or not item["id"] or not note["source_thread_id"]:
        return []
    content, = item["content"]
    tag = "send_user_message_question_reply"
    wrapper = content["text"].strip()
    if content["type"] != "text" or not wrapper.startswith(f"<{tag}>") or not wrapper.endswith(f"</{tag}>"):
        return []
    reply, = json.loads(wrapper[len(tag)+2:-len(tag)-3])
    if not reply["questionItemId"] or f"(<{media.as_posix()}>)" not in reply["question"]:
        return []
    summary = note["user_feedback"]
    if (not isinstance(summary, list) or not 1 <= len(summary) <= 4
            or any(not isinstance(s, str) or not 1 <= len(s) <= 80 or not s.isprintable()
                   or "已完整看听" in s for s in summary)
            or reply["answer"] != "已完整看听，" + "，".join(summary)):
        return []
    return summary


def attach_playback_feedback(snap: dict, job: Path, record: Path, pin: str) -> None:
    """Enrich one live view, never the Job, workflow, sealed delivery or raw Reviewer verdict."""
    try:
        delivery, media, guard = snap["delivery"], snap["media_playback"], snap["mutation_guard"]
        review = delivery["review"]
        dims = delivery["dimensions"]
        independent = dims["perception_and_independent_review"]
        nodes = {n["id"]: n for n in snap["agent_topology"]["nodes"]}
        stages = {s["key"]: s for s in snap["pipeline"]}
        human, stage, independent_stage = nodes["human"], stages["human_approval"], stages["independent_review"]
        sha, plan = review["sha256"], delivery["plan_hash"]
        path = job / "REVIEW_MASTER.mp4"
        if (snap["read_only"] is not True or delivery["isolated_test"] is not True
                or any(guard[k] is not False for k in ("can_mutate","server_allow_patch","is_frozen","sentinel_present"))
                or Path(snap["job_path"]) != job or not snap["job_id"] == delivery["job_id"] == job.name
                or not snap["state"] == delivery["state"] == "WAITING_HUMAN_REVIEW"
                or delivery["next_action"]["kind"] != "HUMAN_REVIEW" or delivery.get("freeze")
                or delivery["certification"]["status"] != "SEALED_BYTES_ONLY"
                or delivery["candidate_token"] is not None or delivery["exact_approval_phrases"] != []
                or dims["human_approval"]["status"] != "ISOLATED_TEST_NO_FINAL" or dims["human_approval"]["approved_at"]
                or nodes["reviewer"]["execution_mode"] != "NATIVE_ISOLATED_VERIFIED"
                or independent["delivery_state"] != "READY_FOR_HUMAN_REVIEW"
                or independent["reviewer_verdict"] != "BLOCKED" or nodes["reviewer"]["status"] != "BLOCKED"
                or media["playable"] is not True or media["mode"] != "LIVE_CANDIDATE" or media["is_static_bundle"] is not False
                or Path(media["local_path"]) != path or Path(review["path"]) != path
                or any(not re.fullmatch("[a-f0-9]{64}", x) for x in (sha, plan, pin))
                or media["sha256"] != sha or not media["plan_hash"] == review["plan_hash"] == plan):
            return
        if not record.is_file() or record.is_symlink():
            return
        with record.open("rb") as fp:
            raw = fp.read(16385)
        if len(raw) > 16384 or hashlib.sha256(raw).hexdigest() != pin:
            return
        summary = _playback_summary(raw, path, sha, plan, independent["reviewer_verdict"])
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return
    if not summary:
        return
    snap["playback_feedback"] = {"summary": summary, "media_sha256": sha, "plan_hash": plan}
    human.update(status="FEEDBACK_RECORDED", metric="已收反馈", waiting_for="NONE",
                 outputs_summary="本人已完整看听，仅限本次试剪", evidence_basis="已核对反馈、审片文件和计划。未授权冻结或发布。")
    stage.update(status="FEEDBACK_RECORDED", detail="已收本版看听反馈，未批准发布")
    independent_stage["detail"] = "独立审查原判 BLOCKED，本人看听另行记录"


class StudioWorkbenchServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        host: str,
        port: int,
        *,
        jobs_root: Path | None = None,
        single_job: Path | None = None,
        allow_patch: bool = False,
        playback_record: Path | None = None,
        playback_sha256: str | None = None,
    ):
        if host not in ALLOWED_LOOPBACK_HOSTS:
            raise WorkbenchConfigError(f"SECURITY_LOOPBACK_ONLY: 禁止绑定非回环地址 {host!r}，仅允许 127.0.0.1 / localhost")
        if jobs_root is None and single_job is None:
            raise WorkbenchConfigError("必须指定 jobs_root 或 single_job")
        self.jobs_root = Path(jobs_root).resolve() if jobs_root else None
        self.single_job = Path(single_job).resolve() if single_job else None
        if self.single_job is not None and not (self.single_job / "job_manifest.json").is_file():
            raise WorkbenchConfigError(f"指定 Job 缺少 job_manifest.json: {self.single_job}")
        self.allow_patch = bool(allow_patch)
        if playback_record is not None or playback_sha256 is not None:
            if Path(exporter.__file__).resolve() != TOOLS_DIR / "studio_workbench_export.py":
                raise WorkbenchConfigError("工作台展示模块与服务器版本目录不一致")
            if (self.allow_patch or self.single_job is None or self.jobs_root is not None
                    or not isinstance(playback_record, Path) or not playback_record.is_absolute()
                    or playback_record.suffix.lower() != ".json" or playback_record.as_posix().startswith("//")
                    or not re.fullmatch("[a-f0-9]{64}", playback_sha256 or "")):
                raise WorkbenchConfigError("看听反馈只允许挂载在只读单任务上，请提供本机 JSON 绝对路径和完整 SHA256")
        self.playback_record, self.playback_sha256 = playback_record, playback_sha256
        self.csrf_token = secrets.token_hex(24)
        self._job_locks_guard = threading.Lock()
        self._job_locks: dict[str, threading.RLock] = {}
        super().__init__((host, port), StudioWorkbenchHandler)

    def job_lock(self, job: Path) -> threading.RLock:
        key = str(Path(job).resolve())
        with self._job_locks_guard:
            lock = self._job_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._job_locks[key] = lock
            return lock

    def discover_jobs(self) -> dict[str, Path]:
        found: dict[str, Path] = {}
        if self.single_job is not None and (self.single_job / "job_manifest.json").is_file():
            try:
                jid = str(vd.read(self.single_job / "job_manifest.json").get("job_id") or self.single_job.name)
                found[jid] = self.single_job
            except Exception:
                found[self.single_job.name] = self.single_job
        if self.jobs_root is not None and self.jobs_root.is_dir():
            for child in sorted(self.jobs_root.iterdir()):
                if child.is_dir() and not child.is_symlink() and (child / "job_manifest.json").is_file():
                    try:
                        jid = str(vd.read(child / "job_manifest.json").get("job_id") or child.name)
                    except Exception:
                        jid = child.name
                    found[jid] = child.resolve()
        return found

    def resolve_safe_job(self, raw_id: str) -> Path | None:
        cleaned = unquote(raw_id or "")
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or "\x00" in cleaned:
            return None
        mapping = self.discover_jobs()
        target = mapping.get(cleaned)
        if target is None:
            return None
        if self.single_job is not None and target == self.single_job:
            return target
        if self.jobs_root is not None and target.is_relative_to(self.jobs_root):
            return target
        return None


class StudioWorkbenchHandler(BaseHTTPRequestHandler):
    server: StudioWorkbenchServer

    def log_message(self, fmt: str, *args: Any) -> None:
        # 保持默认静默输出，避免污染测试 stdout/stderr
        return

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'",
        )

    def _send_json(self, status: int, payload: Any) -> None:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, filename: str, content_type: str) -> None:
        target = (UI_DIR / filename).resolve()
        if not target.is_relative_to(UI_DIR.resolve()) or not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "static asset not found"})
            return
        raw = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_POST_BYTES:
            raise ValueError(f"请求体大小非法 ({length} bytes)")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _serve_current_media(self, job: Path, *, head_only: bool = False) -> None:
        """只读流式输出严格绑定当前计划与 SHA256 的本机候选成片，支持 Range 精确拖动（N87）。"""
        with contextlib.ExitStack() as handles:
            self._serve_bound_media(job,handles,head_only=head_only)

    def _serve_bound_media(self, job: Path, handles, *, head_only: bool) -> None:
        manifest = vd.read(job / "job_manifest.json")
        plan_path = job / p0.PLAN_NAME
        plan_hash = p0.sha256_json(vd.read(plan_path)) if plan_path.is_file() else None
        fh = None
        def open_candidate(path):
            nonlocal fh
            fh = handles.enter_context(path.open("rb"))
            return fh
        # A Range request is independent of any previous snapshot. Never serve
        # REVIEW as a substitute for a damaged or partially committed FINAL.
        delivery = {}
        frozen = vd.freeze_started(job, manifest, p0.load_state(job))
        if frozen:
            delivery = vd.Director(job, read_only=True).delivery_manifest(verify_sealed_receipt_only=True)
        meta, media_path = exporter.resolve_current_candidate_media(job, manifest, delivery, plan_hash, open_stream=open_candidate)
        if not meta.get("playable") or media_path is None:
            status = HTTPStatus.CONFLICT if meta.get("mode") in {"STALE_CANDIDATE_BLOCKED", "CANDIDATE_HASH_MISMATCH", "CANDIDATE_BINDING_MISSING", "FINAL_FREEZE_BLOCKED"} else HTTPStatus.NOT_FOUND
            self._send_json(status, {"error": meta.get("mode"), "reason": meta.get("reason"), "media_playback": meta})
            return

        versions = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get("v")
        if versions is not None and versions != parse_qs(urlsplit(meta["url"]).query)["v"]:
            self._send_json(HTTPStatus.CONFLICT, {"error": "STALE_PLAYBACK_VERSION"})
            return
        live = vd.read(job / "job_manifest.json")
        if (vd.freeze_started(job, live, p0.load_state(job)) != frozen
                or any(live.get(key)!=manifest.get(key) for key in ("state","review","freeze","freeze_delivery","approval"))
                or not plan_path.is_file() or p0.sha256_json(vd.read(plan_path)) != plan_hash):
            self._send_json(HTTPStatus.CONFLICT, {"error":"STALE_PLAYBACK_VERSION"})
            return
        if fh is None:
            raise WorkbenchConfigError("Missing verified candidate stream")
        total_size = os.fstat(fh.fileno()).st_size
        ext = media_path.suffix.lower()
        ctype = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}.get(ext, "application/octet-stream")
        range_hdr = self.headers.get("Range")
        start = 0
        end = total_size - 1
        status = HTTPStatus.OK
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            parts = spec.split("-", 1)
            try:
                if parts[0] == "":
                    suffix = int(parts[1])
                    start = max(0, total_size - suffix)
                    end = total_size - 1
                else:
                    start = int(parts[0])
                    end = int(parts[1]) if len(parts) > 1 and parts[1] else (total_size - 1)
            except ValueError:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self._send_security_headers()
                self.send_header("Content-Range", f"bytes */{total_size}")
                self.end_headers()
                return
            if start < 0 or start >= total_size or end < start:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self._send_security_headers()
                self.send_header("Content-Range", f"bytes */{total_size}")
                self.end_headers()
                return
            end = min(end, total_size - 1)
            status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Candidate-SHA256", str(meta.get("sha256") or ""))
        self.send_header("X-Plan-Hash", str(meta.get("plan_hash") or ""))
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        self.end_headers()
        if head_only:
            return
        fh.seek(start)
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(256 * 1024, remaining))
            if not chunk:
                break
            self.wfile.write(chunk)
            remaining -= len(chunk)

    def do_HEAD(self) -> None:
        path = urlsplit(self.path).path
        parts = [p for p in path.split("/") if p]
        if len(parts) == 5 and parts[0] == "api" and parts[1] == "jobs" and parts[3] == "media" and parts[4] == "current":
            job = self.server.resolve_safe_job(parts[2])
            if job is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "JOB_NOT_FOUND_OR_OUT_OF_SCOPE"})
                return
            self._serve_current_media(job, head_only=True)
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self._send_security_headers()
        self.end_headers()

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path in {"/", "/index.html"}:
            self._send_static("index.html", "text/html; charset=utf-8")
            return
        if path == "/styles.css":
            self._send_static("styles.css", "text/css; charset=utf-8")
            return
        if path == "/app.js":
            self._send_static("app.js", "application/javascript; charset=utf-8")
            return
        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {
                "ok": True,
                "mode": "CONTROLLED_PATCH" if self.server.allow_patch else "READ_ONLY",
                "allow_patch": self.server.allow_patch,
                "csrf_token": self.server.csrf_token if self.server.allow_patch else None,
                "jobs_root": str(self.server.jobs_root) if self.server.jobs_root else None,
                "single_job": str(self.server.single_job) if self.server.single_job else None,
                "human_approval_via_ui_allowed": False,
                "media_execution_via_ui_allowed": False,
            })
            return
        if path == "/api/jobs":
            items = []
            for jid, jpath in self.server.discover_jobs().items():
                try:
                    m = vd.read(jpath / "job_manifest.json")
                    diag = p0.diagnose_project(jpath)
                    items.append({
                        "job_id": jid,
                        "state": m.get("state"),
                        "source_url": m.get("source_url", ""),
                        "health": diag["health"],
                        "dirty_scopes": diag["dirty_scopes"],
                        "plan_revision": diag["plan_revision"],
                        "test_only": bool(m.get("test_only")),
                    })
                except Exception as exc:
                    items.append({"job_id": jid, "state": "UNREADABLE", "health": "CORRUPT", "error": str(exc)})
            self._send_json(HTTPStatus.OK, {"jobs": items})
            return

        parts = [p for p in path.split("/") if p]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs" and parts[3] == "snapshot":
            job = self.server.resolve_safe_job(parts[2])
            if job is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "JOB_NOT_FOUND_OR_OUT_OF_SCOPE"})
                return
            try:
                snap = exporter.build_job_snapshot(job, allow_patch=self.server.allow_patch)
                if self.server.playback_record is not None and job == self.server.single_job:
                    attach_playback_feedback(snap, job, self.server.playback_record, self.server.playback_sha256)
                self._send_json(HTTPStatus.OK, snap)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs" and parts[3] == "diff":
            job = self.server.resolve_safe_job(parts[2])
            if job is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "JOB_NOT_FOUND_OR_OUT_OF_SCOPE"})
                return
            try:
                snap = exporter.build_job_snapshot(job, allow_patch=self.server.allow_patch)
                self._send_json(HTTPStatus.OK, {
                    "job_id": snap["job_id"],
                    "plan_revision": snap["delivery"].get("plan_revision"),
                    "plan_hash": snap["delivery"].get("plan_hash"),
                    "count": len(snap["revision_diffs"]),
                    "diffs": snap["revision_diffs"],
                })
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if len(parts) == 5 and parts[0] == "api" and parts[1] == "jobs" and parts[3] == "media" and parts[4] == "current":
            job = self.server.resolve_safe_job(parts[2])
            if job is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "JOB_NOT_FOUND_OR_OUT_OF_SCOPE"})
                return
            try:
                self._serve_current_media(job, head_only=False)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs" and parts[3] == "comments":
            job = self.server.resolve_safe_job(parts[2])
            if job is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "JOB_NOT_FOUND_OR_OUT_OF_SCOPE"})
                return
            try:
                plan_path = job / p0.PLAN_NAME
                plan_hash = p0.sha256_json(vd.read(plan_path)) if plan_path.is_file() else None
                comments = exporter.load_review_comments(job, plan_hash)
                self._send_json(HTTPStatus.OK, {"job_id": parts[2], "plan_hash": plan_hash, "comments": comments})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs" and parts[3] == "export.html":
            job = self.server.resolve_safe_job(parts[2])
            if job is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "JOB_NOT_FOUND_OR_OUT_OF_SCOPE"})
                return
            try:
                html = exporter.render_static_workbench_html(job).encode("utf-8")
                safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", job.name).strip("._") or "job"
                self.send_response(HTTPStatus.OK)
                self._send_security_headers()
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{safe_name}-review-workbench.html"')
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "endpoint not found"})

    def _require_controlled_mutation(self, body: dict[str, Any]) -> str | None:
        if not self.server.allow_patch:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "WORKBENCH_READ_ONLY: 当前工作台处于只读模式，禁止通过界面写入"})
            return None
        if self.headers.get("X-Studio-Token") != self.server.csrf_token:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "CSRF_TOKEN_INVALID: 缺少或无效的 X-Studio-Token"})
            return None
        expected = body.get("expected_plan_hash")
        if not expected:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "EXPECTED_PLAN_HASH_REQUIRED: 受控操作必须提供 expected_plan_hash 防跨版本错绑"})
            return None
        return str(expected)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        parts = [p for p in path.split("/") if p]
        if len(parts) not in {4, 6} or parts[0] != "api" or parts[1] != "jobs":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "endpoint not found"})
            return
        job = self.server.resolve_safe_job(parts[2])
        if job is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "JOB_NOT_FOUND_OR_OUT_OF_SCOPE"})
            return
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        # N88: /api/jobs/<id>/comments/<cid>/(apply|revert)
        if len(parts) == 6 and parts[3] == "comments" and parts[5] in {"apply", "revert"}:
            expected = self._require_controlled_mutation(body)
            if expected is None:
                return
            cid = unquote(parts[4])
            try:
                with self.server.job_lock(job):
                    if parts[5] == "apply":
                        res = exporter.apply_review_comment(job, cid, expected_plan_hash=expected)
                    else:
                        res = exporter.revert_review_comment(job, cid, expected_plan_hash=expected)
                    snap = exporter.build_job_snapshot(job, allow_patch=True)
                self._send_json(HTTPStatus.OK, {**res, "snapshot": snap})
            except Exception as exc:
                self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
            return

        if len(parts) != 4:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "endpoint not found"})
            return
        action = parts[3]

        if action == "comments":
            expected = self._require_controlled_mutation(body)
            if expected is None:
                return
            try:
                with self.server.job_lock(job):
                    entry = exporter.record_review_comment(job, body)
                    snap = exporter.build_job_snapshot(job, allow_patch=True)
                self._send_json(HTTPStatus.OK, {"ok": True, "comment": entry, "snapshot": snap})
            except Exception as exc:
                self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
            return

        if action == "subtitle-reflow":
            text = str(body.get("text", ""))
            try:
                max_units = float(body.get("max_units_per_line", 18.0))
                max_lines = int(body.get("max_lines", 2))
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"INVALID_REFLOW_PARAMS: {exc}"})
                return
            if not math.isfinite(max_units) or not (4.0 <= max_units <= 120.0) or not (1 <= max_lines <= 10):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_REFLOW_PARAMS: max_units_per_line 须在 [4,120]，max_lines 须在 [1,10]"})
                return
            self._send_json(HTTPStatus.OK, subtitle_guard.reflow_subtitle_text(
                text, max_units_per_line=max_units, max_lines=max_lines
            ))
            return

        if action == "patch-dry-run":
            res = exporter.dry_run_patch(job, body.get("patch", body))
            self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.UNPROCESSABLE_ENTITY, res)
            return

        if action == "verify-approval":
            try:
                d = vd.Director(job, read_only=True)
                res = d.verify_approval_candidate(body.get("approval", body), user_text=body.get("user_text"),
                                                  verify_sealed_receipt_only=True)
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"eligible": False, "error": str(exc)})
            return

        if action == "patch-apply":
            if not self.server.allow_patch:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "WORKBENCH_READ_ONLY: 当前工作台处于只读模式，禁止通过界面写入"})
                return
            if self.headers.get("X-Studio-Token") != self.server.csrf_token:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "CSRF_TOKEN_INVALID: 缺少或无效的 X-Studio-Token"})
                return
            patch_obj = body.get("patch", body)
            if not isinstance(patch_obj, dict) or not patch_obj.get("expected_plan_hash"):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "EXPECTED_PLAN_HASH_REQUIRED: 受控提交必须提供 expected_plan_hash 防并发覆盖"})
                return
            try:
                with self.server.job_lock(job):
                    d = vd.Director(job)
                    result = d.patch(
                        patch_obj,
                        expected_plan_hash=str(patch_obj["expected_plan_hash"]),
                        idempotency_key=patch_obj.get("idempotency_key"),
                    )
                    snap = exporter.build_job_snapshot(job, allow_patch=True)
                self._send_json(HTTPStatus.OK, {"ok": True, "result": result, "snapshot": snap})
            except Exception as exc:
                self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unsupported action: {action}"})


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Video Director 本地可视化审片与导演工作台（强制回环、默认只读）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--jobs-root", help="允许浏览的 Director Jobs 根目录")
    parser.add_argument("--job", help="单个 Director Job 目录")
    parser.add_argument("--playback-record", type=Path, help="只读单任务的本机试剪反馈文件")
    parser.add_argument("--playback-sha256", help="从已核实的看听记录取得的固定摘要")
    parser.add_argument("--allow-patch", action="store_true", help="显式开启受控补丁提交（仍强制令牌、版本哈希与冻结/受管拦截）")
    args = parser.parse_args()

    srv = StudioWorkbenchServer(
        args.host,
        args.port,
        jobs_root=Path(args.jobs_root) if args.jobs_root else None,
        single_job=Path(args.job) if args.job else None,
        allow_patch=args.allow_patch,
        playback_record=args.playback_record,
        playback_sha256=args.playback_sha256,
    )
    bound_host, bound_port = srv.server_address[:2]
    print(json.dumps({
        "url": f"http://{bound_host}:{bound_port}/",
        "mode": "CONTROLLED_PATCH" if args.allow_patch else "READ_ONLY",
        "jobs": sorted(srv.discover_jobs()),
    }, ensure_ascii=False), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
