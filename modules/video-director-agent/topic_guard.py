"""Read existing project metadata before selection; no media decoding or model calls."""
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit
from work_index import legacy_output_roots, load_records, merge_records, save_index, delivery_metadata


class TopicSelectionError(ValueError):
    pass


SKIP = {'.git', '.agents', '.codex', 'node_modules', '__pycache__', 'cache',
        'runtime', 'frames', 'sheets', 'source', 'assets', 'subtitles', 'logs',
        'render', 'renders', 'output', 'outputs', 'acceptance', 'tests', 'qa', 'lfs', 'source_acquisition',
        'tools', 'profiles', 'editorial', 'evidence',
        'reviewer-evidence', 'reviewer-jobs', 'local-evidence', 'text-packets'}
JSON_NAMES = ('job_manifest.json', 'STATE.json', 'state.json', 'MASTER_EDIT_PLAN.json',
              'source_manifest.json', 'QA.json', 'project.json', 'manifest.json')
TEXT_NAMES = ('PROJECT_STATE.md', 'PROJECT_BRIEF.md', 'project_brief.md',
              'NARRATIVE_PLAN_V2.md', 'reports/AUTOPILOT_CHECKPOINT.md')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def normalized(value):
    return ''.join(c for c in unicodedata.normalize('NFKC', str(value)).casefold() if c.isalnum())


def url_key(value):
    if re.fullmatch(r"local://sha256/[0-9a-f]{64}", str(value)):
        return value
    if not value or not str(value).startswith(('http://', 'https://')):
        return None
    u = urlsplit(value)
    if u.hostname in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be'}:
        vid = u.path.strip('/') if u.hostname == 'youtu.be' else parse_qs(u.query).get('v', [''])[0]
        return 'youtube:' + vid if vid else value
    return urlunsplit((u.scheme.lower(), u.netloc.lower(), u.path.rstrip('/'), u.query, ''))


def default_roots(jobs=None):
    private_home = Path(os.environ.get('VIDEO_DIRECTOR_HOME', Path.home() / '.video-director')).resolve()
    env = private_home / 'environment.json'
    if not env.is_file() and os.environ.get('VIDEO_DIRECTOR_ENVIRONMENT_CONFIG'):
        env = Path(os.environ['VIDEO_DIRECTOR_ENVIRONMENT_CONFIG'])
    config = read(env) if env.is_file() else {}
    explicit = os.environ.get('VIDEO_DIRECTOR_HISTORY_ROOTS')
    if explicit is not None:
        roots = [private_home / 'jobs/director']
        roots += [Path(p) for p in explicit.split(os.pathsep) if p.strip()]
        roots += [Path(p) for p in config.get('project_history_roots', [])]
        if jobs is not None:
            roots.append(Path(jobs))
        return list(dict.fromkeys(p.resolve() for p in roots if p.is_dir()))
    if os.environ.get('VIDEO_STUDIO_OUTPUT_ROOT'):
        roots = [private_home / 'jobs/director', Path(os.environ['VIDEO_STUDIO_OUTPUT_ROOT']) / 'jobs']
        if jobs is not None:
            roots.append(Path(jobs))
        return list(dict.fromkeys(p.resolve() for p in roots if p.is_dir()))
    if config.get('isolated_history') is True:
        roots = [private_home / 'jobs/director']
        roots += [Path(p) for p in config.get('project_history_roots', [])]
        roots += legacy_output_roots(config)
        if jobs is not None:
            roots.append(Path(jobs))
        return list(dict.fromkeys(p.resolve() for p in roots if p.is_dir()))
    production = Path(config['director_jobs']).parents[2] if config.get('director_jobs') else Path(__file__).resolve().parents[2]
    roots = [production, production / 'modules/video-director-agent/jobs', private_home / 'jobs/director']
    # Existing sibling video projects and archive containers, not the whole disk.
    try:
        if production.parent.is_dir():
            roots += [p for p in production.parent.iterdir() if p.is_dir() and
                      (any(s in p.name.casefold() for s in ('documentary', 'naval-', 'archive', '归档'))
                       or any((p / n).is_file() for n in ('STATE.json', 'MASTER_EDIT_PLAN.json', 'PROJECT_BRIEF.md',
                                                        'reports/AUTOPILOT_CHECKPOINT.md')))]
    except PermissionError:
        pass
    roots.append(production.parent / 'VIDEO')
    roots += [Path(p) for p in config.get('project_history_roots', [])]
    roots += legacy_output_roots(config)
    if jobs is not None:
        roots.append(Path(jobs))
    return list(dict.fromkeys(p.resolve() for p in roots if p.is_dir()))


