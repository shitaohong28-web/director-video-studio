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
import tempfile
import zipfile

import studio_agent as agent
import studio_agent_preview as preview
from studio_speech_runtime import packages

CODE = Path(__file__).resolve().parents[1]
BREW = (Path("/opt/homebrew"), Path("/usr/local"))
MODEL = "ggml-small.bin"
MAC_MODE = "MACOS_LOCAL_SANDBOX_V1"
MAC_SCOPE = "mac-interview-preview-v1"
BREW_RELEASE = "7.0.23"
BREW_PKG = (164782107,"29eee03b68ddb42bac6cb7ae153ed813fd13218b07135ca854c92e5aa17ea582")
TOOLS = {"ffmpeg": ("ffmpeg-full",), "ffprobe": ("ffmpeg-full",),
         "whisper-cli": ("whisper.cpp", "whisper-cpp")}
# evermeet.cx is linked by ffmpeg.org. Both ZIPs were verified against the
# publisher's OpenPGP primary fingerprint 20F6EA3E0CFD6B4C53447A73476C4B611A660874.
# ZIP length and SHA-256, then unpacked length and SHA-256. Never run the archive.
INTEL = {
    "ffmpeg": (26555632, "9962f7b3c01af9ac89673c91df9ef998343a280ac0857c295e2d2a301820598a",
               81778888, "1e3026f19f8b8d67c5fa0987aa3bac376d45c7b0e0485dc22515fc011546f8c2"),
    "ffprobe": (26451133, "fe81b028c213d6387a5c6b315692b3ceddcd31eb6dae55bbcae257a862573918",
                81576216, "272759075855b9d34a37b60dfef2274f599f12fe97735019aa5c763a2bf89e75"),
}


def intel():
    return sys.platform == "darwin" and os.uname().machine == "x86_64"


def _static_dir(site):
    return Path(site).parent.parent / "ffmpeg-9.1-intel"


def _checked_file(path, size, sha):
    plain = preview._local(path)
    if plain.stat().st_size != size or preview._sha(plain) != sha:
        raise ValueError("Intel 媒体工具校验失败。未启用或替换原文件。")
    return plain


def _static_pair(folder):
    preview._local(folder, directory=True)
    if {p.name for p in folder.iterdir()} != set(INTEL):
        raise ValueError("Intel 媒体目录不完整或包含额外文件，请保留原件并检查。")
    return {k: _executable(_checked_file(folder / k, *v[2:])) for k, v in INTEL.items()}


def _unpack_tool(archive, staged, name):
    size, digest, raw_size, raw_digest = INTEL[name]
    _checked_file(archive, size, digest)
    with zipfile.ZipFile(archive) as z:
        if z.namelist() != [name]:
            raise ValueError("Intel 组件文件清单不符。")
        entry = z.getinfo(name)
        if entry.file_size != raw_size or entry.external_attr >> 16 != 0o100755:
            raise ValueError("Intel 组件大小或类型不符。")
        with z.open(entry) as src, (staged / name).open("xb") as dst:
            shutil.copyfileobj(src, dst, 1024**2)
    _checked_file(staged / name, raw_size, raw_digest).chmod(0o700)


def _install_intel(site):
    """Both signed-release tools or neither. No global PATH, installer or package manager."""
    _darwin()
    if not intel():
        raise ValueError("Intel 安装包不能用于此架构。")
    target = _static_dir(site)
    if os.path.lexists(target):
        return _static_pair(target)
    preview._local(target.parent, directory=True)
    if shutil.disk_usage(site).free < sum(v[0] + v[2] for v in INTEL.values()) + 64 * 1024**2:
        raise ValueError("请至少留出 280 MiB 可用空间用于配置试剪。")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".intel-") as temp:
        staged = Path(temp) / "bin"
        staged.mkdir(mode=0o700)
        for name, row in INTEL.items():
            archive = Path(temp) / (name + "-9.1.zip")
            subprocess.run(["/usr/bin/curl", "-q", "--fail", "--location", "--proto", "=https",
                            "--proto-redir", "=https", "--max-filesize", str(row[0]), "--retry", "2",
                            "--connect-timeout", "20", "--max-time", "480", "--output", str(archive),
                            "https://evermeet.cx/ffmpeg/" + archive.name],
                           cwd=temp, check=True, timeout=1500, stdin=subprocess.DEVNULL)
            _unpack_tool(archive, staged, name)
        _static_pair(staged)
        if not os.path.lexists(target):
            staged.rename(target)
    return _static_pair(target)


