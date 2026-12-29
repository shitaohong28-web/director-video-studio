"""Offline Whisper worker. Only studio_local grants access to the selected source."""
from __future__ import annotations

from array import array
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import wave

import studio_agent as bridge
from studio_speech_runtime import CLI, MODEL, packages

LANGUAGES = ("auto", "zh", "en", "ja", "ko", "fr", "es", "de")
SAMPLE_RATE = 16000
MAX_SECONDS = 3 * 3600


def simplified(text):
    """Explicit Simplified Chinese setting. Do not rewrite other languages or infer words."""
    if not text or os.name != "nt":
        return text
    import ctypes
    from ctypes import wintypes
    convert = ctypes.windll.kernel32.LCMapStringEx
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPCWSTR, ctypes.c_int,
                        wintypes.LPWSTR, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t]
    convert.restype = ctypes.c_int
    args = ("zh-CN", 0x02000000, text, -1)
    size = convert(*args, None, 0, None, None, 0)
    if size <= 0:
        raise ValueError("SPEECH_CHINESE_CONVERSION")
    buf = ctypes.create_unicode_buffer(size)
    if convert(*args, buf, size, None, None, 0) != size:
        raise ValueError("SPEECH_CHINESE_CONVERSION")
    return buf.value


def _stamp(ms):
    secs, ms = divmod(ms, 1000)
    mins, secs = divmod(secs, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours:02}:{mins:02}:{secs:02},{ms:03}"


