"""Opt-in authored-caption facts; this module never observes rendered media.

The declaration states an author's expected text/timing. Comparing it with the
exact Plan proves a metadata discrepancy only. Continuous image/audio quality,
caption legibility, and visual meaning always remain HUMAN_REQUIRED.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from pathlib import Path

SCOPE = 'authored_caption_evidence'
KINDS = {'caption_text', 'caption_time', 'visual_semantics'}


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _sha(path):
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def _write_new(path, value):
    """Never overwrite a previously sealed fact/declaration/package."""
    raw = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError('sealed evidence review changed; create a new review revision')
        return
    with path.open('xb') as stream:
        stream.write(raw)


def _number(value):
    return type(value) in {int, float} and math.isfinite(value)


def _declaration(value):
    if not isinstance(value, dict) or set(value) != {'version', 'checks'} or type(value['version']) is not int or value['version'] != 1:
        raise ValueError('evidence_review requires explicit v1 declaration and checks')
    if not isinstance(value['checks'], list) or not value['checks']:
        raise ValueError('evidence_review checks must be nonempty')
    ids, targets = set(), set()
    for check in value['checks']:
        if not isinstance(check, dict):
            raise ValueError('invalid authored evidence check')
        fields = {'id', 'kind', 'entity_id', 'category'}
        kind = check.get('kind')
        if kind == 'caption_text':
            fields.add('expected_text')
        elif kind == 'caption_time':
            fields.update(('expected_start', 'expected_end'))
        elif kind != 'visual_semantics':
            raise ValueError('undeclared evidence operation')
        if set(check) != fields or check.get('category') not in {'A', 'B', 'C'}:
            raise ValueError('invalid authored check fields/category')
        if any(not isinstance(check.get(key), str) or not check[key].strip() for key in ('id', 'entity_id')):
            raise ValueError('authored check identity required')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}', check['id']):
            raise ValueError('authored check id is not a safe CLI identifier')
        target = (check['entity_id'], kind)
        if check['id'] in ids or target in targets:
            raise ValueError('duplicate authored check identity/target')
        ids.add(check['id']); targets.add(target)
        if kind == 'caption_text' and not isinstance(check['expected_text'], str):
            raise ValueError('expected caption must be literal text')
        if kind == 'caption_time' and (not all(_number(check[k]) for k in ('expected_start', 'expected_end')) or
                                       not 0 <= check['expected_start'] < check['expected_end']):
            raise ValueError('expected caption range must be finite and ordered')
    return value


def _entities(plan):
    rows = plan.get('entities') if isinstance(plan, dict) else None
    if not isinstance(rows, list):
        return None
    ids = [row.get('id') for row in rows if isinstance(row, dict)]
    if len(ids) != len(rows) or any(not isinstance(x, str) or not x for x in ids) or len(set(ids)) != len(ids):
        return None
    return rows


def _caption_facts(rows, checks):
    """Expose only declared targets. Retain the complete Plan privately for patch validation."""
    ids = {x['entity_id'] for x in checks}
    result = []
    for row in rows:
        if row['id'] not in ids:
            continue
        item = {'id': row['id'], 'type': 'SUBTITLE' if row.get('type') == 'SUBTITLE' else 'OTHER'}
        if item['type'] == 'SUBTITLE':
            if isinstance(row.get('text'), str):
                item['text'] = row['text']
            for field in ('start', 'end'):
                if _number(row.get(field)):
                    item[field] = row[field]
        result.append(item)
    return result


def _public_snapshot(binding, media_hash):
    return {'scope': SCOPE, 'basis': 'authored_plan_metadata_only',
            'media_sha256': media_hash, 'plan_sha256': binding['plan_sha256'],
            'available': binding['available'], 'projection': 'declared-caption-fields-v1',
            'entities': _caption_facts(binding['facts'], binding['checks']),
            'limitation': 'Only authored caption fields. Rendered appearance, sound and synchronization are unverified.'}


def reviewer_facts(package):
    """A verified projection for both the blind text packet and its cited evidence file."""
    binding = verify_package(package)
    if not binding or binding.get('projection') != 'declared-caption-fields-v1':
        raise ValueError('Legacy private evidence cannot be dispatched. Prepare a fresh scoped review.')
    view = {k: binding[k] for k in ('version','scope','available','projection','plan_sha256',
                                    'declaration_path','declaration_sha256','facts_path','facts_sha256','checks')}
    view['facts'] = _caption_facts(binding['facts'], binding['checks'])
    view['perceptual_status'] = 'HUMAN_REQUIRED'
    from text_packet import validate_initial_fields
    validate_initial_fields(view)
    return view


def prepare_package(package, job, out):
    """Seal a new facts package outside production; legacy inputs are a no-op.

    Missing Plan facts produce available=False. A malformed explicit opt-in is an
    error, so an unsupported version can never silently authorize an operation.
    """
    package = Path(package)
    if not job or not (Path(job) / 'job_manifest.json').is_file():
        return package
    declaration = _read(Path(job) / 'job_manifest.json').get('evidence_review')
    if declaration is None:
        return package
    declaration = _declaration(declaration)
    source = _read(package)
    duration = source.get('duration')
    if not _number(duration) or duration <= 0:
        raise ValueError('authored evidence requires finite output duration')
    if any(x['kind'] == 'caption_time' and x['expected_end'] > duration for x in declaration['checks']):
        raise ValueError('expected caption range exceeds the output duration')
    plan_path = (Path(job) / 'MASTER_EDIT_PLAN.json').resolve()
    if 'evidence_review' in source:
        inherited = source['evidence_review']
        if Path(inherited['plan_path']).resolve() == plan_path:
            verify_package(source)
            if inherited['checks'] != declaration['checks']:
                raise ValueError('sealed declaration changed; create a new review revision')
            return package
        # Delta evidence can inherit an earlier package's binding. Verify that
        # historical binding in its own original identity, then create a fresh
        # snapshot for this distinct clone. Never relabel the old facts/media.
        historical = _read(inherited['base_package_path'])
        verify_package({**source, 'identity': historical.get('identity'), 'duration': historical.get('duration')})
        source.pop('evidence_review')
    out = Path(out).resolve()
    if out.is_relative_to(Path(job).resolve()):
        raise ValueError('evidence review package must be outside Director production')
    plan_hash = _sha(plan_path) if plan_path.is_file() else None
    try:
        plan = _read(plan_path) if plan_hash else None
    except (OSError, ValueError):
        plan = None
    entities = _entities(plan)
    available = entities is not None
    declaration_path, facts_path = out / 'EVIDENCE_DECLARATION.json', out / 'EVIDENCE_FACTS.json'
    _write_new(declaration_path, declaration)
    facts = _public_snapshot({'available':available, 'plan_sha256':plan_hash,
                              'facts':entities or [], 'checks':declaration['checks']},
                             source.get('identity', {}).get('media_sha256'))
    _write_new(facts_path, facts)
    binding = {'version': 1, 'scope': SCOPE, 'available': available,
               'declaration_path': str(declaration_path), 'declaration_sha256': _sha(declaration_path),
               'plan_path': str(plan_path), 'plan_sha256': plan_hash,
               'facts_path': str(facts_path), 'facts_sha256': _sha(facts_path),
               'facts': copy.deepcopy(entities or []), 'checks': copy.deepcopy(declaration['checks']),
               'projection': facts['projection'],
               'base_package_path': str(package.resolve()), 'base_package_sha256': _sha(package),
               'capabilities': {
                   'caption_text': {'available': available, 'basis': 'authored_plan_metadata_only', 'perception': False},
                   'caption_time': {'available': available, 'basis': 'authored_plan_metadata_only', 'perception': False},
                   'visual_semantics': {'available': False, 'basis': 'unverified', 'perception': False},
                   'continuous_audiovisual_perception': False}}
    source['base_evidence'] = source.get('base_evidence', str(package.resolve().parent))
    source['evidence_review'] = binding
    source.setdefault('artifact_hashes', {}).update({str(declaration_path): binding['declaration_sha256'],
        str(facts_path): binding['facts_sha256'], str(package.resolve()): binding['base_package_sha256']})
    if plan_hash:
        source['artifact_hashes'][str(plan_path)] = plan_hash
    target = out / 'package.json'
    _write_new(target, source)
    verify_package(source)
    return target


def schema(base, package):
    """Extend only explicitly opted-in packages; preserve the old schema object."""
    if 'evidence_review' not in package:
        return base
    result = copy.deepcopy(base)
    def obj(props):
        return {'type': 'object', 'properties': props, 'required': list(props), 'additionalProperties': False}
    string = {'type': 'string'}
    result['properties']['evidence_review'] = obj({
        'scope': {'type': 'string', 'enum': [SCOPE]},
        'perceptual_status': {'type': 'string', 'enum': ['HUMAN_REQUIRED']},
        'checks': {'type': 'array', 'items': obj({'id': string,
            'status': {'type': 'string', 'enum': ['PASS', 'FAIL', 'BLOCKED']},
            'evidence': {'type': 'array', 'items': string}, 'reason': string})}})
    result.setdefault('required', []).append('evidence_review')
    return result


def verify_package(package):
    """Re-read registered facts; a label, file access or hash is not perception."""
    binding = package.get('evidence_review')
    if binding is None:
        return None
    if binding.get('version') != 1 or binding.get('scope') != SCOPE:
        raise ValueError('unsupported evidence review contract')
    allowed = package.get('artifact_hashes', {})
    for stem in ('declaration', 'facts', 'base_package'):
        path, expected = binding[stem + '_path'], binding[stem + '_sha256']
        if allowed.get(path) != expected or not Path(path).is_file() or _sha(path) != expected:
            raise ValueError('evidence review artifact/hash changed: ' + stem)
    base = _read(binding['base_package_path'])
    if base.get('identity') != package.get('identity') or base.get('duration') != package.get('duration'):
        raise ValueError('evidence review changed the original package/media identity')
    declaration = _declaration(_read(binding['declaration_path']))
    if declaration['checks'] != binding['checks']:
        raise ValueError('evidence declaration/check mismatch')
    facts = _read(binding['facts_path'])
    if 'projection' in binding:
        if (binding['projection'] != 'declared-caption-fields-v1' or
                facts != _public_snapshot(binding, package.get('identity', {}).get('media_sha256'))):
            raise ValueError('evidence facts projection mismatch')
    elif (facts.get('scope') != SCOPE or facts.get('basis') != 'authored_plan_metadata_only' or
            facts.get('media_sha256') != package.get('identity', {}).get('media_sha256') or
            facts.get('plan_path') != binding['plan_path'] or facts.get('plan_sha256') != binding['plan_sha256'] or
            facts.get('available') is not binding['available'] or facts.get('entities') != binding['facts']):
        raise ValueError('evidence facts binding mismatch')
    plan_path, plan_hash = binding['plan_path'], binding['plan_sha256']
    if plan_hash:
        if allowed.get(plan_path) != plan_hash or not Path(plan_path).is_file() or _sha(plan_path) != plan_hash:
            raise ValueError('authored Plan hash changed; create a new review revision')
        try:
            actual = _entities(_read(plan_path))
        except (OSError, ValueError):
            actual = None
        if (actual is not None) != binding['available'] or (actual or []) != binding['facts']:
            raise ValueError('facts do not match the hash-bound complete Plan entities')
    elif binding['available'] or binding['facts']:
        raise ValueError('available evidence requires an actual Plan')
    capabilities = binding.get('capabilities', {})
    if (capabilities.get('continuous_audiovisual_perception') is not False or
            any(capabilities.get(kind, {}).get('perception') is not False for kind in KINDS) or
            capabilities.get('visual_semantics', {}).get('available') is not False):
        raise ValueError('authored metadata cannot assert perceptual capabilities')
    return binding


def _fact(check, binding, duration):
    entity = next((x for x in binding['facts'] if x['id'] == check['entity_id']), None)
    if (not binding['available'] or check['category'] == 'C' or check['kind'] == 'visual_semantics' or
            not entity or entity.get('type') != 'SUBTITLE' or
            not all(_number(entity.get(k)) for k in ('start', 'end')) or
            not 0 <= entity['start'] < entity['end'] <= duration):
        return 'BLOCKED', entity
    if check['kind'] == 'caption_text':
        if not isinstance(entity.get('text'), str):
            return 'BLOCKED', entity
        matches = entity['text'] == check['expected_text']
    else:
        if check['expected_end'] > duration:
            return 'BLOCKED', entity
        matches = entity['start'] == check['expected_start'] and entity['end'] == check['expected_end']
    return ('PASS' if matches else 'FAIL'), entity


def validate(data, package):
    """Validate the Agent's scope claims and return only evidenced typed actions.

    No report verdict, pending entry, or perceptual approval is rewritten. A C
    item may remain BLOCKED alongside a separate executable A/B discrepancy.
    """
    binding = verify_package(package)
    if binding is None:
        return []
    result = data.get('evidence_review', {})
    if set(result) != {'scope', 'perceptual_status', 'checks'} or result['scope'] != SCOPE or result['perceptual_status'] != 'HUMAN_REQUIRED':
        raise ValueError('evidence result must retain the scoped HUMAN_REQUIRED contract')
    rows = result['checks']
    expected = {x['id']: x for x in binding['checks']}
    if (not isinstance(rows, list) or any(not isinstance(x, dict) for x in rows) or
            len(rows) != len(expected) or {x.get('id') for x in rows} != set(expected)):
        raise ValueError('each declared evidence check is required exactly once')
    allowed = {binding[x + '_path']: binding[x + '_sha256'] for x in ('declaration', 'facts')}
    if binding['plan_sha256']:
        allowed[binding['plan_path']] = binding['plan_sha256']

    def evidence(refs, require_facts=False):
        if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs):
            raise ValueError('actual registered evidence references required')
        paths = []
        for ref in refs:
            path = ref.partition('#')[0]
            if path not in allowed or not Path(path).is_file() or _sha(path) != allowed[path]:
                raise ValueError('unregistered/changed evidence path')
            paths.append(path)
        if require_facts and binding['facts_path'] not in paths:
            raise ValueError('finding/check must cite the complete actual facts snapshot')

    states, entities = {}, {}
    duration = package.get('duration')
    if not _number(duration) or duration <= 0:
        raise ValueError('evidence review requires finite output duration')
    for row in rows:
        if set(row) != {'id', 'status', 'evidence', 'reason'} or not isinstance(row['reason'], str) or not row['reason'].strip():
            raise ValueError('invalid evidence result fields/reason')
        status, entity = _fact(expected[row['id']], binding, duration)
        if row['status'] != status:
            raise ValueError('evidence check status does not match actual authored facts')
        evidence(row['evidence'], require_facts=status != 'BLOCKED')
        states[row['id']], entities[row['id']] = status, entity
    actions, seen = [], set()
    for finding in data.get('findings', []):
        if finding.get('status') != 'OPEN' or finding.get('confidence') != 'observed' or finding.get('human_required') is not False:
            continue
        fid = finding.get('id')
        if fid in seen or fid not in expected or states[fid] != 'FAIL':
            raise ValueError('unrelated, duplicate or unevidenced automatic finding')
        seen.add(fid)
        check, entity = expected[fid], entities[fid]
        if not all(_number(finding.get(k)) for k in ('start', 'end')) or [finding['start'], finding['end']] != [entity['start'], entity['end']]:
            raise ValueError('finding range differs from its actual authored entity')
        evidence(finding.get('evidence'), require_facts=True)
        action = {'id': fid, 'kind': check['kind'], 'category': check['category'], 'entity_id': check['entity_id'],
                  'operation': 'replace_subtitle' if check['kind'] == 'caption_text' else 'retime_subtitle',
                  'before_range': [entity['start'], entity['end']],
                  'after_range': [entity['start'], entity['end']] if check['kind'] == 'caption_text' else [check['expected_start'], check['expected_end']],
                  'before_entity': copy.deepcopy(entity), 'plan_sha256': binding['plan_sha256'],
                  'declaration_sha256': binding['declaration_sha256'], 'evidence': list(finding['evidence'])}
        keys = ('expected_text',) if check['kind'] == 'caption_text' else ('expected_start', 'expected_end')
        action.update({key: check[key] for key in keys})
        actions.append(action)
    verdict = data.get('verdict')
    if verdict not in {'PASS', 'REVISE', 'BLOCKED'}:
        raise ValueError('unsupported scoped evidence verdict')
    if verdict != 'BLOCKED':
        if 'BLOCKED' in states.values():
            raise ValueError('a declared blocked check requires a BLOCKED scoped verdict')
        if verdict == 'PASS' and any(x != 'PASS' for x in states.values()):
            raise ValueError('scoped PASS requires every declared check to PASS')
        if verdict == 'REVISE' and not actions:
            raise ValueError('scoped REVISE requires an actual evidenced typed action')
    return actions


def instructions(package):
    """Agent-facing scoped contract; does not expose a Director recommendation."""
    binding = package.get('evidence_review')
    if not binding:
        return ''
    binding = reviewer_facts(package)
    return ('\n本任务显式启用 authored_caption_evidence v1。verdict 仅表示以下声明检查范围，'
            '全片观感与连续视听始终 HUMAN_REQUIRED；pending 中范围外的感知缺口必须保留，'
            '但不能据此覆盖已核实的 A/B 局部事实结论。读取文件、hash、解码和 Plan 元数据均不等于看过画面或听过声音。'
            '\nevidence_review 必须含 scope="authored_caption_evidence"、'
            'perceptual_status="HUMAN_REQUIRED" 和 checks；每个声明 id 恰好一次，'
            '每项写 id/status(PASS|FAIL|BLOCKED)/evidence/reason。'
            '证据引用使用下方当前版本字幕核对快照的绝对路径，可加 #locator。'
            '不要将 context.json 或 text-packets 载体路径放入 evidence。'
            '\n仅可比较 actual SUBTITLE 实体与已授权期望字段：caption_text 严格逐字相等，'
            'caption_time 严格比较有限 start/end；差异标 FAIL，完全一致标 PASS。'
            'C、visual_semantics、缺失或不适用事实均为 BLOCKED，不能用文本、测量或猜测补感知。'
            '声明内任一 BLOCKED 则 verdict=BLOCKED；所有声明检查 PASS 才可 verdict=PASS。'
            '只有确有 A/B 字幕事实差异且具体 OPEN/observed/human_required=false finding 时可 verdict=REVISE；'
            '不确定时主动 BLOCKED 保留。范围外 pending 不构成感知 PASS。'
            '\n可执行 finding.id 必须对应 FAIL check，start/end 必须精确等于 actual 实体区间，'
            'evidence 必须引用 facts 文件。不得要求未声明操作、改动其他实体、原声、叙事、视觉语义或来源。'
            '\n声明文件：' + binding['declaration_path'] +
            '\n仅含声明目标的字幕快照见 ' + binding['facts_path'] +
            '\n声明检查：' + json.dumps(binding['checks'], ensure_ascii=False, separators=(',', ':')) + '\n')


def _rebound_path(before, after, oldjob, newjob):
    if not isinstance(before, str) or not isinstance(after, str):
        return False
    old_path = Path(before)
    old_path = (oldjob / old_path).resolve() if not old_path.is_absolute() else old_path.resolve()
    new_path = Path(after)
    new_path = (newjob / new_path).resolve() if not new_path.is_absolute() else new_path.resolve()
    return old_path.is_relative_to(oldjob) and new_path == newjob / old_path.relative_to(oldjob)


def validate_plan_delta(diff, oldjob, newjob, report):
    """Enforce the actual Plan delta, rather than trusting a prose change list.

    For legacy reports this is a no-op. New opt-in reports are revalidated from
    their sealed package, including the source Plan and complete entity snapshot.
    """
    if 'evidence_review' not in report:
        return
    oldjob, newjob = Path(oldjob).resolve(), Path(newjob).resolve()
    package_path = report.get('package')
    if not package_path or not Path(package_path).is_file():
        raise ValueError('scoped revision requires its sealed original evidence package')
    package = _read(package_path)
    binding = verify_package(package)
    if not binding or Path(binding['plan_path']).resolve() != oldjob / 'MASTER_EDIT_PLAN.json':
        raise ValueError('scoped revision package is not bound to this original Job')
    actions = validate(report, package)
    if report.get('validated_evidence_actions') != actions:
        raise ValueError('sealed typed actions differ from validated authored evidence')
    oldplan, newplan = _read(oldjob / 'MASTER_EDIT_PLAN.json'), _read(newjob / 'MASTER_EDIT_PLAN.json')
    old_decl = _read(oldjob / 'job_manifest.json').get('evidence_review')
    new_decl = _read(newjob / 'job_manifest.json').get('evidence_review')
    if old_decl != new_decl or old_decl != _read(binding['declaration_path']):
        raise ValueError('revision cannot change its authored declaration')
    changes = diff.get('changes')
    if not isinstance(changes, list) or not changes:
        raise ValueError('scoped revision requires actual selected changes')
    by_id, selected = {x['id']: x for x in actions}, set()
    expected = copy.deepcopy(oldplan)
    for change in changes:
        if not isinstance(change, dict) or change.get('id') in selected or change.get('id') not in by_id:
            raise ValueError('revision contains duplicate or undeclared change ids')
        action = by_id[change['id']]
        if any(change.get(key) != action[key] for key in ('operation', 'before_range', 'after_range')):
            raise ValueError('revision operation/ranges exceed the validated typed action')
        selected.add(action['id'])
        entity = next((x for x in expected['entities'] if x['id'] == action['entity_id']), None)
        if entity != action['before_entity']:
            # A text and timing check may target the same entity. Both actions
            # still bind to its original snapshot, not to each other's mutation.
            original = next((x for x in oldplan['entities'] if x['id'] == action['entity_id']), None)
            if original != action['before_entity']:
                raise ValueError('typed action no longer matches its original entity')
        if action['kind'] == 'caption_text':
            entity['text'] = action['expected_text']
        elif action['kind'] == 'caption_time':
            entity.update(start=action['expected_start'], end=action['expected_end'])
        else:
            raise ValueError('unsupported scoped revision action')
    # The existing Patch API can increment the revision once per applied action;
    # import_plan may retain it. Other counters and provenance are not ignored.
    before_revision, after_revision = oldplan.get('patch_revision', 0), newplan.get('patch_revision', 0)
    if (type(before_revision) is not int or type(after_revision) is not int or
            not before_revision <= after_revision <= before_revision + len(selected)):
        raise ValueError('revision counter exceeds the bounded selected changes')
    if 'patch_revision' in newplan:
        expected['patch_revision'] = after_revision
    if oldplan.get('source') != newplan.get('source'):
        if oldplan.get('source_hash') != newplan.get('source_hash') or not _rebound_path(oldplan.get('source'), newplan.get('source'), oldjob, newjob):
            raise ValueError('source change is not an exact Job-relative path rebind')
        new_source = Path(newplan['source'])
        new_source = new_source if new_source.is_absolute() else newjob / new_source
        if not new_source.is_file() or _sha(new_source) != oldplan.get('source_hash'):
            raise ValueError('rebound source bytes differ from the original source hash')
        expected['source'] = newplan['source']
    old_mapping = oldplan.get('provenance', {}).get('mapping')
    new_mapping = newplan.get('provenance', {}).get('mapping')
    if old_mapping != new_mapping:
        if not _rebound_path(old_mapping, new_mapping, oldjob, newjob):
            raise ValueError('mapping change is not an exact Job-relative path rebind')
        expected['provenance']['mapping'] = new_mapping
    if oldplan.get('tracks')!=newplan.get('tracks'):
        from studio_assets import rebind_revision_audio
        mapping=newjob/'source_manifest.json'
        if not mapping.is_file():
            raise ValueError('audio track rebind requires target source mapping')
        rebind_revision_audio(expected,newjob,json.loads(mapping.read_text(encoding='utf-8-sig')))
    if oldplan.get('updated_at') != newplan.get('updated_at'):
        # Original video_workflow.apply_patch_to_plan owns this audit timestamp.
        # It is accepted only with the original patch journal binding the exact
        # current Plan hash and a selected literal subtitle operation.
        journal = newjob / 'PATCHES.jsonl'
        rows = [json.loads(line) for line in journal.read_text('utf-8').splitlines() if line.strip()] if journal.is_file() else []
        selected_text = [by_id[k] for k in selected if by_id[k]['kind'] == 'caption_text']
        current_hash = hashlib.sha256(json.dumps(newplan, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
        last = rows[-1] if rows else {}
        patch = last.get('patch', {})
        if (not selected_text or after_revision <= before_revision or last.get('at') != newplan.get('updated_at') or
                last.get('after') != current_hash or not any(patch == {'op':'replace_subtitle','subtitle_id':a['entity_id'],'text':a['expected_text']} for a in selected_text)):
            raise ValueError('unverified Patch audit timestamp')
        expected['updated_at'] = newplan['updated_at']
    if expected != newplan:
        raise ValueError('actual Plan delta contains undeclared entity or non-entity changes')
