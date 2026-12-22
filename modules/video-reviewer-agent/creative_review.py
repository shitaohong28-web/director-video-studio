"""Versioned documentary review contract; validation never performs a review."""
from __future__ import annotations
import copy
import hashlib
import json
import importlib.util
import sys
from pathlib import Path
from media import digest, read, sha, write

DIMENSIONS = (
    'story', 'authenticity', 'emotion', 'pacing', 'shot_function',
    'broll_semantics', 'visual_consistency', 'music_voice',
    'subtitle_comfort', 'audience_understanding',
)
RUBRIC = {
    'creative_contract_version': 3,
    'dimensions': {
        'story': '人物目标、选择、变化及论证链是否由当前内容支持；开场承诺与结尾是否相称。',
        'authenticity': '原话、限定语、时序、因果、人物反应和素材身份是否保持真实。',
        'emotion': '情绪是否来自实际表达和反应，保留有意义的停顿，避免编造心理或强加情绪。',
        'pacing': '按信息、思想和反应的发展评价节奏，不能用切换频率、VAD或静音代替感知。',
        'shot_function': '镜头是否承担可说明的叙事、信息、人物或情绪功能，剪口是否损害原表达。',
        'broll_semantics': '补充画面与当下语义、人物和时序是否匹配，是否误导或暗示无证因果。',
        'visual_consistency': '画面、主体、色彩、构图及段落衔接是否连贯且符合当前内容。',
        'music_voice': '音乐、原声、旁白及留白是否帮助理解，是否遮盖人物或制造虚假解决感。',
        'subtitle_comfort': '字幕可读、阅读负荷、断句与同步是否舒适；指标不能代替连续阅读体验。',
        'audience_understanding': '观众能否辨明人物、时间、关系、关键选择和仍未确定的事实。',
    },
    'evidence_rule': '逐维写实际范围、证据定位、证据类型和限制；测量/文本/参考不等于可靠感知。没有可靠感知不得PASS。',
    'independence_rule': '初评只看准入文字和rubric，不看Director方案、自评或参考方法；初评封存后才核查来源并按问题选择参考。',
    'protection_rule': '发现沿用FINDING；每条必须写证据、影响、修改、保护及真实性和验收；另列有据保护条目。无真实问题不硬编。',
}


def rubric_sha256():
    return hashlib.sha256((json.dumps(RUBRIC, ensure_ascii=False, indent=2)+'\n').encode('utf-8')).hexdigest()


def reference_catalogs():
    from intelligence import PUBLIC_LIBRARY, LIBRARY
    catalogs = {}
    for library in (PUBLIC_LIBRARY, LIBRARY):
        for name in ('references.json', 'techniques.json'):
            path = (Path(library)/name).resolve()
            if path.is_file(): catalogs[str(path)] = sha(path)
    return catalogs


def creative_binding(job, review_type='DOCUMENTARY_REVIEW'):
    """Only an explicitly opted-in documentary gets V3; incomplete opt-in blocks."""
    if not job or review_type != 'DOCUMENTARY_REVIEW':
        return None
    job = Path(job).resolve()
    manifest = read(job/'job_manifest.json')
    if manifest.get('creative_contract_version') != 3:
        return None
    contract = job/'CREATIVE_CONTRACT.json'
    binding = manifest.get('cinematic_intelligence', {})
    declared = Path(binding.get('contract_path', ''))
    declared = declared if declared.is_absolute() else job/declared
    if (not contract.is_file() or declared.resolve() != contract or
            binding.get('contract_sha256') != sha(contract)):
        raise ValueError('CREATIVE_CONTRACT_UNVERIFIED: current V3 documentary needs its hash-bound CREATIVE_CONTRACT.json')
    # Keep the Director's directory off Reviewer/media dependency search paths.
    name = '_reviewer_director_cinematic_contract'
    if name not in sys.modules:
        path = Path(__file__).resolve().parents[1]/'video-director-agent/cinematic.py'
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
    if binding.get('plan_creative_sha256') != sys.modules[name].plan_fingerprint(read(job/'MASTER_EDIT_PLAN.json')):
        raise ValueError('CREATIVE_PLAN_CHANGED: preserve old review and prepare a new creative contract')
    return {'creative_contract_version': 3, 'creative_contract_sha256': sha(contract),
            'creative_rubric_sha256': rubric_sha256(), 'creative_reference_catalogs_sha256': digest(reference_catalogs())}


