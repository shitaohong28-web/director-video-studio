"""In-process write authority held only while the coordinator lock is held."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from enum import StrEnum
import json
from pathlib import Path

_active = ContextVar('reviewer_revision_writer', default=None)
_metadata = ContextVar('revision_metadata_authority', default=None)


class Operation(StrEnum):
    REVIEW_DECISION = 'REVIEW_DECISION'
    CREATIVE_ACCEPT = 'CREATIVE_ACCEPT'
    CANDIDATE_APPROVE = 'CANDIDATE_APPROVE'
    CANDIDATE_FREEZE = 'CANDIDATE_FREEZE'
    EXECUTOR_WRITE = 'EXECUTOR_WRITE'
    REPORT_COMMIT = 'REPORT_COMMIT'
    REPORT_SEAL = 'REPORT_SEAL'



def _read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def managed_marker(job):
    path = job / 'revision_task.receipt.json'
    if path.is_file():
        marker = _read(path)
        if marker.get('workflow_kind') == 'REVIEWER_REVISION':
            return marker
    return None


@contextmanager
def coordinator_write_scope(workflow, authority, token):
    scope = _active.set((workflow,authority,token,Operation.EXECUTOR_WRITE))
    try:
        yield
    finally:
        _active.reset(scope)


def has_revision_writer(job):
    scope=_active.get()
    return bool(scope and Path(job).resolve()==Path(scope[1]['target']))


def revision_lineage(job):
    if not has_revision_writer(job):
        return (job,)
    require_write(job)
    workflow,authority,_,_=_active.get()
    state=_read(workflow/'workflow.json')
    return tuple({Path(job),Path(authority['job']),
                  *(Path(row.get('director_job') or state['director_job']) for row in state['rounds'])})


@contextmanager
def metadata_write_scope(job, operation, *, creative_history=None):
    """Call only after the owning coordinator or exact human gate authorizes the operation."""
    job = Path(job).resolve()
    marker = managed_marker(job)
    manifest = _read(job/'job_manifest.json')
    if not marker and not manifest.get('managed_revision_id'):
        yield
        return
    authority = marker.get('authority', {}) if marker else {}
    if (not authority.get('managed_revision_id') or manifest.get('managed_revision_id') != authority['managed_revision_id']
            or manifest['job_id'] != authority.get('target_job_id') or authority.get('target') != str(job)
            or manifest.get('operator_hold', {}).get('active')):
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: managed metadata identity mismatch')
    allowed = {'job_manifest.json'}
    if operation == Operation.CREATIVE_ACCEPT and creative_history:
        if creative_history.parent != job/'history' or not creative_history.name.startswith('creative-decision-'):
            raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: invalid creative decision artifact')
        allowed.update({'DIRECTOR_DECISION.json', creative_history.relative_to(job).as_posix()})
    elif operation == Operation.CANDIDATE_FREEZE:
        allowed.update({'STATE.json','QA.json','cache/chunks/manifest.json','qa/final_freeze.json',
                        'qa/final_freeze_intent.json','FINAL_MASTER.mp4','delivery_report.md',
                        'delivery_manifest.json'})
    elif operation not in {Operation.REVIEW_DECISION,Operation.CANDIDATE_APPROVE}:
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: invalid metadata operation')
    scope = _metadata.set((job,operation,authority,allowed))
    try:
        yield
    finally:
        _metadata.reset(scope)


def metadata_permits(job, outputs, marker, manifest):
    scoped = _metadata.get()
    if scoped is None or not outputs or scoped[0] != job or marker is None:
        return False
    _,operation,authority,allowed = scoped
    if (marker.get('authority') != authority or manifest.get('job_id') != authority['target_job_id']
            or manifest.get('managed_revision_id') != authority['managed_revision_id']
            or manifest.get('operator_hold',{}).get('active')):
        return False
    return all(Path(p).resolve().is_relative_to(job) and Path(p).resolve().relative_to(job).as_posix() in allowed
               for p in outputs)


def require_path_write(output):
    output=Path(output)
    scope=_active.get()
    if scope is not None:
        require_write(Path(scope[1]['target']),output)
        return
    for owner in output.resolve().parents:
        marker = managed_marker(owner)
        manifest = owner/'job_manifest.json'
        if marker or manifest.is_file() and _read(manifest).get('managed_revision_id'):
            require_write(owner,output,finalization=True)
            return


def require_write(job, *outputs, managed=False, finalization=False):
    job = Path(job).resolve()
    marker = managed_marker(job)
    scope = _active.get()
    manifest_path = job / 'job_manifest.json'
    manifest = _read(manifest_path) if manifest_path.is_file() else {}
    if scope is None:
        if not managed and marker is None and not manifest.get('managed_revision_id'):
            for output in outputs:
                require_path_write(output)
            return
        if finalization and metadata_permits(job,outputs,marker,manifest):
            return
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: active Coordinator token required')
    workflow, authority, token, operation = scope
    if operation != Operation.EXECUTOR_WRITE:
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: executor permission required')
    authorization={key:value for key,value in authority.items() if key!='authorization_id'}
    authorization_hash=sha256(json.dumps(authorization,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    if authority.get('authorization_id')!=authorization_hash or authority['workflow']!=str(workflow):
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: authorization identity mismatch')
    if job != Path(authority['target']):
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: output belongs to a different Job')
    state = _read(workflow / 'workflow.json')
    coordination = state['coordination']
    dispatch = coordination['dispatches'].get(coordination['pending'], {})
    task = dispatch.get('task', {})
    original=Path(authority['job'])
    source=_read(original/'job_manifest.json')
    auth=source.get('creative_decision',{})
    decision=Path(auth.get('path',''))
    task_inputs=task.get('inputs') or [{}]
    task_path=Path(task_inputs[0].get('path',''))
    if not task_path.is_file() or sha256(task_path.read_bytes()).hexdigest()!=authority['task_sha256']:
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: current revision task changed')
    contract=_read(task_path)
    report_path=Path(contract['report']['path'])
    report_bytes=report_path.read_bytes()
    if (sha256(report_bytes).hexdigest()!=contract['report']['sha256']
            or contract['job_id']!=authority['source_job_id']
            or Path(contract['target_job']).resolve()!=job
            or contract['round']!=authority['revision']):
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: current revision contract changed')
    report=json.loads(report_bytes.decode('utf-8-sig'))
    action=next((item for item in report.get('validated_evidence_actions',[])
                 if item['id']==authority['action_id']),None)
    if action is None or sha256(json.dumps(action,sort_keys=True,ensure_ascii=False).encode()).hexdigest()!=authority['action_sha256']:
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: current action changed')
    if authority.get('creative_contract_sha256'):
        contract_path=original/'CREATIVE_CONTRACT.json'
        if (not contract_path.is_file() or sha256(contract_path.read_bytes()).hexdigest()!=authority['creative_contract_sha256']
                or source.get('cinematic_intelligence',{}).get('contract_sha256')!=authority['creative_contract_sha256']):
            raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: source creative contract changed')
    if source.get('creative_contract_version')==3:
        if not decision.is_file():
            raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: creative authorization missing')
        evidence=decision.read_bytes()
        record=json.loads(evidence.decode('utf-8-sig'))
        if (sha256(evidence).hexdigest()!=authority['creative_decision_sha256']
                or auth.get('sha256')!=authority['creative_decision_sha256']
                or record.get('task_sha256')!=authority['task_sha256']
                or record.get('decision_binding',{}).get('decision_id')!=authority.get('decision_id')
                or record.get('decision_binding',{}).get('authorizations',{}).get(authority['action_id'])
                   !=authority.get('decision_authorization_id')
                or not any(row['finding_id']==authority['action_id'] and row['decision']=='ACCEPT'
                           for row in record['decisions'])):
            raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: creative authorization changed')
    if (state['status'] != 'DIRECTOR_REVISION_READY' or dispatch.get('status') != 'RUNNING'
            or dispatch.get('execution_fence_sha256') != sha256(token.encode()).hexdigest()
            or authority['dispatch_id'] != coordination['pending']
            or task_inputs[0].get('sha256') != authority['task_sha256']
            or len(state['rounds']) != authority['revision']
            or any(_read(Path(owner) / 'job_manifest.json').get('operator_hold', {}).get('active')
                   for owner in {state['director_job'], authority['job']})
            or manifest.get('operator_hold', {}).get('active')
            or marker is not None and marker.get('authority') != authority
            or manifest.get('managed_revision_id') and manifest.get('job_id') != authority['target_job_id']):
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: stale, paused or mismatched authority')
    if any(not Path(output).resolve().is_relative_to(job) for output in outputs):
        raise ValueError('SCOPED_REVISION_WRITE_BLOCKED: output belongs to a different Job')
