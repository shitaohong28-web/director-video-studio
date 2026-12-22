"""从带时间轴访谈研究稿与简洁制作需求起草可校验 MASTER_EDIT_PLAN.json（N68）。

纯确定性、离线工具：
- 严格校验必需依据（source_manifest.json、research/run.json、故事主轴、删段理由、真实原话出处）；
- 自动计算精确有理数 program_in_sec / target_sec；
- 自动识别中英文转折与限定语并生成 protect 保护区，防止核心语义被剪口切丢；
- 自动生成经智能断行和可读性审计的字幕草案，并诚实标明 transcript-only（未听音）。
"""
from __future__ import annotations

import copy
from fractions import Fraction
import json
import math
from pathlib import Path
import re
from typing import Any

import subtitle_guard
import video_workflow as p0


PIVOT_PATTERNS = (
    r"不过", r"但是", r"然而", r"可是", r"其实", r"相反",
    r"只有", r"除非", r"必须", r"前提", r"代价", r"关键在于", r"绝不", r"不能",
    r"\bhowever\b", r"\bbut\b", r"\bunless\b", r"\bonly if\b", r"\bmust\b", r"\btrade-?off\b",
)
PIVOT_REGEX = re.compile("|".join(PIVOT_PATTERNS), re.IGNORECASE)


class PlanDraftError(ValueError):
    pass


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PlanDraftError(f"无法读取 JSON: {path}: {exc}") from exc


def _merge_intervals(intervals: list[tuple[Fraction, Fraction]]) -> list[tuple[Fraction, Fraction]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda row: (row[0], row[1]))
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def _normalize_transcript_rows(research: dict[str, Any]) -> list[dict[str, Any]]:
    raw_rows = (research.get("transcript") or {}).get("segments") or []
    duration = p0.parse_rational((research.get("meta") or {}).get("duration_seconds", 0))
    rows: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_rows):
        if not isinstance(row, dict):
            continue
        start = p0.parse_rational(row.get("start", row.get("seconds", 0)))
        if "end" in row and row["end"] is not None:
            end = p0.parse_rational(row["end"])
        elif idx + 1 < len(raw_rows):
            nxt = raw_rows[idx + 1]
            end = p0.parse_rational(nxt.get("start", nxt.get("seconds", start)))
        else:
            end = duration if duration > start else start
        text = str(row.get("text", "")).strip()
        if end > start and text:
            rows.append({"start": start, "end": end, "text": text, "raw": row, "index": idx})
    return sorted(rows, key=lambda r: r["start"])


def outward_frame_range(start: Any, end: Any, fps: Any = "30000/1001") -> list[str]:
    """把保留区间向外扩至最近整帧。返回精确有理数秒，仍需核查相邻词与剪口。"""
    left, right, rate = map(p0.parse_rational, (start, end, fps))
    if rate <= 0 or not 0 <= left < right:
        raise PlanDraftError("DRAFT_INVALID_RANGE: 帧率或区间无效")
    return [str(math.floor(left * rate) / rate), str(math.ceil(right * rate) / rate)]


def _frame_period(source: dict[str, Any]) -> Fraction:
    fps = p0.parse_rational((source.get("probe") or {}).get("fps_rational") or 0)
    return 1 / fps if fps > 0 else Fraction(0)


def _is_lexical(word: str) -> bool:
    return bool(p0._spoken_text(re.sub(r"\[(?:MUSIC|BLANK_AUDIO|SILENCE|APPLAUSE|LAUGHTER)\]", "", word, flags=re.I)))


def _check_speech_cuts(
    job: Path, source: dict[str, Any], research: dict[str, Any],
    rows: list[dict[str, Any]], plan: dict[str, Any],
) -> dict[str, Any]:
    """只放行节目和源时间同时连续的分段点。跳剪不自动移动，须重选有依据的边界。"""
    edges: set[Fraction] = set()
    continuous = []
    previous = None
    for seg in p0.active_keep_segments(plan):
        start = p0.parse_rational(seg["spec"]["in_sec"])
        end = p0.parse_rational(seg["spec"]["out_sec"])
        p_start = p0.parse_rational(seg["program_in_sec"])
        if previous and previous == (start, p_start, seg.get("source")):
            continuous.append(p0.format_rational(start))
        else:
            if previous:
                edges.add(previous[0])
            edges.add(start)
        previous = (end, p_start + p0.parse_rational(seg["target_sec"]), seg.get("source"))
    if previous:
        edges.add(previous[0])
    for seg in plan["segments"]:
        if p0.decision_for_segment(seg) == "DELETE":
            edges.update(p0.parse_rational(seg["spec"][k]) for k in ("in_sec", "out_sec"))

    transcript = research.get("transcript") or {}
    words = p0.flatten_words(transcript)
    if source.get("words_path"):
        path = Path(source["words_path"])
        words.extend(p0.flatten_words(_read_json(path if path.is_absolute() else job / path)))
    elif not words and re.fullmatch("[0-9a-f]{64}", str(source.get("sha256", ""))):
        # 使用同一已登记源的校验缓存。program words 有自己的剪辑归属，不能当作完整源词表。
        cache = p0.cache_dir(job, source["sha256"])
        if (cache / "metadata.json").is_file() and (cache / "words.json").is_file():
            digest, _, cached = p0._read_asr_cache(job, Path(source["media_path"]), plan=plan)
            if digest != source["sha256"]:
                raise PlanDraftError("DRAFT_SOURCE_HASH_MISMATCH: 缓存与登记源不一致")
            words = p0.flatten_words([w for w in cached if "segment_id" not in w])

    words = [w for w in words if _is_lexical(w["word"])]
    ranges = [(r["start"], r["end"], "转录句") for r in rows]
    ranges.extend((p0.parse_rational(w["start"]), p0.parse_rational(w["end"]), "词") for w in words)
    frame = _frame_period(source)
    reviews, risks = [], []
    for t in sorted(edges):
        for start, end, kind in ranges:
            if not start < t < end:
                continue
            nearest = min((start, end), key=lambda x: abs(t - x))
            if kind == "转录句" and frame and t % frame == 0 and abs(t - nearest) < frame:
                reviews.append({
                    "cut_sec": str(t), "transcript_edge_sec": str(nearest),
                    "offset_sec": str(t - nearest), "status": "HUMAN_LISTENING_REQUIRED",
                })
                continue
            risks.append(f"{float(t):.6f}s 位于{kind} [{float(start):.6f}, {float(end):.6f}] 内")
    if risks:
        raise PlanDraftError("DRAFT_UNSAFE_SPEECH_CUT: " + "；".join(risks) + "。请按完整转录句和词边界重新选点并复听")
    return {
        "continuous_source_boundaries_sec": continuous,
        "frame_edge_reviews": reviews,
        "checked_source_boundaries_sec": [p0.format_rational(t) for t in sorted(edges)],
        "transcript_rows_checked": len(rows), "timed_words_checked": len(words),
        "word_evidence": "AVAILABLE_INTERVALS_ONLY" if words else "UNKNOWN",
        "human_listening_required": True,
    }


