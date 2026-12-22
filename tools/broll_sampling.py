"""Explicit local B-roll conform. Never waive the ordinary T04 cadence gate."""
from fractions import Fraction
from pathlib import Path
import re
import uuid

import chunk_cache as cache
from revision_transaction import require_local
from t04_sampling import (build_receipt, encoder_observation_args, inspect_source,
                          video_filter_prefix)
from workflow_orchestrator import heavy_operation


_JOIN_EFFECT = "primary-join-effect-v1"


def _time(value, fps):
    seconds = Fraction(str(value))
    if type(value) is float:
        exact = round(seconds*fps)/fps
        if float(exact) == value:
            return exact
    return seconds


def _grid(start, end, fps):
    left, right = _time(start,fps), _time(end,fps)
    if not 0 <= left < right or (left*fps).denominator != 1 or (right*fps).denominator != 1:
        raise ValueError("B-roll placement requires positive duration and exact target-frame boundaries")
    return int((right-left)*fps)


def _placement(entity, fps):
    """Resolve aliases before asking whether the caller requires frame alignment."""
    start_keys = [k for k in ("start", "start_sec", "timeline_start") if entity.get(k) is not None]
    end_keys = [k for k in ("end", "end_sec", "timeline_end") if entity.get(k) is not None]
    dur_keys = [k for k in ("duration", "target_sec") if entity.get(k) is not None]
    if len(start_keys) != 1 or (len(end_keys) + len(dur_keys)) != 1:
        raise ValueError("B-roll placement requires unambiguous start and end/duration bounds")
    left = _time(entity[start_keys[0]], fps)
    if end_keys:
        right = _time(entity[end_keys[0]], fps)
    else:
        dur = _time(entity[dur_keys[0]], fps)
        right = left + dur
    if not 0 <= left < right:
        raise ValueError("invalid entity placement")
    return left, right


def entity_bounds(entity, fps):
    """统一解析 prepared B-roll 实体的起止精确帧边界（兼容合法别名，拒绝矛盾或不支持字段）。"""
    left, right = _placement(entity, fps)
    return left, right, _grid(left, right, fps)


def _join_pool(plan, input_id):
    """Match source_path's selection without opening a file during projection."""
    refs = plan.get("references") or []
    ref = next((r for r in refs if r.get("required")), refs[0] if refs else {})
    source = plan.get("source") or ref.get("source")
    if (not isinstance(source, str) or not source.strip() or ".." in Path(source).parts
            or not re.fullmatch("[a-f0-9]{64}", plan.get("source_hash", ""))):
        raise ValueError("primary dissolve requires one identified Pool")
    if refs:
        matches = [r for r in refs if r.get("id") == input_id] if input_id is not None else [ref]
        if (len(matches) != 1 or Path(matches[0].get("source") or "") != Path(source)
                or matches[0].get("sha256", plan["source_hash"]) != plan["source_hash"]):
            raise ValueError("primary references do not identify the same Pool")
    return Path(source).as_posix()


def _join_anchor(row, rate):
    spec = row.get("spec") or {}
    if (row.get("source") != "edit" or set(spec) - {"input_id", "in_sec", "out_sec"}
            or str(row.get("decision", row.get("edit_decision"))).upper() != "KEEP"):
        raise ValueError("primary dissolve requires unmodified KEEP trims")
    first, stop = _time(spec["in_sec"], rate), _time(spec["out_sec"], rate)
    start, duration = _time(row["program_in_sec"], rate), _time(row["target_sec"], rate)
    if _grid(first, stop, rate) != _grid(start, start+duration, rate):
        raise ValueError("primary dissolve requires exact unit speed")
    return {"id":row["id"], "input_id":spec.get("input_id"),
            "program_frames":[int(start*rate), int((start+duration)*rate)],
            "source_frames":[int(first*rate), int(stop*rate)]}


