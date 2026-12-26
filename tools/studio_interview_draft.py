"""Continue a local transcript import with an explicitly authorized source.

This step creates only a draft. It cannot approve, render, finalize or publish.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
for subdir in ("tools", "modules/video-director-agent", "modules/video-reviewer-agent"):
    sys.path.insert(0, str(ROOT / subdir))

import media_policy
import director as vd
import plan_drafter
import video_workflow as wf
from revision_transaction import require_local


def validate_import(folder, media, digest):
    research = vd.read(require_local(folder, "imported_research.json"))
    meta = research.get("meta") or {}
    url = "local://sha256/" + digest
    if (meta.get("origin") != "local_user_import" or not meta.get("imported_media")
            or meta.get("source_url") != url or Path(meta["imported_media"]).resolve() != media):
        raise ValueError("原片与导入记录不一致。请在新目录使用 --media 导入同一原片。")
    if meta.get("timing_basis") != "transcript":
        raise ValueError("请使用与原片对应的完整时间码。")
    job = require_local(folder, "jobs/vd-" + hashlib.sha256(url.encode()).hexdigest()[:24])
    manifest = vd.read(require_local(job, "job_manifest.json"))
    snapshot = require_local(job, "research/run.json")
    stage = manifest["stages"]["research"]
    if (manifest["source_url"] != url or stage["status"] != "DONE"
            or stage["output_hashes"].get(str(snapshot)) != wf.sha256_file(snapshot)
            or vd.read(snapshot) != research):
        raise ValueError("访谈研究已变化，请核对原片、转录和任务。")
    if any((job / name).exists() for name in (wf.PLAN_NAME, "FINAL_MASTER.mp4", "REVIEW_MASTER.mp4")):
        raise ValueError("此任务已经进入制作阶段，不能重新登记原片。")
    return job, research


def selected_brief(folder, research, option=None):
    path = require_local(folder, "edit_brief.json")
    if wf.sha256_file(path) != research["meta"].get("brief_sha256"):
        raise ValueError("双方案文件与已登记的转录不一致，请使用原始导入目录或重新导入。")
    brief = vd.read(path)
    choices = brief["structural_options"]["options"]
    if len(choices) != 2 or brief.get("selected_option_id") not in {row["option_id"] for row in choices}:
        raise ValueError("缺少可供选用的双结构方案。")
    if option:
        brief["selected_option_id"] = choices[0 if option == "A" else 1]["option_id"]
    return brief


def source_transcript(job, research):
    """The shared cache consumes segments/words at the top level, never the research envelope."""
    raw = research["transcript"]
    segments = raw["segments"]
    words = plan_drafter._lexical_words(research)
    ordered = sorted(words, key=lambda w: (wf.parse_rational(w["start"]), wf.parse_rational(w["end"])))
    # Only claim full word coverage if every spoken row has its own complete, aligned tokens.
    rows = plan_drafter._normalize_transcript_rows(research)
    spoken = [r for r in rows if plan_drafter._is_lexical(r["text"])]
    complete = bool(ordered and spoken) and all(
        plan_drafter._whole_row_words(r, r["start"], r["end"], ordered) for r in spoken
    ) and "".join(wf._spoken_text(r["text"]) for r in spoken) == "".join(
        wf._spoken_text(w["word"]) for w in ordered)
    payload = {"segments": segments, "words": ordered if complete else []}
    path = require_local(job, "research/imported_transcript.json")
    if path.exists():
        if vd.read(path) != payload:
            raise ValueError("转录缓存输入已改变，请核对此次导入。")
    else:
        with path.open("x", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    return path, (path if complete else None)


def translation_template(plan):
    rows = [e for e in plan["entities"] if e["type"] == "SUBTITLE"]
    return dict(version=1, source_sha256=plan["source_hash"], cues_sha256=wf.sha256_json(rows),
                groups=[dict(ids=[e["id"]], original=e["text"], zh="") for e in rows])


def with_translations(plan, document):
    """Add timed Chinese lines without replacing any English source words."""
    import copy, re
    from fractions import Fraction
    from interview_captions import _lines
    from subtitle_guard import display_units, audit_subtitles
    baseline = translation_template(plan)
    settings = plan["chunk_cache"]["render_settings"]
    if (settings["width"] * 9 != settings["height"] * 16 or not isinstance(document,dict)
            or any(document.get(k) != baseline[k] for k in ("version","source_sha256","cues_sha256"))):
        raise ValueError("双语稿与草稿不匹配。请用本次 16:9 访谈的翻译模板。")
    groups = document.get("groups")
    source = [e for e in plan["entities"] if e["type"]=="SUBTITLE"]
    if not isinstance(groups,list) or not groups or len(source) != len(plan["entities"]):
        raise ValueError("双语稿需要逐条对应的对白字幕。")
    edges = {Fraction(str(s["program_in_sec"])) for s in wf.active_keep_segments(plan)}
    rows, pos = [], 0
    for n, group in enumerate(groups,1):
        ids = group.get("ids") if isinstance(group,dict) else None
        if not isinstance(ids,list) or not 1 <= len(ids) <= 3:
            raise ValueError(f"第 {n} 组需要 1–3 个连续的原字幕编号。")
        src = source[pos:pos+len(ids)]
        if ids != [x["id"] for x in src]:
            raise ValueError(f"第 {n} 组跳过、重复或更换了原字幕。")
        start, stop = src[0]["start"], src[-1]["end"]
        for a,b in zip(src,src[1:]):
            x, y = Fraction(str(a["end"])), Fraction(str(b["start"]))
            if (not 0 <= y-x <= Fraction(1,10) or any(x <= t <= y for t in edges)
                    or b["text"].lstrip().startswith((">>","—","–","-"))
                    or re.search(r"[?？!！]\s*$",a["text"])):
                raise ValueError(f"第 {n} 组不能跨剪口、停顿或合并不同话轮。")
        english = " ".join(" ".join(x["text"].split()) for x in src)
        if "original" in group and " ".join(str(group["original"]).split()) != english:
            raise ValueError(f"第 {n} 组原文发生了变化，请核对翻译。")
        en = _lines(english.split(), 24)
        zh = group.get("zh")
        if (not en or not isinstance(zh,str) or not zh.strip() or len(zh.splitlines()) > 2
                or any(not line.strip() or display_units(line) > 23 for line in zh.splitlines())
                or not re.search(r"[\u3400-\u9fff]",zh)
                or any(c in zh+english for c in ("\0","{","}","\\","\r"))):
            raise ValueError(f"第 {n} 组翻译为空、行太长或有不支持的格式。请用纯文字，中文每行最多 23 字。")
        for lang,style,text in (("ZH","Chinese",zh.strip()),("EN","English",en)):
            rows.append(dict(id=f"Q{n:03d}_{lang}",type="SUBTITLE",style=style,text=text,start=start,end=stop))
        pos += len(src)
    if pos != len(source):
        raise ValueError("双语稿未覆盖全部原字幕。")
    revised = copy.deepcopy(plan)
    revised.update(entities=rows,caption_layout="zh_above_en_v1")
    prov = revised["draft_provenance"]
    prov["translation"] = dict(input_sha256=wf.sha256_json(document), cue_pairs=len(groups),
                               automatic_translation=False, source_cues_sha256=baseline["cues_sha256"])
    audit = audit_subtitles(None, revised, max_units_per_line=24, fps=float(Fraction(settings["fps_rational"])))
    if audit["error_count"]:
        raise ValueError("双语字幕时间或格式不合格，请核对翻译。")
    prov["subtitle_audit_summary"].update(warning_count=audit["warning_count"], error_count=0)
    return revised


def main():
    media_policy.require_isolated()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rights-basis", required=True, help="本人获得本机试剪授权的依据")
    p.add_argument("--timebase-evidence", required=True, help="确认字幕与原片共用零点和时间轴的事实依据")
    p.add_argument("--option", choices=("A", "B"), help="看过 compare.html 后可在生成草稿前选择另一方案")
    p.add_argument("--preview", action="store_true", help="同时制作待本人看听的原声素材预览，不进入正式渲染")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--prepare-bilingual", action="store_true", help="导出 bilingual.json 翻译模板，暂不出草稿")
    mode.add_argument("--bilingual", action="store_true", help="使用已填好的 bilingual.json，在英文上方添加中文")
    args = p.parse_args()
    if args.prepare_bilingual and args.preview:
        raise ValueError("先导出并填写翻译模板，再用 --bilingual --preview 预览。")
    if not args.rights_basis.strip() or not args.timebase_evidence.strip():
        raise ValueError("须提供本机剪辑授权及时间轴核对依据。")
    folder = Path(os.environ["VIDEO_STUDIO_OUTPUT_ROOT"]).resolve(strict=True)
    media = Path(os.environ["VIDEO_IMPORT_SOURCE"]).resolve(strict=True)
    digest = wf.sha256_file(media)
    job, research = validate_import(folder, media, digest)
    draft = require_local(folder, "draft_plan.json")
    if draft.exists() and not args.preview:
        raise ValueError("已存在草稿，请先保留或更名。")
    with vd.lock(job):
        job, research = validate_import(folder, media, digest)
        brief = selected_brief(folder, research, args.option)
        d = vd.Director(job)
        rights = {"editable": True, "basis": args.rights_basis, "scope": "isolated_test",
                  "public_distribution_authorized": False, "cloud_media_upload_authorized": False}
        clock = {"verified": True, "kind": "local_master", "offset_seconds": 0,
                 "evidence": args.timebase_evidence}
        transcript, words = source_transcript(job, research)
        if (job / "source_manifest.json").is_file():
            existing = vd.read(require_local(job, "source_manifest.json"))
            if (existing.get("transcript_path") != str(transcript)
                    or existing.get("words_path") != (str(words) if words else None)
                    or existing.get("sha256") != digest or existing.get("rights") != rights
                    or existing.get("timebase") != clock or Path(existing["media_path"]).resolve() != media):
                raise ValueError("原片或授权依据变更，请保留原任务并另建目录。")
        else:
            d.register(str(media), rights, clock, transcript=str(transcript), words=str(words) if words else None)
        if not d.source():
            raise ValueError("登记或媒体探测未通过，请检查任务报告。")
        probe = vd.read(job / "source_manifest.json")["probe"]
        if float(research["meta"]["duration_seconds"]) > float(probe["duration"]) + 1 / float(probe["fps"]):
            raise ValueError("字幕时间超出原片，请核对原片版本。")
        d.asr()
        cache = d.asr()
        if (cache.get("cache") != "HIT" or cache.get("source_hash") != digest
                or vd.read(Path(cache["path"]) / "segments.json") != research["transcript"]["segments"]):
            raise ValueError("原始转录登记后未能按原片摘要读回。")
        brief["chunk_cache"] = {"enabled": True, "render_settings": {
            key: probe[key] for key in ("width", "height", "fps", "fps_rational")}}
        brief["material_preview_only"] = True
        # Allow a balanced two-line wrap on widescreen, without estimating
        # missing word timestamps. The shipped readability limit is 20 units.
        if probe["width"] * 9 == probe["height"] * 16:
            brief.setdefault("subtitle_max_units_per_line", 19.0)
        plan = plan_drafter.draft_plan(job, brief)
        if args.prepare_bilingual:
            target = require_local(folder, "bilingual.json")
            with target.open("x",encoding="utf-8") as f:
                json.dump(translation_template(plan),f,ensure_ascii=False,indent=2)
            print(json.dumps(dict(status="DRAFT_ONLY", bilingual_template=str(target), preview=None)))
            return
        if args.bilingual:
            plan = with_translations(plan,vd.read(require_local(folder,"bilingual.json")))
        if plan["source_hash"] != digest or wf.sha256_file(media) != digest:
            raise ValueError("原片已变化，无法生成草稿。")
        if wf.validate_plan(plan):
            raise ValueError("计划校验失败，请检查选段。")
        d.validate(plan, material_preview=True)
        if draft.exists():
            if not args.preview or vd.read(draft) != plan:
                raise ValueError("已有草稿与当前生成结果不一致，请保留原任务。")
        else:
            with draft.open("x", encoding="utf-8") as f:
                json.dump(plan, f, ensure_ascii=False, indent=2)
        preview = None
        if args.preview:
            from studio_material_preview import audition
            preview = audition(folder, plan, media, draft)
    print(json.dumps({"status": "DRAFT_ONLY", "draft": str(draft), "job": str(job),
                      "selected_option_id": plan["structural_options"]["selected_option_id"],
                      "source_sha256": digest, "duration": plan["total_target_sec"],
                      "transcript_cache": cache["cache"], "word_level_status": cache["word_level_status"],
                      "subtitle_audit": plan["draft_provenance"]["subtitle_audit_summary"],
                      "human_approval": False, "media_rendered": bool(preview), "material_preview": preview,
                      "review_master_rendered": False, "final": False,
                      "next": "核对选段和原声，完成导演创作方案与人工素材审核。"}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (vd.DirectorError, KeyError, RuntimeError, ZeroDivisionError) as exc:
        raise ValueError(f"访谈草稿已停止。{exc}") from exc
