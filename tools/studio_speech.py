"""Explicit local transcription for the desktop operator, outside the remote tool catalog."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import secrets
import sys

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import studio_agent as bridge
import studio_agent_preview as preview
import studio_speech_runtime as runtime
from studio_speech_worker import LANGUAGES

FORMATS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".wav", ".mp3", ".flac", ".m4a"}
MESSAGES = {
    "SPEECH_MULTIPLE_AUDIO": "这份素材有多条音轨，可能听到不同的对白。请先另存只含目标音轨的副本，再识别和试剪。",
    "SPEECH_PROBE_FAILED": "无法读取这份素材，请换用本机完整文件。",
    "SPEECH_DECODE_FAILED": "解码失败。请检查音轨或另存完整副本后再试。",
    "SPEECH_NO_AUDIO": "这份素材没有音轨。请选择带声音的原片。",
    "SPEECH_NO_SIGNAL": "音轨接近全静音，没有生成字幕。请核实原片或导入已有文字稿。",
    "SPEECH_NO_TEXT": "没有识别出可核对的对白。请检查声音、指定语言或导入字幕。",
    "SPEECH_INPUT_CHANGED": "素材发生变化。请重新选择文件。",
    "SPEECH_AUDIO_TOO_SHORT": "音频太短，无法可靠识别。",
    "SPEECH_TOO_LONG": "每次支持最长三小时。请按访谈自然段分开处理。",
    "SPEECH_BAD_TIMING": "未获得可用的原片时间码。请检查片头、时长和语音边界。",
    "SPEECH_CAPACITY": "转录结果过长。请将素材分段后识别。",
    "SPEECH_DISK_FULL": "本地可用空间不足。请核对运行时所在磁盘。",
    "SPEECH_TIMEOUT": "转录超时。请缩短片段或稍后再试。",
    "SPEECH_ENGINE_FAILED": "本机转录工具没有完成。请检查安装、路径和可用内存。",
    "SPEECH_UNSAFE_TEXT": "转录中出现字幕格式控制符，请单独核对文字稿。",
    "SPEECH_TRANSCRIBE_FAILED": "未能取得可靠的本机转录结果。请核对音轨和隔离运行记录。",
}


def _fingerprint(source, language, lock_sha, ffmpeg_sha):
    # The cache is local to the user's checkout site. A transcript has no power
    # to grant a preview, a human verdict, or permission to read another file.
    return {"schema": 1, "source_sha256": source, "language_requested": language,
            "runtime_sha256": lock_sha, "media_pair_sha256": ffmpeg_sha,
            "logic_sha256": preview._sha(Path(__file__).with_name("studio_speech_worker.py"))}


def _verified_output(folder, meta, key):
    bridge._plain(folder, directory=True)
    if (meta["source_sha256"] != key["source_sha256"] or meta["status"] != "TRANSCRIPT_READY"
            or meta["model_sha256"] != runtime.packages()["model"]["sha256"]
            or meta["human_review_required"] is not True or meta["human_approval"] is not False
            or meta["final"] is not False or type(meta["cues"]) is not int
            or not 0 < meta["cues"] <= bridge.MAX_SEGMENTS
            or not isinstance(meta["check_points"], list)
            or type(meta["duration_ms"]) is not int or meta["duration_ms"] <= 0
            or not isinstance(meta["language"], str)
            or not re.fullmatch(r"[a-z]{2,3}|unknown", meta["language"])):
        raise ValueError("SPEECH_INVALID_RESULT")
    from studio_speech_view import LABELS
    flags = meta["check_points"]
    if (len(flags) > meta["cues"] or any(
            not isinstance(row, dict) or type(row.get("cue")) is not int
            or not 1 <= row["cue"] <= meta["cues"] or not isinstance(row.get("checks"), list)
            or not row["checks"] or any(not isinstance(tag, str) or tag not in LABELS for tag in row["checks"])
            for row in flags) or len({row["cue"] for row in flags}) != len(flags)):
        raise ValueError("SPEECH_INVALID_RESULT")
    raw = bridge._read(folder / "transcript.srt", bridge.MAX_TRANSCRIPT)
    if hashlib.sha256(raw).hexdigest() != meta["transcript_sha256"] or raw.count(b"-->") != meta["cues"]:
        raise ValueError("SPEECH_INVALID_RESULT")
    bridge._validate_transcript_bytes(raw, ".srt")
    return raw


def _review_receipt(receipt):
    if receipt.get("acl_cleanup") not in ("REVOKED", "NO_GRANTS"):
        raise bridge.Refused("ACL_UNVERIFIED", "无法确认权限回收，请检查本机隔离记录。")
    if receipt.get("status") != "PASS":
        details = str(receipt.get("worker_error", ""))
        if sys.platform == "darwin":
            from studio_mac_guard import MEMORY_ERRORS
            if details in MEMORY_ERRORS:
                raise bridge.Refused(details, MEMORY_ERRORS[details])
        cause = next((s for s in MESSAGES if s in details), "SPEECH_TRANSCRIBE_FAILED")
        raise bridge.Refused(cause, MESSAGES[cause])
    if sys.platform == "darwin":
        from studio_mac_guard import verify_receipt
        return verify_receipt(receipt, "transcribe")
    proof, launch = receipt["preflight"]["proof"], receipt["launch"]
    token = launch["suspended_token"]
    if (receipt["mode"] != "ZERO_CAPABILITY_COMMAND" or receipt["acl_cleanup"] != "REVOKED"
            or launch["exit_code"] != 0 or token["is_appcontainer"] is not True or token["capability_sids"] != []
            or proof["status"] != "PASS" or proof["child"]["status"] != "PASS"
            or proof["parent_receipt"]["zero_payload_tcp_probe_error"] != 10013
            or proof["child"]["receipt"]["zero_payload_tcp_probe_error"] != 10013):
        raise bridge.Refused("SPEECH_ISOLATION_FAILED", "未能证明离线隔离，仅保留诊断。")


def _discard_intermediates(scratch, created):
    try:
        folder = preview._local(scratch, directory=True)
        if not os.path.samestat(created, bridge._plain(folder, directory=True)):
            raise ValueError("SPEECH_SCRATCH_CHANGED")
        for name in ("audio.wav", "recognized.json"):
            file = folder / name
            if os.path.lexists(file):
                bridge._plain(file)
                file.unlink()
    except (OSError, ValueError, bridge.Refused):
        raise bridge.Refused("SPEECH_TEMP_RETAINED", "转录临时目录已变化或被占用。请检查本机临时音频，原片和旧稿保持不变。") from None


def _resolve(config, src, store, identity, *, refresh=False):
    cache_tag = hashlib.sha256(bridge._encode(identity).encode()).hexdigest()
    index = store / (cache_tag + ".current")
    hit = store / cache_tag
    if not refresh and os.path.lexists(index):
        picked = bridge._read(index, 64).decode("ascii")
        if not re.fullmatch(r"asr-[a-f0-9]{16}", picked):
            raise bridge.Refused("SPEECH_CACHE_CHANGED", "原有缓存索引已损坏。请重新识别，旧稿会保留。")
        hit = store / picked
        if not os.path.lexists(hit):
            raise bridge.Refused("SPEECH_CACHE_CHANGED", "找不到上次识别的字幕，请重新识别。")
    if not refresh and os.path.lexists(hit):
        try:
            bridge._plain(hit, directory=True)
            note = bridge._decode(bridge._read(hit / "receipt.json", bridge.MAX_REPORT))
            if note["identity"] != identity:
                raise ValueError("SPEECH_CACHE_CHANGED")
            _review_receipt(note["receipt"])
            result = note["receipt"]["result"]
            raw = _verified_output(hit, result, identity)
            return raw, result, "HIT", hit
        except (KeyError, TypeError, OSError, ValueError, bridge.Refused):
            raise bridge.Refused("SPEECH_CACHE_CHANGED", "缓存与原片或字幕不一致。原件已保留，可用重新识别另存新稿。") from None
    scratch = store / ("asr-" + secrets.token_hex(8))
    scratch.mkdir()
    created = bridge._plain(scratch, directory=True)
    cmd = ["--config", str(config), "--output-root", str(scratch), "--media", str(src),
           "--timeout", "1800", "--memory-mib", "3072", "transcribe",
           "--language", identity["language_requested"], "--source-sha256", identity["source_sha256"]]
    try:
        code, receipt = preview._execute(preview.LOCAL, cmd, scratch.parent)
        # A timed out process cannot execute its finally block. Touch only
        # our two temporary files, once the launcher has closed the job and
        # revoked access. Never remove receipts, subtitle drafts or a tree.
        if (receipt.get("acl_cleanup") == "REVOKED" or
                (sys.platform == "darwin" and receipt.get("process_cleanup") == "EXITED")):
            _discard_intermediates(scratch, created)
        _review_receipt(receipt)
    except (TypeError, KeyError, OSError, ValueError, UnicodeError) as exc:
        raise bridge.Refused("ACL_UNVERIFIED", "没有收到有效的隔离执行回执，请检查本机记录。") from exc
    if code != 0 or preview._sha(src) != identity["source_sha256"]:
        raise bridge.Refused("SPEECH_INPUT_CHANGED", MESSAGES["SPEECH_INPUT_CHANGED"])
    result = receipt["result"]
    raw = _verified_output(scratch, result, identity)
    preview._exclusive(scratch / "receipt.json",
                       bridge._encode({"identity": identity, "receipt": receipt}).encode())
    if refresh or os.path.lexists(hit):
        # Only switch the cache index after the entire replacement validates.
        save = store / (".select-" + secrets.token_hex(8))
        preview._exclusive(save, scratch.name.encode("ascii"))
        if os.path.lexists(index):
            bridge._plain(index)
        os.replace(save, index)
        return raw, result, "REFRESH", scratch
    scratch.rename(hit)
    return raw, result, "MISS", hit


def transcribe(workspace, media, *, consent, language="auto", refresh=False):
    if consent is not True:
        raise bridge.Refused("TRANSCRIPTION_CONSENT_REQUIRED", "请确认有权在本机转录这份素材。")
    if language not in LANGUAGES or type(refresh) is not bool:
        bridge._invalid()
    root = bridge._workspace(workspace)
    site = root.parent
    src = preview._local(media)
    if (src.suffix.lower() not in FORMATS or src.is_relative_to(preview.CODE)
            or src.is_relative_to(site / "transcripts") or src.is_relative_to(root / ".permits")):
        raise bridge.Refused("SPEECH_SOURCE_REQUIRED", "请选择源码目录之外独立存放的本地视频或音频。")
    config = site / "preview.json"
    if not config.is_file():
        raise bridge.Refused("PREVIEW_REQUIRED", "请先配置本机试剪与自动字幕。")
    binding = preview._identity(config, src, b"")
    try:
        if sys.platform == "darwin":
            from studio_mac_runtime import verify
            verify(config, speech=True)
            lock_sha = binding["runtime_manifest"]
        else:
            lock_sha = runtime.verify(runtime.location(site))
    except (OSError, ValueError):
        raise bridge.Refused("SPEECH_RUNTIME_REQUIRED", "请先在环境配置里选装并校验本机自动字幕。") from None
    identity = _fingerprint(binding["media"], language, lock_sha, binding["runtime_manifest"])
    folder = root / ".permits"
    bridge._directory(folder, create=True)
    try:
        preview._exclusive(folder / "preview.lock", b"0")
    except FileExistsError:
        bridge._plain(folder / "preview.lock")
    with preview._serial(folder):
        store = site / "transcripts"
        bridge._directory(store, create=True)
        raw, result, cache, out = _resolve(config, src, store, identity, refresh=refresh)
        if preview._sha(src) != binding["media"]:
            raise bridge.Refused("SPEECH_INPUT_CHANGED", MESSAGES["SPEECH_INPUT_CHANGED"])
        from studio_desktop import save_inbox
        name = save_inbox(root, raw, ".srt")
        from studio_speech_view import page
        page_bytes = page(raw, result, bridge._plain(src).st_size)
        proof = out / ("listen-" + hashlib.sha256(page_bytes).hexdigest()[:12] + ".html")
        try:
            preview._exclusive(proof, page_bytes)
        except FileExistsError:
            if bridge._read(proof, bridge.MAX_REPORT) != page_bytes:
                raise bridge.Refused("SPEECH_VIEW_CHANGED", "核听页已被改动，请保留原件并重新识别。")
    return {**bridge.GATES, "status": "TRANSCRIPT_READY", "source_name": name,
            "listen": str(proof), "inbox_file": str(root / "inbox" / name), "archive": str(out / "transcript.srt"),
            "source_sha256": binding["media"], "cache": cache, "language": result["language"],
            "duration_ms": result["duration_ms"], "cues": result["cues"],
            "check_count": len(result["check_points"]), "skipped_non_dialogue": result["skipped_non_dialogue"],
            "acl_cleanup": preview.isolation_fields()[1], "human_approval": False, "final": False}


def main():
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--workspace", required=True)
    p.add_argument("--media", required=True)
    p.add_argument("--language", choices=LANGUAGES, default="auto")
    p.add_argument("--confirm-local", action="store_true")
    p.add_argument("--refresh", action="store_true")
    args = p.parse_args()
    try:
        report = transcribe(args.workspace, args.media, consent=args.confirm_local,
                            language=args.language, refresh=args.refresh)
    except bridge.Refused as exc:
        report = exc.result
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        report = {"error": "SPEECH_BAD_INPUT", "message": "请检查原片、配置和转录工具。"}
    bridge._write(sys.stdout.buffer, report)
    return 2 if "error" in report else 0


if __name__ == "__main__":
    raise SystemExit(main())