def _join_entities(plan, identifier, start, end, rate, entity):
    own = False
    for row in plan.get("entities", []):
        if row.get("id") == identifier:
            if (own or entity is None or any(row.get(k) != entity.get(k) for k in
                    ("type","source","effect","primary_join","prepared_sampling"))
                    or entity_bounds(row, rate) != entity_bounds(entity, rate)):
                raise ValueError("conflicting primary dissolve ID")
            own = True
            continue
        if row.get("type") == "TRANSITION":
            raise ValueError("cannot combine a primary dissolve with a native transition")
        # Untimed track declarations have no independent placement.
        if row.get("type") != "BROLL" and not any(k in row for k in ("start","start_sec","timeline_start")):
            continue
        left, right = _placement(row, rate)
        if left < end and start < right:
            raise ValueError("primary dissolve overlaps another entity")


def _join_recipe(plan, left_id, right_id, frames, rate, identifier, entity=None):
    """Recompute cut ownership from the active Plan, never from a previous receipt."""
    from t04_contract import SamplingContractError, declared_sampling
    if not isinstance(plan, dict):
        raise ValueError("primary dissolve requires the active Plan")
    ids = (left_id, right_id, identifier)
    if (type(frames) is not int or frames < 2 or frames % 2
            or any(not isinstance(i, str) or not i.strip() for i in ids) or len(set(ids)) != 3):
        raise ValueError("primary dissolve requires distinct IDs and a positive even frame count")
    try:
        if declared_sampling(plan) is not None:
            raise ValueError("primary dissolve requires original Pool cadence")
        config = plan.get("chunk_cache") or {}
        timing = config.get("timing_contract") or {}
        settings = config.get("render_settings") or {}
        configured = settings.get("fps_rational", settings.get("fps"))
        if any(cache.rational_fps(fps) != rate for fps in (timing.get("fps"), configured) if fps is not None):
            raise ValueError("primary dissolve FPS conflicts with the Plan")
        existing = [row.get("id") for row in plan["segments"]]
        if existing.count(left_id) != 1 or existing.count(right_id) != 1 or identifier in existing:
            raise ValueError("primary dissolve segment IDs are missing or ambiguous")
        keeps = cache.primary_segments(plan)
        index = next((i for i,row in enumerate(keeps) if row.get("id") == left_id), None)
        if index is None or index+1 >= len(keeps) or keeps[index+1].get("id") != right_id:
            raise ValueError("primary dissolve requires adjacent KEEP segments in Program order")
        left, right = [_join_anchor(row, rate) for row in keeps[index:index+2]]
        cut = left["program_frames"][1]
        half = frames//2
        start, end = cut-half, cut+half
        if left["source_frames"][1] == right["source_frames"][0]:
            raise ValueError("primary dissolve would select the identical picture twice")
        if (right["program_frames"][0] != cut or left["input_id"] != right["input_id"]
                or start < left["program_frames"][0] or end > right["program_frames"][1]
                or right["source_frames"][0] < half):
            raise ValueError("primary dissolve requires contiguous same-Pool trims with sufficient handles")
        for i, row in enumerate(keeps):
            if (i not in (index, index+1) and _time(row["program_in_sec"],rate) < end/rate
                    and _time(row["program_in_sec"],rate) + _time(row["target_sec"],rate) > start/rate):
                raise ValueError("another primary segment owns part of this dissolve")
        source = _join_pool(plan, left["input_id"])
        _join_entities(plan, identifier, start/rate, end/rate, rate, entity)
    except (SamplingContractError, cache.ChunkCacheError, AttributeError, KeyError, TypeError,
            IndexError, ZeroDivisionError) as exc:
        raise ValueError(f"unverifiable primary dissolve: {exc}") from exc
    centers = (left["source_frames"][1], right["source_frames"][0])
    return {"version":"primary-join-v1", "id":identifier, "left_id":left_id, "right_id":right_id,
            "fps":str(rate), "frames":frames, "cut_frame":cut, "program_frames":[start,end],
            "source_frames":[[c-half,c+half] for c in centers], "anchors":[left,right],
            "pool_source":source, "pool_sha256":plan["source_hash"], "audio":"hard_cut"}


@heavy_operation
def prepare_cut_dissolve(project, plan, *, left_id, right_id, frames, fps, identifier=None):
    """Return one full-frame prepared overlay. Neither the Plan nor its audio cuts are edited."""
    project = Path(project).resolve()
    rate = cache.rational_fps(str(fps) if isinstance(fps, Fraction) else fps)
    if identifier is None:
        identifier = f"JOIN-{left_id}-{right_id}"
    join = _join_recipe(plan, left_id, right_id, frames, rate, identifier)
    source = join["pool_source"]
    raw = require_local(project, source)
    start, end = join["program_frames"]
    first, second = (span[0] for span in join["source_frames"])
    return _effect(project, raw, identifier, start/rate, end/rate, rate, frames, first/rate,
                   "dissolve", source, second/rate, primary_join=join)


