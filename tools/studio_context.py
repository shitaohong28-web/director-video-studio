"""Bounded, read-only stage views over existing Job/workflow state."""
import argparse
import hashlib
import json
from pathlib import Path
from studio_profiles import context as profile_context

def load(path):
    p = Path(path)
    if p.stat().st_size > 8 * 1024 * 1024:
        raise ValueError('Metadata exceeds bounded stage view; inspect targeted ranges')
    return json.loads(p.read_text(encoding='utf-8-sig'))

def ref(path):
    p = Path(path)
    if not p.is_file():
        return {'path': str(p), 'status': 'ABSENT'}
    if p.suffix.lower() not in {'.json', '.md', '.toml', '.txt'}:
        raise ValueError('Stage view only hashes text metadata, never media')
    return {'path': str(p), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}

def model_policy(review_type):
    return {'model': 'gpt-6-luna' if review_type == 'SOURCE_QUALITY_REVIEW' else 'gpt-6.1-sol',
            'reasoning_effort': 'medium' if review_type == 'SOURCE_QUALITY_REVIEW' else 'high',
            'override_scope': 'Only use when present in the current native tool catalog. Never silently substitute unavailable models.'}

def job_profile(folder, manifest):
    state_path=folder/'STATE.json'
    frozen=manifest.get('state')=='FINALIZED' or (state_path.is_file() and load(state_path).get('final_master_frozen'))
    if frozen:
        return {'scope':'FROZEN_JOB_REFERENCE_ONLY','snapshot':manifest.get('profile_snapshot'),
                'current_user_profile_not_loaded':True}
    value=profile_context(mode='documentary' if manifest.get('production_mode')=='VIDEO_PRODUCTION' else 'general')
    value['scope']='CURRENT_QUERY';value['intake_snapshot']=manifest.get('profile_snapshot')
    return value

def job_view(folder):
    folder = Path(folder).resolve(strict=True)
    m = load(folder / 'job_manifest.json')
    action = m.get('next_action') or {}
    from studio_budget import enforcement_enabled, disabled_view
    budget=m.get('token_budget')
    if not enforcement_enabled():
        cost=disabled_view()
    elif budget:
        from studio_budget import state_view
        measured=state_view(budget)
        cost={k:measured[k] for k in ('status','measured_total_tokens','reserved_tokens','agent_calls')}
        cost['detail_command']='tools/studio_budget.py status --job '+str(folder)
    else: cost={'status':'UNCONFIGURED','usage':'UNKNOWN'}
    return {'kind': 'DIRECTOR_STAGE_CONTEXT', 'job': str(folder), 'job_id': m.get('job_id'),
            'token_budget': cost,
            'state': m.get('state'), 'mode': m.get('studio_task', {}).get('mode', 'VIDEO_PRODUCTION'),
            'director_runtime': m.get('studio_task', {}).get('director_runtime', m.get('director_runtime')),
            'next_action': {k: action[k] for k in ('kind', 'command', 'reason', 'workflow', 'media_sha256') if k in action},
            'review': m.get('review'), 'stages': {k: {'status': v.get('status'), 'cache_hit': v.get('cache_hit')} for k, v in m.get('stages', {}).items()},
            'dependencies': [ref(folder / 'job_manifest.json'), ref(folder / 'MASTER_EDIT_PLAN.json')],
            'load_policy': 'Read only the current action inputs. Valid cache/proof reuse needs matching media, plan, source, subtitles and semantic dependencies. FINAL approval is never inherited.',
            'media_not_opened': True,
            'profile': job_profile(folder,m)}

def workflow_view(folder):
    folder = Path(folder).resolve(strict=True)
    state = load(folder / 'workflow.json')
    coord = state.get('coordination', {})
    pending = coord.get('dispatches', {}).get(coord.get('pending'), {})
    task = pending.get('task', {})
    task_view = {k: task.get(k) for k in ('task_id', 'owner', 'phase', 'version', 'inputs', 'outputs', 'resume_position', 'media_disclosure') if k in task}
    return {'kind': 'DIRECTOR_REVIEW_CONTEXT', 'workflow': str(folder), 'status': state.get('status'),
            'review_type': state.get('review_type'), 'pending': task_view,
            'dispatch_status': pending.get('status'), 'round_count': len(state.get('rounds', [])),
            'max_rounds': state.get('max_rounds'), 'delivery': coord.get('delivery'),
            'task_detail': str(folder / ('round-%02d' % state['rounds'][-1]['round']) / 'task_request.json') if state.get('rounds') else None,
            'model_recommendation': model_policy(state.get('review_type')),
            'dependency': ref(folder / 'workflow.json'), 'media_not_opened': True,
            'profile': profile_context(mode='documentary' if state.get('review_type') == 'DOCUMENTARY_REVIEW' else 'image-to-video', role='reviewer'),
            'next_step': 'Reuse completed sealed review when still valid; otherwise claim the pending task, fresh native spawn, bind actual event/identity, then complete. Read prompt only from task_detail; never send whole workflow/history.'}

def main():
    p = argparse.ArgumentParser(description=__doc__)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument('--job'); group.add_argument('--workflow')
    p.add_argument('--out')
    a = p.parse_args()
    value = job_view(a.job) if a.job else workflow_view(a.workflow)
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if a.out:
        path = Path(a.out); path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + '\n', encoding='utf-8')
        print(json.dumps({'status': 'SAVED', 'path': str(path), 'bytes': len(text.encode('utf-8'))}))
    else:
        print(text)

if __name__ == '__main__':
    main()
