"""Evidence-bound creative planning over the existing Director Job and Plan.

This validates an accountable proposal, not artistic quality or human perception.
It never opens media, renders, generates, or alters a private profile.
"""
from __future__ import annotations
import copy, hashlib, json, math, re
from pathlib import Path

VERSION = 3
JOURNEY = {'experience','conflict','choice','cost','turning_point','growth'}

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def plan_fingerprint(plan):
    value=copy.deepcopy(plan)
    for key in ('updated_at','patch_revision','readiness','chunk_cache'):
        value.pop(key,None)
    if plan.get('chunk_cache',{}).get('render_settings'):
        value['creative_render_settings']=plan['chunk_cache']['render_settings']
    for seg in value.get('segments',[]):
        evidence=seg.get('evidence',{})
        evidence.pop('cut_basis',None)
        if not evidence:seg.pop('evidence',None)
    return digest(value)

def read_text(path):
    p=Path(path)
    if p.suffix.lower() not in {'.json','.md','.txt'} or p.stat().st_size>8*1024*1024:
        raise ValueError('CREATIVE_TEXT_BOUNDARY')
    return json.loads(p.read_text('utf-8-sig'))

def text(value,label):
    if not isinstance(value,str) or not value.strip():raise ValueError('CREATIVE_REQUIRED: '+label)

def number(value,label):
    if type(value) not in (int,float) or not math.isfinite(value):raise ValueError('CREATIVE_NUMBER: '+label)
    return value

def _plan_seconds(value):
    """Keep rational Plan cuts compatible with numeric evidence timestamps."""
    from video_workflow import parse_rational
    try:
        seconds=float(parse_rational(value))
    except (TypeError,ValueError,OverflowError,ZeroDivisionError) as exc:
        raise ValueError('CREATIVE_INVALID_PLAN_CLOCK') from exc
    return number(seconds,'plan_seconds')

