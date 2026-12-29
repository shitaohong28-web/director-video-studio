"""Fail-closed macOS adapter for the two local interview workers only.

The launcher builds a fresh deny-by-default profile for each process group.
No credentials, permissions database edits, elevated installation or server.
A Windows receipt and a Seatbelt receipt are never interchangeable.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
from studio_mac_runtime import CODE, MAC_MODE, BREW, model_path

SB = "/usr/bin/sandbox-exec"
_ALLOWED = {"transcribe": "TRANSCRIPT_READY", "interview-draft": "DRAFT_ONLY",
            "doctor": "TOOLS_VERIFIED", "fixture": "SYNTHETIC_READY"}
_PYTHON = Path(sys.executable).resolve()
MEMORY_ERRORS = {
    "MAC_MEMORY_EXCEEDED": "本次处理已超出内存预算。请缩短素材或降低原片分辨率再试。",
    "MAC_MEMORY_UNVERIFIED": "无法读取本次任务的内存用量，已停止处理。请核对系统版本和运行环境。",
}
_BASIC = """(version 1)
(deny default)
(allow process-fork)
(allow signal (target same-sandbox))
(allow process-info* (target same-sandbox))
(allow sysctl-read)
(allow file-read-metadata)
; dyld/ignition opens the root directory before Python starts. Literal only.
(allow file-read* (literal "/"))
(allow file-read* file-map-executable (subpath "/System") (subpath "/usr/lib"))
(allow file-read* (subpath "/usr/share")
 (subpath "/Library/Fonts") (subpath "/private/var/db/dyld")
 (literal "/private/etc/localtime") (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read* file-write-data (literal "/dev/null"))
(allow mach-lookup (global-name "com.apple.system.logger")
 (global-name "com.apple.FontObjectsServer") (global-name "com.apple.fonts"))
(deny network*)
"""


def profile(output, binaries, *, source=None, model=None, history=None, library=None):
    """Paths are literal -D parameters, including quotes, newlines and parentheses."""
    args, lines = [], [_BASIC]
    def rule(cap, selector, p):
        p = Path(p)
        if not p.is_absolute() or ".." in p.parts or p.parent == p:
            raise ValueError("拒绝宽泛的隔离目录。")
        tag = "ITEM" + str(len(args))
        lines.append('(' + cap + ' (' + selector + ' (param "' + tag + '")))')
        args.extend(["-D", tag + "=" + str(p)])
    base = Path(sys.base_prefix).resolve()
    if base == Path.home() or base in CODE.parents or base == CODE:
        raise ValueError("工作室路径和运行时必须分离。")
    rule("allow file-read*", "subpath", CODE)
    rule("allow file-read* file-map-executable", "subpath", base)
    for root in BREW:
        for name in ("Cellar", "opt", "lib", "share/fonts", "etc/fonts"):
            cap = "allow file-read* file-map-executable" if name in ("Cellar", "opt", "lib") else "allow file-read*"
            rule(cap, "subpath", root / name)
    executables = {_PYTHON, *map(Path, binaries)}
    framework = base / "Resources/Python.app/Contents/MacOS/Python"
    if framework.is_file() and framework.resolve() == framework:
        executables.add(framework)
    for exe in sorted(executables, key=str):
        rule("allow file-read* file-map-executable process-exec", "literal", exe)
    if library is not None:
        rule("allow file-read* file-map-executable", "literal", library)
    for p in (source, model, history):
        if p is not None:
            rule("allow file-read*", "literal", p)
    rule("allow file-read* file-write*", "subpath", output)
    return [SB, *args, "-p", "\n".join(lines)]


def _deny_test(canary):
    # Verify an OS permission failure. Unreachable network, refused connection
    # and unavailable IPv6 are not sufficient evidence of a sandbox.
    if sys.platform != "darwin":
        raise RuntimeError("MAC_UNVERIFIED")
    blocked = {}
    for name, endpoint in (("loopback", "127.0.0.1"), ("external", "192.0.2.1")):
        try:
            with socket.socket() as sock:
                sock.settimeout(1)
                err = sock.connect_ex((endpoint, 9))
        except OSError as exc:
            err = exc.errno
        if err not in (errno.EPERM, errno.EACCES):
            raise RuntimeError("MAC_NETWORK_UNVERIFIED")
        blocked[name] = err
    for mode in (os.O_RDONLY, os.O_WRONLY):
        try:
            fd = os.open(canary, mode)
        except PermissionError:
            continue
        os.close(fd)
        raise RuntimeError("MAC_FILES_UNVERIFIED")
    return {"pid": os.getpid(), "network": blocked, "read_denied": True, "write_denied": True}


def _check_probe(data):
    if (not isinstance(data, dict) or type(data.get("pid")) is not int or data["pid"] <= 0
            or data.get("read_denied") is not True or data.get("write_denied") is not True):
        raise ValueError("MAC_FILES_UNVERIFIED")
    for name in ("loopback", "external"):
        e = data["network"][name]
        if type(e) is not int or e not in (errno.EPERM, errno.EACCES):
            raise ValueError("MAC_NETWORK_UNVERIFIED")


def verify_receipt(receipt, component):
    proof = receipt["preflight"]
    memory = receipt["memory"]
    if (memory["policy"] != "GROUP_RSS_SAMPLED"
            or any(type(memory[k]) is not int for k in ("budget_mib", "samples", "peak_bytes"))
            or not 256 <= memory["budget_mib"] <= 4096 or memory["samples"] < 0
            or not 0 <= memory["peak_bytes"] <= memory["budget_mib"] * 1024**2
            or bool(memory["samples"]) != bool(memory["peak_bytes"])):
        raise ValueError("MAC_MEMORY_UNVERIFIED")
    if (sys.platform != "darwin" or component not in _ALLOWED or receipt.get("mode") != MAC_MODE
            or receipt["status"] != "PASS" or receipt["result"]["status"] != _ALLOWED[component]
            or receipt["component"] != component or receipt["acl_cleanup"] != "NO_GRANTS"
            or receipt["process_cleanup"] != "EXITED" or type(receipt["exit_code"]) is not int
            or receipt["exit_code"] != 0 or proof["parent"]["pid"] == proof["child"]["pid"]
            or not re.fullmatch(r"[a-f0-9]{64}", receipt["profile_sha256"])):
        raise ValueError("MAC_ISOLATION_FAILED")
    _check_probe(proof["parent"])
    _check_probe(proof["child"])


def _probe_tools(speech):
    for name, flags, marker in (
            ("OVS_FFMPEG_PATH", ["-filters"], " ass "),
            ("OVS_FFMPEG_PATH", ["-encoders"], "libx264 "),
            ("OVS_FFPROBE_PATH", ["-version"], "ffprobe version")):
        value = subprocess.run([os.environ[name], "-hide_banner", *flags],
                               capture_output=True, timeout=35, check=True)
        if marker not in value.stdout.decode("utf-8", "replace"):
            raise ValueError("MAC_FFMPEG_FEATURE_MISSING")
    if speech and os.environ.get("VIDEO_MAC_LIB") == "1":
        from studio_mac_whisper import probe
        probe(Path(os.environ["VIDEO_WHISPER_CLI"]), Path(os.environ["VIDEO_WHISPER_MODEL"]))
    elif speech:
        try:
            value = subprocess.run([os.environ["VIDEO_WHISPER_CLI"], "--help"],
                                   capture_output=True, timeout=35, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("MAC_WHISPER_FEATURE_MISSING") from exc
        if b"-ojf" not in value.stdout + value.stderr:
            raise ValueError("MAC_WHISPER_FEATURE_MISSING")
        _probe_cli_model()
    print(json.dumps({"status": "TOOLS_VERIFIED"}))


def _probe_cli_model():
    """Check the actual model and timed JSON path on one second of generated silence."""
    import wave
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="model-") as root:
        with wave.open(str(Path(root) / "probe.wav"), "wb") as f:
            f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            f.writeframes(bytes(32000))
        try:
            subprocess.run([os.environ["VIDEO_WHISPER_CLI"], "-m", os.environ["VIDEO_WHISPER_MODEL"],
                            "-f", "probe.wav", "-t", "2", "-ng", "-l", "en", "-ojf", "-of", "probe"],
                           cwd=root, capture_output=True, stdin=subprocess.DEVNULL, check=True, timeout=100)
            result = json.loads((Path(root) / "probe.json").read_bytes())
            if not isinstance(result, dict) or not isinstance(result.get("transcription"), list):
                raise ValueError()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError("MAC_WHISPER_MODEL_FAILED") from exc


def _worker():
    # No file or network endpoint from a model is accepted here.
    if sys.platform != "darwin":
        raise RuntimeError("MAC_UNVERIFIED")
    canary = os.environ["DIRECTOR_DENY_PROBE"]
    parent = _deny_test(canary)
    if sys.argv[1:] == ["--child"]:
        print(json.dumps(parent))
        return
    child = subprocess.run([str(_PYTHON), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "--child"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=True)
    evidence = {"parent": parent, "child": json.loads(child.stdout)}
    for proof in evidence.values():
        _check_probe(proof)
    print(json.dumps(evidence), flush=True)
    component = sys.argv[1]
    if component == "doctor":
        _probe_tools("VIDEO_WHISPER_CLI" in os.environ)
        return
    if component == "fixture":
        # Constant synthetic source exclusively for the downloadable package smoke test.
        subprocess.run([os.environ["OVS_FFMPEG_PATH"], "-nostdin", "-n", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25:duration=48",
                        "-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.24:sample_rate=48000:duration=48:seed=52",
                        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "sample.mp4"], timeout=120, check=True)
        print(json.dumps({"status": "SYNTHETIC_READY"}))
        return
    if component not in ("transcribe", "interview-draft"):
        raise ValueError("MAC_UNSUPPORTED_COMPONENT")
    import runpy
    import resource
    cap = int(os.environ["VIDEO_MAC_FILE_CAP"])
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))
    sys.path.insert(0, str(CODE / "modules/video-reviewer-agent"))
    import media_policy
    media_policy.activate_mac_worker(evidence)
    media_policy.python_network_deny()
    from studio_local import ENTRIES
    entry = CODE / ENTRIES[component]
    sys.argv = [str(entry), *sys.argv[2:]]
    runpy.run_path(str(entry), run_name="__main__")


@contextlib.contextmanager
def _serial(site):
    import fcntl
    lock = site.parent.parent / "heavy.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(fd).st_nlink != 1:
            raise ValueError("MAC_LOCK_INVALID")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _group_meter():
    """Darwin libproc, PROC_PGRP_ONLY and PROC_PIDTASKINFO. Only our new process group."""
    import ctypes as c
    class TaskInfo(c.Structure):
        _fields_ = [("virtual", c.c_uint64), ("resident", c.c_uint64),
                    ("times", c.c_uint64 * 4), ("counters", c.c_int32 * 12)]
    try:
        api = c.CDLL("/usr/lib/libproc.dylib")
        api.proc_listpids.argtypes = [c.c_uint32, c.c_uint32, c.c_void_p, c.c_int]
        api.proc_listpids.restype = c.c_int
        api.proc_pidinfo.argtypes = [c.c_int, c.c_int, c.c_uint64, c.c_void_p, c.c_int]
        api.proc_pidinfo.restype = c.c_int
    except (AttributeError, OSError) as exc:
        raise ValueError("MAC_MEMORY_UNVERIFIED") from exc
    pids = (c.c_int * 256)()
    def sample(group):
        size = api.proc_listpids(2, group, pids, c.sizeof(pids))
        if size <= 0 or size >= c.sizeof(pids) or size % c.sizeof(c.c_int):
            return None
        total = 0
        for pid in pids[:size // c.sizeof(c.c_int)]:
            if pid <= 0:
                continue
            info = TaskInfo()
            try:
                if os.getpgid(pid) != group:
                    continue
                if api.proc_pidinfo(pid, 4, 0, c.byref(info), c.sizeof(info)) != c.sizeof(info):
                    if os.getpgid(pid) == group:
                        return None
                    continue
            except ProcessLookupError:
                continue
            total += info.resident
        return total or None
    return sample


def _run(cmd, env, output, timeout, memory):
    # This is a sampled budget, separate from the kernel's per-file limit.
    sample = _group_meter()
    p = subprocess.Popen(cmd, cwd=output, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, start_new_session=True, env=env)
    try:
        deadline = time.monotonic() + timeout
        failures = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                out, err = p.communicate(timeout=min(0.25, remaining))
                break
            except subprocess.TimeoutExpired:
                if p.poll() is not None:
                    continue
                rss = sample(p.pid)
                if rss is None:
                    failures += 1
                    if failures >= 3:
                        raise ValueError("MAC_MEMORY_UNVERIFIED")
                    continue
                failures = 0
                memory["samples"] += 1
                memory["peak_bytes"] = max(memory["peak_bytes"], rss)
                if rss > memory["budget_mib"] * 1024**2:
                    raise ValueError("MAC_MEMORY_EXCEEDED")
    finally:
        # No persistent grants exist. Reap any children after success, error or timeout.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        p.stdout.close()
        p.stderr.close()
    return p.returncode, out, err


def _prepare_history(site):
    """Refresh only the verified site's registered jobs, never the new draft or another profile."""
    import studio_agent_preview as preview
    director = str(CODE / "modules/video-director-agent")
    if director not in sys.path:
        sys.path.insert(0, director)
    from topic_guard import history
    from work_index import save_index
    jobs = site / "jobs"
    target = site / "works_index.json"
    if jobs.is_symlink() or target.is_symlink():
        raise ValueError("MAC_HISTORY_INVALID")
    roots = [preview._local(jobs, directory=True)] if jobs.exists() else []
    if target.exists():
        preview._local(target)
    records = history(roots=roots, include_index=False)
    save_index(records, {"roots": list(map(str, roots)), "legacy_outputs": 0,
                         "scan_completed": True, "media_decoded": False,
                         "missing_files_do_not_erase_completion": True}, target=target)
    return target


def run(site, manifest, output, component, args=(), source=None, timeout=180, memory_mib=2048):
    from studio_mac_runtime import _darwin
    _darwin()
    if component not in _ALLOWED or not Path(SB).is_file():
        raise ValueError("MAC_SANDBOX_UNAVAILABLE")
    paths = {k: Path(v["path"]) for k, v in manifest["files"].items()}
    library = paths.pop("whisper-lib", None)
    speech = component in ("transcribe", "doctor") and ("whisper-cli" in paths or library is not None)
    if not speech:
        paths.pop("whisper-cli", None)
        library = None
    if component == "transcribe" and not speech:
        raise ValueError("MAC_SPEECH_MISSING")
    model = model_path(site) if speech else None
    # Do not grant the whole site or user directory. A new private output is
    # writable; the original and the optional model get read-only literals.
    if (not output.is_relative_to(site) or output == site or output != output.resolve(strict=True)
            or output.is_relative_to(CODE) or source is not None and source.is_relative_to(output)):
        raise ValueError("MAC_OUTPUT_UNSAFE")
    temp = output / "temp"
    temp.mkdir(mode=0o700, exist_ok=True)
    if temp.is_symlink() or temp.resolve() != temp:
        raise ValueError("MAC_TEMP_UNSAFE")
    env = dict(LANG="en_US.UTF-8", LC_CTYPE="UTF-8", TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp),
               PATH=str(paths["ffmpeg"].parent), HOME=str(output), USERPROFILE=str(output),
               OVS_FFMPEG_PATH=str(paths["ffmpeg"]), OVS_FFPROBE_PATH=str(paths["ffprobe"]),
               VIDEO_DIRECTOR_WORKSPACE=str(CODE), VIDEO_STUDIO_OUTPUT_ROOT=str(output),
               VIDEO_DIRECTOR_JOBS=str(output / "jobs"), VIDEO_DIRECTOR_INDEX_ONLY="1",
               VIDEO_DIRECTOR_WORK_INDEX=str(output / "work-index.json"),
               VIDEO_DIRECTOR_HOME=str(output / "profile"), VIDEO_DIRECTOR_PYTHON=str(_PYTHON),
               VIDEO_REVIEWER_JOBS=str(output / "reviewer-jobs"), VIDEO_SOURCE_REGISTRY=str(output / "source_registry.json"),
               VIDEO_SOURCE_REVIEW_ROOT=str(output / "reviewer-jobs"), VIDEO_HEAVY_LOCK=str(output / "worker.lock"),
               VIDEO_MAC_FILE_CAP=str(8 * 1024**3), HF_HUB_OFFLINE="1", OMP_NUM_THREADS="2",
               DO_NOT_TRACK="1", HF_HUB_DISABLE_TELEMETRY="1", TRANSFORMERS_OFFLINE="1")
    if source:
        env["VIDEO_IMPORT_SOURCE"] = str(source)
    if speech:
        engine = "whisper-lib" if library else "whisper-cli"
        if library:
            env["VIDEO_MAC_LIB"] = "1"
        env.update(VIDEO_WHISPER_MODEL=str(model), VIDEO_WHISPER_CLI=str(library or paths["whisper-cli"]),
                   VIDEO_MAC_CLI_HASH=manifest["files"][engine]["sha256"],
                   VIDEO_ASR_TIMEOUT=str(min(1740, timeout)), VIDEO_WHISPER_THREADS="2")
    history = site / "works_index.json" if component == "interview-draft" else None
    sb = profile(output, paths.values(), source=source, model=model, history=history, library=library)
    if type(memory_mib) is not int or not 256 <= memory_mib <= 4096:
        raise ValueError("MAC_MEMORY_BUDGET")
    memory = {"policy": "GROUP_RSS_SAMPLED", "budget_mib": memory_mib, "samples": 0, "peak_bytes": 0}
    receipt = {"mode": MAC_MODE, "component": component, "status": "FAIL", "acl_cleanup": "NO_GRANTS",
               "memory": memory,
               "profile_sha256": hashlib.sha256(json.dumps(sb).encode()).hexdigest()}
    with _serial(site), tempfile.NamedTemporaryFile(dir=site, prefix="deny-") as canary:
        if history is not None:
            env["VIDEO_DIRECTOR_WORK_INDEX"] = str(_prepare_history(site))
        env["DIRECTOR_DENY_PROBE"] = canary.name
        cmd = [*sb, str(_PYTHON), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), component, *args]
        try:
            code, raw, err = _run(cmd, env, output, timeout, memory)
        except subprocess.TimeoutExpired:
            return {**receipt, "process_cleanup": "EXITED", "worker_error": "MAC_WORKER_TIMEOUT"}
        except ValueError as exc:
            if str(exc) not in MEMORY_ERRORS:
                raise
            return {**receipt, "process_cleanup": "EXITED", "worker_error": str(exc)}
        receipt.update(process_cleanup="EXITED", exit_code=code)
    if code or len(raw) > 2 * 1024 * 1024:
        # Do not forward raw stderr, which may contain personal filenames.
        reason = re.findall(rb"\b(?:MAC|SPEECH)_[A-Z_]{3,70}\b", err[-4096:])
        failure = "MAC_RUNTIME_START" if code < 0 and not raw else "MAC_WORKER_FAILED"
        return {**receipt, "worker_error": reason[-1].decode() if reason else failure}
    lines = raw.splitlines()
    receipt.update(status="PASS", preflight=json.loads(lines[0]), result=json.loads(lines[-1]))
    verify_receipt(receipt, component)
    return receipt


