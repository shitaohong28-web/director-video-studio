"""Measured native usage and pre-spawn budgets inside the existing Job manifest.

No model client, billing estimate, automatic budget increase, or in-flight token cap.
"""
import argparse
import json
import os
from pathlib import Path
from token_audit import collect, FIELDS

STAGES = ('research', 'planning', 'reviewer', 'rework', 'director')

def enforcement_enabled():
    """Only an explicit private environment boolean disables local accounting."""
    from studio_profiles import home
    explicit = os.environ.get('VIDEO_DIRECTOR_ENVIRONMENT_CONFIG')
    path = Path(explicit) if explicit else home() / 'environment.json'
    if not explicit and not path.exists():
        return True
    config = json.loads(path.read_text('utf-8-sig'))
    if not isinstance(config, dict):
        raise ValueError('Environment configuration must be an object')
    value = config.get('local_token_budget_enforcement', True)
    if type(value) is not bool:
        raise ValueError('local_token_budget_enforcement must be a boolean')
    return value

def disabled_view():
    return {'status': 'DISABLED', 'local_token_budget_enforcement': False,
            'historical_data': 'PRESERVED'}

def validate_policy(p):
    if set(p) != {'basis', 'total_tokens', 'agent_calls', 'stages'} or not isinstance(p['basis'], str) or not p['basis'].strip():
        raise ValueError('Budget requires an explicit measured basis and limits')
    if set(p['stages']) != set(STAGES):
        raise ValueError('Budget requires research/planning/reviewer/rework/director stages')
    for item in [p, *p['stages'].values()]:
        keys = ['total_tokens', 'agent_calls'] + (['reserve_tokens'] if item is not p else [])
        if item is not p and set(item) != set(keys): raise ValueError('Invalid stage budget')
        if any(type(item.get(k)) is not int or item[k] < 0 for k in keys): raise ValueError('Invalid budget limit')
        if item is not p and item['reserve_tokens'] > item['total_tokens']: raise ValueError('Reservation exceeds stage limit')

def state_view(b):
    stages = {}
    for stage in STAGES:
        records = [x for x in b['records'].values() if x['stage'] == stage]
        reservations = [x for x in b['tasks'].values() if x['stage'] == stage and x['status'] == 'RESERVED']
        stages[stage] = {k: sum(x['usage'][k] for x in records) for k in FIELDS}
        stages[stage].update(agent_calls=sum(x['stage'] == stage for x in b['tasks'].values()),
                             reserved_tokens=sum(x['tokens'] for x in reservations))
    total = sum(x['total_tokens'] for x in stages.values())
    reserved = sum(x['reserved_tokens'] for x in stages.values())
    exceeded = total + reserved > b['policy']['total_tokens'] or len(b['tasks']) > b['policy']['agent_calls']
    exceeded |= any(x['total_tokens'] + x['reserved_tokens'] > b['policy']['stages'][k]['total_tokens'] or x['agent_calls'] > b['policy']['stages'][k]['agent_calls'] for k,x in stages.items())
    return {'status': 'BUDGET_HOLD' if exceeded else 'WITHIN_BUDGET', 'measured_total_tokens': total,
            'reserved_tokens': reserved, 'agent_calls': len(b['tasks']), 'stages': stages,
            'bill': 'UNKNOWN', 'scope': 'Only ingested deduplicated native records. Unmetered work is UNKNOWN; reservations are estimates, not usage. Pre-spawn guard, not a hard in-flight platform limit.'}

def mutate(job, operation):
    # Reuse the Director Job lock/atomic writer and frozen-state guard.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'modules/video-director-agent'))
    import director
    job = Path(job).resolve()
    with director.lock(job):
        path = job / 'job_manifest.json'; m = director.read(path)
        state = director.read(job / 'STATE.json') if (job / 'STATE.json').exists() else {}
        if m.get('state') == 'FINALIZED' or state.get('final_master_frozen'):
            raise ValueError('Frozen Job budget is read-only')
        b = m.get('token_budget')
        result, changed = operation(b)
        if changed:
            m['token_budget'] = changed
            director.write(path, m)
        return result

def configure(job, policy):
    if not enforcement_enabled(): return disabled_view()
    validate_policy(policy)
    def op(b):
        if b is not None: raise ValueError('Budget already configured; no automatic limit increase')
        b = {'schema_version': 1, 'policy': policy, 'records': {}, 'tasks': {}, 'sources': []}
        return state_view(b), b
    return mutate(job, op)

