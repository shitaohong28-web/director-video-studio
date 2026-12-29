"""Export allowlisted text evidence to the existing Codex agent; no image/audio/embedding payloads."""
from pathlib import Path
import hashlib
import json
import math
from media import read,write,sha,tc


def validate_initial_fields(value):
    """Reject misplaced later-phase instructions and private catalog references."""
    import re
    forbidden = {'cutmeasurements','sourcejoinsample','sourcerangessec','sourceout','nextsourcein',
                 'materialpreviewobservations','registeredtranscript','sourcecontext','localsourceanchors','sourcemapping','sourcecapturecontext','asrrows','recommendedmethod','recommendedmethods','directorrecommendation','directorverdict',
                 'directorjudgment','directornotes','directoropinion','recommendedverdict','suggestedverdict',
                 'handoffverdict','guidingnotes','reviewerhint','expectedverdict',
                 'selfevaluation','priorverdict','directoranswer','knowledgeanswer',
                 'knowledgeid','knowledgeids','knowledgepath','knowledgepacket','studiedmethods',
                 'creativecontract','contractpath','sourcecheck','latertechnicalqa','methodrecommendations'}
    private_dir_re = re.compile(r'(?:^|[/:])(?:\.video-director/knowledge|private/knowledge)(?:/|$)')
    forbidden_file_re = re.compile(
        r'(?:^|[/:])(?:'
        r'creative_contract\.json|creative_decisions\.json|source_check\.knowledge\.json|'
        r'master_edit_plan\.json|review_report\.md|review_findings\.json|'
        r'director_revisions\.md|director_revision_task\.json|qa/automated\.json|qa_report\.md'
        r')(?:$|[?#])'
    )
    def visit(node):
        if isinstance(node,dict):
            for key,child in node.items():
                normalized = re.sub('[^a-z0-9]', '', key.lower())
                if normalized in forbidden or normalized.startswith(('directorfeedback','privateknowledge')):
                    raise ValueError('independent review received later-phase metadata')
                visit(child)
        elif isinstance(node,list):
            for child in node:
                visit(child)
        elif isinstance(node,str):
            path=node.strip().replace(chr(92),'/').lower()
            if private_dir_re.search(path) or forbidden_file_re.search(path):
                raise ValueError('independent review received a private or later-phase path')
    visit(value)


def _blind_inventory(inventory):
    """Keep local clock references verifiable without pointing at the Director's QA."""
    import copy
    mapping = inventory.get("time_mapping")
    if not isinstance(mapping, dict):
        return inventory
    hashes = inventory.get("artifact_sha256") or {}
    measured = inventory.get("segment_content_sync") or {}
    # Only the two registered local RAW -> POOL references may use this alias.
    # Leave all other paths subject to the same strict initial-packet checks.
    result = copy.deepcopy(inventory)
    for edge in result["time_mapping"].get("edges", {}).get("POOL", []):
        ref = edge.get("evidence") or {}
        if ref.get("location") != "qa/automated.json":
            continue
        if (edge.get("evidence_scope") != "raw_to_pool"
                or ref.get("method") != "registered local file SHA256 equality"
                or measured.get("gate") != "PASS" or not hashes.get("source_manifest")
                or not hashes.get("segment_qa")
                or not ref.get("sha256") == hashes["segment_qa"] == measured.get("qa_sha256")):
            raise ValueError("unbound local recording reference in blind review")
        ref["location"] = "artifact_sha256.segment_qa"
    return result


def _bound_auto_summary(job, manifest, media_hash):
    """Later-phase facts only. Never promote unattached text to measured QA."""
    from revision_transaction import require_local
    import editorial_auto_review as engine
    import video_workflow as wf
    job = Path(job).resolve()
    path = require_local(job, 'qa/automated.json')
    raw = path.read_bytes()
    qa = json.loads(raw)
    auto = qa.get('auto_review') or {}
    plan_hash = manifest.get('review', {}).get('plan_hash')
    if (not plan_hash or qa.get('plan_hash') != plan_hash or auto.get('plan_hash') != plan_hash
            or qa.get('review_sha256') != media_hash or auto.get('media_sha256') != media_hash
            or auto.get('engine_version') != engine.VERSION):
        return None
    stage = (manifest.get('stages') or {}).get('qa') or {}
    registered = (stage.get('status') == 'DONE'
                  and stage.get('output_hashes', {}).get(str(path)) == hashlib.sha256(raw).hexdigest())
    plan_path = require_local(job, wf.PLAN_NAME)
    plan = read(plan_path) if plan_path.is_file() else None
    if plan is not None and wf.sha256_json(plan) != plan_hash:
        return None
    if not registered:
        # Older standalone text diagnostics can describe counts only.
        if stage or qa.get('automated_pass') is not None or auto.get('status') in {'PASS', 'REVIEW_ADVISORIES'}:
            return None
        return {'status':'UNVERIFIED_TEXT_ONLY', 'registered':False,
                'counts':{k:v for k,v in auto.get('counts',{}).items() if type(v) is int},
                'dimensions':{'human_lipsync':{'status':'HUMAN_REQUIRED'}},
                'claim_boundary':'No registered media measurements'}
    if qa.get('automated_pass') is True:
        engine.verify_job_editorial_pass(job, qa)
    elif auto.get('status') != 'FAIL':
        return None
    summary = {
        'registered':True, 'qa_sha256':hashlib.sha256(raw).hexdigest(),
        'engine_version':auto.get('engine_version'), 'status':auto.get('status'),
        'counts':auto.get('counts'), 'dimensions':auto.get('dimensions'),
        'measurement_coverage':auto.get('measurement_coverage'),
        'top_priority_issues':[
            {k:row.get(k) for k in ('issue_id','code','severity','program_range_sec',
                                    'source_range_sec','merged_count','confidence_basis')}
            for row in (auto.get('top_priority_issues') or [])[:8]
        ],
        'resolution_diff':None,
        'claim_boundary':'Technical measurements only. Independent perception and human approval remain separate.',
    }
    diff = auto.get('resolution_diff')
    if isinstance(diff,dict):
        summary['resolution_diff'] = {k:diff.get(k) for k in (
            'resolved_count','remaining_count','new_count','unverified_count')}
    return summary


