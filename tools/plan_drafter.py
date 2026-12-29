"""从带时间轴访谈研究稿与简洁制作需求起草可校验 MASTER_EDIT_PLAN.json（N68）。

纯确定性、离线工具：
- 严格校验必需依据（source_manifest.json、research/run.json、故事主轴、删段理由、真实原话出处）；
- 自动计算精确有理数 program_in_sec / target_sec；
- 自动识别中英文转折与限定语并生成 protect 保护区，防止核心语义被剪口切丢；
- 自动生成经智能断行和可读性审计的字幕草案，并诚实标明 transcript-only（未听音）。
"""
from __future__ import annotations

import story_focus

import copy
from collections import Counter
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
        if not isinstance(row, dict) or ("start" not in row and "seconds" not in row):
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
    rows.sort(key=lambda r: r["start"])
    _note_repeated_names(rows)
    return rows


def outward_frame_range(start: Any, end: Any, fps: Any = "30000/1001") -> list[str]:
    """把保留区间向外扩至最近整帧。返回精确有理数秒，仍需核查相邻词与剪口。"""
    left, right, rate = map(p0.parse_rational, (start, end, fps))
    if rate <= 0 or not 0 <= left < right:
        raise PlanDraftError("DRAFT_INVALID_RANGE: 帧率或区间无效")
    return [str(math.floor(left * rate) / rate), str(math.ceil(right * rate) / rate)]


def _frame_period(source: dict[str, Any]) -> Fraction:
    probe = source.get("probe") or {}
    # 优先采用原片的精确时间基。只有标明整数帧率时才可由普通 fps 补足。
    raw = probe.get("fps_rational") or (source.get("timebase") or {}).get("fps_rational")
    if not raw and probe.get("fps"):
        estimate = p0.parse_rational(probe["fps"])
        if estimate.denominator == 1:
            raw = estimate
    fps = p0.parse_rational(raw or 0)
    return 1 / fps if fps > 0 else Fraction(0)


def _is_lexical(word: str) -> bool:
    # Only standalone stage directions. Keep speech next to a tag and
    # parenthesized dialogue whose text is not a known non-speech marker.
    clean = word.lstrip("> \t")
    clean = re.sub(r"\[[^\]\r\n]*\]|【[^】\r\n]*】", "", clean).strip()
    marker = (r"(?:blank[_ ]audio|no[_ ]audio|silence|music|applause|laughter|noise|crosstalk|"
              r"inaudible|unintelligible|无声|静音|空白音频|背景音乐|音乐|掌声|笑声|鼓掌|听不清)")
    if re.fullmatch(marker, clean, flags=re.I):
        return False
    clean = re.sub(r"[（(<]\s*" + marker + r"(?:\s+[^）)>]*)?\s*[）)>]", "", clean, flags=re.I)
    return bool(p0._spoken_text(clean))


def _word_rows(payload: Any) -> list[dict[str, Any]]:
    # 有的导入同时带顶层词表和分句词表，不能让空的顶层 words 掩盖分句证据。
    entries = p0.flatten_words(payload)
    if isinstance(payload, dict) and isinstance(payload.get("words"), list) and payload.get("segments"):
        entries.extend(p0.flatten_words({"segments": payload["segments"]}))
    return entries


def _registered_words(job: Path, source: dict[str, Any]) -> list[dict[str, Any]]:
    return _word_rows(_read_json(job / source["words_path"])) if source.get("words_path") else []


def _lexical_words(research: dict[str, Any], extra=None) -> list[dict[str, Any]]:
    entries = _word_rows(research.get("transcript") or {}) + (extra or [])
    # 词表中的单个 Music 可能是作品名称的一部分。只有明确的舞台标记才排除。
    unique = {}
    for w in entries:
        if _is_lexical(w["word"]) or re.fullmatch(
                r"(?:music|silence|noise|applause|laughter|音乐|掌声|笑声)", w["word"].strip(), re.I):
            key = (p0.parse_rational(w["start"]), p0.parse_rational(w["end"]), w["word"])
            unique.setdefault(key, w)
    return list(unique.values())


def _whole_row_words(row, start, end, words):
    """只用计时和逐词正文均完整的行证明被移动的亚帧里没有割掉讲话。"""
    left, right = max(start, row["start"]), min(end, row["end"])
    matched = []
    for w in words:
        a, b = p0.parse_rational(w["start"]), p0.parse_rational(w["end"])
        if a >= row["end"] or b <= row["start"]:
            continue
        if not left <= a < b <= right:
            return False
        matched.append((a, b, p0._spoken_text(w["word"])))
    expected = p0._spoken_text(row["text"])
    return bool(expected and expected == "".join(text for _, _, text in sorted(matched)))


def _project_rows(rows, start, end, run_start, run_end, frame):
    overlapping = [r for r in rows if r["start"] < end and r["end"] > start]
    if frame:
        overlapping = [r for r in overlapping
                       if not (r["start"] < run_start and r["end"] - run_start < frame
                               or r["end"] > run_end and run_end - r["start"] < frame)]
    owned = [r for r in overlapping if r["start"] >= start or start == run_start]
    return owned, overlapping


def _quote_rows(matched, overlapping, start, end, frame, *, shared_in, shared_out):
    """只纠正连续 KEEP 内的整帧共边与毫秒时间码尾差，保留原话轮及字幕投影。"""
    if not frame or not (shared_in or shared_out):
        return matched or overlapping

    def rounded_to_ms(stamp, cut):
        return (cut % frame == 0 and (stamp * 1000).denominator == 1
                and abs(stamp - cut) <= Fraction(1, 2000))

    original = {row["index"] for row in matched}
    owned, fallback = [], []
    for row in overlapping:
        a, b = row["start"], row["end"]
        # 仅排除较短的一侧。极短回应也须保留，真正跨段的行仍沿用起点与回退规则。
        if shared_out and end - a < b - end and rounded_to_ms(a, end):
            continue
        if shared_in and b - start < start - a and rounded_to_ms(b, start):
            continue
        fallback.append(row)
        if row["index"] in original or (shared_in and start - a < b - start and rounded_to_ms(a, start)):
            owned.append(row)
    return owned or fallback


def quote_evidence(job, source, research, plan):
    """Use the draft's row ownership at reordered cuts without extending a quote on faith."""
    rows = _normalize_transcript_rows(research)
    frame = _frame_period(source)
    keeps = p0.active_keep_segments(plan)
    spans = [_span(seg["spec"]) for seg in keeps]
    words = _lexical_words(research, _registered_words(job, source))
    # 源时间共边还须对应同一来源且节目相接。仅限制引文纠偏，不改变原剪口检查。
    def joined(i):
        left, right = keeps[i - 1], keeps[i]
        return (left.get("source") == right.get("source")
                and "program_in_sec" in left and "program_in_sec" in right and "target_sec" in left
                and p0.parse_rational(left["program_in_sec"]) + p0.parse_rational(left["target_sec"])
                == p0.parse_rational(right["program_in_sec"]))

    result = {}
    for i, (start, end) in enumerate(spans):
        if not i or spans[i-1][1] != start:
            run_start, run_end = start, end
            for a, b in spans[i+1:]:
                if a != run_end:
                    break
                run_end = b
        matched, overlapping = _project_rows(rows, start, end, run_start, run_end, frame)
        quoted = _quote_rows(matched, overlapping, start, end, frame,
                             shared_in=start > run_start and joined(i),
                             shared_out=end < run_end and joined(i + 1))
        # 原先要求的外侧逐词证据仍须核对，新增的引用也必须经过同一检查。
        checked = {row["index"]: row for row in (matched or overlapping) + quoted}
        for row in checked.values():
            if row["start"] < run_start or row["end"] > run_end:
                # A sub-frame timestamp mismatch does not prove that the speech survived it.
                if (not frame or run_start - row["start"] >= frame or row["end"] - run_end >= frame
                        or (row["start"] < run_start and run_start % frame)
                        or (row["end"] > run_end and run_end % frame)
                        or not _whole_row_words(row, run_start, run_end, words)):
                    raise PlanDraftError(f"DRAFT_QUOTE_UNSUPPORTED: {keeps[i]['id']} 缺少共边逐词依据")
        result[keeps[i]["id"]] = " ".join(row["text"] for row in quoted)
    return result


def _owns_program_words(plan):
    options = plan.get("structural_options") or {}
    alignment = (options.get("frame_alignment") or {}).get(options.get("selected_option_id")) or {}
    return alignment.get("status") == "ALIGNED"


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

    words = _lexical_words(research, _registered_words(job, source))
    if not source.get("words_path") and not words and re.fullmatch("[0-9a-f]{64}", str(source.get("sha256", ""))):
        # 使用同一已登记源的校验缓存。program words 有自己的剪辑归属，不能当作完整源词表。
        cache = p0.cache_dir(job, source["sha256"])
        if (cache / "metadata.json").is_file() and (cache / "words.json").is_file():
            digest, _, cached = p0._read_asr_cache(job, Path(source["media_path"]), plan=plan)
            if digest != source["sha256"]:
                raise PlanDraftError("DRAFT_SOURCE_HASH_MISMATCH: 缓存与登记源不一致")
            words = _lexical_words(research, p0.flatten_words([w for w in cached if "segment_id" not in w]))

    ranges = [(r["start"], r["end"], "转录句") for r in rows]
    ranges.extend((p0.parse_rational(w["start"]), p0.parse_rational(w["end"]), "词") for w in words)
    frame = _frame_period(source)
    reviews, risks = [], []
    if _owns_program_words(plan):
        for raw in continuous:
            point = p0.parse_rational(raw)
            for start, end, kind in ranges:
                if kind == "词" and start < point < end:
                    risks.append(f"{float(point):.6f}s 共边切入原词 [{float(start):.6f}, {float(end):.6f}]")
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
        "registered_words": bool(source.get("words_path")),
        "word_evidence_sha256": p0.sha256_json(words) if words else None,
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
    """手工时间线优先。没有时间线的访谈需求通过同一个双方案入口生成和选版。"""
    job = Path(job).absolute()
    if not isinstance(brief, dict):
        raise PlanDraftError("DRAFT_INVALID_BRIEF: brief 必须是 JSON 对象")
    if (not brief.get("keeps") and "structural_options" not in brief
            and brief.get("kind") != "LONG_INTERVIEW_DUAL_STRUCTURAL_OPTIONS"
            and (brief.get("auto_structural_options") is True or brief.get("content_profile") == "interview"
                 or "target_duration_sec" in brief)):
        research = _read_json(job / "research/run.json")
        source = _read_json(job / "source_manifest.json")
        words = _registered_words(job, source)
        options = suggest_dual_structural_options(
            research, target_duration_sec=brief.get("target_duration_sec"),
            goal=brief.get("goal") or (brief.get("story") or {}).get("one_big_question"),
            source_words=words,
        )
        for opt in options["options"]:
            for key in ("brolls", "narrations"):
                if key in brief:
                    opt[key] = copy.deepcopy(brief[key])
            for key, value in (brief.get("story") or {}).items():
                if value:
                    opt["story"][key] = copy.deepcopy(value)
        return draft_plan_from_structural_options(
            job, options, selected_option_id=brief.get("selected_option_id"), extra_brief=brief,
        )
    if "structural_options" in brief or brief.get("kind") == "LONG_INTERVIEW_DUAL_STRUCTURAL_OPTIONS":
        return draft_plan_from_structural_options(
            job, brief.get("structural_options", brief),
            selected_option_id=brief.get("selected_option_id"),
            extra_brief={k: v for k, v in brief.items() if k not in {"structural_options", "kind", "options"}},
        )
    plan = _draft_single_plan(job, brief)
    if "target_duration_sec" in plan:
        plan["draft_provenance"]["narrative_coherence"] = audit_plan_narrative(
            _read_json(job / "research/run.json"), plan, job=job,
        )
    return plan


def _draft_single_plan(job: Path, brief: dict[str, Any], *, structural: bool = False) -> dict[str, Any]:

    source_path = job / "source_manifest.json"
    research_path = job / "research/run.json"
    missing = [name for name, p in (("source_manifest.json", source_path), ("research/run.json", research_path)) if not p.is_file()]
    if missing:
        raise PlanDraftError("DRAFT_MISSING_EVIDENCE: 缺少必需依据 " + ", ".join(missing))

    source = _read_json(source_path)
    research = _read_json(research_path)
    if ((research.get("meta") or {}).get("timing_basis") == "estimated" or
            any(row.get("timing_basis") == "estimated" for row in (research.get("transcript") or {}).get("segments", []))):
        raise PlanDraftError("DRAFT_TIMECODES_REQUIRED: 估算时间不能用于剪辑，请先核对原片时间。")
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

    # A speaker label on an imported transcript identifies a turn, not a
    # verified person's name. Preserve distinctions using stable anonymous slots.
    slots = {}
    if (research.get("meta") or {}).get("origin") == "local_user_import":
        for row in transcript_rows:
            label = _speaker(row)
            if label != "UNKNOWN_SPEAKER" and label not in slots:
                slots[label] = f"SPEAKER_{len(slots) + 1}"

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
    caption_offsets = []
    preview_only = brief.get("material_preview_only") is True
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
        matched_rows, overlapping_rows = _project_rows(transcript_rows, k_in, k_out, run_start, run_end, frame)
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
        quote_rows = matched_rows or overlapping_rows
        if structural and (source.get("timebase") or {}).get("kind") != "browser_capture":
            quote_rows = _quote_rows(matched_rows, overlapping_rows, k_in, k_out, frame,
                                     shared_in=k_in > run_start, shared_out=k_out < run_end)
        evidence_corpus = " ".join(row["text"] for row in quote_rows)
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
        if slots and not seg_row.get("speaker_verified") and seg_row.get("speaker_id") in slots:
            seg_row["speaker_id"] = slots[seg_row["speaker_id"]]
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
            if slots and not turn["speaker_verified"]:
                turn["speaker"] = slots.get(_speaker(row), "UNKNOWN_SPEAKER")
            for key in ("asr_confidence", "dialect_or_homophone_flag", "manual_correction", "mode"):
                if key in raw:
                    turn[key] = copy.deepcopy(raw[key])
            dialogue_turns.append(turn)
            if generate_subtitles:
                caption_offsets.append(k_in - cursor)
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

    layout = None
    if preview_only and generate_subtitles and sub_max_lines == 2:
        from interview_captions import layout as layout_captions
        entities, layout = layout_captions(entities, dialogue_turns, caption_offsets,
                                           _lexical_words(research), sub_max_units)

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
            "full_source_understood": not preview_only,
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
    if brief.get("target_duration_sec") is not None:
        plan["target_duration_sec"] = _target(brief["target_duration_sec"])
    if brief.get("chunk_cache"):
        plan["chunk_cache"] = copy.deepcopy(brief["chunk_cache"])
    if "audio_mix" in brief:
        plan["audio_mix"] = copy.deepcopy(brief["audio_mix"])
    if preview_only:
        plan["draft_provenance"]["material_preview_only"] = True
        plan["draft_provenance"]["caption_layout"] = layout
    plan["draft_provenance"]["speech_cut_check"] = _check_speech_cuts(
        job, source, research, transcript_rows, plan
    )
    _check_decisions(keeps_in, brief.get("deletes") or [])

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
    "unknown_speaker",
    "mixed_dialogue",
}


