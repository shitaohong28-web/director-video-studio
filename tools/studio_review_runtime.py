"""Optional Windows preview reviewer. Pinned wheels only, no pip or global site changes."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
from studio_agent import Refused, _plain
from studio_agent_preview import _local, _sha

VERSION = "review-win-amd64-314-v1"
LOCK = TOOLS / "review-lock.json"
PIN = "5a5920539b51d2cce4a80c723e74891ef51ebe901a4b7ca86fe4203886961557"
LIMIT = 4 * 1024 * 1024


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def packages():
    doc = json.loads(LOCK.read_bytes())
    if _digest(doc) != PIN or doc["schema"] != VERSION:
        raise ValueError("REVIEW_LOCK_CHANGED")
    return doc


def _tree(vendor, lock):
    # Keep the DLL search path closed. Include empty files, disallow extra directories,
    # linked entries, caches and import hooks. Do not import anything from this tree yet.
    found, dirs, total = {}, set(), 0
    def visit(root):
        nonlocal total
        _plain(root, directory=True)
        for p in root.iterdir():
            key = p.relative_to(vendor).as_posix()
            info = p.lstat()
            if stat.S_ISDIR(info.st_mode):
                if len(p.relative_to(vendor).parts) > 12 or len(dirs) >= lock["files"]:
                    raise ValueError("REVIEW_FILES_CHANGED")
                dirs.add(key)
                visit(p)
            else:
                total += _plain(p).st_size
                if total > lock["installed_bytes"] or len(found) >= lock["files"]:
                    raise ValueError("REVIEW_FILES_CHANGED")
                found[key] = _sha(p) if info.st_size else hashlib.sha256(b"").hexdigest()
    visit(vendor)
    parents = {p.as_posix() for key in found for p in PurePosixPath(key).parents if p.parts}
    if (len(found) != lock["files"] or total != lock["installed_bytes"] or dirs != parents
            or _digest(found) != lock["tree_sha256"]):
        raise ValueError("REVIEW_FILES_CHANGED")


def verify(folder, *, worker=False):
    if not worker:
        _local(folder, directory=True)
        if {p.name for p in folder.iterdir()} != {"vendor"}:
            raise ValueError("REVIEW_FILES_CHANGED")
    _tree(folder / "vendor", packages())
    return folder


def _match(file, row):
    return _plain(file).st_size == row["size"] and _sha(file) == row["sha256"]


def _range(row, start, end):
    # No proxy credentials, configuration files, redirects or package indexes.
    url = row["url"]
    if not re.fullmatch(r"https://files\.pythonhosted\.org/packages/[0-9a-f/]+/" + re.escape(row["name"]), url):
        raise ValueError("REVIEW_SOURCE_INVALID")
    curl = Path(os.environ["SystemRoot"]) / "System32/curl.exe"
    args = [str(curl), "-q", "-fsS", "--proto", "=https", "--range", f"{start}-{end-1}",
            "--max-filesize", str(end-start), "--connect-timeout", "15", "--max-time", "105",
            "--retry", "2", "--retry-delay", "2", url]
    try:
        result = subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL,
                                timeout=330, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("REVIEW_DOWNLOAD_INTERRUPTED") from exc
    if len(result.stdout) != end-start:
        raise ValueError("REVIEW_DOWNLOAD_INTERRUPTED")
    return result.stdout


def _fetch(cache, row, *, online):
    target = _local(cache / row["name"], optional=True)
    if target.exists():
        if _match(target, row):
            return target
        if not online:
            raise ValueError("REVIEW_CHECKSUM_MISMATCH")
        target.rename(target.with_suffix(".whl.invalid-" + os.urandom(5).hex()))
    if not online:
        raise ValueError("REVIEW_OFFLINE_INCOMPLETE")
    part = _local(target.with_suffix(".whl.part"), optional=True)
    start = _plain(part).st_size if part.exists() else 0
    if start > row["size"]:
        part.rename(part.with_suffix(".invalid-" + os.urandom(5).hex()))
        start = 0
    while start < row["size"]:
        end = min(row["size"], start + LIMIT)
        block = _range(row, start, end)
        if part.exists() and _plain(part).st_size != start:
            raise ValueError("REVIEW_CACHE_CHANGED")
        with part.open("ab" if part.exists() else "xb") as h:
            info = os.fstat(h.fileno())
            if info.st_nlink != 1 or info.st_size != start or not os.path.samestat(info, _plain(part)):
                raise ValueError("REVIEW_CACHE_CHANGED")
            h.write(block)
        start = end
    if not _match(part, row):
        # Preserve a corrupt partial separately so a fresh retry can proceed.
        part.rename(part.with_suffix(".invalid-" + os.urandom(5).hex()))
        raise ValueError("REVIEW_CHECKSUM_MISMATCH")
    part.rename(target)
    return target


def _unpack(pairs, vendor, lock):
    count, total, seen = 0, 0, set()
    vendor.mkdir()
    for path, row in pairs:
        with path.open("rb") as stream:
            if (not os.path.samestat(os.fstat(stream.fileno()), _plain(path))
                    or hashlib.file_digest(stream, "sha256").hexdigest() != row["sha256"]):
                raise ValueError("REVIEW_CHECKSUM_MISMATCH")
            with zipfile.ZipFile(stream) as z:
                for item in z.infolist():
                    key = item.filename
                    if item.is_dir():
                        continue
                    parts = key.split("/")
                    total += item.file_size
                    count += 1
                    if (key != item.orig_filename or total > lock["installed_bytes"] or count > lock["files"]
                            or key.casefold() in seen or "\\" in key or ":" in key
                            or any(not n or n in (".", "..") or n.endswith((" ", ".")) for n in parts)
                            or stat.S_ISLNK(item.external_attr >> 16)
                            or key.casefold().endswith((".pth", ".pyc"))):
                        raise ValueError("REVIEW_WHEEL_INVALID")
                    seen.add(key.casefold())
                    dest = vendor.joinpath(*parts)
                    dest.parent.mkdir(exist_ok=True, parents=True)
                    with z.open(item) as src, dest.open("xb") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
    _tree(vendor, lock)


def _probe(vendor):
    """Only run functional probes against a fully verified copy, with no site packages."""
    probe = """
