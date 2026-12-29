"""Reproducible interview review hints. No inference of speaker identity or approval."""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction as F
import math
import re


def _seconds(value):
    return float(F(str(value)))


def _cut_times(runs, fps):
    return [F(r["program_frame"])/fps for r in runs[1:]]


def join_context(runs, fps, rows=None, *, limit=None):
    """Identify skipped source time and order changes, without inferring silence.

    Rows, when provided, must be from the hash-bound *source* transcript.
    Never use program subtitles to fill omitted speech.
    """
    count = max(0, len(runs)-1)
    indexes = range(count)
    if limit is not None and count > limit:
        if limit < 2:
            raise ValueError("A source sample needs both ends")
        indexes = [round(i*(count-1)/(limit-1)) for i in range(limit)]
    items = []
    for i in indexes:
        left, right = runs[i], runs[i+1]
        a, b = float(left["out_frame"]/fps), float(right["in_frame"]/fps)
        kind = "FORWARD_GAP" if b > a else "BACKWARD" if b < a else "CONTIGUOUS"
        item = {"join":i+1, "program_sec":float(right["program_frame"]/fps),
                "source_out":a, "next_source_in":b, "direction":kind}
        if rows is not None and kind == "FORWARD_GAP":
            # Ignore rounding at a frame boundary. A partial transcript is
            # evidence of listed words only, never proof of a silent gap.
            extra = [r for r in rows if (r.get("raw") or r).get("attribution") != "editorial_inference"
                     and min(b, float(r["end"])) - max(a, float(r["start"])) > .5/float(fps)]
            sample = extra if len(extra) <= 3 else [extra[0],extra[len(extra)//2],extra[-1]]
            item.update(registered_rows=len(extra),
                        coverage="EXCERPTS_ONLY" if extra else "NO_REGISTERED_TEXT",
                        excerpts=[{"start":float(r["start"]), "end":float(r["end"]),
                                   "text_excerpt":r["text"][:120]} for r in sample])
        items.append(item)
    return items


def _hint(code, kind, a, b, detail, *, severity="WARN"):
    return dict(code=code, kind=kind, severity=severity, program_range_sec=[float(a),float(b)],
                detail=detail, priority="HIGH", basis="TRANSCRIPT_AND_TIMING")


def _speech_risks(plan, cuts, fps):
    turns = sorted((_seconds(turn["start"]), _seconds(turn["end"]), turn["text"].strip())
                   for turn in plan.get("dialogue_turns", []) if turn.get("text"))
    if not turns:
        return []
    items = []
    pos = 0
    for t in cuts:
        while pos < len(turns) and turns[pos][0] < t - .5/float(fps):
            pos += 1
        left = turns[pos-1] if pos else None
        right = turns[pos] if pos < len(turns) else None
        if left and left[1] > t + 1/float(fps):
            items.append(_hint("CUT_SPANS_TURN", "cut", t, t,
                               "同一句对白跨过不连续的原片位置。对照两侧原声，确认没有断字或拼错发言。"))
        elif left and t-left[1] <= .6 and re.search(
                r"(?:\b(?:if|because|unless|although|whether|but|and|the|to|only|until|which|that|or)"
                r"|但是|除非|如果|因为|只有|而且|前提是|之所以|然而|[,，、：:]|\.{3}|…)[\s.。!！\"”’]*$",
                left[2], re.I):
            items.append(_hint("CUT_OPEN_CLAUSE", "cut", t, t,
                               "剪口前的句尾可能还有下文。核对原片下一句，尤其是原因和限制条件。"))
        if right and right[0]-t <= .6 and re.match(
                r"^[\s>—\-\"“]*(?:(?:that is why|which means|unless|only if|except|otherwise|because of that)\b"
                r"|所以才|要不然|只有这样|除非|但前提|这意味着|正因如此)", right[2], re.I):
            items.append(_hint("CUT_NEEDS_SETUP", "cut", t, t,
                               "剪口后的原话依赖前提，请回看这段回答之前的提问。"))
    return items


def _audio_risks(trace, cuts, cues, rate):
    edges = trace.get("join_edges")
    if not cuts and edges is None:
        return []
    if not isinstance(edges, list) or len(edges) != len(cuts):
        raise ValueError("缺少剪口两侧的音量记录。")
    issues = []
    for t, row in zip(cuts, edges):
        if (not isinstance(row, list) or len(row) != 5 or type(row[0]) is not int
                or row[0] != round(t*rate) or any(
                    v is not None and (type(v) not in (int, float) or not math.isfinite(v)
                                       or not -120 <= v <= 12) for v in row[1:])):
            raise ValueError("剪口音量采样位置或数值无效。")
        _, a, b, c, d = row
        if None in row:
            risk = _hint("CUT_EDGE_UNKNOWN", "sound", t, t,
                         "未取得完整的剪口音量样本，需核听原声。", severity="UNKNOWN")
        elif min(a, b, c, d) >= -34 and any(left-.08 <= t <= right+.08 for left, right in cues):
            risk = _hint("CUT_ACTIVE_AUDIO", "sound", t, t,
                         f"剪口两侧 30 毫秒都有明显声音（{b:g} / {d:g} dBFS），附近有字幕。"
                         "请听是否抢话或断字，背景声也可能触发提示。")
        elif (min(abs(a-c), abs(b-d)) >= 18 and max(b, d) >= -20 and min(b, d) > -45
              and any(left-.12 <= t <= right+.12 for left, right in cues)):
            risk = _hint("CUT_LEVEL_STEP", "sound", t, t,
                         f"原声和预览在剪口都有明显起伏。预览两侧 30 毫秒为 {b:g} / {d:g} dBFS。"
                         "请核听低声接话和下一句开头。正常的轻重音也可能触发。")
        else:
            continue
        risk["basis"] = "SOURCE_AND_PREVIEW_EDGE_RMS"
        issues.append(risk)
    return issues


def _bilingual_risks(plan, cuts):
    if plan.get("caption_layout") != "zh_above_en_v1":
        return []
    groups = defaultdict(dict)
    for cue in plan["entities"]:
        if cue.get("type") != "SUBTITLE" or cue.get("style") not in ("Chinese", "English"):
            continue
        span = _seconds(cue["start"]), _seconds(cue["end"])
        groups[span][cue["style"]] = cue["text"]
    items = []
    keys = sorted(groups)
    speakers = {(_seconds(row["start"]),_seconds(row["end"])):row.get("speaker")
                for row in plan.get("dialogue_turns", [])}
    end_sentence = re.compile(r"""[.?!。！？…]["'”’）)]*$""")
    for i, (a, b) in enumerate(keys):
        pair = groups[a,b]
        if pair.keys() != {"Chinese", "English"}:
            items.append(_hint("BILINGUAL_UNPAIRED", "text", a, b, "同一时间没有中英文两条字幕，核对字幕轨与时间码。"))
            continue
        # Translation can be split across neighbouring cues. Never borrow a
        # word from another shot or from a cue beyond a pause.
        zh = pair["Chinese"]
        for j in (i-1, i+1):
            if not 0 <= j < len(keys):
                continue
            x, y = keys[j]
            prev = groups[keys[min(i, j)]]
            if (not end_sentence.search(prev.get("English", "").strip())
                    and not end_sentence.search(prev.get("Chinese", "").strip())
                    and speakers.get((a,b)) == speakers.get((x,y))
                    and max(a, x)-min(b, y) <= .25
                    and not any(min(a,x) < t < max(b,y) for t in cuts)):
                zh += " " + groups[x,y].get("Chinese","")
        en = pair["English"]
        if (re.search(r"\b(?:unless|only if|provided that|as long as)\b", en, re.I)
                and not re.search("除非|只要|只有|才|需|得|前提|条件|如果|否则|不然|要是", zh)):
            items.append(_hint("TRANSLATION_CONDITION", "text", a, b,
                               "英文有限定条件，附近中文未找到常见对应词。请连读上下句，避免把条件译成结论。"))
        if (re.search(r"\b(?:never|cannot|no longer|not allowed|(?:must|can|could|do|does|did|will|would|should|is|was|were|are|have|has|had) not|(?:ca|wo|do|does|did|could|would|should|is|was|were|are|have|has|had)n['’]t)\b", en, re.I)
                and not re.search("不|未|没|无|禁止|拒绝|别|难以|无法|从来|严禁", zh)):
            items.append(_hint("TRANSLATION_NEGATION", "text", a, b,
                               "英文含否定表达，附近中文未找到常见否定词。请确认原意，意译也会触发提示。"))
    return items


def inspect(plan, runs, fps, trace, cues, rate):
    cuts = _cut_times(runs, fps)
    return (_speech_risks(plan, cuts, fps) + _audio_risks(trace, cuts, cues, rate)
            + _bilingual_risks(plan, cuts))


def annotate_reading(issues, plan, audit):
    """Explain excess speed without inventing a longer subtitle time or changing words."""
    from subtitle_guard import effective_char_count
    cues = {c["id"]:c for c in plan["entities"] if c.get("type") == "SUBTITLE"}
    by_span = defaultdict(list)
    for warning in audit["warnings"]:
        if warning["code"] != "SUBTITLE_CPS_EXCEEDED":
            continue
        c = cues.get(warning.get("id"))
        if not c:
            continue
        a, b = _seconds(c["start"]), _seconds(c["end"])
        if b <= a:
            continue
        lang = {"Chinese":"中文","English":"英文"}.get(c.get("style"),"原文")
        by_span[a,b].append((lang, effective_char_count(c["text"])/(b-a)))
    for issue in issues:
        if issue["code"] != "SUBTITLE_CPS_EXCEEDED":
            continue
        span = tuple(issue["program_range_sec"])
        if not by_span[span]:
            continue
        lang, cps = by_span[span].pop(0)
        issue["detail"] = f"{lang} · 停留 {span[1]-span[0]:.2f} 秒。{issue.get('detail','')}。"
        if cps >= 24:
            issue.update(priority="HIGH", detail=issue["detail"]+"建议按原声停顿重新分句，避免让字幕跨剪口。")
