"""A self-contained, read-only comparison of transcript-based edit proposals."""
from html import escape
from fractions import Fraction


def e(value):
    return escape(str(value), quote=True)


def pct(value):
    return "未知" if value is None else f"{value:.1%}"


def stamp(value):
    ms = round(Fraction(str(value)) * 1000)
    return f"{ms // 60000:02d}:{ms % 60000 / 1000:06.3f}"


def clock(value):
    text = stamp(value)
    return text[:-4] if text.endswith(".000") else text


def discovered_topics(info):
    choices = info.get("suggestions") or []
    if not choices:
        return ""
    if info.get("auto_focus"):
        intro = f'本次优先围绕「{e(info["auto_focus"])}」选段。'
        if not info.get("single_passage"):
            intro += "未找到两版都能在同一段满足目标的剪法，请核对跨段衔接。"
    elif info.get("goal") and info["goal"] != "访谈剪辑":
        intro = "指定主题未直接命中。以下词组仅供查找，没有替换你的主题或自动翻译。"
    else:
        intro = "证据较弱，本次保留通用选段。"
    items = []
    for choice in choices:
        stamps = "、".join(stamp(x) for x in choice["source_sec"])
        cues = "、".join(label for key,label in (("question","提问"),("has_answer","回应"),("causal","因果"),
                         ("turn","转折"),("conclusion","总结")) if key in choice.get("signals", []))
        items.append(f'<li><b>{e(choice["phrase"])}</b>　{int(choice["group_count"])} 处原话　'
                     f'{cues}<small>原片 {stamps}</small></li>')
    return (f'<details open><summary>从原话里找到的选题</summary><p>{intro}'
            '想换角度，可复制下面的词组到工作室主题栏，重新比较。</p>'
            f'<ul>{"".join(items)}</ul><small>按不同发言中的重复用词和上下文估计，请回听原话。</small></details>')


def focus_map(check):
    if check.get("basis") != "SPOKEN_TRANSCRIPT_ONLY":
        return ""
    items = []
    for row in check["evidence"]:
        matched = "、".join(row["matched"])
        text = " · ".join(filter(None, [row["reason"], matched, row["risk"]]))
        if row.get("related_forms"):
            text += " · 同段疑似相关词形（未计作精确匹配） " + "、".join(row["related_forms"])
        items.append(f'<li><time>{clock(row["source_sec"])}</time>　{e(row["keep_id"])}　{e(text)}</li>')
    omitted = "、".join(check["omitted_terms"])
    absent = "、".join(check["absent_terms"])
    notices = (f"<p>原稿里有，选段未提及　{e(omitted)}</p>" if omitted else "")
    if check.get("fragment_only"):
        notices += ("<p><b>只匹配到零散用词。</b> 未找到足以确定主题的完整词组，优先保留连贯的原话。"
                    "请对照下面的原片时间核听，必要时改用原话中的短语或标记必留发言。</p>")
    if absent:
        notices += f"<p>原话未直接匹配　{e(absent)}</p>"
    omitted_items = check.get("omitted_examples", [])
    if omitted_items:
        total = int(check.get("omitted_count", len(omitted_items)))
        notices += f'<details><summary>本版未选的相关原话 · 列出 {len(omitted_items)} / {total} 处</summary>'
        for skipped in omitted_items:
            end = f' – {clock(skipped["end_sec"])}' if "end_sec" in skipped else ""
            notices += (f'<p>可回看原片 {clock(skipped["source_sec"])}{end}　{e(skipped["reason"])}　'
                        f'{e("、".join(skipped["matched"]))}</p>')
        notices += '</details>'
    if not items and not notices:
        return ""
    return (f'<details open><summary>主题依据 · {len(check["keyword_matches"])} 个关键词'
            f'　{check["review_count"]} 处衔接待听</summary>{notices}'
            f'<ol>{"".join(items)}</ol><aside>时间指向原片。文字匹配仅用于定位，请核对原话、条件和语气。</aside></details>')


