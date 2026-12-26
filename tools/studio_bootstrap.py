"""Windows 一键安装、环境检测、许可合规依赖规划与隔离运行时配置校验引擎。

设计红线：
- 绝不捆绑未经许可的第三方二进制、模型权重或字体；
- 绝不修改源码仓库或覆盖用户已有私有配置（遇损坏 JSON 保留原文件并返回非零码）；
- 绝不采集或保存用户账号凭据；默认保持 LOCAL_MEDIA_ONLY 本地媒体隐私边界；
- 全部检测基于真实子进程执行与最低版本门禁，支持 --dry-run / --plan 在干净环境可复现测试。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import review_capabilities as rcap
from studio_environment import (
    ConfigError, MIN_PYTHON, RUNTIME_FILES, absolute_path, outside_source,
    read_config, resolve_config_path, runtime_layout, work_root_for,
)

SCHEMA_VERSION = 1

# 仅列出开源/官方许可允许且不随源码捆绑的外部依赖元数据
DEPENDENCY_CATALOG: dict[str, dict[str, Any]] = {
    "python": {
        "display_name": "Python 3.12+",
        "min_version": MIN_PYTHON,
        "required_for": "基础 CLI、双方案重构、自动审片与离线工作台",
        "bundled": False,
        "license_note": "PSF License（由用户自行通过官方渠道安装，本仓库不捆绑解释器）",
        "winget_id": "Python.Python.3.12",
        "install_allowed": True,
        "official_url": "https://www.python.org/downloads/",
    },
    "ffmpeg": {
        "display_name": "FFmpeg / ffprobe",
        "min_version": (5, 0, 0),
        "required_for": "本地音视频切分、渲染封装、响度与逐帧对比（离线 Demo 不需要）",
        "bundled": False,
        "license_note": "LGPL/GPL（取决于构建参数；本仓库不捆绑二进制，请由用户按需自行安装）",
        "winget_id": "Gyan.FFmpeg",
        "install_allowed": True,
        "official_url": "https://ffmpeg.org/download.html",
    },
    "node": {
        "display_name": "Node.js LTS 18+",
        "min_version": (18, 0, 0),
        "required_for": "运行可选本地 OVS CLI 字幕烧录引擎（离线 Demo 不需要）",
        "bundled": False,
        "license_note": "MIT License（不随仓库捆绑）",
        "winget_id": "OpenJS.NodeJS.LTS",
        "install_allowed": True,
        "official_url": "https://nodejs.org/",
    },
    "git": {
        "display_name": "Git（可选）",
        "min_version": (2, 30, 0),
        "required_for": "源码更新与补丁核验（GitHub ZIP 压缩包用户不强制需要 .git）",
        "bundled": False,
        "license_note": "GPL-2.0（不随仓库捆绑）",
        "winget_id": "Git.Git",
        "install_allowed": True,
        "official_url": "https://git-scm.com/",
    },
    "pillow": {
        "display_name": "Pillow（可选 Python 图像库）",
        "min_version": (9, 0, 0),
        "required_for": "离线抽帧拼图、联系表与演示素材图生成（纯文本工作流不强制）",
        "bundled": False,
        "license_note": "MIT-CMU / HPND（可通过独立隔离 venv 安装，不写入系统全局）",
        "pip_package": "Pillow",
        "install_allowed": True,
        "official_url": "https://python-pillow.org/",
    },
    "whisper_models": {
        "display_name": "本地 Whisper 语音识别与模型权重（可选）",
        "min_version": None,
        "required_for": "无现成字幕时的本地离线语音转文字",
        "bundled": False,
        "license_note": "代码与模型权重许可分离，绝不自动下载或捆绑，须用户自行确认后配置路径",
        "winget_id": None,
        "install_allowed": False,
        "official_url": "https://github.com/ggerganov/whisper.cpp",
    },
}


def _is_windows_store_stub(path_str: str | None) -> bool:
    if not path_str:
        return False
    low = path_str.replace("\\", "/").lower()
    parts = low.split("/")
    return ("windowsapps" in parts[:-1] or parts[-1] in {"py.exe", "pymanager.exe"}
            or (len(parts) > 1 and parts[-2] == "pymanager" and parts[-1] in {"python.exe", "python3.exe"}))


def _parse_version_tuple(raw: str | None) -> tuple[int, int, int] | None:
    if not raw:
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", raw)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _safe_is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return False


def _safe_is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


def _safe_exists(p: Path) -> bool:
    try:
        return p.exists()
    except OSError:
        return False


def _probe_binary(
    candidates: list[Path | str | None],
    args: list[str],
    *,
    min_version: tuple[int, int, int] | None = None,
) -> dict[str, Any]:
    chosen: str | None = None
    for cand in candidates:
        if not cand:
            continue
        p = Path(str(cand))
        if _safe_is_file(p) and not _is_windows_store_stub(str(p)):
            chosen = str(p.resolve())
            break
    if not chosen:
        return {
            "available": False,
            "path": None,
            "version_raw": None,
            "version_tuple": None,
            "meets_min_version": False,
            "status": "MISSING",
        }
    try:
        proc = subprocess.run(
            [chosen, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        first_line = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        # A program that merely exits 0 (or is the wrong tool) is not a successful probe.
        banner = {"-version": r"^ff(?:mpeg|probe) version ", "-B": r"^Python ",
                  "-v": r"^v\d+\."}.get(args[0])
        if banner and not re.match(banner, first_line, re.I):
            raise ValueError(f"无法识别程序版本输出 {first_line[:90]}")
        ver_t = _parse_version_tuple(first_line)
        ok_exit = proc.returncode == 0
        meets = True
        if min_version is not None:
            meets = bool(ver_t and ver_t >= min_version)
        return {
            "available": ok_exit,
            "path": chosen,
            "version_raw": first_line[:160],
            "version_tuple": list(ver_t) if ver_t else None,
            "meets_min_version": ok_exit and meets,
            "status": "OK" if (ok_exit and meets) else ("OUTDATED" if ok_exit else "ERROR"),
        }
    except Exception as exc:
        return {
            "available": False,
            "path": chosen,
            "version_raw": None,
            "version_tuple": None,
            "meets_min_version": False,
            "status": "PROBE_ERROR",
            "error": str(exc)[:180],
        }


def _probe_python_pkg(python_exe: str | None, import_name: str, min_version: tuple[int, int, int]) -> dict[str, Any]:
    if not python_exe or not Path(python_exe).is_file():
        return {"available": False, "version_raw": None, "meets_min_version": False, "status": "MISSING"}
    code = f"import {import_name} as m; print(getattr(m, '__version__', '0.0.0'))"
    try:
        proc = subprocess.run(
            [python_exe, "-B", "-I", "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode != 0:
            return {"available": False, "version_raw": None, "meets_min_version": False, "status": "MISSING"}
        raw = (proc.stdout or "").strip().splitlines()[-1].strip()
        vt = _parse_version_tuple(raw)
        meets = bool(vt and vt >= min_version)
        return {
            "available": True,
            "version_raw": raw,
            "version_tuple": list(vt) if vt else None,
            "meets_min_version": meets,
            "status": "OK" if meets else "OUTDATED",
        }
    except Exception as exc:
        return {"available": False, "version_raw": None, "meets_min_version": False, "status": "PROBE_ERROR", "error": str(exc)[:140]}


def _find_in_runtime(runtime_dir: Path | None, *rel_candidates: str) -> list[Path]:
    if not runtime_dir or not runtime_dir.is_dir():
        return []
    return [runtime_dir / rel for rel in rel_candidates]


def inspect_environment(
    *,
    runtime_dir: Path | None = None,
    reviewer_runtime_dir: Path | None = None,
    python_exe: str | None = None,
    model_name: str | None = None,
    enable_native_av: bool = False,
) -> dict[str, Any]:
    """真实检测当前机器上的全部运行依赖、版本与审片能力边界（零写入副作用）。"""
    rt = Path(runtime_dir).resolve() if runtime_dir else None
    rrt = Path(reviewer_runtime_dir).resolve() if reviewer_runtime_dir else None

    py_candidates = [python_exe or sys.executable]
    py_probe = _probe_binary(py_candidates, ["-B", "-I", "--version"], min_version=MIN_PYTHON)
    resolved_py = py_probe.get("path")

    ff_candidates = [
        os.environ.get("VIDEO_DIRECTOR_FFMPEG"),
        *_find_in_runtime(rt, "ffmpeg/ffmpeg.exe", "ffmpeg/bin/ffmpeg.exe", "bin/ffmpeg.exe", "ffmpeg.exe"),
        shutil.which("ffmpeg"),
    ]
    fp_candidates = [
        os.environ.get("VIDEO_DIRECTOR_FFPROBE"),
        *_find_in_runtime(rt, "ffmpeg/ffprobe.exe", "ffmpeg/bin/ffprobe.exe", "bin/ffprobe.exe", "ffprobe.exe"),
        shutil.which("ffprobe"),
    ]
    node_candidates = [
        os.environ.get("VIDEO_OVS_NODE"),
        *_find_in_runtime(rt, "node/node.exe", "bin/node.exe", "node.exe"),
        shutil.which("node"),
    ]
    git_candidates = [shutil.which("git")]
    winget_candidates = [shutil.which("winget")]

    ff_probe = _probe_binary(ff_candidates, ["-version"], min_version=DEPENDENCY_CATALOG["ffmpeg"]["min_version"])
    fp_probe = _probe_binary(fp_candidates, ["-version"], min_version=DEPENDENCY_CATALOG["ffmpeg"]["min_version"])
    node_probe = _probe_binary(node_candidates, ["-v"], min_version=DEPENDENCY_CATALOG["node"]["min_version"])
    git_probe = _probe_binary(git_candidates, ["--version"], min_version=DEPENDENCY_CATALOG["git"]["min_version"])
    winget_probe = {"available": bool(winget_candidates[0]), "path": winget_candidates[0],
                    "status": "DISCOVERED" if winget_candidates[0] else "MISSING"}
    pillow_probe = _probe_python_pkg(resolved_py, "PIL", DEPENDENCY_CATALOG["pillow"]["min_version"])

    ovs_cli_candidates = [
        os.environ.get("VIDEO_OVS_CLI"),
        *_find_in_runtime(rt, "orkas-cli-v2/node_modules/@orkas/video-studio/dist/index.js"),
    ]
    ovs_cli = next((str(Path(str(c)).resolve()) for c in ovs_cli_candidates if c and _safe_is_file(Path(str(c)))), None)

    vendor_ok = bool(rrt and _safe_is_dir(rrt / "vendor") and any((rrt / "vendor").iterdir()))
    cap_eval = rcap.detect_review_capabilities(
        model_name=model_name or os.environ.get("VIDEO_REVIEW_MODEL") or "standard-text-reviewer",
        enable_native_av=enable_native_av,
        privacy_policy="LOCAL_MEDIA_ONLY",
    )

    tools = {
        "python": py_probe,
        "ffmpeg": ff_probe,
        "ffprobe": fp_probe,
        "node": node_probe,
        "git": git_probe,
        "winget": winget_probe,
        "pillow": pillow_probe,
        "ovs_cli": {"available": bool(ovs_cli), "path": ovs_cli, "status": "DISCOVERED" if ovs_cli else "MISSING"},
        "reviewer_vendor": {"available": vendor_ok, "path": str(rrt / "vendor") if vendor_ok else None, "status": "DISCOVERED" if vendor_ok else "MISSING"},
    }

    offline_ready = bool(py_probe["meets_min_version"])
    local_media_ready = bool(offline_ready and ff_probe["meets_min_version"] and fp_probe["meets_min_version"])

    return {
        "schema_version": SCHEMA_VERSION,
        "os": platform.system(),
        "os_release": platform.release(),
        "repo_root": str(ROOT),
        "is_git_checkout": _safe_exists(ROOT / ".git"),
        "bundled_third_party_binaries": False,
        "privacy_boundary": {
            "default_media_policy": "LOCAL_MEDIA_ONLY",
            "account_credentials_stored": False,
            "system_path_mutated": False,
            "user_controls_permissions": True,
        },
        "readiness": {
            "offline_demo_and_planning": offline_ready,
            "ffmpeg_pair_discovered": local_media_ready,
            "local_media_probing_and_cuts": False,
            "full_isolated_subtitle_render": False,
            "isolation": "NOT_TESTED",
        },
        "tools": tools,
        "review_capabilities": cap_eval,
    }


def build_install_plan(env_report: dict[str, Any], *, include_optional: bool = True) -> dict[str, Any]:
    """根据真实环境检测结果生成许可合规的缺失依赖安装计划（不自动安装未授权模型/私有组件）。"""
    tools = env_report.get("tools") or {}
    has_winget = bool((tools.get("winget") or {}).get("available"))
    actions: list[dict[str, Any]] = []
    manual_only: list[dict[str, Any]] = []

    for key in ("python", "ffmpeg", "node", "git"):
        if key == "git" and not include_optional:
            continue
        meta = DEPENDENCY_CATALOG[key]
        probe = tools.get(key) or {}
        if probe.get("meets_min_version") and (
            key != "ffmpeg" or (tools.get("ffprobe") or {}).get("meets_min_version")
        ):
            continue
        if meta.get("install_allowed") and meta.get("winget_id"):
            actions.append({
                "id": key,
                "display_name": meta["display_name"],
                "reason": meta["required_for"],
                "license_note": meta["license_note"],
                "method": "winget" if has_winget else "manual_download",
                "command": (
                    ["winget", "install", "--id", meta["winget_id"], "-e", "--source", "winget"]
                    if has_winget else None
                ),
                "official_url": meta["official_url"],
                "required": key == "python",
            })

    if include_optional and not (tools.get("pillow") or {}).get("meets_min_version"):
        meta = DEPENDENCY_CATALOG["pillow"]
        actions.append({
            "id": "pillow",
            "display_name": meta["display_name"],
            "reason": meta["required_for"],
            "license_note": meta["license_note"],
            "method": "isolated_venv_pip",
            "command": ["<ISOLATED_VENV_PYTHON>", "-m", "pip", "install", "Pillow"],
            "official_url": meta["official_url"],
            "required": False,
        })

    if not (tools.get("ovs_cli") or {}).get("available"):
        manual_only.append({
            "id": "ovs_cli",
            "display_name": "Orkas VideoStudio CLI（可选字幕烧录引擎）",
            "reason": "用于本地隔离分块字幕烧录渲染；若仅用离线 Demo/规划/审片工作台则无需安装。",
            "license_note": "独立 MIT 包，本公开仓库不捆绑二进制，须由用户自行配置独立运行时目录。",
        })
    if not (tools.get("reviewer_vendor") or {}).get("available"):
        manual_only.append({"id": "reviewer_vendor", "display_name": "审片离线依赖",
                            "reason": "在 reviewer_runtime/vendor 准备与隔离 Python 匹配的 NumPy、OpenCV、webrtcvad；Pillow 也可放在此 Python 的 site-packages。"})
    manual_only.append({
        "id": "whisper_models",
        "display_name": DEPENDENCY_CATALOG["whisper_models"]["display_name"],
        "reason": DEPENDENCY_CATALOG["whisper_models"]["required_for"],
        "license_note": DEPENDENCY_CATALOG["whisper_models"]["license_note"],
    })

    return {
        "schema_version": SCHEMA_VERSION,
        "winget_available": has_winget,
        "auto_installable_count": 0,
        "actions": actions,
        "manual_only": manual_only,
        "safety_guarantee": "仅列出人工安装建议，不执行命令或代接受协议。",
    }


def probe_runtime_tool(key: str, path: Path | None) -> dict[str, Any]:
    """A version command cannot substitute one program for another."""
    node = key == "node"
    result = _probe_binary([path], ["-v" if node else "-version"],
                           min_version=DEPENDENCY_CATALOG["node" if node else "ffmpeg"]["min_version"])
    if not node and result["available"] and not result["version_raw"].lower().startswith(key + " version "):
        result.update(available=False, meets_min_version=False, status="WRONG_PROGRAM")
    return {**result, "ok": result["meets_min_version"],
            "summary": result.get("error") or result["version_raw"] or f"缺少 {key}"}


def _vendor_probe(python: str | None, vendor: Path | None) -> dict[str, Any]:
    if not python or not vendor or not vendor.is_dir():
        return {"ok": False, "summary": "缺少配置的 Python 或 reviewer_runtime/vendor"}
    command = [
        python, "-B", "-I", "-c",
        "import sys; sys.path.insert(0,sys.argv[1]); import PIL.Image, numpy, cv2, webrtcvad; "
        "from pathlib import Path; "
        "print(PIL.__version__,numpy.__version__,cv2.__version__); "
        "sys.exit('Bundled reviewer NumPy version must be 2.2.6') "
        "if (Path(sys.argv[1])/'numpy').is_dir() and numpy.__version__ != '2.2.6' else None", str(vendor),
    ]
    try:
        # Native packages can take longer on the first load after extraction.
        # Only retry a timeout. A wrong binary or a missing package needs a real fix.
        for limit in (15, 45):
            try:
                proc = subprocess.run(command, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=limit)
                break
            except subprocess.TimeoutExpired:
                if limit == 45:
                    return {"ok": False, "summary": "审片组件加载两次超时。请检查本机负载和依赖目录，稍后重试。",
                            "path": str(vendor)}
        summary = (proc.stdout if not proc.returncode else proc.stderr).strip()[-240:]
        version = _parse_version_tuple(summary)
        ok = proc.returncode == 0 and bool(version and version >= DEPENDENCY_CATALOG["pillow"]["min_version"])
        return {"ok": ok, "summary": summary, "path": str(vendor)}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "summary": str(exc)}


def runtime_diagnostics(doc: dict[str, Any], python: str | None) -> dict[str, Any]:
    paths, issues = runtime_layout(doc, verify_files=True)
    preview, preview_issues = runtime_layout(doc, preview=True)
    limited = "preview_manifest" in preview
    if limited:
        # Full probing must never run other executables from a preview-only mirror.
        paths, preview_issues = runtime_layout(doc, verify_files=True, preview=True)
    manifest_verified = "verified_manifest" in paths
    probes = {name: probe_runtime_tool(name, paths.get(name) if manifest_verified else None)
              for name in ("ffmpeg", "ffprobe", "node")}
    for name, result in probes.items():
        if not result["ok"]:
            issues.append(f"{name} 未通过版本检查。{result['summary']}")
    cli = paths.get("orkas_cli")
    syntax_ok = False
    detail = "缺少兼容 Orkas CLI 或 Node.js 18+"
    if cli and cli.is_file() and cli.stat().st_size and probes["node"]["ok"]:
        try:
            proc = subprocess.run([str(paths["node"]), "--check", str(cli)], capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=10)
            syntax_ok = proc.returncode == 0
            detail = "仅验证入口语法，运行时依赖须在隔离任务中验证。" if syntax_ok else proc.stderr[-180:]
        except (OSError, subprocess.SubprocessError) as exc:
            detail = str(exc)
    probes["orkas_cli"] = {"ok": syntax_ok, "summary": detail}
    if not syntax_ok:
        issues.append(f"Orkas CLI 未通过入口检查。{detail}")
    probes["reviewer_vendor"] = _vendor_probe(python, paths.get("vendor"))
    if not probes["reviewer_vendor"]["ok"]:
        issues.append("请为隔离 Python 准备 Pillow、NumPy、OpenCV 和 webrtcvad。"
                      + probes["reviewer_vendor"]["summary"])
    preview_ok = manifest_verified and not preview_issues and all(probes[n]["ok"] for n in ("ffmpeg", "ffprobe"))
    return {"issues": issues, "probes": probes, "manifest_verified": manifest_verified and not limited,
            "preview_scope": limited, "preview_ok": preview_ok, "preview_issues": preview_issues,
            "status": "PARTIAL" if issues else "PREFLIGHT_REQUIRED"}


def verify_isolated_config(config_path: Path, *, doc: dict | None = None) -> dict[str, Any]:
    """Read-only verification. Only an isolated run can validate actual media readiness."""
    path = Path(config_path).resolve()
    try:
        if doc is None:
            doc = read_config(path)
    except ConfigError as exc:
        return {"ok": False, "issues": [{"code": "CONFIG_CORRUPT_JSON", "detail": str(exc)}]}
    if doc is None:
        return {"ok": False, "issues": [{"code": "CONFIG_MISSING", "detail": str(path)}]}
    issues = []
    code = absolute_path(doc, "code_root")
    if not code or not (code / "tools/video_workflow.py").is_file() or not (code / "modules/video-director-agent/director.py").is_file():
        issues.append({"code": "INVALID_CODE_ROOT", "detail": "code_root 必须指向包含完整 tools 与 modules 的源码目录。"})
    python = _probe_binary([absolute_path(doc, "python")], ["-B", "-I", "--version"], min_version=MIN_PYTHON)
    if not python["meets_min_version"]:
        issues.append({"code": "INVALID_PYTHON", "detail": "请将 python 设置为 Python 3.12+ 的本机绝对路径。"})
    for key in ("director_jobs", "reviewer_jobs", "heavy_lock", "source_registry", "ascii_media_work", "production_root"):
        target = absolute_path(doc, key)
        if not target and (key in {"director_jobs", "reviewer_jobs", "heavy_lock"} or
                           (key == "production_root" and key in doc)):
            issues.append({"code": f"INVALID_{key.upper()}", "detail": f"{key} 需要本机绝对路径。"})
        if target and any(target.is_relative_to(base) for base in (code, ROOT) if base):
            issues.append({"code": "WORK_INSIDE_CODE_ROOT", "detail": f"{key} 不得位于源码目录内。"})
    if doc.get("account_credentials_stored") is True or doc.get("media_privacy_policy", "LOCAL_MEDIA_ONLY") != "LOCAL_MEDIA_ONLY":
        issues.append({"code": "CREDENTIAL_POLICY_VIOLATION", "detail": "仅支持 LOCAL_MEDIA_ONLY，禁止保存账号凭据。"})
    if type(doc.get("local_token_budget_enforcement", True)) is not bool:
        issues.append({"code": "INVALID_BUDGET_FLAG", "detail": "local_token_budget_enforcement 必须为布尔值。"})
    runtime = absolute_path(doc, "installed_runtime")
    media = runtime_diagnostics(doc, python["path"] if python["meets_min_version"] else None)
    return {
        "schema_version": SCHEMA_VERSION, "ok": not issues,
        "config_sha256": hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
        "python_verified": python, "ffmpeg_verified": media["probes"]["ffmpeg"],
        "ffprobe_verified": media["probes"]["ffprobe"],
        "installed_runtime_exists": bool(runtime and runtime.is_dir()),
        "offline_mode_ready": not issues, "local_media_render_ready": False,
        "media_runtime": media, "appcontainer": "NOT_TESTED",
        "privacy_policy": doc.get("media_privacy_policy", "LOCAL_MEDIA_ONLY"), "issues": issues,
    }


def _create_json(path: Path, doc: dict) -> None:
    # Exclusive creation prevents replacement of an existing or concurrently created file.
    payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    with path.open("x", encoding="utf-8") as stream:
        stream.write(payload)


def configure_isolated_runtime(
    *, home_dir: Path | None = None, work_root: Path | None = None, config_path: Path | None = None,
    runtime_dir: Path | None = None, reviewer_runtime_dir: Path | None = None,
    whisper_runtime_dir: Path | None = None, ascii_work: Path | None = None,
    python_exe: str | None = None, review_model: str | None = None, enable_native_av: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    cfg = outside_source(resolve_config_path(config_path, home_dir=home_dir))
    private_home = cfg.parent.parent if cfg.parent.name == "config" else cfg.parent
    existing = read_config(cfg)
    requested = {key: Path(value).expanduser().resolve() for key, value in {
        "installed_runtime": runtime_dir, "reviewer_runtime": reviewer_runtime_dir,
        "whisper_runtime": whisper_runtime_dir, "ascii_media_work": ascii_work,
        "python": python_exe, "production_root": work_root,
    }.items() if value}
    if existing is not None:
        mismatches = [key for key, value in requested.items()
                      if value != (work_root_for(existing) if key == "production_root" else absolute_path(existing, key))]
        if review_model and existing.get("review_model") != review_model:
            mismatches.append("review_model")
        if mismatches:
            raise ConfigError(f"CONFIG_CONFLICT: 已保留 {cfg}。{', '.join(mismatches)} 与参数不同，"
                              "请用 --config 指向新的文件，或备份并手动修改已有配置。")
        doc = existing
        work = work_root_for(doc)
    else:
        custom_file = config_path or (not home_dir and os.environ.get("VIDEO_DIRECTOR_ENVIRONMENT_CONFIG"))
        default_work = (cfg.parent / (cfg.stem + "-workspace") if custom_file
                        else private_home.with_name(private_home.name + "-workspace"))
        work = outside_source(work_root or default_work)
        if cfg.is_relative_to(work) or work == work.parent:
            raise ValueError("工作目录必须与私有配置目录分开，不能使用磁盘根目录。")
        scratch = outside_source(ascii_work or work / "ascii-work")
        if ascii_work and not str(scratch).isascii():
            raise ValueError("--ascii-work 需要由本人可写、完整路径仅含 ASCII 字符的独立目录。")
        doc = json.loads((ROOT / "profiles/environment.example.json").read_text("utf-8-sig"))
        doc.update({
            "schema_version": 1, "code_root": str(ROOT), "python": str(Path(sys.executable).resolve()),
            "production_root": str(work), "director_jobs": str(work / "director-jobs"),
            "reviewer_jobs": str(work / "reviewer-jobs"), "heavy_lock": str(work / "locks/heavy.lock"),
            "ascii_media_work": str(scratch) if str(scratch).isascii() else "YOUR_ASCII_SCRATCH_DIRECTORY",
            "source_registry": str(work / "source_registry.json"), "media_privacy_policy": "LOCAL_MEDIA_ONLY",
            "review_model": review_model or "standard-text-reviewer", "enable_native_av_review": False,
            "bundled_third_party_binaries": False, "account_credentials_stored": False,
        })
        doc.update({k: str(v) for k, v in requested.items()})
    verification = verify_isolated_config(cfg, doc=doc)
    media = verification["media_runtime"]
    if not dry_run:
        if runtime_dir and media.get("preview_scope"):
            if not media["preview_ok"]:
                raise ValueError("预览运行时无效，未写入配置。" + " | ".join(media["preview_issues"] + media["issues"][:5]))
        elif runtime_dir and (not media["manifest_verified"] or
                              any(not media["probes"][name]["ok"] for name in RUNTIME_FILES)):
            raise ValueError("指定的运行时未通过检查，未写入配置。" + " | ".join(media["issues"][:8]))
        if reviewer_runtime_dir and not media["probes"]["reviewer_vendor"]["ok"]:
            raise ValueError("审片依赖不可用，未写入配置。" + media["probes"]["reviewer_vendor"]["summary"])
        if whisper_runtime_dir and not all((Path(whisper_runtime_dir) / rel).is_file() for rel in
                                           ("bin/whisper-cli.exe", "models/ggml-small.bin")):
            raise ValueError("Whisper 目录须包含 bin/whisper-cli.exe 与 models/ggml-small.bin。")
    env = inspect_environment(runtime_dir=absolute_path(doc, "installed_runtime") if media["manifest_verified"] else None,
                              reviewer_runtime_dir=absolute_path(doc, "reviewer_runtime"),
                              python_exe=doc.get("python") if isinstance(doc.get("python"), str) else None,
                              model_name=doc.get("review_model"), enable_native_av=enable_native_av)
    if media.get("preview_scope") and media.get("preview_ok"):
        for key in ("ffmpeg", "ffprobe"):
            env["tools"][key] = media["probes"][key]
    if existing is None and not verification["ok"]:
        raise ValueError(str(verification["issues"]))
    report = cfg.with_name("runtime-verification.json" if cfg.name.casefold() == "environment.json"
                           else cfg.name + ".runtime-verification.json")
    if cfg.name.casefold() == "runtime-verification.json" or cfg.name.casefold().endswith(".runtime-verification.json"):
        raise ValueError("--config 不能使用保留文件名 runtime-verification.json")
    if existing is None and not dry_run:
        for target in (cfg.parent, work / "director-jobs", work / "reviewer-jobs", work / "locks",
                       absolute_path(doc, "ascii_media_work")):
            if target:
                outside_source(target).mkdir(parents=True, exist_ok=True)
        if report.exists() or report.is_symlink():
            from uuid import uuid4
            report = cfg.with_name(cfg.name + "." + uuid4().hex[:12] + ".runtime-verification.json")
        _create_json(cfg, doc)
        verification["config_sha256"] = hashlib.sha256(cfg.read_bytes()).hexdigest()
        _create_json(report, verification)
    return {
        "schema_version": SCHEMA_VERSION, "status": "READY_OFFLINE_DEMO" if verification["ok"] else "INVALID_CONFIG",
        "config_action": "PRESERVED_EXISTING" if existing is not None else "WOULD_CREATE" if dry_run else "CREATED",
        "config_path": str(cfg), "private_home": str(private_home), "work_root": str(work) if work else None,
        "verification_path": str(report) if existing is None and report.is_file() and not dry_run else None,
        "verification": verification, "environment": env,
        "next_step": f'start-studio.ps1 doctor --config "{cfg}"',
    }


def apply_install_plan(plan: dict[str, Any], *, venv_dir: Path | None = None, dry_run: bool = True) -> dict[str, Any]:
    if not dry_run:
        raise ValueError("仅支持人工安装。请阅读 DEPENDENCIES.md 并自行确认许可。")
    return {"dry_run": True, "results": [
        {"id": row["id"], "status": "MANUAL_REQUIRED", "official_url": row.get("official_url")}
        for row in plan.get("actions", [])
    ]}


def _parser():
    parser = argparse.ArgumentParser(description="Windows 工作室离线初始化与诊断，绝不自动安装。")
    commands = parser.add_subparsers(dest="cmd", required=True)
    for command, help_text in (("setup", "初始化私有配置，不覆盖已有文件"), ("plan", "只读依赖计划"), ("detect", "只读诊断")):
        p = commands.add_parser(command, help=help_text, description=help_text, allow_abbrev=False)
        choice = p.add_mutually_exclusive_group()
        choice.add_argument("--home", type=Path, help="私有目录，兼容已有 config/environment.json")
        choice.add_argument("--config", type=Path, help="指定私有环境文件")
        p.add_argument("--work-root", type=Path, help="工作目录，需在源码外")
        p.add_argument("--ascii-work", type=Path, help="隔离媒体临时目录，路径须全部为 ASCII 字符")
        p.add_argument("--runtime-dir", type=Path, help="含 installed-tools.json 的独立运行时")
        p.add_argument("--reviewer-runtime-dir", type=Path, help="包含 vendor 的审片运行时")
        p.add_argument("--whisper-runtime-dir", type=Path, help="可选的本地 Whisper 目录")
        p.add_argument("--python", help="指定已有 Python 3.12+ 的完整路径")
        p.add_argument("--review-model", "--model", help="声明模型名称，不会启动模型")
        p.add_argument("--enable-native-av", action="store_true", help="仅评估，不授权外发")
        p.add_argument("--core-only", action="store_true", help="精简可选依赖列表")
        if command == "setup":
            p.add_argument("--dry-run", action="store_true", help="只读计划，不修改文件")
            p.add_argument("--launch-demo", action="store_true", help="生成可打开的离线示例和审片工作台")
            p.add_argument("--launch-showcase", action="store_true", help="生成公开合成交互演示台")
            p.add_argument("--apply-deps", action="store_true", help=argparse.SUPPRESS)
    verify = commands.add_parser("verify", help="校验现有配置与运行时")
    verify.add_argument("--config", type=Path)
    return parser


def _execute(args):
    if args.cmd == "verify":
        path = resolve_config_path(args.config)
        result = verify_isolated_config(path)
        return result, 0 if result["ok"] else 2
    if getattr(args, "apply_deps", False):
        raise ValueError("--apply-deps 已禁用。使用 --dry-run 查看人工安装建议，许可须由本人确认。")
    dry = args.cmd != "setup" or args.dry_run
    result = configure_isolated_runtime(
        config_path=args.config, home_dir=args.home, work_root=args.work_root, ascii_work=args.ascii_work,
        runtime_dir=args.runtime_dir, reviewer_runtime_dir=args.reviewer_runtime_dir,
        whisper_runtime_dir=args.whisper_runtime_dir, python_exe=args.python, review_model=args.review_model,
        enable_native_av=args.enable_native_av, dry_run=dry,
    )
    if args.cmd == "detect":
        return {**result["environment"], "config_path": result["config_path"],
                "verification": result["verification"]}, 0 if result["verification"]["ok"] else 2
    result["install_plan"] = build_install_plan(result["environment"], include_optional=not args.core_only)
    result["install_execution"] = apply_install_plan(result["install_plan"])
    if not result["verification"]["ok"]:
        return result, 3
    if not dry and (args.launch_demo or args.launch_showcase):
        work = outside_source(result["work_root"])
        if args.launch_demo:
            import studio_quickstart
            result["demo"] = studio_quickstart.run_demo(work / "quickstart-demo")
            if result["demo"].get("exit_code"):
                return result, result["demo"]["exit_code"]
        if args.launch_showcase:
            import studio_showcase
            result["showcase"] = studio_showcase.generate_showcase(work / "interactive-showcase")
    return result, 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result, code = _execute(args)
    except (ValueError, OSError) as exc:
        code = 5 if isinstance(exc, PermissionError) else 3 if isinstance(exc, ConfigError) else 2
        result = {"status": "ERROR", "error": str(exc), "exit_code": code}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
