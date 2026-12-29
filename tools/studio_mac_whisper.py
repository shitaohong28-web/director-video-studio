"""CPU transcription for Intel Macs using the pinned whisper.cpp 1.9.2 macOS library.

Only the original binary is loaded, inside the restricted Mac worker. No compiler,
shell installation, Python package manager or third-party code in the source ZIP.
The public C ABI corresponds to the release's Headers/whisper.h on 64-bit macOS.
"""
from __future__ import annotations

import ctypes as c
from array import array
import hashlib
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import wave
import zipfile

ARCHIVE = "whisper-v1.9.2-xcframework.zip"
URL = "https://github.com/ggml-org/whisper.cpp/releases/download/v1.9.2/" + ARCHIVE
MEMBER = "build-apple/whisper.xcframework/macos-arm64_x86_64/whisper.framework/Versions/A/whisper"
ZIP_SIZE = 53575921
ZIP_SHA = "af74fed13ea7f2d5ca2a39d9f58ec177713fafd7cab63aef4e27b79f3ceca80b"
BIN_SIZE = 5891952
BIN_SHA = "a4ab6c57b7f3182a0da39e1874a927a92eed36eb81a620dfa76a8ebb99e8069b"


def path_for(site):
    return Path(site).parent.parent / "whisper-1.9.2-mac" / "whisper.dylib"


def check(path):
    from studio_agent import _plain
    if _plain(path).st_size != BIN_SIZE:
        raise ValueError("SPEECH_HASH_MISMATCH")
    with path.open("rb") as h:
        if hashlib.file_digest(h,"sha256").hexdigest() != BIN_SHA:
            raise ValueError("SPEECH_HASH_MISMATCH")
    return path


def unpack(archive, dest):
    # The distribution also contains symlinks and debug symbols. Copy only one
    # exact regular member, never give the archive control of a destination path.
    from studio_agent_preview import _sha
    if archive.stat().st_size != ZIP_SIZE or _sha(archive) != ZIP_SHA:
        raise ValueError("SPEECH_HASH_MISMATCH")
    with zipfile.ZipFile(archive) as archive_file:
        rows = [x for x in archive_file.infolist() if x.filename == MEMBER]
        if len(rows) != 1 or rows[0].external_attr >> 16 != 0o100755 or rows[0].file_size != BIN_SIZE:
            raise ValueError("SPEECH_HASH_MISMATCH")
        with archive_file.open(rows[0]) as src, dest.open("xb") as out:
            shutil.copyfileobj(src,out,1024**2)
    check(dest).chmod(0o500)


def install(site, *, offline):
    from studio_mac_runtime import intel
    from studio_agent import _directory
    from studio_agent_preview import _local
    if not intel():
        raise ValueError("请选择与当前 Mac 匹配的语音组件。")
    dest = path_for(site)
    _local(dest, optional=True)
    if not os.path.lexists(dest):
        if offline:
            raise ValueError("离线检查需要预先配置本机语音组件。")
        if shutil.disk_usage(site).free < ZIP_SIZE + BIN_SIZE + 32*1024**2:
            raise ValueError("请为语音工具预留至少 90 MiB 磁盘空间。")
        _directory(dest.parent, create=True)
        _local(dest.parent, directory=True)
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".asr-") as tmp:
            source = Path(tmp) / ARCHIVE
            subprocess.run(["/usr/bin/curl","-q","--fail","--location","--proto","=https",
                            "--proto-redir","=https","--connect-timeout","20","--max-time","480",
                            "--max-filesize",str(ZIP_SIZE),"--retry","2","--output",str(source),URL],
                           stdin=subprocess.DEVNULL,check=True,timeout=1500)
            staged = Path(tmp) / dest.name
            unpack(source,staged)
            if not os.path.lexists(dest):
                os.link(staged,dest)
    return check(_local(dest))