def story_map(check):
    beats = check.get("story_beats", [])
    if not beats:
        return ""
    items = []
    for beat in beats:
        cues = "、".join(beat["signals"]) or "原话"
        note = f'<small>{e(beat["note"])}</small>' if beat["note"] else ""
        items.append(f'<li><b>{e(beat["role"])}</b>　{e(beat["keep_id"])} · {e(cues)}'
                     f'<time>原片 {clock(beat["source_sec"])} – {clock(beat["end_sec"])}</time>{note}</li>')
    return ('<details open><summary>叙事脉络 · 按原稿文字推测</summary>'
            f'<ol class="beats">{"".join(items)}</ol></details>')


def context_map(check):
    rows = check.get("cut_context", [])
    if not rows:
        return ""
    items = []
    for row in rows:
        side = "前一条转录" if row["side"] == "before" else "后一条转录"
        status = f'移至 {e(row["elsewhere"])}' if row["elsewhere"] else "本版未选"
        excerpt = "原稿节选" if row.get("truncated") else "原稿"
        items.append(f'<li><b>{e(row["keep_id"])} 在原片的{side}</b>　{status}'
                     f'<time>{excerpt} {clock(row["start"])} – {clock(row["end"])}</time>'
                     f'<p>{e(row["excerpt"])}</p><small>{e(row["reason"])}</small></li>')
    return (f'<details><summary>剪口附近的原话 · {len(items)} 处待核听</summary>'
            '<p>以下是原片相邻的转录条目，可能只是一句话的一部分。请从原片时间回听完整上下文。</p>'
            f'<ol>{"".join(items)}</ol></details>')


def differences(opts):
    diff = opts.get("structural_difference")
    if not diff:
        return ""
    first, second = opts["options"]
    shared = pct(diff["source_overlap_jaccard"])
    order = ("共同保留的内容换了顺序，请核对先后关系。" if diff["order_differs"]
             else "共同保留的内容顺序一致，重点比较选段取舍。")
    closing = [tuple(k["keeps"][-1][name] for name in ("in_sec", "out_sec")) for k in (first, second)]
    end = ("两版用同一段收尾。" if closing[0] == closing[1]
           else f"A 版从原片 {clock(closing[0][0])} 开始收尾，B 版从 {clock(closing[1][0])} 开始。")
    # Include partially overlapping manually authored intervals too.
    events = {}
    for bit, opt in enumerate((first, second)):
        for keep in opt["keeps"]:
            for key, delta in (("in_sec", 1), ("out_sec", -1)):
                events.setdefault(Fraction(str(keep[key])), [0, 0])[bit] += delta
    runs = {1: [], 2: [], 3: []}
    active = [0, 0]
    previous = None
    for at in sorted(events):
        mask = int(active[0] > 0) + 2 * int(active[1] > 0)
        if mask:
            spans = runs[mask]
            if spans and spans[-1][1] == previous:
                spans[-1][1] = at
            else:
                spans.append([previous, at])
        active = [a+b for a,b in zip(active, events[at])]
        previous = at
    lines = []
    for mask, title in ((3, "共同保留"), (1, "仅 A 版"), (2, "仅 B 版")):
        times = "、".join(f"{clock(a)} – {clock(b)}" for a,b in runs[mask])
        lines.append(f'<dt>{title}</dt><dd>{times or "无"}</dd>')
    return (f'<aside class="delta">两版原片时长重合度 {e(shared)}（交集 / 并集）。{order}{end}</aside>'
            f'<details><summary>逐段比较两版取舍 · 按原片时间</summary><dl>{"".join(lines)}</dl></details>')


