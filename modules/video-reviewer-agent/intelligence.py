"""Evidence-backed craft retrieval and scoped human feedback, without model training."""
from __future__ import annotations
import argparse,json,re
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
from studio_profiles import home as profile_home
from media import read,write,digest,now,sha,lock
LIBRARY=profile_home()/'memory/cinematic-reference-library'
PUBLIC_LIBRARY=Path(__file__).resolve().parent/'cinematic-reference-library'

QUESTIONS={
 'story':'What subject and message are supported by the supplied evidence?',
 'expectation':'Does the work meet its stated purpose for the intended audience?',
 'confusion':'Which identifiable sections need clarification, if any?',
 'unpaid_setups':'Are material claims or questions left unresolved within the task scope?',
 'climax_ending':'Is the ending consistent with the stated format and purpose?',
 'audiovisual_function':'Which visual and audio judgments have actual evidence and which remain unverified?',
 'top_changes':'What evidence-based changes or preservation decisions are warranted?'
}

def _catalog(library,name):
    path=Path(library)/name
    return read(path) if path.is_file() else []

def select(tags,library=None,limit=5):
    """Default combines public craft and private memory; explicit library stays isolated."""
    tags=set(tags)
    catalogs=[(Path(library),'explicit')] if library is not None else [(PUBLIC_LIBRARY,'public'),(LIBRARY,'private')]
    refs={};techniques={};origins={}
    for folder,scope in catalogs:
        refs.update({r['id']:r for r in _catalog(folder,'references.json')})
        for technique in _catalog(folder,'techniques.json'):
            techniques[technique['id']]=technique;origins[technique['id']]=scope
    eligible={key:r for key,r in refs.items() if r['study_status'] in {'TEXT_STUDIED','MEDIA_STUDIED'}}
    result=[]
    for t in techniques.values():
        overlap=tags&set(t['tags']); risks=tags&(set(t.get('avoid_tags',[]))|set(t.get('counterexample_tags',[])))
        sources=[eligible[x] for x in t['reference_ids'] if x in eligible]
        if not overlap or risks or not sources or not t.get('applicable_when') or not t.get('counterexamples'): continue
        result.append({'technique':t,'references':sources,'matched_tags':sorted(overlap),'retrieval_score':len(overlap),'not_style_mandate':True,
                       'library_scope':origins[t['id']],'not_user_preference':True})
    result.sort(key=lambda r:(-r['retrieval_score'],r['technique']['id']))
    feedback=[]
    folder=Path(library if library is not None else LIBRARY)/'human-feedback'
    for path in sorted(folder.glob('*.json')) if folder.exists() else []:
        f=read(path)
        if tags&set(f['context_tags']): feedback.append(f)
    return {'selected_at':now(),'context_tags':sorted(tags),'techniques':result[:limit],'human_feedback':feedback,'claim_boundary':'Reference-inspired hypotheses are not actual observations of the submitted film. No technique is a fixed style requirement.'}

def reference_add(data,library=LIBRARY):
    required={'id','title','source_url','creator','type','published_date','public_feedback','popularity','actually_studied','study_status','structure','craft','transfer','counterexamples','evidence','confidence','access_limits','copyright_limits'}
    if not required<=set(data): raise ValueError('reference missing provenance fields: '+str(required-set(data)))
    if data['study_status'] not in {'METADATA_ONLY','TEXT_STUDIED','MEDIA_STUDIED'}: raise ValueError('invalid study status')
    if any(not isinstance(data[k],str) or not data[k].strip() for k in ('id','title','source_url','creator','actually_studied','access_limits','copyright_limits')):
        raise ValueError('reference provenance must be nonblank')
    if data['study_status']!='METADATA_ONLY' and (not data['evidence'] or not data['counterexamples']):
        raise ValueError('studied reference requires evidence and counterexamples')
    if data['study_status']=='MEDIA_STUDIED' and not data.get('media_ranges'): raise ValueError('actual media study requires ranges and media hash/provider evidence')
    if data['study_status']=='METADATA_ONLY' and any(data.get(k) for k in ['structure','transfer']): raise ValueError('metadata-only references cannot claim creative analysis')
    with lock(library):
        p=Path(library)/'references.json'; refs=read(p) if p.exists() else []
        if any(r['id']==data['id'] for r in refs): raise ValueError('reference id already exists; use a new evidence revision')
        refs.append({**data,'recorded_at':now()}); write(p,refs)
    return data