def _span(obj: dict[str, Any]) -> tuple[Fraction, Fraction]:
    return p0.parse_rational(obj["in_sec"]), p0.parse_rational(obj["out_sec"])


def _check_decisions(keeps: list[dict[str, Any]], deletes: list[dict[str, Any]]) -> None:
    retained = _merge_intervals([_span(k) for k in keeps])
    for d in deletes:
        if _interval_overlap_sec(retained, [_span(d)]):
            raise PlanDraftError(f"STRUCTURAL_KEEP_DELETE_CONFLICT: {d.get('id', 'DELETE')} 与保留原声区间重叠")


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
        _check_decisions(keeps, opt.get("deletes") or [])
        if not isinstance(omitted, list) or (not omitted and any(
                not any(s <= row["start"] and row["end"] <= e for s, e in _merge_intervals(opt_intervals))
                for row in _normalize_transcript_rows(research))):
            raise PlanDraftError(f"STRUCTURAL_MISSING_OMISSIONS: 方案 {oid} 必须写明取舍与省略区间 omitted_sections")
        for omission in omitted:
            if isinstance(omission, dict) and len(omission.get("range") or []) == 2:
                left, right = map(p0.parse_rational, omission["range"])
                # 人工说明可按原句标记，实际剪口可能向外对齐到整帧，但不能整段既留又删。
                if any(s <= left < right <= e for s, e in _merge_intervals(opt_intervals)):
                    raise PlanDraftError(f"STRUCTURAL_KEEP_DELETE_CONFLICT: {oid} 将已保留原声标为省略")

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


def _geometry_digest(option: dict[str, Any]) -> str:
    return p0.sha256_json({name: [
        {k: row.get(k) for k in ("id", "in_sec", "out_sec", "protect")} for row in option.get(name) or []
    ] for name in ("keeps", "deletes")})


def _complement(rows, keeps, alternative, left, tail):
    """用最终保留范围重算源时间补集。不能单独舍入 DELETE 的两个端点。"""
    coverage = _merge_intervals([_span(k) for k in keeps])
    omitted = []
    for start, end in coverage + [(tail, tail)]:
        if left < start:
            skipped = [r for r in rows if r["start"] < start and left < r["end"]]
            spoken = [r for r in skipped if _is_lexical(r["text"])]
            reason = ("该区间没有带时间戳的讲话依据。" if not spoken
                      else f"为保留完整{'转折与回应' if alternative else '问答与前因'}，略去此处 {len(spoken)} 条发言。"
                           f"开头为「{_speech(spoken[0])[:90]}」。")
            omitted.append({"range": [p0.format_rational(left), p0.format_rational(start)], "reason": reason})
        left = end
    return {"omitted_sections": omitted, "deletes": [
        {"id": f"D{i}", "in_sec": o["range"][0], "out_sec": o["range"][1], "reason": o["reason"]}
        for i, o in enumerate(omitted, 1)
    ]}


def _word_clearance(point, spans):
    guard = Fraction(1, 25)
    return all(b + guard <= point or point + guard <= a for a, b in spans)


def _clearance_moves(doc, option, frame, spans):
    """只认当前自动方案的一帧内收记录。逐句正文及词归属由 row_kept 再核对。"""
    if not doc or frame < Fraction(1, 240) or not spans:
        return {}
    oid = option.get("option_id")
    auto = doc.get("auto_structure") or {}
    alignment = (doc.get("frame_alignment") or {}).get(oid) or {}
    if (auto.get("version") != 1 or alignment.get("status") != "ALIGNED"
            or alignment.get("fps_rational") != str(1 / frame)):
        return {}
    stored = next((o for o in doc.get("options") or [] if o.get("option_id") == oid), None)
    if not stored or (auto.get("timeline_sha256") or {}).get(oid) != _geometry_digest(stored):
        return {}
    # 物化会合并保护区、将 DELETE 编号放在 spec 外。按实际节目顺序逐段比对剪口。
    if option is not stored:
        if ([(k.get("id"), _span(k)) for k in option["keeps"]]
                != [(k.get("id"), _span(k)) for k in stored["keeps"]]
                or list(map(_span, option.get("deletes") or [])) != list(map(_span, stored.get("deletes") or []))):
            return {}
    moves = {}
    for adj in alignment.get("adjustments") or []:
        if (not isinstance(adj, dict) or adj.get("reason") != "PRESERVE_WORD_CLEARANCE"
                or adj.get("shared") is not False or adj.get("status") != "HUMAN_LISTENING_REQUIRED"
                or type(adj.get("frame")) is not int or type(adj.get("outward_frame")) is not int):
            continue
        edge, outward = adj["frame"] * frame, adj["outward_frame"] * frame
        try:
            original = p0.parse_rational(adj["transcript_sec"])
        except (KeyError, ValueError, TypeError, ZeroDivisionError, OverflowError):
            continue
        if (adj.get("source_sec") == str(edge) and abs(edge - outward) == frame
                and min(edge, outward) < original < max(edge, outward)
                and _word_clearance(edge, spans) and not _word_clearance(outward, spans)):
            moves[original, edge] = adj
    return moves


