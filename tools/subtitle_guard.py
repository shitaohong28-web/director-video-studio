"""确定性字幕可读性审计与智能断行卫士（N69）。

严格离线、纯文本与时间轴计算：不调用任何媒体解码器或外部模型；
审计结论仅代表文本、时长与版面参数边界，真实观感与口型同步仍归 HUMAN_REQUIRED。
"""
from __future__ import annotations

from fractions import Fraction
import math
from pathlib import Path
import re
from typing import Any
import unicodedata

import video_workflow as p0


CJK_BREAK_PUNCT = set("，。！？；：、）】》」』,.;:!?")
TRAILING_TRUNCATION_CHARS = set("的了着和与及或但而就并把被让向给在从对为因为所以但是虽然如果")
BILINGUAL_SUFFIX_RE = re.compile(r"[_-](ZH|EN|CN|JP|KR|TOP|BOTTOM|PRIMARY|SECONDARY)$", re.IGNORECASE)
SAFE_ZONE_DEFAULTS = {"bottom_margin_min": 0.04, "bottom_margin_max": 0.25, "face_zone_y_range": (0.15, 0.72)}


def _subtitle_lane(item: dict[str, Any], sid: str) -> str:
    """区分并行字幕泳道（如双语 _ZH/_EN 或不同 style/lang），避免双语并行误判同轨重叠。"""
    for key in ("lane", "lang", "language", "style"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().upper()
    m = BILINGUAL_SUFFIX_RE.search(sid)
    if m:
        return m.group(1).upper()
    return "DEFAULT"


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _is_truncated_trailing(text: str) -> bool:
    s = re.sub(r"\s+", "", str(text or ""))
    if len(s) < 3:
        return False
    # 未闭合中文/英文成对引号或括号
    for left, right in (("“", "”"), ("「", "」"), ("（", "）"), ("(", ")")):
        if s.count(left) > s.count(right):
            return True
    if _has_cjk(s) and s[-1] in TRAILING_TRUNCATION_CHARS and s[-1] not in CJK_BREAK_PUNCT:
        return True
    return False


def display_units(line: str) -> float:
    """估算单行视觉宽度：全角/中文计 1.0，半角英文/数字计 0.55。"""
    total = 0.0
    for ch in line:
        if ch == "\n":
            continue
        ea = unicodedata.east_asian_width(ch)
        total += 1.0 if ea in {"W", "F"} else 0.55
    return round(total, 3)


def effective_char_count(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def reflow_subtitle_text(
    text: str,
    *,
    max_units_per_line: float = 18.0,
    max_lines: int = 2,
) -> dict[str, Any]:
    """中文标点优先 + 英文单词不拆词的确定性无损断行器。"""
    cleaned = re.sub(r"[ \t]*\r?\n[ \t]*", " ", str(text or "")).strip()
    if not cleaned:
        return {"text": "", "lines": [], "line_count": 0, "exceeds_max_lines": False}
    if display_units(cleaned) <= max_units_per_line:
        return {"text": cleaned, "lines": [cleaned], "line_count": 1, "exceeds_max_lines": 1 > max_lines}

    # 按英文连续词块（含下划线标识符）或单个 CJK/符号切分 token，确保不拆断英文单词/标识符
    tokens = re.findall(r"[A-Za-z0-9_]+(?:['’.-][A-Za-z0-9_]+)*|\s+|.", cleaned)
    lines: list[str] = []
    buf: list[str] = []
    cur_units = 0.0

    def flush_buf() -> None:
        nonlocal buf, cur_units
        line = "".join(buf).strip()
        if line:
            lines.append(line)
        buf = []
        cur_units = 0.0

    for tok in tokens:
        if not buf and tok.isspace():
            continue
        tok_units = display_units(tok)
        if buf and cur_units + tok_units > max_units_per_line:
            # 优先回溯寻找最近一个标点作为自然断点
            split_idx = None
            for idx in range(len(buf) - 1, -1, -1):
                if buf[idx] and buf[idx][-1] in CJK_BREAK_PUNCT:
                    split_idx = idx + 1
                    break
            if split_idx is not None and split_idx < len(buf) and display_units("".join(buf[:split_idx]).strip()) >= max_units_per_line * 0.4:
                left = "".join(buf[:split_idx]).strip()
                rest = "".join(buf[split_idx:]).lstrip()
                if left:
                    lines.append(left)
                buf = [rest] if rest else []
                cur_units = display_units(rest)
            else:
                flush_buf()
            if not buf and tok.isspace():
                continue
        buf.append(tok)
        cur_units += tok_units
    flush_buf()

    # A greedy break can orphan a closing quote or overfill the second line
    # after a comma. Only repair a broken two-line layout; never elide text.
    opening = "（【《「『“‘([«"
    closing = CJK_BREAK_PUNCT | set("…—”’)]»）】》」』")
    if max_lines == 2 and len(cleaned) <= 256 and (
        len(lines) > 2 or any(display_units(s) > max_units_per_line for s in lines)
        or any(s[-1] in opening for s in lines[:-1])
        or any(not any(ch.isalnum() for ch in s) or s[0] in closing for s in lines[1:])
    ):
        options = []
        for i in range(1, len(cleaned)):
            if not (cleaned[i-1].isspace() or _has_cjk(cleaned[i-1:i+1])):
                continue
            a, b = cleaned[:i].rstrip(), cleaned[i:].lstrip()
            if not a or not b or a[-1] in opening or b[0] in closing:
                continue
            if not all(any(ch.isalnum() for ch in s) for s in (a, b)):
                continue
            left, right = display_units(a), display_units(b)
            if max(left, right) <= max_units_per_line:
                options.append((a[-1] not in CJK_BREAK_PUNCT, abs(left-right), i, a, b))
        if options:
            lines = list(min(options)[-2:])

    result_text = "\n".join(lines)
    return {
        "text": result_text,
        "lines": lines,
        "line_count": len(lines),
        "exceeds_max_lines": len(lines) > max_lines,
    }


def _program_cut_points_and_duration(plan: dict[str, Any]) -> tuple[list[Fraction], Fraction]:
    keeps = p0.active_keep_segments(plan)
    cuts: list[Fraction] = []
    total = Fraction(0)
    previous = None
    for idx, seg in enumerate(keeps):
        spec = seg.get("spec") or {}
        if "in_sec" not in spec or "out_sec" not in spec:
            continue
        p_in = p0.parse_rational(seg.get("program_in_sec", total))
        start = p0.parse_rational(spec["in_sec"])
        end = p0.parse_rational(spec["out_sec"])
        dur = p0.parse_rational(seg.get("target_sec", end - start))
        p_end = p_in + dur
        if idx > 0 and previous != (start, p_in, seg.get("source")):
            cuts.append(p_in)
        previous = (end, p_end, seg.get("source"))
        total = max(total, p_end)
    return cuts, total


def _audit_track(
    items: list[dict[str, Any]],
    *,
    track_name: str,
    is_entity_track: bool,
    cut_points: list[Fraction],
    program_duration: Fraction,
    max_lines: int,
    max_units_per_line: float,
    max_cps: float,
    min_duration_sec: float,
    fps: float = 24.0,
    min_flash_frames: int = 4,
    face_boxes: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    # 按并行泳道（例如双语 _ZH/_EN 或不同 style）分开检查同轨重叠，消除双语并行误报
    lane_intervals: dict[str, list[tuple[Fraction, Fraction, str, str]]] = {}
    tol = Fraction(1, 1000)
    flash_sec = (float(min_flash_frames) / float(fps)) if fps and fps > 0 else 0.16

    for idx, item in enumerate(items):
        sid = str(item.get("id") or f"{track_name}_{idx + 1}")
        raw_text = item.get("text", "")
        if not isinstance(raw_text, str) or not raw_text.strip():
            errors.append({"track": track_name, "id": sid, "code": "SUBTITLE_EMPTY_TEXT", "detail": "字幕文本为空"})
            continue
        if is_entity_track and any(ch in raw_text for ch in ("{", "}", "\\")):
            errors.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_ASS_CONTROL_IN_ENTITY",
                "detail": "纯文本 SUBTITLE 实体禁止包含 ASS 控制符 ({, }, \\)",
            })
        try:
            start = p0.parse_rational(item.get("start"))
            end = p0.parse_rational(item.get("end"))
        except (TypeError, ValueError, ZeroDivisionError):
            errors.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_INVALID_RANGE",
                "detail": f"非法起止时间 start={item.get('start')!r}, end={item.get('end')!r}",
            })
            continue
        if start < 0 or end <= start:
            errors.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_INVALID_RANGE",
                "detail": f"起止时间倒挂或为负: {float(start):.3f}..{float(end):.3f}",
            })
            continue
        if program_duration > 0 and end > program_duration + tol:
            errors.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_OUT_OF_PROGRAM_RANGE",
                "detail": f"字幕结束 {float(end):.3f}s 超出节目总时长 {float(program_duration):.3f}s",
            })

        lane = _subtitle_lane(item, sid)
        norm_text = re.sub(r"\s+", "", raw_text)
        lane_intervals.setdefault(lane, []).append((start, end, sid, norm_text))
        dur_sec = float(end - start)
        if dur_sec < flash_sec - 1e-6:
            warnings.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_FLASH_FRAME",
                "detail": f"闪现字幕：持续 {dur_sec:.3f}s（少于 {min_flash_frames} 帧 @ {fps:.2f}fps）",
            })
        elif dur_sec < min_duration_sec:
            warnings.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_TOO_SHORT",
                "detail": f"显示时长 {dur_sec:.3f}s 短于最小可读时长 {min_duration_sec:.2f}s",
            })

        if _is_truncated_trailing(raw_text):
            warnings.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_TRUNCATED_TRAILING",
                "detail": f"字幕末尾疑似截断或引号未闭合：{raw_text[-8:]!r}",
            })

        # 安全区与人脸区域碰撞检查（当提供位置或人脸框声明时）
        y_pos = item.get("y_fraction", item.get("y"))
        margin_v_frac = item.get("margin_v_fraction")
        if isinstance(margin_v_frac, (int, float)) and margin_v_frac < SAFE_ZONE_DEFAULTS["bottom_margin_min"]:
            warnings.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_SAFE_ZONE_COLLISION",
                "detail": f"底边距占比 {margin_v_frac:.3f} 小于安全区下限 {SAFE_ZONE_DEFAULTS['bottom_margin_min']:.2f}",
            })
        if isinstance(y_pos, (int, float)) and 0.0 <= float(y_pos) <= 1.0:
            fy0, fy1 = SAFE_ZONE_DEFAULTS["face_zone_y_range"]
            hit_face = False
            if face_boxes:
                for box in face_boxes:
                    if not isinstance(box, dict):
                        continue
                    by0 = float(box.get("y0", box.get("top", fy0)))
                    by1 = float(box.get("y1", box.get("bottom", fy1)))
                    t0 = box.get("start")
                    t1 = box.get("end")
                    time_overlap = True
                    if t0 is not None and t1 is not None:
                        time_overlap = float(start) < float(t1) and float(end) > float(t0)
                    if time_overlap and by0 <= float(y_pos) <= by1:
                        hit_face = True
                        break
            elif fy0 <= float(y_pos) <= fy1:
                hit_face = True
            if hit_face:
                warnings.append({
                    "track": track_name, "id": sid, "code": "SUBTITLE_SAFE_ZONE_COLLISION",
                    "detail": f"字幕纵向位置 y={float(y_pos):.2f} 落入人物面部/视觉主区，存在遮脸风险",
                })

        lines = raw_text.splitlines()
        if len(lines) > max_lines:
            warnings.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_LINE_COUNT_EXCEEDED",
                "detail": f"共 {len(lines)} 行，超过上限 {max_lines} 行",
            })
        max_w = max((display_units(ln) for ln in lines), default=0.0)
        if max_w > max_units_per_line:
            suggestion = reflow_subtitle_text(raw_text, max_units_per_line=max_units_per_line, max_lines=max_lines)
            warnings.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_LINE_WIDTH_EXCEEDED",
                "detail": f"单行视觉宽度 {max_w:.1f} 超过上限 {max_units_per_line:.1f}",
                "suggested_text": suggestion["text"],
            })
        cps = effective_char_count(raw_text) / dur_sec if dur_sec > 0 else float("inf")
        if cps > max_cps:
            warnings.append({
                "track": track_name, "id": sid, "code": "SUBTITLE_CPS_EXCEEDED",
                "detail": f"阅读速度 {cps:.1f} 字/秒 超过上限 {max_cps:.1f} 字/秒",
            })
        for cut in cut_points:
            if start < cut - tol and end > cut + tol:
                warnings.append({
                    "track": track_name, "id": sid, "code": "SUBTITLE_CROSSES_CUT_BOUNDARY",
                    "detail": f"字幕 [{float(start):.3f}..{float(end):.3f}] 跨越剪口 {float(cut):.3f}s，需人工确认断句衔接",
                })

    # 按泳道检测同轨重叠与相邻重复文本
    for lane, rows in sorted(lane_intervals.items()):
        ordered = sorted(rows, key=lambda row: (row[0], row[1]))
        for (s1, e1, id1, t1), (s2, e2, id2, t2) in zip(ordered, ordered[1:]):
            if s2 < e1 - tol:
                overlap = float(min(e1, e2) - s2)
                warnings.append({
                    "track": track_name,
                    "lane": lane,
                    "id": f"{id1}<->{id2}",
                    "code": "SUBTITLE_OVERLAP",
                    "detail": f"同泳道({lane})字幕 {id1} 与 {id2} 重叠 {overlap:.3f}s",
                })
            if t1 and t1 == t2 and float(s2 - e1) <= 0.5:
                warnings.append({
                    "track": track_name,
                    "lane": lane,
                    "id": f"{id1}->{id2}",
                    "code": "SUBTITLE_DUPLICATE_ADJACENT",
                    "detail": f"相邻字幕 {id1} 与 {id2} 文本完全重复",
                })
    return errors, warnings