def check_speech_cuts(job: Path, plan: dict[str, Any]) -> dict[str, Any]:
    """用当前源时间轴复核草案或修订版。此接口只读，不执行媒体操作。"""
    job = Path(job).absolute()
    source = _read_json(job / "source_manifest.json")
    research = _read_json(job / "research/run.json")
    rows = _normalize_transcript_rows(research)
    if not rows:
        raise PlanDraftError("DRAFT_MISSING_EVIDENCE: 无带时间轴的转录段")
    return _check_speech_cuts(job, source, research, rows, plan)


def draft_plan(job: Path, brief: dict[str, Any]) -> dict[str, Any]:
    """保留既有单方案；双方案用 brief.structural_options 和可选 selected_option_id。"""
    job = Path(job).absolute()
    if not isinstance(brief, dict):
        raise PlanDraftError("DRAFT_INVALID_BRIEF: brief 必须是 JSON 对象")
    if "structural_options" in brief or brief.get("kind") == "LONG_INTERVIEW_DUAL_STRUCTURAL_OPTIONS":
        return draft_plan_from_structural_options(
            job, brief.get("structural_options", brief),
            selected_option_id=brief.get("selected_option_id"),
            extra_brief={k: v for k, v in brief.items() if k not in {"structural_options", "kind", "options"}},
        )
    return _draft_single_plan(job, brief)