def _current_story_facts(job, manifest, plan_hash):
    """Never send creative instructions, preferred answers or the unselected transcript."""
    import video_workflow as wf
    from revision_transaction import require_local
    import plan_drafter as pd
    job = Path(job).resolve()
    path = require_local(job, 'research/run.json')
    stage = (manifest.get('stages') or {}).get('research') or {}
    if not path.is_file() or stage.get('status') != 'DONE':
        return None
    raw = path.read_bytes()
    plan = read(require_local(job, wf.PLAN_NAME))
    if (wf.sha256_json(plan) != plan_hash or (plan.get('workflow') or {}).get('content_profile') != 'interview'
            or stage.get('output_hashes',{}).get(str(path)) != hashlib.sha256(raw).hexdigest()):
        return None
    # This phase is text-only. Never follow a source or ASR path outside the packet.
    audit = pd.audit_plan_narrative(json.loads(raw), plan)
    doc = plan.get('structural_options') or {}
    opts = doc.get('option_comparison') or {}
    return {
        'scope':'TRANSCRIPT_AND_EDIT_TIMES_ONLY','plan_hash':plan_hash,
        'status':audit['status'], 'duration_fit':audit.get('duration_fit'),
        'speech_metrics':audit.get('speech_metrics'),
        'relisten_source_ranges':[r.get('source_range_sec') for r in audit['relisten_ranges'][:12]],
        'defect_codes':sorted({r['code'] for r in audit['defects']}),
        'original_option_timings':[
            {'option_index':i+1, 'selected':o.get('option_id')==doc.get('selected_option_id'),
             'duration_fit':(opts.get('duration_fit') or {}).get(o.get('option_id')),
             'speaker_unknown_ratio':(opts.get('unknown_speaker_ratio') or {}).get(o.get('option_id'))}
            for i,o in enumerate((doc.get('options') or [])[:2])],
    }


def _previous_dispatch(target, phase):
    # Older rounds own their exact input. A file merely present at this path
    # carries no authority to opt a new round out of the inventory requirement.
    workflow = target.parents[3] / 'workflow.json' if len(target.parents) > 3 else None
    if not workflow or not workflow.is_file():
        return False
    for entry in read(workflow).get('coordination', {}).get('dispatches', {}).values():
        task = entry.get('task', {})
        if task.get('owner') != 'video_reviewer' or task.get('phase') != phase:
            continue
        for item in task.get('inputs', []):
            if Path(item['path']).resolve() == target and item['sha256'] == sha(target):
                return True
    return False


def _authorized_local_source(source, key):
    """Only a ready, permitted local selection may expand the text evidence."""
    import math, re
    if not isinstance(source,dict) or not isinstance(key,str) or not re.fullmatch('[0-9a-f]{64}',key):
        return False
    rights,clock = source.get('rights'),source.get('timebase')
    if not isinstance(rights,dict) or not isinstance(clock,dict):
        return False
    try:
        offset=clock.get('offset_seconds',0)
        if isinstance(offset,bool) or not math.isfinite(float(offset)) or float(offset)!=0:
            return False
    except (TypeError,ValueError,OverflowError):
        return False
    return (source.get('status')=='READY' and source.get('sha256')==key
            and source.get('source_url')=='local://sha256/'+key
            and rights.get('scope')=='isolated_test' and rights.get('editable') is True
            and isinstance(rights.get('basis'),str) and bool(rights['basis'].strip())
            and not rights.get('revoked') and clock.get('kind')=='local_master'
            and clock.get('verified') is True and isinstance(clock.get('evidence'),str)
            and bool(clock['evidence'].strip()))


def _snapshot(path):
    """Keep the parsed object and provenance tied to one read, even on replacement."""
    raw=Path(path).read_bytes()
    return json.loads(raw.decode('utf-8-sig')),hashlib.sha256(raw).hexdigest()


