"""Small existing-Director-job bridge; no policy or sandbox relaxation."""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from .adapter import ProviderError, ProviderRegistry, RunwayProvider, ClipcatProvider, digest, write

MODULE = Path(__file__).resolve().parents[1]
if str(MODULE) not in sys.path:
    sys.path.insert(0, str(MODULE))
import director


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def contained(path, parent):
    path, parent = Path(path).resolve(), Path(parent).resolve()
    if not path.is_relative_to(parent):
        raise ProviderError('BLOCKED_JOB_PATH_SCOPE')
    return path


def generation_root(job):
    """The CLI and Director preflight share the exact same write boundary."""
    generation = contained(job / 'generation', job)
    if generation != job / 'generation':
        raise ProviderError('BLOCKED_GENERATION_ROOT_REDIRECT')
    if any((generation / folder).resolve() != generation / folder for folder in ('quotes', 'requests')):
        raise ProviderError('BLOCKED_GENERATION_QUOTES_REDIRECT')
    generation.mkdir(exist_ok=True)
    return generation


def job_context(job):
    """Use persisted normalized metadata; never open source media during quote."""
    manifest = load(job / 'job_manifest.json')
    state = load(job / 'STATE.json')
    if (manifest.get('schema_version') != 1 or manifest.get('state') not in director.STATES
            or manifest.get('agent') != 'AI Video Director' or manifest.get('job_id') != job.name):
        raise ProviderError('BLOCKED_NOT_DIRECTOR_JOB')
    if (manifest['state'] == 'FINALIZED' or manifest.get('freeze') or state.get('final_master_frozen')
            or state.get('status') == 'FINAL_MASTER' or (job / 'qa/final_freeze.json').exists()):
        raise ProviderError('BLOCKED_FROZEN_JOB')
    task = manifest.get('studio_task') or {}
    runtime = task.get('director_runtime') or manifest.get('director_runtime') or {}
    if (runtime.get('agent_id') != '/root'
            or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', runtime.get('thread_id', ''))):
        raise ProviderError('BLOCKED_DIRECTOR_RUNTIME_UNBOUND')
    brief = task.get('brief')
    snapshot = job / 'studio_brief.json'
    if (not isinstance(brief, dict) or not brief.get('assets')
            or Path(task.get('brief_snapshot_path', '')).resolve() != snapshot.resolve()
            or load(snapshot) != brief or digest(brief) != task.get('brief_hash')):
        raise ProviderError('BLOCKED_NORMALIZED_BRIEF_CHANGED')
    # Preserve the existing intake identity without rehashing/reading the original media.
    inputs = [{'id': row['id'], 'path': row['path'], 'sha256': row['sha256']} for row in brief['assets']]
    identity = {'brief': brief, 'brief_file_sha256': task.get('brief_file_sha256'),
                'tools': task.get('tool_versions'), 'input_hashes': inputs}
    task_hash = digest(identity)
    if (inputs != task.get('input_hashes') or task_hash != task.get('task_hash')
            or manifest.get('identity', {}).get('task_hash') != task_hash
            or manifest.get('source_url') != 'local-assets:' + task_hash):
        raise ProviderError('BLOCKED_JOB_INTAKE_IDENTITY_CHANGED')
    intake_hash = manifest.get('stages', {}).get('intake', {}).get('output_hashes', {}).get(str(snapshot))
    if intake_hash != hashlib.sha256(snapshot.read_bytes()).hexdigest():
        raise ProviderError('BLOCKED_INTAKE_SNAPSHOT_CHANGED')
    return manifest, task, runtime


def image_metadata(job, task, image_id, params):
    rows = [row for row in task['brief']['assets'] if row.get('id') == image_id and row.get('kind') == 'image']
    if len(rows) != 1 or params.get('generation_allowed') is not True:
        raise ProviderError('BLOCKED_IMAGE_OR_GENERATION_RIGHTS')
    row = rows[0]
    rights = dict(row.get('rights') or {})
    if (rights.get('editable') is not True or not rights.get('basis') or not rights.get('source')
            or task.get('original_image_hashes', {}).get(image_id) != row.get('sha256')):
        raise ProviderError('BLOCKED_IMAGE_RIGHTS_OR_SOURCE_MAPPING')
    path = Path(row['path'])
    if not path.is_absolute() or str(path).startswith(('\\\\', '//')) or '://' in str(path):
        raise ProviderError('BLOCKED_NONLOCAL_IMAGE_PATH')
    mime = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}.get(path.suffix.lower())
    rights['generation_allowed'] = True
    return {'asset_id': image_id, 'job_id': job.name, 'path': row['path'], 'sha256': row['sha256'],
            'mime_type': mime, 'rights': rights, 'person_category': params.get('person_category')}