def reserve(job, stage, task_id):
    if not enforcement_enabled(): return disabled_view()
    if stage not in STAGES or not task_id: raise ValueError('Invalid budget reservation')
    def op(b):
        if b is None: return {'status': 'UNCONFIGURED', 'usage': 'UNKNOWN'}, None
        if task_id in b['tasks']:
            if b['tasks'][task_id]['stage'] != stage: raise ValueError('Task stage changed')
            if b['tasks'][task_id]['status'] != 'RESERVED': raise ValueError('Metered task cannot spawn again')
            view=state_view(b)
            if view['status']=='BUDGET_HOLD': raise ValueError('TOKEN_BUDGET_HOLD: reconcile current measured overrun before retry')
            return view, None
        # Mutate only a copy; rejected claims cannot consume another reservation.
        b = json.loads(json.dumps(b)); limit = b['policy']['stages'][stage]
        b['tasks'][task_id] = {'stage': stage, 'tokens': limit['reserve_tokens'], 'status': 'RESERVED'}
        view = state_view(b)
        if view['status'] == 'BUDGET_HOLD':
            raise ValueError('TOKEN_BUDGET_HOLD: save current checkpoint; inspect duplicate calls/log growth/unmetered reservations; do not spawn or weaken review')
        return view, b
    return mutate(job, op)

def ingest(job, stage, task_id, session, start=None, end=None):
    if not enforcement_enabled(): return disabled_view()
    # A partial live snapshot must not release an estimated reservation.
    rows=[json.loads(x) for x in Path(session).read_text('utf-8').splitlines() if x.strip()]
    boundaries=[x.get('payload',{}).get('type') for x in rows if x.get('type')=='event_msg' and x.get('payload',{}).get('type') in {'task_started','task_complete','turn_aborted'}]
    terminal=bool(boundaries and boundaries[-1] in {'task_complete','turn_aborted'})
    if not terminal: raise ValueError('Native task is not terminal; retain reservation and use token_audit for live observations')
    usage = collect(session, start, end)
    if usage['status'] != 'NATIVE_USAGE_AVAILABLE': raise ValueError('Usage UNKNOWN; keep reservation')
    if start or end:
        full=collect(session); turns=set(usage['turns']); chosen={x['response_id'] for x in usage['records']}
        if any(x['turn_id'] in turns and x['response_id'] not in chosen for x in full['records']):
            raise ValueError('Partial native turn cannot release a reservation; keep its full usage or mark stage allocation UNKNOWN')
    def op(b):
        if not b or task_id not in b['tasks'] or b['tasks'][task_id]['stage'] != stage:
            raise ValueError('Usage needs the original stage/task reservation')
        b = json.loads(json.dumps(b))
        thread_ids = usage['agent_threads']
        if len(thread_ids) != 1: raise ValueError('One native task thread required')
        for r in usage['records']:
            key = r['thread_id'] + ':' + r['response_id']
            row = {**r, 'stage': stage, 'task_id': task_id}
            if key in b['records'] and b['records'][key] != row: raise ValueError('Conflicting usage assignment')
            b['records'][key] = row
        b['tasks'][task_id].update(status='METERED', thread_id=thread_ids[0])
        source = {k:usage[k] for k in ('source','source_sha256','window')}
        if source not in b['sources']: b['sources'].append(source)
        return state_view(b), b
    return mutate(job, op)

def status(job):
    if not enforcement_enabled(): return disabled_view()
    m=json.loads((Path(job)/'job_manifest.json').read_text('utf-8-sig')); b=m.get('token_budget')
    return state_view(b) if b else {'status':'UNCONFIGURED','usage':'UNKNOWN'}

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('operation',choices=['configure','reserve','ingest','status'])
    p.add_argument('--job',required=True); p.add_argument('--policy'); p.add_argument('--stage',choices=STAGES)
    p.add_argument('--task-id'); p.add_argument('--session'); p.add_argument('--start'); p.add_argument('--end'); a=p.parse_args()
    if not enforcement_enabled(): result=disabled_view()
    elif a.operation=='configure': result=configure(a.job,json.loads(Path(a.policy).read_text('utf-8-sig')))
    elif a.operation=='reserve': result=reserve(a.job,a.stage,a.task_id)
    elif a.operation=='ingest': result=ingest(a.job,a.stage,a.task_id,a.session,a.start,a.end)
    else: result=status(a.job)
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__': main()