def _short_caption_coverage(package, base, cues, target, phase, subtitle_digest):
    """Bound the short local translation separately from transcript/technical inputs."""
    from revision_transaction import require_local
    duration=package.get('duration')
    if (not package.get('director_job') or type(duration) not in (int,float) or not 0 < duration <= 90
            or not 1 <= len(cues) <= 32 or package.get('review_scope')
            or not all(isinstance(c.get('zh'),str) and c['zh'].strip() and len(c['zh']) <= 80
                       and not c.get('en') and not c.get('text')
                       and all(type(c.get(k)) in (int,float) and 0 <= c[k] <= duration+.01
                               and math.isfinite(c[k]) for k in ('start','end'))
                       and c['start'] < min(c['end'],duration) for c in cues)
            or sum(len(c['zh']) for c in cues)>800):
        return False
    job=Path(package['director_job']).resolve()
    manifest=read(require_local(job,'job_manifest.json'))
    identity=manifest.get('identity') or {}
    if identity.get('platform')!='local_test' or manifest.get('studio_task'):
        return False
    source=read(require_local(job,'source_manifest.json'))
    if (not _authorized_local_source(source,identity.get('sha256'))
            or manifest.get('source_url')!=source.get('source_url')
            or (manifest.get('review') or {}).get('sha256')!=package['identity']['media_sha256']):
        return False
    if package.get('artifact_hashes',{}).get(str((base/'subtitles.json').resolve()))!=subtitle_digest:
        raise ValueError('unsealed local review captions')
    if target.is_file() and _previous_dispatch(target,phase) and 'subtitle_text_coverage' not in read(target):
        return False
    return True