@heavy_operation
def prepare(project, source, identifier, start, end, fps, source_in="0", *,
            effect=None, second=None, second_in="0"):
    """Return a Plan entity. Registration remains the Director's responsibility."""
    project = Path(project).resolve()
    raw = require_local(project, source)
    rate = cache.rational_fps(fps)
    count = _grid(start, end, rate)
    if count < 2 or not raw.is_file():
        raise ValueError("at least two prepared frames and a local source required")
    if effect:
        return _effect(project, raw, identifier, start, end, rate, count, source_in, effect, second, second_in)
    if second is not None or Fraction(str(second_in)) != 0:
        raise ValueError("a second input requires dissolve")
    left = Fraction(str(source_in))
    right = left + count/rate
    root = project/"cache/broll"/uuid.uuid4().hex
    cache.require_cache_targets(project,[root])
    source_hash = cache.digest_file(raw)
    observed = inspect_source(raw, runner=cache.run)
    prefix = video_filter_prefix(observed,left,right)
    root.mkdir(parents=True,exist_ok=False)
    target, stats, receipt = root/"picture.mp4",root/"encoder.txt",root/"sampling.json"
    command = ["ffmpeg","-v","error","-xerror","-nostdin","-n","-copyts","-i",str(raw),
               "-filter_complex",f"{prefix},fps={rate}:round=near,format=yuv420p[v]",
               "-map","[v]","-an","-c:v","libx264","-preset","veryfast","-crf","16",
               "-fps_mode","passthrough","-frames:v",str(count),"-video_track_timescale",str(rate.numerator*100),
               *encoder_observation_args(stats),str(target)]
    identity = cache.renderer_identity()
    cache.run(command)
    sampling = build_receipt(observed,output=target,observation=stats,source_start=left,source_end=right,
                             fps=rate,expected_frames=count,runner=cache.run)
    if cache.digest_file(raw)!=source_hash or identity!=cache.renderer_identity():
        raise ValueError("B-roll source or renderer changed during preparation")
    relative = lambda path: path.relative_to(project).as_posix()
    result = {"input":relative(raw),"source_sha256":source_hash,"source_range":[str(left),str(right)],
              "source_start_pts":observed["start_pts"],"output":relative(target),
              "output_sha256":cache.digest_file(target),"command":command,"tools":identity,
              "encoder_sha256":cache.digest_file(stats),"sampling":sampling}
    cache.write_json(receipt,result)
    return {"id":identifier,"type":"BROLL","source":relative(target),"start":float(_time(start,rate)),"end":float(_time(end,rate)),
            "prepared_sampling":{"path":relative(receipt),"sha256":cache.digest_file(receipt)}}


