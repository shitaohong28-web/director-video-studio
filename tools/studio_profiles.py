"""Versioned local profiles; the production engine remains the security authority."""
from __future__ import annotations
import argparse, copy, hashlib, json, os, re, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / 'profiles/profile.schema.json'
MODES = {'documentary', 'commercial', 'short-video', 'image-to-video', 'general'}
CORE = {
    'independent_reviewer': 'REQUIRED_NATIVE_SEALED_IDENTITY',
    'final_approval': 'EXACT_MEDIA_AND_PLAN_NATIVE_USER_APPROVAL',
    'media_policy': 'LOCAL_MEDIA_ONLY',
    'historical_final': 'READ_ONLY',
    'paid_generation': 'EXPLICIT_BOUNDED_AUTHORIZATION',
    'qa_claims': 'ONLY_ACTUAL_EVIDENCE',
    'max_revision_rounds': 2,
}

def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

def read(path):
    path = Path(path)
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError('PROFILE_TOO_LARGE: use indexed rule packs')
    return json.loads(path.read_text('utf-8-sig'))

def atomic(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.profile-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f, ensure_ascii=False, indent=2); f.write('\n')
        os.replace(name, path)
    finally:
        if os.path.exists(name): os.unlink(name)

def home():
    value = Path(os.environ.get('VIDEO_DIRECTOR_HOME') or (Path(os.environ.get('USERPROFILE') or Path.home()) / '.video-director')).expanduser().resolve()
    # Privacy cannot depend on .gitignore. Reject any checkout, including worktrees.
    for parent in [value, *value.parents]:
        if (parent / '.git').exists():
            raise ValueError('PRIVATE_HOME_INSIDE_GIT: choose a directory outside all checkouts')
    if value == ROOT or value.is_relative_to(ROOT):
        raise ValueError('PRIVATE_HOME_INSIDE_CORE')
    return value

def confined(base, relative):
    base = Path(base).resolve(); relative = Path(relative)
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError('PROFILE_PATH_ESCAPE')
    result = (base / relative).resolve()
    if not result.is_relative_to(base): raise ValueError('PROFILE_PATH_ESCAPE')
    return result

def validate(value, schema=None, where='$'):
    """Validate the shipped JSON Schema subset, failing on unknown profile fields."""
    schema = schema if schema is not None else read(SCHEMA)
    kind = schema.get('type')
    types = {'object': lambda: isinstance(value, dict), 'array': lambda: isinstance(value, list),
             'string': lambda: isinstance(value, str), 'integer': lambda: type(value) is int,
             'number': lambda: type(value) in (int, float), 'boolean': lambda: type(value) is bool}
    if kind and not types[kind](): raise ValueError(f'{where}: expected {kind}')
    if 'const' in schema and value != schema['const']: raise ValueError(f'{where}: unsupported version')
    if 'enum' in schema and value not in schema['enum']: raise ValueError(f'{where}: invalid choice')
    if isinstance(value, str):
        if len(value) > schema.get('maxLength', 8192): raise ValueError(f'{where}: too long')
        if 'pattern' in schema and not re.fullmatch(schema['pattern'], value): raise ValueError(f'{where}: invalid identifier')
    if type(value) in (int, float):
        import math
        if not math.isfinite(value) or value < schema.get('minimum', -1e100) or value > schema.get('maximum', 1e100): raise ValueError(f'{where}: out of range')
    if isinstance(value, dict):
        props = schema.get('properties', {})
        if set(schema.get('required', [])) - set(value): raise ValueError(f'{where}: missing required fields')
        for k, v in value.items():
            if k in props: validate(v, props[k], where + '.' + k)
            elif schema.get('additionalProperties') is False: raise ValueError(f'{where}: unknown or protected field {k}')
    if isinstance(value, list):
        if len(value) > schema.get('maxItems', 1000): raise ValueError(f'{where}: too many items')
        for i, item in enumerate(value): validate(item, schema.get('items', {}), f'{where}[{i}]')
    if where=='$' and isinstance(value,dict) and 'rule_index' in value:
        ids=[r['id'] for r in value['rule_index']]
        if len(set(ids))!=len(ids): raise ValueError('Duplicate rule ID')
        for r in value['rule_index']:
            relative=Path(r['path'])
            if relative.is_absolute() or '..' in relative.parts: raise ValueError('PROFILE_PATH_ESCAPE')
    return value