def validate(proposal,plan,research,profile,source_metadata=None):
    """Source/Plan validity is additionally enforced by the original Director."""
    if proposal.get('schema_version')!=VERSION:raise ValueError('CREATIVE_VERSION')
    if proposal.get('profile_context_sha256')!=profile['context_sha256']:raise ValueError('CREATIVE_PROFILE_CHANGED')
    if proposal.get('plan_creative_sha256')!=plan_fingerprint(plan):raise ValueError('CREATIVE_PLAN_CHANGED')
    if proposal.get('research_sha256')!=digest(research):raise ValueError('CREATIVE_RESEARCH_CHANGED')
    rows=research.get('transcript',{}).get('segments',[])
    if not rows:raise ValueError('CREATIVE_SOURCE_TEXT_REQUIRED')
    segments={s['id']:s for s in plan.get('segments',[])}
    keep={k for k,s in segments.items() if s.get('decision')=='KEEP'}
    evidence={}
    normalize=lambda value:' '.join(str(value).split()).casefold()
    for e in proposal.get('evidence',[]):
        if not e.get('id') or e['id'] in evidence:raise ValueError('CREATIVE_EVIDENCE_ID')
        start=number(e.get('start'),'evidence.start');end=number(e.get('end'),'evidence.end')
        if not 0<=start<end:raise ValueError('CREATIVE_EVIDENCE_RANGE')
        text(e.get('quote'),'evidence.quote');text(e.get('interpretation'),'evidence.interpretation')
        if e.get('timeline')=='research':
            duration=research.get('meta',{}).get('duration_seconds',0)
            if end>duration:raise ValueError('CREATIVE_EVIDENCE_RANGE')
            corpus=' '.join(r.get('text','') for r in rows if start<=float(r.get('start',r.get('seconds',0)))<end)
        elif e.get('timeline')=='source':
            s=segments.get(e.get('segment_id'),{})
            spec=s.get('spec',{})
            if not s or start<_plan_seconds(spec.get('in_sec',0)) or end>_plan_seconds(spec.get('out_sec',0)):
                raise ValueError('CREATIVE_SOURCE_SEGMENT_RANGE')
            corpus=s.get('original_quote','')
        else:raise ValueError('CREATIVE_TIMELINE')
        if normalize(e['quote']) not in normalize(corpus):raise ValueError('CREATIVE_QUOTE_UNSUPPORTED')
        evidence[e['id']]=e
    if not evidence:raise ValueError('CREATIVE_EVIDENCE_REQUIRED')
    def cited(item,label,allow_unknown=False):
        text(item.get('statement') or item.get('reason') or item.get('assessment') or item.get('keep_reason'),label)
        ids=item.get('evidence_ids',[])
        if not isinstance(ids,list) or len(ids)!=len(set(ids)) or any(x not in evidence for x in ids):
            raise ValueError('CREATIVE_CITATION: '+label)
        if not ids and not (allow_unknown and item.get('status') in {'UNKNOWN','NOT_APPLICABLE'}):
            raise ValueError('CREATIVE_CITATION_REQUIRED: '+label)
    statement=proposal.get('director_statement',{})
    for key in ('core_question','theme','intended_audience','form_rationale'):
        text(statement.get(key),'director_statement.'+key)
    cited(statement,'director_statement')
    journey=proposal.get('character_journey',[])
    if len(journey)!=len(JOURNEY) or {j.get('dimension') for j in journey}!=JOURNEY:
        raise ValueError('CREATIVE_JOURNEY_COVERAGE')
    for j in journey:
        if j.get('status') not in {'SUPPORTED','INFERRED','UNKNOWN','NOT_APPLICABLE'}:raise ValueError('CREATIVE_JOURNEY_STATUS')
        cited(j,'journey',True)
        if j['status'] in {'UNKNOWN','NOT_APPLICABLE','INFERRED'}:text(j.get('limitation'),'journey.limitation')
    chapters=proposal.get('chapters',[]);seen_chapters=set();seen_segments=[]
    for c in chapters:
        if not c.get('id') or c['id'] in seen_chapters:raise ValueError('CREATIVE_CHAPTER_ID')
        for key in ('title','dramatic_question','keep_reason','audience_orientation','intended_emotion'):
            text(c.get(key),'chapter.'+key)
        cited(c,'chapter')
        prior=c.get('relationship',{})
        if prior.get('kind') not in {'opening','causal','chronological','contrast','question_answer','uncertain'}:
            raise ValueError('CREATIVE_CHAPTER_RELATION')
        if prior.get('previous') not in seen_chapters|{None}:raise ValueError('CREATIVE_CHAPTER_CAUSAL_ORDER')
        if seen_chapters and prior.get('previous') is None:raise ValueError('CREATIVE_CHAPTER_LINK_REQUIRED')
        if not seen_chapters and prior.get('kind')!='opening':raise ValueError('CREATIVE_OPENING_REQUIRED')
        cited(prior,'chapter.relationship')
        current=c.get('segment_ids',[])
        if not current or any(x not in keep for x in current):raise ValueError('CREATIVE_CHAPTER_SEGMENT')
        covered={evidence[x].get('segment_id') for x in c['evidence_ids'] if evidence[x].get('timeline')=='source'}
        if not set(current)<=covered:raise ValueError('CREATIVE_CHAPTER_SOURCE_COVERAGE')
        seen_segments.extend(current);seen_chapters.add(c['id'])
    if set(seen_segments)!=keep or len(seen_segments)!=len(set(seen_segments)):
        raise ValueError('CREATIVE_CHAPTER_COVERAGE')
    decisions=proposal.get('source_decisions',[])
    if len(decisions)!=len(evidence) or {d.get('evidence_id') for d in decisions}!=set(evidence):
        raise ValueError('CREATIVE_SELECTION_COVERAGE')
    protected=set()
    for d in decisions:
        if d.get('decision') not in {'KEEP','OMIT','PROTECT','HUMAN_CHECK'}:raise ValueError('CREATIVE_SELECTION')
        text(d.get('reason'),'source_decision.reason')
        e=evidence[d['evidence_id']]
        if d['decision']=='PROTECT':
            s=segments.get(e.get('segment_id'),{})
            if e.get('timeline')!='source' or not any(_plan_seconds(a)<=e['start'] and _plan_seconds(b)>=e['end'] for a,b in s.get('protect',[])):
                raise ValueError('CREATIVE_PROTECT_NOT_IN_PLAN')
            protected.add(d['evidence_id'])
    for pivot in proposal.get('emotional_pivots',[]):
        cited(pivot,'emotional_pivot');text(pivot.get('preserve'),'emotional_pivot.preserve')
    if not proposal.get('emotional_pivots'):text(proposal.get('emotional_pivots_limitation'),'emotional_pivots_limitation')
    visual=proposal.get('visual_design',{})
    for key in ('composition','interview_treatment','archive_layout','continuity','subtitle_rationale','music_voice_policy','transition_rationale'):
        text(visual.get(key),'visual.'+key)
    if visual.get('dialogue_priority') is not True:raise ValueError('CREATIVE_DIALOGUE_PRIORITY')
    target=visual.get('target',{})
    width=number(target.get('width'),'visual.width');height=number(target.get('height'),'visual.height')
    if width<=0 or height<=0:raise ValueError('CREATIVE_RESOLUTION')
    configured=plan.get('chunk_cache',{}).get('render_settings',{})
    if any(key in configured and configured[key]!=target[key] for key in ('width','height')):
        raise ValueError('CREATIVE_RENDER_TARGET_MISMATCH')
    if min(width,height)<1080 or max(width,height)<1920:
        limitation=visual.get('source_resolution_limitation',{})
        text(limitation.get('reason'),'source_resolution_limitation')
        probe=(source_metadata or {}).get('probe',{})
        sw=number(probe.get('width'),'source.width');sh=number(probe.get('height'),'source.height')
        if (sw<=0 or sh<=0 or (min(sw,sh)>=1080 and max(sw,sh)>=1920) or
                limitation.get('source_metadata_sha256')!=digest(source_metadata)):
            raise ValueError('CREATIVE_RESOLUTION_EXCEPTION_UNPROVEN')
    for key in ('font_px','line_height','max_lines','safe_margin_fraction','reading_chars_per_second'):
        if number(visual.get(key),'visual.'+key)<=0:raise ValueError('CREATIVE_VISUAL_PARAMETER')
    if visual['max_lines']>4 or visual['safe_margin_fraction']>=.5:raise ValueError('CREATIVE_VISUAL_BOUNDS')
    palette=visual.get('palette',[])
    if not palette or any(not isinstance(x,str) or not re.fullmatch('#[a-fA-F0-9]{6}',x) for x in palette):
        raise ValueError('CREATIVE_PALETTE')
    broll={e['id'] for e in plan.get('entities',[]) if e.get('type')=='BROLL'}
    matching=visual.get('broll_relations',[])
    if len(matching)!=len(broll) or {r.get('entity_id') for r in matching}!=broll:raise ValueError('CREATIVE_BROLL_COVERAGE')
    for item in matching:
        cited(item,'broll');text(item.get('semantic_relation'),'broll.semantic_relation')
    methods=proposal.get('method_choices',[])
    if methods:
        import sys
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'video-reviewer-agent'))
        from intelligence import select
        selected=select(proposal.get('context_tags',[]))
        applicable={r['technique']['id'] for r in selected['techniques']}
        for method in methods:
            if method.get('technique_id') not in applicable:raise ValueError('CREATIVE_METHOD_NOT_APPLICABLE')
            cited(method,'method');text(method.get('limitation'),'method.limitation')
    checks=[]
    for entity in plan.get('entities',[]):
        if entity.get('type')!='SUBTITLE':continue
        body=entity.get('text','');seconds=_plan_seconds(entity.get('end',0))-_plan_seconds(entity.get('start',0))
        issues=[]
        if len(body.splitlines())>visual['max_lines']:issues.append('Target subtitle line count exceeded')
        if seconds<=0 or len(re.sub(r'\s','',body))/seconds>visual['reading_chars_per_second']:
            issues.append('Target reading rate exceeded; actual readability needs human review')
        if entity.get('font_size') and entity['font_size']!=visual['font_px']:
            issues.append('Explicit Plan font size differs from the declared design target')
        if issues:checks.append({'entity_id':entity['id'],'start':entity.get('start'),'end':entity.get('end'),'status':'HUMAN_REQUIRED','issues':issues})
    return {'schema_version':VERSION,'status':'STRUCTURAL_EVIDENCE_VALIDATED_NOT_AESTHETIC_APPROVAL',
        'plan_creative_sha256':plan_fingerprint(plan),'profile_context_sha256':profile['context_sha256'],
        'research_sha256':digest(research),'source_sha256':plan.get('source_hash'),'protected_evidence_ids':sorted(protected),
        'chapter_count':len(chapters),'visual_text_findings':checks,
        'visual_scope':'Plan text/timing/explicit parameters only. ASS styling, pixels, colour harmony, facial reactions and emotional transitions require actual perception.',
        'capability_limits':['Continuous audiovisual/aesthetic judgment requires actual perception and human review']}