def site_path(home=None):
    """Different checkouts get separate plans, permits and registrations."""
    base = Path.home() if home is None else Path(home)
    key = hashlib.sha256(str(CODE).encode("utf-8")).hexdigest()[:16]
    return base / "Library" / "Application Support" / "Director Video Studio" / "Mac" / "sites" / key


def workspace(site):
    return agent._workspace(Path(site) / "agents", create=True)


def sites_root():
    """Only the common container is needed for a synthetic trial."""
    site = site_path()
    agent._workspace(site / "agents", create=False)
    parent = site.parent
    for path in [*reversed(parent.parents), parent]:
        agent._directory(path, create=True)
    return preview._local(parent, directory=True)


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


def brew_installer(site, *, confirmed=False):
    """Fetch and verify the official Apple silicon package. Never run an installer here."""
    _darwin()
    if confirmed is not True or os.uname().machine != "arm64":
        raise ValueError("仅在 Apple 芯片的 Mac 上经本人确认后下载。")
    import platform
    major = platform.mac_ver()[0].split(".")[0]
    if not major.isdigit() or int(major) < 15:
        raise ValueError("请核对 Homebrew 的系统要求。支持的安装路径需要 macOS 15 或更新版本。")
    dest = preview._local(site, directory=True).parent.parent / "installers"
    agent._directory(dest, create=True)
    preview._local(dest, directory=True)
    path = dest / ("Homebrew-" + BREW_RELEASE + ".pkg")
    size, digest = BREW_PKG
    if not os.path.lexists(path):
        if shutil.disk_usage(dest).free < size + 64 * 1024**2:
            raise ValueError("保存 Homebrew 安装包的可用空间不足。")
        url = "https://github.com/Homebrew/brew/releases/download/" + BREW_RELEASE + "/Homebrew.pkg"
        with tempfile.TemporaryDirectory(prefix=".pkg-", dir=dest) as d:
            staged = Path(d) / "download.pkg"
            subprocess.run(["/usr/bin/curl", "-q", "--fail", "--location", "--proto", "=https",
                            "--proto-redir", "=https", "--connect-timeout", "20", "--max-time", "900",
                            "--max-filesize", str(size), "--retry", "2", "--output", str(staged), url],
                           stdin=subprocess.DEVNULL, timeout=1850, check=True)
            if staged.stat().st_size != size or preview._sha(staged) != digest:
                raise ValueError("Homebrew 官方安装包未通过校验，未打开。")
            if not os.path.lexists(path):
                os.link(staged, path)
    preview._local(path)
    if path.stat().st_size != size or preview._sha(path) != digest:
        raise ValueError("Homebrew 安装包已变化。保留现有文件，请核对来源。")
    result = subprocess.run(["/usr/sbin/pkgutil","--check-signature",str(path)], timeout=80,
                            env={"LC_ALL":"C","PATH":"/usr/bin:/bin:/usr/sbin:/sbin"},
                            stdin=subprocess.DEVNULL, capture_output=True, check=True)
    if b"Developer ID Installer:" not in result.stdout:
        raise ValueError("系统未确认 Homebrew 安装包签名，未打开。")
    return path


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


def _get_model(site, *, source=None, allow_download=False):
    path = model_path(site)
    if os.path.lexists(path):
        return _model_digest(site)
    if source is None and allow_download is not True:
        raise ValueError("本机模型缺失。请提供离线模型文件，或重新确认下载。")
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


def _video_provider():
    if intel():
        try:
            if find_tool("ffmpeg").parent != find_tool("ffprobe").parent:
                return "intel"
        except (OSError, ValueError):
            return "intel"
    return "brew"


def inspect_setup(site, speech=False):
    """The installation plan is local metadata. Never execute the candidate tools here."""
    from studio_mac_whisper import path_for, ZIP_SIZE
    missing = []
    library = False
    provider = _video_provider()
    for name in ("ffmpeg", "ffprobe", "whisper-cli"):
        if provider == "intel" and name in INTEL:
            continue
        if name == "whisper-cli" and not speech:
            continue
        try:
            find_tool(name)
        except (ValueError, OSError):
            if name == "whisper-cli" and intel():
                library = True
                continue
            formula = TOOLS[name][0]
            if formula not in missing:
                missing.append(formula)
    static_bytes = 0
    if provider == "intel" and not os.path.lexists(_static_dir(site)):
        static_bytes = sum(row[0] for row in INTEL.values())
    model_bytes = packages()["model"]["size"] if speech and not model_path(site).is_file() else 0
    return {"formulas": missing, "brew_found": bool(brew_path()), "model_bytes": model_bytes,
            "intel_bytes": static_bytes, "video_provider": provider,
            "whisper_library": library,
            "library_bytes": ZIP_SIZE if library and not os.path.lexists(path_for(site)) else 0,
            "speech": speech, "sandbox_present": Path("/usr/bin/sandbox-exec").is_file()}


