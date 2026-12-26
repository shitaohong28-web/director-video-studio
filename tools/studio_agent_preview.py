"""Operator-only issuance and one-shot, local interview preview execution.

The MCP client has no shell or filesystem access to this private directory.
A client with arbitrary local execution could act as the account holder, so a
permit is a capability for a constrained tool client, not proof of identity.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

import studio_agent as bridge
from studio_agent import Refused, TOOLS, _decode, _directory, _encode, _invalid, _plain, _read, _transcript

LOCAL = TOOLS / "studio_local.py"
CODE = TOOLS.parent
PERMIT_LIMIT = 64 * 1024
OPTION = {"A": "OPT_A_CHRONO_ARC", "B": "OPT_B_TENSION_REORDER"}


def _local(raw, *, directory=False, optional=False):
    """Check every existing component before any resolution or opening."""
    path = Path(raw)
    if (not path.is_absolute() or path.anchor.startswith(("\\\\", "//")) or ".." in path.parts
            or any(":" in p or p.endswith((" ", ".")) for p in path.parts[1:])):
        _invalid()
    if os.name == "nt":
        import ctypes
        # A mapped network share can look like a local drive letter.
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            _invalid()
    try:
        for parent in reversed(path.parents):
            _plain(parent, directory=True)
        _plain(path, directory=directory)
        if path.resolve(strict=True) != path:
            _invalid()
    except FileNotFoundError:
        if not optional:
            raise
    return path


def _sha(path):
    before = _plain(path)
    if not before.st_size:
        _invalid()
    with path.open("rb") as stream:
        now = os.fstat(stream.fileno())
        if not os.path.samestat(before, now) or now.st_nlink != 1:
            _invalid()
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            _invalid()
    return digest


def _identity(config, media, transcript):
    config, media = _local(config), _local(media)
    data = _read(config, 2 * 1024 * 1024)
    doc = _decode(data)
    python = _local(doc["python"])
    if (_local(doc["code_root"], directory=True) != CODE or python != Path(sys.executable).resolve()
            or config.is_relative_to(CODE) or media.is_relative_to(CODE) or media == config
            or any(os.path.lexists(p / ".git") for p in config.parents)):
        _invalid()
    for name in ("director_jobs", "reviewer_jobs", "production_root"):
        if name in doc:
            _local(doc[name], directory=True, optional=True)
    for name in ("heavy_lock", "source_registry"):
        if doc.get(name):
            _local(doc[name], optional=True)
    for name in ("project_history_roots", "legacy_output_roots"):
        for path in doc.get(name, []):
            _local(path, directory=True, optional=True)
    runtime = _local(doc["installed_runtime"], directory=True)
    manifest = _local(runtime / "installed-tools.json")
    for exe in ("ffmpeg.exe", "ffprobe.exe"):
        _local(runtime / "ffmpeg" / exe)
    from studio_environment import runtime_layout
    _, issues = runtime_layout(doc, preview=True, verify_files=True)
    if issues:
        _invalid()
    # studio_local verifies the runtime manifest against the actual binaries
    # before granting access. Here we also bind the operator's chosen manifest.
    from export_studio import FILES
    # Include transitive workflow code, not just the top-level dispatch scripts.
    entries = [CODE / rel for rel in sorted(FILES)
               if rel.endswith(".py") and not Path(rel).name.startswith("test_")]
    return {
        "config": hashlib.sha256(data).hexdigest(), "media": _sha(media),
        "transcript": hashlib.sha256(transcript).hexdigest(),
        "python": _sha(python), "runtime_manifest": _sha(manifest),
        "entries": {p.relative_to(CODE).as_posix(): _sha(_local(p)) for p in entries},
    }


def _exclusive(path, raw):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _signature(folder, raw):
    key = _read(folder / "issuer.key", 32)
    if len(key) != 32:
        _invalid()
    return hmac.digest(key, raw, "sha256").hex()


class _PermitParser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused("INVALID_PERMIT_ARGUMENTS", "请用 permit --help 核对个人授权参数。")


def issue_cli(argv):
    """This entry is absent from both tool catalogs and from dispatch()."""
    parser = _PermitParser(prog="studio_agent.py permit", allow_abbrev=False,
                           description="由操作者在独立终端签发一次本机原文字幕试剪许可。")
    parser.add_argument("--workspace", type=Path, default=Path.home() / ".video-director-workspace" / "agents")
    parser.add_argument("--config", type=Path, help="默认使用工作区上一级的 preview.json")
    parser.add_argument("--media", type=Path, required=True, help="已获本人授权的本地普通媒体文件")
    parser.add_argument("--transcript", required=True, help="相对 inbox 的带时间码转录文件")
    parser.add_argument("--option", required=True, choices=("A", "B"))
    parser.add_argument("--target-duration-sec", type=float, required=True)
    parser.add_argument("--subject", default="本地访谈")
    parser.add_argument("--topic", default="访谈剪辑")
    parser.add_argument("--rights-basis", required=True, help="本人有权本地试剪的依据，请勿填入密钥")
    parser.add_argument("--timebase-evidence", required=True, help="已核对转录与选定原片共用时间轴的依据")
    try:
        args = parser.parse_args(argv)
        plan = {key: getattr(args, key) for key in ("transcript", "option", "target_duration_sec", "subject", "topic")}
        bridge._validate("studio_plan", plan)
        for value in (args.rights_basis, args.timebase_evidence):
            if not value.isprintable() or not value.strip() or len(value) > 512:
                raise Refused("INVALID_EVIDENCE", "请填写简明的试剪授权与时间轴核对依据。")
        root = bridge._workspace(args.workspace)
        _, raw = _transcript(root, plan["transcript"])
        config = (args.config or root.parent / "preview.json").absolute()
        media = args.media.absolute()
        if media == root / "inbox" / plan["transcript"] or media.is_relative_to(root / ".permits"):
            _invalid()
        doc = {
            "version": 1, "nonce": secrets.token_hex(32), "workspace": str(root),
            "config": str(config), "media": str(media), "plan": plan,
            "rights_basis": args.rights_basis, "timebase_evidence": args.timebase_evidence,
            "identity": _identity(config, media, raw),
        }
        payload = _encode(doc).encode("utf-8")
        if len(payload) > PERMIT_LIMIT:
            _invalid()
        folder = bridge._workspace(root, create=True) / ".permits"
        _directory(folder, create=True)
        for file, content in (("issuer.key", secrets.token_bytes(32)), ("preview.lock", b"0")):
            try:
                _exclusive(folder / file, content)
            except FileExistsError:
                _plain(folder / file)
        permit = _signature(folder, payload)
        _exclusive(folder / (permit + ".json"), payload)
        return {"status": "PERMIT_READY", "permit_id": permit, "single_use": True}
    except Refused as error:
        return error.result
    except Exception:
        return {"error": "PERMIT_REFUSED", "message": "请检查本地原片、私有配置、当前工作室与 Python 路径，并排除链接。"}


@contextmanager
def _serial(folder):
    # The OS releases this lock even on a crash. The separate, durable used
    # marker deliberately survives a crash or workflow error.
    path = folder / "preview.lock"
    before = _plain(path)
    with path.open("r+b") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            _invalid()
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused("PREVIEW_BUSY", "本工作区正在试剪，本次未使用许可。") from None
        yield


def _claim(folder, permit, root):
    if not re.fullmatch(bridge.PERMIT_PATTERN, permit):
        _invalid()
    payload = _read(folder / (permit + ".json"), PERMIT_LIMIT)
    if not hmac.compare_digest(_signature(folder, payload), permit):
        _invalid()
    doc = _decode(payload)
    if doc["version"] != 1 or doc["workspace"] != str(root):
        _invalid()
    bridge._validate("studio_plan", doc["plan"])
    run_id = secrets.token_hex(10)
    try:
        _exclusive(folder / (permit + ".used"), run_id.encode("ascii"))
    except FileExistsError:
        raise Refused("PERMIT_USED", "这份试剪许可已使用。需要重新试剪时，请由本人另行授权。") from None
    return doc, run_id


def _check_inputs(root, doc):
    try:
        suffix, transcript = _transcript(root, doc["plan"]["transcript"])
        if _identity(doc["config"], doc["media"], transcript) != doc["identity"]:
            _invalid()
        return suffix, transcript
    except Exception:
        raise Refused("PERMIT_CHANGED", "配置、工作室、原片或转录不再匹配。此许可已失效，请本人重新核对。") from None


def _execute(script, args, run):
    env = {key: value for key, value in os.environ.items() if key.upper() in {"SYSTEMROOT", "WINDIR"}}
    env.update({key: str(run) for key in ("USERPROFILE", "HOME", "TEMP", "TMP", "TMPDIR")})
    # CreateProcessW with an AppContainer security descriptor needs per-user
    # application-data locations on Windows (ERROR_ENVVAR_NOT_FOUND otherwise).
    # Use the run's private locations, never the operator's real profile.
    for name, folder in (("LOCALAPPDATA", "Local"), ("APPDATA", "Roaming")):
        location = run / folder
        _directory(location, create=True)
        env[name] = str(location)
    env["PATH"] = str(Path(env.get("SYSTEMROOT", os.environ.get("WINDIR", ""))) / "System32")
    # Keep inherited profile and runtime overrides out of both processes.
    # The launcher owns its 600 second worker ceiling and must finish revoking
    # ACLs, so never kill the outer local process mid-cleanup.
    proc = subprocess.run(
        [sys.executable, "-B", "-E", "-s", "-X", "utf8", str(script), *args],
        cwd=TOOLS, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=180 if script == bridge.QUICKSTART else None, check=False)
    if not 0 < len(proc.stdout) <= 2 * 1024 * 1024:
        _invalid()
    return proc.returncode, _decode(proc.stdout)


def _import(root, run, out, doc, source):
    suffix, raw = source
    plan = doc["plan"]
    snapshot = run / ("source" + suffix)
    _exclusive(snapshot, raw)
    command = ["import-interview", "--config", doc["config"], "--media", doc["media"],
               "--transcript", str(snapshot), "--out", str(out), "--option", plan["option"],
               "--target-duration", str(plan["target_duration_sec"]),
               "--subject=" + plan["subject"], "--topic=" + plan["topic"]]
    code, result = _execute(bridge.QUICKSTART, command, run)
    if (code != 0 or result["status"] != "IMPORTED_READY_FOR_PLANNING"
            or result["media_sha256"] != doc["identity"]["media"]
            or result["transcript_sha256"] != doc["identity"]["transcript"]
            or result["timing_basis"] != "transcript" or result["can_prepare_media_draft"] is not True
            or result["structure"]["status"] != "PROPOSALS_READY"
            or result["structure"]["selected_option_id"] != OPTION[plan["option"]]):
        _invalid()
    _plain(out, directory=True)
    brief = _decode(_read(out / "edit_brief.json", bridge.MAX_REPORT))
    if (brief["target_duration_sec"] != plan["target_duration_sec"]
            or brief["selected_option_id"] != OPTION[plan["option"]]):
        _invalid()


def _verify(root, run, out, doc, receipt):
    proof = receipt["preflight"]["proof"]
    token = receipt["launch"]["suspended_token"]
    if (receipt["status"] != "PASS" or receipt["mode"] != "ZERO_CAPABILITY_COMMAND"
            or receipt["acl_cleanup"] != "REVOKED" or receipt["launch"]["exit_code"] != 0
            or token["is_appcontainer"] is not True or token["capability_sids"] != []
            or proof["status"] != "PASS" or proof["child"]["status"] != "PASS"
            or proof["parent_receipt"]["zero_payload_tcp_probe_error"] != 10013
            or proof["child"]["receipt"]["zero_payload_tcp_probe_error"] != 10013):
        _invalid()
    result = receipt["result"]
    preview = result["material_preview"]
    digest = doc["identity"]["media"]
    option = doc["plan"]["option"]
    if (result["status"] != "DRAFT_ONLY" or result["media_rendered"] is not True
            or result["final"] is not False or result["human_approval"] is not False
            or result["review_master_rendered"] is not False or result["source_sha256"] != digest
            or result["selected_option_id"] != OPTION[option] or result["transcript_cache"] != "HIT"
            or type(preview["frames"]) is not int or preview["frames"] < 1):
        _invalid()
    target = out / "material-preview"
    _local(target, directory=True)
    files = {"draft": out / "draft_plan.json", "compare_html": out / "compare.html",
             "video": target / "preview.mp4", "subtitles": target / "preview.srt",
             "review_html": target / "review.html", "report": target / "report.json"}
    if result["draft"] != str(files["draft"]) or preview["report"] != str(files["report"]):
        _invalid()
    report = _decode(_read(files["report"], bridge.MAX_REPORT))
    draft = _decode(_read(files["draft"], bridge.MAX_REPORT))
    if (draft["source_hash"] != digest or draft["draft_provenance"]["material_preview_only"] is not True
            or draft["structural_options"]["selected_option_id"] != OPTION[option]
            or report["measurements"]["subtitle_mode"] != "burned"):
        _invalid()
    for data in (report, preview):
        if (data["kind"] != "material_preview" or data["status"] != "HUMAN_REVIEW_REQUIRED"
                or data["human_approval"] is not False or data["final"] is not False
                or data["source_sha256"] != digest
                or any(data[key] != str(files[key]) for key in ("video", "subtitles", "review_html"))):
            _invalid()
    for key, field in (("draft", "draft_sha256"), ("video", "video_sha256"),
                       ("subtitles", "srt_sha256"), ("review_html", "review_html_sha256")):
        if report[field] != preview[field] or _sha(files[key]) != report[field]:
            _invalid()
    if not _plain(files["compare_html"]).st_size:
        _invalid()
    return {
        **bridge.GATES, "status": "DRAFT_ONLY", "acl_cleanup": "REVOKED", "media_rendered": True,
        "human_approval": False, "review_master_rendered": False, "final": False,
        "selected_option": option, "frames": preview["frames"], "subtitle_mode": "burned",
        "run_id": run.name, "run_dir": run.relative_to(root).as_posix(),
        "outputs": {name: path.relative_to(root).as_posix() for name, path in files.items()},
    }


def _produce(root, doc, run_id):
    source = _check_inputs(root, doc)
    run = root / "runs" / run_id
    out = run / "preview"
    try:
        _plain(root / "runs", directory=True)
        run.mkdir(mode=0o700)
        _import(root, run, out, doc, source)
    except Exception:
        raise Refused("PREVIEW_IMPORT_FAILED", "许可已使用。请核对完整时间码、原片匹配、选题与双方案生成条件。") from None
    _check_inputs(root, doc)
    command = ["--config", doc["config"], "--output-root", str(out), "--media", doc["media"],
               "interview-draft", "--rights-basis=" + doc["rights_basis"],
               "--timebase-evidence=" + doc["timebase_evidence"], "--preview"]
    try:
        code, receipt = _execute(LOCAL, command, run)
        if receipt.get("acl_cleanup") not in ("REVOKED", "NO_GRANTS"):
            _invalid()
    except Exception:
        raise Refused("ACL_UNVERIFIED", "未确认本机权限回收，请先在本机检查隔离启动记录。许可已使用。") from None
    if code and receipt.get("status") == "PREFLIGHT_BLOCKED" and receipt["acl_cleanup"] == "NO_GRANTS":
        raise Refused("PREFLIGHT_BLOCKED", "隔离启动前已停止，未新增访问权限。请检查安装、可用空间与媒体路径。许可已使用。")
    try:
        if code != 0:
            _invalid()
        return _verify(root, run, out, doc, receipt)
    except Exception:
        raise Refused("PREVIEW_NOT_VERIFIED", "本机试剪、隔离或产物核对未通过。许可已使用，请本人检查任务。") from None


def preview(root, permit):
    """The only model-facing media operation. No caller-supplied paths."""
    try:
        folder = root / ".permits"
        _plain(folder, directory=True)
        with _serial(folder):
            doc, run_id = _claim(folder, permit, root)
            return _produce(root, doc, run_id)
    except Refused:
        raise
    except Exception:
        raise Refused("PERMIT_UNAVAILABLE", "找不到有效的一次性试剪许可，请由本人在独立终端核对。") from None
