"""Local operator console. Never advertised in either model tool catalog."""
from __future__ import annotations

import argparse
import hashlib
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
import studio_client_check as client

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
    """The window is a real local client. Never retry a claim or issue a second grant."""
    created = None
    try:
        with client._mcp(server_spec(workspace), timeout=135, desktop=True) as call:
            if name == "studio_summary":
                return call(name, arguments)
            if name not in ("studio_plan", "studio_preview"):
                bridge._invalid()
            if not client._ready(call("studio_status", {})):
                raise bridge.Refused("WORKSPACE_NOT_READY", "请先检查个人工作目录和工具配置。")
            value = call(name, arguments)
            if "error" in value:
                return value
            created = value["run_id"]
            query = {"run_id": created}
            bridge._validate("studio_summary", query)
            summary = call("studio_summary", query)
            if client._digest(value) != client._digest(summary):
                raise client.CheckFailed("SUMMARY_MISMATCH")
            return summary
    except (ValueError, OSError, TimeoutError, subprocess.SubprocessError) as exc:
        if name == "studio_preview":
            result = {"error": "PREVIEW_READBACK_FAILED",
                      "message": "无法核对这次试剪。请先检查「所有记录」，不要重新领取或重复试剪。"}
            if isinstance(created, str) and re.fullmatch(bridge.RUN_PATTERN, created):
                result["run_id"] = created
                result["message"] += " 任务编号 " + created
            return result
        raise bridge.Refused("SESSION_FAILED", "本机连接或任务回读未完成，请检查工作区和工具版本。") from exc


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


def previous(root, request, *, include_brief=False):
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
    saved = report.get("target_duration_sec"), name, raw
    if not include_brief:
        return saved
    brief = {}
    if report.get("status") == "PROPOSALS_READY":
        data = bridge._read(snapshot.parent / "studio" / "edit_brief.json", bridge.MAX_REPORT)
        if hashlib.sha256(data).hexdigest() != meta.get("brief_sha256"):
            raise bridge.Refused("PLAN_CHANGED", "选段文件已改变，请重新比较。")
        brief = bridge._decode(data)
    return (*saved, brief)


def _topic(request, fallback="访谈剪辑"):
    value = request.get("topic", fallback)
    if not isinstance(value, str) or not value.isprintable() or len(value) > 160:
        bridge._invalid()
    return value.strip() or "访谈剪辑"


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


def _follow_handoff(root, permit, *, withdraw=False):
    """Operator-only. The same exclusive marker atomically resolves use versus withdrawal."""
    import hmac
    if not isinstance(permit, str) or not re.fullmatch(bridge.PERMIT_PATTERN, permit):
        bridge._invalid()
    folder = root / ".permits"
    bridge._plain(folder, directory=True)
    payload = bridge._read(folder / (permit + ".json"), preview.PERMIT_LIMIT)
    if not hmac.compare_digest(preview._signature(folder, payload), permit):
        bridge._invalid()
    doc = bridge._decode(payload)
    if doc["version"] != 1 or doc["workspace"] != str(root):
        bridge._invalid()
    marker = folder / (permit + ".used")
    if withdraw:
        try:
            preview._exclusive(marker, b"WITHDRAWN")
        except FileExistsError:
            pass
    try:
        claimed = bridge._read(marker, 64).decode("ascii")
    except FileNotFoundError:
        return {"status": "WAITING_FOR_AGENT"}
    if claimed == "WITHDRAWN":
        return {"status": "WITHDRAWN"}
    if not re.fullmatch("[a-f0-9]{20}", claimed):
        bridge._invalid()
    result = bridge.dispatch("studio_summary", {"run_id": claimed}, root)
    if (result.get("status") == "DRAFT_ONLY" and result.get("run_id") == claimed
            and result.get("selected_option") == doc["plan"]["option"] and result.get("final") is False
            and result.get("acl_cleanup") == preview.isolation_fields()[1] and result.get("human_approval") is False):
        if not preview.verify_preview_binding(root, claimed, doc):
            raise bridge.Refused("HANDOFF_CHANGED", "返回的试剪与授权时的原片、字幕或方案不一致。")
        return result
    return {"status": "ALREADY_CLAIMED", "run_id": claimed}


def project(workspace, request):
    root = bridge._workspace(workspace)
    op = request["action"]
    if op == "acquire":
        from studio_media_import import acquire
        return acquire(root, request)
    if op in ("follow", "withdraw"):
        return _follow_handoff(root, request["permit_id"], withdraw=op == "withdraw")
    if op == "transcribe":
        from studio_speech import transcribe
        target = request["target"]
        topic = _topic(request)
        if type(target) is not int or not 1 <= target <= 86400 or request["option"] not in ("A", "B"):
            bridge._invalid()
        speech = transcribe(root, request["media"], consent=request.get("rights"),
                            language=request.get("language", "auto"), refresh=request.get("refresh", False))
        plan = {"transcript": speech["source_name"], "target_duration_sec": target,
                "option": request["option"]}
        if topic != "访谈剪辑":
            plan["topic"] = topic
        try:
            report = rpc(root, "studio_plan", plan)
            if not isinstance(report, dict) or ("status" not in report and "error" not in report):
                raise ValueError("Missing plan")
        except (bridge.Refused, OSError, ValueError, TypeError, KeyError, IndexError,
                AttributeError, RecursionError, subprocess.SubprocessError):
            report = {"error": "PLAN_UNAVAILABLE"}
        if "error" in report:
            return {**speech, "speech": dict(speech), "plan_error": report["error"]}
        return {**report, "speech": speech, "source_name": speech["source_name"]}
    topic = _topic(request)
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
        _, name, raw, prior = previous(root, request, include_brief=True)
        topic = _topic(request, prior.get("goal", "访谈剪辑"))
        target, suffix = request["target"], Path(name).suffix
    elif op in ("preview", "offer", "revise"):
        target, name, raw, prior = previous(root, request, include_brief=True)
        topic = prior["goal"]
        if _topic(request, topic) != topic:
            raise bridge.Refused("PLAN_CHANGED", "主题有变化，请先重新比较 A / B 方案。")
        if op in ("preview", "offer"):
            if op == "offer" and request.get("handoff") is not True:
                raise bridge.Refused("HANDOFF_CONSENT_REQUIRED", "请本人确认本次向助手提供一次试剪许可。")
            if request.get("rights") is not True or request.get("timing") is not True:
                raise bridge.Refused("CONSENT_REQUIRED", "请亲自核实本次试剪权限与原片时间轴。")
            media = preview._local(request["media"])
            if media.suffix.lower() not in (".mp4", ".mov", ".mkv", ".m4v", ".webm"):
                bridge._invalid()
            if "asr_source" in request and request["asr_source"] != preview._sha(media):
                raise bridge.Refused("SPEECH_INPUT_CHANGED", "原片已经更换，请用与自动字幕匹配的素材重试。")
            issued = preview.issue_cli([
                "--workspace", str(root), "--media", str(media), "--transcript", name,
                "--option", request["option"], "--target-duration-sec", str(target),
                "--topic=" + topic,
                "--rights-basis", "操作者在本机窗口确认有权使用选定原片，仅本次隔离试剪。",
                "--timebase-evidence", "操作者在本机窗口确认本次转录与所选原片起点及时间轴相同。",
            ], expected_transcript_sha256=hashlib.sha256(raw).hexdigest(),
               expected_media_sha256=request.get("asr_source"),
               expected_edit=preview.edit_identity(prior, request["option"]))
            if "error" in issued or op == "offer":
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
    if topic != "访谈剪辑":
        plan["topic"] = topic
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