# Fields not changed by the adapter retain the library's own defaults. Preserve
# the full layout because whisper_full receives both parameter structs by value.
class Context(c.Structure):
    _fields_ = [("use_gpu",c.c_bool),("flash",c.c_bool),("device",c.c_int),
                ("dtw",c.c_bool),("preset",c.c_int),("top",c.c_int),
                ("head_count",c.c_size_t),("heads",c.c_void_p),("memory",c.c_size_t)]


class Params(c.Structure):
    _fields_ = [
        ("strategy",c.c_int), ("n_threads",c.c_int), ("context_and_time",c.c_int*3),
        ("translate",c.c_bool), ("no_context",c.c_bool), ("no_timestamps",c.c_bool),
        ("single_segment",c.c_bool), ("print_flags",c.c_bool*4), ("token_timestamps",c.c_bool),
        ("thresholds",c.c_float*2), ("max_len",c.c_int), ("split_on_word",c.c_bool),
        ("max_tokens",c.c_int), ("debug",c.c_bool), ("audio_ctx",c.c_int), ("diarize",c.c_bool),
        ("regex",c.c_void_p), ("initial_prompt",c.c_char_p), ("carry",c.c_bool),
        ("tokens",c.c_void_p), ("token_count",c.c_int), ("language",c.c_char_p),
        ("detect_only",c.c_bool), ("suppression",c.c_bool*2), ("threshold_params",c.c_float*7),
        ("best_of",c.c_int), ("beam_size",c.c_int), ("patience",c.c_float),
        ("callbacks_and_data",c.c_void_p*10), ("rules",c.c_void_p),
        ("n_rules",c.c_size_t), ("start_rule",c.c_size_t), ("penalty",c.c_float),
        ("vad",c.c_bool), ("vad_path",c.c_void_p), ("vad_params",c.c_uint32*6)
    ]


def abi():
    return [c.sizeof(Context), c.sizeof(Params),
            *[getattr(Params,n).offset for n in ("n_threads","token_timestamps","max_len",
                                                 "split_on_word","initial_prompt","language","vad")]]


def _library(path):
    if (sys.platform != "darwin" or os.uname().machine != "x86_64"
            or abi() != [48,304,4,28,40,44,72,104,268]):
        raise ValueError("MAC_WHISPER_FEATURE_MISSING")
    checked = check(path)
    try:
        return _bind(c.CDLL(str(checked), mode=c.RTLD_LOCAL))
    except (OSError, AttributeError) as exc:
        raise ValueError("MAC_WHISPER_FEATURE_MISSING") from exc


def _bind(lib):
    def declare(name, result, *args):
        func = getattr(lib, "whisper_" + name)
        func.restype = result
        func.argtypes = list(args)
    ptr = c.c_void_p
    declare("context_default_params_by_ref",c.POINTER(Context))
    declare("free_context_params",None,c.POINTER(Context))
    declare("init_from_file_with_params",ptr,c.c_char_p,Context)
    declare("full_default_params_by_ref",c.POINTER(Params),c.c_int)
    declare("free_params",None,c.POINTER(Params))
    declare("full",c.c_int,ptr,Params,c.POINTER(c.c_float),c.c_int)
    declare("full_lang_id",c.c_int,ptr)
    declare("lang_str",c.c_char_p,c.c_int)
    declare("full_n_segments",c.c_int,ptr)
    declare("full_get_segment_text",c.c_char_p,ptr,c.c_int)
    declare("full_n_tokens",c.c_int,ptr,c.c_int)
    declare("full_get_token_text",c.c_char_p,ptr,c.c_int,c.c_int)
    declare("full_get_token_p",c.c_float,ptr,c.c_int,c.c_int)
    for n in ("t0","t1"):
        declare("full_get_segment_" + n,c.c_int64,ptr,c.c_int)
    declare("free",None,ptr)
    return lib


def _context(lib, model):
    cp = lib.whisper_context_default_params_by_ref()
    if not cp:
        raise ValueError("MAC_WHISPER_FEATURE_MISSING")
    try:
        cp.contents.use_gpu = False
        ctx = lib.whisper_init_from_file_with_params(os.fsencode(model), cp.contents)
    finally:
        lib.whisper_free_context_params(cp)
    if not ctx:
        raise ValueError("MAC_WHISPER_MODEL_FAILED")
    return ctx


