"""Exercise local Director tools and check session receipts. No client config execution."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
import re
import subprocess

import studio_agent as bridge


class CheckFailed(ValueError):
    """Only fixed diagnostic codes leave the checker."""


HINTS = {
    'claude-code': 'claude-code', 'gemini-cli-mcp-client': 'gemini',
    'visual studio code': 'vscode', 'vscode': 'vscode', 'antigravity': 'antigravity',
    'codex-mcp-client': 'codex', 'director-gemini-sdk-check': 'gemini-sdk-check',
    'director-local-check': 'local-mcp-check', 'director-desktop': 'director-desktop',
}
MCP_CLIENTS = {'claude': 'claude-code', 'codex': 'codex', 'gemini': 'gemini',
               'antigravity': 'antigravity', 'vscode': 'vscode', 'mcp': None}
CLIENT_CHOICES = (*MCP_CLIENTS, 'deepseek')
LOCAL_PREFIX = 'director-local-check/'
PLAN_STATES = ('PROPOSALS_READY', 'TIMECODES_REQUIRED', 'MORE_MATERIAL_REQUIRED')
RECEIPTS = '.client-receipts'
LIMIT = 64 * 1024


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def _ready(value):
    return (value.get('status') == 'READY_OFFLINE' and value.get('inbox_exists') is True
            and value.get('runs_exists') is True
            and all(value.get(k) == v for k, v in bridge.GATES.items()))


def _record(root, value, hint, protocol, exercise_client=None):
    """Hash the locally projected results, named artifacts and any input snapshot, never inbox paths."""
    run_id = value['run_id']
    bridge._validate('studio_summary', {'run_id': run_id})
    run = root / 'runs' / run_id
    bridge._plain(run, directory=True)
    demo = value['status'] == 'DEMO_READY'
    preview = value['status'] == 'DRAFT_ONLY'
    if not demo and not preview and value['status'] not in PLAN_STATES:
        raise ValueError
    if protocol == 'function':
        if hint != 'local-function-check' or exercise_client is not None:
            raise ValueError
    elif protocol == 'function-jsonl':
        if (hint, exercise_client) not in (('function-host', None), ('local-function-check', 'deepseek')):
            raise ValueError
    elif protocol not in bridge.VERSIONS or (hint not in HINTS.values() and hint != 'other'):
        raise ValueError
    elif exercise_client is not None and (hint != 'local-mcp-check' or exercise_client not in MCP_CLIENTS):
        raise ValueError
    if preview:
        # Creation and readback already stream-hash the actual MP4. Bind this session
        # to the authenticated local evidence without buffering or decoding it again.
        from studio_agent_preview import _load_receipt, isolation_fields
        body = _load_receipt(root, run)
        if (value.get('acl_cleanup') != isolation_fields()[1]
                or value.get('media_rendered') is not True
                or any(value.get(k) != body[k] for k in ('frames', 'selected_option', 'technical_review'))):
            raise ValueError
        hashes = {**body['files_sha256'], 'preview_binding': _digest(body)}
        action = 'studio_preview'
    else:
        bridge._plain(run / 'studio', directory=True)
        action = 'studio_demo' if demo else 'studio_plan'
        hashes = {}
        # Only consume paths produced by the local, allowlisted _summary projection.
        for key, relative in value['outputs'].items():
            file = root / relative
            if file.parent != run / 'studio':
                raise ValueError
            hashes[key] = hashlib.sha256(bridge._read(file, bridge.MAX_REPORT)).hexdigest()
        if not demo:
            files = [run / ('source' + ext) for ext in ('.txt', '.srt', '.json')]
            source, = [p for p in files if os.path.lexists(p)]
            hashes['source'] = hashlib.sha256(bridge._read(source, bridge.MAX_TRANSCRIPT)).hexdigest()
    record = {
        'schema': 'director-client-receipt-v1', 'run_id': run_id,
        'transport': {'function': 'deepseek', 'function-jsonl': 'function'}.get(protocol, 'mcp'),
        'protocol': protocol, 'client_hint': hint, 'client_identity': 'UNVERIFIED',
        'calls': ['studio_status', action, 'studio_summary'],
        'summary_sha256': _digest(value), 'files_sha256': hashes,
    }
    if exercise_client is not None:
        record['exercise_client'] = exercise_client
    return dict(record, record_sha256=_digest(record))


class SessionReceipt:
    """Observe successful calls within one live session, independent of requests from other clients."""

    def __init__(self, workspace, client_name, protocol):
        self.workspace = workspace
        self.protocol = protocol
        name = client_name.casefold() if isinstance(client_name, str) else ''
        self.hint = 'local-function-check' if protocol == 'function' else HINTS.get(name, 'other')
        self.exercise_client = None
        if protocol == 'function-jsonl':
            self.hint = 'function-host'
            if name == LOCAL_PREFIX + 'deepseek':
                self.hint, self.exercise_client = 'local-function-check', 'deepseek'
        elif protocol in bridge.VERSIONS and name.startswith(LOCAL_PREFIX):
            choice = name[len(LOCAL_PREFIX):]
            if choice in MCP_CLIENTS:
                self.hint, self.exercise_client = 'local-mcp-check', choice
        self.ready = False
        self.pending = {}

    def observe(self, name, value):
        # A read-only directory, incomplete install or bad receipt must leave existing calls usable.
        try:
            if name == 'studio_status':
                self.ready = _ready(value)
                return
            if not self.ready or 'error' in value:
                return
            key = value['run_id']
            if name in ('studio_demo', 'studio_plan', 'studio_preview'):
                if len(self.pending) >= 64:
                    self.pending.pop(next(iter(self.pending)))
                record = _record(bridge._workspace(self.workspace), value, self.hint, self.protocol,
                                 self.exercise_client)
                if record['calls'][1] == name:
                    self.pending[key] = record
            elif name == 'studio_summary' and key in self.pending:
                record = self.pending.pop(key)
                root = bridge._workspace(self.workspace)
                if record != _record(root, value, self.hint, self.protocol, self.exercise_client):
                    return
                folder = root / RECEIPTS
                bridge._directory(folder, create=True)
                path = folder / (key + '.json')
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                                      getattr(os, 'O_BINARY', 0), 0o600), 'wb') as stream:
                    bridge._write(stream, record)
        except (OSError, ValueError, TypeError, KeyError, RecursionError, bridge.Refused):
            return


def _origin(record, client):
    """Only compare declarations. Neither a local test nor a matching hint proves identity."""
    hint = record['client_hint']
    exercise_client = record.get('exercise_client')
    functions = record['protocol'] in ('function', 'function-jsonl')
    source = {'local-mcp-check': 'LOCAL_EXERCISE', 'local-function-check': 'LOCAL_EXERCISE',
              'director-desktop': 'LOCAL_DESKTOP', 'gemini-sdk-check': 'LOCAL_SDK_CHECK'}.get(
                  hint, 'FUNCTION_SESSION' if functions else 'MCP_SESSION')
    match = 'NOT_REQUESTED'
    if client is not None:
        if client not in CLIENT_CHOICES:
            raise CheckFailed('INVALID_ARGUMENTS')
        if functions != (client == 'deepseek'):
            raise CheckFailed('RECEIPT_PROTOCOL_MISMATCH')
        if exercise_client is not None and exercise_client != client:
            raise CheckFailed('RECEIPT_CLIENT_MISMATCH')
        if source.startswith('LOCAL_'):
            match = 'LOCAL_EXERCISE' if exercise_client else 'LOCAL_ONLY'
        elif functions or client == 'mcp':
            match = 'PROTOCOL_ONLY'
        elif hint == 'other':
            match = 'UNKNOWN'
        elif hint == MCP_CLIENTS[client]:
            match = 'HINT_MATCH'
        else:
            raise CheckFailed('RECEIPT_CLIENT_MISMATCH')
    return dict(source=source, selected_client=client, exercise_client=exercise_client,
                protocol=record['protocol'], client_match=match)


def verify_run(workspace, run_id, *, client=None):
    """Read only. A matching local record is neither authenticated client identity nor approval."""
    bridge._validate('studio_summary', {'run_id': run_id})
    root = bridge._workspace(workspace)
    try:
        bridge._plain(root / RECEIPTS, directory=True)
        record = bridge._decode(bridge._read(root / RECEIPTS / (run_id + '.json'), LIMIT))
    except FileNotFoundError:
        raise CheckFailed('RECEIPT_MISSING') from None
    except (OSError, ValueError, RecursionError):
        raise CheckFailed('RECEIPT_MISMATCH') from None
    try:
        summary = bridge._summary(root, run_id)
        expected = _record(root, summary, record['client_hint'], record['protocol'],
                           record.get('exercise_client'))
        if _digest(record) != _digest(expected):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, RecursionError, bridge.Refused):
        raise CheckFailed('RECEIPT_MISMATCH') from None
    return dict(status='RECEIPT_MATCH', transport=expected['transport'], run_id=run_id,
                calls=expected['calls'], summary=summary, summary_match=True,
                client_hint=expected['client_hint'], client_identity='UNVERIFIED',
                model_request='UNKNOWN', verification='LOCAL_CONSISTENCY', **_origin(expected, client),
                **{k: summary[k] for k in bridge.GATES})


def _check(value, name):
    if not isinstance(value, dict):
        raise CheckFailed('BAD_TOOL_REPLY')
    if 'error' in value:
        code = value['error']
        if code in ('INVALID_TRANSCRIPT', 'WORKFLOW_FAILED', 'SUMMARY_UNAVAILABLE', 'TIMEOUT',
                    'PERMIT_USED', 'PERMIT_UNAVAILABLE', 'PERMIT_CHANGED', 'PREVIEW_BUSY',
                    'PREFLIGHT_BLOCKED', 'ACL_UNVERIFIED', 'PREVIEW_TECHNICAL_STOP',
                    'PREVIEW_IMPORT_FAILED', 'PREVIEW_NOT_VERIFIED'):
            raise CheckFailed(code)
        raise CheckFailed('TOOL_CALL_FAILED')
    gates = bridge.GATES
    if name == 'studio_preview' or value.get('status') == 'DRAFT_ONLY':
        if name not in ('studio_preview', 'studio_summary'):
            raise CheckFailed('BAD_TOOL_REPLY')
        from studio_agent_preview import isolation_fields
        gates = dict(gates, status='DRAFT_ONLY', media_rendered=True, acl_cleanup=isolation_fields()[1],
                     final=False, review_master_rendered=False, human_approval=False)
    if any(type(value.get(k)) is not type(v) or value[k] != v for k, v in gates.items()):
        raise CheckFailed('BAD_TOOL_REPLY')
    return value


@contextmanager
def _mcp(spec, timeout=105, *, desktop=False, exercise_client=None):
    """One stdio session. Read the live run ID before sending its summary request."""
    with ThreadPoolExecutor(max_workers=1) as reader, subprocess.Popen(
            [spec['command'], *spec['args']], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
        counter = 0

        def send(method, params, *, notify=False):
            nonlocal counter
            request = {'jsonrpc': '2.0', 'method': method, 'params': params}
            if not notify:
                counter += 1
                request['id'] = counter
            bridge._write(proc.stdin, request)
            if notify:
                return
            # The media launcher owns the worker deadline and must finish revoking ACLs.
            wait = None if method == 'tools/call' and params['name'] == 'studio_preview' else timeout
            raw = reader.submit(proc.stdout.readline, LIMIT + 1).result(timeout=wait)
            if len(raw) > LIMIT or not raw.endswith(b'\n'):
                raise CheckFailed('BAD_MCP_REPLY')
            frame = bridge._decode(raw)
            if (not isinstance(frame, dict) or frame.get('jsonrpc') != '2.0'
                    or type(frame.get('id')) is not int or frame['id'] != counter or 'error' in frame
                    or not isinstance(frame.get('result'), dict)):
                raise CheckFailed('BAD_MCP_REPLY')
            return frame['result']

        def call(name, args):
            reply = send('tools/call', {'name': name, 'arguments': args})
            value = reply.get('structuredContent')
            failed = isinstance(value, dict) and 'error' in value
            if (reply.get('isError') is not failed or
                    reply.get('content') != [{'type': 'text', 'text': bridge._encode(value)}]):
                raise CheckFailed('BAD_MCP_REPLY')
            # Preserve operator diagnostics (including timecodes) only in the local window.
            if failed and desktop:
                return value
            return _check(value, name)

        try:
            name = 'director-desktop' if desktop else 'director-local-check'
            if exercise_client is not None:
                name = LOCAL_PREFIX + exercise_client
            hello = send('initialize', {'protocolVersion': bridge.VERSIONS[0], 'capabilities': {},
                                       'clientInfo': {'name': name, 'version': '1'}})
            if (hello.get('protocolVersion') != bridge.VERSIONS[0]
                    or not isinstance(hello.get('serverInfo'), dict)
                    or hello['serverInfo'].get('name') != 'video-director-studio'
                    or not isinstance(hello.get('capabilities'), dict)
                    or 'tools' not in hello['capabilities']):
                raise CheckFailed('BAD_MCP_HANDSHAKE')
            send('notifications/initialized', {}, notify=True)
            if send('tools/list', {}).get('tools') != bridge.CATALOG:
                raise CheckFailed('BAD_TOOL_CATALOG')
            yield call
            proc.stdin.close()
            if proc.wait(timeout=10) or proc.stdout.read(1):
                raise CheckFailed('BAD_MCP_REPLY')
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


def check_stdio(spec):
    """Read-only preflight used by the installer and the desktop at startup."""
    with _mcp(spec, timeout=35) as call:
        if not _ready(call('studio_status', {})):
            raise CheckFailed('WORKSPACE_NOT_READY')
    return list(bridge.SCHEMAS)


def _function_reply(raw, ident, name):
    if len(raw) > LIMIT:
        raise CheckFailed('BAD_FUNCTION_REPLY')
    message = bridge._decode(raw)
    if (not isinstance(message, dict) or message.get('role') != 'tool'
            or message.get('tool_call_id') != ident or not isinstance(message.get('content'), str)):
        raise CheckFailed('BAD_FUNCTION_REPLY')
    return _check(bridge._decode(message['content'].encode()), name)


@contextmanager
def _function_session(workspace):
    """Use the built-in JSONL adapter, never a command read from a client directory."""
    import studio_clients as clients

    spec = clients.function_spec(workspace)
    with ThreadPoolExecutor(max_workers=1) as reader, subprocess.Popen(
            [spec['command'], *spec['args'], '--local-exercise'], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
        counter = 0

        def call(name, args):
            nonlocal counter
            counter += 1
            ident = f'local-{counter}'
            bridge._write(proc.stdin, {'id': ident, 'type': 'function',
                                       'function': {'name': name, 'arguments': bridge._encode(args)}})
            wait = None if name == 'studio_preview' else 105
            raw = reader.submit(proc.stdout.readline, LIMIT + 1).result(timeout=wait)
            if not raw.endswith(b'\n'):
                raise CheckFailed('BAD_FUNCTION_REPLY')
            return _function_reply(raw, ident, name)

        try:
            yield call
            proc.stdin.close()
            if proc.wait(timeout=10) or proc.stdout.read(1):
                raise CheckFailed('BAD_FUNCTION_REPLY')
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


@contextmanager
def _functions(workspace, templates):
    """Act as a local function host, never launching commands from a user's editable files."""
    import studio_clients as clients

    if bridge._decode(templates['DeepSeek/tools.json']) != bridge.function_tools():
        raise CheckFailed('BAD_TOOL_CATALOG')
    spec = clients.function_spec(workspace, 'dispatch')
    if bridge._decode(templates['DeepSeek/dispatch.json']) != spec:
        raise CheckFailed('BAD_FUNCTION_CONFIG')
    session = SessionReceipt(workspace, None, 'function')
    counter = 0

    def call(name, args):
        nonlocal counter
        counter += 1
        request = {'id': f'local-{counter}', 'type': 'function',
                   'function': {'name': name, 'arguments': bridge._encode(args)}}
        proc = subprocess.run([spec['command'], *spec['args']], input=bridge._encode(request).encode(),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                              timeout=None if name == 'studio_preview' else 105,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        value = _function_reply(proc.stdout, request['id'], name)
        session.observe(name, value)
        return value

    yield call


def exercise(workspace, transport='mcp', *, client=None, transcript=None, target_duration_sec=None, option='A'):
    """No personal client settings, network, model, media tool, permit or reviewer."""
    import studio_clients as clients

    if transport not in ('mcp', 'deepseek') or (transcript is None and target_duration_sec is not None):
        raise CheckFailed('INVALID_ARGUMENTS')
    if client is not None and (client not in CLIENT_CHOICES or (client == 'deepseek') != (transport == 'deepseek')):
        raise CheckFailed('INVALID_ARGUMENTS')
    root = bridge._workspace(workspace)
    actions = [('studio_demo', {'option': option})]
    if transcript is not None:
        args = {'transcript': transcript, 'option': option}
        if target_duration_sec is not None:
            args['target_duration_sec'] = target_duration_sec
        actions.append(('studio_plan', args))
    for name, args in actions:
        bridge._validate(name, args)
    if transport == 'mcp':
        manager = _mcp(clients.server_spec(root), exercise_client=client)
    elif client:
        manager = _function_session(root)
        transport = 'function'
    else:
        manager = _functions(root, clients.templates(root))
    calls = []
    result = {'plan': None}
    with manager as call:
        if not _ready(call('studio_status', {})):
            raise CheckFailed('WORKSPACE_NOT_READY')
        calls.append('studio_status')
        for name, args in actions:
            value = call(name, args)
            if (value.get('status') not in (('DEMO_READY',) if name == 'studio_demo' else PLAN_STATES)
                    or not isinstance(value.get('run_id'), str) or not re.fullmatch(bridge.RUN_PATTERN, value['run_id'])):
                raise CheckFailed('BAD_TOOL_REPLY')
            run_id = value['run_id']
            summary = call('studio_summary', {'run_id': run_id})
            checked = verify_run(root, run_id, client=client)
            if (checked['transport'] != transport or _digest(summary) != _digest(value)
                    or checked['source'] != 'LOCAL_EXERCISE' or checked['exercise_client'] != client
                    or _digest(checked['summary']) != _digest(value)):
                raise CheckFailed('SUMMARY_MISMATCH')
            result[name.removeprefix('studio_')] = value
            calls.extend((name, 'studio_summary'))
    return dict(status='EXERCISE_OK', transport=transport, calls=calls, tools=list(bridge.SCHEMAS),
                summary_match=True, client_identity='UNVERIFIED', model_request='NOT_RUN',
                selected_client=client, protocol=checked['protocol'], source=checked['source'],
                client_hint=checked['client_hint'], client_match=checked['client_match'],
                host='LOCAL_CHECK', **bridge.GATES, **result)