def record(d,proposal,plan):
    d.mutable()
    if d.m.get('studio_task'):raise ValueError('CREATIVE_DOCUMENTARY_ONLY_I2V_FROZEN')
    d.validate(plan)
    research=read_text(d.job/'research/run.json')
    from studio_profiles import context,record as profile_record
    selected=proposal.get('profile_rule_ids') or None
    profile=context(mode='documentary',role='director',phase='edit',rule_ids=selected)
    receipt=validate(proposal,plan,research,profile,read_text(d.job/'source_manifest.json'))
    profile_record(d.job,mode='documentary',role='director',phase='edit',rule_ids=selected)
    from studio_knowledge import search as knowledge_search
    query=' '.join([proposal['director_statement']['core_question'],proposal['director_statement']['theme'],
                    *proposal.get('context_tags',[])])
    knowledge=knowledge_search(query,exclude_work=str(d.job.resolve()))
    # Director-only memories are not part of the later published proposal.
    # Keep the detailed retrieval in Director research; expose its digest only.
    knowledge_sha=digest(knowledge)
    knowledge_path=d.job/'research/director-knowledge'/(knowledge_sha+'.json')
    import director as vd
    if not knowledge_path.exists():vd.write(knowledge_path,knowledge)
    content={**copy.deepcopy(proposal),'validation':receipt,
        'knowledge_context':{'role':'director','retrieval_sha256':knowledge_sha,
                             'scope':'DIRECTOR_PRIVATE_RETRIEVAL_NOT_REVIEWER_EVIDENCE'}}
    target=d.job/'CREATIVE_CONTRACT.json'
    version=d.job/'research/creative-proposals'/(digest(content)+'.json')
    import director as vd
    if not version.exists():vd.write(version,content)
    vd.write(target,content)
    d.m['creative_contract_version']=VERSION
    d.m['cinematic_intelligence']={**receipt,'contract_path':str(target),'contract_sha256':vd.filehash(target),'version_path':str(version),
        'knowledge_receipt_path':str(knowledge_path),'knowledge_receipt_sha256':vd.filehash(knowledge_path)}
    d.m['stages']['creative_plan']={'status':'DONE','outputs':[str(version),str(target)],
        'output_hashes':{str(version):vd.filehash(version),str(target):vd.filehash(target)},
        'dependencies':['research','source'],'evidence':[receipt],'attempts':1}
    d.event('creative_plan_recorded',contract_sha256=vd.filehash(target))
    return d.m['cinematic_intelligence']

