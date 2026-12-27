"""Optional, per-user Whisper package. No downloads, model execution or global registration here."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import uuid
from zipfile import ZipFile

from studio_agent import _plain
from studio_agent_preview import _local, _sha

LOCK = Path(__file__).with_name("speech-lock.json")
VERSION = "whisper-1.9.2"
MODEL = "models/ggml-small.bin"
CLI = "bin/whisper-cli.exe"


def packages():
    return json.loads(LOCK.read_bytes())


def location(site):
    path = Path(site)
    if (path.parent.name != "sites" or not path.is_absolute() or
            path.parent.parent == Path(path.anchor) or len(path.parts) < 4):
        raise ValueError("SPEECH_SITE_INVALID")
    _local(path.parent.parent, directory=True)
    return path.parent.parent / VERSION


def _expected(lock):
    return {**{"bin/" + name: sha for name, sha in lock["cli"]["files"].items()},
            MODEL: lock["model"]["sha256"]}


def verify(folder, *, full=True):
    """A verified, closed runtime tree is the only tree granted to the isolated worker."""
    folder = _local(folder, directory=True)
    lock = packages()
    entries = _expected(lock)
    for sub in ("", "bin", "models"):
        d = folder / sub
        _plain(d, directory=True)
        names = ({"models", "bin"} if not sub else
                 {Path(k).name for k in entries if k.startswith(sub + "/")})
        if {entry.name for entry in d.iterdir()} != names:
            raise ValueError("SPEECH_FILES_CHANGED")
    for name, sha in entries.items():
        file = folder / name
        stat = _plain(file)
        if (name == MODEL and stat.st_size != lock["model"]["size"]) or (
                full and _sha(file) != sha):
            raise ValueError("SPEECH_HASH_MISMATCH: " + name)
    return hashlib.sha256(LOCK.read_bytes()).hexdigest()


def state(site):
    """Quick status only. Every actual transcription and import verifies every byte."""
    try:
        folder = location(site)
        if not os.path.lexists(folder):
            return "NOT_INSTALLED"
        verify(folder, full=False)
        return "VERIFY_ON_USE"
    except (OSError, ValueError, KeyError, TypeError):
        return "REPAIR_REQUIRED"


def _package(path, item):
    file = _local(path)
    if file.stat().st_size != item["size"] or _sha(file) != item["sha256"]:
        raise ValueError("SPEECH_HASH_MISMATCH: " + item["name"])
    return file


def install(site, archive=None, model=None, source=None, *, repair=False):
    """Repair requires explicit consent. Keep the previous tree until the verified replacement is live."""
    folder = location(site)
    damaged = None
    if os.path.lexists(folder):
        _local(folder, directory=True)
        try:
            verify(folder)
        except (OSError, ValueError) as exc:
            if not repair:
                raise ValueError("SPEECH_REPAIR_REQUIRED: preserve the original and choose repair.") from exc
            damaged = _plain(folder, directory=True)
        else:
            return "REUSED"
    spec = packages()
    if source:
        source = _local(source, directory=True)
        _local(source / "bin", directory=True)
        _local(source / "models", directory=True)
        model = source / MODEL
        for name, wanted in spec["cli"]["files"].items():
            if _sha(source / "bin" / name) != wanted:
                raise ValueError("SPEECH_HASH_MISMATCH: " + name)
    else:
        if not archive or not model:
            raise ValueError("SPEECH_PACKAGES_REQUIRED")
        archive = _package(archive, spec["cli"])
    model = _package(model, spec["model"])
    if shutil.disk_usage(folder.parent).free < spec["model"]["size"] + 64 * 1024**2:
        raise ValueError("SPEECH_DISK_FULL")
    stage = folder.with_name(".speech-" + uuid.uuid4().hex)
    stage.mkdir()
    try:
        (stage / "bin").mkdir()
        (stage / "models").mkdir()
        if source:
            for name in spec["cli"]["files"]:
                shutil.copyfile(source / "bin" / name, stage / "bin" / name)
        else:
            with ZipFile(archive) as z:
                names = z.namelist()
                for name in spec["cli"]["files"]:
                    member = "Release/" + name
                    if names.count(member) != 1 or not 0 < z.getinfo(member).file_size <= 12 * 1024**2:
                        raise ValueError("SPEECH_ARCHIVE_CHANGED")
                    with z.open(member) as src, (stage / "bin" / name).open("xb") as dst:
                        shutil.copyfileobj(src, dst)
        shutil.copyfile(model, stage / MODEL)
        verify(stage)
        if damaged is not None:
            if not os.path.samestat(damaged, _plain(folder, directory=True)):
                raise ValueError("SPEECH_DIRECTORY_CHANGED")
            backup = folder.with_name(folder.name + ".backup-" + uuid.uuid4().hex[:12])
            if os.path.lexists(backup):
                raise ValueError("SPEECH_DIRECTORY_CHANGED")
            folder.rename(backup)
            try:
                stage.rename(folder)
            except OSError:
                if not os.path.lexists(folder):
                    backup.rename(folder)
                raise
            return "REPAIRED_WITH_BACKUP"
        stage.rename(folder)
        return "INSTALLED"
    finally:
        # Only the private staging directory created above. Never follow a substituted link.
        if stage.exists() and not stage.is_symlink() and not stage.is_junction():
            shutil.rmtree(stage)