def profile_path(profile_id):
    if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', profile_id): raise ValueError('Invalid profile ID')
    return home() / 'profiles' / (profile_id + '.json')

def selected():
    settings = home() / 'settings.json'
    if not settings.exists(): return None
    data = read(settings)
    if set(data) != {'schema_version', 'active_profile'} or data['schema_version'] != 1: raise ValueError('Invalid local settings')
    return profile_path(data['active_profile'])

def resolve(project=None, task=None, profile=None):
    public = validate(read(ROOT / 'profiles/default.json'))
    path = Path(profile) if profile else selected()
    # An explicitly selected missing or corrupt profile is an error, never another user's fallback.
    user = validate(read(path)) if path else None
    layers = [('public-default', public)]
    if project: layers.append(('project', validate(read(project))))
    if user: layers.append(('user', user))
    if task: layers.append(('task', validate(task)))
    preferences = {}; provenance = {}
    for label, layer in layers:
        for key, value in layer.get('preferences', {}).items():
            preferences[key] = value; provenance[key] = label
    # Apply the same precedence to indexed rules. Keep the highest-priority
    # definition of a shared ID, followed by unique lower-priority rules.
    rules = {}; order = []
    for _, layer in reversed(layers):
        for item in layer.get('rule_index', []):
            if item['id'] not in rules:
                rules[item['id']] = copy.deepcopy(item); order.append(item['id'])
    return {'profile_id': user['profile_id'] if user else public['profile_id'],
            'version': user['version'] if user else public['version'],
            'profile_sha256': digest(user or public), 'preferences': preferences,
            'preference_sources': provenance, 'core': dict(CORE),
            'rule_index': [rules[rule_id] for rule_id in order],
            'profile_path': str(path) if path else str(ROOT / 'profiles/default.json')}

def context(mode='general', role='director', phase='startup', project=None, profile=None, rule_ids=None):
    if mode not in MODES or role not in {'director', 'reviewer'} or phase not in {'startup','research','edit','review','generate'}:
        raise ValueError('Unsupported context selection')
    value = resolve(project=project, profile=profile)
    index = [r for r in value.pop('rule_index') if mode in r['modes'] and role in r['roles']]
    # Startup sends references, never the whole private rule corpus.
    value['available_rule_count'] = len(index)
    value['rule_index'] = [{k: r[k] for k in ('id', 'sha256', 'domain')} for r in index]
    value['loaded_rules'] = []
    if phase != 'startup':
        eligible = [r for r in index if phase in r['phases'] and (not rule_ids or r['id'] in rule_ids)]
        if rule_ids and set(rule_ids) - {r['id'] for r in eligible}: raise ValueError('Unknown/inapplicable rule ID')
        # Bounded page; all remaining IDs stay available for targeted subsequent calls.
        size = 0; private_home=home()
        for item in eligible:
            if len(value['loaded_rules']) >= (20 if rule_ids else 8): break
            pack = confined(private_home, item['path'])
            b = pack.read_bytes()
            if hashlib.sha256(b).hexdigest() != item['sha256']: raise ValueError('PRIVATE_RULE_HASH_MISMATCH:' + item['id'])
            text = b.decode('utf-8-sig')
            if size + len(text) > 10000: break
            size += len(text)
            value['loaded_rules'].append({'id': item['id'], 'sha256': item['sha256'], 'text': text})
    # Full index is a local reference: prompt only gets compact counts and loaded IDs.
    index_hash = digest(value.pop('rule_index'))
    value.update(mode=mode, role=role, phase=phase, rule_index_sha256=index_hash,
                 precedence=['core','necessary-task','private-user','project','public-default'],
                 rules_are_preferences_not_engine_permissions=True)
    value['context_sha256'] = digest(value)
    return value