def _digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _read_levels(filename):
    # Keep only intervals of detectable signal. Never infer a language or a
    # speaker from volume, and never feed a completely silent track to ASR.
    with wave.open(str(filename), "rb") as f:
        if (f.getnchannels(), f.getsampwidth(), f.getframerate()) != (1, 2, SAMPLE_RATE):
            raise ValueError("SPEECH_AUDIO_FORMAT")
        length = f.getnframes()
        if length > MAX_SECONDS * SAMPLE_RATE:
            raise ValueError("SPEECH_TOO_LONG")
        levels = []
        total = 0
        while samples := f.readframes(SAMPLE_RATE // 10):
            data = array("h", samples)
            total += len(data)
            levels.append(max(abs(min(data)), abs(max(data))))
    if total != length or length < SAMPLE_RATE // 2:
        raise ValueError("SPEECH_AUDIO_TOO_SHORT")
    if sum(x >= 12 for x in levels) < 2:
        raise ValueError("SPEECH_NO_SIGNAL")
    return levels, length * 1000 // SAMPLE_RATE


def merge_fragments(rows):
    """Join short continuations only. Keep the two outer observed timestamps."""
    merged = []
    for row in rows:
        text = row["text"].strip()
        if merged and text and not text.startswith("["):
            before = merged[-1]
            last = before["text"].strip()
            start, finish = row["offsets"]["from"], row["offsets"]["to"]
            prev = before["offsets"]
            gap = start - prev["to"]
            if (type(start) is int and type(finish) is int and finish > start and 0 <= gap <= 250
                    and last and not re.search(r"[.。?!！？…][”’\"']?$", last)
                    and not last.startswith("[") and re.search(r"[A-Za-z]", last)
                    and len(text.split()) <= 3 and len(last) + len(text) < 72
                    and finish - prev["from"] <= 6000):
                merged[-1] = {"text": last + " " + text,
                              "offsets": {"from": prev["from"], "to": finish},
                              "tokens": before.get("tokens", []) + row.get("tokens", [])}
                continue
        merged.append(row)
    return merged


def timed_text(data, levels, duration_ms):
    """Use actual Whisper offsets. No invented timing, translation or missing words."""
    rows = data.get("transcription")
    if not isinstance(rows, list) or not rows:
        raise ValueError("SPEECH_NO_TEXT")
    cues, warnings, skipped = [], [], 0
    # Validate every observed boundary before joining a short continuation.
    # A reversed, zero-duration or overlapping utterance must not disappear
    # behind the outer timestamps of a syntactically valid merged cue.
    end = 0
    for row in rows:
        offsets = row.get("offsets") if isinstance(row, dict) else None
        if not isinstance(offsets, dict) or not isinstance(row.get("text"), str):
            raise ValueError("SPEECH_BAD_TIMING")
        start, stop = offsets.get("from"), offsets.get("to")
        if (type(start) is not int or type(stop) is not int or start < end or stop < start
                or (stop == start and row["text"].strip() and not row["text"].strip().startswith("["))):
            raise ValueError("SPEECH_BAD_TIMING")
        end = stop
    rows = merge_fragments(rows)
    end = 0
    for row in rows:
        start, stop = row["offsets"]["from"], row["offsets"]["to"]
        if (type(start) is not int or type(stop) is not int or start < 0 or stop < start
                or start < end or not isinstance(row.get("text"), str)):
            raise ValueError("SPEECH_BAD_TIMING")
        text = " ".join(row["text"].split())
        if (not text or re.fullmatch(r"\[(?:BLANK_AUDIO|SILENCE|MUSIC|NOISE|INAUDIBLE)\]|[♪♫. …]+",
                                     text, re.IGNORECASE)):
            skipped += 1
            continue
        if any(x in text for x in ("-->", "{", "}", "\\", "\0")):
            raise ValueError("SPEECH_UNSAFE_TEXT")
        if start >= duration_ms or start == stop or stop > duration_ms + 250:
            raise ValueError("SPEECH_BAD_TIMING")
        stop = min(stop, duration_ms)
        window = levels[start // 100:(stop + 99) // 100]
        if not window or max(window) < 12:
            skipped += 1
            continue
        n = len(cues) + 1
        if n > bridge.MAX_SEGMENTS:
            raise ValueError("SPEECH_CAPACITY")
        flags = []
        if re.search(r"[.!?]\s+[A-Z]|[。！？]\s*[\u3400-\u9fff]", text):
            flags.append("MULTIPLE_SENTENCES")
        if max(window) < 280:
            flags.append("QUIET")
        if (stop - start < 500 or
                len(text) / ((stop - start) / 1000) > (12 if re.search(r"[\u3400-\u9fff]", text) else 24)):
            flags.append("CHECK_READING_TIME")
        # Flag mixed Chinese/digit spans even with confident tokens. An ASR
        # homophone must never be silently replaced by a guessed phrase.
        if re.search(r"[\u3400-\u9fff]\s*\d|\d\s*[\u3400-\u9fff]", text):
            flags.append("CHECK_NUMBER")
        if cues and cues[-1].endswith("\n" + text + "\n"):
            flags.append("REPEATED")
        scores = [t["p"] for t in row.get("tokens", []) if isinstance(t, dict)
                  and type(t.get("p")) in (int, float) and str(t.get("text", "")).strip()
                  and not str(t["text"]).strip().startswith("[_")]
        if scores and (min(scores) < 0.28 or sum(scores) / len(scores) < 0.65):
            flags.append("LOW_TOKEN_PROBABILITY")
        if flags:
            warnings.append({"cue": n, "start_ms": start, "end_ms": stop, "checks": flags})
        cues.append(f"{n}\n{_stamp(start)} --> {_stamp(stop)}\n{text}\n")
        end = stop
    if not cues:
        raise ValueError("SPEECH_NO_TEXT")
    raw = "\n".join(cues).encode("utf-8")
    bridge._validate_transcript_bytes(raw, ".srt")
    return raw, {"cues": len(cues), "skipped_non_dialogue": skipped, "check_points": warnings}


def _run(argv, cwd, timeout, tag, capture=False):
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, cwd=cwd, timeout=timeout,
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=True).stdout
    except subprocess.TimeoutExpired:
        raise ValueError("SPEECH_TIMEOUT") from None
    except (subprocess.CalledProcessError, OSError):
        raise ValueError(tag) from None


def recognize(media, out, runtime, language, expected):
    """No media reads before this exact-identity, no-network process check."""
    from media_policy import require_isolated
    require_isolated()
    if _digest(media) != expected:
        raise ValueError("SPEECH_INPUT_CHANGED")
    ffmpeg = Path(os.environ["OVS_FFMPEG_PATH"])
    ffprobe = Path(os.environ["OVS_FFPROBE_PATH"])
    probe = json.loads(_run([str(ffprobe), "-v", "error", "-protocol_whitelist", "file,pipe",
                             "-of", "json", "-show_entries",
                             "stream=codec_type,start_time,duration:format=duration,start_time",
                             str(media)], out, 60, "SPEECH_PROBE_FAILED", True))
    tracks = [s for s in probe["streams"] if s.get("codec_type") == "audio"]
    if not tracks:
        raise ValueError("SPEECH_NO_AUDIO")
    if len(tracks) != 1:
        # Preview and browser playback could otherwise select different tracks.
        raise ValueError("SPEECH_MULTIPLE_AUDIO")
    audio = tracks[0]
    fmt = probe.get("format", {})
    sec = float(fmt.get("duration", audio.get("duration", 0)))
    if not math.isfinite(sec) or sec <= 0:
        raise ValueError("SPEECH_BAD_TIMING")
    if sec > MAX_SECONDS:
        raise ValueError("SPEECH_TOO_LONG")
    if abs(float(fmt.get("start_time", 0))) > 0.125:
        raise ValueError("SPEECH_BAD_TIMING")
    if shutil.disk_usage(out).free < int(sec * SAMPLE_RATE * 2) + 64 * 1024**2:
        raise ValueError("SPEECH_DISK_FULL")
    wav, decoded = out / "audio.wav", out / "recognized.json"
    for p in (wav, decoded, out / "transcript.srt"):
        if os.path.lexists(p):
            raise ValueError("SPEECH_NOT_EMPTY")
    try:
        _run([str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-n", "-protocol_whitelist", "file,pipe",
              "-copyts", "-start_at_zero", "-i", str(media), "-map", "0:a:0", "-vn", "-t", str(MAX_SECONDS + 1),
              "-ac", "1", "-af", "aresample=16000:async=1:first_pts=0", "-ar", "16000", "-c:a", "pcm_s16le",
              "audio.wav"], out, 210, "SPEECH_DECODE_FAILED")
        levels, duration = _read_levels(wav)
        # The model lives beside this per-user site. Relative ASCII paths
        # avoid a legacy Windows parser opening a non-ASCII profile by bytes.
        spec = packages()
        if sys.platform == "darwin":
            cli = Path(os.environ["VIDEO_WHISPER_CLI"])
            model = Path(os.environ["VIDEO_WHISPER_MODEL"])
            expected_cli = os.environ["VIDEO_MAC_CLI_HASH"]
        else:
            cli, model = runtime / CLI, runtime / MODEL
            expected_cli = spec["cli"]["files"]["whisper-cli.exe"]
        rel = os.path.relpath(model, out)
        if _digest(cli) != expected_cli or _digest(model) != spec["model"]["sha256"]:
            raise ValueError("SPEECH_HASH_MISMATCH")
        if sys.platform == "darwin" and os.environ.get("VIDEO_MAC_LIB") == "1":
            from studio_mac_whisper import transcribe
            data = transcribe(cli, model, wav, language)
        else:
            hint = (["--prompt", "这是一段用简体中文记录的普通话访谈。"]
                    if language == "zh" else [])
            _run([str(cli), "-m", rel, "-f", "audio.wav", "-l", language, *hint,
                  "-t", os.environ["VIDEO_WHISPER_THREADS"], "-ng", "-ojf", "-ml", "42", "-sow",
                  "-of", "recognized"], out, int(os.environ["VIDEO_ASR_TIMEOUT"]), "SPEECH_ENGINE_FAILED")
            data = bridge._decode(bridge._read(decoded, 128 * 1024**2))
        if language == "zh" or (language == "auto" and data.get("result", {}).get("language") == "zh"):
            for row in data.get("transcription", []):
                if isinstance(row.get("text"), str):
                    row["text"] = simplified(row["text"])
        raw, result = timed_text(data, levels, duration)
        if _digest(media) != expected:
            raise ValueError("SPEECH_INPUT_CHANGED")
        detected = data.get("result", {}).get("language")
        if not isinstance(detected, str) or not re.fullmatch("[a-z]{2,3}", detected):
            detected = "unknown"
        with (out / "transcript.srt").open("xb") as f:
            f.write(raw)
        return {**result, "duration_ms": duration, "language": detected,
                "source_sha256": expected, "transcript_sha256": hashlib.sha256(raw).hexdigest(),
                "model_sha256": spec["model"]["sha256"], "human_review_required": True,
                "status": "TRANSCRIPT_READY", "human_approval": False, "final": False}
    finally:
        for raw in (wav, decoded):
            if raw.is_file() and not raw.is_symlink():
                raw.unlink()


def main():
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--language", choices=LANGUAGES, required=True)
    p.add_argument("--source-sha256", required=True)
    args = p.parse_args()
    media = Path(os.environ["VIDEO_IMPORT_SOURCE"])
    folder = Path(os.environ["VIDEO_STUDIO_OUTPUT_ROOT"])
    runtime = Path(os.environ["VIDEO_WHISPER_CLI"]).parents[1]
    try:
        result = recognize(media, folder, runtime, args.language, args.source_sha256)
    except (TypeError, KeyError, IndexError, OSError, ValueError, wave.Error) as exc:
        msg = str(exc)
        raise ValueError(msg if re.fullmatch("SPEECH_[A-Z_]+", msg) else "SPEECH_RECOGNITION_FAILED") from None
    print(bridge._encode(result), flush=True)


if __name__ == "__main__":
    main()
