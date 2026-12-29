"""Historical delivery metadata, including missing-media completion evidence."""
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def index_path():
    home = Path(os.environ.get('VIDEO_DIRECTOR_HOME', Path.home() / '.video-director'))
    return Path(os.environ.get('VIDEO_DIRECTOR_WORK_INDEX', home / 'works_index.json'))


def legacy_output_roots(config=None):
    if os.environ.get('VIDEO_DIRECTOR_HISTORY_ROOTS') is not None or (config or {}).get('include_legacy_outputs') is False:
        homes = [Path(p) for p in (config or {}).get('legacy_output_roots', [])]
    else:
        homes = [Path.home() / 'Documents/Codex']
        homes += [Path(p) for p in (config or {}).get('legacy_output_roots', [])]
    roots = []
    for home in homes:
        if home.name.casefold() == 'outputs' and home.is_dir():
            roots.append(home)
        elif home.is_dir():
            roots.extend(p for p in home.glob('*/*/outputs') if p.is_dir())
    return list(dict.fromkeys(p.absolute() for p in roots))


def load_records(path=None):
    p = index_path() if path is None else Path(path)
    if not p.is_file():
        return []
    data = json.loads(p.read_text(encoding='utf-8-sig'))
    if data.get('schema_version') != 1 or not isinstance(data.get('works'), list):
        raise ValueError('WORK_INDEX_INVALID: ' + str(p))
    return data['works']


def merge_records(cached, live):
    records = {str(Path(r['path']).resolve()).casefold(): dict(r) for r in cached}
    for current in live:
        key = str(Path(current['path']).resolve()).casefold()
        old = records.get(key, {})
        combined = {**old, **current}
        for name in ('source_urls', 'source_hashes', 'final_media_hashes', 'evidence', 'deliveries', 'topics'):
            combined[name] = list(dict.fromkeys(old.get(name, []) + current.get(name, [])))
        before, after = old.get('identity_text', ''), current.get('identity_text', '')
        combined['identity_text'] = before if after in before else after if before in after else before + '\n' + after
        if old.get('status') == 'COMPLETED':
            combined['status'] = 'COMPLETED'
        proofs = old.get('delivery_proofs', []) + current.get('delivery_proofs', [])
        combined['delivery_proofs'] = list({(p['path'], p['report_sha256']): p for p in proofs}.values())
        combined['completion_metadata'] = list({(p['path'], p['sha256']): p for p in old.get('completion_metadata', []) + current.get('completion_metadata', [])}.values())
        records[key] = combined
    unique = []
    for record in records.values():
        hashes = set(record.get('final_media_hashes', []))
        same = next((r for r in unique if r['status'] == record['status'] == 'COMPLETED' and hashes.intersection(r.get('final_media_hashes', []))), None)
        if same is None:
            record.setdefault('locations', [record['path']]); unique.append(record)
            continue
        for name in ('source_urls', 'source_hashes', 'final_media_hashes', 'evidence', 'deliveries', 'topics'):
            same[name] = list(dict.fromkeys(same.get(name, []) + record.get(name, [])))
        same['locations'] = list(dict.fromkeys(same.get('locations', [same['path']]) + record.get('locations', [record['path']])))
        same['delivery_proofs'] = list({(p['path'], p['report_sha256']): p for p in same.get('delivery_proofs', []) + record.get('delivery_proofs', [])}.values())
        same['completion_metadata'] = list({(p['path'], p['sha256']): p for p in same.get('completion_metadata', []) + record.get('completion_metadata', [])}.values())
        if record['identity_text'] not in same['identity_text']:
            same['identity_text'] += '\n' + record['identity_text']
    return unique


def save_index(records, coverage, *, target=None):
    """An explicit refresh updates this sole metadata index, never production state."""
    path = index_path() if target is None else Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {'schema_version': 1, 'updated_at': datetime.now(timezone.utc).isoformat(),
            'coverage': coverage, 'works': merge_records(load_records(path), records),
            'policy': 'A historical FINAL delivery record remains production evidence even if its media disappears. No licensing or perceptual approval is inferred.'}
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, suffix='.tmp', delete=False) as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        temporary = Path(f.name)
    os.replace(temporary, path)
    return data


def delivery_reports(folder):
    files = []
    for sub in ('', 'reports', 'release_package'):
        directory = folder / sub
        if not directory.is_dir():
            continue
        for p in directory.iterdir():
            if (p.is_file() and p.suffix.casefold() in {'.md', '.json'}
                    and ('final' in p.name.casefold() or 'release_package' in p.name.casefold())
                    and p.stat().st_size <= 1024 * 1024):
                files.append(p)
    return list(dict.fromkeys(p.resolve() for p in files))