def result_schema(base, package):
    schema = copy.deepcopy(base)
    if package.get('creative_review', {}).get('creative_contract_version') != 3:
        return schema
    def obj(props):
        return {'type': 'object', 'properties': props, 'required': list(props), 'additionalProperties': False}
    def arr(item): return {'type': 'array', 'items': item}
    def enum(values): return {'type': 'string', 'enum': list(values)}
    string = {'type': 'string'}
    number = {'type': 'number'}
    dimension = obj({
        'dimension': enum(DIMENSIONS),
        'status': enum(('PASS', 'REVISE', 'HUMAN_REQUIRED', 'NOT_APPLICABLE')),
        'coverage': enum(('FULL', 'PARTIAL', 'UNVERIFIED', 'NOT_APPLICABLE')),
        'ranges': arr(obj({'start': number, 'end': number})),
        'evidence': arr(obj({'artifact': string, 'locator': string,
                             'basis': enum(('text_inference', 'local_measurement', 'reliable_perception', 'reference_inspiration'))})),
        'assessment': string, 'limitations': arr(string),
    })
    schema['properties']['creative_review'] = obj({
        'creative_contract_version': {'type': 'number', 'enum': [3]},
        'creative_rubric_sha256': string, 'dimensions': arr(dimension),
    })
    schema['required'].append('creative_review')
    return schema


def prepare_package(package, job, out, review_type='DOCUMENTARY_REVIEW'):
    """Create a distinct immutable package, never relabel an existing report/package."""
    binding = creative_binding(job, review_type)
    if not binding:
        return Path(package)
    source = read(package)
    if source.get('creative_review'):
        verify_package(source)
        if {k: source['creative_review'].get(k) for k in binding} != binding:
            raise ValueError('sealed creative package changed; use a new review revision')
        return Path(package)
    out = Path(out).resolve()
    if out.is_relative_to(Path(job).resolve()):
        raise ValueError('creative review package must be outside Director production')
    target = out/'package.json'
    if target.exists():
        old = read(target)
        verify_package(old)
        if (old.get('creative_review', {}).get('base_package_sha256') != sha(package) or
                {k: old['creative_review'].get(k) for k in binding} != binding):
            raise ValueError('sealed creative package changed; use a new review revision')
        return target
    contract = out/'CREATIVE_CONTRACT.json'
    rubric = out/'creative-rubric.json'
    # Preserve exact contract bytes; writing JSON again would change the dependency hash.
    contract.parent.mkdir(parents=True, exist_ok=True)
    contract.write_bytes((Path(job)/'CREATIVE_CONTRACT.json').read_bytes())
    # Fixed UTF-8 bytes keep the rubric dependency identical on Windows and POSIX.
    rubric.write_bytes((json.dumps(RUBRIC, ensure_ascii=False, indent=2)+'\n').encode('utf-8'))
    source['base_evidence'] = source.get('base_evidence', str(Path(package).resolve().parent))
    source['creative_review'] = {**binding, 'contract_path': str(contract), 'rubric_path': str(rubric),
                                 'base_package_path': str(Path(package).resolve()), 'base_package_sha256': sha(package)}
    source['artifact_hashes'] = {**source['artifact_hashes'], str(contract): sha(contract), str(rubric): sha(rubric),
                                 str(Path(package).resolve()): sha(package)}
    # Freeze catalog provenance without exposing its contents to blind initial review.
    # Later targeted select output can cite these text catalogs as inspiration only.
    catalogs = reference_catalogs()
    if digest(catalogs) != binding['creative_reference_catalogs_sha256']:
        raise ValueError('creative reference catalog changed while preparing review')
    source['creative_review']['reference_catalogs'] = catalogs
    source['artifact_hashes'].update(catalogs)
    write(target, source)
    return target


def verify_package(package):
    binding = package.get('creative_review', {})
    if binding.get('creative_contract_version') != 3:
        return
    for field, hash_field in (('contract_path', 'creative_contract_sha256'), ('rubric_path', 'creative_rubric_sha256')):
        path = binding.get(field, '')
        if (not Path(path).is_file() or sha(path) != binding.get(hash_field) or
                package.get('artifact_hashes', {}).get(path) != binding.get(hash_field)):
            raise ValueError('CREATIVE_EVIDENCE_CHANGED: '+field)
    if binding['creative_rubric_sha256'] != rubric_sha256() or read(binding['rubric_path']) != RUBRIC:
        raise ValueError('creative rubric version changed; preserve old report and create a new review revision')
    for path, expected in binding.get('reference_catalogs', {}).items():
        if not Path(path).is_file() or sha(path) != expected or package['artifact_hashes'].get(path) != expected:
            raise ValueError('creative reference catalog changed; use a new review revision')
    if digest(binding.get('reference_catalogs', {})) != binding.get('creative_reference_catalogs_sha256'):
        raise ValueError('creative reference catalog hash mismatch')


