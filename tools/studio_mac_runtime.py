"""Operator-owned macOS setup. The planning and MCP paths never install software."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

import studio_agent as agent
import studio_agent_preview as preview
from studio_speech_runtime import packages

CODE = Path(__file__).resolve().parents[1]
BREW = (Path("/opt/homebrew"), Path("/usr/local"))
MODEL = "ggml-small.bin"
MAC_MODE = "MACOS_LOCAL_SANDBOX_V1"
MAC_SCOPE = "mac-interview-preview-v1"
TOOLS = {"ffmpeg": ("ffmpeg-full",), "ffprobe": ("ffmpeg-full",),
         "whisper-cli": ("whisper.cpp", "whisper-cpp")}


def site_path(home=None):
    """Different checkouts get separate plans, permits and registrations."""
    base = Path.home() if home is None else Path(home)
    key = hashlib.sha256(str(CODE).encode("utf-8")).hexdigest()[:16]
    return base / "Library" / "Application Support" / "Director Video Studio" / "Mac" / "sites" / key


def workspace(site):
    return agent._workspace(Path(site) / "agents", create=True)


def _darwin():
    if sys.platform != "darwin":
        raise ValueError("Mac 媒体配置只能在 macOS 上运行。")


def _mount_flags(path):
    """Darwin sys/mount.h __DARWIN_STRUCT_STATFS64, Intel and Apple silicon."""
    import ctypes as c
    class StatFS(c.Structure):
        _fields_ = [("bsize", c.c_uint32), ("iosize", c.c_int32),
                    ("counts", c.c_uint64 * 5), ("fsid", c.c_int32 * 2),
                    ("owner", c.c_uint32), ("kind", c.c_uint32), ("flags", c.c_uint32),
                    ("tail", c.c_ubyte * 4096)]
    libc = c.CDLL(None, use_errno=True)
    statfs = getattr(libc, "statfs$INODE64", None) or getattr(libc, "statfs64", None)
    if statfs is None and os.uname().machine == "arm64":
        statfs = libc.statfs
    if statfs is None:
        raise ValueError("无法确认磁盘是否为本机存储。")
    statfs.argtypes = [c.c_char_p, c.POINTER(StatFS)]
    statfs.restype = c.c_int
    record = StatFS()
    if statfs(os.fsencode(path), c.byref(record)) != 0:
        raise OSError(c.get_errno(), "无法确认本机卷。")
    return record.flags


def require_local_volume(path):
    path = Path(path)
    while not path.exists():
        if path.parent == path:
            raise ValueError("找不到本机磁盘。")
        path = path.parent
    if not _mount_flags(path) & 0x1000:  # MNT_LOCAL
        raise ValueError("请使用本机磁盘或本地外接盘，不能读取网络共享。")


def _executable(path):
    path = path.resolve(strict=True)
    if not path.is_file() or not os.access(path, os.X_OK) or path.stat().st_mode & 0o002:
        raise ValueError("工具缺失、权限不安全或不可执行。")
    return path


def brew_path():
    for root in BREW:
        src = root / "bin" / "brew"
        if src.is_file() and _executable(src).is_relative_to(root):
            return src
    return None


def find_tool(name):
    """Never take an executable from PATH, a project directory or the selected film."""
    for root in BREW:
        for formula in TOOLS[name]:
            candidate = root / "opt" / formula / "bin" / name
            if not candidate.is_file():
                continue
            exe = _executable(candidate)
            if (any(exe.is_relative_to(root / "Cellar" / q) for q in TOOLS[name])
                    and exe.name == name and exe.parent.name == "bin"):
                return exe
    raise ValueError("未找到可用的 Homebrew 工具 " + name)


def model_path(site):
    return Path(site).parent.parent / "models" / MODEL


def _model_digest(site):
    path = preview._local(model_path(site))
    lock = packages()["model"]
    if path.stat().st_size != lock["size"] or preview._sha(path) != lock["sha256"]:
        raise ValueError("语音模型校验失败。原文件已保留，请另行核对。")
    return lock["sha256"]


def _get_model(site, *, source=None):
    path = model_path(site)
    if os.path.lexists(path):
        return _model_digest(site)
    lock = packages()["model"]
    if shutil.disk_usage(site).free < lock["size"] + 64 * 1024**2:
        raise ValueError("可用空间不足，无法保存语音模型。")
    agent._directory(path.parent, create=True)
    preview._local(path.parent, directory=True)
    stage = path.with_name(".model-" + secrets.token_hex(12))
    try:
        if source is not None:
            src = preview._local(source)
            if src.stat().st_size != lock["size"]:
                raise ValueError("离线模型文件大小不符。")
            with src.open("rb") as inp, stage.open("xb") as out:
                shutil.copyfileobj(inp, out, 1024**2)
        else:
            url = lock["urls"][0]
            if url != "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.bin":
                raise ValueError("请复查模型来源。")
            subprocess.run(["/usr/bin/curl", "-q", "--fail", "--location", "--proto", "=https",
                            "--proto-redir", "=https", "--max-filesize", str(lock["size"]),
                            "--connect-timeout", "20", "--retry", "2", "--max-time", "1800",
                            "--output", str(stage), url], check=True, timeout=1900,
                           stdin=subprocess.DEVNULL, cwd=path.parent)
        if stage.stat().st_size != lock["size"] or preview._sha(stage) != lock["sha256"]:
            raise ValueError("模型大小或摘要不符，未启用。")
        # Atomic creation with no replacement under competing installers.
        os.link(stage, path)
    finally:
        stage.unlink(missing_ok=True)
    return _model_digest(site)


def inspect_setup(site, speech=False):
    """The installation plan is local metadata. Never execute the candidate tools here."""
    missing = []
    for name in ("ffmpeg", "ffprobe", "whisper-cli"):
        if name == "whisper-cli" and not speech:
            continue
        try:
            find_tool(name)
        except (ValueError, OSError):
            formula = TOOLS[name][0]
            if formula not in missing:
                missing.append(formula)
    model_bytes = packages()["model"]["size"] if speech and not model_path(site).is_file() else 0
    return {"formulas": missing, "brew_found": bool(brew_path()), "model_bytes": model_bytes,
            "speech": speech, "sandbox_present": Path("/usr/bin/sandbox-exec").is_file()}


def _manifest(site, speech):
    files = {}
    for name in ("ffmpeg", "ffprobe", "whisper-cli") if speech else ("ffmpeg", "ffprobe"):
        path = find_tool(name)
        files[name] = {"path": str(path), "sha256": preview._sha(path)}
    if Path(files["ffmpeg"]["path"]).parent != Path(files["ffprobe"]["path"]).parent:
        raise ValueError("FFmpeg 和 ffprobe 不属于同一安装目录。")
    result = {"scope": MAC_SCOPE, "files": files}
    if speech:
        result["model_sha256"] = _model_digest(site)
    return result


def _encoded(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _configuration(site, manifest):
    folder = site / "runtimes" / hashlib.sha256(_encoded(manifest)).hexdigest()[:32]
    return {"mac_scope": MAC_SCOPE, "code_root": str(CODE),
            "python": str(Path(sys.executable).resolve()), "production_root": str(site),
            "installed_runtime": str(folder), "heavy_lock": str(site.parent.parent / "heavy.lock"),
            "director_jobs": str(site / "jobs"), "reviewer_jobs": str(site / "reviews"),
            "asr_threads": 2, "asr_timeout_seconds": 1740}


def verify(config, *, speech=False):
    """A registration binds a known directory, executables and optional model for this site."""
    _darwin()
    config = preview._local(config)
    site = config.parent
    if config.name != "preview.json" or site.parent.name != "sites" or site.is_relative_to(CODE):
        raise ValueError("无效的工作室配置位置。")
    doc = agent._decode(agent._read(config, 65536))
    runtime = Path(doc["installed_runtime"])
    if (runtime.parent != site / "runtimes" or not re.fullmatch("[0-9a-f]{32}", runtime.name)):
        raise ValueError("媒体工具目录已变化，请重新配置。")
    data = agent._read(preview._local(runtime / "installed-tools.json"), 65536)
    manifest = agent._decode(data)
    has_speech = "model_sha256" in manifest
    if (doc != _configuration(site, manifest) or data != _encoded(manifest)
            or data != _encoded(_manifest(site, has_speech))):
        raise ValueError("工具版本、配置或校验值已变化，请重新确认配置。")
    if speech and not has_speech:
        raise ValueError("请先启用本机语音识别。")
    return manifest


def _register(site, manifest):
    doc = _configuration(site, manifest)
    folder = Path(doc["installed_runtime"])
    for path in (folder.parent, folder):
        agent._directory(path, create=True)
    target = folder / "installed-tools.json"
    if not os.path.lexists(target):
        preview._exclusive(target, _encoded(manifest))
    if agent._read(target, 65536) != _encoded(manifest):
        raise ValueError("运行时清单不一致。未覆盖原件。")
    config = site / "preview.json"
    current = agent._read(config, 65536) if os.path.lexists(config) else None
    if current == _encoded(doc):
        return
    if current is not None:
        if agent._decode(current).get("mac_scope") != MAC_SCOPE:
            raise ValueError("此处已有其他配置。原文件已保留。")
        preview._exclusive(site / ("preview-backup-" + secrets.token_hex(8) + ".json"), current)
    stage = site / ("preview-install-" + secrets.token_hex(8) + ".json")
    preview._exclusive(stage, _encoded(doc))
    if (agent._read(config, 65536) if os.path.lexists(config) else None) != current:
        raise ValueError("配置已在其他窗口发生变化。")
    os.replace(stage, config)


def install(site, plan, *, confirmed=False, model=None, offline=False):
    """Only the local UI can pass the operator decision. No CLI, MCP or automatic model download."""
    _darwin()
    if confirmed is not True or plan != inspect_setup(site, plan["speech"]):
        raise ValueError("请重新核对当前安装步骤并确认。")
    if not plan["sandbox_present"]:
        raise ValueError("系统缺少隔离工具，保留文字工作室功能。")
    if plan["formulas"]:
        if offline or not plan["brew_found"]:
            raise ValueError("缺少 Homebrew 或媒体组件，先完成 Homebrew 配置。")
        env = {key: os.environ[key] for key in ("HOME", "TMPDIR", "USER", "LANG", "LOGNAME") if key in os.environ}
        env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOMEBREW_NO_ANALYTICS="1",
                   HOMEBREW_NO_INSTALL_CLEANUP="1", HOMEBREW_NO_AUTO_UPDATE="1")
        subprocess.run([str(brew_path()), "install", *plan["formulas"]], cwd=site, check=True,
                       stdin=subprocess.DEVNULL, env=env, timeout=2400)
    if plan["speech"]:
        if offline and model is None and not model_path(site).is_file():
            raise ValueError("请提供离线模型文件。")
        _get_model(site, source=model)
    manifest = _manifest(site, plan["speech"])
    from studio_mac_guard import doctor
    proof = doctor(site, manifest)
    if proof.get("status") != "PASS":
        raise ValueError("本机媒体隔离检测未通过，仍可使用文字选段。")
    _register(site, manifest)
    verify(site / "preview.json", speech=plan["speech"])
    return {"status": "MEDIA_READY", "speech": plan["speech"], "isolation": proof["status"]}
