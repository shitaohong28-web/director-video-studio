"""Director Video Studio 公开一键入口：分能力自检、安全初始化、离线双方案示例、本地访谈导入与通用运行时配置。

安全边界：
- 严格离线：绝不自动下载、安装依赖、启用付费服务、修改系统 PATH 或覆盖已有用户配置；
- 所有探活均通过本地子进程验证实际可执行性，不只检查文件是否存在；
- 支持从任意工作目录及含中文/空格路径运行，全部返回可信退出码并在失败时保留用户数据。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
for extra in (TOOLS_DIR, ROOT / "modules/video-director-agent", ROOT / "modules/video-reviewer-agent"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import cut_continuity
import director as vd
import plan_drafter
import studio_profiles
import studio_bootstrap as bootstrap
from studio_environment import ConfigError, RUNTIME_FILES, absolute_path, outside_source, read_config, resolve_config_path
import studio_workbench_export as swe
import subtitle_guard
import video_workflow as p0


EXIT_OK = 0
EXIT_NOT_READY = 2
EXIT_CONFIG_ERROR = 3
EXIT_INPUT_ERROR = 4
EXIT_PERMISSION_ERROR = 5


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _resolve_config_path(explicit: str | None) -> Path:
    return resolve_config_path(explicit)


def run_doctor(config_path: Path | None = None) -> dict[str, Any]:
    """Read-only checks. An isolated task must still prove its own AppContainer denial."""
    cfg_path = cfg = cfg_err = verification = None
    try:
        cfg_path = resolve_config_path(config_path)
        cfg = read_config(cfg_path)
        if cfg is not None:
            verification = bootstrap.verify_isolated_config(cfg_path, doc=cfg)
            if not verification["ok"]:
                cfg_err = " | ".join(issue["detail"] for issue in verification["issues"])
        elif config_path or os.environ.get("VIDEO_DIRECTOR_ENVIRONMENT_CONFIG"):
            cfg_err = f"找不到指定配置 {cfg_path}，请检查 --config 或 VIDEO_DIRECTOR_ENVIRONMENT_CONFIG。"
    except ConfigError as exc:
        cfg_err = str(exc)

    # 1. core_metadata
    py_ok = sys.version_info >= (3, 12)
    core_missing = []
    for rel in (
        "modules/video-director-agent/director.py",
        "modules/video-reviewer-agent/reviewer.py",
        "tools/video_workflow.py",
        "tools/plan_drafter.py",
        "tools/subtitle_guard.py",
        "profiles/default.json",
    ):
        if not (ROOT / rel).is_file():
            core_missing.append(rel)
    profile_ok = True
    profile_err = None
    profile_id = "default"
    try:
        ctx = studio_profiles.context()
        profile_id = ctx.get("profile_id", "default")
    except Exception as exc:
        profile_ok = False
        profile_err = str(exc)

    core_status = "READY" if (py_ok and not core_missing and profile_ok) else "BROKEN"
    core_cap = {
        "status": core_status,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "python_executable": sys.executable,
        "profile_id": profile_id,
        "has_git_metadata": (ROOT / ".git").exists(),
        "missing_files": core_missing,
        "profile_error": profile_err,
        "impact": "基础元数据、方案起草、字幕检查和离线测试需要 Python 3.12+ 及核心代码文件。",
        "fix_steps": (
            []
            if core_status == "READY"
            else [
                "安装或指定 Python 3.12+ 解释器（避免调用系统应用商店占位符）。",
                "确认从完整源码包解压，且私有配置 JSON 未损坏。",
            ]
        ),
    }

    # 2. offline_demo
    ui_ok = all((ROOT / "tools/studio-ui" / name).is_file() for name in ("index.html", "styles.css", "app.js"))
    demo_status = "READY" if (core_status == "READY" and ui_ok) else "BROKEN"
    demo_cap = {
        "status": demo_status,
        "workbench_ui_present": ui_ok,
        "impact": "无需素材、账号或 FFmpeg，即可离线生成双方案对比、剪辑时间线、自动审片和可打开的离线工作台 HTML。",
        "fix_steps": (
            ["运行: python -B tools/studio_quickstart.py demo --out <OUTPUT_DIR>"]
            if demo_status == "READY"
            else ["确认 tools/studio-ui 完整存在并先修复 core_metadata 问题。"]
        ),
    }

    # Discovery on PATH cannot satisfy the isolated worker's exact paths.
    media = verification["media_runtime"] if verification else {}
    media_status = "BROKEN" if cfg_err else media.get("status", "NOT_CONFIGURED")
    media_issues = ([cfg_err] if cfg_err else []) + media.get("issues", [])
    if cfg is None and not cfg_err:
        media_issues.append(f"尚未配置本地媒体环境。请先初始化 {cfg_path}")
    discovered = {}
    for tool in ("ffmpeg", "ffprobe", "node", "git"):
        found = shutil.which(tool)
        if found and not bootstrap._is_windows_store_stub(found):
            discovered[tool] = found
    core_cap["git"] = {
        "path": discovered.get("git"), "required": False,
        "note": "ZIP 用户无需安装 Git。仅在需要拉取更新时自行安装 Git 2.30+。",
    }
    media_cap = {
        "status": media_status, "config_path": str(cfg_path) if cfg_path else None,
        "config_present": bool(cfg_path and cfg_path.is_file()), "config_error": cfg_err,
        "probes": media.get("probes", {}), "discovered_on_path": discovered, "issues": media_issues,
        "local_media_render_ready": False,
        "impact": "离线示例、文本规划和字幕检查可以独立使用。完整媒体任务仍需隔离预检和实际渲染。",
        "fix_steps": [
            "缺少配置时执行 setup-windows.ps1。损坏或冲突时请先备份，修复或用 --config 指定唯一文件。",
            "按 DEPENDENCIES.md 准备独立运行时和 reviewer_runtime/vendor。仅系统 PATH 中有 FFmpeg 无法启动工作室渲染。",
            "首次配置可用 --runtime-dir、--reviewer-runtime-dir 和 --ascii-work。已配置请编辑报告所列文件或改用新的 --config。",
            "用 start-studio.ps1 local 在已有的独立输出目录执行隔离任务，检查 AppContainer 预检和 ACL 清理结果。",
        ],
    }

    # Never label files on disk as a passed transcription.
    wh_dir = absolute_path(cfg or {}, "whisper_runtime")
    runtime = absolute_path(cfg or {}, "installed_runtime")
    if not wh_dir and runtime:
        wh_dir = runtime / "whisper"
    present = bool(wh_dir and (wh_dir / "bin/whisper-cli.exe").is_file()
                   and (wh_dir / "models/ggml-small.bin").is_file()
                   and (wh_dir / "models/ggml-small.bin").stat().st_size)
    asr_cap = {
        "status": "NOT_TESTED" if present else "NOT_CONFIGURED",
        "issues": [] if present else ["缺少可选 Whisper CLI 或 ggml-small.bin 模型。"],
        "impact": "仅影响无字幕转录。已有 .srt/.json/.txt 可直接用 import-interview。",
        "fix_steps": ["请自行确认许可并准备 whisper_runtime/bin/whisper-cli.exe 与 models/ggml-small.bin，实际转录须经隔离验证。"],
    }

    if (cfg and cfg_path and cfg_path.name == "preview.json" and cfg_path.parent.parent.name == "sites"):
        from studio_speech_runtime import state as speech_state
        package = speech_state(cfg_path.parent)
        asr_cap.update({
            "portable_package": package,
            "status": "NOT_TESTED" if package == "VERIFY_ON_USE" else "NOT_CONFIGURED",
            "issues": [] if package == "VERIFY_ON_USE" else [
                "便携语音文件需要修复。" if package == "REPAIR_REQUIRED" else "尚未选装本机语音识别。"],
            "fix_steps": ["在 Studio.cmd 选装自动字幕。每次识别均需逐文件校验并隔离运行。",
                          "如文件损坏，在窗口勾选修复并备份旧版，或使用独立 DVS_PORTABLE_ROOT 重新配置。"],
        })

    required = ("tools/local-media-sandbox/launcher.py", "tools/local-media-sandbox/probe.py",
                "modules/video-reviewer-agent/media_policy.py", "tools/node_appcontainer_transport.mjs")
    missing = [name for name in required if not (ROOT / name).is_file()]
    sandbox_status = "UNSUPPORTED" if os.name != "nt" else "BROKEN" if missing else "NOT_TESTED"
    sandbox_cap = {
        "status": sandbox_status, "missing_files": missing,
        "note": "只读诊断不会创建 AppContainer、修改 ACL 或测试联网权限。必须由实际隔离进程通过断网预检。",
        "impact": "缺少隔离能力时禁止媒体解码、转录和渲染。",
        "fix_steps": ["使用完整 ZIP 和非管理员 Windows 会话。请将运行时、独立 Python 和输出放在本人可控的本地目录。"],
    }

    # 6. native_reviewer
    native_cap = {
        "status": "EXTERNAL_SESSION_REQUIRED",
        "note": "真实多 Agent 独立盲审需要 Codex 原生独立上下文会话（collaboration.spawn_agent）；运行 Python 脚本不会模拟或替代原生审片。",
        "impact": "离线自动审片可定位剪口/字幕/同步技术风险，但不能替代原生独立 Reviewer 审查或人类最终看听批准。",
        "fix_steps": ["在具备原生多 Agent 派单能力的 Codex 会话中按 .agents/skills/video-director/SKILL.md 发起独立审片。"],
    }

    overall = "READY_OFFLINE_DEMO" if demo_status == "READY" and not cfg_err else "BLOCKED"

    return {
        "schema_version": 1,
        "overall_status": overall,
        "workspace_root": str(ROOT),
        "private_home": str(studio_profiles.home()),
        "capabilities": {
            "core_metadata": core_cap,
            "offline_demo": demo_cap,
            "media_runtime": media_cap,
            "interview_draft": {
                "status": "PREFLIGHT_REQUIRED" if media.get("preview_ok") and not cfg_err and not missing else "NOT_CONFIGURED",
                "issues": [*media.get("preview_issues", []), *("缺少 " + f for f in missing)],
                "scope": "只支持带时间码的访谈草稿与素材预览，不能替代正式制作与人工审批。",
                "next": "configure-runtime --preview-only，随后用 setup-windows.ps1 --runtime-dir 选择已登记的工具。"
            },
            "transcription_asr": asr_cap,
            "appcontainer_sandbox": sandbox_cap,
            "native_reviewer": native_cap,
        },
        "config_corrupt": bool(cfg_err),
    }


def run_init(*, home_dir: Path | None = None, work_root: Path | None = None,
             config_path: Path | None = None) -> dict[str, Any]:
    """Use the Windows setup implementation and preserve the existing init response format."""
    try:
        result = bootstrap.configure_isolated_runtime(home_dir=home_dir, work_root=work_root, config_path=config_path)
    except ConfigError as exc:
        return {"status": "CORRUPT_CONFIG", "exit_code": EXIT_CONFIG_ERROR,
                "preserved_existing_file": True, "error": str(exc)}
    preserved = result["config_action"] == "PRESERVED_EXISTING"
    valid = result["verification"]["ok"]
    return {
        "status": "INVALID_CONFIG" if not valid else "KEPT_EXISTING" if preserved else "INITIALIZED",
        "exit_code": EXIT_OK if valid else EXIT_CONFIG_ERROR,
        "private_home": result["private_home"], "environment_file": result["config_path"],
        "work_root": result["work_root"], "preserved_existing_file": preserved,
        "issues": result["verification"]["issues"], "next_step": result["next_step"],
    }


def _build_synthetic_demo_research(source_url: str) -> dict[str, Any]:
    return {
        "meta": {
            "source_url": source_url,
            "title": "合成示例访谈：为什么还要坚持做独立工具",
            "duration_seconds": 36.0,
            "origin": "public_offline_synthetic_demo",
            "chapters": [
                {"start": 0.0, "end": 12.0, "title": "起：遭遇质疑与现实压力"},
                {"start": 12.0, "end": 24.0, "title": "承转：推倒重来的关键决定"},
                {"start": 24.0, "end": 36.0, "title": "合：给后来者的收束建议"},
            ],
        },
        "analysis": {
            "overview": "公开离线合成示例（非真实人物或私有访谈），用于验证双方案叙事对比、剪辑时间线、自动审片与离线工作台。",
            "coverage": [
                {"start": 0.0, "end": 12.0, "summary": "主持人发问与早期瓶颈"},
                {"start": 12.0, "end": 24.0, "summary": "受访者讲述转向与代价"},
                {"start": 24.0, "end": 36.0, "summary": "核心结论与收束"},
            ],
        },
        "transcript": {
            "segments": [
                {"start": 0.0, "end": 4.0, "speaker": "INTERVIEWER", "text": ">> 大家都在追大平台的时候，你为什么还坚持做本地工具？"},
                {"start": 4.0, "end": 10.0, "speaker": "GUEST", "text": "其实最开始我也动摇过，因为前半年几乎没人愿意自己配环境。"},
                {"start": 10.0, "end": 14.0, "speaker": "GUEST", "text": "后来我们发现，只要第一次打开就能看到真实结果，大家就愿意留下来。"},
                {"start": 14.0, "end": 20.0, "speaker": "GUEST", "text": "但是为了做到这一点，我们不得不把旧流程推倒重来，砍掉了所有花哨的空壳步骤。"},
                {"start": 20.0, "end": 26.0, "speaker": "INTERVIEWER", "text": ">> 推倒重来最大的代价是什么？"},
                {"start": 26.0, "end": 32.0, "speaker": "GUEST", "text": "代价是前三个月看起来进度变慢了，但换来的是每一步都能被核对、出错也能回退。"},
                {"start": 32.0, "end": 36.0, "speaker": "GUEST", "text": "工具最终不是为了炫技，而是让创作者把时间还给内容本身。"},
            ]
        },
        "offline_local_only": True,
    }


def run_demo(out_dir: Path, *, selected_option: str = "OPT_A_CHRONO") -> dict[str, Any]:
    """完全离线、无素材、无账号生成一个可实际查看的双方案对比、时间线、自动审片和离线工作台 HTML。"""
    out = out_dir.expanduser().resolve()
    if out.is_relative_to(ROOT.resolve()):
        raise ValueError("示例输出目录必须位于源码目录之外，保持源码目录干净")
    out.mkdir(parents=True, exist_ok=True)
    jobs_root = out / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    demo_home = out / "demo-profile"
    demo_home.mkdir(parents=True, exist_ok=True)

    # 隔离到本次演示输出目录，绝不污染用户私人 Profile 或历史工作索引
    old_env = {k: os.environ.get(k) for k in ("VIDEO_DIRECTOR_HOME", "VIDEO_DIRECTOR_JOBS", "VIDEO_DIRECTOR_HISTORY_ROOTS", "VIDEO_DIRECTOR_WORK_INDEX", "VIDEO_STUDIO_OUTPUT_ROOT")}
    os.environ["VIDEO_DIRECTOR_HOME"] = str(demo_home)
    os.environ["VIDEO_DIRECTOR_JOBS"] = str(jobs_root)
    os.environ["VIDEO_DIRECTOR_HISTORY_ROOTS"] = str(jobs_root)
    os.environ["VIDEO_DIRECTOR_WORK_INDEX"] = str(out / "demo_work_index.json")
    os.environ["VIDEO_STUDIO_OUTPUT_ROOT"] = str(out)
    try:
        demo_sha = hashlib.sha256(b"director-video-studio-public-offline-demo-v1").hexdigest()
        source_url = f"local://sha256/{demo_sha}"
        job = vd.intake(
            source_url,
            jobs=jobs_root,
            selection={"subject": "Public Offline Demo Speaker", "topic": "Why Build Local-First Tools", "intent": "new"},
            strict_selection=True,
        )
        research_doc = _build_synthetic_demo_research(source_url)
        research_path = out / "demo_research.json"
        vd.write(research_path, research_doc)

        with vd.lock(job):
            d = vd.Director(job)
            d.m["test_only"] = True
            d.save()
            d.research(str(research_path))
            # 写入合成只读 source_manifest（不触发外部解码器，明确标示 offline_demo_metadata_only）
            src_manifest = {
                "schema_version": 1,
                "sha256": demo_sha,
                "media_path": str(job / "sources/synthetic_demo_placeholder.mp4"),
                "path": str(job / "sources/synthetic_demo_placeholder.mp4"),
                "rights": {"editable": True, "scope": "public_offline_demo", "basis": "synthetic text-only demo"},
                "timebase": {"kind": "synthetic_demo", "verified": True, "fps_rational": "24", "clock_model": "NOT_FRAME_MAPPING"},
                "probe": {"duration": 36.0, "width": 1280, "height": 720, "fps": 24.0, "has_audio": True, "time_base": "1/24", "audio_time_base": "1/48000"},
            }
            vd.write(job / "source_manifest.json", src_manifest)

            opt_a = {
                "option_id": "OPT_A_CHRONO",
                "title": "顺叙问答版（26 秒）：先抛问题，按经历与代价顺势收束",
                "opening_hook": "主持人直接提问：为什么在大平台时代坚持做本地工具？",
                "narrative_thesis": "沿着提问→早期动摇→推倒重来的代价→核心理念自然推进，观众理解成本最低。",
                "story": {"one_big_question": "为什么还要坚持做本地工具？", "one_big_answer": "让每一步可核对，把时间还给内容本身。"},
                "keeps": [
                    {"id": "K1", "in_sec": 0, "out_sec": 4, "attribution": "interviewer_question", "speaker_id": "INTERVIEWER", "purpose": "立题发问", "semantic_basis": "0-4s 完整发问"},
                    {"id": "K2", "in_sec": 4, "out_sec": 10, "attribution": "interviewee_quote", "speaker_id": "GUEST", "purpose": "坦承早期动摇", "semantic_basis": "4-10s 真实困境", "cut_why": "问答直接衔接"},
                    {"id": "K3", "in_sec": 14, "out_sec": 20, "attribution": "interviewee_quote", "speaker_id": "GUEST", "purpose": "推倒重来的转折", "semantic_basis": "14-20s 核心转折", "cut_why": "聚焦最关键的取舍动作"},
                    {"id": "K4", "in_sec": 26, "out_sec": 36, "attribution": "interviewee_quote", "speaker_id": "GUEST", "purpose": "代价与价值收束", "semantic_basis": "26-36s 完整结论", "cut_why": "交代代价后直出核心理念"},
                ],
                "deletes": [
                    {"id": "D1", "in_sec": 10, "out_sec": 14, "reason": "方案 A 压缩中段过渡，把首次体验结论留给方案 B"},
                    {"id": "D2", "in_sec": 20, "out_sec": 26, "reason": "省略第二次追问，用受访者原话直接承接代价"},
                ],
                "omitted_sections": [
                    {"range": [10, 14], "reason": "略去首次可见结果过渡句，换取更紧凑的 26 秒节奏"},
                    {"range": [20, 26], "reason": "略去主持人二次追问，保持受访者主导"},
                ],
                "tradeoff_summary": "优点：逻辑顺畅、有问有答；代价：省略了 10-14s 关于首次结果留住用户的具体观察。",
            }
            opt_b = {
                "option_id": "OPT_B_TENSION",
                "title": "反差倒叙版（20 秒）：开篇直抛推倒重来，再解释首次体验动机",
                "opening_hook": "开场直接切入受访者最锋利的句子：不得不把旧流程推倒重来！",
                "narrative_thesis": "先用强冲突抓注意力，再回溯为什么必须让用户首次打开就看到结果，最后用工具观收尾。",
                "story": {"one_big_question": "为什么宁愿推倒重来也要做首次体验？", "one_big_answer": "只有第一步看到真实结果，工具才真正服务创作者。"},
                "keeps": [
                    {"id": "K1", "in_sec": 14, "out_sec": 20, "attribution": "interviewee_quote", "speaker_id": "GUEST", "purpose": "强冲突开篇", "semantic_basis": "14-20s 推倒重来核心冲突"},
                    {"id": "K2", "in_sec": 10, "out_sec": 14, "attribution": "interviewee_quote", "speaker_id": "GUEST", "purpose": "倒叙回溯动机", "semantic_basis": "10-14s 首次打开见结果", "cut_why": "用前因解释为何必须推倒重来"},
                    {"id": "K3", "in_sec": 20, "out_sec": 26, "attribution": "interviewer_question", "speaker_id": "INTERVIEWER", "purpose": "追问代价", "semantic_basis": "20-26s 追问", "cut_why": "引入外部视角检验代价"},
                    {"id": "K4", "in_sec": 32, "out_sec": 36, "attribution": "interviewee_quote", "speaker_id": "GUEST", "purpose": "金句收尾", "semantic_basis": "32-36s 工具理念收束", "cut_why": "凝练结语"},
                ],
                "deletes": [
                    {"id": "D1", "in_sec": 0, "out_sec": 10, "reason": "方案 B 省去常规开场提问与早期动摇，直接抛出冲突"},
                    {"id": "D2", "in_sec": 26, "out_sec": 32, "reason": "省略三个月变慢细节，更快进入结语"},
                ],
                "omitted_sections": [
                    {"range": [0, 10], "reason": "省去背景提问，节奏更锋利但失去大平台背景铺垫"},
                    {"range": [26, 32], "reason": "省略对追问的直接代价细节，存在问答衔接待核对风险"},
                ],
                "tradeoff_summary": "优点：前 6 秒冲突强烈、仅 20 秒；代价：省去 26-32s 具体代价回答，追问后直接跳金句需人工听审衔接。",
            }

            dual = plan_drafter.build_dual_structural_options(
                research_doc,
                opt_a,
                opt_b,
                recommended_option_id="OPT_A_CHRONO",
                recommendation_reason="方案 A 因果完整、受访者原声占比高且无问答悬空；方案 B 更适合短视频强开篇但省略了具体代价段。",
            )
            dual["deep_narrative_graph"] = plan_drafter.build_deep_narrative_graph(research_doc)
            dual["coherence_audits"] = {
                opt["option_id"]: plan_drafter.audit_narrative_coherence(research_doc, opt)
                for opt in dual["options"]
            }
            chosen_id = selected_option if selected_option in {"OPT_A_CHRONO", "OPT_B_TENSION"} else "OPT_A_CHRONO"
            plan = plan_drafter.draft_plan_from_structural_options(job, dual, selected_option_id=chosen_id)
            plan["chunk_cache"] = {"render_settings": {"fps": 24, "fps_rational": "24", "width": 1280, "height": 720}}
            # 生成与选中方案精确对齐的示例字幕（同时保留 1 条故意超宽提示演示自动审片可读性定位）
            plan["entities"] = []
            for idx, seg in enumerate(p0.active_keep_segments(plan), 1):
                s0 = float(p0.parse_rational(seg["program_in_sec"]))
                s1 = s0 + float(p0.parse_rational(seg["target_sec"]))
                plan["entities"].append({
                    "id": f"SUB_{idx:02d}_ZH",
                    "type": "SUBTITLE",
                    "lane": "ZH",
                    "start": round(s0 + 0.1, 3),
                    "end": round(max(s0 + 0.5, s1 - 0.1), 3),
                    "text": seg.get("original_quote") or seg.get("purpose") or f"段落 {idx}",
                })
            vd.write(job / p0.PLAN_NAME, plan)
            vd.write(job / "DUAL_STRUCTURAL_OPTIONS.json", dual)
            d.m["plan_hash"] = p0.sha256_json(plan)
            d.m["plan_revision"] = int(plan.get("patch_revision", 0))
            d.state("PLANNING", "公开离线示例：已生成双方案对比与可检查计划（未渲染 MP4）")
            d.save()

        # 运行离线自动审片（统一通过 editorial_auto_review 生成可定位/去重/分层报告，绝不冒充已渲染真实音画）
        import editorial_auto_review
        sub_audit = subtitle_guard.audit_subtitles(job, plan, fps=24.0)
        dlg_audit = subtitle_guard.audit_chinese_dialogue(plan, fps=24.0)
        engine_report = editorial_auto_review.build_auto_review_report(
            job,
            plan,
            media_sha256=None,
            subtitle_audit=sub_audit,
        )
        # 导出双方案对比 Markdown & JSON
        dual_json_path = out / "DUAL_OPTIONS_COMPARE.json"
        dual_md_path = out / "DUAL_OPTIONS_COMPARE.md"
        vd.write(dual_json_path, dual)
        md_lines = [
            "# 双结构叙事方案对比（公开离线示例）",
            "",
            f"- 推荐方案：`{dual['recommended_option_id']}`（当前物化：`{chosen_id}`）",
            f"- 推荐依据：{dual['recommendation_reason']}",
            f"- 两方案时间重叠度（Jaccard）：`{dual['structural_difference']['source_overlap_jaccard']}`（顺序是否不同：`{dual['structural_difference']['order_differs']}`）",
            "",
        ]
        for opt in dual["options"]:
            md_lines += [
                f"## {opt['option_id']} · {opt['title']}",
                f"- 核心论点：{opt['narrative_thesis']}",
                f"- 保留段数：{len(opt['keeps'])} 段，总计约 {sum(float(k['out_sec']) - float(k['in_sec']) for k in opt['keeps']):.1f} 秒",
                f"- 省略段数：{len(opt.get('omitted_sections', []))} 处",
                "",
                "| 顺序 | 原片区间 | 归属 | 目的 / 剪辑理由 |",
                "|---|---|---|---|",
            ]
            for i, k in enumerate(opt["keeps"], 1):
                md_lines.append(f"| {i} | `{k['in_sec']}s .. {k['out_sec']}s` | `{k['attribution']}` | {k.get('purpose','')} / {k.get('cut_why','开篇')} |")
            md_lines.append("")
        dual_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

        auto_review = {
            "schema_version": 2,
            "mode": "OFFLINE_STRUCTURAL_AND_SUBTITLE_REVIEW_NO_MEDIA_RENDER",
            "job_dir": str(job),
            "selected_option_id": chosen_id,
            "plan_hash": engine_report["plan_hash"],
            "engine_report": engine_report,
            "subtitle_audit": sub_audit,
            "dialogue_audit": {
                "status": dlg_audit["status"],
                "speaker_count": dlg_audit["speaker_count"],
                "speakers": dlg_audit["speakers"],
                "errors": dlg_audit["errors"],
                "warnings": dlg_audit["warnings"],
            },
            "rendered_media": "NOT_RUN (offline demo without media runtime)",
            "human_perception": "HUMAN_REQUIRED",
        }
        review_json_path = out / "AUTO_REVIEW_SUMMARY.json"
        review_md_path = out / "AUTO_REVIEW_SUMMARY.md"
        vd.write(review_json_path, auto_review)
        rev_md = [
            "# 自动审片与时间线初检报告（公开离线示例）",
            "",
            f"- 当前方案：`{chosen_id}`（Plan Hash `{auto_review['plan_hash'][:12]}`）",
            f"- 自动审片状态：`{engine_report['status']}`（汇总 {engine_report['counts']['grouped_total']} 组 / 原始 {engine_report['counts']['raw_total']} 条）",
            f"- 字幕硬错误：`{sub_audit['error_count']}`，可读性提示：`{sub_audit['warning_count']}`",
            f"- 识别说话人：`{', '.join(dlg_audit['speakers'])}`",
            f"- 真实媒体渲染：`NOT_RUN`（本示例纯离线，零媒体/零外网依赖）",
            "",
            "## 四维诚实分层边界",
            f"- 对白原声同步：`{engine_report['dimensions']['dialogue_audio_sync']['status']}`",
            f"- 剪口与转场逻辑：`{engine_report['dimensions']['transition_logic']['status']}`",
            f"- 真人唇形口型：`{engine_report['dimensions']['human_lipsync']['status']}`",
            f"- 主观听感与节奏：`{engine_report['dimensions']['subjective_audio_aesthetics']['status']}`",
            "",
            "## 优先处理问题（Top-N）",
        ]
        if engine_report["top_priority_issues"]:
            for item in engine_report["top_priority_issues"]:
                act = item.get("suggested_action") or {}
                patch_hint = "（附可执行 replace_subtitle 局部补丁）" if act.get("proposed_patch") else ""
                rev_md.append(
                    f"- `[{item['severity']}][{item['code']}]` 节目 `{item['program_range_sec'][0]}s..{item['program_range_sec'][1]}s`"
                    f"（原片 `{item['source_range_sec']}`）：{act.get('detail','')}{patch_hint}"
                )
        else:
            rev_md.append("- 无字幕或结构警告。")
        review_md_path.write_text("\n".join(rev_md) + "\n", encoding="utf-8")

        # 导出单文件离线只读工作台 HTML（双击即可在浏览器查看多轨时间轴、双方案与审片）
        wb_html_path = out / "review_workbench.html"
        wb_info = swe.export_static_workbench(job, out_path=wb_html_path)

        next_steps_md = out / "NEXT_STEPS.md"
        next_steps_md.write_text(
            "\n".join([
                "# 下一步：把示例替换为你自己的本地访谈",
                "",
                "1. 直接双击打开离线工作台查看本次示例结果：`review_workbench.html`",
                "2. 查看两种剪法结构对比：`DUAL_OPTIONS_COMPARE.md`",
                "3. 查看自动审片明细：`AUTO_REVIEW_SUMMARY.md`",
                "4. 导入你自己的访谈字幕（.srt / .json / .txt）与可选本地视频：",
                "   `python -B tools/studio_quickstart.py import-interview --transcript <YOUR_TRANSCRIPT.srt> --out <YOUR_JOB_OUT> --subject \"人物名\" --topic \"主题\"`",
                "5. 如需本机隔离渲染可播放 MP4，先运行环境诊断查看缺项：",
                "   `python -B tools/studio_quickstart.py doctor`",
            ]) + "\n",
            encoding="utf-8",
        )

        return {
            "status": "DEMO_READY",
            "exit_code": EXIT_OK,
            "offline_only": True,
            "selected_option_id": chosen_id,
            "job_dir": str(job),
            "outputs": {
                "workbench_html": str(wb_html_path),
                "dual_options_md": str(dual_md_path),
                "dual_options_json": str(dual_json_path),
                "plan_json": str(job / p0.PLAN_NAME),
                "auto_review_md": str(review_md_path),
                "auto_review_json": str(review_json_path),
                "next_steps_md": str(next_steps_md),
            },
            "workbench_bytes": wb_info["bytes"],
            "subtitle_warnings": sub_audit["warning_count"],
            "media_rendered": False,
            "final_master_generated": False,
        }
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _parse_srt_timestamp(ts: str) -> float:
    m = re.fullmatch(r"(?:(\d+):)?([0-5]?\d):([0-5]\d)(?:[,.](\d{1,3}))?", ts.strip())
    if not m:
        raise ValueError(f"非法时间戳 {ts!r}，请使用 00:00:00,000")
    h, minute, sec, digits = m.groups()
    return int(h or 0) * 3600 + int(minute) * 60 + int(sec) + int((digits or "").ljust(3, "0")) / 1000


def _speaker_line(body: str) -> tuple[str, str]:
    m = re.match(r"^([^：:\n]{1,24})[：:]\s*(.+)$", body)
    if m and plan_drafter.is_transcript_role(m.group(1).strip()):
        return m.group(1).strip(), m.group(2).strip()
    return "UNKNOWN_SPEAKER", body


def _word_times(rows):
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError("words 必须为逐词时间列表")
    result = p0.flatten_words(rows)
    if (len(result) != len(rows) or any(not isinstance(r, dict)
            or not isinstance(r.get("word", r.get("text")), str) for r in rows)
            or any(not w["word"].strip() or w["start"] < 0 for w in result)):
        raise ValueError("逐词时间不完整，请核对 words 的正文和起止秒数")
    return result


def _load_user_transcript(path: Path, *, metadata=None) -> list[dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(f"找不到转录/字幕文件 {path}")
    raw = path.read_text(encoding="utf-8-sig")
    suffix = path.suffix.lower()
    out = []
    global_estimate = False

    def append(text, start, end, speaker=None, source=None):
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"第 {len(out)+1} 条缺少正文")
        body = text.strip()
        if not speaker:
            speaker, body = _speaker_line(body)
        approx = start is None and end is None
        if approx:
            start = out[-1]["end"] if out else 0.0
            end = start + max(2.0, min(10.0, len(body) / 5.0))
        try:
            if type(start) is bool or type(end) is bool:
                raise TypeError()
            lo, hi = round(float(start), 3), round(float(end), 3)
        except (ValueError, TypeError, OverflowError) as err:
            raise ValueError(f"第 {len(out)+1} 条需要完整起止时间") from err
        if (not math.isfinite(lo + hi) or lo < 0 or hi <= lo
                or out and lo < out[-1]["start"]):
            raise ValueError(f"第 {len(out)+1} 条时间非法或顺序倒置 {lo}..{hi}")
        row = {"start": lo, "end": hi, "speaker": str(speaker).strip() or "UNKNOWN_SPEAKER",
               "text": body, "timing_basis": "estimated" if approx or global_estimate else "transcript"}
        if source:
            if source.get("words") is not None:
                row["words"] = _word_times(source["words"])
            for key in ("speaker_id", "speaker_role", "role", "attribution"):
                if key in source:
                    row[key] = source[key]
            if str(source.get("timing_basis")).strip().lower() == "estimated":
                row["timing_basis"] = "estimated"
        out.append(row)

    if suffix == ".json":
        doc = json.loads(raw)
        data = doc.get("transcript", doc) if isinstance(doc, dict) else doc
        layers = [layer for layer in [doc, data, (doc.get("meta") if isinstance(doc, dict) else None)]
                  if isinstance(layer, dict)]
        global_estimate = any(str(layer.get("timing_basis")).strip().lower() == "estimated"
                              for layer in layers)
        global_words = [_word_times(layer["words"]) for layer in layers if layer.get("words") is not None]
        if global_words and any(w != global_words[0] for w in global_words):
            raise ValueError("转录包含冲突的全局词表")
        if metadata is not None and global_words and global_words[0]:
            metadata["words"] = global_words[0]
        segs = data.get("segments") if isinstance(data, dict) else data
        if not isinstance(segs, list):
            raise ValueError("JSON 转录必须包含 segments 或 transcript.segments 列表")
        for row in segs:
            if not isinstance(row, dict):
                raise ValueError(f"第 {len(out)+1} 条转录格式非法")
            append(row.get("text"), row.get("start", row.get("in_sec")), row.get("end", row.get("out_sec")),
                   row.get("speaker") or row.get("speaker_id"), row)
    elif suffix == ".srt":
        for block in re.split(r"\n\s*\n", raw.strip()):
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            if lines and lines[0].isdigit():
                lines.pop(0)
            parts = lines[0].split("-->") if lines else []
            if len(parts) != 2:
                raise ValueError(f"第 {len(out)+1} 条 SRT 时间行无效，请检查 -->")
            append(" ".join(lines[1:]), _parse_srt_timestamp(parts[0]),
                   _parse_srt_timestamp(parts[1].strip().partition(" ")[0]))
    elif suffix == ".txt":
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            stamp = re.match(r"^\[([\d:.,]+)\s*[-–—]\s*([\d:.,]+)\]\s*(.*)$", line)
            if stamp:
                append(stamp[3], _parse_srt_timestamp(stamp[1]), _parse_srt_timestamp(stamp[2]))
            elif re.match(r"^\[\d+:", line):
                raise ValueError("时间标签应写成 [00:00-00:05] 说话人：内容")
            else:
                append(line, None, None)
    else:
        raise ValueError("请提供 .json、.srt 或 .txt 转录")
    if not out:
        raise ValueError("转录为空")
    return out


def _structure_proposal(research, out, topic, target, requested, anchors=None, breaks=None):
    if any(row.get("timing_basis") == "estimated" for row in research["transcript"]["segments"]):
        return {"status": "TIMECODES_REQUIRED", "reason": "部分时间由字数估算，仅供阅读。请补齐原片时间后再选段。"}
    try:
        options = plan_drafter.suggest_dual_structural_options(
            research, target_duration_sec=target, goal=topic, anchor_seconds=anchors, break_before_seconds=breaks)
    except plan_drafter.PlanDraftError as exc:
        if str(exc).startswith(("NARRATIVE_TOO_SHORT", "NARRATIVE_INSUFFICIENT", "STRUCTURAL_OPTIONS_NOT_DISTINCT")):
            return {"status": "MORE_MATERIAL_REQUIRED", "reason": str(exc)}
        raise
    ids = [o["option_id"] for o in options["options"]]
    selected = ids[0 if requested == "A" else 1] if requested else options["recommended_option_id"]
    brief = {"content_profile": "interview", "goal": topic, "target_duration_sec": target,
             "selected_option_id": selected, "structural_options": options}
    path = out / "edit_brief.json"
    from studio_options_view import render_options
    html = out / "compare.html"
    comparison = render_options(brief, research["meta"]["title"])
    check = options["topic_check"]
    return {"status": "PROPOSALS_READY", "_brief": brief, "_comparison": comparison,
            "brief": str(path), "compare_html": str(html),
            "anchor_seconds": check["anchor_seconds"],
            "topic_check": "CHECK_ANCHORS" if anchors else
                           "NO_KEYWORD_MATCH" if check["options"][selected]["no_goal_terms_found"]
                           else "HUMAN_REVIEW_REQUIRED",
            "selected_option_id": selected, "selection_origin": "explicit" if requested else "recommendation",
            "human_review_required": True, "duration_fit": options["option_comparison"]["duration_fit"],
            "reason": options["recommendation_reason"]}


def run_import_interview(
    transcript_path: Path,
    out_dir: Path,
    *,
    subject: str,
    topic: str,
    media_path: Path | None = None,
    target_duration_sec: float | None = None,
    option: str | None = None,
    anchor_seconds: list[float] | None = None,
    break_before_seconds: list[float] | None = None,
) -> dict[str, Any]:
    """把用户自己的本地访谈字幕/转录（.srt/.json/.txt）与可选本地视频导入标准 Director Job 并完成叙事分析。"""
    out = out_dir.expanduser().resolve()
    if out.is_relative_to(ROOT.resolve()):
        raise ValueError("导入输出目录必须位于源码目录之外")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("请选择新的空目录，以免混用或覆盖之前的访谈任务")
    if target_duration_sec is not None and (not math.isfinite(target_duration_sec) or target_duration_sec <= 0):
        raise ValueError("目标时长必须是大于零的秒数")
    if option not in (None, "A", "B"):
        raise ValueError("可选方案为 A 或 B")
    metadata = {}
    transcript_hash = _sha256_file(transcript_path.expanduser().resolve())
    segs = _load_user_transcript(transcript_path.expanduser().resolve(), metadata=metadata)
    if _sha256_file(transcript_path.expanduser().resolve()) != transcript_hash:
        raise ValueError("转录文件在导入时发生变化")
    duration = max(s["end"] for s in segs)

    media_sha = None
    media_resolved = None
    if media_path is not None:
        media_resolved = media_path.expanduser().resolve()
        if not media_resolved.is_file():
            raise FileNotFoundError(f"找不到本地视频文件: {media_resolved}")
        media_sha = _sha256_file(media_resolved)
    else:
        media_sha = transcript_hash

    source_url = f"local://sha256/{media_sha}"
    research_doc = {
        "meta": {
            "source_url": source_url,
            "title": f"{subject} - {topic}",
            "duration_seconds": duration,
            "origin": "local_user_import",
            "timing_basis": "estimated" if any(r["timing_basis"] == "estimated" for r in segs) else "transcript",
            "source_verified": False, "transcript_sha256": transcript_hash,
            "imported_transcript": str(transcript_path.expanduser().resolve()),
            "imported_media": str(media_resolved) if media_resolved else None,
        },
        "analysis": {
            "overview": f"本地导入访谈转录，共 {len(segs)} 条话轮，总时长约 {duration:.1f} 秒。",
            "coverage": [{"start": 0.0, "end": duration, "summary": "完整本地转录导入"}],
        },
        "transcript": {"segments": segs, **metadata},
        "offline_local_only": True,
    }
    proposals = _structure_proposal(research_doc, out, topic, target_duration_sec, option, anchor_seconds, break_before_seconds)
    # Reject unusable marks before reserving a job directory or recording a topic.
    out.mkdir(parents=True, exist_ok=True)
    jobs_root = out / "jobs"
    jobs_root.mkdir(parents=True, exist_ok=True)
    job = vd.intake(
        source_url,
        jobs=jobs_root,
        selection={"subject": subject, "topic": topic, "intent": "new"},
        strict_selection=True,
    )
    if proposals.get("brief"):
        vd.write(Path(proposals["brief"]), proposals.pop("_brief"))
        Path(proposals["compare_html"]).write_text(proposals.pop("_comparison"), encoding="utf-8")
        # Bind the original two alternatives before storing the immutable research snapshot.
        research_doc["meta"]["brief_sha256"] = _sha256_file(Path(proposals["brief"]))
    rp = out / "imported_research.json"
    vd.write(rp, research_doc)
    with vd.lock(job):
        d = vd.Director(job)
        d.research(str(rp))
        d.save()
    narrative = plan_drafter.analyze_interview_narrative(research_doc)
    nar_path = out / "NARRATIVE_ANALYSIS.json"
    vd.write(nar_path, narrative)
    return {
        "status": "IMPORTED_READY_FOR_PLANNING",
        "structure": proposals,
        "timing_basis": research_doc["meta"]["timing_basis"],
        "exit_code": EXIT_OK,
        "job_dir": str(job),
        "research_json": str(rp),
        "narrative_analysis_json": str(nar_path),
        "segment_count": len(segs),
        "duration_seconds": duration,
        "media_attached": bool(media_resolved),
        "can_prepare_media_draft": bool(media_resolved and proposals.get("brief")),
        "media_sha256": media_sha if media_resolved else None,
        "transcript_sha256": transcript_hash,
        "next_steps": [
            f"打开 {proposals['compare_html']} 对照剪口与复听建议。" if proposals.get("compare_html") else proposals["reason"],
            ("本次仅供文本策划。若要剪辑，另选空目录并加 --media 重新导入。" if not media_resolved
             else "核对授权与原片时间后，用 local 的 interview-draft 命令登记和探测原片，生成所选草稿。"
             if proposals.get("brief") else "请补齐带时间的转录，另选空目录重新导入。"),
        ],
    }


def run_configure_runtime(
    out_dir: Path,
    *,
    ffmpeg: str | None = None,
    ffprobe: str | None = None,
    node: str | None = None,
    orkas_cli: str | None = None,
    reviewer_vendor: str | None = None,
    whisper_dir: str | None = None,
    preview_only: bool = False,
) -> dict[str, Any]:
    """Mirror already installed files. An external CLI path alone is unusable in AppContainer."""
    out = outside_source(out_dir)
    manifest_path = out / "installed-tools.json"
    if manifest_path.exists():
        raise ValueError(f"已有运行时清单，已保留原文件。请直接用 setup-windows.ps1 --runtime-dir 指向 {out} 或换新目录。")
    if preview_only:
        if any((node, orkas_cli, reviewer_vendor, whisper_dir)):
            raise ValueError("--preview-only 仅接受 FFmpeg 和 ffprobe。")
        if out.exists() and any(out.iterdir()):
            raise ValueError("请为预览运行时选择新的空目录。")
    selected = {}
    probes = {}
    for key, explicit in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe), ("node", node)):
        if preview_only and key == "node":
            continue
        raw = explicit or shutil.which(key)
        path = Path(raw).expanduser().resolve() if raw and not bootstrap._is_windows_store_stub(raw) else None
        probes[key] = bootstrap.probe_runtime_tool(key, path)
        if probes[key]["ok"]:
            selected[RUNTIME_FILES[key]] = path
    missing = [key for key in probes if not probes[key]["ok"]]
    if not (probes["ffmpeg"]["ok"] and probes["ffprobe"]["ok"]):
        return {"status": "MISSING_REQUIRED_TOOLS", "exit_code": EXIT_NOT_READY, "probes": probes,
                "missing": missing, "note": "请分别提供 FFmpeg 和 ffprobe 5+。未生成清单。"}

    cli = Path(orkas_cli).expanduser().resolve() if orkas_cli else None
    if cli and cli.is_file() and cli.as_posix().endswith("/node_modules/@orkas/video-studio/dist/index.js"):
        packages = cli.parents[3]
        for name in ("@orkas/video-studio", "@orkas/video-studio-core", "@orkas/video-studio-tools", "citty", "consola"):
            package = packages / name
            if not (package / "package.json").is_file() or not (package / "dist").is_dir():
                missing.append(name)
                continue
            notices = (package / name for name in ("LICENSE", "LICENSE.md", "LICENSE.txt", "NOTICE"))
            for source in (package / "package.json", *notices, *(package / "dist").rglob("*")):
                if source.is_file():
                    if not source.resolve().is_relative_to(package.resolve()):
                        raise ValueError(f"工具包内存在指向外部的链接 {source}")
                    rel = "orkas-cli-v2/node_modules/" + source.relative_to(packages).as_posix()
                    selected[rel] = source
    if RUNTIME_FILES["orkas_cli"] not in selected:
        missing.append("orkas_cli")
    vendor = Path(reviewer_vendor).expanduser().resolve() if reviewer_vendor else None
    if vendor and vendor.name.lower() != "vendor":
        raise ValueError("--reviewer-vendor 需要指向审片运行时下名为 vendor 的子目录。")
    whisper = Path(whisper_dir).expanduser().resolve() if whisper_dir else None
    if whisper and not all((whisper / part).is_file() for part in ("bin/whisper-cli.exe", "models/ggml-small.bin")):
        raise ValueError("--whisper-dir 缺少 bin/whisper-cli.exe 或 models/ggml-small.bin。")

    files = []
    for rel, source in selected.items():
        dest = out / rel
        if not dest.resolve().is_relative_to(out):
            raise ValueError(f"输出目录内存在外部链接 {dest}")
        digest = _sha256_file(source)
        if dest.exists() and _sha256_file(dest) != digest:
            raise ValueError(f"保留已有的不同版本文件，请更换新目录 {dest}")
        files.append({"source": str(source), "path": str(dest), "sha256": digest, "bytes": source.stat().st_size})
    for entry in files:
        dest = Path(entry["path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            with Path(entry["source"]).open("rb") as src, dest.open("xb") as dst:
                shutil.copyfileobj(src, dst)
    manifest = {"schema_version": 1, "kind": "user_local_runtime_manifest", "files": files,
                "provenance": "LOCAL_INVENTORY_ONLY", "publisher_signature_verified": False,
                "network": False, "installed_tool_changes": False,
                "path_prefix": [str(out / "ffmpeg"), str(out / "node")]}
    if preview_only:
        manifest.update(scope="interview-preview", path_prefix=[str(out / "ffmpeg")])
    with manifest_path.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
    patch = {"installed_runtime": str(out)}
    if vendor:
        patch["reviewer_runtime"] = str(vendor.parent)
    if whisper:
        patch["whisper_runtime"] = str(whisper)
    check = bootstrap.runtime_diagnostics({**patch, "python": sys.executable}, sys.executable)
    if preview_only:
        # The source programs may have depended on DLLs not present in the mirror.
        pair = {k: check["probes"][k] for k in ("ffmpeg", "ffprobe")}
        ok = check["preview_scope"] and all(p["ok"] for p in pair.values())
        return {"status": "PREVIEW_TOOLS_STAGED" if ok else "UNUSABLE_PREVIEW_TOOLS",
                "exit_code": EXIT_OK if ok else EXIT_NOT_READY, "manifest": str(manifest_path),
                "probes": pair, "configuration_fields": patch, "full_render": False,
                "next": "用 setup-windows.ps1 --runtime-dir 指定此目录。" if ok else
                        "请使用能独立运行的 FFmpeg 和 ffprobe，并另选新目录重试。"}
    # Partial mirrors can have valid FFmpeg tools even though their manifest is incomplete.
    if check["manifest_verified"]:
        probes = check["probes"]
    else:
        probes.update({key: check["probes"][key] for key in ("reviewer_vendor", "orkas_cli")})
        missing.append("complete_manifest")
    for key in ("reviewer_vendor", "orkas_cli"):
        if not probes[key]["ok"] and key not in missing:
            missing.append(key)
    return {
        "status": "LIMITED_FFMPEG_ONLY" if missing else "RUNTIME_STAGED",
        "exit_code": EXIT_NOT_READY if missing else EXIT_OK, "manifest": str(manifest_path),
        "probes": probes, "missing_for_full_render": missing, "configuration_fields": patch,
        "note": "仅登记本机文件，未更改原配置。请按 configuration_fields 配置 environment.json，再运行 doctor 和实际隔离任务。",
    }


def _print_human_summary(cmd: str, payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="studio_quickstart.py",
        description="Director Video Studio 一键入口：自检(doctor)、初始化(init)、离线示例(demo)、导入访谈(import-interview)与运行时登记(configure-runtime)。",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="分能力探活检查（基础/离线示例/媒体/转录/沙盒/原生审片）")
    p_doc.add_argument("--config", help="指定 environment.json 路径")

    p_init = sub.add_parser("init", help="安全初始化私有配置与 environment.json 模板（不覆盖已有文件）")
    p_init.add_argument("--config", help="指定 environment.json 路径")
    p_init.add_argument("--home", help="指定仓库外的私有配置目录")
    p_init.add_argument("--work-root", help="指定存放任务与缓存的数据根目录")

    p_demo = sub.add_parser("demo", help="离线生成可查看的双方案对比、时间线、自动审片与离线工作台 HTML")
    p_demo.add_argument("--out", required=True, help="源码目录外的输出目录（支持中文与空格）")
    p_demo.add_argument("--option", default="OPT_A_CHRONO", choices=["OPT_A_CHRONO", "OPT_B_TENSION"], help="选择物化的叙事方案")

    p_imp = sub.add_parser("import-interview", help="把用户自己的 .srt/.json/.txt 访谈稿与可选本地视频导入标准 Job")
    p_imp.add_argument("--transcript", required=True, help="本地访谈转录或字幕文件 (.srt / .json / .txt)")
    p_imp.add_argument("--out", required=True, help="源码目录外的空目录")
    p_imp.add_argument("--config", help="沿用安装时选择的 environment.json 和私有档案")
    p_imp.add_argument("--subject", required=True, help="受访人物或主题对象")
    p_imp.add_argument("--topic", required=True, help="本期核心话题")
    p_imp.add_argument("--target-duration", type=float, help="希望保留的原声秒数，例如 210")
    p_imp.add_argument("--anchor-second", type=float, action="append",
                       help="关键原声所在的原片秒数，可重复。两版均保留完整语境，首个标记优先用于 B 开篇")
    p_imp.add_argument("--break-before-second", type=float, action="append",
                       help="指定新话题第一句在原片的起始秒数，允许在这里分组。不可拆词或拆开问答")
    p_imp.add_argument("--option", choices=("A", "B"), help="选择 A 顺叙或 B 重组，仅供草案")
    p_imp.add_argument("--media", help="可选：本地原始访谈视频路径（仅只读摘要登记）")

    p_rt = sub.add_parser("configure-runtime", help="探活并登记本机已安装的 FFmpeg/Node/Orkas/Vendor 运行时（零下载）")
    p_rt.add_argument("--out", required=True, help="运行时清单输出目录（源码目录外）")
    p_rt.add_argument("--preview-only", action="store_true", help="只登记 FFmpeg 和 ffprobe，供访谈草稿和素材预览使用")
    p_rt.add_argument("--ffmpeg", help="ffmpeg 可执行文件路径")
    p_rt.add_argument("--ffprobe", help="ffprobe 可执行文件路径")
    p_rt.add_argument("--node", help="node 可执行文件路径")
    p_rt.add_argument("--orkas-cli", help="兼容 Orkas CLI 的 dist/index.js 路径")
    p_rt.add_argument("--reviewer-vendor", help="reviewer vendor 目录路径")
    p_rt.add_argument("--whisper-dir", help="可选：本地 Whisper 目录")

    p_sc = sub.add_parser("showcase", help="生成纯虚构授权素材的公开单文件交互演示台 HTML（零外网）")
    p_sc.add_argument("--out", required=True, help="源码目录外的输出目录")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            res = run_doctor(Path(args.config) if args.config else None)
            _print_human_summary("doctor", res)
            if res.get("config_corrupt"):
                return EXIT_CONFIG_ERROR
            return EXIT_OK if res["overall_status"] in {"READY_FULL_LOCAL", "READY_OFFLINE_DEMO"} else EXIT_NOT_READY
        if args.command == "init":
            res = run_init(
                home_dir=Path(args.home) if args.home else None,
                work_root=Path(args.work_root) if args.work_root else None,
                config_path=Path(args.config) if args.config else None,
            )
            _print_human_summary("init", res)
            return int(res.get("exit_code", EXIT_OK))
        if args.command == "demo":
            res = run_demo(Path(args.out), selected_option=args.option)
            _print_human_summary("demo", res)
            return int(res.get("exit_code", EXIT_OK))
        if args.command == "import-interview":
            cfg = resolve_config_path(args.config)
            if args.config or os.environ.get("VIDEO_DIRECTOR_ENVIRONMENT_CONFIG") or cfg.is_file():
                if read_config(cfg) is None:
                    raise ValueError(f"指定配置不存在 {cfg}")
                os.environ["VIDEO_DIRECTOR_ENVIRONMENT_CONFIG"] = str(cfg)
                os.environ["VIDEO_DIRECTOR_HOME"] = str(cfg.parent.parent if cfg.parent.name == "config" else cfg.parent)
            res = run_import_interview(
                Path(args.transcript),
                Path(args.out),
                subject=args.subject,
                topic=args.topic,
                media_path=Path(args.media) if args.media else None,
                target_duration_sec=args.target_duration, option=args.option, anchor_seconds=args.anchor_second,
                break_before_seconds=args.break_before_second,
            )
            _print_human_summary("import-interview", res)
            return int(res.get("exit_code", EXIT_OK))
        if args.command == "showcase":
            import studio_showcase
            res = studio_showcase.generate_showcase(Path(args.out))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return EXIT_OK
        if args.command == "configure-runtime":
            res = run_configure_runtime(
                Path(args.out),
                ffmpeg=args.ffmpeg,
                ffprobe=args.ffprobe,
                node=args.node,
                orkas_cli=args.orkas_cli,
                reviewer_vendor=args.reviewer_vendor,
                whisper_dir=args.whisper_dir, preview_only=args.preview_only,
            )
            _print_human_summary("configure-runtime", res)
            return int(res.get("exit_code", EXIT_OK))
    except PermissionError as exc:
        print(json.dumps({"status": "PERMISSION_DENIED", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return EXIT_PERMISSION_ERROR
    except (OSError, ValueError, vd.DirectorError) as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return EXIT_INPUT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