def validate_creative(data, package, package_path=None, phase=None):
    """Check coverage/provenance, never manufacture an aesthetic judgement."""
    binding = package.get('creative_review', {})
    if binding.get('creative_contract_version') != 3:
        return
    verify_package(package)
    creative = data['creative_review']
    if creative['creative_rubric_sha256'] != binding['creative_rubric_sha256']:
        raise ValueError('creative result rubric hash mismatch')
    rows = creative['dimensions']
    if len(rows) != len(DIMENSIONS) or {r['dimension'] for r in rows} != set(DIMENSIONS):
        raise ValueError('creative review requires each of ten dimensions exactly once')
    allowed = dict(package['artifact_hashes'])
    initial_packet = None
    knowledge_path = None
    if package_path:
        for packet_phase in ('independent', 'source_check'):
            packet = Path(package_path).parent/'text-packets'/f'{packet_phase}.text.json'
            if packet.is_file():
                text = read(packet)
                if (text.get('provenance', {}).get('package_sha256') != sha(package_path) or
                        text.get('media_sha256') != package['identity']['media_sha256']):
                    raise ValueError('creative text evidence/package mismatch')
                allowed[str(packet.resolve())] = sha(packet)
                if phase == 'independent' and packet.name == 'independent.text.json':
                    initial_packet = str(packet.resolve())
        knowledge=Path(package_path).parent/'text-packets/source_check.knowledge.json'
        if phase!='independent' and knowledge.is_file():
            value=read(knowledge)
            if (value.get('package_sha256')!=sha(package_path) or value.get('media_sha256')!=package['identity']['media_sha256'] or
                value.get('evidence_kind')!='reference_inspiration_only'):raise ValueError('knowledge packet provenance mismatch')
            knowledge_path=str(knowledge.resolve());allowed[knowledge_path]=sha(knowledge)
    if phase == 'independent':
        # The source package contains later evidence too; registration alone is not initial admission.
        allowed = {initial_packet: allowed[initial_packet]} if initial_packet else {}
    blocked = False
    revised = False
    for row in rows:
        if not row['assessment'].strip() or not row['limitations'] or any(not x.strip() for x in row['limitations']):
            raise ValueError('creative assessment and explicit limitations required')
        if not row['ranges'] or any(not 0 <= r['start'] < r['end'] <= package['duration']+.05 for r in row['ranges']):
            raise ValueError('creative dimension time outside output')
        if not row['evidence']:
            raise ValueError('creative dimension needs nonempty evidence, including evidence of a capability gap')
        for evidence in row['evidence']:
            path = evidence['artifact']
            if not evidence['locator'].strip() or path not in allowed or not Path(path).is_file() or sha(path) != allowed[path]:
                raise ValueError('creative evidence must locate an unchanged registered artifact')
            if path in binding.get('reference_catalogs', {}) and evidence['basis'] != 'reference_inspiration':
                raise ValueError('reference catalog is inspiration, never current film observation or measurement')
            if path==knowledge_path and evidence['basis']!='reference_inspiration':raise ValueError('knowledge is reference inspiration, never observation')
            if evidence['basis'] == 'reliable_perception':
                # Existing metrics, ASR, VLM candidates and references cannot be promoted to perception by a label.
                if (package.get('codex_text_only') or not package['capabilities'].get('continuous_audiovisual_perception') or
                        path not in package.get('reliable_perception_artifacts', [])):
                    raise ValueError('measurement/text cannot masquerade as reliable creative perception')
                observation = read(path)
                if (observation.get('evidence_kind') != 'continuous_audiovisual_observation' or
                        observation.get('media_sha256') != package['identity']['media_sha256'] or
                        observation.get('dimension') != row['dimension'] or
                        observation.get('status') != 'VERIFIED' or not observation.get('observation') or
                        observation.get('ranges') != row['ranges']):
                    raise ValueError('reliable perception needs an actual matching observation, never a metric or reference')
        status, coverage = row['status'], row['coverage']
        if (status == 'NOT_APPLICABLE') != (coverage == 'NOT_APPLICABLE'):
            raise ValueError('not-applicable creative dimension needs matching coverage and a reason')
        if status == 'NOT_APPLICABLE' and row['dimension'] not in {'broll_semantics', 'subtitle_comfort'}:
            raise ValueError('core documentary creative dimensions cannot be skipped as not applicable')
        if coverage == 'FULL':
            end = 0
            for span in sorted(row['ranges'], key=lambda r: r['start']):
                if span['start'] > end+.05:
                    raise ValueError('FULL creative coverage has an uncovered range')
                end = max(end, span['end'])
            if abs(end-package['duration']) > .05:
                raise ValueError('FULL creative coverage must include the whole output')
        if status == 'PASS' and (coverage != 'FULL' or not any(e['basis'] == 'reliable_perception' for e in row['evidence'])):
            raise ValueError('creative PASS requires full coverage and reliable perception; retain HUMAN_REQUIRED')
        if coverage in {'PARTIAL', 'UNVERIFIED'} and status != 'HUMAN_REQUIRED':
            raise ValueError('incomplete creative perception requires HUMAN_REQUIRED')
        blocked |= status == 'HUMAN_REQUIRED'
        revised |= status == 'REVISE'
    if not data['preservation_notes']:
        raise ValueError('V3 requires evidenced preservation notes; protect actual details without inventing merit')
    for finding in data['findings']+data['preservation_notes']:
        if any(not finding[k].strip() for k in ('id', 'title', 'observation', 'impact', 'rationale', 'expected_experience',
                                                'side_effects', 'keep', 'change', 'authenticity', 'verification')) or any(not x.strip() for x in finding['evidence']):
            raise ValueError('V3 finding requires nonblank evidence, impact, advice and protection')
        if phase == 'independent' and not any(initial_packet and initial_packet in e for e in finding['evidence']):
            raise ValueError('blind initial finding must cite admitted initial text, not Director judgement or later references')
    if blocked:
        missing='HUMAN_REQUIRED: V3 creative dimensions retain unverified perception; see per-dimension ranges and limitations'
        if missing not in data['pending']: data['pending'].append(missing)
        data['verdict'] = 'BLOCKED'
    elif revised and data['verdict'] == 'PASS':
        data['verdict'] = 'REVISE'