def record(job, **selection):
    folder = Path(job)
    m = read(folder / 'job_manifest.json')
    state_path = folder / 'STATE.json'
    state = read(state_path) if state_path.is_file() else {}
    if m.get('state') == 'FINALIZED' or state.get('final_master_frozen'):
        raise ValueError('FINALIZED_PROFILE_READ_ONLY')
    value = context(**selection)
    target = folder / 'profile-contexts' / (value['context_sha256'] + '.json')
    if not target.exists(): atomic(target, value)
    return {'path': str(target), 'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'profile_id': value['profile_id'], 'version': value['version'],
            'profile_sha256': value['profile_sha256'], 'rule_ids': [r['id'] for r in value['loaded_rules']],
            'rule_index_sha256': value['rule_index_sha256']}

def rule_index(mode='general', role='director', domain=None, offset=0, limit=20, project=None):
    if mode not in MODES or role not in {'director','reviewer'} or not 1<=limit<=40 or offset<0:
        raise ValueError('Invalid bounded index query')
    rows=[r for r in resolve(project=project)['rule_index'] if mode in r['modes'] and role in r['roles'] and (not domain or r['domain']==domain)]
    return {'total':len(rows),'offset':offset,'next_offset':offset+limit if offset+limit<len(rows) else None,
            'rules':rows[offset:offset+limit]}

def install(source, activate=False):
    data = validate(read(source)); target = profile_path(data['profile_id'])
    if target.exists():
        old = validate(read(target)); backup = target.parent / 'revisions' / (data['profile_id'] + '-' + digest(old) + '.json')
        if not backup.exists(): atomic(backup, old)
    atomic(target, data)
    if activate: atomic(home() / 'settings.json', {'schema_version':1, 'active_profile':data['profile_id']})
    return {'path':str(target), 'sha256':digest(data)}

def migrate(source, out):
    old = read(source)
    if old.get('schema_version') != 1: raise ValueError('Only explicit v1 migration supported')
    value = {**old, 'schema_version':2}; value.setdefault('rule_index', [])
    validate(value)
    if Path(out).exists(): raise ValueError('Migration output exists; preserve original')
    atomic(out, value); return {'path':str(out),'original_unchanged':True}

def main():
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest='cmd',required=True)
    q=sub.add_parser('context'); q.add_argument('--mode',default='general'); q.add_argument('--role',default='director'); q.add_argument('--phase',default='startup'); q.add_argument('--project'); q.add_argument('--profile'); q.add_argument('--job'); q.add_argument('--rule-id',action='append')
    q=sub.add_parser('install'); q.add_argument('file'); q.add_argument('--activate',action='store_true')
    q=sub.add_parser('validate'); q.add_argument('file')
    q=sub.add_parser('index'); q.add_argument('--mode',default='general'); q.add_argument('--role',default='director'); q.add_argument('--domain'); q.add_argument('--offset',type=int,default=0); q.add_argument('--limit',type=int,default=20); q.add_argument('--project')
    q=sub.add_parser('migrate'); q.add_argument('file'); q.add_argument('--out',required=True)
    q=sub.add_parser('rollback'); q.add_argument('revision'); q.add_argument('--activate',action='store_true')
    a=p.parse_args()
    if a.cmd=='context':
        kw={k:getattr(a,k) for k in ('mode','role','phase','project','profile')};kw['rule_ids']=a.rule_id
        value=record(a.job,**kw) if a.job else context(**kw)
    elif a.cmd=='index':
        value=rule_index(a.mode,a.role,a.domain,a.offset,a.limit,a.project)
    elif a.cmd in {'install','rollback'}: value=install(a.file if a.cmd=='install' else a.revision,a.activate)
    elif a.cmd=='migrate': value=migrate(a.file,a.out)
    else: validate(read(a.file));value={'status':'VALID'}
    print(json.dumps(value,ensure_ascii=False,separators=(',',':')))

if __name__=='__main__':
    try:main()
    except (ValueError,OSError) as e: raise SystemExit('PROFILE_ERROR: '+str(e))