def history(roots=None, include_index=True):
    """Reuse STATE/Plan/Job/checkpoints and stored hashes; never hash large media."""
    if roots is None and os.environ.get('VIDEO_DIRECTOR_INDEX_ONLY') == '1':
        indexed = load_records()
        if not indexed:
            raise TopicSelectionError('HISTORY_INDEX_REQUIRED: refresh metadata index before isolated production')
        return indexed
    records, visited = [], set()
    def visit(folder, depth=0):
        folder = folder.resolve()
        if folder in visited:
            return
        visited.add(folder)
        if len(visited) > 3000:
            raise TopicSelectionError('HISTORY_SCAN_INCOMPLETE: configure narrower project_history_roots')
        docs, evidence, text, identity, seen_files = {}, [], [], [folder.name], set()
        for name in JSON_NAMES:
            p = folder / name
            if p.is_file() and p.resolve() not in seen_files:
                seen_files.add(p.resolve())
                if p.stat().st_size > 8 * 1024 * 1024:
                    raise TopicSelectionError('HISTORY_METADATA_TOO_LARGE: ' + str(p))
                try:
                    docs[name] = read(p)
                except (ValueError, OSError) as exc:
                    raise TopicSelectionError('HISTORY_METADATA_UNREADABLE: ' + str(p)) from exc
                evidence.append(str(p))
        for name in TEXT_NAMES:
            p = folder / name
            if p.is_file() and p.resolve() not in seen_files:
                seen_files.add(p.resolve())
                body = p.read_text(encoding='utf-8-sig')[:12000]
                text.append(body)
                identity.extend(line for line in body.splitlines()[:4] if line.startswith('# '))
                evidence.append(str(p))
        deliveries = [str(f) for f in folder.iterdir() if f.is_file() and f.suffix.lower() == '.mp4'
                      and any(k in f.name.casefold() for k in ('review', 'final', 'master'))]
        for name in ('render', 'renders', 'output', 'outputs', 'media'):
            p = folder / name
            if p.is_dir():
                deliveries += [str(f) for f in p.iterdir() if f.is_file() and f.suffix.lower() == '.mp4'
                               and any(k in f.name.casefold() for k in ('review', 'final', 'master'))]
        proofs = delivery_metadata(folder)
        evidence.extend(p['path'] for p in proofs)
        identity.extend(p['title'] for p in proofs)
        identified = bool(docs or deliveries or proofs or any((folder / n).is_file() for n in TEXT_NAMES[1:]))
        if identified:
            m = docs.get('job_manifest.json', {})
            state = docs.get('STATE.json', docs.get('state.json', {}))
            plan = docs.get('MASTER_EDIT_PLAN.json', {})
            source = docs.get('source_manifest.json', {})
            selection = m.get('selection') or m.get('selection_identity') or {}
            for d in (m, state, plan, selection):
                for k in ('subject', 'subject_aliases', 'title', 'person', 'protagonist'):
                    if d.get(k):
                        identity.append(json.dumps(d[k], ensure_ascii=False))
            if isinstance(plan.get('story'), dict) and plan['story'].get('title'):
                identity.append(plan['story']['title'])
            if plan.get('source'):
                identity.append(Path(plan['source']).stem)
            urls = {url_key(d.get('source_url')) for d in (m, source)}
            urls.update(url_key(u) for u in re.findall(r'https?://[^\s<>`\])]+', '\n'.join(text)))
            hashes = {d.get(k) for d in (m, state, plan, source) for k in ('source_hash', 'source_sha256')}
            hashes.add(source.get('sha256'))
            for a in m.get('studio_task', {}).get('input_hashes', []):
                hashes.add(a.get('sha256'))
            completed = (m.get('state') == 'FINALIZED' or state.get('status') == 'FINAL_MASTER'
                         or state.get('final_master_frozen') is True or any(p['completion_recorded'] for p in proofs))
            topics = [v for v in (selection.get('topic'), plan.get('story', {}).get('one_big_question')) if isinstance(v, str) and v.strip()]
            completion_metadata = []
            for name, value in (('job_manifest.json', m), ('STATE.json', state)):
                if value.get('state') == 'FINALIZED' or value.get('status') == 'FINAL_MASTER' or value.get('final_master_frozen') is True:
                    path = folder / name
                    if path.is_file():
                        completion_metadata.append({'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                                                    'recorded_state': value.get('state', value.get('status')), 'final_master_frozen': value.get('final_master_frozen')})
            records.append({'path': str(folder), 'status': 'COMPLETED' if completed else 'EXISTING_PROJECT',
                            'archived': any('archive' in p.casefold() or 'restore' in p.casefold() or '归档' in p for p in folder.parts),
                            'source_urls': sorted(u for u in urls if u),
                            'source_hashes': sorted(h for h in hashes if h),
                            'final_media_hashes': sorted({h.lower() for h in
                                [state.get('final_master_hash'), state.get('freeze', {}).get('master_sha256'),
                                 m.get('freeze', {}).get('sha256'), docs.get('QA.json', {}).get('final_master', {}).get('sha256')]
                                if isinstance(h, str)} | {h for p in proofs for h in p['recorded_media_sha256']}),
                            'topics': topics, 'delivery_proofs': proofs,
                            'completion_metadata': completion_metadata,
                            'identity_text': normalized('\n'.join(identity)), 'evidence': evidence,
                            'deliveries': deliveries})
        if depth >= 6:
            if any(p.is_dir() and p.name.casefold() not in SKIP and not p.name.startswith('.') for p in folder.iterdir()):
                raise TopicSelectionError('HISTORY_DEPTH_LIMIT: explicitly register the deeper archive root ' + str(folder))
            return
        for child in folder.iterdir():
            if not child.is_dir() or child.is_symlink() or child.name.casefold() in SKIP or (child.name.startswith('.') and 'archive' not in child.name.casefold()):
                continue
            if folder.name.casefold() == 'outputs':
                marker = any((child / n).is_file() for n in ('job_manifest.json', 'MASTER_EDIT_PLAN.json', 'source_manifest.json', 'PROJECT_BRIEF.md')) or bool(delivery_metadata(child))
                if not marker:
                    for sub in ('', 'media', 'render', 'output'):
                        p = child / sub
                        if p.is_dir() and any(f.is_file() and f.suffix.lower() == '.mp4' and any(k in f.name.casefold() for k in ('final', 'review', 'master')) for f in p.iterdir()):
                            marker = True; break
                if not marker:
                    continue
            if identified and child.name != 'work' and not any(k in child.name.casefold() for k in ('archive', '归档', 'jobs', 'productions')) and not any((child / n).is_file() for n in JSON_NAMES) and not delivery_metadata(child):
                continue  # Do not walk a known project's editorial/cache/code implementation.
            if child.name == 'modules':
                continue  # The actual Director jobs root is supplied separately.
            if child.name == 'work':
                for archived in child.iterdir():
                    if archived.is_dir() and any(s in archived.name.casefold() for s in ('archive', 'restore', '归档')):
                        visit(archived, depth + 1)
                continue
            visit(child, depth + 1)
    for root in default_roots() if roots is None else roots:
        if Path(root).is_dir():
            visit(Path(root))
    return merge_records(load_records(), records) if include_index and roots is None else records


def refresh_index():
    roots = default_roots()
    records = history(roots=roots, include_index=False)
    return save_index(records, {'roots': [str(p) for p in roots],
                               'legacy_outputs': len(legacy_output_roots()), 'scan_completed': True,
                               'legacy_locations': [{'logical': str(p), 'resolved': str(p.resolve())} for p in legacy_output_roots()],
                               'media_decoded': False, 'missing_files_do_not_erase_completion': True})


def explicit_repeat(selection):
    """A model-written flag is insufficient: verify the referenced native user line."""
    intent = selection.get('intent', 'new')
    receipt = selection.get('repeat_authorization')
    if intent not in {'remake', 'sequel', 'new_angle'} or not receipt:
        return False
    try:
        receipt = read(receipt) if isinstance(receipt, str) else receipt
        path = Path(receipt['session_path']).resolve()
        codex = Path(os.environ.get('CODEX_HOME', Path.home() / '.codex')).resolve()
        if not any(path.is_relative_to(codex / name) for name in ('sessions', 'archived_sessions')):
            return False
        with path.open(encoding='utf-8') as f:
            line = next(v.rstrip('\r\n') for i, v in enumerate(f, 1) if i == receipt['line'])
        if hashlib.sha256(line.encode()).hexdigest() != receipt['record_sha256']:
            return False
        item = json.loads(line)
        p = item.get('payload', {})
        if item.get('type') != 'response_item' or p.get('type') != 'message' or p.get('role') != 'user':
            return False
        text = '\n'.join(c.get('text', '') for c in p.get('content', []))
        statement = receipt['statement'].strip()
        if text.strip().startswith('<send_user_message_question_reply>'):
            # The question supplies context only. Require affirmative intent from the same answer.
            match = re.fullmatch(r'<send_user_message_question_reply>\s*(\[.*\])\s*</send_user_message_question_reply>',
                                 text.strip(), re.S)
            if not match or intent != 'new_angle' or not selection.get('angle'):
                return False
            rows = json.loads(match.group(1))
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                return False
            chosen = [r for r in rows if r.get('questionItemId') == receipt.get('question_item_id')]
            if len(chosen) != 1 or not receipt.get('question_item_id'):
                return False
            question = chosen[0].get('question', '')
            return bool(isinstance(question, str) and chosen[0].get('answer') == statement
                and re.fullmatch(r'同意[，,]\s*同一原片按新角度另做隔离(?:长版|试剪|短版)', statement)
                and selection['subject'].strip() and selection['subject'] in question
                and selection['angle'].strip() and selection['angle'] in question
                and '新角度' in question and '隔离' in question)
        if statement not in [s.strip() for s in text.splitlines()] or re.search(r'不要|禁止|未经|默认|允许用户|not |never |do not', statement, re.I):
            return False
        aliases = [selection['subject'], *selection.get('subject_aliases', [])]
        words = {'remake': r'重制|重做|remake', 'sequel': r'续篇|续集|sequel', 'new_angle': r'全新角度|新角度|new angle'}
        if not re.match(r'^(请|我要|我明确要求|帮我|重制|制作|做|please|i want|i explicitly|remake|make|create)', statement, re.I):
            return False
        return (any(normalized(a) in normalized(statement) for a in aliases)
                and bool(re.search(words[intent], statement, re.I))
                and (intent != 'new_angle' or bool(selection.get('angle')) and selection['angle'] in statement))
    except (OSError, ValueError, KeyError, TypeError, StopIteration, AttributeError):
        return False


def assess(selection=None, source_url=None, media_hashes=(), exclude=None, roots=None):
    selection = selection or {}
    if not isinstance(selection, dict):
        raise TopicSelectionError('SELECTION_IDENTITY_REQUIRED: selection must be an object')
    subject, topic = selection.get('subject'), selection.get('topic')
    identity_valid = all(isinstance(v, str) and bool(v.strip()) for v in (subject, topic))
    aliases = [normalized(v) for v in [subject, *selection.get('subject_aliases', [])] if v]
    key, hashes = url_key(source_url), {str(h).casefold() for h in media_hashes if h}
    matches = []
    for record in history(roots):
        excluded=exclude if isinstance(exclude,(list,tuple,set)) else (exclude,) if exclude else ()
        if any(Path(record['path']).resolve()==Path(item).resolve() for item in excluded):
            continue
        reasons = []
        if key and key in record['source_urls']:
            reasons.append('SAME_SOURCE_URL')
        if hashes.intersection(str(h).casefold() for h in record['source_hashes']):
            reasons.append('SAME_SOURCE_HASH')
        if hashes.intersection(record.get('final_media_hashes', [])):
            reasons.append('SAME_DELIVERED_MEDIA_HASH')
        if any(len(a) >= 3 and a in record['identity_text'] for a in aliases):
            reasons.append('SAME_SUBJECT')
        if reasons:
            topics = record.get('topics', [])
            relation = 'SAME_TOPIC_LABEL' if topic and any(normalized(topic) == normalized(t) for t in topics) else 'DIFFERENT_TOPIC_LABEL' if topic and topics else 'TOPIC_NOT_INDEXED'
            matches.append({k: record[k] for k in ('path', 'status', 'archived', 'evidence')} |
                           {'reasons': reasons, 'topic_relation': relation, 'topic_novelty_verified': False,
                            'subject_already_completed': record['status'] == 'COMPLETED'})
    allowed = identity_valid and (not matches or explicit_repeat(selection))
    return {'status': 'CLEAR' if allowed else 'DUPLICATE_SELECTION_BLOCKED' if matches else 'SELECTION_IDENTITY_REQUIRED',
            'subject': subject, 'topic': topic, 'matches': matches,
            'requested_intent': selection.get('intent', 'new'),
            'explicit_repeat_verified': bool(matches and allowed), 'media_opened': False}


def require(selection=None, **kwargs):
    result = assess(selection, **kwargs)
    if result['status'] != 'CLEAR':
        raise TopicSelectionError(json.dumps(result, ensure_ascii=False))
    return result