def verify_primary_join(plan, entity, prepared, rate):
    """Bind both projected picture parents to the live cut, including same-duration slips."""
    from t04_contract import picture_clock_issue
    join = entity.get("primary_join")
    if (not isinstance(join, dict) or prepared.get("primary_join") != join
            or entity.get("type") != "BROLL" or entity.get("effect") != "dissolve"
            or picture_clock_issue(entity) or "prepared_sampling" not in entity
            or prepared.get("output") != entity.get("source")
            or prepared.get("prepared_sampling") != entity["prepared_sampling"]
            or {"x","y","width","height","opacity","blend"}.intersection(entity)
            or prepared.get("effect") != "dissolve" or len(prepared.get("parents") or []) != 2):
        raise ValueError("primary dissolve requires a matching prepared two-picture receipt")
    try:
        rate = cache.rational_fps(str(rate) if isinstance(rate, Fraction) else rate)
    except cache.ChunkCacheError as exc:
        raise ValueError("invalid primary dissolve frame rate") from exc
    actual = _join_recipe(plan, join.get("left_id"), join.get("right_id"), join.get("frames"),
                          rate, entity.get("id"), entity)
    start, end, _ = entity_bounds(entity, rate)
    if (join != actual or prepared.get("fps") != str(rate)
            or [start*rate, end*rate] != actual["program_frames"]):
        raise ValueError("primary dissolve no longer matches the Plan cut")
    first, second = prepared["parents"]
    if (first["probe"]["time_base"] != second["probe"]["time_base"]
            or first["prepared_sha256"] != second["prepared_sha256"]
            or not re.fullmatch("[a-f0-9]{64}", first["prepared_sha256"])):
        raise ValueError("primary dissolve parents have different clocks or prepared pictures")
    base = Fraction(first["probe"]["time_base"])
    for parent, (begin, stop) in zip((first,second), actual["source_frames"]):
        if (base <= 0 or parent.get("input") != actual["pool_source"]
                or parent["sha256"] != actual["pool_sha256"] or parent["fps"] != str(rate)
                or parent["source_start_pts"] != 0
                or parent["source_range"] != [str(begin/rate),str(stop/rate)]
                or any(type(v) is not int for v in parent["selected_pts"])
                or parent["selected_pts"] != [i/rate/base for i in range(begin,stop)]):
            raise ValueError("primary dissolve parent does not represent the active Pool frames")
    return actual


def projection(entity, record, rate, plan=None):
    from t04_contract import CLOCK_ALIASES
    joined = record.get("version") == _JOIN_EFFECT
    if (joined != ("primary_join" in entity) or joined != ("primary_join" in record)
            or (joined and (record.get("effect") != "dissolve" or not isinstance(entity.get("prepared_sampling"),dict)))):
        raise ValueError("primary dissolve receipt and entity must be declared together")
    if joined and not isinstance(rate, Fraction):
        rate = cache.rational_fps(rate)
    if CLOCK_ALIASES.intersection(entity) or ("effect" in entity and entity["effect"] != record.get("effect")):
        raise ValueError("B-roll effect differs from preparation")
    if "second" in entity or "second_in" in entity:
        if record.get("effect") != "dissolve" or len(record.get("parents", [])) != 2:
            raise ValueError("second input requires a prepared two-source dissolve")
        second = record["parents"][1]
        if ("second" in entity and entity["second"] != second["input"]) or (
                "second_in" in entity and _time(entity["second_in"], rate)*rate != second["first"]):
            raise ValueError("second input differs from preparation")
    if "source_in" in entity:
        position = (Fraction(record["parents"][0]["first"])/rate
                    if "effect" in record else Fraction(record["source_range"][0]))
        if _time(entity["source_in"], rate) != position:
            raise ValueError("source in point differs from preparation")
    if "effect" in record:
        result = _effect_projection(entity, record, rate)
        if joined:
            verify_primary_join(plan, entity, result, rate)
        return result
    sampling = record["sampling"]
    _, _, count = entity_bounds(entity, rate)
    rows = sampling["observed"]["encoder_rows"]
    pts = sampling["expected"]["source_pts"]
    left,right = map(Fraction,record["source_range"])
    if (record["output"]!=entity["source"] or sampling["verification"].get("status")!="PASS"
            or sampling["target"]!={"fps":str(rate),"frame_count":count} or right-left!=count/rate
            or len(pts)!=count or len(rows)!=count or [row["ptsi"] for row in rows]!=pts
            or any(key in entity for key in ("in_sec","out_sec","time_transform","parents"))):
        raise ValueError("B-roll selection, bounds or output identity mismatch")
    return {"sha256":record["source_sha256"],"probe":{"time_base":sampling["source"]["time_base"]},
            "selected_pts":pts,"source_range":record["source_range"],"fps":str(rate),
            "source_start_pts":record["source_start_pts"],"prepared_sha256":record["output_sha256"]}