def probe(path, model):
    """Load and free the real model inside the network-denied doctor. No user audio."""
    lib = _library(path)
    params = lib.whisper_full_default_params_by_ref(0)
    if not params:
        raise ValueError("MAC_WHISPER_FEATURE_MISSING")
    try:
        if params.contents.strategy != 0 or params.contents.n_threads < 1:
            raise ValueError("MAC_WHISPER_FEATURE_MISSING")
    finally:
        lib.whisper_free_params(params)
    lib.whisper_free(_context(lib, model))


def _tokens(lib, ctx, segment):
    n = lib.whisper_full_n_tokens(ctx, segment)
    if not 0 <= n <= 65536:
        raise ValueError("SPEECH_ENGINE_FAILED")
    tokens = []
    for j in range(n):
        word = lib.whisper_full_get_token_text(ctx, segment, j)
        if word is None:
            raise ValueError("SPEECH_ENGINE_FAILED")
        if not word.strip() or word.strip().startswith(b"[_"):
            continue
        p = lib.whisper_full_get_token_p(ctx, segment, j)
        if not math.isfinite(p) or not 0 <= p <= 1:
            raise ValueError("SPEECH_ENGINE_FAILED")
        # Individual tokens can split a UTF-8 character. Only use them for
        # confidence scoring. Caption text always comes from complete segments.
        tokens.append({"text": word.decode("utf-8", "replace"), "p": p})
    return tokens


def _samples(wav):
    pcm = array("f")
    with wave.open(str(wav),"rb") as audio:
        n = audio.getnframes()
        if not (audio.getframerate()==16000 and audio.getsampwidth()==2 and audio.getnchannels()==1
                and 0 < n <= 3*3600*16000 and pcm.itemsize==4):
            raise ValueError("SPEECH_BAD_TIMING")
        while block := audio.readframes(65536):
            pcm.extend(x / 32768.0 for x in array("h",block))
        if len(pcm)!=n:
            raise ValueError("SPEECH_BAD_TIMING")
    return pcm


def transcribe(path, model, wav, language):
    from media_policy import require_isolated
    require_isolated()
    lib = _library(path)
    pcm = _samples(wav)
    ctx = _context(lib, model)
    try:
        params = lib.whisper_full_default_params_by_ref(0)
        if not params:
            raise ValueError("SPEECH_ENGINE_FAILED")
        try:
            p = params.contents
            p.n_threads = 2
            p.language = language.encode("ascii")
            p.token_timestamps, p.max_len, p.split_on_word = True,42,True
            p.print_flags[:] = [False]*4
            if language == "zh":
                p.initial_prompt = "这是一段用简体中文记录的普通话访谈。".encode()
            samples = (c.c_float * len(pcm)).from_buffer(pcm)
            if lib.whisper_full(ctx, p, samples, len(pcm)) != 0:
                raise ValueError("SPEECH_ENGINE_FAILED")
        finally:
            lib.whisper_free_params(params)
        count = lib.whisper_full_n_segments(ctx)
        detected = lib.whisper_full_lang_id(ctx)
        code = lib.whisper_lang_str(detected) if detected >= 0 else None
        if not code or not 0 <= count <= 100000:
            raise ValueError("SPEECH_ENGINE_FAILED")
        rows = []
        for i in range(count):
            text = lib.whisper_full_get_segment_text(ctx,i)
            if text is None:
                raise ValueError("SPEECH_ENGINE_FAILED")
            # whisper.cpp uses 10 ms ticks. The shared worker expects integer milliseconds.
            rows.append({"text":text.decode("utf-8"), "tokens":_tokens(lib, ctx, i), "offsets":{
                "from":10*lib.whisper_full_get_segment_t0(ctx,i),
                "to":10*lib.whisper_full_get_segment_t1(ctx,i)}})
        return {"transcription":rows,"result":{"language":code.decode("ascii")}}
    finally:
        lib.whisper_free(ctx)
