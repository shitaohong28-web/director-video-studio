"""Conservative resegmentation of draft captions, never of source dialogue."""
from fractions import Fraction as F
import re

import subtitle_guard as guard
import video_workflow as wf

_time = wf.parse_rational
_WEAK_END = frozenset("a an the this my his her their our your to of and or with in on at for".split())


def _lines(pieces, width):
    """At most two lines, breaking only on original word spaces."""
    text = " ".join(pieces)
    if guard.display_units(text) <= width:
        return text
    choice = []
    for i in range(1, len(pieces)):
        a, b = " ".join(pieces[:i]), " ".join(pieces[i:])
        l, r = guard.display_units(a), guard.display_units(b)
        if max(l, r) <= width:
            cost = abs(l-r) + (6 if pieces[i-1].casefold() in _WEAK_END else 0)
            choice.append((cost, a + "\n" + b))
    return min(choice)[1] if choice else None


def _pieces(turn):
    parts = turn["text"].split()
    if len(parts) >= 2 and parts[0] in ("-", "—", "–", ">>"):
        # A speaker dash is punctuation, not an extra timed word.
        parts[:2] = [" ".join(parts[:2])]
    return parts


def _tokens(turn, offset, words):
    start, stop = _time(turn["start"]), _time(turn["end"])
    pieces = _pieces(turn)
    matched = [(a-offset, b-offset, token) for a,b,token in words
               if a < stop+offset and b > start+offset]
    if (not matched or len(matched) != len(pieces)
            or not start <= matched[0][0] < matched[-1][1] <= stop
            or any(a[1] > b[0] for a,b in zip(matched, matched[1:]))):
        return []
    for piece, (a,b,token) in zip(pieces,matched):
        if a >= b or not token or wf._spoken_text(piece) != token:
            return []
    return matched


def _quality(rows, width):
    too_fast = tiny = overflow = 0
    peak = penalty = 0.
    for start, end, text in rows:
        seconds = float(end-start)
        lines = text.splitlines()
        if seconds <= 0:
            raise ValueError("无效字幕区间")
        speed = guard.effective_char_count(text)/seconds
        overflow += int(len(lines)>2 or any(guard.display_units(s)>width for s in lines))
        too_fast += int(speed>18)
        tiny += int(seconds<.8)
        peak = max(peak,speed)
        penalty += max(0., speed-17)**2 + max(0., 1.25-seconds)**2 * 40
    return (overflow, tiny, too_fast, peak, penalty)


def _improve(original, turns, offsets, words, width):
    start, stop = original[0][0], original[-1][1]
    baseline = _quality(original, width)
    if not (baseline[0] or baseline[1]):
        return original
    pieces = [piece for t in turns for piece in _pieces(t)]
    if not 2 <= len(pieces) <= 80:
        return original
    choices = []
    def consider(rows, split_cost=0):
        quality = _quality(rows, width)
        # A rapid sentence can span two cues. Keep both speed alerts if the split
        # removes a flash, fits the screen and actually reduces peak reading speed.
        if (quality[0]>baseline[0] or quality[1]>baseline[1]
                or (quality[2]>baseline[2] and not (quality[1]<baseline[1] and quality[3]<baseline[3]))
                or quality[3] > max(baseline[3],18) + 1e-6
                or quality[:3] >= baseline[:3]):
            return
        choices.append((quality[:3], quality[4]+split_cost, rows))

    # Keeping the exact start and end of one cue needs no word clock.
    if len(turns)==1:
        whole = _lines(pieces, width)
        if whole:
            consider([(start,stop,whole)])
            if choices:
                return choices[0][2]

    clocks = [_tokens(t, off, words) for t,off in zip(turns,offsets)]
    if not all(clocks):
        return original
    stamps = [w for group in clocks for w in group]
    if len(turns)==2 and stop-start <= 6:
        whole = _lines(pieces, width)
        if whole:
            consider([(start,stop,whole)])
    for i in range(2,len(pieces)-1):
        at = stamps[i][0]
        if (at-stamps[i-1][1] > F(1,2) or at-stamps[i-1][1] < 0
                or min(at-start,stop-at)<F(4,5) or max(at-start,stop-at)>6):
            continue
        left, right = _lines(pieces[:i],width), _lines(pieces[i:],width)
        if not left or not right or pieces[i-1].casefold() in _WEAK_END:
            continue
        penalty = 0 if pieces[i-1].endswith((",", ".", "?", "!", ":", "，", "。")) else 8
        consider([(start,at,left), (at,stop,right)], penalty + float(abs((at-start)-(stop-at))))
    return min(choices)[2] if choices else original


