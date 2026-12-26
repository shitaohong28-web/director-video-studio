"""Local operator console. Never advertised in either model tool catalog."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_agent as bridge
import studio_agent_preview as preview
from studio_clients import server_spec

# Original fictional exercise. No media, provider, public figure or personal data.
EXAMPLE = (
    "那天清晨，我照常去河边巡查。",
    "桥边的水位计显示，水位降了半米。",
    "天还在下雨，河面漂着断枝。",
    "我以为洪峰已经过去了。",
    "可河水明明还在涨。",
    "台阶上最后一道白线也被淹了。",
    "我赶紧跑到上游的观测站。",
    "第二台仪器的读数刚好相反。",
    "我们拆开外壳，捞出了一根树枝。",
    "树枝卡住了水位计的浮子。",
    "从那以后，每次读完数字，",
    "我都会抬起头，再看一眼河。",
)


def sample():
    return "\n".join(f"{n+1}\n00:00:{4*n:02},000 --> 00:00:{4*n+4:02},000\n{line}\n"
                     for n, line in enumerate(EXAMPLE)).encode("utf-8")


def rpc(workspace, name, arguments):
    """Issue an actual local MCP request. No external client settings are evaluated."""
    spec = server_spec(workspace)
    messages = [
        {"id": 1, "method": "initialize", "params": {
            "protocolVersion": bridge.VERSIONS[0], "capabilities": {},
            "clientInfo": {"name": "director-desktop", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
    ]
    wire = b"".join((json.dumps(dict(m, jsonrpc="2.0")) + "\n").encode() for m in messages)
    # The sandbox launcher manages the media timeout and always revokes its ACLs.
    result = subprocess.run([spec["command"], *spec["args"]], input=wire, capture_output=True,
                            check=True, timeout=None if name == "studio_preview" else 135)
    frames = [bridge._decode(line) for line in result.stdout.splitlines()]
    if ([frame["id"] for frame in frames] != [1, 2]
            or frames[0]["result"]["protocolVersion"] != bridge.VERSIONS[0]):
        raise ValueError("Handshake failed.")
    return frames[1]["result"]["structuredContent"]


def save_inbox(root, raw, suffix):
    if not 0 < len(raw) <= bridge.MAX_TRANSCRIPT or suffix not in (".txt", ".srt", ".json"):
        raise bridge.Refused("INVALID_INPUT", "请选择 UTF-8 的 SRT、TXT 或 JSON 文件，最大 1 MiB。")
    bridge._validate_transcript_bytes(raw, suffix)
    name = "studio-" + hashlib.sha256(raw).hexdigest()[:24] + suffix
    path = root / "inbox" / name
    bridge._plain(path.parent, directory=True)
    try:
        preview._exclusive(path, raw)
    except FileExistsError:
        pass
    if bridge._transcript(root, name)[1] != raw:
        raise bridge.Refused("NAME_CONFLICT", "本地副本已改变，请检查工作区。")
    return name


def previous(root, request):
    """A render or revision must refer to a real, completed local text plan."""
    rid = request["run_id"]
    args = {"run_id": rid}
    bridge._validate("studio_summary", args)
    report = rpc(root, "studio_summary", args)
    if report.get("status") != "PROPOSALS_READY" and not (
            request.get("action") == "replan" and report.get("status") == "MORE_MATERIAL_REQUIRED"):
        raise bridge.Refused("PLAN_REQUIRED", "请先生成两版选段。")
    name = request["source_name"]
    if not isinstance(name, str) or not re.fullmatch(r"studio-[a-f0-9]{24}\.(srt|json|txt)", name):
        bridge._invalid()
    suffix, raw = bridge._transcript(root, name)
    snapshot = root / "runs" / rid / ("source" + suffix)
    digest = hashlib.sha256(raw).hexdigest()
    meta = bridge._decode(bridge._read(snapshot.parent / "studio" / "imported_research.json",
                                       bridge.MAX_REPORT))["meta"]
    if (name != "studio-" + digest[:24] + suffix or digest != meta["transcript_sha256"]
            or raw != bridge._read(snapshot, bridge.MAX_TRANSCRIPT)):
        raise bridge.Refused("PLAN_CHANGED", "选段对应的原稿已改变，请重新生成方案。")
    return report.get("target_duration_sec"), name, raw


def revise(raw, old, new):
    if (not all(isinstance(x, str) and x.strip() and x.isprintable() and len(x) <= 160
                and "-->" not in x for x in (old, new)) or old == new):
        raise bridge.Refused("INVALID_LINE", "请输入两段不同的单行文字。")
    lines = raw.decode("utf-8-sig").splitlines(keepends=True)
    active, hits = False, []
    for i, line in enumerate(lines):
        if not line.strip():
            active = False
        elif "-->" in line:
            active = True
        elif active:
            at = line.find(old)
            if at >= 0:
                hits.append(i)
                if line.find(old, at + 1) >= 0:
                    hits.append(i)
    if len(hits) != 1:
        raise bridge.Refused("AMBIGUOUS_TEXT", "仅可替换唯一匹配的一处字幕，请多写几个字。")
    lines[hits[0]] = lines[hits[0]].replace(old, new, 1)
    return "".join(lines).encode("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8")


def project(workspace, request):
    root = bridge._workspace(workspace)
    op = request["action"]
    if op in ("plan", "sample"):
        if op == "sample":
            raw, suffix = sample(), ".srt"
        else:
            path = preview._local(request["file"])
            suffix = path.suffix.lower()
            if suffix not in (".srt", ".json", ".txt"):
                bridge._invalid()
            raw = bridge._read(path, bridge.MAX_TRANSCRIPT)
        target = request["target"]
    elif op == "replan":
        # Changing the budget must not silently return to the external/original SRT.
        _, name, raw = previous(root, request)
        target, suffix = request["target"], Path(name).suffix
    elif op in ("preview", "revise"):
        target, name, raw = previous(root, request)
        if op == "preview":
            if request.get("rights") is not True or request.get("timing") is not True:
                raise bridge.Refused("CONSENT_REQUIRED", "请亲自核实本次试剪权限与原片时间轴。")
            media = preview._local(request["media"])
            if media.suffix.lower() not in (".mp4", ".mov", ".mkv", ".m4v", ".webm"):
                bridge._invalid()
            issued = preview.issue_cli([
                "--workspace", str(root), "--media", str(media), "--transcript", name,
                "--option", request["option"], "--target-duration-sec", str(target),
                "--rights-basis", "操作者在本机窗口确认有权使用选定原片，仅本次隔离试剪。",
                "--timebase-evidence", "操作者在本机窗口确认本次转录与所选原片起点及时间轴相同。",
            ])
            if "error" in issued:
                return issued
            return rpc(root, "studio_preview", {"permit_id": issued["permit_id"]})
        if not name.endswith(".srt"):
            raise bridge.Refused("SRT_REQUIRED", "单处修订支持 SRT，其他格式请导入修订后的新稿。")
        raw = revise(raw, request["old"], request["new"])
        suffix = ".srt"
    else:
        bridge._invalid()
    plan = {"transcript": save_inbox(root, raw, suffix),
            "target_duration_sec": target, "option": request["option"]}
    bridge._validate("studio_plan", plan)
    report = rpc(root, "studio_plan", plan)
    if "error" not in report:
        report["source_name"] = plan["transcript"]
    return report


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--workspace", type=Path, required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(bridge.MAX_REQUEST + 1)
        if len(raw) > bridge.MAX_REQUEST:
            bridge._invalid()
        result = project(args.workspace, bridge._decode(raw))
    except bridge.Refused as error:
        result = error.result
    except (OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.SubprocessError):
        result = {"error": "LOCAL_INPUT_FAILED", "message": "请检查文件、编码、权限和已安装的本机工具。"}
    bridge._write(sys.stdout.buffer, result)
    return 2 if "error" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
