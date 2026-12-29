"""Offline story retrieval from the spoken text of whole, source-bound turns.

These are *proposals*. Chapter names, operator marks and previous verdicts are
not observations of speech. No external model, media access or persistent index.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict


def chapters(research):
    """Accept both timed dictionaries and the [heading, m:ss] transcript export."""
    raw = (research.get("meta") or {}).get("chapters") or []
    if raw and all(isinstance(item, dict) for item in raw):
        return raw
    points = []
    for item in raw:
        if not (isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], str)
                and re.fullmatch(r"(?:[0-9]{1,5}:)?[0-9]{1,5}:[0-5][0-9]", str(item[1]))):
            points = []
            break
        parts = [int(n) for n in str(item[1]).split(":")]
        when = sum(n * 60**p for p, n in enumerate(reversed(parts)))
        if (len(parts) == 3 and parts[1] >= 60) or (points and when <= points[-1][0]):
            points = []
            break
        points.append((when, item[0]))
    if points:
        return [{"start": t, "end": points[i+1][0] if i+1 < len(points) else math.inf, "title": title}
                for i, (t, title) in enumerate(points)]
    return (research.get("analysis") or {}).get("coverage") or []


# Split on coordination, punctuation and changes of writing system. Keep
# Mandarin bigrams so searching does not require a language pack or a network.
def _parts(text, *, query=False):
    # In a query, "x or y" denotes distinct alternatives. In a transcript
    # it can be a speaker correcting a noun within a single phrase.
    separator = r"[、，。！？；：,.;:!?/|]"
    if query:
        separator += r"|\b(?:or|and|versus|vs)\b"
    for fragment in re.split(separator, text.lower()):
        for group in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9][a-z0-9' \-]*", fragment):
            if "\u4e00" <= group[0] <= "\u9fff":
                yield [group[i:i+2] for i in range(max(1, len(group)-1))]
            else:
                yield re.findall(r"[a-z0-9]+", group)


def _counts(text, terms):
    return Counter(t for group in _parts(text) for t in group if t in terms)


def _links(group, query):
    return {(a, b) for a, b in zip(group, group[1:]) if a != b and a in query and b in query}


def _matches(text, pairs):
    """Allow hesitations and a short self-correction in a spoken phrase."""
    hits = set()
    for group in _parts(text):
        for j, word in enumerate(group):
            for nxt in group[j+1:j+6]:
                if (word, nxt) in pairs:
                    hits.add((word, nxt))
    return hits


def _related_forms(terms, matched, pairs):
    """Weak evidence only: another word of a query phrase occurs in this turn.

    Keep original spellings, and never report a normalised form as a match.
    A regular inflection on its own cannot turn a failed search into a hit.
    """
    nearby = {t for pair in pairs if matched.intersection(pair) for t in pair} - matched
    forms = set()
    for t in nearby:
        if not re.fullmatch(r"[a-z]{4,}", t):
            continue
        if t.endswith("ies"):
            candidate = t[:-3] + "y"
        elif t.endswith("s") and not t.endswith(("ss", "us", "is")):
            candidate = t[:-1]
        else:
            candidate = t[:-1] + "ies" if t.endswith("y") else t + "s"
        if candidate in terms:
            forms.add(candidate)
    return sorted(forms)


def _adjacent(a, b):
    return (a["indices"][-1]+1 == b["indices"][0] and 0 <= b["start"]-a["end"] <= 2
            and a["chapter_id"] == b["chapter_id"] and not b["break_before"])


def bundle(units, i):
    """The smallest connected source span required by a chosen statement."""
    first = last = i
    while first and units[first]["needs_setup"]:
        first -= 1
    while last + 1 < len(units) and units[last].get("requires_next"):
        last += 1
    return range(first, last+1)


def _depends_on_previous(unit):
    return (unit["needs_setup"] or unit["contextual_open"] or unit["qualifier"]
            or bool(re.search(r"\b(?:that|it|those|these|this|them|they|the problem)\b|"
                              r"所以|因此|这样|这就|它|那时|但|除非|为此|这件|这个|这也",
                              unit["text"][:95], re.I)))


def connected_followup(previous, current):
    return _adjacent(previous, current) and not current["editorial"] and _depends_on_previous(current)


_FILLERS = frozenset((
    "yeah yes sure okay well hey got man mean kind time things thing good right way people "
    "said say tell talk lot something anything more going because also other first second very "
    "one two three four every went day here only back actually maybe exactly probably pretty "
    "through after over around before under above since against those then someone other many "
    "doing didn and then still whole around always give getting has some out done funny fucking dude bro "
    "这个 那个 这些 那些 这就 你看 那么 真的 什么 所以 然后 因为 但是 就是 所有 他们 我们 "
    "觉得 时候 可以 自己 没有 可能 这样 一些 一个 还是 其实 已经 非常 现在 还有 如果 也是 知道 "
    "了一 的一 是一 有一 说了 就是 给我 的时 我们 们的 的是 就会 所有 大家"
).split())


def housekeeping(text):
    """Only short, identifiable show traffic, never the subject of a long turn."""
    if len(text) > 130:
        return False
    return bool(re.search(
        r"^(?:thanks? (?:for (?:listening|watching|joining)|everyone)|thank you for (?:listening|watching|joining)|"
        r"welcome (?:back|to (?:our|the) (?:show|podcast|channel))|(?:please |don't forget to )?subscribe\b|"
        r"we['’]ll be (?:right )?back|see you (?:next time|next week)|goodbye[.!]? *$|"
        r"欢迎(?:回到|收看|收听)|感谢(?:大家)?(?:收听|收看|观看)|谢谢(?:收看|收听)|"
        r"(?:请|记得)?(?:点赞|订阅|关注我们的)|(?:我们)?下(?:期|次)再见|再见[。！]? *$)", text.strip(), re.I))


def callback_start(text):
    return bool(re.match(r"^(?:(?:but|however|instead|yet|whereas|except|otherwise|then|likewise)\b|"
                         r"但是|可是|但这|但那|而且|不过|然而|相反|后来呢|那之后|接着呢)", text.strip(), re.I))


def discover(units, budget, tokenize):
    """Find recurring spoken phrases with a local story arc, without using a title.

    Each vote is from a different speech group. Bound work on long transcripts
    and keep alternatives from the same passage from crowding out other ideas.
    """
    if len(units) < 8 or sum(u["speech_duration"] for u in units) < budget * 1.6:
        return []
    postings = defaultdict(list)
    for i, unit in enumerate(units):
        if unit["editorial"] or housekeeping(unit["spoken_text"]):
            continue
        text = unit["spoken_text"][:4000]
        words = tokenize(text) - _FILLERS
        keys = set()
        for parts in _parts(text):
            for j, token in enumerate(parts):
                if token not in words or not 2 <= len(token) <= 28 or token.isnumeric():
                    continue
                cjk = "\u4e00" <= token[0] <= "\u9fff"
                if cjk or len(token) >= 5:
                    keys.add((token, 1))
                for width in (2, 3):
                    span = parts[j:j+width]
                    if (len(span) != width or len(set(span)) < width
                            or not all(t in words and len(t) <= 28 for t in span)):
                        continue
                    key = span[0] + "".join(t[-1] for t in span[1:]) if cjk else " ".join(span)
                    keys.add((key, width))
        for key in sorted(keys):
            postings[key].append(i)
    ranked = []
    for (term,width), hits in postings.items():
        minimum = 3 if width < 2 else 2
        if not minimum <= len(hits) <= max(5, len(units)//3):
            continue
        # Short local windows stop distant mentions of one word from being
        # mistaken for a conversation. Never infer a callback across a break.
        edges = [0]
        for j in range(1,len(hits)):
            a,b = hits[j-1:j+1]
            if (b-a>4 or units[a]["chapter_id"]!=units[b]["chapter_id"]
                    or any(units[k]["break_before"] for k in range(a+1,b+1))
                    or units[b]["start"]-units[a]["end"] > max(60, budget)):
                edges.append(j)
        edges.append(len(hits))
        for first,last in zip(edges,edges[1:]):
            group = hits[first:last]
            if len(group) < minimum:
                continue
            variants = {re.sub(r"\W+", "", units[k]["spoken_text"].casefold()) for k in group}
            if len(group) >= 3 and len(variants) < 2:
                continue
            span = units[group[0]:group[-1]+1]
            cues = [name for name in ("question","causal","turn","conclusion","has_answer")
                    if any(u[name] for u in span if not u["editorial"])]
            has_turn = bool(set(cues) & {"causal","turn","conclusion","has_answer"})
            if (not has_turn and width < 2) or (len(group)==2 and (not has_turn or len(cues)<2)):
                continue
            score = ((1 + .48*(width-1)) * math.log1p(min(len(group),8))
                     * (1+min(3,len(cues))*.24) * (len(group)/len(span))**.35
                     * (len(group)/len(hits))**.45 * min(1, len(group)/3))
            coverage = float(units[group[-1]]["end"] - units[group[0]]["start"])
            strong = (len(group) >= 3 and len(variants) >= 3 and coverage >= budget*.12
                      and (width > 1 or len(group)>=4) and has_turn)
            ranked.append((strong,round(score,7),group,term,cues))
    output, occupied = [], set()
    # A short repeated exchange can outscore a substantial explanation.
    # Test eligibility before deduplicating overlapping candidate passages.
    for strong,_,group,term,cues in sorted(ranked,key=lambda v:(not v[0],-v[1],v[2][0],v[3])):
        if occupied.intersection(group) or any(term in r["phrase"] or r["phrase"] in term for r in output):
            continue
        output.append({"phrase":term, "group_count":len(group), "signals":cues,
                       "source_sec":[float(units[j]["start"]) for j in sorted({group[0],group[len(group)//2],group[-1]})],
                       "eligible":strong, "suggested":not output and strong})
        occupied.update(range(group[0],group[-1]+1))
        if len(output) == 3:
            break
    return output


def passage(units, topic, budget):
    """Expand a recurrent idea to neighbouring speech, never through a source break."""
    first, last = topic["source_sec"][0], topic["source_sec"][-1]
    low = next(i for i,u in enumerate(units) if float(u["start"]) == first)
    high = next(i for i,u in enumerate(units) if float(u["start"]) == last) + 1
    elapsed = sum(u["speech_duration"] for u in units[low:high])
    def link(a, b):
        return (not b["break_before"] and a["chapter_id"] == b["chapter_id"]
                and b["start"]-a["end"] <= 8)
    for _ in range(len(units)):
        if not units[low]["needs_setup"] and elapsed >= 1.5*budget:
            break
        old = low, high
        if low and link(units[low-1],units[low]):
            low -= 1
            elapsed += units[low]["speech_duration"]
        if high < len(units) and link(units[high-1],units[high]):
            elapsed += units[high]["speech_duration"]
            high += 1
        if old == (low, high):
            break
    return range(low,high)


def rank(units, goal, budget, tokenize, *, pinned=False):
    """Attach auditable evidence. Suggest a small soft core for long interviews.

    The caller can drop the soft core if two legal edits cannot be assembled.
    User anchors always use the original, strict constraint solver.
    """
    query = tokenize(goal or "")
    words = [tokenize(u["spoken_text"]) for u in units]
    freq = Counter(t for row in words for t in row)
    phrases = list(_parts(goal or "", query=True))
    pairs = set().union(*(_links(group, query) for group in phrases))
    standalone = {g[0] for g in phrases if len(g) == 1 and g[0] in query}
    prominent = []
    for i, (unit, terms) in enumerate(zip(units, words)):
        unit["spoken"] = terms
        unit["matched"] = terms & query
        unit["related_forms"] = _related_forms(terms, unit["matched"], pairs) if unit["matched"] else []
        unit["focus_reason"] = ""
        if unit["matched"] and not unit["editorial"]:
            prominent.append(i)
    if pinned or len(units) < 4 or not prominent:
        return ()
    n = len(units)
    # A generic term heard in most of the recording is poor evidence. Use
    # exact text, not a chapter heading inherited by dozens of unrelated turns.
    weight = {t: math.log((n+1)/(1+freq[t])) for t in query}
    pairs_by_id = {i: _matches(units[i]["spoken_text"], pairs) if pairs else set() for i in prominent}
    pair_freq = Counter(p for v in pairs_by_id.values() for p in v)
    # If none of a multi-part brief's subjects is attested, its fragments
    # are search aids, not a reliable reason to promote isolated sentences.
    # Keep a lexical foothold in each outline when the budget permits.
    if (len(phrases) > 1 and pairs and not pair_freq and not any(freq[t] for t in standalone)
            and any(not freq[t] for t in query)):
        for u in units:
            u["fragment_only"] = True
            u["relevance"] -= u.get("query_value", 0)
            if u["matched"]:
                u["focus_reason"] = "仅命中主题的一部分，回听原词是否属于同一话题"
        return ()
    # A multi-part brief may describe two independently voiced subjects.
    # Do not allow one match of a fragment to exhaust all the other subjects.
    if not pair_freq and len(phrases) > 1:
        standalone.update(t for group in phrases for t in group if t in query and freq[t])
    seeds = {}
    for i in prominent:
        u = units[i]
        direct = sum(weight[t] for t in sorted(u["matched"]))
        bonus = sum(math.log((n+1)/(pair_freq[p]+1)) for p in sorted(pairs_by_id[i]))
        u["relevance"] += min(32, direct + 1.5 * bonus + 2 * bool(u["related_forms"]))
        if u["duration"] <= budget and (pairs_by_id[i] or direct > 0):
            seeds[i] = direct + 2 * bonus
    if not seeds:
        return ()
    chosen = set()
    covered = set()
    featured = set()

    def include(i, why, limit):
        group = set(bundle(units, i))
        if sum(units[k]["duration"] for k in sorted(chosen | group)) > limit + 1e-7:
            return False
        for k in sorted(group - chosen):
            u = units[k]
            u["focus_reason"] = why if k == i else "保留前文的提问或指代" if k < i else "保留停顿后的回应或限定"
            chosen.add(k)
            covered.update(u["matched"])
            featured.update(pairs_by_id.get(k, ()))
        return True

    # A terse callback is cheap but often drops the premise. When the time
    # budget allows it, prefer a complete question and answer about the same
    # distinctive phrase. Keep short targets and manual marks independent.
    for _ in range(4):
        def gain(i):
            u = units[i]
            new = u["matched"] - covered
            found = pairs_by_id[i] - featured
            info = sum(weight[t] for t in sorted(new))
            info += sum(2 * math.log((n+1)/(pair_freq[p]+1)) for p in sorted(found))
            if (found or not pair_freq) and u["duration"] <= budget/2 and u["question"] and u["has_answer"]:
                info *= 1.30
            if new and u["related_forms"]:
                info *= 1.4
            return info / (1 + math.sqrt(u["duration"]/budget))
        eligible = [i for i in seeds if i not in chosen and (not chosen or pairs_by_id[i]-featured
                    or standalone & units[i]["matched"] - covered)]
        if not eligible:
            break
        top = max(gain(i) for i in eligible)
        if top <= 0:
            break
        # Within a near tie use the first introduction in the source.
        best = next(i for i in eligible if gain(i) >= .9 * top)
        if not include(best, "原话出现主题词组" if pairs_by_id[best] else "原话出现主题词，核实具体含义", budget):
            del seeds[best]
    if not chosen:
        return ()
    if len(query) > 1 and n >= 8:
        for i in prominent:
            # Once a subject has a real passage, a stray repetition of just
            # one component should compete on its context, not get paid twice
            # for the title (literal overlap and inverse frequency).
            u = units[i]
            if (i not in chosen and len(u["matched"]) == 1 and u["matched"] <= covered
                    and not pairs_by_id[i] and not u["related_forms"]):
                u["relevance"] = max(0, u["relevance"] - 3 - weight[next(iter(u["matched"]))])
    principal = sorted(chosen)
    for i in principal:
        if i+1 < n and i+1 not in chosen and connected_followup(units[i], units[i+1]):
            nxt = units[i+1]
            if include(i+1, "保留紧随其后的解释或条件", budget):
                nxt["follow_setup"] = i
                nxt["needs_setup"] = True

    # A callback often names a detail twice without repeating the main topic.
    # Look for the earlier *example* that explains it. Require corroborating
    # vocabulary on both sides and reject names used throughout the programme.
    if len(principal) >= 2 and principal[-1] > principal[0]+1:
        first, last = principal[0], principal[-1]
        earlier = set().union(*(words[i] for i in chosen if i < last))
        later = Counter()
        for i in sorted(chosen):
            if i >= last:
                later.update(_counts(units[i]["spoken_text"], words[i] - query))
        details = {w for w, count in later.items() if count >= 2 and 1 < freq[w] <= max(3, n/8)} - _FILLERS
        scores = {}
        for i in range(first+1, last):
            u = units[i]
            left = {w for w in (earlier & words[i]) - query - _FILLERS if freq[w] <= max(3, n/8)}
            if i in chosen or u["editorial"] or not (words[i] & details) or len(left) < 2:
                continue
            counts = _counts(u["spoken_text"], details)
            scores[i] = (sum(min(c, 3)*math.log((n+1)/(freq[w]+1)) for w, c in sorted(counts.items()))
                         * math.log1p(len(left)))
        for i in sorted(scores, key=lambda j: -scores[j]):
            if include(i, "补回后文再次提及的具体例子", budget):
                break
    return tuple(sorted(chosen))


def _story_beats(units, indices):
    """Describe actual structural signals. Do not fabricate a missing beat."""
    beats = []
    last = len(indices) - 1
    middle = list(range(1, last))
    # A short outline for the comparison screen, with an optional pivot.
    pivot = next((pos for pos in middle if units[indices[pos]]["turn"]
                  or units[indices[pos]]["qualifier"]), None)
    support = next((pos for pos in middle if pos != pivot and
                    (units[indices[pos]]["has_answer"] or units[indices[pos]]["causal"])), None)
    for pos in sorted({0, last, pivot, support} - {None}):
        unit = units[indices[pos]]
        cues = [word for key, word in (("question", "提问"), ("has_answer", "回应"),
                ("causal", "因果"), ("turn", "转折"), ("qualifier", "否定或限定"), ("conclusion", "总结"))
                if unit[key]]
        role = "开场" if not pos else "收尾" if pos == last else "转折或限定" if pos == pivot else "展开"
        note = ""
        if pos == last:
            if unit["housekeeping"]:
                note = "末段疑似节目告别或推广，先听前一段能否直接收尾。"
            elif not unit["conclusion"]:
                note = "未识别到明确总结句，请听末句能否回应开场。"
        elif not pos and indices[0] > min(indices):
            note = "这里提前使用后段原话，核对听众能否辨认人物与事件。"
        beats.append({"role": role, "keep_id": f"K{pos+1}", "signals": cues,
                      "source_sec": float(unit["start"]), "end_sec": float(unit["end"]), "note": note})
    return beats


def _cut_context(units, indices):
    """Locate the original neighbours detached by an edit or a reorder."""
    notes = []
    positions = {i: pos+1 for pos, i in enumerate(indices)}
    for pos, i in enumerate(indices):
        for before in (True, False):
            step = -1 if before else 1
            other = i + step
            if (not 0 <= other < len(units)
                    or (0 <= pos + step < len(indices) and indices[pos+step] == other)):
                continue
            left, right = units[min(i, other)], units[max(i, other)]
            if (left["indices"][-1]+1 != right["indices"][0] or right["break_before"]
                    or left["chapter_id"] != right["chapter_id"] or not 0 <= right["start"]-left["end"] <= 8):
                continue
            edge = units[other]["tail" if before else "head"]
            if not edge:
                continue
            if before:
                reason = ("核对开头的指代或转折是否还能听懂。" if right["contextual_open"] or right["callback"]
                          else "核对新段的前提是否交代清楚。")
            else:
                reason = ("后文有转折或限定信号，核对取舍是否改变说话人的意思。"
                          if right["qualifier"] or right["callback"] else "核对原话是否还有必要的解释或结果。")
            notes.append({"keep_id": f"K{pos+1}", "side": "before" if before else "after",
                          "elsewhere": f"K{positions[other]}" if other in positions else None,
                          "reason": reason, **edge})
    return notes


def evidence(units, indices, query):
    matched = set().union(*(units[i]["matched"] for i in indices))
    available = set().union(*(u["matched"] for u in units))
    missed = available - matched
    evidence = []
    previous = None
    for pos, i in enumerate(indices):
        unit = units[i]
        risk = None
        if unit["needs_setup"] and previous != i-1:
            risk = "所指的前文未一起入选，请回听。"
        elif unit["callback"] and previous != i-1:
            risk = "从转折或承接词切入，请核对所回应的前句。"
        elif previous is not None and i < previous:
            risk = "回到原片较早处，请核对事件先后和因果是否清楚。"
        elif (previous is not None and abs(unit["start"]-units[previous]["end"]) > 8
              and not (unit["spoken"] & units[previous]["spoken"])):
            risk = "跨段后没有共同关键词，核对转场能否听懂。"
        elif unit["contextual_open"] and not pos:
            risk = "开场可能依赖上文，请核实人物和所指事件。"
        if unit["focus_reason"] or unit["matched"] or risk or unit["qualifier"] or unit.get("requires_next"):
            why = (unit["focus_reason"] or ("停顿两侧原话一起保留" if unit.get("requires_next") else
                   "含否定或限定，请核对语气和适用范围" if unit["qualifier"] else
                   "命中原话" if unit["matched"] else ""))
            evidence.append({"keep_id": f"K{pos+1}", "source_sec": float(unit["start"]),
                             "reason": why, "related_forms": unit["related_forms"],
                             "matched": sorted(unit["matched"]), "risk": risk})
        previous = i
    omitted = [u for i,u in enumerate(units) if i not in indices and (u["focus_reason"] or u["matched"])]
    omitted.sort(key=lambda u: (not bool(u["matched"] & missed), not bool(u["focus_reason"]),
                                not u["has_answer"], not u["qualifier"], -len(u["matched"])))
    skipped = [{"source_sec": float(u["start"]), "end_sec": float(u["end"]), "matched": sorted(u["matched"]),
                "reason": ("主题词在本版未入选" if u["matched"] & missed else
                           "另一处相关问答，核对是否遗漏不同观点" if u["has_answer"] else
                           "另一处相关原话，核对条件" if u["qualifier"] else "另一处相关原话")}
               for u in omitted[:8]]
    return {"basis": "SPOKEN_TRANSCRIPT_ONLY", "keyword_matches": sorted(matched),
            "fragment_only": bool(units[0].get("fragment_only")),
            "omitted_examples": skipped, "omitted_count": len(omitted),
            "story_beats": _story_beats(units, indices), "cut_context": _cut_context(units, indices),
            "no_goal_terms_found": bool(query and not matched), "omitted_terms": sorted(missed),
            "absent_terms": sorted(query - available), "evidence": evidence,
            "review_count": sum(bool(e["risk"]) for e in evidence)}