def _can_continue(a, b, width):
    # A common unknown label is not a speaker ID. Only treat a long, unclosed
    # line with positive continuation evidence as a possible ASR line wrap.
    left = a["text"].strip().lstrip(">-–— ").casefold()
    right = b["text"].strip().casefold()
    if ("?" in left or "？" in left or "?" in right or "？" in right
            or re.match(r"^(?:yes|no|nope|yeah|yep|maybe|sure|right|absolutely|exactly|okay|ok|thanks|well|please|actually)\b",right)):
        return False
    who = str(a.get("speaker") or "").upper()
    if who and who not in {"UNKNOWN", "UNKNOWN_SPEAKER", "GENERIC"}:
        return True
    if (re.match(r"^(?:what|where|when|why|how|who|which|whose|are|is|did|do|have|has|would|could|can|will|was|were|does|should)\b",left)
            or guard.display_units(a["text"]) < 1.5*width or len(left.split())<6):
        return False
    # Prepositions, modifiers, possessives and unfinished reported clauses.
    return bool(re.search(r"\b(?:about|through|to|with|into|of|for|and|or|your|my|our|his|her|their|really|very|so|too|quite)$",left)
                or re.search(r"\b(?:said|says|saying),?\s+(?:i|you|we|they)$",left)
                or (right.rstrip(".!,")=="too" and re.search(r"\bto [a-z']+$",left)))


def layout(entities, turns, offsets, word_rows, width):
    """Called before non-caption entities or any downstream IDs are registered."""
    if not len(entities)==len(turns)==len(offsets):
        raise ValueError("对白与字幕投影不一致")
    words = sorted((_time(w["start"]),_time(w["end"]),wf._spoken_text(w["word"])) for w in word_rows)
    out, changes = [], []
    i = 0
    while i<len(turns):
        a = turns[i]
        b = turns[i+1] if i+1<len(turns) else None
        # Join a dangling, lower-case tail only across a continuous source range.
        # Do not infer a new speaker or join an answer to a completed question.
        pair = bool(b and offsets[i]==offsets[i+1]
                    and all(a.get(k)==b.get(k) for k in ("speaker","speaker_verified","mode"))
                    and _can_continue(a,b,width)
                    and not any(t.get("manual_correction") for t in (a,b))
                    and F(0)<=_time(b["start"])-_time(a["end"])<=F(1,10)
                    and _time(b["end"])-_time(b["start"])<1
                    and re.match(r"^[a-z]",b["text"])
                    and re.search(r"[a-zA-Z]$",a["text"]))
        n = 2 if pair else 1
        def proposal(count):
            block = entities[i:i+count]
            src = [(_time(e["start"]),_time(e["end"]),e["text"]) for e in block]
            if any(t.get("manual_correction") for t in turns[i:i+count]):
                return src,src
            return src,_improve(src,turns[i:i+count],offsets[i:i+count],words,width)
        before, after = proposal(n)
        if pair and before==after:
            n = 1
            before, after = proposal(n)
        if before!=after:
            if "".join("".join(t.split()) for _,_,t in before) != "".join("".join(t.split()) for _,_,t in after):
                raise ValueError("自动分行改变了原始字幕")
            changes.append({"turns":[t["id"] for t in turns[i:i+n]],
                            "program_start":float(before[0][0]), "program_end":float(before[-1][1]),
                            "original_count":n, "result_count":len(after),
                            "basis":"line_wrap" if n==len(after)==1 else "registered_word_times"})
        for start,stop,text in after:
            out.append(dict(id=f"SUB{len(out)+1}",type="SUBTITLE",start=wf.format_rational(start),
                            end=wf.format_rational(stop),text=text))
        i+=n
    return out, {"source_turn_count":len(turns),"cue_count":len(out),"changes":changes,
                 "automatic":True,"human_review_required":True}
