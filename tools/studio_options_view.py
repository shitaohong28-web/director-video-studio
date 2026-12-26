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


def render_options(brief, title):
    opts = brief["structural_options"]
    comp = opts["option_comparison"]
    cards = []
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
        cards.append(f"""
        <article>
          <small>{label} 版{selected}</small><h2>{e(opt["title"])}</h2>
          <strong>{span}</strong>
          <p>{e(opt["narrative_thesis"])}</p>{anchors}
          <dl><dt>开场</dt><dd>{e(comp["opening_diff"][oid])}</dd>
          <dt>结尾</dt><dd>{e(comp["ending_diff"][oid])}</dd>
          <dt>对白覆盖 / 受访者本人 / 说话人未知</dt>
          <dd>{pct(comp['original_audio_ratio'][oid])} / {pct(comp['interviewee_voice_ratio'][oid])} /
              {pct(comp['unknown_speaker_ratio'][oid])}</dd></dl>
          <details><summary>连贯性检查 · {audit['fail_count']} 项错误，{audit['warn_count']} 项提醒</summary>
          <ul>{''.join(risks) or '<li>未检出文本风险，仍需复听。</li>'}</ul></details>
          <details open><summary>原片选段和剪口理由 · {len(opt['keeps'])} 段</summary>
          <ol>{decisions}</ol></details>
        </article>""")
    return f"""<!doctype html><html lang="zh-Hans"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
    <title>{e(title)} · 访谈结构对比</title>
    <style>
    *{{box-sizing:border-box}}body{{background:#f3f2ed;color:#1e2c2a;max-width:1180px;
      margin:auto;padding:4vw;font:16px/1.65 system-ui,"Microsoft YaHei",sans-serif;overflow-wrap:anywhere}}
    main{{display:grid;gap:18px;grid-template-columns:1fr 1fr}}
    article{{background:white;border:1px solid #d2dcd6;border-radius:14px;padding:clamp(16px,2vw,30px);min-width:0}}
    h1,h2{{line-height:1.35;margin:.45em 0}}time,small{{display:block;color:#425f56;font-size:.9rem}}
    dt,time,summary{{font-weight:600;color:#075b53}}dd{{margin:0 0 1em}}
    details{{border-top:1px solid #dae3de;padding:1em 0}}summary{{cursor:pointer}}
    li{{margin-bottom:1.35em}}ol,ul{{padding-left:1.25em}}li p{{margin:.35em 0}}
    @media(max-width:760px){{main{{grid-template-columns:1fr}}}}
    </style><body><header><small>DIRECTOR　/　访谈选段　·　仅文字分析</small>
    <h1>{e(title)}</h1><p>{e(opts["recommendation_reason"])}</p>
    <p>{e(comp["ratio_basis"])} 选段使用原片时间。请复听衔接，核对人物身份和原意。</p></header>
    <main>{''.join(cards)}</main></body></html>"""