def _draft_single_plan(job: Path, brief: dict[str, Any]) -> dict[str, Any]:

    source_path = job / "source_manifest.json"
    research_path = job / "research/run.json"
    missing = [name for name, p in (("source_manifest.json", source_path), ("research/run.json", research_path)) if not p.is_file()]
    if missing:
        raise PlanDraftError("DRAFT_MISSING_EVIDENCE: 缺少必需依据 " + ", ".join(missing))

    source = _read_json(source_path)
    research = _read_json(research_path)
    media_path = source.get("media_path")
    source_sha = source.get("sha256")
    probe = source.get("probe") or {}
    if not media_path or not source_sha or not probe.get("duration"):
        raise PlanDraftError("DRAFT_MISSING_EVIDENCE: source_manifest.json 缺少 media_path / sha256 / probe.duration")
    source_duration = p0.parse_rational(probe["duration"])

    story = brief.get("story") or {}
    if not isinstance(story, dict) or not str(story.get("one_big_question", "")).strip() or not str(story.get("one_big_answer", "")).strip():
        raise PlanDraftError("DRAFT_MISSING_STORY: story.one_big_question 与 story.one_big_answer 为必填项")

    keeps_in = brief.get("keeps")
    if not isinstance(keeps_in, list) or not keeps_in:
        raise PlanDraftError("DRAFT_MISSING_KEEPS: 至少需要提供 1 个保留段 (keeps)")

    transcript_rows = _normalize_transcript_rows(research)
    if not transcript_rows:
        raise PlanDraftError("DRAFT_MISSING_EVIDENCE: research/run.json 缺少带时间轴的字幕段")

    auto_protect_pivots = brief.get("auto_protect_pivots", True) is not False
    generate_subtitles = brief.get("generate_subtitles", True) is not False
    sub_max_units = float(brief.get("subtitle_max_units_per_line", 18.0))
    sub_max_lines = int(brief.get("subtitle_max_lines", 2))

    segments: list[dict[str, Any]] = []
    entities: list[dict[str, Any]] = []
    dialogue_turns: list[dict[str, Any]] = []
    auto_protected_pivots: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    order = 1

    # 1) 处理 DELETE 删段（严格强制删段理由）
    for idx, drow in enumerate(brief.get("deletes") or [], 1):
        if not isinstance(drow, dict):
            raise PlanDraftError(f"DRAFT_INVALID_DELETE: deletes[{idx}] 必须是对象")
        did = str(drow.get("id") or f"D{idx}")
        if did in seen_ids:
            raise PlanDraftError(f"DRAFT_DUPLICATE_ID: {did}")
        seen_ids.add(did)
        reason = str(drow.get("reason") or drow.get("editorial_reason") or "").strip()
        if not reason:
            raise PlanDraftError(f"DRAFT_MISSING_DELETE_REASON: 删段 {did} 缺少删段理由")
        d_in = p0.parse_rational(drow["in_sec"])
        d_out = p0.parse_rational(drow["out_sec"])
        if d_in < 0 or d_out <= d_in or d_out > source_duration + Fraction(3, 100):
            raise PlanDraftError(f"DRAFT_INVALID_RANGE: 删段 {did} 区间非法 {d_in}..{d_out}")
        segments.append({
            "id": did,
            "decision": "DELETE",
            "order": order,
            "spec": {
                "in_sec": p0.format_rational(d_in, preserve_style_from=drow.get("in_sec")),
                "out_sec": p0.format_rational(d_out, preserve_style_from=drow.get("out_sec")),
            },
            "reason": reason,
        })
        order += 1

    # 2) 处理 KEEP 保留段，自动计算精确节目时间轴、核对原话、自动保护转折/限定语并起草字幕
    cursor = Fraction(0)
    sub_counter = 1
    frame = _frame_period(source)
    run_end = Fraction(0)
    for idx, krow in enumerate(keeps_in, 1):
        if not isinstance(krow, dict):
            raise PlanDraftError(f"DRAFT_INVALID_KEEP: keeps[{idx}] 必须是对象")
        kid = str(krow.get("id") or f"K{idx}")
        if kid in seen_ids:
            raise PlanDraftError(f"DRAFT_DUPLICATE_ID: {kid}")
        seen_ids.add(kid)
        k_in = p0.parse_rational(krow["in_sec"])
        k_out = p0.parse_rational(krow["out_sec"])
        if k_in < 0 or k_out <= k_in or k_out > source_duration + Fraction(3, 100):
            raise PlanDraftError(f"DRAFT_INVALID_RANGE: 保留段 {kid} 区间非法 {k_in}..{k_out}")
        purpose = str(krow.get("purpose", "")).strip()
        semantic_basis = str(krow.get("semantic_basis", "")).strip()
        if not purpose or not semantic_basis:
            raise PlanDraftError(f"DRAFT_MISSING_RATIONALE: 保留段 {kid} 必须提供 purpose 与 semantic_basis")

        # 连续 KEEP 共享一个源区间；向外对齐时不把相邻句的亚帧尾差误作整句。
        if idx == 1 or p0.parse_rational(keeps_in[idx - 2]["out_sec"]) != k_in:
            run_start, run_end = k_in, k_out
            for following in keeps_in[idx:]:
                if not isinstance(following, dict) or p0.parse_rational(following["in_sec"]) != run_end:
                    break
                run_end = p0.parse_rational(following["out_sec"])
        overlapping_rows = [row for row in transcript_rows if row["start"] < k_out and row["end"] > k_in]
        if frame:
            overlapping_rows = [
                row for row in overlapping_rows
                if not (row["start"] < run_start and row["end"] - run_start < frame
                        or row["end"] > run_end and run_end - row["start"] < frame)
            ]
        matched_rows = [row for row in overlapping_rows if row["start"] >= k_in or k_in == run_start]
        before_rows = [row for row in transcript_rows if row["end"] <= k_in + Fraction(1, 100)]
        after_rows = [row for row in transcript_rows if row["start"] >= k_out - Fraction(1, 100)]
        context_before = (
            {"start": float(before_rows[-1]["start"]), "end": float(before_rows[-1]["end"]), "text": before_rows[-1]["text"]}
            if before_rows else None
        )
        context_after = (
            {"start": float(after_rows[0]["start"]), "end": float(after_rows[0]["end"]), "text": after_rows[0]["text"]}
            if after_rows else None
        )
        evidence_corpus = " ".join(row["text"] for row in matched_rows or overlapping_rows)
        explicit_quote = str(krow.get("original_quote", "")).strip()
        if explicit_quote:
            if " ".join(explicit_quote.split()) not in " ".join(evidence_corpus.split()):
                raise PlanDraftError(f"DRAFT_QUOTE_UNSUPPORTED: {kid} 的 original_quote 不在研究字幕区间内")
            original_quote = explicit_quote
        else:
            if not evidence_corpus.strip():
                raise PlanDraftError(f"DRAFT_MISSING_QUOTE: {kid} 区间 [{k_in}..{k_out}] 内无可用原话依据")
            original_quote = evidence_corpus.strip()

        # 合并手工保护区与自动识别的转折/限定语保护区
        prot_intervals: list[tuple[Fraction, Fraction]] = []
        for pair in krow.get("protect") or []:
            ps, pe = p0.parse_rational(pair[0]), p0.parse_rational(pair[1])
            if ps < k_in or pe > k_out or pe <= ps:
                raise PlanDraftError(f"DRAFT_INVALID_PROTECT: {kid} 保护区 {pair} 越界")
            prot_intervals.append((ps, pe))
        if auto_protect_pivots:
            for row in overlapping_rows:
                m = PIVOT_REGEX.search(row["text"])
                if m:
                    p_start = max(k_in, row["start"])
                    p_end = min(k_out, row["end"])
                    if p_end > p_start:
                        prot_intervals.append((p_start, p_end))
                        auto_protected_pivots.append({
                            "segment_id": kid,
                            "matched_marker": m.group(0),
                            "source_range": [float(p_start), float(p_end)],
                            "quote": row["text"],
                        })
        merged_prot = [
            [p0.format_rational(s), p0.format_rational(e)]
            for s, e in _merge_intervals(prot_intervals)
        ]

        seg_dur = k_out - k_in
        seg_row: dict[str, Any] = {
            "id": kid,
            "decision": "KEEP",
            "order": order,
            "layer": "primary",
            "source": "edit",
            "program_in_sec": p0.format_rational(cursor),
            "target_sec": p0.format_rational(seg_dur),
            "spec": {
                "in_sec": p0.format_rational(k_in, preserve_style_from=krow.get("in_sec")),
                "out_sec": p0.format_rational(k_out, preserve_style_from=krow.get("out_sec")),
            },
            "protect": merged_prot,
            "purpose": purpose,
            "semantic_basis": semantic_basis,
            "original_quote": original_quote,
            "context_before": context_before,
            "context_after": context_after,
            "audio_source": {
                "media_path": str(media_path),
                "source_in": p0.format_rational(k_in, preserve_style_from=krow.get("in_sec")),
                "source_out": p0.format_rational(k_out, preserve_style_from=krow.get("out_sec")),
                "original_dialogue_preserved": True,
            },
        }
        for opt_key in ("attribution", "speaker_id", "speaker_verified", "cut_why", "structural_option_id"):
            if krow.get(opt_key) is not None:
                seg_row[opt_key] = copy.deepcopy(krow[opt_key])
        segments.append(seg_row)
        order += 1

        # 每句仅由起点所在 KEEP 投影一次。下方拒绝跨越跳剪的句子，连续片段不截短。
        for row in matched_rows:
            p_start = cursor + (max(run_start, row["start"]) - k_in)
            p_end = cursor + (min(run_end, row["end"]) - k_in)
            raw = row["raw"]
            turn = {
                "id": f"{kid}_T{row['index'] + 1}",
                "start": p0.format_rational(p_start), "end": p0.format_rational(p_end),
                "text": row["text"],
                "speaker": raw.get("speaker") or raw.get("speaker_id") or "UNKNOWN_SPEAKER",
                "speaker_verified": raw.get("speaker_verified") is True,
            }
            for key in ("asr_confidence", "dialect_or_homophone_flag", "manual_correction", "mode"):
                if key in raw:
                    turn[key] = copy.deepcopy(raw[key])
            dialogue_turns.append(turn)
            if generate_subtitles:
                reflowed = subtitle_guard.reflow_subtitle_text(
                    row["text"], max_units_per_line=sub_max_units, max_lines=sub_max_lines
                )
                entities.append({
                    "id": f"SUB{sub_counter}",
                    "type": "SUBTITLE",
                    "start": p0.format_rational(p_start),
                    "end": p0.format_rational(p_end),
                    "text": reflowed["text"],
                })
                sub_counter += 1

        cursor += seg_dur

    # 3) 可选补充画面 B-roll（可解释、可追溯）
    for idx, brow in enumerate(brief.get("brolls") or [], 1):
        bid = str(brow.get("id") or f"BR{idx}")
        if bid in seen_ids:
            raise PlanDraftError(f"DRAFT_DUPLICATE_ID: {bid}")
        seen_ids.add(bid)
        if not str(brow.get("source", "")).strip():
            raise PlanDraftError(f"DRAFT_INVALID_BROLL: {bid} 缺少 source")
        b_start = p0.parse_rational(brow["start"])
        b_end = p0.parse_rational(brow["end"])
        if b_start < 0 or b_end <= b_start or b_end > cursor + Fraction(1, 1000):
            raise PlanDraftError(f"DRAFT_INVALID_BROLL: {bid} 区间越界 {b_start}..{b_end}")
        has_sem = bool(str(brow.get("reason", "")).strip()) and bool(str(brow.get("semantic_relation", "")).strip())
        entity: dict[str, Any] = {
            "id": bid,
            "type": "BROLL",
            "source": str(brow["source"]),
            "start": p0.format_rational(b_start, preserve_style_from=brow.get("start")),
            "end": p0.format_rational(b_end, preserve_style_from=brow.get("end")),
            "semantic_review_status": "EXPLAINED_PENDING_VISUAL_QA" if has_sem else "PENDING_SEMANTIC_REVIEW",
        }
        for key in ("reason", "semantic_relation", "source_basis", "timing_basis", "effect", "prepared_sampling"):
            if key in brow and brow[key] is not None:
                entity[key] = copy.deepcopy(brow[key])
        entities.append(entity)

    # 3.5) 可选中文旁白（仅用于介绍/解释/衔接，严禁未授权覆盖受保护的原声转折段）
    for idx, nrow in enumerate(brief.get("narrations") or [], 1):
        if not isinstance(nrow, dict):
            raise PlanDraftError(f"DRAFT_INVALID_NARRATION: narrations[{idx}] 必须是对象")
        nid = str(nrow.get("id") or f"NAR{idx}")
        if nid in seen_ids:
            raise PlanDraftError(f"DRAFT_DUPLICATE_ID: {nid}")
        seen_ids.add(nid)
        n_start = p0.parse_rational(nrow["start"])
        n_end = p0.parse_rational(nrow["end"])
        if n_start < 0 or n_end <= n_start or n_end > cursor + Fraction(1, 1000):
            raise PlanDraftError(f"DRAFT_INVALID_NARRATION: {nid} 区间越界 {n_start}..{n_end}")
        allow_ov = bool(nrow.get("allow_dialogue_overlap") or nrow.get("mix_mode") == "ducking_approved")
        if not allow_ov:
            for seg in segments:
                if seg.get("decision") != "KEEP":
                    continue
                seg_p_in = p0.parse_rational(seg["program_in_sec"])
                seg_s_in = p0.parse_rational(seg["spec"]["in_sec"])
                for pair in seg.get("protect") or []:
                    pr_p_in = seg_p_in + (p0.parse_rational(pair[0]) - seg_s_in)
                    pr_p_out = seg_p_in + (p0.parse_rational(pair[1]) - seg_s_in)
                    if n_start < pr_p_out and n_end > pr_p_in:
                        raise PlanDraftError(
                            f"DRAFT_NARRATION_PROTECT_CONFLICT: 旁白 {nid} [{float(n_start):.3f}..{float(n_end):.3f}s] "
                            f"与 {seg['id']} 受保护原声转折区重叠"
                        )
        nar_ent: dict[str, Any] = {
            "id": nid,
            "type": "NARRATION",
            "start": p0.format_rational(n_start, preserve_style_from=nrow.get("start")),
            "end": p0.format_rational(n_end, preserve_style_from=nrow.get("end")),
            "role": str(nrow.get("role") or "transition"),
            "text": str(nrow.get("text") or "").strip(),
            "allow_dialogue_overlap": allow_ov,
        }
        if nrow.get("produced_path"):
            nar_ent["produced_path"] = str(nrow["produced_path"])
        entities.append(nar_ent)

    plan: dict[str, Any] = {
        "schema_version": 1,
        "source": str(media_path),
        "source_hash": str(source_sha),
        "research_hash": p0.sha256_file(research_path),
        "story": {
            "one_big_question": str(story["one_big_question"]).strip(),
            "one_big_answer": str(story["one_big_answer"]).strip(),
            "full_source_understood": True,
        },
        "workflow": {
            "content_profile": brief.get("content_profile", "dialogue"),
            "plan_is_source_of_truth": True,
        },
        "draft_provenance": {
            "transcript_only": True,
            "audio_heard": False,
            "human_review_required": True,
            "auto_protected_pivots": auto_protected_pivots,
        },
        "total_target_sec": p0.format_rational(cursor),
        "segments": segments,
        "entities": entities,
        "dialogue_turns": dialogue_turns,
        "tracks": copy.deepcopy(brief.get("tracks") or {}),
        "patch_revision": 0,
    }
    if brief.get("chunk_cache"):
        plan["chunk_cache"] = copy.deepcopy(brief["chunk_cache"])
    if "audio_mix" in brief:
        plan["audio_mix"] = copy.deepcopy(brief["audio_mix"])
    plan["draft_provenance"]["speech_cut_check"] = _check_speech_cuts(
        job, source, research, transcript_rows, plan
    )

    errors = p0.validate_plan(plan)
    if errors:
        raise PlanDraftError("DRAFT_PLAN_INVALID: " + "; ".join(errors))
    sub_audit = subtitle_guard.audit_subtitles(job, plan, max_lines=sub_max_lines, max_units_per_line=sub_max_units)
    if sub_audit["error_count"] > 0:
        raise PlanDraftError("DRAFT_SUBTITLE_ERRORS: " + json.dumps(sub_audit["errors"], ensure_ascii=False))
    plan["draft_provenance"]["subtitle_audit_summary"] = {
        "error_count": sub_audit["error_count"],
        "warning_count": sub_audit["warning_count"],
        "scope": sub_audit["scope"],
    }
    plan["draft_provenance"]["dialogue_audit"] = sub_audit["dialogue_audit"]
    return plan