def require(d,plan):
    if d.m.get('creative_contract_version')!=VERSION or d.m.get('studio_task'):return
    binding=d.m.get('cinematic_intelligence',{})
    target=d.job/'CREATIVE_CONTRACT.json'
    if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest()!=binding.get('contract_sha256'):
        raise ValueError('CREATIVE_PLAN_REQUIRED: record an evidenced creative-plan before formal editing')
    contract=read_text(target)
    if d.m.get('managed_revision_id'):
        from revision_write_fence import managed_marker
        marker=managed_marker(d.job)
        if not marker:
            raise ValueError('CREATIVE_REVISION_TARGET_CONTRACT_MISMATCH')
        authority=marker['authority']
        required={'managed_revision_id':d.m['managed_revision_id'],'target_job_id':d.m['job_id'],
                  'source_contract_sha256':authority['creative_contract_sha256'],'task_sha256':authority['task_sha256'],
                  'action_sha256':authority['action_sha256'],'creative_decision_sha256':authority['creative_decision_sha256']}
        if contract.get('revision_binding')!=required:
            raise ValueError('CREATIVE_REVISION_TARGET_CONTRACT_MISMATCH')
    from studio_profiles import context
    profile=context(mode='documentary',role='director',phase='edit',rule_ids=contract.get('profile_rule_ids') or None)
    validate(contract,plan,read_text(d.job/'research/run.json'),profile,read_text(d.job/'source_manifest.json'))