def _manifest(site, speech, provider=None, *, library=False):
    files = {}
    provider = provider or _video_provider()
    if provider not in ("intel", "brew") or (provider == "intel" and not intel()):
        raise ValueError("登记的工具与当前 Mac 架构不符。")
    static = _static_pair(_static_dir(site)) if provider == "intel" else {}
    if library and (not speech or not intel()):
        raise ValueError("语音组件和当前架构不匹配。")
    engine = "whisper-lib" if library else "whisper-cli"
    for name in ("ffmpeg", "ffprobe", engine) if speech else ("ffmpeg", "ffprobe"):
        if name == "whisper-lib":
            from studio_mac_whisper import check, path_for
            path = check(preview._local(path_for(site)))
        else:
            path = static.get(name) or find_tool(name)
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
    # An existing receipt always checks its original pair. New Homebrew installs
    # can be chosen on the next explicit configuration, never during an edit.
    provider = "intel" if manifest["files"]["ffmpeg"]["path"] == str(_static_dir(site) / "ffmpeg") else "brew"
    if (doc != _configuration(site, manifest) or data != _encoded(manifest)
            or data != _encoded(_manifest(site, has_speech, provider,
                                          library="whisper-lib" in manifest["files"]))):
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
    if plan.get("intel_bytes") and offline:
        raise ValueError("离线检查需要先配置 Intel 媒体工具。")
    if plan["formulas"]:
        if offline or not plan["brew_found"]:
            raise ValueError("缺少 Homebrew 或媒体组件，先完成 Homebrew 配置。")
        env = {key: os.environ[key] for key in ("HOME", "TMPDIR", "USER", "LANG", "LOGNAME") if key in os.environ}
        env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOMEBREW_NO_ANALYTICS="1",
                   HOMEBREW_NO_INSTALL_CLEANUP="1", HOMEBREW_NO_AUTO_UPDATE="1")
        subprocess.run([str(brew_path()), "install", *plan["formulas"]], cwd=site, check=True,
                       stdin=subprocess.DEVNULL, env=env, timeout=2400)
    if plan.get("intel_bytes"):
        _install_intel(site)
    if plan["speech"]:
        if offline and model is None and not model_path(site).is_file():
            raise ValueError("请提供离线模型文件。")
        if plan.get("whisper_library"):
            import studio_mac_whisper
            studio_mac_whisper.install(site, offline=offline or not plan.get("library_bytes"))
        _get_model(site, source=model, allow_download=not offline and bool(plan.get("model_bytes")))
    manifest = _manifest(site, plan["speech"], plan.get("video_provider"), library=plan.get("whisper_library", False))
    verify_isolation(site, manifest)
    _register(site, manifest)
    verify(site / "preview.json", speech=plan["speech"])
    return {"status": "MEDIA_READY", "speech": plan["speech"], "isolation": "PASS"}


def verify_isolation(site, manifest):
    from studio_mac_guard import doctor, MEMORY_ERRORS
    proof = doctor(site, manifest)
    if proof.get("status") != "PASS":
        if proof.get("worker_error") in MEMORY_ERRORS:
            raise ValueError(MEMORY_ERRORS[proof["worker_error"]])
        if proof.get("worker_error") == "MAC_RUNTIME_START":
            raise ValueError("系统未能启动隔离的 Python。请核对 Python 官网安装与当前 macOS 版本，保留系统安全设置。")
        if proof.get("worker_error") == "MAC_FFMPEG_FEATURE_MISSING":
            raise ValueError("当前 FFmpeg 缺少字幕滤镜或 H.264 编码器，请检查完整工具包。")
        if proof.get("worker_error") == "MAC_WHISPER_FEATURE_MISSING":
            raise ValueError("当前语音组件未通过加载或带时间转录检查。请检查 whisper.cpp，或先导入 SRT。")
        if proof.get("worker_error") == "MAC_WHISPER_MODEL_FAILED":
            raise ValueError("无法在隔离环境中加载本机模型。请检查可用内存和模型文件，或先导入 SRT。")
        raise ValueError("本机媒体隔离自检未通过，仍可使用文字选段。")
    return proof
