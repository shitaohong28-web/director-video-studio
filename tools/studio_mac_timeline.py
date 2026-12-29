"""Editable Mac handoff. Read the authenticated trial and map frame numbers to rational FCPXML."""
from __future__ import annotations

from fractions import Fraction as F
import hashlib
import secrets
import xml.etree.ElementTree as ET

import studio_agent as agent
import studio_agent_preview as preview
from studio_material_preview import timeline


def _time(seconds):
    return f"{seconds.numerator}/{seconds.denominator}s" if seconds.denominator != 1 else f"{seconds.numerator}s"


def fcpxml(plan, measured, source):
    """FCPXML 1.7 for one local video asset with original sound, fixed rate and zero start."""
    settings = plan["chunk_cache"]["render_settings"]
    fps = F(settings["fps_rational"])
    dims = [settings[key] for key in ("width", "height")]
    if (any(type(x) is not int or not 0 < x <= 16384 for x in dims)
            or not 0 < fps <= 240 or fps.numerator > 2**31-1
            or not source.is_absolute() or measured["fps_rational"] != str(fps)):
        raise ValueError("请核对原片分辨率与帧率。")
    runs, frames = timeline(plan, fps)
    clock = measured["source_clock"]
    count = clock["frame_count"]
    if (type(count) is not int or count <= 0 or count >= 2**31 or frames != measured["frame_count"]
            or any(row["out_frame"] > count for row in runs)
            or clock["sha256"] != plan["source_hash"] or clock["grid"]["status"] != "PASS"
            or F(clock["grid"]["rate"]) != fps):
        raise ValueError("时间线和实测帧数不一致，已停止导出。")
    root = ET.Element("fcpxml", version="1.7")
    res = ET.SubElement(root, "resources")
    ET.SubElement(res, "format", id="r1", width=str(dims[0]), height=str(dims[1]),
                  frameDuration=_time(1/fps))
    ET.SubElement(res, "asset", id="r2", name="Original", start="0s", duration=_time(count/fps),
                  src=source.as_uri(), format="r1", hasVideo="1", hasAudio="1")
    event = ET.SubElement(root, "event", name="Director")
    project = ET.SubElement(event, "project", name="Interview")
    seq = ET.SubElement(project, "sequence", format="r1", duration=_time(frames/fps),
                        tcStart="0s", tcFormat="NDF")
    spine = ET.SubElement(seq, "spine")
    for i, run in enumerate(runs, 1):
        ET.SubElement(spine, "asset-clip", ref="r2", name=f"Cut {i:02d}",
                      offset=_time(run["program_frame"]/fps), start=_time(run["in_frame"]/fps),
                      duration=_time((run["out_frame"] - run["in_frame"])/fps))
    return (b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n'
            + ET.tostring(root, encoding="utf-8") + b"\n")


def save(workspace, view):
    root = agent._workspace(workspace)
    rid = view["run_id"]
    agent._validate("studio_summary", {"run_id": rid})
    run = root / "runs" / rid
    if preview.preview_summary(root, run) != view or view["status"] != "DRAFT_ONLY":
        raise ValueError("请重新核对试剪任务。")
    body = preview._load_receipt(root, run)
    paths = preview._outputs(run)
    def read(name):
        data = agent._read(paths[name], agent.MAX_REPORT)
        if hashlib.sha256(data).hexdigest() != body["files_sha256"][name]:
            raise ValueError("任务已变化，未导出。")
        return data
    plan, report = (agent._decode(read(name)) for name in ("draft", "report"))
    source = preview._local(plan["source"])
    if (source.suffix.lower() not in {".mov", ".m4v", ".mp4"} or preview._sha(source) != plan["source_hash"]
            or report["source_sha256"] != plan["source_hash"]):
        raise ValueError("需要与试剪一致的原始 MOV、M4V 或 MP4 文件。")
    xml = fcpxml(plan, report["measurements"], source)
    srt = read("subtitles")
    parent = root.parent / "timelines"
    agent._directory(parent, create=True)
    dest = parent / (rid + "-" + secrets.token_hex(5))
    dest.mkdir(mode=0o700)
    preview._exclusive(dest / "Interview.srt", srt)
    preview._exclusive(dest / "Interview.fcpxml", xml)
    return dest