def local_source_anchors(job, manifest, media_hash, mapping, cues, *, clock=None):
    """Later review only. Limit text to short, 1:1 local interview excerpts."""
    import math, re
    import video_workflow as workflow
    from revision_transaction import require_local
    from t04_contract import SamplingContractError, require_cut_clock
    from time_mapping import primary_audio_under_broll, review_mapping_status
    identity = manifest.get('identity') or {}
    review = manifest.get('review') or {}
    if (identity.get('platform') != 'local_test' or not media_hash or review.get('sha256') != media_hash
            or manifest.get('studio_task') or not cues):
        return None
    job = job.resolve()
    source = read(require_local(job,'source_manifest.json'))
    key = identity.get('sha256', '')
    if not _authorized_local_source(source,key) or manifest.get('source_url') != source['source_url']:
        return None
    plan = read(require_local(job,workflow.PLAN_NAME))
    if (plan.get('source_hash') != key or workflow.sha256_json(plan) != review.get('plan_hash')
            or (plan.get('source') and job/plan['source'] != Path(source.get('media_path','')))):
        raise ValueError('local transcript: plan/source identity changed')
    kept = [s for s in plan['segments'] if s.get('decision')=='KEEP']
    keeps = {s['id']:s for s in kept}
    if (not 1 <= len(mapping) == len(keeps) == len(kept) <= 4 or {s['id'] for s in mapping} != set(keeps)
            or any(e.get('type')=='TRANSITION' for e in plan.get('entities',[]))):
        return None
    separate = (any(e.get('type')=='BROLL' for e in plan.get('entities',[]))
                or bool(isinstance(clock,dict) and clock.get('lipsync_exclusions')))
    if separate and not primary_audio_under_broll(
            clock,plan,sha(require_local(job,workflow.PLAN_NAME)),media_hash):
        return None
    try:
        require_cut_clock(plan)
        if review_mapping_status(mapping,mapping[-1]['end'])!='PASS':
            return None
    except (SamplingContractError, KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    cuts = []
    for part in mapping:
        keep = keeps[part['id']]
        if (part.get('capture_id') or keep.get('capture_id') or 'time_transform' in part or 'time_transform' in keep
                or part.get('source_range') != keep.get('spec') or keep.get('layer')!='primary'):
            return None
        a,b = (float(workflow.parse_rational(keep['spec'][k])) for k in ('in_sec','out_sec'))
        start,end = float(part['start']),float(part['end'])
        if (not all(map(math.isfinite,(a,b,start,end))) or not 0 <= start < end <= 90
                or abs(start-float(workflow.parse_rational(keep['program_in_sec'])))>.000001):
            return None
        cuts.append((part,a,b,start,end))
    try:
        cache = workflow.read_registered_asr(job,source,manifest.get('job_id'),plan.get('speech_evidence'))
    except (workflow.WorkflowError, OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('local transcript: unbound ASR') from exc
    if cache is None:
        state_file=require_local(job,workflow.STATE_NAME)
        if state_file.is_file() and (read(state_file).get('artifacts') or {}).get('transcript_cache'):
            raise ValueError('local transcript: unbound ASR, registered cache missing')
        return None
    rows,transcript_hash,audio_hash = cache
    anchors = []
    for part,a,b,start,end in cuts:
        selected = [c for c in cues if start<=c['start']<c['end']<=end]
        if not selected:
            continue
        midpoint = cues[len(cues)//2]
        indices = {0,len(selected)-1,selected.index(midpoint) if midpoint in selected else len(selected)//2}
        for idx in sorted(indices):
            cue=selected[idx]
            lo,hi = (round(a + cue[k] - start,6) for k in ('start','end'))
            # Incidental overlap at a subtitle boundary is not dialogue support.
            spans = [dict(start=r['start'],end=r['end'],text=r['text'][:180],
                          crosses_cut=r['start'] < a or r['end'] > b)
                     for r in rows if a <= r['start'] < b and
                     min(r['end'],hi)-max(r['start'],lo) >= .04 and
                     r['text'].strip() not in ('','[BLANK_AUDIO]')][:3]
            anchors.append(dict(segment=part['id'],cue=cue['id'],output=[cue['start'],cue['end']],
                                source=[lo,hi],subtitle=(cue.get('zh') or cue.get('text') or '')[:120],
                                asr_rows=spans))
    if not any(anchor['asr_rows'] for anchor in anchors):
        return None
    result = dict(source_sha256=key,asr_audio_sha256=audio_hash,
                segments_sha256=transcript_hash,plan_hash=review['plan_hash'],anchors=anchors,
                scope='Local master ASR timestamps and declared 1:1 cuts. Rows may cross cuts. No listening or lip-sync proof.')
    if separate:
        result.update(clock='primary_audio_only', picture_exclusions=clock['lipsync_exclusions'],
                      scope='Local pool ASR on the primary sound clock only. Rows may cross cuts. '
                            'Picture inserts have independent timing. No raw source, hearing or lip-sync proof.')
    return result


def _source_audio_binding(package):
    """Bind a source-clock excerpt to the registered master, never the review clock."""
    import video_workflow as workflow
    from revision_transaction import require_local
    if not package.get('director_job'):
        raise ValueError('local source audio requires a registered source')
    job = Path(package['director_job']).resolve()
    manifest = read(require_local(job, 'job_manifest.json'))
    source = read(require_local(job, 'source_manifest.json'))
    plan, plan_sha = _snapshot(require_local(job, workflow.PLAN_NAME))
    identity, review = manifest.get('identity') or {}, manifest.get('review') or {}
    rights, clock = source.get('rights') or {}, source.get('timebase') or {}
    key = source.get('sha256')
    if (manifest.get('studio_task') or not source.get('source_url')
            or manifest.get('source_url') != source['source_url']
            or source.get('status') != 'READY' or rights.get('editable') is not True
            or rights.get('revoked') or not isinstance(rights.get('basis'), str)
            or not rights['basis'].strip() or clock.get('verified') is not True or not clock.get('evidence')
            or review.get('sha256') != package['identity']['media_sha256']
            or plan_sha != package['identity'].get('plan_sha256')
            or workflow.sha256_json(plan) != review.get('plan_hash') or plan.get('source_hash') != key
            or not source.get('media_path') or not plan.get('source')
            or job/plan['source'] != Path(source['media_path'])):
        raise ValueError('unbound local ASR source, plan or candidate')
    if identity.get('platform') == 'local_test' or source['source_url'].startswith('local://'):
        if identity.get('platform') != 'local_test' or not _authorized_local_source(source, identity.get('sha256')):
            raise ValueError('unauthorized local ASR source')
    probe = source.get('probe') or {}
    return key, probe.get('audio_duration', probe.get('duration')), clock.get('kind')


def local_audio_snapshot(package, audio, phase, *, adding=False, replay=False):
    """Check the package seal against the exact JSON bytes used for projection."""
    import re
    from local_audio import finite_time, check_audio_request, pcm_range, sealed_wav, verify_audio_files
    from media import digest
    from media_policy import local_file
    if phase not in ('independent', 'source_check'):
        raise ValueError('unknown local ASR phase')
    if Path(audio).suffix.lower() != '.json':
        raise ValueError('local ASR requires a JSON record')
    path = local_file(audio)
    registered = package.get('local_audio_records')
    if (path.suffix.lower() != '.json' or (registered or not adding) and registered != str(path)):
        raise ValueError('unregistered local ASR evidence path')
    records, observed = _snapshot(path)
    expected = package.get('artifact_hashes', {}).get(str(path))
    if (registered or expected or not adding) and expected != observed:
        raise ValueError('unsealed local ASR evidence')
    if not isinstance(records, list) or not records:
        raise ValueError('invalid local ASR evidence')
    projected, source = [], None
    for record in records:
        identity = record.get('identity') if isinstance(record, dict) else None
        if not isinstance(identity, dict):
            raise ValueError('missing local ASR identity')
        clock = record.get('clock')
        key = identity.get('input_sha256')
        if (not isinstance(clock, str) or not clock or clock != identity.get('input_clock')
                or not isinstance(key, str) or not re.fullmatch('[0-9a-f]{64}', key)
                or identity.get('no_initial_prompt') is not True or record.get('key') != digest(identity)):
            raise ValueError('inconsistent local ASR input identity')
        measured = 'pcm_measurement' in record
        if clock == 'output':
            expected_input, limit = package['identity']['media_sha256'], package['duration']
        else:
            if measured and clock not in ('source', 'local_master', 'capture_pool'):
                raise ValueError('unknown local ASR source clock')
            if phase == 'independent':
                continue  # Do not consult the source manifest or expose source excerpts.
            if source is None:
                source = _source_audio_binding(package)
            expected_input, limit, kind = source
            if clock != 'source' and (clock != kind or clock not in ('local_master', 'capture_pool')):
                raise ValueError('unverified local ASR source clock')
        if key != expected_input:
            raise ValueError('local ASR input does not match its media')
        start, end = identity.get('start'), identity.get('end')
        check_audio_request(start, end)
        span = record.get('actual_audio_range')
        if (not isinstance(span, list) or len(span) != 2 or not all(map(finite_time, span))
                or not finite_time(limit) or span[0] != start or not start < span[1] <= min(end, limit)):
            raise ValueError('invalid local ASR coverage')
        a, b = span
        if measured:
            pcm = record['pcm_measurement']
            wav = sealed_wav(record)
            if (span != pcm_range(start, end, pcm)
                    or record['artifact_hashes'].get(str(wav)) != pcm['wav_sha256']):
                raise ValueError('local ASR coverage does not match measured PCM')
        elif adding or span != [start, end]:
            raise ValueError('unmeasured local ASR requires verified PCM')
        if not isinstance(record.get('rows'), list):
            raise ValueError('invalid local ASR rows')
        item = dict(clock=clock, actual_audio_range=span, input_sha256=key, no_initial_prompt=True,
                    text_segments=[], not_continuous_hearing=True)
        if not replay:
            item['pcm_measurement_status'] = 'MEASURED' if measured else 'UNVERIFIED_LEGACY_RANGE'
            if measured:
                item.update(frame_count=pcm['frame_count'], sample_rate_hz=pcm['sample_rate_hz'])
        for row in record['rows']:
            if not isinstance(row, dict) or not isinstance(row.get('text'), str):
                raise ValueError('invalid local ASR text')
            x, y = row.get('input_start'), row.get('input_end')
            if not finite_time(x) or not finite_time(y) or x > y:
                raise ValueError('invalid local ASR segment timestamps')
            if x >= b or (not replay and (y <= a or x == y)):
                continue
            text = row['text'][:240]
            if re.search(r'(?i)(?:[a-z]:[\\/]|\\\\|(?:^|\s)/[^/\s]+/|data:[^,\s]+;base64,)', text):
                raise ValueError('local ASR excerpt contains a path or binary payload')
            segment = dict(start=max(a, x), end=max(a, min(b, y)), text_excerpt=text)
            flag = 'timestamp_clamped_to_real_pcm' if measured or replay else 'timestamp_clamped_to_declared_range'
            segment[flag] = y > b or x < a
            item['text_segments'].append(segment)
        projected.append(item)
    if adding:
        for record in records:
            verify_audio_files(record)
    return projected, observed


def export(package,out,perception=None,audio=None,phase='independent'):
    p,package_hash=_snapshot(package)
    base=Path(p.get('base_evidence',str(Path(package).parent))); out=Path(out).resolve(); out.mkdir(parents=True,exist_ok=True)
    if p.get('director_job') and out.is_relative_to(Path(p['director_job']).resolve()): raise ValueError('packet output must be outside Director production')
    cues,subtitle_hash=_snapshot(base/'subtitles.json')
    chapters=[]
    target=out/f'{phase}.text.json'
    complete_text=_short_caption_coverage(p,base,cues,target,phase,subtitle_hash)
    for chapter in p['chapters']:
        if phase=='independent' and set(chapter)-{'id','start','end','title'}:
            raise ValueError('unregistered independent chapter metadata')
        rows=[c for c in cues if chapter['start']<=c['start']<chapter['end']]; anchors=[]
        for minute in range(int(chapter['start']//60),int(chapter['end']//60)+1):
            group=[r for r in rows if minute*60<=r['start']<(minute+1)*60]
            if group:
                for r in (group if complete_text else [group[0],group[len(group)//2],group[-1]]):
                    if r['id'] not in {v['cue'] for v in anchors}: anchors.append({'cue':r['id'],'start':r['start'],'end':r['end'],'en_excerpt':r.get('en',r.get('text',''))[:180],'zh_excerpt':r.get('zh','')[:120]})
        chapters.append({**chapter,'total_cues_read_locally':len(rows),'text_anchors':anchors,'coverage_meaning':'local code read complete subtitle cache; agent receives selected text anchors only, not continuous audiovisual perception'})
        if complete_text:
            chapters[-1]['coverage_meaning']='All short translated cues provided as text. No continuous audiovisual perception.'
    focus=[]
    ranges=p.get('review_scope',{}).get('analysis_ranges') or p.get('focus_ranges',[])
    for a,b in ranges:
        rows=[r for r in cues if r['start']<b and r['end']>a]
        focus.append({'start':a,'end':b,'subtitle_excerpt':[{'cue':r['id'],'start':r['start'],'end':r['end'],'en':r.get('en',r.get('text',''))[:180],'zh':r.get('zh','')[:120]} for r in rows]})
    data={'policy':'LOCAL_MEDIA_ONLY','media_sha256':p['identity']['media_sha256'],'duration':p['duration'],'phase':phase,'chapters':chapters,'focus_text':focus,'limitations':['text anchors cannot prove complete narrative comprehension','full PCM measurements and ASR do not mean human listening','never open/upload raw frames, audio, video or embeddings in a cloud context'],'raw_media_disclosure':False,'provenance':{'subtitle_sha256':subtitle_hash,'package_sha256':package_hash}}
    material_cuts = 'material_cut_audit_sha256' in p['identity']
    if material_cuts:
        if (phase not in ('independent', 'source_check') or not p['identity'].get('material_report_sha256')
                or p.get('director_job') or p.get('codex_text_only') is not True
                or p['capabilities'].get('continuous_audiovisual_perception') is not False
                or not p.get('local_perception') or str(perception or p['local_perception']) != p['local_perception']):
            raise ValueError('material review requires its own registered local measurements')
        perception = p['local_perception']
    if p['identity'].get('material_report_sha256'):
        audit,audit_hash=_snapshot(base/'preview-audit.json')
        for name,observed in (('preview-audit.json',audit_hash),('subtitles.json',subtitle_hash)):
            if p['artifact_hashes'].get(str((base/name).resolve()))!=observed:
                raise ValueError('unsealed material preview audit or captions')
        if (audit['candidate_sha256']!=p['identity']['media_sha256']
                or audit['source_sha256']!=p['identity']['material_source_sha256']
                or audit['draft_sha256']!=p['identity']['plan_sha256']
                or audit['preview_report_sha256']!=p['identity']['material_report_sha256']):
            raise ValueError('inconsistent preview evidence')
        if material_cuts != ('cut_measurements' in audit):
            raise ValueError('material cut evidence version mismatch')
        if material_cuts:
            from media import digest
            from studio_preview_evidence import caption_summary
            if (digest({k:v for k,v in audit.items() if k != 'caption_summary'})
                    != p['identity']['material_cut_audit_sha256']
                    or audit['caption_summary'] != caption_summary(cues, audit['program_boundaries'])):
                raise ValueError('inconsistent material cut observations or caption timing')
        data['caption_timing_summary']=audit['caption_summary']
        if phase=='source_check':
            allowed = ('kind','candidate_sha256','draft_sha256','source_sha256','transcript_sha256',
                       'preview_report_sha256','source_rows','timed_words_in_input','source_context',
                       'run_count','source_join_sample','source_join_scope','program_boundaries',
                       'measured_frames','audio_event_status','pcm_windows','scope')
            data['material_preview_observations']={k:audit[k] for k in allowed if k in audit}
    if complete_text:
        included=[a['cue'] for chapter in chapters for a in chapter['text_anchors']]
        if [c['id'] for c in cues]!=included or len(set(included))!=len(cues):
            raise ValueError('short subtitle text coverage incomplete or duplicated')
        data['subtitle_text_coverage']={'mode':'short_translation','included':len(included),'total':len(cues),
                                        'scope':'Text supplied, not proof of Agent reading, original speech or playback.'}
    if p.get('evidence_review'):
        from evidence_review import reviewer_facts
        data['evidence_review']=reviewer_facts(p)
    if p.get('director_job'):
        import chunk_cache
        from t19_content_sync import reviewer_projection

        sync = reviewer_projection(Path(p['director_job']), p['identity']['media_sha256'], chunk_cache)
        if sync is not None:
            data['content_sync_observations'] = sync
        job = Path(p['director_job'])
        certificate = job / "qa/p0-candidate-certification.json"
        key = read(certificate).get("key", {}) if certificate.is_file() else {}
        mode = key.get("binding", {}).get("render_mode")
        if mode == "FULL_RENDER" and key.get("output_sha256") == p["identity"]["media_sha256"]:
            from sync_inventory import read_segment_content_sync
            segment = read_segment_content_sync(job, key["output_sha256"])
            if segment["required"] and segment["gate"] not in ("PASS", "NOT_REQUIRED"):
                raise ValueError("G5 segment content sync blocked: " + segment["gate"])
            data["sync_inventory"] = {"status":"NOT_APPLICABLE", "scope":"full_render_without_chunk_lineage",
                                      "segment_content_sync":segment,
                                      "candidate_sha256":key["output_sha256"], "certificate_sha256":sha(certificate),
                                      "expected_frames":key.get("expected_frames"), "time_mapping":"UNKNOWN"}
        elif mode == "CHUNK_CACHE" or (job / chunk_cache.MANIFEST_REL).is_file():
            from sync_inventory import read_sync_inventory
            # Sealed older packets keep their original coordinate scope on replay.
            include_local = (not target.exists() or 'source_manifest' in
                             read(target).get('sync_inventory', {}).get('artifact_sha256', {}))
            inventory = read_sync_inventory(job, p['identity']['media_sha256'],
                                            include_local_recording=include_local)
            if inventory['status'] != 'COMPLETE':
                raise ValueError('G5 sync inventory blocked: ' + str(inventory['issues'][:6]))
            data['sync_inventory'] = _blind_inventory(inventory) if phase == 'independent' else inventory
    if p.get('review_scope'):
        scope=p['review_scope']
        data['review_scope']={k:scope[k] for k in ['mode','dirty_ranges','analysis_ranges','unchanged_ranges','affected_story_relations','global_checks','inherited_perception_meaning']}
        data['local_audio_metrics']=read(base/'audio_metrics.json')
    if perception:
        folder=Path(perception)
        receipt, receipt_hash = _snapshot(folder/'perception.json')
        if receipt['media_sha256']!=p['identity']['media_sha256']: raise ValueError('perception/media mismatch')
        seals = p.get('artifact_hashes', {})
        if material_cuts:
            clocks = {name: seals.get(str((base/name).resolve())) for name in ('mapping.json', 'shots.json')}
            if (seals.get(str((folder/'perception.json').resolve())) != receipt_hash
                    or receipt.get('local_media_only') is not True or not all(clocks.values())
                    or receipt.get('material_cut_inputs') != clocks):
                raise ValueError('unsealed material perception or changed cut inputs')
        def observed_json(name):
            path = folder/name
            row, observed = _snapshot(path)
            key = str(path.resolve())
            if (receipt['artifact_hashes'].get(key) != observed
                    or material_cuts and seals.get(key) != observed):
                raise ValueError('unsealed local evidence')
            return row
        v=observed_json('visual_candidates.json'); a=observed_json('audio_candidates.json')
        data['local_perception']={'coverage':observed_json('chapter_coverage.json'),'black':v['black'],'freeze':v['freeze'],'flash':v['flash'],'gradual_transition_candidates':v['gradual_transition_candidates'],'spectral_boundaries':a['spectral_boundaries'],'caption_alignment_candidates':a['caption_alignment_candidates'],'total_face_layout_samples':len(v['face_layout_samples']),'vad_provider':a['vad_provider'],'vad_tested_range':a['vad_tested_range'],'diarization':a['diarization'],'lip_sync':a['lip_sync'],'receipt_sha256':receipt_hash}
    if audio or p.get('local_audio_records'):
        replay = (target.is_file() and _previous_dispatch(target, phase)
                  and 'local_audio_records_sha256' not in read(target).get('provenance', {}))
        rows, audio_hash = local_audio_snapshot(p, audio or p['local_audio_records'], phase, replay=replay)
        data['local_audio_text'] = rows
        if not replay:
            data['provenance']['local_audio_records_sha256'] = audio_hash
    if p.get('local_dense_records'):
        data['dense_frame_metadata']=[]
        for r in read(p['local_dense_records']):
            rows=read(Path(next(f for f in r['artifact_hashes'] if f.endswith('metrics.json'))))
            warm=[v for v in rows if v['warm_saturated_pixel_ratio']>.20]
            data['dense_frame_metadata'].append({'actual_pts_range':r['actual_pts_range'],'actual_frames':r['actual_frames'],'max_warm_ratio':r['max_warm_ratio'],'warm_peak_time':r['warm_peak_time'],'warm_over_20_percent_range':[warm[0]['actual_pts_seconds'],warm[-1]['actual_pts_seconds']] if warm else None,'warm_over_20_percent_frames':len(warm),'median_warm_ratio':sorted(v['warm_saturated_pixel_ratio'] for v in rows)[len(rows)//2],'interpretation':'warm color occupancy confirms temporal pixels only; not a technical defect or emotional response'})
    if p.get('local_vlm_gate'):
        gate=read(p['local_vlm_gate']); data['local_vlm_gate']={k:gate[k] for k in ['automatic_semantic_use','reason','validated_findings','false_or_unreliable_claims','limits']}
    if phase=='source_check':
        data['source_mapping'],mapping_hash=_snapshot(base/'mapping.json')
        if (p['identity'].get('material_report_sha256')
                and p['artifact_hashes'].get(str((base/'mapping.json').resolve()))!=mapping_hash):
            raise ValueError('unsealed material preview mapping')
        data['mapping_rule']='output_time - segment.start + source_range.in_sec; only inside corresponding segment; never a constant URL time offset'
        clock = data.get('sync_inventory',{}).get('time_mapping')
        mapping = data['source_mapping']
        segments = mapping if isinstance(mapping,list) else mapping.get('segments',[])
        if any('time_transform' in row for row in segments) or (isinstance(clock,dict) and clock.get('lipsync_exclusions')):
            data['mapping_rule']='Within half-open intervals use separate picture and sound parents in sync_inventory.time_mapping. Use selected PTS for conformed inserts. A declared transform is not proof of rendered timing. Leave missing or ambiguous mappings UNKNOWN.'
        if p.get('source_context'):
            context=p['source_context']; path=Path(context['path'])
            if p['artifact_hashes'].get(str(path))!=context['sha256'] or sha(path)!=context['sha256']:
                raise ValueError('unsealed source capture metadata')
            source=read(path)
            if source.get('sample_sha256')!=p['identity']['media_sha256'] or source.get('kind')!='SOURCE_CAPTURE_CONTEXT':
                raise ValueError('source capture metadata/media mismatch')
            data['source_capture_context']=source
            data['provenance']['source_context_sha256']=context['sha256']
            data['source_context_rule']='Later pure provenance/rights/capture metadata, after sealed blind initial review; technical timing is not perceived lip sync or aesthetic PASS'
        if p.get('director_job'):
            job=Path(p['director_job']); manifest=read(job/'job_manifest.json'); matched=manifest.get('review',{}).get('sha256')==p['identity']['media_sha256']
            if manifest.get('studio_task') and (job/'source_manifest.json').is_file():
                source=read(job/'source_manifest.json'); brief=manifest['studio_task']['brief']
                data['asset_provenance']={'mode':brief['mode'],'motion_type':brief['motion_type'],
                    'goal':brief['goal'],'content_profile':brief['content_profile'],'audio_policy':brief['audio_policy'],
                    'target':brief['target'],'generated_subject_action':source.get('generated_subject_action'),
                    'mapping':source.get('mapping',[]),'audio_mapping':source.get('audio_mapping',[]),
                    'claim_boundary':'Declared/hash-bound provenance and intended motion, not observed semantic or license verification'}
                data['provenance']['source_manifest_sha256']=sha(job/'source_manifest.json')
            q=read(job/'QA.json') if (job/'QA.json').exists() else {}
            later_qa={'same_review_hash':matched,'qa_sha256':sha(job/'QA.json') if q else None,'checks':q.get('checks',[]),'pending_human':q.get('pending_human',[]),'claim_boundary':'technical checks are not aesthetic approval'}
            old_dispatch = target.exists() and _previous_dispatch(target,phase)
            if matched and old_dispatch:
                sealed_later = read(target).get('later_technical_qa') or {}
                for name in ('auto_review_summary', 'review_capabilities', 'narrative_checks'):
                    if name in sealed_later:
                        later_qa[name] = sealed_later[name]
            if matched and not old_dispatch and (job / 'qa/automated.json').is_file():
                try:
                    summary = _bound_auto_summary(job, manifest, p['identity']['media_sha256'])
                    if summary:
                        later_qa['auto_review_summary'] = summary
                except (ValueError, TypeError, AttributeError, KeyError, OSError, RuntimeError):
                    later_qa['auto_review_binding'] = 'UNVERIFIED'
            if matched and not old_dispatch and (job/'research/run.json').is_file():
                try:
                    facts = _current_story_facts(job, manifest, manifest['review']['plan_hash'])
                    if facts:
                        later_qa['narrative_checks'] = facts
                except (ValueError, TypeError, AttributeError, KeyError, OSError, RuntimeError, ArithmeticError):
                    later_qa['narrative_checks'] = {'status':'UNKNOWN'}
            if matched and not old_dispatch and isinstance(manifest.get('review_capabilities_config'), dict):
                try:
                    import review_capabilities as rcap
                    rcfg = manifest['review_capabilities_config']
                    later_qa['review_capabilities'] = rcap.detect_review_capabilities(
                        model_name=rcfg.get('model_name'),
                        enable_native_av=rcfg.get('enable_native_av') is True,
                        privacy_policy=str(rcfg.get('privacy_policy') or 'LOCAL_MEDIA_ONLY'),
                        media_consent=rcfg.get('media_consent'),
                        media_sha256=p['identity']['media_sha256'],
                        plan_hash=manifest.get('review', {}).get('plan_hash'),
                    )
                except Exception:
                    pass
            data['later_technical_qa']=later_qa
    if (phase=='source_check' and p.get('director_job') and matched
            and (manifest.get('identity') or {}).get('platform')=='local_test'
            and not manifest.get('studio_task')
            and not (target.exists() and 'local_source_anchors' not in read(target)
                     and _previous_dispatch(target,phase))):
        for name,observed in (('mapping.json',mapping_hash),('subtitles.json',subtitle_hash)):
            if p.get('artifact_hashes',{}).get(str((base/name).resolve())) != observed:
                raise ValueError('unsealed local review mapping or captions')
        local=local_source_anchors(job,manifest,p['identity']['media_sha256'],segments,cues,clock=clock)
        if local:
            data['local_source_anchors']=local
    if material_cuts:
        from cut_observations import project
        source = data['source_mapping']['segments'] if phase == 'source_check' else None
        data['cut_observations'] = project(audit, cues, v, a, mapping=source)
    if phase=='independent':
        validate_initial_fields(data)
    if target.exists():
        sealed=read(target)
        if ('sync_inventory' in data and 'sync_inventory' not in sealed
                and _previous_dispatch(target, phase)):
            del data['sync_inventory']
        if 'sync_inventory' in sealed and 'sync_inventory' not in data and p.get('director_job'):
            from sync_inventory import read_sync_inventory
            inventory = read_sync_inventory(job,p['identity']['media_sha256'])
            data['sync_inventory'] = _blind_inventory(inventory) if phase == 'independent' else inventory
            if phase == 'independent':
                validate_initial_fields(data)
        if sealed!=data: raise ValueError('sealed text packet changed; use a new packet revision')
    else: write(target,data)
    return target