def verified_revision_proposal(old,original):
    from director import filehash
    from studio_profiles import context

    source=old/'CREATIVE_CONTRACT.json'
    source_binding=read_text(old/'job_manifest.json').get('cinematic_intelligence',{})
    if (not source.is_file() or Path(source_binding.get('contract_path','')).resolve()!=source
            or source_binding.get('contract_sha256')!=filehash(source)
            or source_binding.get('plan_creative_sha256')!=plan_fingerprint(original)):
        raise ValueError('CREATIVE_REVISION_SOURCE_CONTRACT_MISMATCH')
    contract=read_text(source)
    profile=context(mode='documentary',role='director',phase='edit',rule_ids=contract.get('profile_rule_ids') or None)
    validate(contract,original,read_text(old/'research/run.json'),profile,read_text(old/'source_manifest.json'))
    return contract,profile,filehash(source)


def rebind_revision(d,old,original,plan,action,authority):
    """Carry the verified source proposal to the one authorized subtitle delta."""
    from director import filehash, write
    from workflow_orchestrator import digest as authority_digest
    from evidence_revision import revision_plan
    from revision_write_fence import require_write

    require_write(d.job,d.job/'CREATIVE_CONTRACT.json',managed=True)
    if (authority_digest(action)!=authority['action_sha256'] or revision_plan(original,action,d.job)!=plan
            or not authority.get('creative_decision_sha256')):
        raise ValueError('CREATIVE_REVISION_BINDING_REQUIRED')
    contract,profile,source_hash=verified_revision_proposal(old,original)
    if source_hash!=authority['creative_contract_sha256']:
        raise ValueError('CREATIVE_REVISION_SOURCE_CONTRACT_MISMATCH')
    contract['plan_creative_sha256']=plan_fingerprint(plan)
    contract['revision_binding']={'managed_revision_id':authority['managed_revision_id'],
        'target_job_id':authority['target_job_id'],'source_contract_sha256':source_hash,
        'task_sha256':authority['task_sha256'],'action_sha256':authority['action_sha256'],
        'creative_decision_sha256':authority['creative_decision_sha256']}
    receipt=validate(contract,plan,read_text(d.job/'research/run.json'),profile,read_text(d.job/'source_manifest.json'))
    contract['validation']=receipt
    target=d.job/'CREATIVE_CONTRACT.json'
    if target.exists() and read_text(target)!=contract:
        raise ValueError('CREATIVE_REVISION_TARGET_CONTRACT_CONFLICT')
    if not target.exists():
        write(target,contract)
    d.m['cinematic_intelligence']={**receipt,'contract_path':str(target),'contract_sha256':filehash(target)}
    d.m['stages']['creative_plan']={'status':'DONE','outputs':[str(target)],
        'output_hashes':{str(target):filehash(target)},'dependencies':['research','source'],
        'evidence':[receipt,contract['revision_binding']],'attempts':1}
    d.save()


