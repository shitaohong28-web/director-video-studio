"""Shared, read-only environment discovery and studio_local runtime layout."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from studio_profiles import home as profile_home

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_FILES = {
    "ffmpeg": "ffmpeg/ffmpeg.exe",
    "ffprobe": "ffmpeg/ffprobe.exe",
    "node": "node/node.exe",
    "orkas_cli": "orkas-cli-v2/node_modules/@orkas/video-studio/dist/index.js",
}
MIN_PYTHON = (3, 12, 0)


class ConfigError(ValueError):
    """Do not fall back to another profile after a configuration failure."""


def _present(path: Path) -> bool:
    # Do not treat an unreadable, broken or permission-denied file as absent.
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def resolve_config_path(explicit: str | Path | None = None, *, home_dir: Path | None = None) -> Path:
    """Explicit file or home overrides inherited settings. Never guess between two files."""
    if explicit and home_dir:
        raise ConfigError("请选择 --config 文件或 --home 目录，不能同时指定。")
    override = explicit or (os.environ.get("VIDEO_DIRECTOR_ENVIRONMENT_CONFIG") if not home_dir else None)
    if override:
        return Path(override).expanduser().resolve()
    home = Path(home_dir).expanduser().resolve() if home_dir else profile_home()
    direct = home / "environment.json"
    nested = home / "config/environment.json"
    candidates = [direct, nested]
    if not home_dir and not os.environ.get("VIDEO_DIRECTOR_HOME") and os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "DirectorVideoStudio" / "home" / "config/environment.json")
    found = list(dict.fromkeys(path.resolve() for path in candidates if _present(path)))
    if len(found) > 1:
        raise ConfigError(
            "AMBIGUOUS_CONFIG: 检测到多份配置，请用 --config 或 VIDEO_DIRECTOR_ENVIRONMENT_CONFIG 明确选择，"
            "不会自动合并或覆盖。 " + " | ".join(map(str, found))
        )
    # Explicit --home retains the R16 Windows installer's documented directory layout.
    return found[0] if found else (nested if home_dir else direct)


def _unique_fields(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ConfigError(f"重复的配置键 {key}")
        result[key] = value
    return result


def read_config(path: Path) -> dict[str, Any] | None:
    if not _present(path):
        return None
    try:
        doc = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_unique_fields)
        if not isinstance(doc, dict):
            raise ValueError("顶层必须是 JSON 对象")
        return doc
    except (ValueError, IsADirectoryError) as exc:
        raise ConfigError(f"CORRUPT_EXISTING_CONFIG: 配置 {path} 无效，已保留原文件。请先备份并修复。{exc}") from exc


def outside_source(path: str | Path) -> Path:
    result = Path(path).expanduser().resolve()
    if result.is_relative_to(ROOT) or any((parent / ".git").exists() for parent in (result, *result.parents)):
        raise ValueError(f"ISOLATION_VIOLATION: 请选源码和 Git 目录以外的私有路径 {result}")
    return result


def absolute_path(config: dict[str, Any], key: str) -> Path | None:
    value = config.get(key)
    if not isinstance(value, str) or not value.strip() or value.startswith("YOUR_"):
        return None
    path = Path(value).expanduser()
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
        return None
    return path.resolve()


def work_root_for(config: dict[str, Any]) -> Path | None:
    root = absolute_path(config, "production_root")
    if root:
        return root
    # Older Windows installations did not include production_root.
    jobs = absolute_path(config, "director_jobs")
    return jobs.parent if jobs else None


PREVIEW_BINARIES = {key: RUNTIME_FILES[key] for key in ("ffmpeg", "ffprobe")}


def check_manifest(runtime: Path, rows: list[dict], *, preview: bool = False) -> list[str]:
    """Verify installed bytes by relative path, including mirrors relocated to another drive."""
    problems = []
    verified = set()
    for row in rows:
        old = row["path"].replace("\\", "/")
        # Installed mirrors carry absolute paths from the original machine. Never open those.
        parts = old.split("/")
        start = next((i for i in range(len(parts) - 2, -1, -1)
                      if parts[i] in {"ffmpeg", "node", "orkas-cli-v2"}), None)
        if start is None:
            problems.append("清单路径不是已知工具布局 " + old)
            continue
        rel = "/".join(parts[start:])
        path = (runtime / rel).resolve()
        if not path.is_relative_to(runtime) or not path.is_file() or rel in verified:
            problems.append(f"无效、重复或缺失的运行时文件 {rel}")
            continue
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != row.get("sha256"):
            problems.append(f"运行时文件摘要不符 {rel}")
        verified.add(rel)
    expected = PREVIEW_BINARIES if preview else RUNTIME_FILES
    problems.extend(f"清单未登记 {rel}" for rel in expected.values() if rel not in verified)
    if preview and verified - set(expected.values()):
        problems.append("预览专用清单只接受 FFmpeg 和 ffprobe。")
    return problems


def runtime_layout(config: dict[str, Any], *, verify_files: bool = False, preview: bool = False) -> tuple[dict[str, Path], list[str]]:
    """Only the exact paths used by the isolated worker qualify. No PATH fallback."""
    paths: dict[str, Path] = {}
    issues: list[str] = []
    for key in ("installed_runtime", "reviewer_runtime", "ascii_media_work", "heavy_lock",
                "director_jobs", "reviewer_jobs", "python"):
        if preview and key in {"reviewer_runtime", "ascii_media_work"}:
            continue
        path = absolute_path(config, key)
        if not path:
            issues.append(f"{key} 需要本机绝对路径，请在 environment.json 中设置。")
        else:
            paths[key] = path
    if "installed_runtime" in paths:
        runtime = paths["installed_runtime"]
        paths["manifest"] = runtime / "installed-tools.json"
        required = PREVIEW_BINARIES if preview else RUNTIME_FILES
        paths.update({key: runtime / rel for key, rel in required.items()})
        for key in ("manifest", *required):
            path = paths[key]
            if not path.is_file():
                issues.append(f"缺少 {key} 文件 {path}")
            elif not path.resolve().is_relative_to(runtime):
                issues.append(f"{key} 位于隔离运行时以外 {path}")
        if paths["manifest"].is_file() and paths["manifest"].resolve().is_relative_to(runtime):
            try:
                manifest = json.loads(paths["manifest"].read_text("utf-8-sig"))
                if not isinstance(manifest, dict) or not manifest.get("files"):
                    raise ValueError("需要非空 files 清单")
                if not isinstance(manifest["files"], list) or not all(
                    isinstance(row, dict) and isinstance(row.get("path"), str) for row in manifest["files"]
                ):
                    raise ValueError("files 中每项都要有 path")
                limited = manifest.get("scope") == "interview-preview"
                if limited and not preview:
                    issues.append("此运行时只支持访谈草稿和预览。")
                if limited and preview:
                    paths["preview_manifest"] = paths["manifest"]
                if verify_files:
                    manifest_errors = check_manifest(runtime, manifest["files"], preview=limited)
                    issues.extend(manifest_errors)
                    if not manifest_errors:
                        paths["verified_manifest"] = paths["manifest"]
            except (ValueError, OSError) as exc:
                issues.append(f"运行时清单 installed-tools.json 无效，需重新登记。{exc}")
    if "reviewer_runtime" in paths:
        paths["vendor"] = paths["reviewer_runtime"] / "vendor"
        if not paths["vendor"].is_dir() or not any(paths["vendor"].iterdir()):
            issues.append(f"reviewer_runtime/vendor 需要匹配当前 Python 的离线审片依赖。{paths['vendor']}")
    scratch = paths.get("ascii_media_work")
    if not preview and (not scratch or not str(scratch).isascii()):
        issues.append("ascii_media_work 必须为纯 ASCII 路径，可用 --ascii-work 指定单独的可写目录。")
    lock = paths.get("heavy_lock")
    if lock and lock.parent == work_root_for(config):
        issues.append("heavy_lock 需放在专用子目录，如 workspace/locks/heavy.lock，禁止授权整个工作区。")
    return paths, issues