def doctor(site, manifest):
    with tempfile.TemporaryDirectory(dir=site, prefix="probe-") as d:
        return run(site, manifest, Path(d), "doctor")


def launch(a, on_attempt):
    """studio_local only. Recheck all task boundaries outside the restricted child."""
    import studio_agent_preview as preview
    from studio_local import validate_draft_target
    from studio_mac_runtime import verify
    if (a.component not in ("transcribe", "interview-draft") or a.write_job or a.code_root
            or a.revoke or a.isolated_worker or not a.config or not a.output_root or len(a.media) != 1
            or not 1 <= a.timeout <= 1800 or not 256 <= a.memory_mib <= 4096):
        raise ValueError("Mac 版仅支持工作室内发起的访谈试剪与本机字幕。")
    config = preview._local(a.config)
    site = config.parent
    output = preview._local(a.output_root, directory=True)
    source = preview._local(a.media[0])
    if source.is_relative_to(CODE) or source.is_relative_to(output):
        raise ValueError("MAC_INPUT_UNSAFE")
    speech = a.component == "transcribe"
    manifest = verify(config, speech=speech)
    if speech:
        from studio_speech_worker import LANGUAGES
        if (output.parent != site / "transcripts" or not re.fullmatch("asr-[a-f0-9]{16}", output.name)
                or any(output.iterdir()) or len(a.args) != 4 or a.args[0] != "--language"
                or a.args[1] not in LANGUAGES or a.args[2] != "--source-sha256"
                or preview._sha(source) != a.args[3]):
            raise ValueError("SPEECH_INPUT_CHANGED")
    else:
        if (output.name != "preview" or output.parent.parent != site / "agents" / "runs"
                or not re.fullmatch("[a-f0-9]{20}", output.parent.name)
                or len(a.args) != 3 or not a.args[0].startswith("--rights-basis=")
                or not a.args[1].startswith("--timebase-evidence=") or a.args[2] != "--preview"
                or validate_draft_target(output, source) != source):
            raise ValueError("MAC_DRAFT_INVALID")
    on_attempt()
    receipt = run(site, manifest, output, a.component, a.args, source, a.timeout, a.memory_mib)
    if receipt["status"] == "PASS" and verify(config, speech=speech) != manifest:
        raise ValueError("MAC_RUNTIME_CHANGED")
    print(json.dumps(receipt))
    return 0 if receipt["status"] == "PASS" else 2


if __name__ == "__main__":
    _worker()
