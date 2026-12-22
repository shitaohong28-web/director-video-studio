"""Durable checkpoints for an authorized, existing scoped Director revision."""
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from revision_write_fence import managed_marker, require_write

NAME = 'REVISION_TRANSACTION.json'
MEDIA = 'REVIEW_MASTER.mp4'
STAGED = 'work/REVIEW_NORMALIZED.mp4'
PLAN = 'MASTER_EDIT_PLAN.json'
P0 = 'qa/p0-candidate-certification.json'
QA = ('qa/automated.json', 'qa_report.md')
RESULT = ('REVISION_DIFF.json', 'REVISION_EXECUTION.json')


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def canonical(value):
    return digest_bytes(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode())


def require_local(job, name):
    path = job / name
    if not path.resolve().is_relative_to(job) or path.resolve() != path:
        raise ValueError('REVISION_TRANSACTION_BLOCKED: unexpected artifact path ' + name)
    return path


def file_hash(job, name):
    path = require_local(job, name)
    return sha(path) if path.is_file() else None


def atomic_text(job, name, payload):
    path = require_local(job, name)
    require_write(job, path)
    prior = file_hash(job, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.revision-txn-', delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(payload.encode('utf-8'))
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            for delay in (.01, .02, .04, .08, None):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError as exc:
                    if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                        raise
                    time.sleep(delay)
                    # A retry is valid only while we still own the same transaction.
                    require_write(job, path)
                    if file_hash(job, name) != prior or sha(tmp) != digest_bytes(payload.encode("utf-8")):
                        raise ValueError("REVISION_TRANSACTION_BLOCKED: changed during replace retry") from exc
        finally:
            handle.close()
            tmp.unlink(missing_ok=True)


def save(job, journal):
    atomic_text(job, NAME, json_text(journal))


def load(job, task_sha256=None):
    job = Path(job).resolve()
    path = require_local(job, NAME)
    if not path.exists():
        return None
    journal = json.loads(path.read_text(encoding='utf-8'))
    marker = managed_marker(job)
    authority = marker.get('authority') if marker else None
    header = journal['inputs']
    if (not authority or marker.get('status') != 'READY'
            or header['authority'] != authority or authority.get('target') != str(job)
            or header['task_sha256'] != authority.get('task_sha256')
            or task_sha256 is not None and task_sha256 != header['task_sha256']
            or journal['transaction_id'] != canonical(header)):
        raise ValueError('REVISION_TRANSACTION_BLOCKED: revision identity conflict')
    phase = journal['phase']
    if phase not in {'PREPARED','WRITTEN','COMMITTED','SEALED'}:
        raise ValueError('REVISION_TRANSACTION_BLOCKED: unknown transaction phase')
    candidate = journal.get('candidate')
    if candidate is None:
        if (journal['phase'] != 'PREPARED' or journal.keys() & {'qa','result'}
                or file_hash(job,MEDIA) != header['previous_media_sha256']):
            raise ValueError('REVISION_TRANSACTION_BLOCKED: missing candidate checkpoint')
        return journal
    if (candidate['id'] != canonical([journal['transaction_id'], 'CANDIDATE'])
            or candidate['previous_sha256'] != header['previous_media_sha256']
            or file_hash(job, PLAN) != candidate['plan_file_sha256']
            or canonical(json.loads((job/PLAN).read_text(encoding='utf-8-sig'))) != header['plan_sha256']):
        raise ValueError('REVISION_TRANSACTION_BLOCKED: candidate Plan conflict')
    media = file_hash(job, MEDIA)
    if media != candidate['sha256']:
        if (journal['phase'] != 'PREPARED' or media != candidate['previous_sha256']
                or file_hash(job, STAGED) != candidate['sha256']):
            raise ValueError('REVISION_TRANSACTION_BLOCKED: candidate bytes conflict')
    for phase, names in [('qa', QA), ('result', RESULT)]:
        if phase not in journal:
            continue
        record = journal[phase]
        required_deps={MEDIA,PLAN,P0,*QA} if phase=='result' else {MEDIA,PLAN,P0}
        if (record['id'] != canonical([journal['transaction_id'], phase]) or set(record['files']) != set(names)
                or record['phase'] not in {'PREPARED','COMMITTED'}
                or not required_deps.issubset(record['dependencies'])):
            raise ValueError('REVISION_TRANSACTION_BLOCKED: checkpoint identity conflict')
        for name, item in record['files'].items():
            expected = digest_bytes(item['text'].encode('utf-8'))
            actual = file_hash(job, name)
            if expected != item['sha256'] or actual not in {None, expected}:
                raise ValueError('REVISION_TRANSACTION_BLOCKED: output bytes conflict ' + name)
            if record['phase'] == 'COMMITTED' and actual != expected:
                raise ValueError('REVISION_TRANSACTION_BLOCKED: committed output missing ' + name)
        for name, expected in record['dependencies'].items():
            if file_hash(job, name) != expected:
                raise ValueError('REVISION_TRANSACTION_BLOCKED: dependency changed ' + name)
    if journal.get('result') and journal.get('qa',{}).get('phase')!='COMMITTED':
        raise ValueError('REVISION_TRANSACTION_BLOCKED: result requires committed QA')
    if journal['phase'] == 'SEALED' and journal.get('result', {}).get('phase') != 'COMMITTED':
        raise ValueError('REVISION_TRANSACTION_BLOCKED: seal without committed result')
    return journal


def prepare(job, task_sha256, authority, plan_sha256):
    job = Path(job).resolve()
    previous = load(job, task_sha256)
    baseline = previous['inputs']['previous_media_sha256'] if previous else file_hash(job,MEDIA)
    inputs = {'task_sha256':task_sha256,'authority':authority,'plan_sha256':plan_sha256,'previous_media_sha256':baseline}
    if previous is not None:
        if previous['inputs'] != inputs:
            raise ValueError('REVISION_TRANSACTION_BLOCKED: prepared inputs changed')
        return previous
    journal = {'transaction_id':canonical(inputs),'inputs':inputs,'phase':'PREPARED'}
    save(job,journal)
    return journal


def install_candidate(job):
    """Install only the hash-bound muxed candidate. A retry adopts matching bytes."""
    job = Path(job).resolve()
    journal = load(job)
    if journal is None:
        raise ValueError('REVISION_TRANSACTION_BLOCKED: no prepared revision')
    target, staged = require_local(job,MEDIA), require_local(job,STAGED)
    require_write(job, target, staged)
    candidate = journal.get('candidate')
    if candidate is None:
        new_hash = file_hash(job, STAGED)
        if new_hash is None or canonical(json.loads((job/PLAN).read_text(encoding='utf-8-sig'))) != journal['inputs']['plan_sha256']:
            raise ValueError('REVISION_TRANSACTION_BLOCKED: candidate has no matching staged bytes or Plan')
        candidate = {'id':canonical([journal['transaction_id'],'CANDIDATE']),
                     'sha256':new_hash, 'previous_sha256':file_hash(job,MEDIA),
                     'plan_file_sha256':file_hash(job,PLAN)}
        journal['candidate'] = candidate
        save(job,journal)
    if file_hash(job,MEDIA) != candidate['sha256']:
        os.replace(staged,target)
    if file_hash(job,MEDIA) != candidate['sha256']:
        raise ValueError('REVISION_TRANSACTION_BLOCKED: candidate did not commit exact bytes')
    if journal['phase'] == 'PREPARED':
        journal['phase'] = 'WRITTEN'
        save(job,journal)
    return target


def publish(job, stage, payloads=None, dependencies=()):
    """Prepare all bytes first, then reconcile only missing output files."""
    job = Path(job).resolve()
    journal = load(job)
    if not journal or not journal.get('candidate') or journal['phase'] == 'PREPARED':
        raise ValueError('REVISION_TRANSACTION_BLOCKED: candidate has not been installed')
    names = {'qa':QA, 'result':RESULT}[stage]
    record = journal.get(stage)
    if record is None:
        if payloads is None:
            return None
        if set(payloads) != set(names):
            raise ValueError('REVISION_TRANSACTION_BLOCKED: incomplete stage outputs')
        rows = {name:{'text':text,'sha256':digest_bytes(text.encode('utf-8'))} for name,text in payloads.items()}
        for name,item in rows.items():
            if file_hash(job,name) not in {None,item['sha256']}:
                raise ValueError('REVISION_TRANSACTION_BLOCKED: unknown stage output ' + name)
        deps = {name:file_hash(job,name) for name in dependencies}
        if any(not value for value in deps.values()):
            raise ValueError('REVISION_TRANSACTION_BLOCKED: stage dependency missing')
        record = {'id':canonical([journal['transaction_id'],stage]), 'phase':'PREPARED','files':rows,'dependencies':deps}
        journal[stage] = record
        save(job,journal)
    elif payloads is not None and {n:i['text'] for n,i in record['files'].items()} != payloads:
        raise ValueError('REVISION_TRANSACTION_BLOCKED: stage bytes changed')
    for name in names:
        if file_hash(job,name) is None:
            atomic_text(job,name,record['files'][name]['text'])
        if file_hash(job,name) != record['files'][name]['sha256']:
            raise ValueError('REVISION_TRANSACTION_BLOCKED: installed stage output changed ' + name)
    if record['phase'] != 'COMMITTED':
        if stage == 'result':
            _verify_result(job, prepared=True)
        record['phase'] = 'COMMITTED'
        journal['phase'] = 'COMMITTED'
        save(job,journal)
    return record


def require_complete(job, task_sha256, qa, *, sealed, result_prepared=False):
    journal = load(job, task_sha256)
    phases = {'SEALED'} if sealed else {'COMMITTED','SEALED'}
    expected_result = 'PREPARED' if result_prepared else 'COMMITTED'
    if (not journal or journal['phase'] not in phases
            or journal.get('qa', {}).get('phase') != 'COMMITTED'
            or journal.get('result', {}).get('phase') != expected_result):
        raise ValueError('REVISION_TRANSACTION_BLOCKED: required QA and result seal missing')
    job = Path(job).resolve()
    frames = qa.get('frames')
    if not isinstance(frames,list) or not frames:
        raise ValueError('REVISION_TRANSACTION_BLOCKED: QA frame evidence missing')
    dependencies = journal['qa']['dependencies']
    for frame in frames:
        path = Path(frame['path'])
        if not path.is_relative_to(job/'qa/frames') or path.suffix.lower() != '.png':
            raise ValueError('REVISION_TRANSACTION_BLOCKED: QA frame outside the candidate')
        name = path.relative_to(job).as_posix()
        if not dependencies.get(name) or file_hash(job,name) != dependencies[name]:
            raise ValueError('REVISION_TRANSACTION_BLOCKED: unbound QA frame ' + name)
    return journal


def _verify_result(job, *, prepared=False):
    receipt = json.loads(require_local(job,RESULT[1]).read_text(encoding='utf-8-sig'))
    task = Path(receipt['task']['path'])
    from workflow_orchestrator import _verify_revision_qa
    _verify_revision_qa(job,task,job/RESULT[0],require_sealed=False,result_prepared=prepared)


def seal(job):
    job = Path(job).resolve()
    _verify_result(job)
    journal = load(job)
    if journal['phase'] != 'SEALED':
        journal['phase'] = 'SEALED'
        save(job,journal)