def trace_program_cuts(job: Path, plan: dict[str, Any] | None = None, *, fps: int | Fraction = 24) -> dict[str, Any]:
    """从候选计划反查每一个剪口：原句、上下句、被省略原段、保护转折、字幕、原声与语义绑定 B-roll（N90）。"""
    job = Path(job).absolute()
    if plan is None:
        plan = _read_json(job / p0.PLAN_NAME)
    research_path = job / "research/run.json"
    transcript_rows = _normalize_transcript_rows(_read_json(research_path)) if research_path.is_file() else []
    fps_rat = p0.parse_rational(fps)

    keeps = [s for s in plan.get("segments", []) if p0.decision_for_segment(s) == "KEEP"]
    keeps.sort(key=lambda s: (p0.parse_rational(s.get("program_in_sec", 0)), int(s.get("order", 0))))
    deletes = [s for s in plan.get("segments", []) if p0.decision_for_segment(s) == "DELETE"]
    entities = [e for e in plan.get("entities", []) if isinstance(e, dict)]
    subtitles = [e for e in entities if e.get("type") == "SUBTITLE"]
    brolls = [e for e in entities if e.get("type") == "BROLL"]
    narrations = [e for e in entities if e.get("type") == "NARRATION"]

    cuts: list[dict[str, Any]] = []
    for idx in range(len(keeps) - 1):
        left = keeps[idx]
        right = keeps[idx + 1]
        l_in = p0.parse_rational(left["spec"]["in_sec"])
        l_out = p0.parse_rational(left["spec"]["out_sec"])
        r_in = p0.parse_rational(right["spec"]["in_sec"])
        r_out = p0.parse_rational(right["spec"]["out_sec"])
        cut_sec = p0.parse_rational(right["program_in_sec"])
        cut_frame = int((cut_sec * fps_rat) + Fraction(1, 2))

        # 查出两段之间源素材里被跳过的原话与对应 DELETE 理由
        omitted_rows = [row for row in transcript_rows if l_out <= row["start"] < r_in] if r_in > l_out else []
        matched_deletes = [
            {
                "id": d.get("id"),
                "range": [float(p0.parse_rational(d["spec"]["in_sec"])), float(p0.parse_rational(d["spec"]["out_sec"]))],
                "reason": d.get("reason") or d.get("editorial_reason") or "",
            }
            for d in deletes
            if r_in > l_out
            and p0.parse_rational(d["spec"]["in_sec"]) < r_in
            and p0.parse_rational(d["spec"]["out_sec"]) > l_out
        ]
        # 附近覆盖的字幕、语义 B-roll 与衔接旁白
        near_subs = [
            {"id": s.get("id"), "start": s.get("start"), "end": s.get("end"), "text": s.get("text")}
            for s in subtitles
            if p0.parse_rational(s["start"]) <= cut_sec + Fraction(1) and p0.parse_rational(s["end"]) >= cut_sec - Fraction(1)
        ]
        near_brolls = [
            {
                "id": b.get("id"),
                "source": b.get("source"),
                "start": b.get("start"),
                "end": b.get("end"),
                "reason": b.get("reason"),
                "semantic_relation": b.get("semantic_relation"),
            }
            for b in brolls
            if p0.parse_rational(b["start"]) <= cut_sec + Fraction(1) and p0.parse_rational(b["end"]) >= cut_sec - Fraction(1)
        ]
        near_narrations = [
            {"id": n.get("id"), "role": n.get("role"), "start": n.get("start"), "end": n.get("end"), "text": n.get("text")}
            for n in narrations
            if p0.parse_rational(n["start"]) <= cut_sec + Fraction(1) and p0.parse_rational(n["end"]) >= cut_sec - Fraction(1)
        ]
        cuts.append({
            "cut_index": idx + 1,
            "program_sec": round(float(cut_sec), 6),
            "program_frame": cut_frame,
            "from_segment": {
                "id": left.get("id"),
                "source_range": [float(l_in), float(l_out)],
                "original_quote": left.get("original_quote") or "",
                "protect": left.get("protect") or [],
                "context_before": left.get("context_before"),
                "attribution": left.get("attribution"),
                "cut_why": left.get("cut_why"),
            },
            "to_segment": {
                "id": right.get("id"),
                "source_range": [float(r_in), float(r_out)],
                "original_quote": right.get("original_quote") or "",
                "protect": right.get("protect") or [],
                "context_after": right.get("context_after"),
                "attribution": right.get("attribution"),
                "cut_why": right.get("cut_why"),
            },
            "omitted_source_range": [float(l_out), float(r_in)] if r_in > l_out else None,
            "omitted_quotes": [row["text"] for row in omitted_rows],
            "delete_records": matched_deletes,
            "nearby_subtitles": near_subs,
            "nearby_brolls": near_brolls,
            "nearby_narrations": near_narrations,
        })

    prov = plan.get("draft_provenance") if isinstance(plan.get("draft_provenance"), dict) else {}
    return {
        "schema_version": 1,
        "source": plan.get("source"),
        "source_hash": plan.get("source_hash"),
        "audio_heard": bool(prov.get("audio_heard", False)),
        "human_review_required": True,
        "keep_count": len(keeps),
        "cut_count": len(cuts),
        "auto_protected_pivots": list(prov.get("auto_protected_pivots") or []),
        "cuts": cuts,
    }