def validate(project, entity, fps, plan=None):
    if "primary_join" in entity and plan is None:
        raise ValueError("primary dissolve requires the active Plan")
    root = Path(project).resolve()
    ref = entity["prepared_sampling"]
    path = require_local(root,ref["path"])
    import hashlib, json
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=ref["sha256"]:
        raise ValueError("B-roll receipt changed")
    record = json.loads(raw.decode("utf-8-sig"))
    declared = record.get("fps") or (record.get("sampling") or {}).get("target", {}).get("fps")
    rate = cache.rational_fps(fps if fps is not None else declared)
    if "fps" in ref and cache.rational_fps(ref["fps"]) != rate:
        raise ValueError("B-roll declared frame rate differs from preparation")
    projection(entity,record,rate,plan=plan)
    if "effect" in record:
        for source,digest in dict.fromkeys((p["input"],p["sha256"]) for p in record["parents"]):
            if cache.digest_file(require_local(root,source)) != digest:
                raise ValueError("retimed B-roll input changed")
        if cache.digest_file(require_local(root,record["output"])) != record["output_sha256"]:
            raise ValueError("prepared B-roll output changed")
        return
    if (cache.digest_file(require_local(root,record["input"]))!=record["source_sha256"]
            or cache.digest_file(require_local(root,record["output"]))!=record["output_sha256"]
            or cache.digest_file(require_local(root,str(Path(ref["path"]).with_name("encoder.txt")).replace(chr(92),"/")))
               !=record["encoder_sha256"]):
        raise ValueError("B-roll source, prepared media or encoder record changed")