def _align_automatic_option(option, rows, words, source, frame):
    """每个源边界仅分配一次。向外保留首尾；共边以同一个整帧连接，禁止越过已知词。"""
    if not frame or frame < Fraction(1, 240):
        raise PlanDraftError("DRAFT_FRAME_RATE_REQUIRED: 自动方案需登记原片的确切帧率。")
    probe = source["probe"]
    duration = p0.parse_rational(probe.get("video_duration") or probe["duration"])
    # 只容纳视频时长元数据的十进制尾差。所有输出时间本身必须严格落在整数帧。
    limit = math.floor(duration / frame + Fraction(1, 1000)) * frame
    spans = [(p0.parse_rational(w["start"]), p0.parse_rational(w["end"])) for w in words]
    keeps = option["keeps"]
    owners = {}
    for i, k in enumerate(keeps):
        left, right = _span(k)
        owners.setdefault(left, {})["in_sec"] = i
        owners.setdefault(right, {})["out_sec"] = i
    mapping, reviews = {}, []
    for original, sides in sorted(owners.items()):
        lo, hi = math.floor(original / frame) * frame, math.ceil(original / frame) * frame
        shared = len(sides) == 2
        continuous = shared and sides["out_sec"] + 1 == sides["in_sec"]
        candidates = (sorted({lo, hi}, key=lambda t: (abs(t - original), t)) if shared
                      else [lo if "in_sec" in sides else hi])
        # Check the same 40 ms guard as the audio cut audit *before* a
        # person auditions the draft. Consider the other side of the transcript
        # edge only when every affected spoken word remains in the kept row.
        preferred = candidates[0]
        if not shared and lo != hi and spans:
            alternate = hi if preferred == lo else lo
            edge_owner = keeps[next(iter(sides.values()))]
            trimmed_start, trimmed_end = sorted((original, alternate))
            protected = any(p0.parse_rational(a) < trimmed_end and p0.parse_rational(b) > trimmed_start
                            for a,b in edge_owner.get("protect") or [])
            if not protected and not _word_clearance(preferred, spans) and _word_clearance(alternate, spans):
                candidates.insert(0, alternate)
        if shared and not continuous and lo != hi and not spans:
            raise PlanDraftError(
                f"DRAFT_UNSAFE_SPEECH_CUT: {option['option_id']} 原片 {float(original):.6f}s 的共边已重排，"
                "缺少词表，无法确认移到整帧是否截掉发言。"
            )
        reasons = []
        for aligned in candidates:
            if not 0 <= aligned <= limit:
                reasons.append(f"超出原片整帧范围 0–{float(limit):.6f}s")
                continue
            left, right = sorted((original, aligned))
            # 禁止对齐把整词改派给另一段。共边连续时只允许完整归属到一侧。
            crossing = next(((a, b) for a, b in spans if a < aligned < b or (
                not continuous and a < right and b > left)), None)
            if crossing:
                reasons.append(f"与原词 {float(crossing[0]):.6f}–{float(crossing[1]):.6f}s 重叠")
                continue
            inward = not shared and aligned != preferred
            if (inward or shared and not continuous) and original != aligned:
                affected = [row for row in rows if row["start"] < right and left < row["end"] and _is_lexical(row["text"])]
                if inward and not affected:
                    reasons.append("缺少相邻完整话轮，保留原始向外对齐")
                    continue
                if any(not _whole_row_words(
                    row, aligned if aligned > original else row["start"],
                    aligned if aligned < original else row["end"], words,
                ) for row in affected):
                    reasons.append(f"原片 {float(aligned):.6f}s 缩短的一侧缺少完整逐词证据")
                    continue
            mapping[original] = aligned
            if aligned != original:
                reviews.append({"transcript_sec": str(original), "source_sec": str(aligned),
                                "frame": int(aligned / frame), "shared": shared,
                                "status": "HUMAN_LISTENING_REQUIRED"})
                if inward:
                    reviews[-1].update(reason="PRESERVE_WORD_CLEARANCE", outward_frame=int(preferred / frame))
            break
        if original not in mapping:
            raise PlanDraftError(f"DRAFT_UNSAFE_SPEECH_CUT: {option['option_id']} 原片 {float(original):.6f}s "
                                 f"无法安全对齐至 {1 / frame} fps。{'；'.join(reasons)}")
    previous = None
    for edge, aligned in sorted(mapping.items()):
        if previous is not None and aligned < previous:
            raise PlanDraftError(f"DRAFT_UNSAFE_SPEECH_CUT: 原片 {float(edge):.6f}s 整帧扩展会重复保留相邻原声。")
        previous = aligned
    for k in keeps:
        start, end = _span(k)
        if mapping[start] >= mapping[end]:
            raise PlanDraftError(f"DRAFT_UNSAFE_SPEECH_CUT: {k['id']} 在 {float(start):.6f}s 不足一个安全帧。")
        k["in_sec"], k["out_sec"] = map(p0.format_rational, (mapping[start], mapping[end]))
    option.update(_complement(rows, keeps, option["option_id"] == "OPT_B_TENSION_REORDER", Fraction(0), limit))
    return {"status": "ALIGNED", "fps_rational": str(1 / frame), "adjustments": reviews}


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
    research = _read_json(job / "research/run.json")
    target = (extra_brief or {}).get("target_duration_sec", (options_doc.get("option_comparison") or {}).get("target_duration_sec"))
    selected_option_id = selected_option_id or options_doc.get("selected_option_id")
    source = _read_json(job / "source_manifest.json")
    frame = _frame_period(source)
    registered = _registered_words(job, source)
    auto = options_doc.get("auto_structure") or {}
    alignments, hashes = {}, {}
    if auto.get("version") == 1:
        opts = copy.deepcopy(opts)
        rows = _normalize_transcript_rows(research)
        words = _lexical_words(research, registered)
        for i, opt in enumerate(opts):
            oid = opt["option_id"]
            if (auto.get("timeline_sha256") or {}).get(oid) != _geometry_digest(opt):
                continue  # 用户手动修改过的时间线不再按自动方案重写。
            candidate = copy.deepcopy(opt)
            try:
                alignments[oid] = _align_automatic_option(candidate, rows, words, source, frame)
                if not alignments[oid]["adjustments"] and options_doc.get("frame_alignment"):
                    # 重新选版时旧方案已在帧线上。只保留仍可用当前词表验证的内收依据。
                    spans = [(p0.parse_rational(w["start"]), p0.parse_rational(w["end"])) for w in words]
                    prior = _clearance_moves(options_doc, opt, frame, spans)
                    alignments[oid]["adjustments"] = copy.deepcopy(list(prior.values()))
                opts[i] = candidate
            except PlanDraftError as error:
                alignments[oid] = {"status": "BLOCKED", "reason": str(error)}
            hashes[oid] = _geometry_digest(opts[i])
    options_doc = build_dual_structural_options(
        research, opts[0], opts[1],
        recommended_option_id=options_doc.get("recommended_option_id"),
        recommendation_reason=options_doc.get("recommendation_reason"),
    )
    opts = options_doc["options"]
    if hashes:
        options_doc["auto_structure"] = {"version": 1, "timeline_sha256": hashes}
        options_doc["frame_alignment"] = alignments
    _compare_options(research, options_doc, target, frame=frame, source_words=registered)
    if hashes:
        for oid, alignment in alignments.items():
            if alignment["status"] == "BLOCKED":
                audit = options_doc["coherence_audits"][oid]
                audit["defects"].append({
                    "code": alignment["reason"].split(":")[0], "severity": "FAIL", "at_keep_id": "PLAN",
                    "detail": alignment["reason"], "restore_segment": None, "added_seconds": 0.0,
                    "why_restore": "补齐帧率与原词证据，或改选完整语句的安全边界。",
                })
                audit["fail_count"] += 1
                audit["defect_count"] += 1
                audit["status"] = "FAIL"
        if len(hashes) == 2:
            _recommend_automatic(options_doc, _target(target) or min(210.0, _available_seconds(rows)))
    chosen_id = selected_option_id or options_doc.get("recommended_option_id")
    selected = next((o for o in opts if o.get("option_id") == chosen_id), None)
    if selected is None:
        raise PlanDraftError(f"STRUCTURAL_OPTION_NOT_FOUND: 未找到选定方案 {chosen_id!r}")
    if (alignments.get(chosen_id) or {}).get("status") == "BLOCKED":
        raise PlanDraftError(alignments[chosen_id]["reason"])

    brief = copy.deepcopy(extra_brief) if isinstance(extra_brief, dict) else {}
    brief["content_profile"] = "interview"
    brief["target_duration_sec"] = target
    brief["story"] = copy.deepcopy(selected["story"])
    brief["keeps"] = [
        {**copy.deepcopy(k), "structural_option_id": chosen_id}
        for k in selected["keeps"]
    ]
    for key in ("deletes", "brolls", "narrations"):
        brief[key] = copy.deepcopy(selected.get(key) or [])

    plan = _draft_single_plan(job, brief, structural=True)
    plan["story"]["selected_option_id"] = chosen_id
    plan["story"]["recommendation_reason"] = options_doc.get("recommendation_reason")
    plan["structural_options"] = {
        **options_doc,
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
    plan["draft_provenance"]["narrative_coherence"] = audit_plan_narrative(research, plan, frame=frame, job=job)
    return plan


CAUSAL_REGEX = re.compile(
    r"(?:因为|所以|因此|于是|导致|结果|为了|之所以|正因为|换句话说|\bbecause\b|\btherefore\b|\bas a result\b|\bso that\b|\bthat(?:'s| is) why\b)",
    re.IGNORECASE,
)
TURNING_REGEX = re.compile(
    r"(?:但是|可是|然而|其实|反而|结果发现|直到|推倒重来|转折|不过|没想到|\bbut\b|\bhowever\b|\bactually\b|\binstead\b|\byet\b|\buntil\b)",
    re.IGNORECASE,
)
COUNTEREXAMPLE_REGEX = re.compile(
    r"(?:并不是|并非|但不是|不代表|其实不是|从来没有|并不是说|反例|例外|相反|反而不会|绝对不是|\bnot that\b|\bnever\b|\bexcept\b|\bunlike\b|\bon the contrary\b|\bdoesn't mean\b|\bdoes not mean\b)",
    re.IGNORECASE,
)
CONCLUSION_REGEX = re.compile(
    r"(?:总结|归根结底|最终|本质上|所以说|核心是|说到底|对我来说|真正重要的|把时间还给|这就是为什么|\bin short\b|\bultimately\b|\bthe point is\b|\bin the end\b|\bwhat matters\b)",
    re.IGNORECASE,
)
DANGLING_PRONOUN_START_REGEX = re.compile(
    r"^\s*(?:这个|那个|这些|那些|它|它们|这件事|那件事|那次|这种|那种|这样|那样|这里|那里|他|她|他们|this\b|that\b|these\b|those\b|it\b|they\b|that moment\b)",
    re.IGNORECASE,
)
ANSWER_CONTINUATION_START_REGEX = re.compile(
    r"^\s*(?:对|是的|没错|不是|其实|因为|当然|我觉得|我认为|其实不是|yes\b|no\b|yeah\b|actually\b|because\b|well\b|right\b)",
    re.IGNORECASE,
)
CAUSAL_RESULT_START_REGEX = re.compile(
    r"^\s*(?:所以|因此|于是|结果|这就导致|正因如此|therefore\b|so\b|as a result\b|consequently\b|that's why\b)",
    re.IGNORECASE,
)
TRAILING_INCOMPLETE_REGEX = re.compile(
    r"(?:[?？,，:：、…—]|\.{2,}|然后|接着|比如|例如|比如说|但是|因为|所以|只有|除非|"
    r"\b(?:for example|and then|and|the|a|of|in|to|until|unless|but|because|when|that|if|or))\s*$",
    re.IGNORECASE,
)
_QUALIFIER = re.compile(
    r"(?:不一定|不意味着|不能说|不能把|不认为|不总是|并不|并非|不代表|只有|除非|前提|条件是|但不|不等于|"
    r"\b(?:unless|only if|only when|provided that|except|not necessarily|not always|not all|no guarantee|but not|does not|doesn['’]t|never)\b|"
    r"^(?:更正一下|说准确点|准确地说|我说错了|我收回|不完全是|还不行|仅限|仅当|"
    r"(?:但|可|不过|然而)(?:是)?[^。！？]{0,12}(?:没能|没有|并未|不会|不能|不该|不是|未必)|"
    r"(?:but |however,? )?(?:not (?:yet|quite|really|unless|until|for|without|in|if)|"
    r"only (?:under|after|for|with|in)|on (?:the )?condition that|I take that back|I misspoke|"
    r"(?:it|that|this) (?:isn['’]t|wasn['’]t|didn['’]t|won['’]t|can['’]t|is not|was not|did not))\b))",
    re.I,
)
_SENTENCE_END = re.compile(r"""[.!?。！？]["”’')）】]*\s*$""")
_ROLE_SUFFIX = r"(?:[_ -]?(?:\d+|[a-z甲乙丙丁]))?"
_HOST = re.compile(r"(?:interviewer|host|reporter|主持人?|记者|采访者|提问者)" + _ROLE_SUFFIX, re.I)
_GUEST = re.compile(r"(?:guest|interviewee|嘉宾|受访者|受访人|被采访者|被采访人)" + _ROLE_SUFFIX, re.I)


def is_transcript_role(label: str) -> bool:
    return bool(_HOST.fullmatch(label) or _GUEST.fullmatch(label)
                or re.fullmatch(r"(?:speaker|spk|说话人)[_ -]?(?:\d+|[a-z甲乙丙丁])", label, re.I))


def _speaker(row: dict[str, Any]) -> str:
    raw = row["raw"]
    label = str(raw.get("speaker") or raw.get("speaker_id") or "").strip()
    return ("UNKNOWN_SPEAKER" if re.fullmatch(r"(?:unknown(?:[_ ]speaker)?|speaker[_ ]unknown|未知(?:说话人)?|n/a|\?)?", label, re.I)
            else label)


def _speech(row: dict[str, Any]) -> str:
    return row["text"].lstrip("> \t")


def _is_question(text: str) -> bool:
    return bool(re.search(r"[?？]|\bwhy not\b|^\s*(?:为什么|为何|怎么会|能否|是否)", text, re.I))


def _needs_reply(text: str) -> bool:
    """A transcriber can put a full stop after a suspended prompt or a quote lead-in."""
    return bool(re.search(
        r"(?:[,，]\s*(?:like|such as|for example|and then|比如|譬如|也就是|也就是说)"
        r"|\b(?:here(?:'s| is) (?:what|how) (?:he|she|they|i) (?:said|answered|responded|replied)"
        r"|(?:put|puts|said) it (?:this|that) way|reveals? (?:even )?more)"
        r"|(?:这样|这么)(?:说|回答|解释)(?:的)?|(?:回答|原话|例子|原因)(?:就)?是)"
        r"\s*[:：。.！!…—]*\s*$", text, re.I))


def _contextual_lead(text: str) -> bool:
    return bool(DANGLING_PRONOUN_START_REGEX.search(text) or CAUSAL_RESULT_START_REGEX.search(text)
                or ANSWER_CONTINUATION_START_REGEX.search(text)
                or re.match(r"^(?:(?:is|was|did|does|do|how|why|what|can|could)\s+(?:it|this|that|they)\b"
                            r"|(?:he|she|her|his|which|and|indeed|also)\b|那你|这个|所以|当时的)", text, re.I))


def _qualifies(text: str) -> bool:
    return bool(COUNTEREXAMPLE_REGEX.search(text) or _QUALIFIER.search(text))


def _short_pause_links(rows, research):
    """Bridge only registered, brief pauses. Never absorb their time into a quote."""
    links = {}
    chapters = story_focus.chapters(research)
    previous = None
    for i, row in enumerate(rows):
        if not _is_lexical(row["text"]):
            continue
        left, previous = previous, i
        if left is None or i == left + 1:
            continue
        before = rows[left]
        if not (0 <= row["start"] - before["end"] <= 2 and all(
                before["end"] <= item["start"] < item["end"] <= row["start"]
                and re.fullmatch(r"[\s\[【(（]*(?:silence|laughter|applause|静音|无声|笑声|掌声)[\s\]】)）]*",
                                 _speech(item), re.I) for item in rows[left+1:i])):
            continue
        if (any(_infer_row_attribution(item, None) == "editorial_inference" for item in (before, row))
                or any(before["start"] < float(c.get("start", 0)) <= row["start"]
                       for c in chapters if isinstance(c, dict))):
            continue
        links[left] = i
    return links


def _turn_break(prev: dict[str, Any], row: dict[str, Any]) -> bool:
    return (row["text"].startswith(">>") or _speaker(prev) != _speaker(row)
            or row["start"] - prev["end"] > 2)


# Case alone does not distinguish a name from the subject of a new sentence.
_NAME_PART = r"[A-Z](?:[a-z]+|['’][A-Z][a-z]+)(?:[-'’][A-Z][a-z]+)*"
_NAME_LEAD = re.compile(
    r"\b(?i:(a|an|the)|by|with|as|is|was|meet|met|call|called|named|ask|asked|saw|introduce[ds]?)"
    rf"\s+{_NAME_PART}$"
)
_NAME_TAIL = re.compile(
    r"^(?!(?:Who|Whom|Whose|What|Which|Where|When|Why|How|Do|Does|Did|Can|Could|Will|Would|Should|"
    r"Is|Was|Are|Were|Has|Have|Had|We|You|The|In|On|At|Then|Next|Today|Now|Thanks|Welcome)\b)"
    rf"{_NAME_PART}(?=\s+[a-z]|[.,!?]|$)"
)
# Require the phrase to close. A subject followed by a modifier can still
# introduce a full new clause with its own verb.
_NAME_COMPLEMENT = (
    r"\s+(?:at|by|from|in|on|near|with|during|before|after|under|over|outside|inside|for|of)"
    r"\s+(?:(?:a|an|the|my|our|your|his|her|their)\s+)?[\w'-]+(?=[.,!?]|$)"
)


def _note_repeated_names(rows):
    """A pair also spoken unbroken in one caption can support a weak boundary."""
    pairs = None
    for prev, row in zip(rows, rows[1:]):
        left = re.search(rf"\b{_NAME_PART}$", _speech(prev))
        if not left or not (right := _NAME_TAIL.match(_speech(row))):
            continue
        if pairs is None:
            pairs = {pair for r in rows if _is_lexical(r["text"]) for pair in re.findall(
                rf"(?=\b({_NAME_PART})\s+({_NAME_PART})\b)", _speech(r))}
        if (left[0], right[0]) in pairs:
            row["repeated_name"] = True


def _continues_name(prev, row):
    text = _speech(row)
    tail = _NAME_TAIL.match(text)
    if not tail or _contextual_lead(text):
        return False
    if row.get("repeated_name"):
        return True
    # Without a second occurrence, require syntax on both sides: a name cue
    # followed by a prepositional phrase, possibly modifying a titled object.
    lead = _NAME_LEAD.search(_speech(prev))
    if not lead:
        return False
    rest = text[tail.end():]
    return bool(re.match(_NAME_COMPLEMENT, rest) or (
        lead[1] and re.match(r"\s+(?![a-z]+(?:ed|ing)\b)[a-z]+(?:\s+[a-z]+)?" + _NAME_COMPLEMENT, rest)
    ))


def _joins_sentence(prev: dict[str, Any], row: dict[str, Any]) -> bool:
    if _turn_break(prev, row) or not _is_lexical(prev["text"]) or not _is_lexical(row["text"]):
        return False
    text = _speech(row)
    return not _SENTENCE_END.search(prev["text"]) and bool(
        TRAILING_INCOMPLETE_REGEX.search(prev["text"]) or re.match(r"^[a-z]", text)
        or _continues_name(prev, row)
    )


def _sentence_bounds(rows: list[dict[str, Any]], idx: int) -> tuple[int, int]:
    first = last = idx
    while first and _joins_sentence(rows[first-1], rows[first]):
        first -= 1
    while last + 1 < len(rows) and _joins_sentence(rows[last], rows[last+1]):
        last += 1
    return first, last


def _text_token_set(text: str) -> set[str]:
    clean = re.sub(r"[^\w\u4e00-\u9fff]+", " ", (text or "").lower()).strip()
    tokens: set[str] = set()
    for part in re.findall(r"[\u4e00-\u9fff]+|[^\s\u4e00-\u9fff]+", clean):
        if re.search(r"[\u4e00-\u9fff]", part):
            if len(part) <= 2:
                tokens.add(part)
            else:
                for i in range(len(part) - 1):
                    tokens.add(part[i:i + 2])
        elif len(part) >= 2:
            tokens.add(part)
    return tokens


def _infer_row_attribution(row: dict[str, Any], primary_guest: str | None) -> str:
    raw = row.get("raw") or {}
    explicit = str(raw.get("attribution") or "").strip()
    if explicit in VALID_ATTRIBUTIONS:
        return explicit
    speaker = _speaker(row)
    role = str(raw.get("speaker_role") or raw.get("role") or speaker)
    if _HOST.fullmatch(role.strip()):
        return "interviewer_question" if _is_question(_speech(row)) else "interviewer_commentary"
    if _GUEST.fullmatch(role.strip()) or (primary_guest and speaker == primary_guest):
        return "interviewee_quote"
    return "unknown_speaker"


def build_deep_narrative_graph(research: dict[str, Any]) -> dict[str, Any]:
    """构建长访谈深层内容图谱：说话人占比、问答对、因果链、转折点、反例/否定限定、结论句与证据边界（R16）。

    不改动 analyze_interview_narrative() 的历史契约，零硬编码、零猜测未知说话人姓名。
    """
    base = analyze_interview_narrative(research)
    rows = _normalize_transcript_rows(research)

    speaker_stats: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not _is_lexical(row["text"]):
            continue
        spk = _speaker(row)
        dur = float(row["end"] - row["start"])
        entry = speaker_stats.setdefault(spk, {"speaker": spk, "segment_count": 0, "duration_sec": 0.0, "question_count": 0})
        entry["segment_count"] += 1
        entry["duration_sec"] = round(entry["duration_sec"] + max(0.0, dur), 3)
        if ("?" in row["text"]) or ("？" in row["text"]):
            entry["question_count"] += 1

    total_speech_sec = sum(s["duration_sec"] for s in speaker_stats.values()) or 1.0
    for s in speaker_stats.values():
        s["share"] = round(s["duration_sec"] / total_speech_sec, 4)

    # 发言最久不等于受访者。只在明确标出的受访者中比较发言时长。
    named_guests = {_speaker(r) for r in rows if _infer_row_attribution(r, None) == "interviewee_quote"}
    non_host_speakers = [
        s for spk, s in speaker_stats.items()
        if spk != "UNKNOWN_SPEAKER" and spk in named_guests
    ]
    primary_guest = max(non_host_speakers, key=lambda x: x["duration_sec"])["speaker"] if non_host_speakers else None

    qa_pairs: list[dict[str, Any]] = []
    causal_chains: list[dict[str, Any]] = []
    turning_points: list[dict[str, Any]] = []
    counterexamples: list[dict[str, Any]] = []
    conclusions: list[dict[str, Any]] = []
    pause_links = _short_pause_links(rows, research)

    for idx, row in enumerate(rows):
        if not _is_lexical(row["text"]):
            continue
        txt = _speech(row)
        s0, s1 = round(float(row["start"]), 3), round(float(row["end"]), 3)
        spk = _speaker(row)
        attr = _infer_row_attribution(row, primary_guest)
        is_q = _is_question(txt)

        if is_q and idx + 1 < len(rows):
            q_start, q_end = _sentence_bounds(rows, idx)
            while (q_end + 1 < len(rows) and not _SENTENCE_END.search(rows[q_end]["text"])
                   and _is_lexical(rows[q_end + 1]["text"]) and not _turn_break(rows[q_end], rows[q_end + 1])):
                q_end += 1
            answer_idx = pause_links.get(q_end, q_end + 1)
            if answer_idx < len(rows):
                nxt = rows[answer_idx]
            else:
                nxt = None
        else:
            nxt = None
        if (nxt and _is_lexical(nxt["text"]) and not _is_question(_speech(nxt))
                and attr != "editorial_inference" and _infer_row_attribution(nxt, primary_guest) != "editorial_inference"
                and not re.match(r"^(?:hello|hi|welcome)\b|^(?:你好|欢迎)", _speech(nxt), re.I)):
            nxt_spk = _speaker(nxt)
            gap = float(nxt["start"] - rows[q_end]["end"])
            if gap <= 8.0 and (nxt_spk != spk or spk == "UNKNOWN_SPEAKER" or ANSWER_CONTINUATION_START_REGEX.search(_speech(nxt))):
                _, answer_end = _sentence_bounds(rows, answer_idx)
                qa_pairs.append({
                    "question_index": q_start,
                    "answer_index": answer_idx,
                    "question": {"start": float(rows[q_start]["start"]), "end": float(rows[q_end]["end"]),
                                 "speaker": spk, "attribution": attr,
                                 "text": " ".join(_speech(r) for r in rows[q_start:q_end+1])},
                    "answer": {
                        "start": round(float(nxt["start"]), 3),
                        "end": round(float(rows[answer_end]["end"]), 3),
                        "speaker": nxt_spk,
                        "attribution": _infer_row_attribution(nxt, primary_guest),
                        "text": " ".join(_speech(r) for r in rows[answer_idx:answer_end+1]),
                    },
                })

        m_cause = CAUSAL_REGEX.search(txt)
        if m_cause:
            causal_chains.append({
                "index": idx, "start": s0, "end": s1, "speaker": spk, "attribution": attr,
                "marker": m_cause.group(0), "text": txt[:240],
                "is_result_lead": bool(CAUSAL_RESULT_START_REGEX.search(txt)),
            })

        m_turn = TURNING_REGEX.search(txt) or PIVOT_REGEX.search(txt)
        if m_turn:
            turning_points.append({
                "index": idx, "start": s0, "end": s1, "speaker": spk, "attribution": attr,
                "marker": m_turn.group(0), "text": txt[:240],
            })

        m_counter = COUNTEREXAMPLE_REGEX.search(txt) or _QUALIFIER.search(txt)
        if m_counter:
            counterexamples.append({
                "index": idx, "start": s0, "end": s1, "speaker": spk, "attribution": attr,
                "marker": m_counter.group(0), "text": txt[:240],
            })

        m_conc = CONCLUSION_REGEX.search(txt)
        if m_conc:
            conclusions.append({
                "index": idx, "start": s0, "end": s1, "speaker": spk, "attribution": attr,
                "marker": m_conc.group(0), "text": txt[:240],
            })

    return {
        "schema_version": 1,
        "transcript_only": True,
        "audio_heard": False,
        "primary_guest_speaker": primary_guest,
        "transcript_row_count": len(rows),
        "non_speech_row_count": sum(not _is_lexical(r["text"]) for r in rows),
        "speakers": sorted(speaker_stats.values(), key=lambda x: -x["duration_sec"]),
        "qa_pairs": qa_pairs,
        "causal_chains": causal_chains,
        "turning_points": turning_points,
        "counterexamples": counterexamples,
        "conclusions": conclusions,
        "provenance_boundary": {
            "distinguishes": sorted(VALID_ATTRIBUTIONS),
            "unknown_speakers_never_guessed": True,
            "uncertain_facts": base["uncertain_facts"],
        },
    }


def audit_narrative_coherence(research: dict[str, Any], option: dict[str, Any], *,
                              frame: Fraction = Fraction(0), source_words: list[dict[str, Any]] | None = None,
                              structure: dict[str, Any] | None = None) -> dict[str, Any]:
    """检查单个结构方案的 7 类内容剪辑连贯性缺陷，并给出精确补回片段与新增时长（R16）。

    检查范围：
    1. ORPHAN_ANSWER_QUESTION_CUT（删掉前置提问导致回答突兀）
    2. DANGLING_PRONOUN_CONTEXT（保留段以强指代词开头但删掉前文铺垫）
    3. NEGATION_OR_QUALIFIER_LOST（删掉紧跟其后的反例/否定限定导致断章取义）
    4. CAUSAL_INVERSION（因果倒置且未在 cut_why 中显式声明倒叙意图）
    5. REDUNDANT_ARGUMENT（两个保留段论点高度重复）
    6. MISSING_SETUP（开场缺少背景/立题铺垫且未声明强冲突倒叙开篇）
    7. DANGLING_ENDING（结尾悬空在提问或未完过渡句而省略了后方结论）
    """
    rows = _normalize_transcript_rows(research)
    graph = build_deep_narrative_graph(research) if rows else {"qa_pairs": [], "conclusions": []}
    keeps = list(option.get("keeps") or [])
    keep_intervals: list[tuple[str, Fraction, Fraction, dict[str, Any]]] = []
    invalid = []
    for idx, k in enumerate(keeps, 1):
        kid = str(k.get("id") or f"K{idx}") if isinstance(k, dict) else f"K{idx}"
        try:
            ks, ke = _span(k)
            if not 0 <= ks < ke:
                raise ValueError("range")
        except (KeyError, ValueError, TypeError, ZeroDivisionError):
            invalid.append(kid)
            continue
        continuous = bool(keep_intervals and keep_intervals[-1][2] == ks)
        if continuous and "program_in_sec" in k:
            last = keep_intervals[-1]
            continuous = ("program_in_sec" in last[3] and last[3].get("source") == k.get("source")
                          and p0.parse_rational(last[3]["program_in_sec"]) + last[2] - last[1]
                          == p0.parse_rational(k["program_in_sec"]))
        if continuous:
            # 同一语句在连续的源区间、节目区间内跨段，审计应当与剪口检查一致。
            prev_id, prev_start, _, prev = keep_intervals[-1]
            keep_intervals[-1] = (prev_id, prev_start, ke, prev)
        else:
            keep_intervals.append((kid, ks, ke, k))

    coverage = _merge_intervals([(s, e) for _, s, e, _ in keep_intervals])

    def is_covered(t0: Fraction, t1: Fraction) -> bool:
        return any(ks <= t0 < t1 <= ke for _, ks, ke, _ in keep_intervals)

    def rows_in(t0: Fraction, t1: Fraction) -> list[tuple[int, dict[str, Any]]]:
        result = []
        for i, r in enumerate(rows):
            if r["end"] <= t0 or r["start"] >= t1 or not _is_lexical(r["text"]):
                continue
            # 仅排除向外整帧对齐带入的相邻句边缘。后续仍会核对限定是否被整句保留。
            if frame and (r["start"] < t0 and t0 % frame == 0 and r["end"] - t0 < frame
                          or r["end"] > t1 and t1 % frame == 0 and t1 - r["start"] < frame):
                continue
            result.append((i, r))
        return result

    def whole_sentence(r: dict[str, Any]) -> dict[str, Any]:
        first, last = _sentence_bounds(rows, rows.index(r))
        return {"start": rows[first]["start"], "end": rows[last]["end"],
                "text": " ".join(_speech(x) for x in rows[first:last+1])}

    def make_restore(r: dict[str, Any]) -> dict[str, Any]:
        s0, s1 = round(float(r["start"]), 3), round(float(r["end"]), 3)
        return {"start": s0, "end": s1, "text_excerpt": r["text"][:180]}

    defects: list[dict[str, Any]] = []
    relisten_ranges: list[dict[str, Any]] = []

    def add_defect(
        code: str,
        severity: str,
        at_keep_id: str,
        detail: str,
        restore_row: dict[str, Any] | None,
        why_restore: str,
    ) -> None:
        if restore_row:
            restore_row = whole_sentence(restore_row)
        restore_seg = make_restore(restore_row) if restore_row is not None else None
        added_sec = 0.0
        if restore_row:
            lo, hi = restore_row["start"], restore_row["end"]
            added_sec = round(float((hi - lo) - _interval_overlap_sec([(lo, hi)], coverage)), 3)
        defects.append({
            "code": code,
            "severity": severity,
            "at_keep_id": at_keep_id,
            "detail": detail,
            "restore_segment": restore_seg,
            "why_restore": why_restore,
            "added_seconds": added_sec,
        })
        if restore_seg:
            relisten_ranges.append({
                "source_range_sec": [restore_seg["start"], restore_seg["end"]],
                "reason": f"{code}: {why_restore}",
            })

    qa_by_answer_idx = {p["answer_index"]: p for p in graph["qa_pairs"]}
    qa_by_question_idx = {p["question_index"]: p for p in graph["qa_pairs"]}
    pause_links = _short_pause_links(rows, research)
    keep_texts: list[tuple[str, Fraction, Fraction, str, set[str]]] = []
    if not keeps:
        invalid.append("NO_KEEP")
    for kid in invalid:
        add_defect("MISSING_TIMED_EVIDENCE", "FAIL", kid, "没有有效的原片保留时段。", None, "补充有效的原片起止时间。")
    if option.get("deletes"):
        for deletion in option["deletes"]:
            if _interval_overlap_sec([_span(deletion)], coverage):
                add_defect("KEEP_DELETE_CONFLICT", "FAIL", str(deletion.get("id", "DELETE")),
                           "同一原声同时被保留和删除。", None, "核实取舍并消除重叠。")
    unknown = False
    words = _lexical_words(research, source_words)
    word_spans = [(p0.parse_rational(w["start"]), p0.parse_rational(w["end"])) for w in words]
    moves = _clearance_moves(structure, option, frame, word_spans) if not invalid else {}

    def row_kept(row, ks, ke):
        if ks <= row["start"] and row["end"] <= ke:
            return True
        shared_edge = (
            row["start"] < ks < row["end"] <= ke and ks - row["start"] < frame
            and ks % frame == 0 and any(e == ks for _, _, e, _ in keep_intervals)
        ) or (
            ks <= row["start"] < ke < row["end"] and row["end"] - ke < frame
            and ke % frame == 0 and any(s == ke for _, s, _, _ in keep_intervals)
        )
        inward = ((ks <= row["start"] or (row["start"], ks) in moves)
                  and (row["end"] <= ke or (row["end"], ke) in moves))
        return (shared_edge or inward) and _whole_row_words(row, ks, ke, words)

    def next_keep_starts_with(pos, start_idx, end_idx):
        if pos + 1 >= len(keep_intervals):
            return False
        _, start, end, _ = keep_intervals[pos+1]
        if not row_kept(rows[end_idx], start, end):
            return False
        attached = rows_in(start, end)
        return bool(attached and attached[0][0] == start_idx)

    if option.get("enforce_word_ownership") and not invalid:
        for left, right in zip(keeps, keeps[1:]):
            edge = _span(left)[1]
            if edge == _span(right)[0] and any(a < edge < b for a, b in word_spans):
                add_defect("PARTIAL_WORD", "FAIL", str(right.get("id") or "KEEP"),
                           f"原片 {float(edge):.6f}s 的连续共边切入完整词。", None, "改用两侧都能完整归属原词的帧。")

    for pos, (kid, ks, ke, kobj) in enumerate(keep_intervals):
        matched = rows_in(ks, ke)
        if not matched:
            add_defect("MISSING_TIMED_EVIDENCE", "FAIL", kid, "此时段没有可核对的讲话。", None, "重新选择带时间戳的完整原话。")
            continue
        for ws, we in word_spans:
            if any(ws < edge < we for edge in (ks, ke)):
                add_defect("PARTIAL_WORD", "FAIL", kid, f"剪口位于原片 {float(ws):g}–{float(we):g} 秒的词内。",
                           None, "改用完整词及完整句子的边界。")
                relisten_ranges.append({"source_range_sec": [float(ws), float(we)], "reason": "剪口位于词内。"})
                break
        for idx, row in matched:
            if row["start"] < ks or row["end"] > ke:
                # 重排共边或自动内收都须逐词、逐字复核，且仍需人工复听。
                if row_kept(row, ks, ke):
                    relisten_ranges.append({"source_range_sec": [float(row["start"]), float(row["end"])],
                                            "reason": "剪口已按整帧对齐，原词完整。请复听句首句尾与停顿。"})
                    continue
                code = "NEGATION_OR_QUALIFIER_LOST" if _qualifies(_speech(row)) else "PARTIAL_TRANSCRIPT_ROW"
                add_defect(code, "FAIL", kid, "剪口仅保留了原句的一部分。", row, "补齐整句，核对限定、否定与指代。")
        uncertain = next((r for _, r in matched if _infer_row_attribution(r, graph["primary_guest_speaker"]) == "unknown_speaker"), None)
        if uncertain and not unknown:
            relisten_ranges.append({"source_range_sec": [float(uncertain["start"]), float(uncertain["end"])],
                                    "reason": "从这里开始核对未知说话人的身份与问答关系。"})
            unknown = True
        first_idx, first_row = matched[0]
        last_idx, last_row = matched[-1]
        if _needs_reply(_speech(last_row)):
            # A response elsewhere in the programme does not close this particular prompt.
            next_keeps = keep_intervals[pos+1:pos+2]
            first_after = rows_in(next_keeps[0][1], next_keeps[0][2]) if next_keeps else []
            reply = next((i for i in range(last_idx + 1, len(rows)) if _is_lexical(rows[i]["text"])), None)
            if not first_after or first_after[0][0] != reply:
                add_defect("UNFINISHED_PROMPT", "WARN", kid, "接话或引语刚开始就跳转，可能听不到回应。",
                           rows[reply] if reply is not None else None, "复听停顿，补回紧接其后的话轮或提前结束本段。")
        if first_idx and _joins_sentence(rows[first_idx - 1], first_row):
            add_defect("PARTIAL_SENTENCE", "FAIL", kid, "从跨转录段的半句话起切。", rows[first_idx - 1], "补回前半句。")
        if last_idx + 1 < len(rows) and _joins_sentence(last_row, rows[last_idx + 1]):
            add_defect("PARTIAL_SENTENCE", "FAIL", kid, "截掉了跨转录段的后半句。", rows[last_idx + 1], "补回后半句。")
        for idx, r in matched:
            if idx in qa_by_question_idx:
                answer_idx = qa_by_question_idx[idx]["answer_index"]
                ans = rows[answer_idx]
                if not row_kept(ans, ks, ke) and not next_keep_starts_with(pos, answer_idx, answer_idx):
                    add_defect("QUESTION_WITHOUT_ANSWER", "WARN", kid, "提问后没有紧接对应的回答。", ans, "将原回答接在提问之后。")
        if pos:
            boundary = keep_intervals[pos - 1][2]
            relisten_ranges.append({"source_range_sec": [float(first_row["start"]), float(first_row["end"])],
                                    "previous_source_out_sec": float(boundary), "reason": "复听跳剪两侧的语气、停顿和问答关系。"})
        joined_text = " ".join(r["text"] for _, r in matched)
        keep_texts.append((kid, ks, ke, joined_text, _text_token_set(joined_text)))

        # 1. ORPHAN_ANSWER_QUESTION_CUT
        qa = qa_by_answer_idx.get(first_idx)
        if qa is not None:
            q_row = rows[qa["question_index"]]
            if not any(row_kept(q_row, s, e) for _, s, e, _ in keep_intervals[:pos+1]):
                add_defect(
                    "ORPHAN_ANSWER_QUESTION_CUT",
                    "WARN",
                    kid,
                    f"保留段 {kid} 从回答「{first_row['text'][:32]}」起切，但前置提问「{q_row['text'][:32]}」被省略。",
                    q_row,
                    "补回紧邻前置提问可恢复问答语境，消除观众不知在回应什么问题的突兀感。",
                )
        elif first_idx > 0 and ANSWER_CONTINUATION_START_REGEX.search(_speech(first_row)):
            prev_row = rows[first_idx - 1]
            if (("?" in prev_row["text"]) or ("？" in prev_row["text"])) and not is_covered(prev_row["start"], prev_row["end"]):
                add_defect(
                    "ORPHAN_ANSWER_QUESTION_CUT",
                    "WARN",
                    kid,
                    f"保留段 {kid} 以承接回答词起头，但前句提问被剪掉。",
                    prev_row,
                    "补回前句提问确保回答有明确指向。",
                )

        # 2. DANGLING_PRONOUN_CONTEXT
        if first_idx > 0 and DANGLING_PRONOUN_START_REGEX.search(_speech(first_row)):
            prev_row = rows[first_idx - 1]
            if (_is_lexical(prev_row["text"]) and float(first_row["start"] - prev_row["end"]) <= 6.0
                    and not any(row_kept(prev_row, s, e) for _, s, e, _ in keep_intervals[:pos+1])):
                add_defect(
                    "DANGLING_PRONOUN_CONTEXT",
                    "WARN",
                    kid,
                    f"保留段 {kid} 以指代词开头（「{first_row['text'][:28]}」），但前文被指代对象已省略。",
                    prev_row,
                    "补回前句铺垫以明确代词所指对象，避免信息断层。",
                )

        # 3. NEGATION_OR_QUALIFIER_LOST
        next_speech = pause_links.get(last_idx, last_idx + 1)
        for nxt_idx in range(next_speech, min(len(rows), next_speech + 2)):
            nxt_row = rows[nxt_idx]
            if float(nxt_row["start"] - last_row["end"]) > 8.0 or not _is_lexical(nxt_row["text"]):
                break
            if _is_question(_speech(nxt_row)):
                break
            if nxt_idx > next_speech and _SENTENCE_END.search(rows[nxt_idx - 1]["text"]):
                break
            if _qualifies(_speech(nxt_row)) and not next_keep_starts_with(pos, next_speech, nxt_idx):
                disposition = ("被移到别处" if is_covered(nxt_row["start"], nxt_row["end"]) else "未完整保留")
                add_defect(
                    "NEGATION_OR_QUALIFIER_LOST",
                    "FAIL",
                    kid,
                    f"保留段 {kid} 之后的限定或反例「{nxt_row['text'][:36]}」{disposition}，存在断章取义风险。",
                    nxt_row,
                    "将条件或反例紧接在原话后，核对说话人的立场。",
                )
                break

        # 4. CAUSAL_INVERSION（结果句被剪到其前因段之前，且未声明倒叙意图）
        cut_why_text = str(kobj.get("cut_why") or "") + " " + str(kobj.get("purpose") or "")
        declared_flashback = any(w in cut_why_text.lower() for w in ("倒叙", "悬念", "先抛出", "前置冲突", "flashback", "hook"))
        if CAUSAL_RESULT_START_REGEX.search(_speech(first_row)) and not declared_flashback:
            # 若后面的某个 KEEP 实际上来自本段之前的原片区间，说明发生因果倒置
            later_earlier_sources = [ok for ok in keep_intervals[pos + 1:] if ok[2] <= ks]
            if later_earlier_sources and first_idx > 0:
                cause_row = rows[first_idx - 1]
                add_defect(
                    "CAUSAL_INVERSION",
                    "WARN",
                    kid,
                    f"保留段 {kid} 以结果连接词起头（「{first_row['text'][:28]}」），但其前因段被排在后面且未声明倒叙悬念。",
                    cause_row,
                    "将前因段提前或补回过渡句，避免因果顺序混乱。",
                )

    # 5. REDUNDANT_ARGUMENT
    for i in range(len(keep_texts)):
        for j in range(i + 1, len(keep_texts)):
            kid_a, s_a, e_a, txt_a, tok_a = keep_texts[i]
            kid_b, s_b, e_b, txt_b, tok_b = keep_texts[j]
            if not tok_a or not tok_b:
                continue
            inter = len(tok_a & tok_b)
            union = len(tok_a | tok_b)
            sim = inter / union if union else 0.0
            if sim >= 0.65 and (e_a <= s_b or e_b <= s_a):
                add_defect(
                    "REDUNDANT_ARGUMENT",
                    "WARN",
                    kid_b,
                    f"保留段 {kid_b} 与 {kid_a} 文本语义重合度达 {sim:.0%}，疑似重复论证。",
                    None,
                    f"建议保留表达更有张力的一段（{kid_a} 或 {kid_b}），删去重复表述以收紧节奏。",
                )

    # 6. MISSING_SETUP
    if keep_intervals:
        first_kid, first_ks, first_ke, first_kobj = keep_intervals[0]
        first_matched = rows_in(first_ks, first_ke)
        opening_hook = str(option.get("opening_hook") or "") + " " + str(first_kobj.get("purpose") or "")
        explicit_cold_open = any(w in opening_hook.lower() for w in ("倒叙", "冲突开篇", "反差", "冷开场", "cold open", "hook", "tension"))
        if first_matched and first_matched[0][0] > 0 and not explicit_cold_open:
            head_row = next(r for r in rows if _is_lexical(r["text"]))
            if (float(first_ks - head_row["start"]) >= 4.0
                    and not is_covered(head_row["start"], head_row["end"])
                    and (("?" in head_row["text"]) or ("？" in head_row["text"]) or len(rows) >= 4)):
                add_defect(
                    "MISSING_SETUP",
                    "INFO",
                    first_kid,
                    f"开场首段 {first_kid} 直接切入 {float(first_ks):.1f}s，略去了片头背景/立题句「{head_row['text'][:32]}」。",
                    head_row,
                    "若不采用强冲突冷开场，补回片头立题句可降低观众前 5 秒理解门槛。",
                )

    # 7. DANGLING_ENDING
    if keep_intervals:
        last_kid, last_ks, last_ke, _ = keep_intervals[-1]
        last_matched = rows_in(last_ks, last_ke)
        if last_matched:
            last_idx, last_row = last_matched[-1]
            if any(r["start"] >= last_row["end"] and r["end"] <= last_ke
                                                   and not _is_lexical(r["text"]) for r in rows):
                add_defect("NON_SPEECH_ENDING", "FAIL", last_kid, "尾段停在无声或音乐标记。", None, "改在最后一个有依据的完整句末收束。")
            if TRAILING_INCOMPLETE_REGEX.search(last_row["text"]):
                later_concs = [c for c in graph["conclusions"] if c["index"] > last_idx and not is_covered(rows[c["index"]]["start"], rows[c["index"]]["end"])]
                restore_target = rows[later_concs[0]["index"]] if later_concs else (rows[last_idx + 1] if last_idx + 1 < len(rows) else None)
                add_defect(
                    "DANGLING_ENDING",
                    "WARN",
                    last_kid,
                    f"尾段 {last_kid} 停在未收束语句「{last_row['text'][-28:]}」，结尾悬空。",
                    restore_target,
                    "补回后续结论或回答收束句，让全片有明确落点。",
                )

    if unknown:
        add_defect("UNKNOWN_SPEAKER", "WARN", "PLAN", "保留原声中有未标明角色的发言。", None, "对照原声核对说话人，禁止直接归为受访者。")
    fail_cnt = sum(1 for d in defects if d["severity"] == "FAIL")
    warn_cnt = sum(1 for d in defects if d["severity"] == "WARN")
    return {
        "schema_version": 1,
        "option_id": option.get("option_id"),
        "status": "FAIL" if fail_cnt else ("WARN" if warn_cnt else "PASS"),
        "defect_count": len(defects),
        "fail_count": fail_cnt,
        "warn_count": warn_cnt,
        "defects": defects,
        "relisten_ranges": relisten_ranges,
        "transcript_only_note": "连贯性审计基于完整文本转录与逻辑关系，不能替代人工连续听审语气与停顿。",
        "timed_words_checked": len(words), "word_evidence_sha256": p0.sha256_json(words) if words else None,
    }


def _target(value: Any) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(p0.parse_rational(value))
        if seconds > 0 and math.isfinite(seconds):
            return seconds
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        pass
    raise PlanDraftError("NARRATIVE_INVALID_TARGET: 目标时长必须是正数")


def _duration_window(target: float) -> tuple[float, float]:
    # Form both endpoints from the decimal input before converting to floats.
    seventh = p0.parse_rational(target) / 7
    return float(6 * seventh), float(8 * seventh)


def _duration_fit(program: float, target: float | None, available: float, speech: float) -> dict[str, Any]:
    # 容差随目标等比变化，210 秒对应 180–240 秒。标注不足，不用重复话轮或空白凑时长。
    lower, upper = _duration_window(target) if target else (0, 0)
    def classify(value):
        if target is None:
            return "UNSPECIFIED"
        if value < lower:
            return "UNDER_TARGET"
        return "OVER_TARGET" if value > upper else "ON_TARGET"

    program_status, speech_status = classify(program), classify(speech)
    if target and available < lower:
        speech_status = "INSUFFICIENT_MATERIAL"
    status = program_status if speech_status == "ON_TARGET" else speech_status
    program_deficit = round(max(0.0, target - program), 3) if target else None
    speech_deficit = round(max(0.0, target - min(available, speech)), 3) if target else None
    return {
        "status": status, "target_sec": target, "actual_sec": round(program, 3),
        "program_sec": round(program, 3), "program_status": program_status, "program_shortfall_sec": program_deficit,
        "speech_sec": round(speech, 3), "speech_status": speech_status, "speech_shortfall_sec": speech_deficit,
        "available_speech_sec": round(available, 3),
        "target_range_sec": [round(lower, 3), round(upper, 3)] if target else None,
        "shortfall_sec": speech_deficit if speech_status in {"INSUFFICIENT_MATERIAL", "UNDER_TARGET"} else program_deficit,
    }


def _measure_option(rows, option, target, available):
    """按保留区间与转录的交集计秒。多说话人重叠只计一次，不按整段的主要角色推算。"""
    total = speech = unknown = guest = Fraction(0)
    for k in option["keeps"]:
        ks, ke = _span(k)
        total += ke - ks
        spans = [(max(ks, r["start"]), min(ke, r["end"]), _infer_row_attribution(r, None))
                 for r in rows if ks < r["end"] and r["start"] < ke and _is_lexical(r["text"])]
        events = sorted([(s, 1, role) for s, _, role in spans] + [(e, -1, role) for _, e, role in spans])
        active = Counter()
        prev = ks
        for t, delta, role in events:
            if active:
                speech += t - prev
                if len(active) != 1 or "unknown_speaker" in active or "mixed_dialogue" in active:
                    unknown += t - prev
                elif "interviewee_quote" in active:
                    guest += t - prev
            active[role] += delta
            if not active[role]:
                del active[role]
            prev = t
    # Classify from the actual intervals; milliseconds in the report are for display only.
    fit = _duration_fit(float(total), target, available, float(speech))
    return {
        "original_audio_ratio": round(float(speech / total), 4) if total else None,
        "unknown_speaker_ratio": round(float(unknown / speech), 4) if speech else None,
        "interviewee_voice_ratio": round(float(guest / total), 4) if total and speech and not unknown else None,
        "attributed_guest_sec": round(float(guest), 3), "unknown_speaker_sec": round(float(unknown), 3),
        "speech_sec": fit["speech_sec"],
    }, fit


def _report_fit(audit: dict[str, Any], fit: dict[str, Any]) -> None:
    audit["duration_fit"] = fit
    if fit["status"] in {"ON_TARGET", "UNSPECIFIED"}:
        return
    audit["defects"].append({
        "code": fit["status"], "severity": "WARN", "at_keep_id": "PLAN",
        "detail": (f"目标 {fit['target_sec']:g} 秒，节目 {fit['program_sec']:g} 秒，"
                   f"保留讲话 {fit['speech_sec']:g} 秒，原片可用讲话 {fit['available_speech_sec']:g} 秒。"),
        "restore_segment": None, "added_seconds": 0.0,
        "why_restore": ("应优先整段删去次要支线或调整目标时长。" if fit["status"] == "OVER_TARGET"
                        else "需补充可核对的原话或调整目标时长，不能以重复、音乐或静音补齐。"),
    })
    audit["defect_count"] += 1
    audit["warn_count"] += 1
    if not audit["fail_count"]:
        audit["status"] = "WARN"


def audit_plan_narrative(research: dict[str, Any], plan: dict[str, Any], *,
                         frame: Fraction = Fraction(0), job: Path | None = None,
                         source_words: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """只读检查修订后的实际节目顺序，忽略原选版中可能已经失效的诊断和剪口。"""
    story = plan.get("story") or {}
    option = {
        "option_id": story.get("selected_option_id") or "CURRENT_PLAN",
        "enforce_word_ownership": _owns_program_words(plan),
        "keeps": [{**seg, **(seg.get("spec") or {})} for seg in p0.active_keep_segments(plan)],
        "deletes": [seg["spec"] for seg in plan.get("segments", []) if p0.decision_for_segment(seg) == "DELETE"],
    }
    prior = (plan.get("draft_provenance") or {}).get("speech_cut_check") or {}
    if job is not None:
        source = _read_json(Path(job) / "source_manifest.json")
        frame = _frame_period(source) or frame
        if source.get("words_path"):
            source_words = _registered_words(Path(job), source)
    if not frame:
        fps = ((plan.get("chunk_cache") or {}).get("render_settings") or {}).get("fps_rational")
        if fps and p0.parse_rational(fps) > 0:
            frame = 1 / p0.parse_rational(fps)
    structure = plan.get("structural_options") or {}
    if (structure.get("selected_option_id") != option["option_id"]
            or (prior.get("registered_words") and not source_words)):
        structure = None
    result = audit_narrative_coherence(research, option, frame=frame, source_words=source_words,
                                       structure=structure)
    if prior.get("registered_words") and not source_words and prior.get("timed_words_checked"):
        result["defects"].append({
            "code": "WORD_EVIDENCE_UNAVAILABLE", "severity": "WARN", "at_keep_id": "PLAN",
            "detail": "复检时缺少原登记词表。", "restore_segment": None, "added_seconds": 0.0,
            "why_restore": "重新核对词表与原片的对应关系，再复核剪口。",
        })
        result["warn_count"] += 1
        result["defect_count"] += 1
        if not result["fail_count"]:
            result["status"] = "WARN"
    if not any(d["code"] == "MISSING_TIMED_EVIDENCE" for d in result["defects"]):
        rows = _normalize_transcript_rows(research)
        comparison = (plan.get("structural_options") or {}).get("option_comparison") or {}
        target = _target(plan.get("target_duration_sec", comparison.get("target_duration_sec")))
        result["speech_metrics"], fit = _measure_option(rows, option, target, _available_seconds(rows))
        _report_fit(result, fit)
    return result


def _speech_duration(rows: list[dict[str, Any]]) -> Fraction:
    spans = _merge_intervals([(r["start"], r["end"]) for r in rows if _is_lexical(r["text"])])
    return sum((e - s for s, e in spans), Fraction(0))


def _available_seconds(rows: list[dict[str, Any]]) -> float:
    return float(_speech_duration(rows))


def _compare_options(research: dict[str, Any], doc: dict[str, Any], target: Any, *,
                     frame: Fraction = Fraction(0), source_words: list[dict[str, Any]] | None = None) -> None:
    """用当前研究和实际区间重算手工、自动两类方案；外部 JSON 中的旧审计结果不可信。"""
    target = _target(target)
    graph = build_deep_narrative_graph(research)
    rows = _normalize_transcript_rows(research)
    available = _available_seconds(rows)
    doc["deep_narrative_graph"] = graph
    audits = doc["coherence_audits"] = {}
    comparison = doc["option_comparison"] = {
        "target_duration_sec": target,
        "source_duration_sec": doc["narrative_analysis"]["source_duration_sec"],
        "ratio_basis": "原声比例按转录覆盖的节目时长估算。未知比例按讲话时长估算。角色不全则本人比例未知，混音效果待实听。",
    }
    for opt in doc["options"]:
        oid = opt["option_id"]
        audit = audits[oid] = audit_narrative_coherence(research, opt, frame=frame, source_words=source_words,
                                                       structure=doc)
        metrics, fit = _measure_option(rows, opt, target, available)
        _report_fit(audit, fit)
        keeps = opt["keeps"]
        details = {
            "opening_diff": opt.get("opening_hook") or keeps[0]["semantic_basis"],
            "argument_path_diff": [k["purpose"] for k in keeps],
            "ending_diff": keeps[-1].get("ending_excerpt") or keeps[-1]["semantic_basis"],
            "duration_fit": fit, "speech_metrics": metrics, **metrics,
            "relisten_ranges": audit["relisten_ranges"],
            "kept_source_ranges": [[k["in_sec"], k["out_sec"]] for k in keeps],
            "omitted_sections": opt["omitted_sections"],
        }
        for key, value in details.items():
            comparison.setdefault(key, {})[oid] = value


# 常见虚词仅用于寻找跨章节反复出现的内容词。时间预算和语义依赖在候选组装时独立处理。
_STOP_WORDS = set("the and with this that they them their for from about when what where then there would "
                  "could should want don't was were are has had have she her his him you your just into like "
                  "how why did not does but now really get think know been very some being will all can "
                  "don won isn didn even look much make again never thought gonna myself".split())


def _topic_words(text: str) -> set[str]:
    return {w for w in _text_token_set(text) if (len(w) >= 3 or re.search(r"[\u4e00-\u9fff]", w))
            and w not in _STOP_WORDS}


def _same_chapter(left, right):
    # Older callers only supply a title. Do not infer identity from matching
    # titles once the transcript provides distinct chapter intervals.
    if "chapter_id" in left or "chapter_id" in right:
        return ("chapter_id" in left and "chapter_id" in right
                and left["chapter_id"] == right["chapter_id"])
    return left.get("chapter") == right.get("chapter")


def _nearby_setup(rows, previous, current):
    start = previous["indices"][-1] + 1
    end = current["indices"][0]
    gap = current["start"] - previous["end"]
    # Compare source intervals before either adjacency shortcut. Two different
    # chapters can have the same heading, or have no heading at all.
    if not _same_chapter(previous, current):
        return False
    if start == end:
        return 0 <= gap <= 8
    # Bridge only a short gap made entirely of non-speech. These rows stay
    # outside both KEEP intervals and never count towards the speech budget.
    return (0 <= gap <= 2
            and all(previous["end"] <= r["start"] < r["end"] <= current["start"]
                    and not _is_lexical(r["text"]) for r in rows[start:end]))


def _story_units(
    rows: list[dict[str, Any]], graph: dict[str, Any], words: list[dict[str, Any]],
    research: dict[str, Any], goal: str | None, *, breaks=None, budget=None,
) -> list[dict[str, Any]]:
    """以完整话轮和句子为最小单元，将问答、指代、限定和结果与必要的前文绑定。"""
    word_spans = [(p0.parse_rational(w["start"]), p0.parse_rational(w["end"])) for w in words]
    edges = {t for r in rows for t in (r["start"], r["end"])}
    unsafe = set()
    # 同步扫描，词边界证据不因转录句子的标点而失效。
    starts = iter(sorted(word_spans))
    pending = next(starts, None)
    max_end = Fraction(0)
    for t in sorted(edges):
        while pending and pending[0] < t:
            max_end = max(max_end, pending[1])
            pending = next(starts, None)
        if t < max_end:
            unsafe.add(t)

    qa_answers = {p["answer_index"] for p in graph["qa_pairs"]}
    paused = {a: b for a, b in _short_pause_links(rows, research).items()
              if b in qa_answers or _needs_reply(_speech(rows[a]))
              or (_qualifies(_speech(rows[b])) and not _is_question(_speech(rows[b])))}
    marked_turns = sum(r["text"].startswith(">>") for r in rows) >= 2
    # Explicit chapter marks can override a leading pronoun heuristic only.
    # Never detach answers, qualifications, overlapping words or unfinished sentences.
    boundaries = set()
    for raw in breaks or ():
        if type(raw) not in (float, int) or not math.isfinite(raw) or raw <= 0:
            raise PlanDraftError("INVALID_TURN_BREAK: 请填写新话轮在原片中的起始秒数。")
        at = Fraction(str(raw))
        matches = [i for i, r in enumerate(rows) if r["start"] == at]
        if len(matches) != 1 or matches[0] == 0:
            raise PlanDraftError(f"INVALID_TURN_BREAK: 原片 {raw:g} 秒不是唯一的新话轮起点。")
        i = matches[0]
        prev, row = rows[i-1], rows[i]
        if (not _turn_break(prev, row) or not _is_lexical(prev["text"]) or not _is_lexical(row["text"])
                or prev["end"] > at or prev["end"] in unsafe or at in unsafe or i in qa_answers
                or _is_question(_speech(prev)) or _needs_reply(_speech(prev))
                or not _SENTENCE_END.search(prev["text"]) or _qualifies(_speech(row))
                or CAUSAL_RESULT_START_REGEX.search(_speech(row))
                or ANSWER_CONTINUATION_START_REGEX.search(_speech(row))):
            raise PlanDraftError(f"INVALID_TURN_BREAK: 原片 {raw:g} 秒会切开话轮、词语或有关联的问答。")
        boundaries.add(i)
    groups: list[list[int]] = []
    for i, row in enumerate(rows):
        if not _is_lexical(row["text"]):
            continue
        text = _speech(row)
        if groups and i == groups[-1][-1] + 1:
            prev = rows[i-1]
            gap = row["start"] - prev["end"]
            prev_text = _speech(prev)
            linked = (
                gap < 0 or prev["end"] in unsafe or row["start"] in unsafe or _joins_sentence(prev, row)
                or (gap <= 8 and (i in qa_answers or _needs_reply(prev_text)
                    or (_is_question(prev_text) and _is_question(text))
                    or _qualifies(text) or (i not in boundaries and _contextual_lead(text))))
                or (marked_turns and not _turn_break(prev, row)
                    and prev["end"] - rows[groups[-1][0]]["start"] < 60)
            )
            if linked:
                groups[-1].append(i)
                continue
        groups.append([i])

    chapters = story_focus.chapters(research)
    units = []
    for indices in groups:
        # 话轮末尾可能另起了一句悬空提问。仅剔除该完整问句，不能连整段论证一起抛弃。
        while len(indices) > 1 and indices[-1] not in paused and (TRAILING_INCOMPLETE_REGEX.search(_speech(rows[indices[-1]]))
                                    or _needs_reply(_speech(rows[indices[-1]]))):
            if _joins_sentence(rows[indices[-2]], rows[indices[-1]]):
                break
            indices = indices[:-1]
        left, right = rows[indices[0]]["start"], max(rows[i]["end"] for i in indices)
        if (left in unsafe or right in unsafe or (indices[-1] not in paused and (
                TRAILING_INCOMPLETE_REGEX.search(_speech(rows[indices[-1]])) or _needs_reply(_speech(rows[indices[-1]]))))):
            continue
        midpoint = float((left + right) / 2)
        chapter_id, chapter = next(
            ((idx, str(ch.get("title") or ch.get("summary") or "")) for idx, ch in enumerate(chapters)
             if isinstance(ch, dict) and float(ch.get("start", 0)) <= midpoint < float(ch.get("end", 0))),
            (None, ""),
        )
        txt = " ".join(_speech(rows[i]) for i in indices)
        attribution = {i: _infer_row_attribution(rows[i], graph["primary_guest_speaker"]) for i in indices}
        roles = set(attribution.values())
        # Keep the full delivery intact, but never cite an editorial inference
        # as spoken evidence or match a phrase across an intervening narration.
        spoken = " ".join(_speech(rows[i]) if attribution[i] != "editorial_inference" else "。"
                          for i in indices)
        def edge_excerpt(idx, head):
            if attribution[idx] == "editorial_inference":
                return None
            row = rows[idx]
            text = _speech(row)
            return {"start": float(row["start"]), "end": float(row["end"]),
                    "excerpt": text[:120] if head else text[-120:], "truncated": len(text) > 120}

        units.append({
            "indices": indices, "start": left, "end": right, "duration": float(right - left),
            "speech_duration": _speech_duration([rows[i] for i in indices]),
            "chapter_id": chapter_id, "chapter": chapter, "text": txt, "spoken_text": spoken,
            "head": edge_excerpt(indices[0], True), "tail": edge_excerpt(indices[-1], False),
            "terms": _topic_words(spoken + " " + chapter),
            "question": _is_question(spoken), "turn": bool(TURNING_REGEX.search(spoken) or PIVOT_REGEX.search(spoken)),
            "qualifier": any(_qualifies(_speech(rows[i])) for i in indices if attribution[i] != "editorial_inference"),
            "causal": bool(CAUSAL_REGEX.search(spoken)), "conclusion": bool(CONCLUSION_REGEX.search(spoken)),
            "guest": "interviewee_quote" in roles, "editorial": roles == {"editorial_inference"},
            "contextual_open": _contextual_lead(txt) or bool(re.search(
                r"^(?:what|when|how|why|was|did|can|could|do)\b[^!.]{0,105}(?:\bthat (?:particular|time|one|day|feeling)\b|"
                r"\bthe (?:situation|moment|second one|other one)\b)|^(?:那次|那段|这件事|刚才说的)", txt[:120], re.I)),
        })

    # A pause is a separate source gap. If one side cannot be kept intact
    # (e.g. the reply ends mid-word), neither side is an independent choice.
    if paused:
        owners = {j: i for i, u in enumerate(units) for j in u["indices"]}
        unusable = set()
        for a, b in paused.items():
            if a not in owners or b not in owners:
                unusable.update(owners[k] for k in (a, b) if k in owners)
            else:
                units[owners[a]]["requires_next"] = True
                units[owners[b]]["requires_previous"] = True
        for i in range(len(units)):
            if units[i].get("requires_previous") and i-1 in unusable:
                unusable.add(i)
        for i in reversed(range(len(units))):
            if units[i].get("requires_next") and i+1 in unusable:
                unusable.add(i)
        units = [u for i, u in enumerate(units) if i not in unusable]
    if len(units) < 2:
        raise PlanDraftError("NARRATIVE_INSUFFICIENT_MATERIAL: 不足两个可独立编排的完整原声单元，请补充带时间轴的访谈。")
    terms = [_topic_words(goal or ""), _topic_words(str((research.get("analysis") or {}).get("overview", "")))]
    direct = [_topic_words(u["spoken_text"]) for u in units]
    # Retain chapter pacing for near-complete cuts. For longer material a
    # repeated chapter title should not pull unrelated turns into the edit.
    context = (direct if budget and sum(u["duration"] for u in units) >= 1.6 * budget
               else [u["terms"] for u in units])
    repeated = Counter(w for words_in_turn in context for w in words_in_turn)
    for i, u in enumerate(units):
        # A marked follow-up may refer to the event in the preceding turn.
        # Respect explicit chapter changes and gaps in usable source material.
        first = u["indices"][0]
        u["break_before"] = first in boundaries
        u["needs_setup"] = bool(u.get("requires_previous") or (i and u["contextual_open"]
                                and first not in boundaries and _nearby_setup(rows, units[i-1], u)))
        echo = sum(1 / repeated[w] for w in sorted(context[i] & context[-1])) if i != len(units)-1 else 0
        recurring = sum(1 for w in context[i] if 2 <= repeated[w] <= max(3, len(units)//3))
        u["query_value"] = min(5, len(terms[0] & direct[i])) * 3
        relevance = u["query_value"] + min(5, len(terms[1] & context[i]))
        u["relevance"] = min(8, echo * 8) + min(4, recurring) * 0.5 + relevance
        u["has_answer"] = any(j in qa_answers for j in u["indices"])
        u["housekeeping"] = story_focus.housekeeping(u["spoken_text"])
        u["callback"] = story_focus.callback_start(u["spoken_text"])
        u["closing_value"] = (9 * u["conclusion"] + 7 * (i == len(units)-1) + u["guest"]
                              - 20 * u["housekeeping"] - 9 * u["editorial"])
    return units


def _anchor_units(rows, units, anchors):
    """Bind a director's source-time marks to complete speech groups before duration optimisation."""
    selected = {}
    for raw in anchors or ():
        if isinstance(raw, bool) or not isinstance(raw, (float, int)) or not math.isfinite(raw) or raw < 0:
            raise PlanDraftError("INVALID_ANCHOR: 关键发言需填写原片内非负秒数。")
        at = Fraction(str(raw))
        matches = [i for i, u in enumerate(units) if any(
            rows[j]["start"] <= at < rows[j]["end"] for j in u["indices"])]
        if len(matches) != 1:
            raise PlanDraftError(f"INVALID_ANCHOR: 原片 {raw:g} 秒没有唯一完整的对白，请避开音乐、停顿和未完成的发言。")
        selected.setdefault(matches[0], []).append(raw)
    return selected


def _can_lead(unit, first_line):
    return (not unit["contextual_open"] and not unit["needs_setup"] and "follow_setup" not in unit
            and not unit["housekeeping"] and not unit["callback"] and not unit["editorial"]
            and unit["text"].strip().casefold() != first_line)


def _marked_scope(units, marks, target):
    """Preserve source marks and their setup, without treating a default budget as a user target."""
    required = dict.fromkeys(marks)
    for i in marks:
        required.update(dict.fromkeys(story_focus.bundle(units, i)))
    if target is None or not required:
        return tuple(required), False
    lower, upper = _duration_window(target)
    if float(sum(units[i]["speech_duration"] for i in required)) < lower:
        return tuple(required), False
    if len(required) == 1:
        # Preserve the hard stop for a single marked unit that fills the entire cut.
        return tuple(required), units[next(iter(required))]["duration"] >= target

    # Both versions must share an actual reordering. When no marked group can
    # lead B, try one adjoining statement before ruling the second version out.
    ordered = sorted(required)
    first_line = units[ordered[0]]["text"].strip().casefold()
    if (not any(units[i]["needs_setup"] for i in ordered)
            or any(_can_lead(units[i], first_line) for i in ordered[1:])):
        return tuple(required), True
    total = sum(units[i]["end"] - units[i]["start"] for i in ordered)
    for j, edge in ((ordered[-1] + 1, ordered[-1]), (ordered[0] - 1, ordered[0])):
        if not 0 <= j < len(units):
            continue
        extra = units[j]
        left, right = units[min(j, edge)], units[max(j, edge)]
        if (right["indices"][0] != left["indices"][-1] + 1 or right["start"] - left["end"] > 2
                or right["break_before"] or not _same_chapter(left, right) or extra["editorial"]
                or float(total + extra["end"] - extra["start"]) > upper
                or not _can_lead(extra, first_line) or right["contextual_open"]
                or re.match(r"^(?:hi|hello|welcome|thanks?|thank you|farewell|goodbye|bye)\b|"
                            r"^(?:你好|欢迎|谢谢|感谢|再见)", extra["text"], re.I)):
            continue
        required[j] = None
        break
    return tuple(required), True


def _plan_units(units: list[dict[str, Any]], target: float, *, alternative: bool,
                first_choice: tuple[int, ...] = (), required: tuple[int, ...] = (),
                marked_only: bool = False, passage: range | None = None, pinned: bool = False) -> tuple[int, ...]:
    """在目标时长内组合完整单元。保留相邻语境，并为另一版寻找可独立前置的问答或转折。"""
    # 每个时长桶分别保留连续和跳剪路径，避免逐句枚举所有子集。
    quantum = max(0.2, target / 250)
    lower, upper = _duration_window(target)
    long_form = len(units) >= 8 and sum(u["duration"] for u in units) >= 1.6 * target
    limit = upper if required else max(upper, sum(sorted(u["duration"] for u in units)[:2]))
    required_duration = float(sum(units[i]["end"] - units[i]["start"] for i in required))
    if required and required_duration > upper:
        raise PlanDraftError(f"ANCHOR_BUDGET: 关键发言连同完整语境至少需要 {required_duration:.1f} 秒，"
                             f"超出 {target:g} 秒目标的允许范围。请加长目标时长或减少标记。")
    paths = {(0, False, 0): (0.0, 0.0, ())}
    for i, u in enumerate(units):
        if passage is not None and i not in passage:
            continue
        next_paths = {}
        choices = (True,) if i in required else (False,) if marked_only else (True, False)
        base = (u["relevance"] + 2 * u["guest"] + 3 * u["has_answer"] + 2 * u["causal"]
                + 2 * u["turn"] + u["qualifier"] - 4 * u["editorial"] - 12 * u["housekeeping"])
        if alternative:
            base += 2 * u["turn"] + 2 * u["qualifier"] + 1.5 * (i not in first_choice)
        else:
            base += 2 * u["has_answer"] + u["causal"]
        value = (1 + base * 0.5) * math.sqrt(u["duration"] / 10)
        if long_form and u["duration"] < 8 and not (u["has_answer"] or u["qualifier"] or u["conclusion"]):
            value *= .5
        for (_, adjacent, _), (score, length, seq) in paths.items():
            if seq and adjacent:
                prev = units[seq[-1]]
                adjacent = (u.get("requires_previous") or (u["indices"][0] == prev["indices"][-1] + 1
                            and u["start"] - prev["end"] <= 2 and not u["break_before"] and _same_chapter(prev, u)))
            for take in choices:
                if (not take and seq and seq[-1] == i-1 and units[i-1].get("requires_next")):
                    continue
                if take and "follow_setup" in u and (not seq or seq[-1] != u["follow_setup"]):
                    continue
                if take and u["needs_setup"] and (not seq or seq[-1] != i-1):
                    continue
                duration = length + u["duration"] if take else length
                if duration > limit + 1e-8:
                    continue
                new_score, new_seq = score, seq
                if take:
                    bonus = (-7 if passage is not None else -3) if seq and not adjacent else 0
                    if not seq:
                        bonus += 2 * u["question"] - 8 * (u["contextual_open"] or u["callback"])
                        # The chronological cut needs actual scene setting, especially before
                        # a question containing a reference to an earlier time or event.
                        if not alternative:
                            bonus += max(0.0, 5 - i / 2) * (not u["contextual_open"])
                    if seq and not adjacent and (u["contextual_open"] or u["callback"]):
                        bonus -= 4
                    if seq and not adjacent and long_form and not (u["spoken"] & units[seq[-1]]["spoken"]):
                        bonus -= 2
                    new_score += value + bonus
                    new_seq = seq + (i,)
                key = (round(duration / quantum), take, min(2, len(new_seq)))
                if key not in next_paths or new_score > next_paths[key][0]:
                    next_paths[key] = (new_score, duration, new_seq)
        paths = next_paths

    candidates = []
    for score, length, seq in paths.values():
        if len(seq) < 2 or units[seq[-1]].get("requires_next"):
            continue
        motivated = True
        if alternative:
            # 前置一个有明确上下文的完整事件，不能把回答从问题中拆走。
            first_line = units[first_choice[0]]["text"].strip().casefold()

            def can_open(idx: int) -> bool:
                return _can_lead(units[idx], first_line)

            shared = sum(units[j]["duration"] for j in seq if j in first_choice)
            union = sum(units[j]["duration"] for j in sorted(set(seq) | set(first_choice)))
            independent = shared / union < .85 and can_open(seq[0])
            if pinned and required and required[0] in seq[1:] and can_open(required[0]):
                hooks = [required[0]]
            else:
                hooks = [idx for idx in seq[1:-1] or seq[1:] if can_open(idx)]
                # A different selection can already offer a real alternative.
                # Do not move an arbitrary sentence or a payoff for novelty.
                if independent:
                    hooks = [j for j in hooks if (units[j]["has_answer"] or units[j]["turn"])
                             and not units[j]["conclusion"]]
                elif not hooks and len(seq) > 2 and can_open(seq[-1]):
                    hooks = [seq[-1]]
            if hooks:
                def hook_value(j: int) -> float:
                    unit = units[j]
                    return (4 * unit["has_answer"] + 3 * unit["turn"] + 2 * unit["qualifier"]
                            + 5 * bool(re.search(r"\b(?:why|how)\b|为什么|为何|如何", unit["text"], re.I))
                            + unit["relevance"] + min(2, unit["duration"] / 10)
                            - 12 * unit["conclusion"])
                hook = max(hooks, key=hook_value)
                # Where there is enough material, prefer a different passage
                # over a rearrangement with no discernible editorial reason.
                motivated = bool(required or independent or units[hook]["turn"]
                                 or units[hook]["has_answer"] or units[hook]["matched"])
                score += 0.4 * hook_value(hook)
                # Move an event together with the follow-up questions that refer to it.
                start = seq.index(hook)
                end = start + 1
                while end < len(seq) and seq[end] == seq[end-1] + 1 and (
                        units[seq[end]]["needs_setup"] or (pinned and seq[end] in required
                        and story_focus.connected_followup(units[seq[end-1]], units[seq[end]]))):
                    end += 1
                seq = seq[start:end] + seq[:start] + seq[end:]
            if not hooks and not independent:
                continue
            # 资料充足时优先对照另一条证据链。短访谈允许整组问答重新编排。
            if shared / union >= 0.85:
                common = [j for j in seq if j in first_choice]
                if common == sorted(common):
                    continue
                score -= 4
        if required:
            length = float(sum(units[i]["end"] - units[i]["start"] for i in seq))
            if length > upper:
                continue
        delta = abs(length - target)
        score += units[seq[-1]]["closing_value"] - (20 + target / 2) * delta / target
        fits = lower <= length <= upper
        speech_fits = not required or float(sum(units[i]["speech_duration"] for i in seq)) >= lower
        relevant = not units[0].get("fragment_only") or any(units[i]["matched"] for i in seq)
        candidates.append((fits and speech_fits, fits, relevant, motivated, score, -delta, seq))
    if not candidates and required:
        raise PlanDraftError("ANCHOR_BUDGET: 关键发言和必要语境无法同时组成两个不同版本。请加长目标时长或调整关键发言。")
    if not candidates:
        raise PlanDraftError("NARRATIVE_INSUFFICIENT_MATERIAL: 完整问答或限定不能拆开，无法生成两套不同的叙事，请补充可独立使用的原声。")
    return max(candidates)[-1]


def _build_option(rows: list[dict[str, Any]], units: list[dict[str, Any]], indices: tuple[int, ...],
                  alternative: bool, goal: str | None) -> dict[str, Any]:
    selected = [units[i] for i in indices]
    first, last = selected[0], selected[-1]
    opening = first["text"]
    questions = [s.strip() for u in selected for s in re.split(r"(?<=[.!?。！？])\s*", u["text"])
                 if _is_question(s)]
    question = max(questions, key=lambda q: (bool(re.search(r"\bwhy\b|为何|为什么", q, re.I)),
                                            not _contextual_lead(q), len(q)), default=None)
    if question and not question.endswith(("?", "？")):
        question = f"如何理解这段追问「{question}」？"
    keeps = []
    for pos, u in enumerate(selected):
        rr = [rows[i] for i in u["indices"]]
        attrs = {_infer_row_attribution(r, None) for r in rr}
        speakers = {_speaker(r) for r in rr}
        if pos == 0:
            role = "以原声冷开场" if alternative and any(i < indices[0] for i in indices) else "提出核心问题" if u["question"] else "交代背景"
        elif pos == len(selected)-1:
            role = "以总结句收束" if u["conclusion"] else "以问答收束" if u["has_answer"] else "以原话收尾，核对是否回应主线"
        elif u["has_answer"]:
            role = "保留追问及回应"
        elif u["qualifier"]:
            role = "说明适用条件与例外"
        elif u["turn"]:
            role = "展开转折"
        elif u["causal"]:
            role = "解释原因与后果"
        else:
            role = "补充原访谈语境"
        topic = u["chapter"] or u["text"][:64]
        transition = ("回溯此前背景" if pos and u["start"] < selected[pos-1]["start"]
                      else "承接上一话轮" if pos and u["start"] == selected[pos-1]["end"]
                      else "转入另一原片时段" if pos else "开篇")
        keeps.append({
            "id": f"K{pos+1}", "in_sec": p0.format_rational(u["start"]), "out_sec": p0.format_rational(u["end"]),
            "attribution": next(iter(attrs)) if len(attrs) == 1 else "mixed_dialogue",
            "speaker_id": next(iter(speakers)) if len(speakers) == 1 else "MULTIPLE_SPEAKERS",
            "speaker_verified": len(speakers) == 1 and all(r["raw"].get("speaker_verified") is True for r in rr),
            "purpose": f"{role} · {topic}", "semantic_basis": f"{float(u['start']):g}–{float(u['end']):g}s · {u['text'][:180]}",
            "cut_why": f"{transition}，{role}。{topic}", "ending_excerpt": u["text"][-140:],
            "source_row_indices": [r["index"] for r in rr],
        })

    reverse = any(b < a for a, b in zip(indices, indices[1:]))
    return {
        "option_id": "OPT_B_TENSION_REORDER" if alternative else "OPT_A_CHRONO_ARC",
        "title": "方案 B · 先听后段原声，再回看前文" if reverse else "方案 B · 另一组原声切入" if alternative else "方案 A · 按原访谈顺序展开",
        "opening_hook": opening[:160],
        "narrative_thesis": f"从「{opening[:64]}」切入，{'回溯前因后' if reverse else '沿原访谈顺序'}以「{last['text'][-90:]}」收束。",
        "story": {"one_big_question": goal or question or f"如何理解「{opening[:72]}」？",
                  "one_big_answer": last["text"], "basis": "TRANSCRIPT_ONLY_EDITORIAL_PROPOSAL"},
        "keeps": keeps,
        **_complement(rows, keeps, alternative, rows[0]["start"], max(r["end"] for r in rows)),
    }


def suggest_dual_structural_options(
    research: dict[str, Any], *, target_duration_sec: float | None = None, max_narration_ratio: float = 0.35,
    goal: str | None = None, source_words: list[dict[str, Any]] | None = None,
    anchor_seconds: list[float] | None = None, break_before_seconds: list[float] | None = None,
) -> dict[str, Any]:
    """在完整语句、话轮和时长约束内提出两种编排，保留证据和不确定性。"""
    rows = _normalize_transcript_rows(research)
    if sum(_is_lexical(r["text"]) for r in rows) < 4:
        raise PlanDraftError("NARRATIVE_TOO_SHORT_FOR_DUAL_SUGGEST: 不足 4 条带时间轴的有效发言，无法建立双方案。")
    target = _target(target_duration_sec)
    graph = build_deep_narrative_graph(research)
    words = _lexical_words(research, source_words)
    # The desktop's default project title should never bias retrieval.
    query = None if goal == "访谈剪辑" else goal
    budget = target or min(210.0, _available_seconds(rows))
    units = _story_units(rows, graph, words, research, query, breaks=break_before_seconds, budget=budget)
    marks = _anchor_units(rows, units, anchor_seconds)
    required, marked_only = _marked_scope(units, marks, target)
    if target is None and required:
        # A setup and its follow-up may be two groups but only one possible
        # opening. Allow room for a different lead without relaxing a user limit.
        ordered = sorted(required)
        first = ordered[0]
        opening = units[first]["text"].strip().casefold()
        minimum = sum(units[i]["end"] - units[i]["start"] for i in ordered)
        if not any(_can_lead(units[i], opening) for i in ordered[1:]):
            extra = (u["end"] - u["start"] for i, u in enumerate(units)
                     if i not in required and (
                         (i > first and _can_lead(u, opening))
                         or (i < first and not u["contextual_open"]
                             and _can_lead(units[first], u["text"].strip().casefold()))))
            minimum += min(extra, default=Fraction(0))
        budget = max(budget, float(minimum))
    topics = story_focus.discover(units, budget, _topic_words) if not query and not marks else []
    unranked = units
    if topics and topics[0]["suggested"]:
        query = topics[0]["phrase"]
        units = [dict(u) for u in unranked]
    focus = story_focus.rank(units, query, budget, _topic_words, pinned=bool(marks))

    def arrange(core, only, passage=None):
        first = _plan_units(units, budget, alternative=False, required=core, marked_only=only, passage=passage)
        try:
            other = _plan_units(units, budget, alternative=True, first_choice=first, required=core,
                                marked_only=only, passage=passage, pinned=bool(marks))
        except PlanDraftError:
            if not focus or not core or marks:
                raise
            # Preserve the intact chronological explanation even if the
            # contrasting edit needs a different entry point.
            other = _plan_units(units, budget, alternative=True, first_choice=first, passage=passage)
        return first, other

    low, high = _duration_window(budget)
    def on_target(seq):
        elapsed = float(sum(units[j]["end"] - units[j]["start"] for j in seq))
        spoken = float(sum(units[j]["speech_duration"] for j in seq))
        return low <= elapsed <= high and spoken >= low

    local = None
    if topics and query:
        # Try another supported subject if the top one cannot supply enough
        # complete, distinct speech. Reset all soft links between attempts.
        first_attempt = units, query, focus
        for n, topic in enumerate(topics):
            if not topic["eligible"]:
                continue
            if n:
                units = [dict(u) for u in unranked]
                query = topic["phrase"]
                focus = story_focus.rank(units, query, budget, _topic_words)
            passage = story_focus.passage(units, topic, budget)
            terms = _topic_words(query)
            for core in (tuple(i for i in focus if i in passage), ()):
                try:
                    pair = arrange(core, False, passage)
                except PlanDraftError:
                    continue
                if all(on_target(s) and any(terms <= units[i]["spoken"] for i in s) for s in pair):
                    local = pair
                    break
                if not core:
                    break
            if local:
                topics[0]["suggested"] = False
                topic["suggested"] = True
                break
        if not local:
            units, query, focus = first_attempt
    if local:
        a,b = local
    elif focus:
        # A partial topic match is not an operator instruction. Abandon the
        # soft constraint when the context cannot yield two legal proposals.
        try:
            enough = sum(units[i]["speech_duration"] for i in focus) >= _duration_window(budget)[0]
            a, b = arrange(focus, len(focus) >= 2 and enough)
        except PlanDraftError:
            a, b = arrange((), False)
        else:
            if target is not None:
                if not all(on_target(seq) for seq in (a, b)):
                    try:
                        fallback = arrange((), False)
                    except PlanDraftError:
                        pass
                    else:
                        if sum(map(on_target, fallback)) > sum(map(on_target, (a, b))):
                            a, b = fallback
    else:
        a, b = arrange(required, marked_only)
    opt_a = _build_option(rows, units, a, False, goal)
    opt_b = _build_option(rows, units, b, True, goal)
    doc = build_dual_structural_options(
        research, opt_a, opt_b, recommended_option_id=opt_a["option_id"],
        recommendation_reason="待比较两种编排的语义风险与时长。", max_narration_ratio=max_narration_ratio,
    )
    _compare_options(research, doc, target, source_words=source_words)
    goal_terms = _topic_words(query or "")
    doc["topic_check"] = {
        "goal": goal, "anchor_seconds": list(dict.fromkeys(anchor_seconds or [])),
        "needs_topic_review": True, "automatic_translation": False, "options": {},
    }
    if topics:
        doc["topic_check"]["suggestions"] = topics
        doc["topic_check"]["auto_focus"] = query
        doc["topic_check"]["single_passage"] = bool(local)
    elif goal_terms and not marks and not any(u["matched"] for u in units):
        # A cross-language title is not silently replaced with a different
        # goal. Offer actual source phrases only as a manual search aid.
        alternatives = story_focus.discover(units, budget, _topic_words)
        if alternatives:
            doc["topic_check"]["suggestions"] = [dict(t, suggested=False) for t in alternatives]
    if break_before_seconds:
        doc["topic_check"]["break_before_seconds"] = list(dict.fromkeys(break_before_seconds))
    for opt, indices in zip(doc["options"], (a, b)):
        checks = []
        for idx, times in marks.items():
            keep = opt["keeps"][indices.index(idx)]
            checks.append({"at": times, "keep_id": keep["id"], "source_start": keep["in_sec"],
                           "source_end": keep["out_sec"], "excerpt": units[idx]["text"][:200]})
        doc["topic_check"]["options"][opt["option_id"]] = {
            **story_focus.evidence(units, indices, goal_terms), "anchors": checks}
    doc["auto_structure"] = {"version": 1, "timeline_sha256": {
        opt["option_id"]: _geometry_digest(opt) for opt in doc["options"]
    }}
    _recommend_automatic(doc, budget)
    return doc


def _recommend_automatic(doc: dict[str, Any], budget: float) -> None:
    audits = doc["coherence_audits"]
    fit = doc["option_comparison"]["duration_fit"]
    def risk(oid: str) -> tuple[int, int, int, float]:
        return (audits[oid]["fail_count"], int(fit[oid]["status"] not in {"ON_TARGET", "UNSPECIFIED"}),
                audits[oid]["warn_count"], abs(fit[oid]["actual_sec"] - budget))
    aid, bid = (o["option_id"] for o in doc["options"])
    choice = min((aid, bid), key=risk)
    doc["recommended_option_id"] = choice
    left, right = risk(aid), risk(bid)
    basis = ("两版风险及目标时长偏差相同，优先保留原片顺序。" if left == right else
             "两版风险相同，优先贴近目标时长。" if left[:3] == right[:3] else
             "优先满足目标时长。" if left[0] == right[0] and left[1] != right[1] else
             "优先保留连贯性风险较少的版本。")
    doc["recommendation_reason"] = (
        f"A 版 {fit[aid]['actual_sec']:g} 秒，{left[0]} 项错误、{left[2]} 项提醒。"
        f"B 版 {fit[bid]['actual_sec']:g} 秒，{right[0]} 项错误、{right[2]} 项提醒。{basis}"
        f"建议先复听{'A' if choice == aid else 'B'}版，核对转场和说话人。"
    )