VALID_ATTRIBUTIONS = {
    "interviewee_quote",
    "interviewer_question",
    "interviewer_commentary",
    "editorial_inference",
}


def analyze_interview_narrative(research: dict[str, Any]) -> dict[str, Any]:
    """只读分析完整访谈转录：话轮、长回答、提问/反问、核心转折、长停顿与未确定事实边界（R14）。"""
    if not isinstance(research, dict):
        raise PlanDraftError("NARRATIVE_INVALID_RESEARCH: research 必须是 JSON 对象")
    rows = _normalize_transcript_rows(research)
    if not rows:
        raise PlanDraftError("NARRATIVE_EMPTY_TRANSCRIPT: 缺少带时间轴的转录段落")

    turns: list[dict[str, Any]] = []
    questions: list[dict[str, Any]] = []
    pivots: list[dict[str, Any]] = []
    long_pauses: list[dict[str, Any]] = []
    unknown_speaker_count = 0

    prev_end: Fraction | None = None
    cur_turn: dict[str, Any] | None = None
    for row in rows:
        raw = row["raw"]
        speaker = str(raw.get("speaker") or raw.get("speaker_id") or "").strip()
        is_turn_marker = row["text"].startswith(">>")
        if not speaker:
            speaker = "UNKNOWN_SPEAKER"
            unknown_speaker_count += 1
        has_question = ("?" in row["text"]) or ("？" in row["text"])
        if prev_end is not None and row["start"] - prev_end >= Fraction(3, 2):
            long_pauses.append({
                "start": float(prev_end),
                "end": float(row["start"]),
                "duration_sec": round(float(row["start"] - prev_end), 3),
            })
        if has_question:
            questions.append({
                "start": float(row["start"]),
                "end": float(row["end"]),
                "speaker": speaker,
                "text": row["text"],
            })
        m = PIVOT_REGEX.search(row["text"])
        if m:
            pivots.append({
                "start": float(row["start"]),
                "end": float(row["end"]),
                "speaker": speaker,
                "marker": m.group(0),
                "text": row["text"],
            })

        start_new_turn = (
            cur_turn is None
            or is_turn_marker
            or cur_turn["speaker"] != speaker
            or (prev_end is not None and row["start"] - prev_end >= Fraction(2))
        )
        if start_new_turn:
            if cur_turn is not None:
                turns.append(cur_turn)
            cur_turn = {
                "turn_index": len(turns) + 1,
                "speaker": speaker,
                "start": float(row["start"]),
                "end": float(row["end"]),
                "duration_sec": round(float(row["end"] - row["start"]), 3),
                "line_count": 1,
                "has_question": has_question,
                "texts": [row["text"]],
            }
        else:
            cur_turn["end"] = float(row["end"])
            cur_turn["duration_sec"] = round(cur_turn["end"] - cur_turn["start"], 3)
            cur_turn["line_count"] += 1
            cur_turn["has_question"] = cur_turn["has_question"] or has_question
            cur_turn["texts"].append(row["text"])
        prev_end = row["end"]
    if cur_turn is not None:
        turns.append(cur_turn)

    long_answers = [
        {
            "turn_index": t["turn_index"],
            "speaker": t["speaker"],
            "start": t["start"],
            "end": t["end"],
            "duration_sec": t["duration_sec"],
            "excerpt": " ".join(t["texts"])[:240],
        }
        for t in turns
        if t["duration_sec"] >= 12.0 and not (t["line_count"] == 1 and t["has_question"])
    ]
    chapters = list((research.get("meta") or {}).get("chapters") or [])
    uncertain_facts = [
        "仅基于文字转录分析，尚未经过真实听音与口型/表情视觉核验（audio_heard=false）。",
    ]
    if unknown_speaker_count > 0:
        uncertain_facts.append(
            f"共有 {unknown_speaker_count}/{len(rows)} 条转录未标注显式 speaker_id，系统保留 UNKNOWN_SPEAKER，绝不擅自猜测人名。"
        )

    return {
        "schema_version": 1,
        "transcript_only": True,
        "audio_heard": False,
        "source_url": (research.get("meta") or {}).get("source_url"),
        "source_duration_sec": round(float((research.get("meta") or {}).get("duration_seconds") or rows[-1]["end"]), 3),
        "segment_count": len(rows),
        "turn_count": len(turns),
        "chapter_count": len(chapters),
        "chapters": chapters,
        "long_answers": long_answers,
        "questions": questions,
        "pivots": pivots,
        "long_pauses": long_pauses,
        "uncertain_facts": uncertain_facts,
    }