def _indices(effect, count):
    if effect == "double":
        return [2*i for i in range(count)]
    if effect == "half":
        return [i//2 for i in range(count)]
    if effect == "freeze":
        return [0]*count
    if effect == "dissolve":
        return list(range(count))
    raise ValueError("unknown B-roll effect")


def _hashes(inputs, graph):
    result = cache.run(["ffmpeg","-nostdin","-v","error","-xerror",*inputs,"-filter_complex",graph,
                        "-map","[v]","-an","-fps_mode","passthrough","-c:v","rawvideo",
                        "-f","framehash","-hash","sha256","-"],capture=True)
    rows = [line.rsplit(",",1)[-1].strip() for line in result.stdout.splitlines()
            if line and not line.startswith("#")]
    if result.stderr.strip() or not rows or any(len(v)!=64 for v in rows):
        raise ValueError("no reliable frame digests")
    return rows


def _effect(project, raw, identifier, start, end, rate, count, source_in, effect, second, second_in,
            *, primary_join=None):
    """Conform pictures only. The original interview audio stays on its own clock."""
    if (effect == "dissolve") != bool(second) or (not second and Fraction(str(second_in))):
        raise ValueError("dissolve needs exactly two sources")
    indices = _indices(effect, count)
    inputs = [(raw,source_in)]
    if second:
        inputs.append((require_local(project,second),second_in))
    args, filters, parents = [], [], []
    identity = cache.renderer_identity()
    for index,(path,offset) in enumerate(inputs):
        if primary_join is None or index == 0:
            digest = cache.digest_file(path)
            if primary_join is not None and digest != primary_join["pool_sha256"]:
                raise ValueError("primary dissolve Pool bytes differ from the Plan")
            observed = inspect_source(path,runner=cache.run)
        if primary_join is not None and (path != raw or observed["start_pts"] != 0 or
                any(anchor["source_frames"][1] > len(observed["pts"]) for anchor in primary_join["anchors"])):
            raise ValueError("primary dissolve requires both complete trims on one zero-origin Pool")
        origin = Fraction(str(offset))*rate
        if (observed["cfr_fps"] != str(rate) or origin.denominator != 1 or origin < 0
                or origin+indices[-1] >= len(observed["pts"])):
            raise ValueError("effect requires observed matching CFR and available exact source frames")
        first = int(origin)
        base = f"trim=start_frame={first}:end_frame={first+indices[-1]+1},format=yuv420p"
        args.extend(["-i",str(path)])
        if not second:
            hashes = _hashes(args,f"[0:v]{base}[v]")
            expected = [hashes[i] for i in indices]
        transform = {"double":",select='not(mod(n,2))'", "freeze":f",loop=loop={count-1}:size=1:start=0",
                     "half":f",setpts=2*(PTS-STARTPTS),tpad=stop_mode=clone:stop=2,fps={rate},trim=end_frame={count}",
                     "dissolve":""}[effect]
        output = f"p{index}" if second else "v"
        filters.append(f"[{index}:v]{base}{transform},settb={1/rate},setpts=N[{output}]")
        source = primary_join["pool_source"] if primary_join is not None else path.relative_to(project).as_posix()
        parents.append({"input":source, "sha256":digest, "first":first,
                        "time_base":observed["time_base"], "source_start_pts":observed["start_pts"],
                        "selected_pts":[observed["pts"][first+i] for i in indices]})
    if second:
        # Both parents contribute at every frame. N starts at 1 in the blend filter.
        filters.append(f"[p0][p1]blend=all_expr='floor((A*({count+1}-N)+B*N)/{count+1})':shortest=1[v]")
        expected = _hashes(args,";".join(filters))
    root = project/"cache/broll"/uuid.uuid4().hex
    cache.require_cache_targets(project,[root])
    root.mkdir(parents=True,exist_ok=False)
    target, receipt = root/"picture.mp4", root/"sampling.json"
    command = ["ffmpeg","-nostdin","-v","error","-xerror","-n",*args,"-filter_complex",";".join(filters),
               "-map","[v]","-an","-c:v","libx264","-qp","0","-preset","veryfast","-fps_mode","passthrough",
               "-video_track_timescale",str(rate.numerator*100),str(target)]
    cache.run(command)
    observed = inspect_source(target,runner=cache.run)
    actual = _hashes(["-i",str(target)],"[0:v]format=yuv420p[v]")
    if (len(actual)!=count or actual!=expected or observed["cfr_fps"]!=str(rate) or observed["start_pts"]!=0
            or identity!=cache.renderer_identity()
            or any(cache.digest_file(p)!=digest for p,digest in
                   dict.fromkeys((p,r["sha256"]) for (p,_),r in zip(inputs,parents)))):
        raise ValueError("prepared frame identity or presentation clock mismatch")
    record = {"version":"picture-effect-v1","effect":effect,"parents":parents,"fps":str(rate),"frames":count,
              "output":target.relative_to(project).as_posix(),"output_sha256":cache.digest_file(target),
              "command":command,"tools":identity,"decoded_sha256":actual,"expected_sha256":expected}
    if primary_join is not None:
        record.update(version=_JOIN_EFFECT, primary_join=primary_join)
    cache.write_json(receipt,record)
    entity = {"id":identifier,"type":"BROLL","source":record["output"],"start":float(_time(start,rate)),"end":float(_time(end,rate)),
              "prepared_sampling":{"path":receipt.relative_to(project).as_posix(),"sha256":cache.digest_file(receipt)}}
    if primary_join is not None:
        entity.update(effect="dissolve", primary_join=primary_join)
    _effect_projection(entity,record,rate)
    return entity


def _effect_projection(entity, record, rate):
    _, _, count = entity_bounds(entity, rate)
    effect = record["effect"]
    if (record["version"] not in ("picture-effect-v1", _JOIN_EFFECT) or record["output"]!=entity["source"]
            or record["fps"]!=str(rate) or record["frames"]!=count or count<2
            or len(record["parents"])!=(2 if effect=="dissolve" else 1)
            or record["decoded_sha256"]!=record["expected_sha256"] or len(record["decoded_sha256"])!=count
            or any(key in entity for key in ("in_sec","out_sec","time_transform","parents"))):
        raise ValueError("prepared effect clock or picture evidence mismatch")
    parents = []
    indices = _indices(effect,count)
    for item in record["parents"]:
        first = item["first"]
        expected = [item["source_start_pts"]+(first+i)/rate/Fraction(item["time_base"]) for i in indices]
        if type(first) is not int or first<0 or expected!=item["selected_pts"]:
            raise ValueError("prepared effect PTS mismatch")
        parents.append({"sha256":item["sha256"],"probe":{"time_base":item["time_base"]},
                        "selected_pts":item["selected_pts"],"fps":str(rate),"source_start_pts":item["source_start_pts"],
                        "source_range":[str(first/rate),str((first+indices[-1]+1)/rate)],
                        "prepared_sha256":record["output_sha256"]})
    result = {"effect":effect,"fps":str(rate),"parents":parents}
    if record["version"] == _JOIN_EFFECT:
        result.update(primary_join=record["primary_join"], output=record["output"],
                      prepared_sampling=dict(entity["prepared_sampling"]))
        for parent, item in zip(parents, record["parents"]):
            parent["input"] = item["input"]
    return result