def _audit_subtitle_tracks(
    project: Path | None,
    plan: dict[str, Any],
    *,
    max_lines: int = 2,
    max_units_per_line: float = 20.0,
    max_cps: float = 18.0,
    min_duration_sec: float = 0.25,
    fps: float = 24.0,
    min_flash_frames: int = 4,
    face_boxes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """对 Plan 中的 SUBTITLE 实体和文件化 captions.ass 执行完整离线可读性与时间轴审计。"""
    cut_points, program_duration = _program_cut_points_and_duration(plan)
    all_errors: list[dict[str, Any]] = []
    all_warnings: list[dict[str, Any]] = []
    tracks_checked: list[str] = []

    entity_subs = [e for e in plan.get("entities", []) if isinstance(e, dict) and e.get("type") == "SUBTITLE"]
    if entity_subs:
        tracks_checked.append("entities:SUBTITLE")
        errs, warns = _audit_track(
            entity_subs,
            track_name="entities:SUBTITLE",
            is_entity_track=True,
            cut_points=cut_points,
            program_duration=program_duration,
            max_lines=max_lines,
            max_units_per_line=max_units_per_line,
            max_cps=max_cps,
            min_duration_sec=min_duration_sec,
            fps=fps,
            min_flash_frames=min_flash_frames,
            face_boxes=face_boxes,
        )
        all_errors.extend(errs)
        all_warnings.extend(warns)

    captions = (plan.get("tracks") or {}).get("captions")
    if project is not None and isinstance(captions, dict) and captions.get("source"):
        try:
            import chunk_cache

            doc = chunk_cache.subtitle_document(project, plan)
            events = doc.get("events", [])
            if events:
                ass_only = [row for row in events if not row.get("entity_id")]
                if ass_only:
                    tracks_checked.append("tracks:captions")
                    ass_items = []
                    for idx, row in enumerate(ass_only):
                        fields = row.get("fields")
                        style = ""
                        if isinstance(fields, list) and len(fields) >= 10:
                            style = str(fields[3]).strip()
                            raw_txt = str(fields[9])
                        else:
                            raw_txt = str(row.get("text", ""))
                        visible_txt = re.sub(r"\{[^}]*\}", "", raw_txt).replace("\\N", "\n").replace("\\n", "\n")
                        ass_items.append({
                            "id": f"ASS_{idx + 1}",
                            "style": style or None,
                            "start": row.get("_exact_start", row.get("start")),
                            "end": row.get("_exact_end", row.get("end")),
                            "text": visible_txt,
                        })
                    errs, warns = _audit_track(
                        ass_items,
                        track_name="tracks:captions",
                        is_entity_track=False,
                        cut_points=cut_points,
                        program_duration=program_duration,
                        max_lines=max_lines,
                        max_units_per_line=max_units_per_line,
                        max_cps=max_cps,
                        min_duration_sec=min_duration_sec,
                        fps=fps,
                        min_flash_frames=min_flash_frames,
                        face_boxes=face_boxes,
                    )
                    all_errors.extend(errs)
                    all_warnings.extend(warns)
        except Exception as exc:
            all_errors.append({
                "track": "tracks:captions",
                "id": "ASS_LOAD",
                "code": "SUBTITLE_FILE_UNREADABLE",
                "detail": str(exc),
            })

    return {
        "schema_version": 2,
        "scope": "TEXT_AND_TIMING_ONLY_PERCEPTION_HUMAN_REQUIRED",
        "tracks_checked": tracks_checked,
        "program_duration_sec": float(program_duration),
        "error_count": len(all_errors),
        "warning_count": len(all_warnings),
        "errors": all_errors,
        "warnings": all_warnings,
    }


def audit_subtitles(
    project: Path | None,
    plan: dict[str, Any],
    *,
    max_lines: int = 2,
    max_units_per_line: float = 20.0,
    max_cps: float = 18.0,
    min_duration_sec: float = 0.25,
    fps: float = 24.0,
    min_flash_frames: int = 4,
    face_boxes: list[dict[str, Any]] | None = None,
    dialogue_turns: list[dict[str, Any]] | None = None,
    audio_mix: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """供 Director、工作台、交付 QA 共用。对白测量未知不构成字幕硬错误。"""
    audit = _audit_subtitle_tracks(
        project, plan, max_lines=max_lines, max_units_per_line=max_units_per_line,
        max_cps=max_cps, min_duration_sec=min_duration_sec, fps=fps,
        min_flash_frames=min_flash_frames, face_boxes=face_boxes,
    )
    dialogue = audit_chinese_dialogue(
        plan, dialogue_turns=dialogue_turns, audio_mix=audio_mix, fps=fps, _subtitle_audit=audit,
    )
    dialogue.pop("subtitle_audit")
    audit["dialogue_audit"] = dialogue
    for key in ("errors", "warnings"):
        audit[key].extend(dict(row, track="dialogue") for row in dialogue[key])
        audit[key[:-1] + "_count"] = len(audit[key])
    return audit


def audit_dialogue_mix(
    plan: dict[str, Any],
    mix_metrics: dict[str, Any] | None = None,
    *,
    min_dialogue_bgm_margin_db: float = 12.0,
    min_dialogue_narration_margin_db: float = 0.0,
) -> dict[str, Any]:
    """检查背景音乐/旁白是否压过主对白；无测量数据时显式返回 UNKNOWN，不伪造通过。"""
    issues: list[dict[str, Any]] = []
    if not isinstance(mix_metrics, dict) or not mix_metrics:
        # 检查 Plan 声明中的静态风险（例如存在音乐轨但未声明 ducking/volume）
        tracks = plan.get("tracks") or {}
        bgm = tracks.get("bgm") or tracks.get("music")
        if isinstance(bgm, dict) and bgm.get("source"):
            gain = bgm.get("gain", bgm.get("volume"))
            if isinstance(gain, (int, float)) and gain > 0.45 and not bgm.get("ducking"):
                issues.append({
                    "code": "DIALOGUE_BGM_UNDUCKED_DECLARATION",
                    "severity": "FAIL",
                    "detail": f"BGM 轨声明增益 {gain} 过高且未配置对白闪避(ducking)，存在压过主对白风险",
                })
        return {
            "status": "FAIL" if issues else "UNKNOWN",
            "reason": "no_measured_mix_lufs_requires_audio_measurement_or_human_listening" if not issues else issues[0]["code"],
            "issues": issues,
            "human_listening_required": True,
        }

    tracks = plan.get("tracks") or {}
    has_bgm = bool(tracks.get("bgm") or tracks.get("music"))
    has_narration = bool(tracks.get("narration")) or any(
        isinstance(e, dict) and e.get("type") == "NARRATION" for e in plan.get("entities", [])
    )
    def lufs(key: str) -> float | None:
        val = mix_metrics.get(key)
        return float(val) if type(val) in (int, float) and math.isfinite(val) else None

    dlg = lufs("dialogue_lufs")
    bgm = lufs("bgm_lufs")
    nar = lufs("narration_lufs")
    overlap = mix_metrics.get("narration_overlaps_dialogue")
    needs_bgm = has_bgm or "bgm_lufs" in mix_metrics
    needs_nar = has_narration or "narration_lufs" in mix_metrics or "narration_overlaps_dialogue" in mix_metrics
    incomplete = (dlg is None or (needs_bgm and bgm is None)
                  or (needs_nar and overlap is not False and (overlap is not True or nar is None))
                  or not (needs_bgm or overlap is True))
    if dlg is not None and bgm is not None:
        margin = float(dlg) - float(bgm)
        if margin < min_dialogue_bgm_margin_db:
            issues.append({
                "code": "DIALOGUE_DROWNED_BY_BGM",
                "severity": "FAIL",
                "dialogue_lufs": float(dlg),
                "bgm_lufs": float(bgm),
                "margin_db": round(margin, 2),
                "required_margin_db": float(min_dialogue_bgm_margin_db),
                "detail": f"主对白({dlg:.1f} LUFS) 仅高于 BGM({bgm:.1f} LUFS) {margin:.1f} dB，低于最低清晰余量 {min_dialogue_bgm_margin_db:.1f} dB",
            })
    if dlg is not None and nar is not None and overlap is True:
        margin_n = float(dlg) - float(nar)
        if margin_n < min_dialogue_narration_margin_db:
            issues.append({
                "code": "DIALOGUE_DROWNED_BY_NARRATION",
                "severity": "FAIL",
                "dialogue_lufs": float(dlg),
                "narration_lufs": float(nar),
                "margin_db": round(margin_n, 2),
                "detail": f"旁白({nar:.1f} LUFS) 与主对白({dlg:.1f} LUFS) 重叠并压过原声对白",
            })
    return {
        "status": "FAIL" if issues else "UNKNOWN" if incomplete else "PASS",
        "reason": issues[0]["code"] if issues else "incomplete_mix_measurements" if incomplete else "measured_margins",
        "issues": issues,
        "measured": {k: v for k, v in (
            ("dialogue_lufs", dlg), ("bgm_lufs", bgm), ("narration_lufs", nar),
            ("narration_overlaps_dialogue", overlap if isinstance(overlap, bool) else None),
        ) if v is not None},
        "human_listening_required": True,
    }


def audit_chinese_dialogue(
    plan: dict[str, Any],
    *,
    dialogue_turns: list[dict[str, Any]] | None = None,
    audio_mix: dict[str, Any] | None = None,
    fps: float = 24.0,
    long_pause_sec: float = 2.0,
    low_confidence_threshold: float = 0.72,
    _subtitle_audit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """中文多说话人访谈对白审计：说话人轮次、未知身份保留、抢话/插话/画外音/长停顿、方言同音低置信与人工修正溯源。"""
    if dialogue_turns is None:
        dialogue_turns = plan.get("dialogue_turns")
    if audio_mix is None:
        audio_mix = plan.get("audio_mix")
    turns = list(dialogue_turns or [])
    duration = sum((p0.parse_rational(seg["target_sec"]) for seg in plan.get("segments", [])
                    if str(seg.get("decision", "KEEP")).upper() == "KEEP" and "target_sec" in seg), 0)
    if not duration and plan.get("total_target_sec") is not None:
        duration = p0.parse_rational(plan["total_target_sec"])
    if not turns:
        for seg in plan.get("segments", []):
            if str(seg.get("decision", "KEEP")).upper() != "KEEP":
                continue
            turns.append({
                "id": seg.get("id"),
                "start": float(p0.parse_rational(seg.get("program_in_sec", 0))),
                "end": float(p0.parse_rational(seg.get("program_in_sec", 0)) + p0.parse_rational(seg.get("target_sec", 0))),
                "speaker": seg.get("speaker_id") or "UNKNOWN_SPEAKER",
                "speaker_verified": seg.get("speaker_verified") is True,
                "text": seg.get("original_quote") or "",
                "mode": seg.get("voice_mode", "on_camera"),
            })

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    speaker_set: set[str] = set()
    normalized_turns: list[dict[str, Any]] = []

    for idx, turn in enumerate(turns):
        if not isinstance(turn, dict):
            errors.append({"id": f"TURN_{idx + 1}", "code": "DIALOGUE_INVALID_TURN", "detail": "对白记录必须为对象"})
            continue
        tid = str(turn.get("id") or f"TURN_{idx + 1}")
        try:
            s = float(p0.parse_rational(turn.get("start")))
            e = float(p0.parse_rational(turn.get("end")))
        except Exception:
            errors.append({"id": tid, "code": "DIALOGUE_INVALID_TIME", "detail": f"无效对白时间: {turn!r}"})
            continue
        if s < 0 or e <= s:
            errors.append({"id": tid, "code": "DIALOGUE_INVALID_TIME", "detail": f"起止时间非法: {s}..{e}"})
            continue
        if duration and p0.parse_rational(turn["end"]) > duration:
            errors.append({"id": tid, "code": "DIALOGUE_OUTSIDE_PROGRAM", "detail": "对白时间超过节目时长"})
            continue
        raw_speaker = str(turn.get("speaker") or "").strip()
        verified = turn.get("speaker_verified")
        # 严格禁止无依据臆测真实人名：若未验证且非 UNKNOWN/GENERIC 角色标签则拦截
        generic_labels = {"UNKNOWN", "UNKNOWN_SPEAKER", "SPEAKER_1", "SPEAKER_2", "SPEAKER_A", "SPEAKER_B", "INTERVIEWER", "GUEST", "HOST", "NARRATOR", "OFFSCREEN"}
        if not raw_speaker:
            speaker = "UNKNOWN_SPEAKER"
        else:
            speaker = raw_speaker
            generic_slot = re.fullmatch(r"(?:SPEAKER|SPK)[_ -]?(?:[0-9]+|[A-Z])", raw_speaker.upper())
            if verified is not True and raw_speaker.upper() not in generic_labels and not generic_slot:
                errors.append({
                    "id": tid,
                    "code": "UNVERIFIED_SPEAKER_NAME_GUESSED",
                    "detail": f"未核实说话人身份时禁止填入具体姓名 {raw_speaker!r}，必须保留 UNKNOWN_SPEAKER 或通用槽位标签",
                })
        speaker_set.add(speaker)
        mode = str(turn.get("mode") or "on_camera").lower()
        if mode in {"voiceover", "offscreen", "off_camera"}:
            events.append({"id": tid, "kind": "VOICEOVER", "start": round(s, 3), "end": round(e, 3), "speaker": speaker})

        # 方言/同音词低置信待核对与人工修正溯源
        conf = turn.get("asr_confidence")
        has_manual_fix = isinstance(turn.get("manual_correction"), dict) and bool(turn["manual_correction"].get("corrected_text"))
        if (isinstance(conf, (int, float)) and float(conf) < low_confidence_threshold) or turn.get("dialect_or_homophone_flag"):
            if has_manual_fix:
                mc = turn["manual_correction"]
                if not mc.get("corrected_by") or not mc.get("original_asr_text"):
                    errors.append({
                        "id": tid,
                        "code": "MANUAL_CORRECTION_PROVENANCE_INCOMPLETE",
                        "detail": "人工修正必须同时保留 original_asr_text、corrected_text 与 corrected_by 溯源字段",
                    })
                else:
                    events.append({
                        "id": tid,
                        "kind": "MANUAL_CORRECTION_RECORDED",
                        "start": round(s, 3),
                        "end": round(e, 3),
                        "corrected_by": mc["corrected_by"],
                    })
            else:
                warnings.append({
                    "id": tid,
                    "code": "LOW_CONFIDENCE_HOMOPHONE",
                    "start": round(s, 3),
                    "end": round(e, 3),
                    "asr_confidence": conf,
                    "detail": "方言或同音词置信度偏低，需人工听音复核修正并留痕",
                })

        normalized_turns.append({"id": tid, "start": s, "end": e, "speaker": speaker, "text": str(turn.get("text") or ""), "mode": mode})

    ordered = sorted(normalized_turns, key=lambda r: (r["start"], r["end"]))
    for a, b in zip(ordered, ordered[1:]):
        if b["start"] < a["end"] - 0.02:
            ov = round(min(a["end"], b["end"]) - b["start"], 3)
            kind = "OVERLAPPING_SPEECH" if a["speaker"] != b["speaker"] else "SELF_OVERLAP"
            events.append({"ids": [a["id"], b["id"]], "kind": kind, "start": round(b["start"], 3), "overlap_sec": ov, "speakers": [a["speaker"], b["speaker"]]})
            if a["speaker"] != b["speaker"]:
                warnings.append({
                    "id": f"{a['id']}<->{b['id']}",
                    "code": "OVERLAPPING_SPEECH",
                    "detail": f"多说话人抢话/重叠发言（{a['speaker']} 与 {b['speaker']} 重叠 {ov:.3f}s），需双轨/分层字幕并人工听辨",
                })
        elif b["start"] - a["end"] >= long_pause_sec:
            gap = round(b["start"] - a["end"], 3)
            events.append({"ids": [a["id"], b["id"]], "kind": "LONG_PAUSE", "start": round(a["end"], 3), "end": round(b["start"], 3), "gap_sec": gap})
        elif a["speaker"] != b["speaker"] and 0 <= b["start"] - a["end"] <= 0.08 and _is_truncated_trailing(a["text"]):
            events.append({"ids": [a["id"], b["id"]], "kind": "INTERRUPTION", "at_sec": round(b["start"], 3), "interrupter": b["speaker"]})

    mix_audit = audit_dialogue_mix(plan, audio_mix)
    if mix_audit["status"] == "FAIL":
        for issue in mix_audit["issues"]:
            errors.append({"id": "AUDIO_MIX", "code": issue["code"], "detail": issue["detail"]})

    sub_audit = _subtitle_audit if _subtitle_audit is not None else _audit_subtitle_tracks(None, plan, fps=fps)
    return {
        "schema_version": 1,
        "status": ("FAIL" if errors or sub_audit["error_count"] else
                   "WARN" if warnings or sub_audit["warning_count"] else
                   "UNKNOWN" if not ordered or mix_audit["status"] == "UNKNOWN" else "PASS"),
        "speaker_count": len(speaker_set),
        "speakers": sorted(speaker_set),
        "turn_count": len(ordered),
        "dialogue_events": events,
        "mix_audit": mix_audit,
        "subtitle_audit": sub_audit,
        "errors": errors,
        "warnings": warnings,
        "capability_limits": [
            "说话人声纹归属、方言语义与真实观感口型同步不能仅由离线规则证明，须人工听音复核"
        ],
    }
