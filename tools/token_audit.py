"""Read native Codex usage records, never estimate tokens from text length."""
import argparse
import hashlib
import json
from pathlib import Path

FIELDS = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
          'output_tokens', 'reasoning_output_tokens', 'total_tokens')

def collect(path, start=None, end=None):
    path = Path(path).resolve(strict=True)
    records = {}
    model = 'UNKNOWN'
    thread = 'UNKNOWN'
    outputs = {}
    snapshot = path.read_bytes()
    for line in snapshot.decode('utf-8').splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        stamp = row.get('timestamp', '')
        payload = row.get('payload', {})
        if not isinstance(payload, dict):
            continue
        if row.get('type') == 'session_meta':
            thread = payload.get('id', thread)
        if row.get('type') == 'turn_context':
            model = payload.get('model', model)
        if (start and stamp < start) or (end and stamp >= end):
            continue
        if row.get('type') == 'token_usage_record':
            key = (payload.get('thread_id', thread), payload.get('response_id'))
            if not key[1]:
                raise ValueError('Native usage has no response_id; cannot safely deduplicate')
            usage = payload.get('usage', {})
            if any(type(usage.get(k)) is not int or usage[k] < 0 for k in FIELDS):
                raise ValueError('Incomplete or invalid native usage record')
            if (usage['cached_input_tokens'] > usage['input_tokens'] or
                usage['reasoning_output_tokens'] > usage['output_tokens'] or
                usage['total_tokens'] != usage['input_tokens'] + usage['output_tokens']):
                raise ValueError('Inconsistent native token accounting')
            item = {'timestamp': stamp, 'thread_id': key[0],
                    'turn_id': payload.get('turn_id', 'UNKNOWN'), 'response_id': key[1],
                    'model': model, 'usage': usage}
            if key in records and records[key]['usage'] != usage:
                raise ValueError('Conflicting usage for same native response')
            records[key] = item
        if row.get('type') == 'response_item' and payload.get('type') in {'function_call_output', 'custom_tool_call_output'}:
            value = payload.get('output', '')
            raw = (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)).encode('utf-8')
            digest = hashlib.sha256(raw).hexdigest()
            old = outputs.setdefault(digest, {'bytes': len(raw), 'count': 0})
            old['count'] += 1
    totals = {key: sum(row['usage'][key] for row in records.values()) for key in FIELDS}
    return {'schema_version': 1, 'source': str(path),
            'source_sha256': hashlib.sha256(snapshot).hexdigest(),
            'window': {'start_inclusive': start, 'end_exclusive': end},
            'status': 'NATIVE_USAGE_AVAILABLE' if records else 'UNKNOWN',
            'tokens': totals if records else {key: 'UNKNOWN' for key in FIELDS},
            'uncached_input_tokens': totals['input_tokens'] - totals['cached_input_tokens'] if records else 'UNKNOWN',
            'model_responses': len(records), 'agent_threads': sorted({row['thread_id'] for row in records.values()}),
            'turns': sorted({row['turn_id'] for row in records.values()}),
            'exact_repeated_tool_output_bytes': sum(v['bytes'] * (v['count'] - 1) for v in outputs.values()),
            'scope': 'Sum of deduplicated native token_usage_record. Cached input is a subset of input; reasoning output is a subset of output. Tool bytes are not billed tokens. Subscription cost and quota conversion UNKNOWN.',
            'usd_billed': 'UNKNOWN', 'records': list(records.values())}

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--session', action='append', required=True)
    p.add_argument('--start'); p.add_argument('--end'); p.add_argument('--out', required=True)
    a = p.parse_args()
    rows = [collect(path, a.start, a.end) for path in a.session]
    keys = [(r['thread_id'], r['response_id']) for item in rows for r in item['records']]
    if len(keys) != len(set(keys)):
        raise ValueError('Same native response occurs in multiple supplied sessions; supply one source per thread')
    report = {'sessions': rows, 'measured_native_token_subtotal': {key: sum(x['tokens'][key] for x in rows if x['status'] == 'NATIVE_USAGE_AVAILABLE') for key in FIELDS},
              'unknown_session_count': sum(x['status'] == 'UNKNOWN' for x in rows), 'dollar_bill': 'UNKNOWN'}
    report['total_native_tokens'] = report['measured_native_token_subtotal'] if not report['unknown_session_count'] else 'UNKNOWN'
    dest = Path(a.out); dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'status': 'SAVED', 'report': str(dest), 'sessions': len(rows),
                      'tokens': report['total_native_tokens'], 'unknown_sessions': report['unknown_session_count']}))

if __name__ == '__main__':
    main()
