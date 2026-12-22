"""Recoverable publication of scoped review reports under the workflow lock."""

import hashlib
import json
import os
import tempfile
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
import time
from pathlib import Path

from media import digest, lock, lock_held, read, sha
from revision_write_fence import Operation

REPORTS = ('REVIEW_FINDINGS.json', 'REVIEW_REPORT.md', 'DIRECTOR_REVISIONS.md')


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def flush_bytes(path, payload):
    with path.open('xb') as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def seal(path, payload):
    """Publish one complete file without replacing an existing directory entry."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.review-write-', delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.link(temporary, path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def require_exact(path, expected_sha256):
    if path.is_symlink() or not path.is_file() or sha(path) != expected_sha256:
        raise ValueError('review report bytes conflict: ' + str(path))


def round_name(folder):
    name=folder.name.casefold()
    return name.startswith('round-') and name[6:].isdigit()


def managed_round(folder):
    return round_name(folder) and any((folder.parent/name).is_file() for name in ('workflow.json','workflow-ownership.json'))


def draft_destination(folder):
    folder=Path(os.path.abspath(folder))
    if folder.resolve()!=folder:
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: linked publication path')
    if folder.name.casefold()=='draft' and round_name(folder.parent):
        return folder,True
    if not managed_round(folder):
        return folder,False
    draft=folder/'draft'
    if draft.resolve()!=draft:
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: linked draft path')
    return draft,True


@contextmanager
def namespace_lock(root):
    # Classification is short and serialized. A different standalone round
    # may reserve its own directory as soon as the parent lock is released.
    deadline=time.monotonic()+5.0
    with ExitStack() as held:
        while True:
            try:
                held.enter_context(lock(root))
                break
            except OSError:
                if time.monotonic()>=deadline:
                    raise
                time.sleep(0.025)
        yield


@contextmanager
def public_destination(folder):
    folder=Path(os.path.abspath(folder))
    if folder.resolve()!=folder:
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: linked publication path')
    root=folder.parent if round_name(folder) else (
        folder.parent.parent if folder.name.casefold()=='draft' and round_name(folder.parent) else None)
    with ExitStack() as held:
        with namespace_lock(root) if root is not None else nullcontext():
            target,draft=draft_destination(folder)
            held.enter_context(lock(target))
            if root is not None and round_name(target) and not draft:
                reserve_file(target/'publication-namespace.json',{'kind':'STANDALONE','path':str(target)})
        yield target,draft


def reserve_file(path,record):
    payload=json_bytes(record)
    if not os.path.lexists(path):
        seal(path,payload)
    require_exact(path,hashlib.sha256(payload).hexdigest())


def workflow_owner(folder,job,media_sha256,review_type):
    identity={'kind':'COORDINATOR','workflow':str(folder),'job':str(Path(job).resolve()) if job else None,
              'initial_media_sha256':media_sha256,'review_type':review_type}
    return {**identity,'owner_id':digest(identity)}


def reserve_workflow(folder,job,media_sha256,review_type):
    if not lock_held(folder):
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: Workflow lock required')
    owner=workflow_owner(folder,job,media_sha256,review_type)
    reserve_file(folder/'workflow-ownership.json',owner)
    return owner


def verify_workflow_owner(folder,state):
    identity=workflow_owner(folder,state.get('director_job'),state['rounds'][0]['media_sha256'],
                            state.get('review_type','DOCUMENTARY_REVIEW'))
    ownership=folder/'workflow-ownership.json'
    if os.path.lexists(ownership):
        require_exact(ownership,hashlib.sha256(json_bytes(identity)).hexdigest())
    return identity


def require_owner(folder,owner):
    if not managed_round(folder) or not lock_held(folder.parent):
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: Coordinator ownership lock required')
    state=read(folder.parent/'workflow.json')
    workflow_identity=verify_workflow_owner(folder.parent,state)
    row=next((r for r in state['rounds'] if r['round']==owner.get('round')),None)
    if row is None or folder.name.casefold()!=f"round-{row['round']:02}":
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: round ownership conflict')
    from reviewer import report_owner
    if owner!=report_owner(folder.parent,row,state):
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: owner identity conflict')
    return workflow_identity,row


def publish_reports(folder, report, markdown, key, package_sha256, *, runtime='native'):
    with public_destination(folder) as (target,draft):
        return _publish_reports_locked(target,report,markdown,key,package_sha256,runtime=runtime,draft=draft)


def _publish_reports_locked(folder, report, markdown, key, package_sha256, *, runtime='native', owner=None, draft=False):
    """Prepare exact bytes, commit the set and seal only a Coordinator-owned round."""
    folder=Path(folder).resolve()
    if managed_round(folder)!=(owner is not None):
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: managed publication requires Coordinator authority')
    workflow_identity=None
    if owner is not None:
        workflow_identity,_=require_owner(folder,owner)
        state=read(folder.parent/'workflow.json')
        if owner['round']!=state['rounds'][-1]['round']:
            raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: only the current round can publish')
    if (not isinstance(report,dict) or not isinstance(report.get('verdict'),str)
            or not isinstance(report.get('published_at'),str)
            or len(markdown)!=len(REPORTS)-1 or any(not isinstance(x,str) for x in markdown)):
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: incomplete report materials')
    intent_path = folder / 'review-publish-intent.json'
    commit_path = folder / 'review_state.json'
    seal_path = folder / 'review-seal.json'
    outputs = [folder / name for name in REPORTS]
    markdown_bytes = [text.encode('utf-8') for text in markdown]
    stable_report = {k: v for k, v in report.items() if k != 'published_at'}
    inputs = {'package_sha256': package_sha256, 'key': key, 'report': stable_report,
              'markdown_sha256': [hashlib.sha256(data).hexdigest() for data in markdown_bytes]}
    if runtime != 'native':
        inputs['runtime'] = runtime
    if draft:
        inputs['draft']=True
    inputs['owner']=owner
    identity = digest(inputs)
    try:
        if os.path.lexists(intent_path):
            if intent_path.is_symlink(): raise ValueError('unexpected publish intent link')
            intent = read(intent_path)
            if (intent['version'] != 2 or intent['phase'] != 'PREPARED' or intent['input_sha256'] != identity
                    or intent.get('owner')!=owner or intent.get('package_sha256')!=package_sha256 or intent.get('key')!=key
                    or intent.get('visibility','COMMIT')!=('DRAFT' if draft else 'COMMIT')):
                raise ValueError('review publication input changed')
            report['published_at'] = intent['published_at']
            stage_name = intent['stage']
            if Path(stage_name).name != stage_name or not stage_name.startswith('.review-stage-'):
                raise ValueError('invalid review stage directory')
            stage = folder / stage_name
            if stage.resolve() != stage.absolute():
                raise ValueError('unexpected review stage link')
        else:
            if any(os.path.lexists(path) for path in (*outputs, commit_path, seal_path)):
                raise ValueError('existing report has no matching publication intent')
            stage=folder/('.review-stage-'+uuid.uuid4().hex)
            stage.mkdir()
            intent = {'version':2,'phase':'PREPARED','stage':stage.name,'input_sha256':identity,
                      'published_at':report['published_at'],'owner':owner,
                      'package_sha256':package_sha256,'key':key,'visibility':'DRAFT' if draft else 'COMMIT',
                      'permission':str(Operation.REPORT_COMMIT) if owner is not None else None,
                      'transaction_id':identity,
                      'workflow_owner_id':workflow_identity['owner_id'] if workflow_identity else None}
        if ('workflow_owner_id' in intent and
                intent['workflow_owner_id']!=(workflow_identity['owner_id'] if workflow_identity else None)):
            raise ValueError('review transaction owner changed')
        payloads = dict(zip(REPORTS, [json_bytes(report), *markdown_bytes]))
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()}
        if 'files' not in intent:
            if os.path.lexists(intent_path): raise ValueError('incomplete review publication intent')
            intent['files'] = hashes
            for name, data in payloads.items():
                flush_bytes(stage / name, data)
            for name, value in hashes.items():
                require_exact(stage / name, value)
            seal(intent_path, json_bytes(intent))
        if intent['files'] != hashes:
            raise ValueError('staged report identity changed')
        for name, value in hashes.items():
            require_exact(stage / name, value)
            destination = folder / name
            if os.path.lexists(destination):
                require_exact(destination, value)
        commit = {'key':key,'status':'DONE','phase':'DRAFT' if draft else 'COMMITTED','verdict':report['verdict'],'runtime':runtime,
                  'report_hashes': {str(folder / name): value for name, value in hashes.items()},
                  'publish_intent_sha256': sha(intent_path)}
        if 'transaction_id' in intent:
            commit['transaction_id']=intent['transaction_id']
        marker = json_bytes(commit)
        if os.path.lexists(commit_path):
            require_exact(commit_path, hashlib.sha256(marker).hexdigest())
        else:
            for name,data in payloads.items():
                destination=folder/name
                if not os.path.lexists(destination):
                    seal(destination,data)
                require_exact(destination,hashes[name])
            seal(commit_path,marker)
        verify_intent(folder,commit)
        if owner is not None:
            require_owner(folder,owner)
            seal_marker={'phase':'SEALED','owner':owner,'commit_sha256':sha(commit_path)}
            if intent.get('permission')==Operation.REPORT_COMMIT:
                seal_marker['permission']=str(Operation.REPORT_SEAL)
            if 'transaction_id' in intent:
                seal_marker['transaction_id']=intent['transaction_id']
            seal_bytes=json_bytes(seal_marker)
            if not os.path.lexists(seal_path):
                seal(seal_path,seal_bytes)
            require_exact(seal_path,hashlib.sha256(seal_bytes).hexdigest())
        return report
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: ' + str(exc)) from exc

def verify_intent(folder, commit, *, verified_report=False):
    folder=Path(folder).resolve()
    intent_path=folder/'review-publish-intent.json'
    intent=json.loads(exact_bytes(intent_path,commit['publish_intent_sha256']))
    if (('transaction_id' in intent or 'transaction_id' in commit) and
            not (intent.get('transaction_id') and intent['transaction_id']==commit.get('transaction_id')
                 and intent['transaction_id']==intent['input_sha256'])):
        raise ValueError('review transaction identity mismatch')
    if ((intent['version'],intent['phase']) not in {(1,'STAGED'),(2,'PREPARED')}
            or commit.get('status')!='DONE'
            or intent['version']==2 and (commit.get('phase')!=('DRAFT' if intent.get('visibility')=='DRAFT' else 'COMMITTED')
                                        or intent['key']!=commit['key'])
            or set(intent['files'])!=set(REPORTS)
            or commit['report_hashes']!={str(folder/name):value for name,value in intent['files'].items()}):
        raise ValueError('review commit does not bind all staged reports')
    stage=folder/intent['stage']
    if stage.parent!=folder or stage.resolve()!=stage or not stage.name.startswith('.review-stage-'):
        raise ValueError('review stage identity conflict')
    published={}
    for name,value in intent['files'].items():
        require_exact(stage/name,value)
        published[name]=exact_bytes(folder/name,value)
    result=json.loads(published['REVIEW_FINDINGS.json'])
    if intent['version']==2:
        report=dict(result)
        if report.pop('published_at')!=intent['published_at']:
            raise ValueError('review publication timestamp mismatch')
        identity={'package_sha256':intent['package_sha256'],'key':intent['key'],'report':report,
                  'markdown_sha256':[intent['files'][name] for name in REPORTS[1:]],'owner':intent['owner']}
        if commit['runtime']!='native':
            identity['runtime']=commit['runtime']
        if intent.get('visibility')=='DRAFT':
            identity['draft']=True
        if digest(identity)!=intent['input_sha256']:
            raise ValueError('review prepared input identity mismatch')
    return (intent,result) if verified_report else intent


def exact_bytes(path, expected):
    if path.is_symlink():
        raise ValueError('linked review artifact')
    data=path.read_bytes()
    if hashlib.sha256(data).hexdigest()!=expected:
        raise ValueError('review report bytes conflict: '+str(path))
    return data


def read_committed(folder, *, media_sha256=None, report_path=None, package=None, owner=None, with_identity=False):
    folder=Path(os.path.abspath(folder))
    try:
        if folder.resolve()!=folder:
            raise ValueError('linked review path')
        parent_lock=round_name(folder) and (
            owner is not None or (folder.parent/'.reviewer.lock').is_file() or managed_round(folder))
        with lock(folder.parent if parent_lock else folder,create=False):
            return _read_committed(folder,media_sha256,report_path,package,owner,with_identity)
    except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: '+str(exc)) from exc


def _read_committed(folder,media_sha256,report_path,package,owner,with_identity):
    path=folder/'REVIEW_FINDINGS.json'
    try:
        commit_path=folder/'review_state.json'
        if commit_path.is_symlink():
            raise ValueError('linked review commit')
        commit_bytes=commit_path.read_bytes()
        commit=json.loads(commit_bytes)
        intent,report=verify_intent(folder,commit,verified_report=True)
        if commit.get('phase')=='DRAFT':
            raise ValueError('draft report has no committed review authority')
        if report_path is not None and Path(report_path).resolve()!=path:
            raise ValueError('review findings path mismatch')
        if report.get('verdict')!=commit['verdict'] or (media_sha256 is not None and report['media_sha256']!=media_sha256):
            raise ValueError('report identity or verdict mismatch')
        if owner is not None or managed_round(folder) or intent.get('owner') is not None or os.path.lexists(folder/'review-seal.json'):
            if owner is None:
                raise ValueError('managed review requires a Coordinator owner')
            workflow_identity,row=require_owner(folder,owner)
            if (Path(row['report']).resolve()!=path or report['media_sha256']!=row['media_sha256']
                    or package is not None and Path(package).resolve()!=Path(row['package']).resolve()):
                raise ValueError('managed review does not match the committed round')
            package=row['package']
            if 'workflow_owner_id' in intent and intent['workflow_owner_id']!=workflow_identity['owner_id']:
                raise ValueError('managed review workflow owner changed')
            old_keys={'workflow','round','media_sha256','review_dependencies_sha256','candidate_id'}
            recorded=intent.get('owner')
            if recorded!=owner and recorded!={key:owner[key] for key in old_keys}:
                raise ValueError('managed review has no matching Coordinator owner')
            seal_path=folder/'review-seal.json'
            expected={'phase':'SEALED','owner':recorded,'commit_sha256':hashlib.sha256(commit_bytes).hexdigest()}
            if intent.get('permission')==Operation.REPORT_COMMIT:
                expected['permission']=str(Operation.REPORT_SEAL)
            if 'transaction_id' in intent:
                expected['transaction_id']=intent['transaction_id']
            seal_hash=hashlib.sha256(json_bytes(expected)).hexdigest()
            if row.get('publication_seal_sha256',seal_hash)!=seal_hash:
                raise ValueError('Coordinator seal identity changed')
            require_exact(seal_path,seal_hash)
        if package is not None:
            package=Path(package).resolve()
            package_bytes=package.read_bytes()
            if (Path(report['package']).resolve()!=package or digest(json.loads(package_bytes)['identity'])!=commit['key']
                    or intent['version']==2 and hashlib.sha256(package_bytes).hexdigest()!=intent['package_sha256']):
                raise ValueError('report package identity mismatch')
        if with_identity:
            return report, {'path':str(path),'sha256':commit['report_hashes'][str(path)],'version':''}
        return report
    except (OSError,ValueError,KeyError,TypeError) as exc:
        raise ValueError('SCOPED_REPORT_PUBLICATION_BLOCKED: '+str(exc)) from exc