def parser():
    p = argparse.ArgumentParser(description='Existing Director job provider bridge; offline by default')
    p.add_argument('--job', required=True)
    sub = p.add_subparsers(dest='action', required=True)
    sub.add_parser('discover')
    quote = sub.add_parser('quote')
    quote.add_argument('--image-id', required=True)
    quote.add_argument('--request', required=True, help='Metadata-only JSON; no image path/SHA accepted')
    quote.add_argument('--provider', choices=['RUNWAY', 'CLIPCAT'], default='RUNWAY')
    submit = sub.add_parser('submit')
    submit.add_argument('--quote', required=True)
    submit.add_argument('--approval', required=True, help='Sealed native approval wrapper JSON')
    submit.add_argument('--external-cloud-action', action='store_true')
    for name in ('poll', 'result', 'cost'):
        command = sub.add_parser(name)
        command.add_argument('--quote-id', required=True)
        if name != 'cost':
            command.add_argument('--external-cloud-action', action='store_true')
    return p


def execute(args):
    raw_job = Path(args.job)
    if not raw_job.is_absolute() or not raw_job.is_dir():
        raise ProviderError('BLOCKED_EXISTING_ABSOLUTE_JOB_REQUIRED')
    job = raw_job.resolve()
    if not (job / 'job_manifest.json').is_file() or not (job / 'STATE.json').is_file():
        raise ProviderError('BLOCKED_NOT_DIRECTOR_JOB')
    # Reuse the Director lock: never mutate a job concurrently with production.
    with director.lock(job):
        _, task, runtime = job_context(job)
        generation = generation_root(job)
        provider = RunwayProvider(job)
        provider.root = generation
        action = args.action
        try:
            if action in ('submit', 'poll', 'result') and not args.external_cloud_action:
                raise ProviderError('BLOCKED_LOCAL_MEDIA_ONLY_EXTERNAL_ACTION_REQUIRED')
            if action == 'discover':
                result = {'status': 'DISCOVERED', 'catalog': ProviderRegistry().discover()}
            elif action == 'quote':
                params = load(args.request)
                fields = {'model', 'duration', 'ratio', 'prompt', 'generation_allowed', 'person_category'}
                if not isinstance(params, dict) or set(params) != fields:
                    raise ProviderError('BLOCKED_METADATA_REQUEST_FIELDS')
                metadata = image_metadata(job, task, args.image_id, params)
                if args.provider == 'CLIPCAT':
                    ClipcatProvider().quote()
                result = provider.quote(metadata, params['model'], params['duration'], params['ratio'], params['prompt'])
                result = dict(result, status='QUOTED', quote_path=str(generation / 'quotes' / (result['quote_sha256'] + '.json')),
                              approval_statement=provider.approval_statement(result))
            elif action == 'submit':
                quote_path = contained(args.quote, generation / 'quotes')
                q = load(quote_path)
                if quote_path != generation / 'quotes' / (q['quote_sha256'] + '.json'):
                    raise ProviderError('BLOCKED_QUOTE_PATH')
                asset = q.get('asset') or {}
                current = image_metadata(job, task, asset.get('asset_id'), {
                    'generation_allowed': asset.get('rights', {}).get('generation_allowed'),
                    'person_category': asset.get('person_category')})
                if current != asset:
                    raise ProviderError('BLOCKED_QUOTE_SOURCE_MAPPING_CHANGED')
                result = provider.submit(q, load(args.approval), runtime)
            else:
                if (generation / args.quote_id).resolve() != generation / args.quote_id:
                    raise ProviderError('BLOCKED_GENERATION_RECEIPT_REDIRECT')
                if action == 'result' and not provider._receipt(args.quote_id).get('result'):
                    provider.poll(args.quote_id)  # Fresh authenticated URL stays only in this process.
                result = getattr(provider, action)(args.quote_id)
            # Current action/receipt only; no synthetic success or estimated billing claim.
            write(generation / 'last-action.json', {'action': action, 'result': result})
            brief = {key: result[key] for key in ('status', 'quote_sha256', 'task_id', 'actual_cost', 'quote_path') if key in result}
            brief['receipt_path'] = str(generation / 'last-action.json')
            return brief
        except ProviderError as exc:
            # ProviderError messages are fixed protocol statuses, never provider response text.
            quote_id = locals().get('q', {}).get('quote_sha256') or getattr(args, 'quote_id', None)
            try:
                current_receipt = provider._receipt(quote_id)
            except Exception:
                current_receipt = {'status': str(exc)}
            write(generation / 'last-action.json', {'action': action, 'action_status': str(exc), 'result': current_receipt})
            raise


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        print(json.dumps(execute(args), ensure_ascii=False))
        return 0
    except ProviderError as exc:
        print(json.dumps({'status': str(exc)}, ensure_ascii=False))
        return 2
    except Exception:
        print(json.dumps({'status': 'BLOCKED_PROVIDER_ACTION'}, ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