def _interval_overlap_sec(a: list[tuple[Fraction, Fraction]], b: list[tuple[Fraction, Fraction]]) -> Fraction:
    total = Fraction(0)
    for s1, e1 in a:
        for s2, e2 in b:
            lo = max(s1, s2)
            hi = min(e1, e2)
            if hi > lo:
                total += hi - lo
    return total


def build_dual_structural_options(
    research: dict[str, Any],
    option_a: dict[str, Any],
    option_b: dict[str, Any],
    *,
    recommended_option_id: str,
    recommendation_reason: str,
    max_narration_ratio: float = 0.35,
) -> dict[str, Any]:
    """构建并强校验两种有实质差异的长访谈结构方案，防止拼盘或伪双方案（R14）。"""
    if not str(recommendation_reason or "").strip():
        raise PlanDraftError("STRUCTURAL_MISSING_RECOMMENDATION_REASON: 必须提供推荐理由")
    narrative = analyze_interview_narrative(research)
    options_in = [option_a, option_b]
    parsed_options: list[dict[str, Any]] = []
    intervals_by_opt: list[list[tuple[Fraction, Fraction]]] = []
    ids_seen: set[str] = set()

    for idx, opt in enumerate(options_in, 1):
        if not isinstance(opt, dict):
            raise PlanDraftError(f"STRUCTURAL_INVALID_OPTION: option[{idx}] 必须是对象")
        oid = str(opt.get("option_id") or "").strip()
        title = str(opt.get("title") or "").strip()
        thesis = str(opt.get("narrative_thesis") or "").strip()
        story = opt.get("story") or {}
        if not oid or oid in ids_seen or not title or not thesis:
            raise PlanDraftError(f"STRUCTURAL_INVALID_OPTION: option[{idx}] 缺少唯一 option_id / title / narrative_thesis")
        ids_seen.add(oid)
        if not str(story.get("one_big_question", "")).strip() or not str(story.get("one_big_answer", "")).strip():
            raise PlanDraftError(f"STRUCTURAL_MISSING_STORY: 方案 {oid} 缺少 story.one_big_question / one_big_answer")
        keeps = opt.get("keeps")
        if not isinstance(keeps, list) or len(keeps) < 2:
            raise PlanDraftError(f"STRUCTURAL_TOO_FEW_KEEPS: 方案 {oid} 至少需要 2 个逻辑衔接的保留段以构成完整叙事弧线")
        opt_intervals: list[tuple[Fraction, Fraction]] = []
        total_keep = Fraction(0)
        attributions: dict[str, int] = {}
        for k_idx, k in enumerate(keeps, 1):
            if not isinstance(k, dict):
                raise PlanDraftError(f"STRUCTURAL_INVALID_KEEP: {oid}.keeps[{k_idx}] 必须是对象")
            k_in = p0.parse_rational(k["in_sec"])
            k_out = p0.parse_rational(k["out_sec"])
            if k_out <= k_in or k_in < 0:
                raise PlanDraftError(f"STRUCTURAL_INVALID_RANGE: {oid}.keeps[{k_idx}] 区间非法")
            attr = str(k.get("attribution") or "").strip()
            if attr not in VALID_ATTRIBUTIONS:
                raise PlanDraftError(
                    f"STRUCTURAL_MISSING_ATTRIBUTION: {oid}.keeps[{k_idx}] 必须显式标明 attribution "
                    f"({sorted(VALID_ATTRIBUTIONS)})，区分原话/记者解读/编辑推断"
                )
            if not str(k.get("purpose") or "").strip() or not str(k.get("semantic_basis") or "").strip():
                raise PlanDraftError(f"STRUCTURAL_MISSING_RATIONALE: {oid}.keeps[{k_idx}] 缺少 purpose / semantic_basis")
            if k_idx > 1 and not str(k.get("cut_why") or "").strip():
                raise PlanDraftError(f"STRUCTURAL_MISSING_CUT_WHY: {oid}.keeps[{k_idx}] 缺少剪口原因 cut_why（这一刻为什么换画面）")
            opt_intervals.append((k_in, k_out))
            total_keep += k_out - k_in
            attributions[attr] = attributions.get(attr, 0) + 1

        nar_dur = Fraction(0)
        for n in opt.get("narrations") or []:
            if isinstance(n, dict) and "start" in n and "end" in n:
                nar_dur += max(Fraction(0), p0.parse_rational(n["end"]) - p0.parse_rational(n["start"]))
        nar_ratio = float(nar_dur / total_keep) if total_keep > 0 else 0.0
        if nar_ratio > max_narration_ratio:
            raise PlanDraftError(
                f"STRUCTURAL_NARRATION_DOMINATES: 方案 {oid} 旁白占比 {nar_ratio:.2%} 超过上限 {max_narration_ratio:.0%}，应以人物原声为主体"
            )
        omitted = opt.get("omitted_sections")
        if not isinstance(omitted, list) or not omitted:
            raise PlanDraftError(f"STRUCTURAL_MISSING_OMISSIONS: 方案 {oid} 必须写明取舍与省略区间 omitted_sections")

        intervals_by_opt.append(opt_intervals)
        parsed_options.append({
            **copy.deepcopy(opt),
            "estimated_duration_sec": round(float(total_keep), 3),
            "narration_duration_sec": round(float(nar_dur), 3),
            "narration_ratio": round(nar_ratio, 4),
            "attribution_counts": attributions,
            "keep_count": len(keeps),
        })

    if recommended_option_id not in ids_seen:
        raise PlanDraftError(f"STRUCTURAL_UNKNOWN_RECOMMENDED: {recommended_option_id} 不在方案列表 {sorted(ids_seen)} 中")

    dur_a = sum((e - s for s, e in intervals_by_opt[0]), Fraction(0))
    dur_b = sum((e - s for s, e in intervals_by_opt[1]), Fraction(0))
    ov = _interval_overlap_sec(intervals_by_opt[0], intervals_by_opt[1])
    union = dur_a + dur_b - ov
    jaccard = float(ov / union) if union > 0 else 1.0
    # 平移几帧或把同一段拆成两个 KEEP 并未重排。比较两版共同保留的内容顺序。
    common_order = [
        j for left, right in intervals_by_opt[0]
        for j, (start, end) in enumerate(intervals_by_opt[1])
        if left < end and right > start
    ]
    order_differs = common_order != sorted(common_order)
    if jaccard >= 0.85 and not order_differs:
        raise PlanDraftError(
            f"STRUCTURAL_OPTIONS_NOT_DISTINCT: 两方案源区间重合度 {jaccard:.2%} 过高且顺序相同，未形成有实质差异的两种结构选择"
        )

    return {
        "schema_version": 1,
        "kind": "LONG_INTERVIEW_DUAL_STRUCTURAL_OPTIONS",
        "transcript_only": True,
        "audio_heard": False,
        "human_review_required": True,
        "narrative_analysis": narrative,
        "recommended_option_id": recommended_option_id,
        "recommendation_reason": str(recommendation_reason).strip(),
        "structural_difference": {
            "source_overlap_jaccard": round(jaccard, 4),
            "order_differs": order_differs,
            "duration_diff_sec": round(abs(float(dur_a - dur_b)), 3),
        },
        "options": parsed_options,
    }


