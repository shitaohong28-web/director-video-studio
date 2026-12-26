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
          {cut_map(opt, audit)}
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
    <input type="radio" id="optA" name="pick" aria-label="查看 A 版" {"checked" if selected_letter == 'A' else ""}>
    <input type="radio" id="optB" name="pick" aria-label="查看 B 版" {"checked" if selected_letter == 'B' else ""}>
    <div class="tabs">{''.join(tabs)}</div>{''.join(cards)}
    <aside><b>仅供比较</b>　切换卡片不会改动原先选择的 {selected_letter} 版。请回到工作室选择试剪方案。
    <p>{e(opts["recommendation_reason"])}</p>
    <p>{e(comp["ratio_basis"])} 请复听衔接，核对人物身份和原意。</p></aside></main></body></html>"""