def delivery_metadata(folder):
    proofs = []
    for path in delivery_reports(folder):
        raw = path.read_bytes()
        text = raw.decode('utf-8-sig')
        if not re.search(r'\.mp4|H\.?264|视频|subtitle|frame rate|video codec', text, re.I):
            continue
        clean = text.replace('**', '').replace('`', '')
        header = next((s[2:].strip() for s in clean.splitlines() if s.startswith('# ')), '')
        pending = bool(re.search(r'NEEDS_REQUIRED_HUMAN_CONFIRMATION|尚未创建|尚未生成|FINAL\s*(?:MASTER)?\s*=\s*(?:NO|FAIL)', clean[:1500], re.I))
        final_pass = bool(re.search(r'FINAL\s*(?:MASTER|QA)?\s*(?:=|:|\|)\s*PASS|Final status:\s*PASS|FINAL QA PASS', clean, re.I))
        frozen = bool(re.search(r'PROJECT\s*(?:STATUS)?\s*(?:=|:|\|)\s*FREEZE|FINAL\s*(?:MASTER)?\s*FREEZE\s*(?:=|:|\|)\s*YES|FINAL FREEZE = YES|SELECTED AND FROZEN', clean, re.I))
        final_hashes = []
        lines = clean.splitlines()
        for i, line in enumerate(lines):
            if re.search(r'plan|audio stream|AAC stream|opening|decoded|packet|source master|原片|音轨', line, re.I):
                continue
            if re.search(r'SHA.?256', line, re.I):
                found = re.findall(r'\b[a-fA-F0-9]{64}\b', line)
                if not found:
                    found = re.findall(r'\b[a-fA-F0-9]{64}\b', '\n'.join(lines[i+1:i+4]))[:1]
                final_hashes += found
        human_pass = bool(re.search(r'Human approval:\s*PASS|HUMAN REVIEW\s*(?:=|:|\|)\s*PASS', clean, re.I))
        complete = (final_pass or human_pass) and frozen and bool(final_hashes) and not pending
        # A QA filename or a technical final_gate alone is not a human Final freeze.
        if not complete and not pending and re.search(r'BYTE.IDENTICAL FREEZE', header, re.I) and re.search(r'用户明确|用户最终选择', clean) and final_hashes:
            complete = True
        mentioned = re.findall(r'`([^`\r\n]+\.mp4)`', text, re.I)
        mentioned += re.findall(r'\b(?:FINAL_MASTER|[A-Za-z0-9_]*FULL_MASTER)\.mp4\b', text)
        if path.suffix.casefold() == '.json':
            value = json.loads(text)
            if isinstance(value, dict):
                mentioned += [value[k] for k in ('final_file', 'final_master', 'review_master') if isinstance(value.get(k), str)]
        artifacts = []
        for raw_path in dict.fromkeys(mentioned):
            if raw_path.startswith(('http:', 'https:')):
                continue
            p = Path(raw_path)
            if not p.is_absolute():
                outputs = next((a for a in path.parents if a.name.casefold() == 'outputs'), None)
                p = outputs / Path(*p.parts[1:]) if outputs and p.parts[0].casefold() == 'outputs' else path.parent / p
            p = p.resolve()
            if not p.is_file():
                nearby = [folder / p.name, folder / 'media' / p.name, folder / 'output' / p.name,
                          path.parent / p.name, path.parent.parent / 'output' / p.name]
                p = next((candidate.resolve() for candidate in nearby if candidate.is_file()), p)
            artifacts.append({'path': str(p), 'exists': p.is_file(), 'bytes': p.stat().st_size if p.is_file() else None})
        proofs.append({'path': str(path), 'report_sha256': hashlib.sha256(raw).hexdigest(),
                       'title': header, 'completion_recorded': complete, 'pending_final_gate': pending,
                       'artifacts': artifacts,
                       'recorded_media_sha256': list(dict.fromkeys(h.lower() for h in final_hashes)),
                       'status_lines': [s.strip() for s in clean.splitlines() if re.search(r'FINAL.*(?:PASS|FAIL|NO|YES)|HUMAN REVIEW|PROJECT.*FREEZE|SELECTED AND FROZEN', s, re.I)][:12]})
    return proofs