def draft_plan_from_structural_options(
    job: Path,
    options_doc: dict[str, Any],
    *,
    selected_option_id: str | None = None,
    extra_brief: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """只把双结构方案中选定的一种方案物化为可编辑 MASTER_EDIT_PLAN.json，未选方案仅留档不渲染（R14）。"""
    job = Path(job).absolute()
    if not isinstance(options_doc, dict) or options_doc.get("kind", "LONG_INTERVIEW_DUAL_STRUCTURAL_OPTIONS") != "LONG_INTERVIEW_DUAL_STRUCTURAL_OPTIONS":
        raise PlanDraftError("STRUCTURAL_INVALID_DOC: 需要由 build_dual_structural_options 生成的合规双方案文档")
    opts = options_doc.get("options") or []
    if not isinstance(opts, list) or len(opts) != 2:
        raise PlanDraftError("STRUCTURAL_INVALID_DOC: 必须提供且仅提供两个方案")
    options_doc = build_dual_structural_options(
        _read_json(job / "research/run.json"), opts[0], opts[1],
        recommended_option_id=options_doc.get("recommended_option_id"),
        recommendation_reason=options_doc.get("recommendation_reason"),
    )
    opts = options_doc["options"]
    chosen_id = selected_option_id or options_doc.get("recommended_option_id")
    selected = next((o for o in opts if o.get("option_id") == chosen_id), None)
    if selected is None:
        raise PlanDraftError(f"STRUCTURAL_OPTION_NOT_FOUND: 未找到选定方案 {chosen_id!r}")

    brief = copy.deepcopy(extra_brief) if isinstance(extra_brief, dict) else {}
    brief["content_profile"] = "interview"
    brief["story"] = copy.deepcopy(selected["story"])
    brief["keeps"] = [
        {**copy.deepcopy(k), "structural_option_id": chosen_id}
        for k in selected["keeps"]
    ]
    for key in ("deletes", "brolls", "narrations"):
        brief[key] = copy.deepcopy(selected.get(key) or [])

    plan = _draft_single_plan(job, brief)
    plan["story"]["selected_option_id"] = chosen_id
    plan["story"]["recommendation_reason"] = options_doc.get("recommendation_reason")
    plan["structural_options"] = {
        "selected_option_id": chosen_id,
        "recommended_option_id": options_doc.get("recommended_option_id"),
        "recommendation_reason": options_doc.get("recommendation_reason"),
        "rendered_options": [chosen_id],
        "unrendered_alternatives": [o["option_id"] for o in opts if o["option_id"] != chosen_id],
        "structural_difference": copy.deepcopy(options_doc.get("structural_difference")),
        "narrative_analysis": options_doc["narrative_analysis"],
        "options_summary": [
            {
                "option_id": o["option_id"],
                "title": o["title"],
                "narrative_thesis": o["narrative_thesis"],
                "estimated_duration_sec": o["estimated_duration_sec"],
                "narration_ratio": o["narration_ratio"],
                "keep_count": o["keep_count"],
                "attribution_counts": o["attribution_counts"],
                "selected": o["option_id"] == chosen_id,
                "omitted_sections": o.get("omitted_sections") or [],
            }
            for o in opts
        ],
    }
    return plan