def cut_map(opt, audit):
    keeps = opt["keeps"]
    cuts, spans = [], []
    offset = Fraction(0)
    for i, keep in enumerate(keeps):
        start, end = (Fraction(str(keep[k])) for k in ("in_sec", "out_sec"))
        if i:
            prior = keeps[i-1]
            stop = Fraction(str(prior["out_sec"]))
            if stop != start:
                direction = "回到前文" if start < stop else "跳过一段"
                cuts.append(f"""<details class="cut">
                <summary><b>{clock(offset)}</b> {direction}
                <span>原片　{clock(stop)} → {clock(start)}</span></summary>
                <div class="pair"><section><small>剪口前 · 原片 {clock(stop)}</small>
                <p>{e(prior.get("ending_excerpt") or prior["semantic_basis"])}</p></section>
                <section><small>剪口后 · 原片 {clock(start)}</small>
                <p>{e(keep["semantic_basis"].split(" · ", 1)[-1])}</p></section></div>
                <small>对照原片复听两侧，特别注意语气、停顿和问答关系。</small></details>""")
        tip = e(f'{i+1} · 原片 {clock(start)} 到 {clock(end)}')
        spans.append(f'<span title="{tip}" style="flex-grow:{max(float(end-start), .01):.4g}">'
                     f'{str(i+1).zfill(2) if len(keeps) <= 14 else ""}</span>')
        offset += end - start
    checks = "".join(f'<li><time>原片 {stamp(item["source_range_sec"][0])} – '
                     f'{stamp(item["source_range_sec"][1])}</time>{e(item["reason"])}</li>'
                     for item in audit.get("relisten_ranges", []))
    return f"""<div class="map">
    <div class="spread"><b>原片选段 · {len(keeps)} 段</b><small>保留时长　{clock(offset)}</small></div>
    <div class="strip" aria-hidden="true">{''.join(spans)}</div>
    <div class="spread"><b>跳剪位置</b><small>点击展开前后两句 · 左侧为累计选段时间</small></div>
    {''.join(cuts) or '<p>这些原片选段连续相接。</p>'}
    <details><summary>复听清单 · {len(audit.get("relisten_ranges", []))} 处</summary>
    <ol>{checks or '<li>没有标出特定位置，仍需完整复听。</li>'}</ol></details>
    </div>"""


STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f4f4ed;color:#102f30;font:16px/1.5 "Microsoft YaHei UI",system-ui,sans-serif;
overflow-wrap:anywhere;font-variant-numeric:tabular-nums}header{background:#103434;color:#f5f4e8}
header>div,main{max-width:1176px;margin:auto;padding:0 clamp(18px,4vw,52px)}
header>div,.spread{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
header>div{height:66px}header b{font:700 21px Arial;letter-spacing:.3px}header span{color:#cceceb;font-size:14px}
header i{display:inline-block;border-left:10px solid #d4f876;border-top:7px solid transparent;border-bottom:7px solid transparent;
margin-right:10px}main{padding-top:32px;padding-bottom:70px}h1{font-size:clamp(26px,3.7vw,42px);margin:0;letter-spacing:-.025em}
small,time{display:block;color:#46645b;font-size:14px}main>.spread{margin-bottom:22px}
.tabs,.pair{display:grid;grid-template-columns:1fr 1fr;gap:16px}
label,article{border:1px solid #cbd7cd;background:#fffefa;border-radius:13px}
label{cursor:pointer;padding:20px 23px;position:relative}label:hover{border-color:#007269}
label strong{font-size:18px}.badge{border:1px solid #c6d7cc;width:36px;line-height:34px;text-align:center;
font-family:Arial;font-size:22px;font-weight:700;display:inline-block;margin-right:12px;border-radius:9px}
label p{font-size:clamp(18px,2vw,23px);line-height:1.55;font-weight:550;letter-spacing:.01em;margin:13px 0 11px}
.len{font-size:18px;font-weight:650}input[type=radio]{position:absolute;opacity:0;height:1px;width:1px}
#optA:checked~.tabs label[for=optA],#optB:checked~.tabs label[for=optB]{background:#104d49;color:white;border-color:#104d49}
#optA:checked~.tabs label[for=optA] small,#optB:checked~.tabs label[for=optB] small{color:#ccdfd6}
#optA:checked~.tabs label[for=optA] .badge,#optB:checked~.tabs label[for=optB] .badge{background:#d4f876;color:#183a32;border-color:#d4f876}
#optA:focus-visible~.tabs label[for=optA],#optB:focus-visible~.tabs label[for=optB],summary:focus-visible{outline:3px solid #d76d25;outline-offset:3px}
article{display:none;margin:16px 0 20px;padding:23px 25px}
#optA:checked~#panelA,#optB:checked~#panelB{display:block}
.strip{display:flex;gap:3px;overflow:hidden;border-radius:6px;height:36px;margin:13px 0 22px;background:#f6f7f0}
.strip span{background:#d4eddd;color:#174b43;font:600 14px/36px Arial;text-align:center;min-width:0;flex-basis:0;overflow:hidden}
.strip span:nth-child(3n+1){background:#a2d3c1}.strip span:first-child{background:#216e61;color:#fff}
.map b{font-size:17px}.map .spread+details{margin-top:12px}
details{border-top:1px solid #d4ded6;padding:13px 0}summary{cursor:pointer;font-weight:600;color:#125e50}
details[open]>summary{margin-bottom:12px}.cut summary{font-weight:500}.cut b{font:600 17px Consolas,monospace;margin:0 16px 0 4px}
.cut summary span{float:right;color:#6a532c;font-size:16px}.pair{gap:5px;margin-bottom:8px}
.pair section{background:#f1f4eb;padding:16px 20px;border-radius:7px}.pair section+section{background:#e0eee7}
.pair p{margin:5px 0;font-size:19px;line-height:1.55}dt,time{font-weight:650}dd{margin:3px 0 16px}
li{margin:0 0 1.1em}ol,ul{padding-left:1.25em}li p{margin:.3em 0}aside{font-size:15px;color:#476159}
h2{font-size:19px}code{color:#805622}p{max-width:75ch}
.delta{margin:12px 0}.beats{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,200px),1fr));gap:12px;padding:0;list-style:none}
.beats li{margin:0;padding:10px 14px;border-left:3px solid #7bb69e;background:#f1f4eb}
@media(max-width:660px){.tabs,.pair{grid-template-columns:1fr;gap:10px}label,article{padding:16px}.cut summary span{float:none;display:block;margin-left:17px}header>div{height:auto;padding-block:14px}.strip{gap:1px}main{padding-top:20px}}
@media print{article{display:block}details>*{display:block}label{color:#123!important;background:none!important}header{color:#113;background:none}}
"""


def render_options(brief, title):
    opts = brief["structural_options"]
    comp = opts["option_comparison"]
    cards, tabs = [], []
    selected_letter = "A"
    for label, opt in zip(("A", "B"), opts["options"]):
        oid = opt["option_id"]
        audit = opts["coherence_audits"][oid]
        fit = comp["duration_fit"][oid]
        span = f'{fit["actual_sec"]:g} 秒'
        if fit.get("speech_sec") is not None:
            span += f' · 其中对白 {fit["speech_sec"]:g} 秒'
        if fit["target_sec"]:
            span += f' / 目标 {fit["target_sec"]:g} 秒'
        if fit["status"] not in {"ON_TARGET", "UNSPECIFIED"}:
            span += " · 未达到时长目标"
        selected = " · 导入时选择" if oid == brief["selected_option_id"] else ""
        topic_check = (opts.get("topic_check") or {}).get("options", {}).get(oid, {})
        markers = topic_check.get("anchors", [])
        if markers:
            anchors = "<details open><summary>必须保留的原声</summary><ol>" + "".join(
                f'<li><time>{e(mark["keep_id"])} · {", ".join(stamp(t) for t in mark["at"])}</time>'
                f'<p>{e(mark["excerpt"])}</p></li>' for mark in markers) + "</ol></details>"
        elif topic_check.get("no_goal_terms_found"):
            anchors = ("<p><b>选段未匹配到主题关键词。</b> 系统不会自动翻译。请核实核心问答，"
                       "可在导入时用 <code>--anchor-second</code> 标出必留原声。</p>")
        else:
            anchors = ""
        decisions = "".join(
            f'<li><time>{stamp(k["in_sec"])} – {stamp(k["out_sec"])}</time>'
            f'<strong>{e(k["purpose"])}</strong><p>{e(k["semantic_basis"])}</p>'
            f'<small>{e(k["cut_why"])}</small></li>' for k in opt["keeps"])
        risks = []
        for d in audit["defects"]:
            fix = d.get("restore_segment")
            timing = f' · 原片 {stamp(fix["start"])} – {stamp(fix["end"])}' if fix else ""
            risks.append(f'<li><b>{e(d["at_keep_id"])}{timing}</b> {e(d["detail"])} '
                         f'{e(d["why_restore"])}</li>')
        if selected:
            selected_letter = label
        tabs.append(f"""<label for="opt{label}"><div class="spread"><strong>
        <span class="badge">{label}</span>{'顺着时间讲' if label == 'A' else '换个开场'}</strong>
        <span class="len">{fit["actual_sec"]:g} 秒</span></div>
        <p>{e(opt["opening_hook"])}</p><small>开场取自 {clock(opt["keeps"][0]["in_sec"])}　
        ·　{len(opt["keeps"])} 段　·　复听 {len(audit.get("relisten_ranges", []))} 处</small></label>""")
        cards.append(f"""
        <article id="panel{label}">
          {story_map(topic_check)}
          {cut_map(opt, audit)}
          {context_map(topic_check)}
          {focus_map(topic_check)}
          <details><summary>叙事思路与时长</summary>
          <small>{label} 版{selected}</small><h2>{e(opt["title"])}</h2>
          <strong>{span}</strong>
          <p>{e(opt["narrative_thesis"])}</p>{anchors}
          <dl><dt>开场</dt><dd>{e(comp["opening_diff"][oid])}</dd>
          <dt>结尾</dt><dd>{e(comp["ending_diff"][oid])}</dd>
          <dt>对白覆盖 / 受访者本人 / 说话人未知</dt>
          <dd>{pct(comp['original_audio_ratio'][oid])} / {pct(comp['interviewee_voice_ratio'][oid])} /
              {pct(comp['unknown_speaker_ratio'][oid])}</dd></dl></details>
          <details><summary>连贯性检查 · {audit['fail_count']} 项错误，{audit['warn_count']} 项提醒</summary>
          <ul>{''.join(risks) or '<li>未检出文本风险，仍需复听。</li>'}</ul></details>
          <details><summary>原片选段和剪口理由 · {len(opt['keeps'])} 段</summary>
          <ol>{decisions}</ol></details>
        </article>""")
    return f"""<!doctype html><html lang="zh-Hans"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
    <title>{e(title)} · 访谈结构对比</title>
    <style>{STYLE}</style><body><header><div><b><i></i>Director</b><span>访谈工作室　/　文字方案</span></div></header>
    <main><div class="spread"><h1>两种剪法</h1><small>{e(title)} · 选择开场，查看剪口</small></div>
    {discovered_topics(opts.get("topic_check") or {})}
    <input type="radio" id="optA" name="pick" aria-label="查看 A 版" {"checked" if selected_letter == 'A' else ""}>
    <input type="radio" id="optB" name="pick" aria-label="查看 B 版" {"checked" if selected_letter == 'B' else ""}>
    <div class="tabs">{''.join(tabs)}</div>{differences(opts)}{''.join(cards)}
    <aside><b>仅供比较</b>　切换卡片不会改动原先选择的 {selected_letter} 版。请回到工作室选择试剪方案。
    <p>{e(opts["recommendation_reason"])}</p>
    <p>{e(comp["ratio_basis"])} 请复听衔接，核对人物身份和原意。</p></aside></main></body></html>"""