def technique_add(data,library=LIBRARY):
    """Append a conditional, evidence-backed method; never infer a personal preference."""
    required={'id','tags','avoid_tags','reference_ids','principle','applicable_when','counterexamples',
              'review_question','evidence_needed','evidence_status','evidence','confidence','not_creator_imitation'}
    if not required<=set(data): raise ValueError('technique lacks applicability, counterexamples or evidence fields')
    if data['evidence_status'] not in {'TEXT_STUDIED','MEDIA_STUDIED'}: raise ValueError('technique evidence must be actually studied')
    for key in ('id','principle','applicable_when','review_question','confidence'):
        if not isinstance(data[key],str) or not data[key].strip(): raise ValueError('technique missing '+key)
    for key in ('tags','reference_ids','counterexamples','evidence_needed','evidence'):
        value=data[key]
        if not value or not isinstance(value,(str,list)) or (isinstance(value,str) and not value.strip()) or (isinstance(value,list) and any(not isinstance(x,str) or not x.strip() for x in value)):
            raise ValueError('technique needs nonblank '+key)
    if not isinstance(data['tags'],list) or not isinstance(data['reference_ids'],list) or not isinstance(data['avoid_tags'],list) or any(not isinstance(x,str) or not x.strip() for x in data['avoid_tags']):
        raise ValueError('technique tags and reference ids must be lists')
    if data['not_creator_imitation'] is not True: raise ValueError('techniques must be conditional craft, not creator imitation')
    refs={r['id']:r for r in _catalog(library,'references.json')}
    sources=[refs.get(key) for key in data['reference_ids']]
    if any(not r or r['study_status'] not in {'TEXT_STUDIED','MEDIA_STUDIED'} or not r.get('evidence') for r in sources):
        raise ValueError('technique references must exist with studied evidence in the selected library')
    if data['evidence_status']=='MEDIA_STUDIED' and not any(r['study_status']=='MEDIA_STUDIED' and r.get('media_ranges') for r in sources):
        raise ValueError('media-studied technique needs actual source media ranges')
    with lock(library):
        path=Path(library)/'techniques.json';techniques=read(path) if path.exists() else []
        if any(t['id']==data['id'] for t in techniques): raise ValueError('technique id already exists; use a new evidence revision')
        techniques.append({**data,'recorded_at':now(),'scope':'conditional_craft_not_personal_preference'});write(path,techniques)
    return data

def feedback_add(data,library=LIBRARY):
    required={'origin','statement','decision','finding_id','review_media_sha256','context_tags','reason','effect_status'}
    if not required<=set(data): raise ValueError('feedback lacks user statement or scope')
    if data['origin']!='human_user' or not data['statement'].strip() or data['decision'] not in {'accepted','rejected','mixed'}: raise ValueError('only actual human feedback may be recorded')
    if len(data['review_media_sha256'])!=64 or not data['context_tags']: raise ValueError('exact media hash and context tags required')
    if data['effect_status'] not in {'UNVERIFIED','IMPROVED','WORSE','MIXED','NO_CHANGE'}: raise ValueError('invalid effect status')
    if data['effect_status']!='UNVERIFIED' and not all(data.get(k) for k in ['before_report','after_report','effect_evidence']): raise ValueError('acceptance is not improvement; require real before/after evidence')
    if data['effect_status']!='UNVERIFIED':
        a,b=read(data['before_report']),read(data['after_report'])
        if a['media_sha256']==b['media_sha256'] or a['media_sha256']!=data['review_media_sha256']: raise ValueError('effect evidence requires distinct actual reviewed versions')
    value={**data,'id':digest(data)[:20],'recorded_at':now(),'scope':'contextual_evidence_not_universal_rule'}
    folder=Path(library)/'human-feedback'; folder.mkdir(exist_ok=True,parents=True)
    with lock(folder):
        p=folder/(value['id']+'.json')
        if not p.exists(): write(p,value)
    return value

def blueprint(package):
    p=read(package); root=Path(p.get('base_evidence',str(Path(package).parent))); shots=read(root/'shots.json'); audio=read(root/'audio_metrics.json')
    bounds=[0]+shots['detected_cuts']+[p['duration']]; durations=[b-a for a,b in zip(bounds,bounds[1:])]
    import statistics
    return {'schema_version':1,'media_sha256':p['identity']['media_sha256'],'source':p['media'],'analysis_basis':'actual FFmpeg scene threshold and audio measurements; no inferred director intention','coverage':p['chapters'],'cut_times':shots['detected_cuts'],'shot_duration_mean':statistics.mean(durations),'shot_duration_median':statistics.median(durations),'chapter_rhythm':[{'id':c['id'],'cut_count':sum(c['start']<=t<c['end'] for t in shots['detected_cuts']),'cuts_per_minute':60*sum(c['start']<=t<c['end'] for t in shots['detected_cuts'])/(c['end']-c['start'])} for c in p['chapters']],'silence_candidates':audio['silence_candidates'],'music_beats':'PENDING: no beat tracker/music separation performed','opening_sound_caption_interpretation':'Requires actual Reviewer observations, not statistics','not_an_aesthetic_score':True}

def main():
    ap=argparse.ArgumentParser(); ap.add_argument('--library'); sub=ap.add_subparsers(dest='cmd',required=True)
    p=sub.add_parser('select'); p.add_argument('--tags',nargs='+',required=True); p.add_argument('--out')
    p=sub.add_parser('knowledge');p.add_argument('--query',required=True);p.add_argument('--phase',choices=['independent','source_check'],required=True);p.add_argument('--sealed-receipt')
    p=sub.add_parser('reference-add'); p.add_argument('--file',required=True)
    p=sub.add_parser('technique-add'); p.add_argument('--file',required=True)
    p=sub.add_parser('feedback'); p.add_argument('--file',required=True)
    p=sub.add_parser('blueprint'); p.add_argument('--package',required=True); p.add_argument('--out',required=True)
    a=ap.parse_args()
    if a.cmd=='knowledge':
        from studio_knowledge import search
        r=search(a.query,role='reviewer',phase=a.phase,sealed_receipt=a.sealed_receipt)
    elif a.cmd=='select': r=select(a.tags,a.library)
    elif a.cmd=='reference-add': r=reference_add(read(a.file),a.library or LIBRARY)
    elif a.cmd=='technique-add': r=technique_add(read(a.file),a.library or LIBRARY)
    elif a.cmd=='feedback': r=feedback_add(read(a.file),a.library or LIBRARY)
    else: r=blueprint(a.package)
    if getattr(a,'out',None): write(a.out,r)
    print(json.dumps(r,ensure_ascii=False,indent=2))
if __name__=='__main__': main()