def decide(d,task_path,payload):
    """Record each response against the original sealed review, not overwrite it."""
    d.mutable()
    from workflow_orchestrator import consume_revision
    task=read_text(task_path);consume_revision(d.job,task_path,False)
    report=read_text(task['report']['path'])
    findings={f['id']:f for f in report['findings']}
    protections={f['id']:f for f in report['preservation_notes']}
    rows=payload.get('decisions',[])
    if len(rows)!=len(findings) or {x.get('finding_id') for x in rows}!=set(findings):
        raise ValueError('CREATIVE_DECISION_COVERAGE')
    for row in rows:
        if row.get('decision') not in {'ACCEPT','REJECT','DEFER','HOLD'}:raise ValueError('CREATIVE_DECISION')
        for key in ('reason','expected_effect','side_effects'):text(row.get(key),'decision.'+key)
        f=findings[row['finding_id']]
        if (not isinstance(row.get('evidence'),list) or not row['evidence'] or
            any(x not in f['evidence'] for x in row['evidence'])):raise ValueError('CREATIVE_DECISION_EVIDENCE')
        overlaps={p['id'] for p in protections.values() if p['start']<f['end'] and f['start']<p['end']}
        if set(row.get('preserve_ids',[]))-set(protections):raise ValueError('CREATIVE_PROTECTION_UNKNOWN')
        if not overlaps.issubset(set(row.get('preserve_ids',[]))):raise ValueError('CREATIVE_PROTECTION_UNACKNOWLEDGED')
        if row['decision']=='ACCEPT' and (f.get('human_required') or overlaps):
            raise ValueError('CREATIVE_HUMAN_REQUIRED: protected or uncertain change must be deferred')
    result={'schema_version':VERSION,'task_path':str(Path(task_path).resolve()),
        'report_path':task['report']['path'],'task_sha256':hashlib.sha256(Path(task_path).read_bytes()).hexdigest(),
        'report_sha256':task['report']['sha256'],'media_sha256':task['media']['sha256'],
        'plan_sha256':task['plan']['sha256'],'decisions':copy.deepcopy(rows),
        'preservation_ids':sorted(protections),'media_modified':False,'original_review_preserved':True}
    from workflow_orchestrator import authorize_creative_decision, creative_decision_binding
    from revision_write_fence import Operation, managed_marker, metadata_write_scope
    import director as vd
    scoped=managed_marker(d.job) or d.m.get('managed_revision_id') or report.get('evidence_review')
    if scoped:
        accepts=any(row['decision']=='ACCEPT' for row in rows)
        active=Path(d.m.get('creative_decision',{}).get('path',''))
        if not accepts and (not active.is_file() or read_text(active).get('task_sha256')!=result['task_sha256']):
            return result
        with authorize_creative_decision(d,task_path,task,report,rows) as dispatch_id:
            previous=read_text(active) if active.is_file() else {}
            binding=previous.get('decision_binding',{})
            if binding and previous['task_sha256']==result['task_sha256']:
                if vd.filehash(active)!=d.m['creative_decision']['sha256']:
                    raise ValueError('CREATIVE_DECISION_HISTORY_CONFLICT')
                predecessor=(binding.get('supersedes') if previous['decisions']==rows
                             else binding['decision_id'])
            else:
                predecessor=None
            result['decision_binding']=creative_decision_binding(d.m,task,result['task_sha256'],
                                                                rows,dispatch_id,predecessor)
            history=d.job/'history'/('creative-decision-'+digest(result)+'.json')
            with metadata_write_scope(d.job,Operation.CREATIVE_ACCEPT,creative_history=history):
                publish_decision(d,result,history,vd)
    else:
        history=d.job/'history'/('creative-decision-'+digest(result)+'.json')
        publish_decision(d,result,history,vd)
    return result


def publish_decision(d,result,history,vd):
    current=d.job/'DIRECTOR_DECISION.json'
    descriptor={'path':str(history),'report_sha256':result['report_sha256']}
    if history.exists() and read_text(history)!=result:
        raise ValueError('CREATIVE_DECISION_HISTORY_CONFLICT')
    if not history.exists():
        vd.write(history,result)
    descriptor['sha256']=vd.filehash(history)
    if d.m.get('creative_decision')==descriptor and current.is_file() and read_text(current)==result:
        return
    if not current.is_file() or read_text(current)!=result:
        vd.write(current,result)
    d.m['creative_decision']=descriptor
    d.event('creative_review_decided',receipt=str(history))
