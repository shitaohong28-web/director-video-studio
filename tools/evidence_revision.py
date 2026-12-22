"""Bounded typed-caption adapter over the existing Director, P0 and QA APIs."""
from pathlib import Path
import copy
import revision_transaction as tx


def revision_plan(original, action_or_actions, dest):
    plan = copy.deepcopy(original)
    actions = list(action_or_actions) if isinstance(action_or_actions, (list, tuple)) else [action_or_actions]
    if not actions:
        raise ValueError('SCOPED_REVISION_EMPTY_ACTIONS')
    touched: set[str] = set()
    for action in actions:
        entity_id = action.get('entity_id')
        if not entity_id or entity_id in touched:
            raise ValueError('SCOPED_REVISION_DUPLICATE_OR_MISSING_ENTITY')
        entity = next((e for e in plan['entities'] if e['id'] == entity_id), None)
        if entity is None or entity != action['before_entity']:
            raise ValueError('SCOPED_REVISION_PLAN_ENTITY_CHANGED')
        if action['kind'] == 'caption_text':
            entity['text'] = action['expected_text']
        elif action['kind'] == 'caption_time':
            entity.update(start=action['expected_start'], end=action['expected_end'])
        else:
            raise ValueError('Unsupported action')
        touched.add(entity_id)
    from director import read, filehash
    if read(dest / 'job_manifest.json').get('studio_task'):
        from studio_assets import rebind_revision_audio
        mapping = read(dest / 'source_manifest.json')
        source = Path(mapping['media_path'])
        if not source.resolve().is_relative_to(dest) or filehash(source) != original['source_hash']:
            raise ValueError('SCOPED_REVISION_REBOUND_SOURCE_MISMATCH')
        plan.update(source=str(source), source_hash=original['source_hash'])
        plan.setdefault('provenance', {})['mapping'] = str(dest / 'source_manifest.json')
        rebind_revision_audio(plan, dest, mapping)
    return plan


def execute(job,task,finding_ids=(),*,execution_fence=None):
    from media_policy import require_isolated
    guard=require_isolated()
    import director as vd
    import studio_assets as sa
    import workflow_orchestrator as flow
    old=Path(job).resolve();task=Path(task).resolve();t=vd.read(task);report=vd.read(t['report']['path'])
    if not report.get('evidence_review'):raise ValueError('Explicit evidence scope required')
    names=['job_manifest.json',vd.p0.PLAN_NAME,'source_manifest.json','REVIEW_MASTER.mp4','subtitles/semantic-pairs.json']
    original={str(old/n):vd.filehash(old/n) for n in names if (old/n).is_file()}
    report_hash=vd.filehash(t['report']['path'])
    materialized=flow.consume_revision(old,task,True,finding_ids=finding_ids,execution_fence=execution_fence)
    if 'completed_execution' in materialized:
        return materialized['completed_execution']

    def write_revision(dest,actions,authority):
        with vd.lock(dest):
            d=vd.Director(dest)
            intent_path=dest/'REVISION_PLAN_INTENT.json'
            if d.m.get('studio_task') and not intent_path.exists():
                sa.prepare_assets(d)
            original_plan=vd.read(old/vd.p0.PLAN_NAME)
            if d.m.get('studio_task'):
                sa.bind_revision_speech(old,dest,original_plan)
            plan=revision_plan(original_plan,actions,dest)
            intent={'task_sha256':flow.sha(task),'authority':authority,'plan_sha256':flow.digest(plan)}
            current=vd.read(dest/vd.p0.PLAN_NAME)
            if intent_path.exists():
                if vd.read(intent_path)!=intent or current not in (original_plan,plan):
                    raise ValueError('SCOPED_REVISION_PLAN_INTENT_MISMATCH')
            else:
                if current!=original_plan:
                    raise ValueError('SCOPED_REVISION_UNOWNED_PLAN_CHANGE')
                vd.write(intent_path,intent)
            journal=tx.prepare(dest,flow.sha(task),authority,tx.canonical(plan))
            if journal.get('result'):
                tx.publish(dest,'result')
                path=dest/'REVISION_DIFF.json'
                tx.seal(dest)
                flow.require_revision_qa(dest,task,path)
                return vd.read(dest/'REVISION_EXECUTION.json')
            if d.m.get('creative_contract_version')==3 and not d.m.get('studio_task'):
                from cinematic import rebind_revision
                rebind_revision(d,old,original_plan,plan,actions[0],authority)
            if current!=plan:
                authored=dest/'work/revision-plan.json'
                vd.write(authored,plan)
                d.import_plan(authored)
            else:
                d.record_plan(plan)
            if journal.get('candidate'):
                if not journal.get('qa'):
                    d.render()
                d.qa()
            else:
                d.resume()
                d.qa()
            d.delivery()
            certification=vd.chunks.require_project_certification(dest,candidate=dest/'REVIEW_MASTER.mp4')
            qa=vd.read(dest/'qa/automated.json')
            if qa.get('automated_pass') is not True or qa.get('scope')!='complete_candidate':raise ValueError('Complete candidate QA required')
        diff={'schema_version':1,'before_media_sha256':original[str(old/'REVIEW_MASTER.mp4')],'after_media_sha256':vd.filehash(dest/'REVIEW_MASTER.mp4'),
              'before_plan_sha256':original[str(old/vd.p0.PLAN_NAME)],'after_plan_sha256':vd.filehash(dest/vd.p0.PLAN_NAME),
              'changes':[{'id':a['id'],'before_range':a['before_range'],'after_range':a['after_range'],'operation':a['operation'],
                          'description':'Apply hash-bound authored caption specification','authenticity':'Only the declared field; preserve source/audio and human approval'} for a in actions]}
        path=dest/'REVISION_DIFF.json'
        flow.validate_diff(diff,old,dest,report)
        if not all(vd.filehash(Path(k))==v for k,v in original.items()) or vd.filehash(t['report']['path'])!=report_hash:raise ValueError('Original version/report changed')
        receipt={'status':'READY_FOR_INDEPENDENT_REREVIEW','job':str(dest),'diff':{'path':str(path),'version':'','sha256':tx.digest_bytes(tx.json_text(diff).encode('utf-8'))},'actions':actions,'authority':authority,'p0':certification,
                 'qa':flow.artifact(dest/'qa/automated.json'),'task':flow.artifact(task),'report_sha256':report_hash,
                 'original_identities':original,'originals_preserved':True,'guard':guard,'human_final_approval':False}
        tx.publish(dest,'result',{tx.RESULT[0]:tx.json_text(diff),tx.RESULT[1]:tx.json_text(receipt)},
                   dependencies=(tx.MEDIA,tx.PLAN,tx.P0,*tx.QA))
        tx.seal(dest)
        flow.require_revision_qa(dest,task,path,media_sha256=diff['after_media_sha256'])
        return receipt

    result=flow.consume_revision(old,task,True,finding_ids=finding_ids,execution_fence=execution_fence,
                                 expected_authority=materialized['authority'],write_revision=write_revision)
    return result['completed_execution']