import sys, json
sys.path.insert(0, sys.argv[1])
import cv2, numpy, webrtcvad, PIL
from PIL import Image
image = Image.new('RGB', (4, 3))
size = cv2.resize(numpy.asarray(image), (2, 1)).shape
voice = webrtcvad.Vad(2).is_speech(bytes(640), 16000)
if size != (1, 2, 3) or voice or numpy.__version__ != '2.6.0':
    sys.exit(2)
print(json.dumps(dict(numpy=numpy.__version__, pillow=PIL.__version__,
                      cv2=cv2.__version__, vad=webrtcvad.__version__)))
"""
    try:
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", probe, str(vendor)],
                                env={**os.environ, "OPENBLAS_NUM_THREADS":"1",
                                     "PATH":os.pathsep.join([str(Path(sys.executable).parent),
                                                            str(Path(os.environ["SystemRoot"]) / "System32")])},
                                cwd=sys.base_prefix, capture_output=True, timeout=60, check=True)
        return json.loads(result.stdout)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError("REVIEW_NATIVE_RUNTIME_UNAVAILABLE") from exc


@contextlib.contextmanager
def _exclusive(root):
    import msvcrt
    path = _local(root / (VERSION + ".lock"), optional=True)
    with path.open("a+b") as file:
        if not os.path.samestat(os.fstat(file.fileno()), _plain(path)):
            raise ValueError("REVIEW_CACHE_CHANGED")
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise ValueError("REVIEW_SETUP_BUSY") from exc
        try:
            yield
        finally:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def _setup(base, *, download=False, cache=None, check=False):
    target = _local(base / VERSION, directory=True, optional=True)
    lock = packages()
    total = sum(p["size"] for p in lock["packages"])
    if not (download or cache or check):
        return dict(status="REVIEW_PLAN", installed=target.exists(), files=lock["files"],
                    download_bytes=total, installed_bytes=lock["installed_bytes"],
                    packages=[k["name"] for k in lock["packages"]], destination=str(target),
                    next_step="review-setup --check" if target.exists() else "review-setup --download")
    if check and not target.exists():
        raise ValueError("REVIEW_SETUP_REQUIRED")
    used = "EXISTING"
    if target.exists():
        verify(target)
        versions = _probe(target / "vendor")
    else:
        with _exclusive(base):
            if target.exists():
                raise ValueError("REVIEW_SETUP_BUSY")
            if download:
                cache = _local(base / "review-cache", directory=True, optional=True)
                cache.mkdir(exist_ok=True)
            cache = _local(cache, directory=True)
            needed = lock["installed_bytes"] + 16 * 1024 * 1024
            if download:
                needed += sum(p["size"] for p in lock["packages"]
                              if not (cache / p["name"]).exists() or not _match(cache / p["name"],p))
            if shutil.disk_usage(base).free < needed:
                raise ValueError("REVIEW_NO_SPACE")
            pairs = [(_fetch(cache, row, online=download), row) for row in lock["packages"]]
            with tempfile.TemporaryDirectory(prefix="review-", dir=base) as stage:
                staging = Path(stage) / VERSION
                staging.mkdir()
                _unpack(pairs, staging / "vendor", lock)
                versions = _probe(staging / "vendor")
                verify(staging)
                staging.rename(target)
            used = "PYPI" if download else "OFFLINE"
    return dict(status="REVIEW_TOOLS_READY", source=used, versions=versions, files=lock["files"],
                preview_only=True, independent_review_completed=False, human_approval=False)


def location(config, data, *, worker=False):
    config = Path(config)
    site = config.parent
    base = site.parent.parent
    work = site / "work"
    required = {"code_root": TOOLS.parent, "production_root":work,
                "installed_runtime":base / "ffmpeg-9.0.2", "python":base / "python-3.14.11/python.exe",
                "director_jobs": work / "director-jobs", "reviewer_jobs":work / "reviewer-jobs",
                "heavy_lock":work / "locks/heavy.lock", "source_registry":work / "source_registry.json"}
    key = hashlib.sha256(str(TOOLS.parent).lower().encode("utf-8")).hexdigest()[:16]
    if (sys.platform != "win32" or sys.version_info[:2] != (3, 14) or sys.maxsize <= 2**32
            or Path(sys.executable) != required["python"] or site.parent.name != "sites"
            or config.name != "preview.json" or site.name != key or base.parent == base
            or data.get("media_privacy_policy") != "LOCAL_MEDIA_ONLY"
            or data.get("enable_native_av_review") is not False
            or any(not isinstance(data.get(k),str) or Path(data[k]) != v for k, v in required.items())):
        raise ValueError("REVIEW_SITE_INVALID")
    if not worker:
        _local(config)
        _local(base, directory=True)
        for k in ("python", "installed_runtime", "code_root", "heavy_lock"):
            _local(required[k], directory=k in {"installed_runtime","code_root"}, optional=k=="heavy_lock")
    return base / VERSION


def check_pair(media):
    from studio_portable import verify_pair
    verify_pair(media, json.loads((TOOLS / "portable-lock.json").read_bytes())["preview"])


def _preflight(config):
    """Check the same pinned media pair and manifest as setup and the worker."""
    from studio_environment import read_config, runtime_layout
    try:
        data = read_config(config)
        if data is None:
            raise ValueError("REVIEW_SITE_INVALID")
        folder = location(config, data)
        media = Path(data["installed_runtime"])
        check_pair(media)
        paths, issues = runtime_layout(data, preview=True, verify_files=True)
        if issues or "preview_manifest" not in paths or "verified_manifest" not in paths:
            raise ValueError("REVIEW_PREVIEW_REQUIRED")
    except (OSError, ValueError, Refused, TypeError, AttributeError, KeyError) as exc:
        raise ValueError("REVIEW_PREVIEW_REQUIRED") from exc
    return folder


def _start(config, movie, source):
    if not os.environ.get("CODEX_THREAD_ID"):
        raise ValueError("REVIEW_NATIVE_SESSION_REQUIRED")
    from studio_preview_evidence import attachments
    movie = _local(movie)
    source = _local(source)
    for path in attachments(movie):
        _local(path)
    parent = _local(config.parent / "preview-reviews", directory=True, optional=True)
    parent.mkdir(exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix="pilot-", dir=parent))
    cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(TOOLS / "studio_local.py"),
           "--config", str(config), "--output-root", str(target), "--media", str(movie),
           "--media", str(source), "--timeout", "1800", "--memory-mib", "4096", "preview-review"]
    # Keep the original sandbox receipt and its explicit false acceptance flags.
    return subprocess.call(cmd, stdin=subprocess.DEVNULL)


def _pilot(config, workflow):
    """Allow the coordinator to resume only the original thread's one read-only pilot."""
    thread = os.environ.get("CODEX_THREAD_ID")
    if not thread:
        raise ValueError("REVIEW_NATIVE_SESSION_REQUIRED")
    folder = _local(workflow, directory=True)
    root = folder.parent.parent
    if (root.parent != config.parent / "preview-reviews" or folder != root / "reviewer-jobs/pilot"
            or not re.fullmatch(r"pilot-[a-z0-9_]{8}",root.name)):
        raise ValueError("REVIEW_SCOPE_MISMATCH")
    handoff = json.loads(_local(root / "handoff.json").read_bytes())
    state = json.loads(_local(folder / "workflow.json").read_bytes())
    rows = state.get("rounds")
    if (state.get("pilot") is not True or state.get("allow_revisions") is not False
            or state.get("director_job") or not isinstance(rows, list) or len(rows) != 1
            or rows[0].get("director_job") or rows[0].get("round") != 0
            or state.get("director_runtime") != {"agent_id":"/root", "thread_id":thread}
            or handoff.get("kind") != "UNAPPROVED_MATERIAL_PREVIEW"
            or handoff.get("scope") != "PILOT_ONLY" or handoff.get("folder") != str(folder)
            or rows[0].get("media") != handoff.get("media")
            or rows[0].get("media_sha256") != handoff.get("media_sha256")):
        raise ValueError("REVIEW_SCOPE_MISMATCH")
    expected = folder / "round-00/local-evidence/package.json"
    if rows[0].get("package") != str(expected):
        raise ValueError("REVIEW_PACKAGE_CHANGED")
    data = json.loads(_local(expected).read_bytes())
    if (data.get("codex_text_only") is not True
            or any(not re.fullmatch("[0-9a-f]{64}", str(handoff.get(k)))
                   or data["identity"].get(k) != handoff[k] for k in ("media_sha256","plan_sha256"))):
        raise ValueError("REVIEW_PACKAGE_CHANGED")
    return folder, state["coordination"]


