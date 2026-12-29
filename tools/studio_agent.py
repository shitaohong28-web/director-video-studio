"""Offline, allowlisted Director tools over MCP stdio or local function calls.

The launcher owns the workspace. Clients can name a transcript in inbox/,
an opaque run ID or an operator-issued, single-use local preview permit.
No service credentials, approval, finalization or publishing operations.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import ntpath
from pathlib import Path, PureWindowsPath
import re
import secrets
import stat
import subprocess
import sys

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
QUICKSTART = TOOLS / "studio_quickstart.py"
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_REQUEST = 64 * 1024
MAX_TRANSCRIPT = 1024 * 1024
MAX_SEGMENTS = 4096
MAX_REPORT = 32 * 1024 * 1024
RUN_PATTERN = "^[0-9a-f]{20}$"
PERMIT_PATTERN = "^[0-9a-f]{64}$"
GATES = {
    "offline_only": True, "media_rendered": False, "native_reviewer": "NOT_RUN",
    "human_review_required": True, "final_master_generated": False,
}
OPTION = {"type": "string", "enum": ["A", "B"], "description": "A 顺叙或 B 重组，仅选草案。"}
TEXT = {"type": "string", "minLength": 1, "maxLength": 160}


def _tool(name, description, properties, *required):
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": description, "inputSchema": schema}


CATALOG = [
    _tool("studio_status", "只读检查本地文本策划入口与工作区，不列出文件或读取个人配置。", {}),
    _tool("studio_demo", "用自带虚构访谈新建离线双方案、自动初检和工作台，不处理媒体。", {"option": OPTION}),
    _tool("studio_plan", "用用户明确指定的本地转录生成 A/B 访谈方案与文本连贯性审查。无时间码仅做文本分析。", {
        "transcript": {"type": "string", "minLength": 1, "maxLength": 240,
                       "description": "相对 inbox/ 的 UTF-8 .srt、.txt 或 .json 文件名，最多 1 MiB、4096 段。"},
        "target_duration_sec": {"type": "number", "minimum": 1, "maximum": 86400,
                                "description": "期望保留的原声秒数。"},
        "subject": {**TEXT, "description": "可选的人物或主题对象。"},
        "topic": {**TEXT, "description": "可选的剪辑主题。"},
        "option": OPTION,
    }, "transcript"),
    _tool("studio_summary", "只读复查演示、文字方案或已验证试剪的摘要。不会重做试剪或回传原文。同一连接完成检查后另存本地调用回执。", {
        "run_id": {"type": "string", "pattern": RUN_PATTERN, "description": "前次 demo、plan 或 preview 返回的 run_id。"}
    }, "run_id"),
    _tool("studio_preview", "仅凭本人在本机窗口或独立终端签发的一次性许可试剪。先查 studio_status，成功后用 studio_summary 复查。请勿代签、重试或发布。", {
        "permit_id": {"type": "string", "pattern": PERMIT_PATTERN, "description": "操作者明确提供的单次试剪许可。"}
    }, "permit_id"),
]
SCHEMAS = {item["name"]: item["inputSchema"] for item in CATALOG}


def function_tools():
    """Chat Completions function definitions. No HTTP client or provider SDK."""
    return [{"type": "function", "function": {
        "name": item["name"], "description": item["description"], "parameters": item["inputSchema"]
    }} for item in CATALOG]


class Refused(Exception):
    """Only explicitly authored messages may cross the stdio boundary."""

    def __init__(self, code, message):
        self.result = {"error": code, "message": message}
        super().__init__(code)


def _invalid(*_):
    raise ValueError("invalid data")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        _invalid()
    return obj


def _decode(raw):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique, parse_constant=_invalid)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _validate(name, args):
    if not isinstance(name, str) or name not in SCHEMAS:
        raise Refused("UNKNOWN_TOOL", "只能调用 tools 列出的工具。")
    schema = SCHEMAS[name]
    props = schema["properties"]
    if (not isinstance(args, dict) or args.keys() - props.keys()
            or set(schema.get("required", [])) - args.keys()):
        raise Refused("INVALID_ARGUMENTS", "参数须为 JSON 对象，请检查必填字段并移除额外字段。")
    for key, value in args.items():
        spec = props[key]
        if spec["type"] == "number":
            valid = type(value) in (int, float) and spec["minimum"] <= value <= spec["maximum"]
        else:
            valid = (isinstance(value, str) and value.strip() and value.isprintable()
                     and spec.get("minLength", 1) <= len(value) <= spec.get("maxLength", 240)
                     and ("enum" not in spec or value in spec["enum"])
                     and ("pattern" not in spec or re.fullmatch(spec["pattern"], value)))
        if not valid:
            raise Refused("INVALID_ARGUMENTS", f"请检查 {key} 的类型、长度和取值范围。")


def _plain(path, *, directory=False):
    info = path.lstat()
    ordinary = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not ordinary):
        _invalid()
    return info


def _directory(path, *, create=False):
    try:
        _plain(path, directory=True)
    except FileNotFoundError:
        if not create:
            return False
        path.mkdir(mode=0o700, exist_ok=True)
        _plain(path, directory=True)
    return True


def _workspace(path, *, create=False):
    # Do not resolve links first. Walk from the local filesystem root, and
    # reject a symlink, junction or other reparse point at any existing level.
    try:
        root = Path(os.path.abspath(path))
        if (root == root.parent or root.anchor.startswith(("\\\\", "//"))
                or os.pathsep in str(root) or root.is_relative_to(TOOLS.parent)):
            _invalid()
        if sys.platform == "darwin":
            from studio_mac_runtime import require_local_volume
            require_local_volume(root)
        for parent in [*reversed(root.parents), root]:
            if not _directory(parent, create=create):
                break
            if os.path.lexists(parent / ".git"):
                _invalid()
        for sub in ("inbox", "runs"):
            _directory(root / sub, create=create)
        return root
    except (OSError, ValueError):
        raise Refused("UNSAFE_WORKSPACE", "请在源码和 Git 外指定个人可写的本地普通目录，避免链接和路径列表分隔符。") from None


def _read(path, limit):
    # Check the opened object too, then work only with bounded bytes.
    before = _plain(path)
    if not 0 < before.st_size <= limit:
        _invalid()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        current = os.fstat(stream.fileno())
        if current.st_nlink != 1 or not os.path.samestat(before, current):
            _invalid()
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        if len(raw) != before.st_size or before.st_mtime_ns != after.st_mtime_ns:
            _invalid()
        return raw


def _validate_transcript_bytes(raw, suffix):
    """Apply the same bounded checks before storing and before opening an inbox copy."""
    try:
        if not 0 < len(raw) <= MAX_TRANSCRIPT or suffix not in (".txt", ".srt", ".json"):
            _invalid()
        text = raw.decode("utf-8-sig")
        if not text.strip() or any(ord(c) < 32 and c not in "\t\r\n" for c in text):
            _invalid()
        if suffix == ".json":
            obj = _decode(raw)
            data = obj.get("transcript", obj) if isinstance(obj, dict) else obj
            rows = data.get("segments") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                _invalid()
            count = len(rows)
        elif suffix == ".srt":
            count = text.count("-->")
        else:
            count = sum(bool(row.strip()) for row in text.splitlines())
        if not 0 < count <= MAX_SEGMENTS:
            _invalid()
    except (ValueError, RecursionError, Refused):
        raise Refused("INVALID_TRANSCRIPT", "请检查 UTF-8 编码、转录格式、时间码和片段数。") from None


def _transcript(root, name):
    try:
        parts = name.replace("\\", "/").split("/")
        # Use the same narrow path language on all hosts, including Windows
        # device names, UNC paths, drive-relative names and alternate streams.
        if name.startswith("~") or any(
                not s or s != s.strip() or s.endswith(".") or (ntpath.isreserved(s) if hasattr(ntpath, 'isreserved') else PureWindowsPath(s).is_reserved())
                or re.search(r'[:*?"<>|]', s) for s in parts):
            _invalid()
        path = root / "inbox"
        for part in parts[:-1]:
            path /= part
            _plain(path, directory=True)
        path /= parts[-1]
        suffix = path.suffix.lower()
        if suffix not in (".txt", ".srt", ".json"):
            _invalid()
        raw = _read(path, MAX_TRANSCRIPT)
        _validate_transcript_bytes(raw, suffix)
        return suffix, raw
    except (OSError, ValueError, RecursionError):
        raise Refused("INVALID_TRANSCRIPT", "请指定 inbox 内普通 UTF-8 转录文件，限 1 MiB、4096 段，禁止绝对路径、越界和链接。") from None


def _run(root, args, source):
    run_id = secrets.token_hex(10)
    run = root / "runs" / run_id
    run.mkdir(mode=0o700)  # Exclusive. Never enter, overwrite or clean up an old job.
    out = run / "studio"
    if source is None:
        option = "OPT_B_TENSION" if args.get("option") == "B" else "OPT_A_CHRONO"
        command = ["demo", "--option", option]
    else:
        suffix, raw = source
        # Quickstart hashes and reopens its input. Snapshot the already verified
        # bytes so later changes to an inbox file cannot redirect that import.
        snapshot = run / ("source" + suffix)
        with snapshot.open("xb") as stream:
            stream.write(raw)
        command = ["import-interview", "--transcript", str(snapshot),
                   "--subject=" + args.get("subject", "本地访谈"),
                   "--topic=" + args.get("topic", "访谈剪辑")]
        if "target_duration_sec" in args:
            command += ["--target-duration", str(args["target_duration_sec"])]
        if "option" in args:
            command += ["--option", args["option"]]
    # A per-run environment isolates import-time profile discovery and caches.
    # Only this fixed script and these two subcommands are reachable.
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
    env.update({k: str(run) for k in ("USERPROFILE", "HOME", "TMP", "TEMP", "TMPDIR")})
    env.update(VIDEO_DIRECTOR_HOME=str(run / "profile"), VIDEO_DIRECTOR_JOBS=str(out / "jobs"),
               VIDEO_DIRECTOR_HISTORY_ROOTS=str(out / "jobs"), VIDEO_DIRECTOR_WORK_INDEX=str(run / "index.json"),
               VIDEO_STUDIO_OUTPUT_ROOT=str(out))
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-E", "-s", "-X", "utf8", str(QUICKSTART), *command, "--out", str(out)],
            cwd=TOOLS, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=90, check=False,
        )
    except subprocess.TimeoutExpired:
        raise Refused("TIMEOUT", "本地文本策划超时，请缩短转录后再试。") from None
    if proc.returncode:
        raise Refused("WORKFLOW_FAILED", "本地流程未完成，请检查转录格式、起止时间及工作区写入权限。")
    return run_id


def _number(value):
    if type(value) not in (int, float) or not 0 <= value < 1e12 or not math.isfinite(value):
        _invalid()
    return value


def _enum(value, *choices):
    if value not in choices:
        _invalid()
    return value


def _compare(dual, selected, demo):
    # Reports can be edited on disk. Export only checked numeric metrics and
    # fixed vocabulary, never a raw report, recommendation, title or quote.
    ids = ("OPT_A_CHRONO", "OPT_B_TENSION") if demo else ("OPT_A_CHRONO_ARC", "OPT_B_TENSION_REORDER")
    letters = dict(zip(ids, ("A", "B")))
    options = []
    for index, oid in enumerate(ids):
        option = dual["options"][index]
        if option["option_id"] != oid:
            _invalid()
        audit = dual["coherence_audits"][oid]
        row = {
            "option": letters[oid], "estimated_duration_sec": _number(option["estimated_duration_sec"]),
            "keep_count": _number(option["keep_count"]),
            "coherence": _enum(audit["status"], "PASS", "WARN", "FAIL"),
            "warnings": _number(audit["warn_count"]), "failures": _number(audit["fail_count"]),
            "relisten_count": len(audit["relisten_ranges"]),
        }
        if not demo:
            fit = dual["option_comparison"]["duration_fit"][oid]
            focus = dual.get("topic_check", {}).get("options", {}).get(oid, {})
            # Pre-R21 receipts hash the original projection. Do not change
            # their signed summary merely because the reader was upgraded.
            if focus.get("basis") == "SPOKEN_TRANSCRIPT_ONLY":
                row.update(matched_term_count=len(focus["keyword_matches"]),
                           omitted_term_count=len(focus["omitted_terms"]),
                           context_review_count=_number(focus["review_count"]))
            row.update(speech_sec=_number(fit["speech_sec"]), duration_fit=_enum(
                fit["status"], "UNSPECIFIED", "UNDER_TARGET", "OVER_TARGET", "ON_TARGET", "INSUFFICIENT_MATERIAL"))
        options.append(row)
    return {"selected_option": letters[selected], "recommended_option": letters[dual["recommended_option_id"]],
            "options": options}


def _summary(root, run_id):
    """Project the existing quickstart artifacts. No secondary job registry."""
    run = root / "runs" / run_id
    out = run / "studio"

    def report(name):
        return _decode(_read(out / name, MAX_REPORT))

    try:
        _plain(run, directory=True)
        from studio_agent_preview import PREVIEW_RECEIPT, preview_summary
        if os.path.lexists(run / "preview") or os.path.lexists(run / PREVIEW_RECEIPT):
            if os.path.lexists(out):
                _invalid()
            return preview_summary(root, run)
        _plain(out, directory=True)
        result = {"run_id": run_id, "run_dir": run.relative_to(root).as_posix(), **GATES}
        if os.path.lexists(out / "DUAL_OPTIONS_COMPARE.json"):
            review = report("AUTO_REVIEW_SUMMARY.json")
            dual = report("DUAL_OPTIONS_COMPARE.json")
            result.update(status="DEMO_READY", **_compare(dual, review["selected_option_id"], True),
                          auto_review=_enum(review["engine_report"]["status"], "PARTIAL_TEXT_ONLY", "FAIL"),
                          subtitle_warnings=_number(review["subtitle_audit"]["warning_count"]))
            files = {"workbench_html": "review_workbench.html", "dual_options_md": "DUAL_OPTIONS_COMPARE.md",
                     "auto_review_md": "AUTO_REVIEW_SUMMARY.md"}
        else:
            meta = report("imported_research.json")["meta"]
            narrative = report("NARRATIVE_ANALYSIS.json")
            files = {"narrative_analysis_json": "NARRATIVE_ANALYSIS.json"}
            basis = _enum(meta["timing_basis"], "estimated", "transcript")
            result.update(timing_basis=basis, duration_seconds=_number(meta["duration_seconds"]),
                          segment_count=_number(narrative["segment_count"]), options=[],
                          selected_option=None, recommended_option=None)
            if "brief_sha256" in meta:
                raw = _read(out / "edit_brief.json", MAX_REPORT)
                if hashlib.sha256(raw).hexdigest() != meta["brief_sha256"]:
                    _invalid()
                brief = _decode(raw)
                result.update(status="PROPOSALS_READY",
                              **_compare(brief["structural_options"], brief["selected_option_id"], False))
                if brief.get("target_duration_sec") is not None:
                    result["target_duration_sec"] = _number(brief["target_duration_sec"])
                files.update(compare_html="compare.html", brief="edit_brief.json")
            else:
                result["status"] = "TIMECODES_REQUIRED" if basis == "estimated" else "MORE_MATERIAL_REQUIRED"
        for name in files.values():
            _plain(out / name)
        result["outputs"] = {k: (out / name).relative_to(root).as_posix() for k, name in files.items()}
        return result
    except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):
        raise Refused("SUMMARY_UNAVAILABLE", "任务文件或试剪凭据缺失、已变更或无法核对。请检查编号和工作区，不要重复试剪。") from None


def dispatch(name, args, workspace):
    """The single boundary for both transports. Never send exception details."""
    try:
        _validate(name, args)
        root = _workspace(workspace)
        if name == "studio_status":
            ready = sys.version_info >= (3, 12) and all((TOOLS.parent / file).is_file() for file in (
                "tools/studio_quickstart.py", "tools/plan_drafter.py", "tools/studio-ui/index.html",
                "tools/story_focus.py", "tools/interview_review.py", "tools/studio_media_import.py",
                "tools/video_workflow.py", "tools/subtitle_guard.py", "tools/studio-ui/app.js",
                "tools/studio-ui/styles.css", "tools/studio_options_view.py", "tools/studio_clients.py",
                "tools/studio_client_check.py", "tools/studio_connect.py",
                "tools/studio_agent_preview.py", "tools/studio_local.py", "tools/studio_interview_draft.py",
                "tools/studio_material_preview.py", "tools/studio_preview_audit.py",
                "tools/studio_preview_view.py", "tools/local-media-sandbox/launcher.py",
                "modules/video-reviewer-agent/reviewer.py", "tools/export_studio.py",
                "tools/local-media-sandbox/probe.py", "tools/studio_desktop.py",
                "modules/video-director-agent/director.py", "profiles/default.json"))
            return {"status": "READY_OFFLINE" if ready else "INCOMPLETE_INSTALL",
                    "inbox": "inbox", "runs": "runs", "inbox_exists": (root / "inbox").is_dir(),
                    "runs_exists": (root / "runs").is_dir(), "max_transcript_bytes": MAX_TRANSCRIPT,
                    "max_segments": MAX_SEGMENTS, "formats": [".srt", ".txt", ".json"], **GATES}
        if name == "studio_summary":
            return _summary(root, args["run_id"])
        if name == "studio_preview":
            from studio_agent_preview import preview
            return preview(root, args["permit_id"])
        source = _transcript(root, args["transcript"]) if name == "studio_plan" else None
        run_id = _run(_workspace(root, create=True), args, source)
        return _summary(root, run_id)
    except Refused as error:
        return error.result
    except Exception:
        return {"error": "LOCAL_ERROR", "message": "本地工具执行失败，请核对安装及工作区权限。"}


def _error(ident, code, message):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


class Server:
    def __init__(self, workspace):
        self.workspace = workspace
        self.version = None
        self.ready = False
        self.receipts = None

    def handle(self, request):
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or "result" in request or "error" in request):
            return _error(None, -32600, "Invalid Request")
        method = request["method"]
        params = request.get("params", {})
        if "id" not in request:
            # Never execute tools for notifications, including malformed ones.
            if method == "notifications/initialized" and self.version and isinstance(params, dict):
                self.ready = True
            return None
        ident = request["id"]
        if type(ident) not in (str, int) or (isinstance(ident, str) and not ident.isprintable()):
            return _error(None, -32600, "Invalid request ID")

        def success(result):
            return {"jsonrpc": "2.0", "id": ident, "result": result}

        if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
            return _error(ident, -32602, "Invalid params")
        if method == "ping":
            return success({})
        if method == "initialize":
            if self.version:
                return _error(ident, -32600, "Already initialized")
            proposed = params.get("protocolVersion")
            if (not isinstance(proposed, str) or not proposed
                    or not isinstance(params.get("clientInfo", {}), dict)
                    or not isinstance(params.get("capabilities", {}), dict)):
                return _error(ident, -32602, "Invalid initialize parameters")
            self.version = proposed if proposed in VERSIONS else VERSIONS[0]
            try:
                from studio_client_check import SessionReceipt
                self.receipts = SessionReceipt(self.workspace, params.get("clientInfo", {}).get("name"),
                                               self.version)
            except ImportError:
                pass  # Incomplete installs must still answer studio_status.
            return success({"protocolVersion": self.version, "capabilities": {"tools": {"listChanged": False}},
                            "serverInfo": {"name": "video-director-studio", "version": "1.0.0"}})
        if not self.ready:
            return _error(ident, -32002, "Server not initialized")
        if method == "tools/list":
            if params.keys() - {"_meta", "cursor"} or params.get("cursor") not in (None, ""):
                return _error(ident, -32602, "Invalid cursor or parameters")
            return success({"tools": CATALOG})
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in SCHEMAS or params.keys() - {"_meta", "name", "arguments"}:
                return _error(ident, -32602, "Unknown tool or invalid parameters")
            value = dispatch(name, params.get("arguments", {}), self.workspace)
            if self.receipts is not None:
                # Optional local evidence never changes a tool's reply or grants any permission.
                self.receipts.observe(name, value)
            result = {"content": [{"type": "text", "text": _encode(value)}], "isError": "error" in value}
            if self.version in VERSIONS[:2]:
                result["structuredContent"] = value
            return success(result)
        return _error(ident, -32601, "Method not found")


def _write(output, value):
    output.write(_encode(value).encode("utf-8") + b"\n")
    output.flush()


def serve(workspace, stream, output):
    server = Server(workspace)
    while line := stream.readline(MAX_REQUEST + 1):
        if len(line) > MAX_REQUEST:
            # Drain just this one oversized frame and keep the session usable.
            while line and not line.endswith(b"\n"):
                line = stream.readline(MAX_REQUEST + 1)
            response = _error(None, -32600, "Request too large")
        else:
            try:
                response = server.handle(_decode(line))
            except (ValueError, RecursionError):
                response = _error(None, -32700, "Parse error")
            except Exception:
                response = _error(None, -32603, "Internal error")
        if response is not None:
            _write(output, response)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Video Director offline agent tools")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tools", help="输出 Chat Completions 函数定义数组")
    commands.add_parser("permit", help="仅供本人在独立终端签发一次本机试剪许可")
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "permit":
        from studio_agent_preview import issue_cli
        permit = issue_cli(args[1:])
        _write(sys.stdout.buffer, permit)
        return 2 if "error" in permit else 0
    for action, help_text in (("serve", "MCP stdio JSONL 服务"), ("call", "从标准输入读取一个 UTF-8 JSON 参数对象")):
        command = commands.add_parser(action, help=help_text)
        command.add_argument("--workspace", type=Path, help="个人本地工作区，须在源码与 Git 外")
        if action == "call":
            command.add_argument("name")
    cli = parser.parse_args(argv)
    if cli.command == "tools":
        _write(sys.stdout.buffer, function_tools())
        return 0
    workspace = cli.workspace or Path.home() / ".video-director-workspace" / "agents"
    if cli.command == "serve":
        return serve(workspace, sys.stdin.buffer, sys.stdout.buffer)
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            _invalid()
        args = _decode(raw)
    except (ValueError, RecursionError):
        result = {"error": "INVALID_JSON", "message": "请提供不超过 64 KiB 的 UTF-8 JSON 参数对象。"}
    else:
        result = dispatch(cli.name, args, workspace)
    _write(sys.stdout.buffer, result)
    return 2 if "error" in result else 0


if __name__ == "__main__":
    # The companion module must share this exact validator and error type.
    sys.modules["studio_agent"] = sys.modules[__name__]
    raise SystemExit(main())