def phase_prompt(package, phase):
    verify_package(package)
    binding = package['creative_review']
    common = f'''\nV3创意审核：读取十维rubric {binding['rubric_path']}（SHA256 {binding['creative_rubric_sha256']}）。
creative_review必须恰好覆盖 {', '.join(DIMENSIONS)}，每维写status、coverage、实际输出ranges、artifact/locator/basis证据、assessment及limitations。
准入文字/本地指标只能标text_inference/local_measurement；参考只标reference_inspiration。没有完整可靠感知的维度使用HUMAN_REQUIRED，不能用测量、字幕摘要或参考取得PASS。PARTIAL/UNVERIFIED必须HUMAN_REQUIRED。
证据artifact只能引用package已登记且实际准入读取的文字文件；原始媒体禁读。新发现与保护条目都沿用FINDING，必须有实际时间、证据、影响、建议、keep保护、真实性及验收。至少一个有据保护条目，推断须标inferred/candidate，不硬编优点或缺点。'''
    if phase == 'independent':
        return (common+'\n初评仅使用本次 text-packet、rubric、结果 schema 和本用户 Reviewer 规则。禁止读取 package、Director 方案、自评、director-intelligence.md、历史报告或参考方法。'
                '每一条 findings 和 preservation_notes 的 evidence 数组中，至少一条字符串须逐字包含本轮 independent.text.json 的绝对路径和实际定位。'
                '可以沿用本轮文字证据的完整 artifact 路径。先封存初评，再开放来源核查。')
    return common+f'''\n初评已封存，现在才准入创作方案 {binding['contract_path']}（SHA256 {binding['creative_contract_sha256']}）。方案仅是声明的意图，不能充当成片实现的证据或替代你的独立判断。
先核查来源和初评，再针对明确问题用intelligence.select选择匹配参考，遵守适用条件与反例；不批量读库、不把通用方法当私人偏好、不机械模仿。
本阶段允许运行现有纯文字检索入口：python "{Path(__file__).resolve().parent/'intelligence.py'}" select --tags 实际问题标签。仅准入其匹配参考文字；不读取实现源码、不运行blueprint或新媒体分析。
可引用的封存参考目录及SHA256：{json.dumps(binding.get('reference_catalogs', {}), ensure_ascii=False)}。引用时artifact为该目录JSON的完整路径，locator注明匹配reference/technique id及来源，basis只能为reference_inspiration；不能证明当前影片实际效果。'''