def _coordinate(a):
    import workflow_orchestrator as flow
    folder, coord = _pilot(a.config, a.workflow)
    if a.step == "advance":
        return flow.advance(folder)
    if a.step == "inspect-pending":
        return flow.inspect_pending(folder)
    key = coord.get("pending")
    if not key or a.task_id != key or not a.executor:
        raise ValueError("REVIEW_PENDING_TASK_REQUIRED")
    task = coord["dispatches"][key]["task"]
    if (task.get("owner") != "video_reviewer" or task.get("kind") != "NATIVE_REVIEWER_TASK"
            or task.get("task_id") != key or task.get("phase") not in ("independent","source_check")
            or task.get("requires_fresh_context") is not True or task.get("media_disclosure") != "TEXT_METADATA_ONLY"):
        raise ValueError("REVIEW_SCOPE_MISMATCH")
    kwargs = {}
    if a.step == "bind":
        if not a.agent or not a.invocation:
            raise ValueError("REVIEW_NATIVE_INVOCATION_REQUIRED")
        record = _local(a.invocation)
        if record != folder / ("native-" + key + "-invocation.json"):
            raise ValueError("REVIEW_NATIVE_INVOCATION_REQUIRED")
        kwargs.update(invocation=str(record), agent=a.agent)
    if a.step == "complete":
        phase = task["phase"]
        parent = folder / "round-00/agent"
        files = [_local(parent / (phase + ext)) for ext in (".json",".log.md")]
        if list(map(str,files)) != task["outputs"]:
            raise ValueError("REVIEW_SCOPE_MISMATCH")
        kwargs.update(result=str(files[0]), log=str(files[1]))
    step = "resume" if a.step == "resume-task" else a.step
    value = flow.task_action(folder,step,executor=a.executor,reason=a.reason,**kwargs)
    return value if value is not None else {"status":"TASK_COMMITTED", "task_id":key}


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("config", type=Path)
    sub = p.add_subparsers(dest="action", required=True)
    options = sub.add_parser("review-setup", allow_abbrev=False).add_mutually_exclusive_group()
    options.add_argument("--download", action="store_true")
    options.add_argument("--cache", type=Path)
    options.add_argument("--check", action="store_true")
    job = sub.add_parser("review-start", allow_abbrev=False)
    job.add_argument("--preview", required=True, type=Path)
    job.add_argument("--source", required=True, type=Path)
    task = sub.add_parser("review-task", allow_abbrev=False)
    task.add_argument("step", choices=["advance","inspect-pending","claim","bind","pause",
                                       "resume-task","retry-review","complete"])
    task.add_argument("--workflow", type=Path, required=True)
    task.add_argument("--task-id")
    task.add_argument("--executor")
    task.add_argument("--agent")
    task.add_argument("--invocation", type=Path)
    task.add_argument("--reason", default="")
    a = p.parse_args()
    cfg = _local(a.config)
    if a.action == "review-task":
        # No codec or wheel import. Agent context and results use the existing coordinator.
        from studio_environment import read_config
        location(cfg, read_config(cfg))
        result = _coordinate(a)
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result.get("status") == "TECHNICAL_BLOCKED" else 0
    folder = _preflight(cfg)
    if a.action == "review-start":
        verify(folder)
        return _start(cfg, a.preview, a.source)
    print(json.dumps(_setup(folder.parent, download=a.download, cache=a.cache, check=a.check),
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, Refused, KeyError, TypeError, AttributeError, zipfile.BadZipFile) as exc:
        code = str(exc)
        if not re.fullmatch("REVIEW_[A-Z_]+", code):
            tag = re.match(r"([A-Z][A-Z_]{2,70})(?=:|$)", code)
            code = tag[1] if tag else "REVIEW_PATH_OR_PACKAGE_INVALID"
        print(json.dumps(dict(status="BLOCKED", error=code, human_approval=False)))
        raise SystemExit(2)
