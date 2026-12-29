"""Offline client selection, function JSONL sessions and receipt boundaries."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_agent as bridge
import studio_agent_preview as preview
import studio_client_check as check
import studio_clients as clients
import studio_connect as connect
from test_r19_agent import PRIVATE_TEXT, READY, call, encoded, initialize


def frame(ident, name, **args):
    return encoded({'id': ident, 'type': 'function',
                    'function': {'name': name, 'arguments': bridge._encode(args)}}) + b'\n'


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob('*')}


class ClientSelection(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='R21 中文 & ')
        self.addCleanup(folder.cleanup)
        self.site = Path(folder.name).resolve()
        self.workspace = self.site / 'agents'
        self.folder = clients.ensure_clients(self.site)
        self.receipts = self.workspace / check.RECEIPTS
        self.env = {k: v for k, v in os.environ.items() if k.upper() in ('WINDIR', 'SYSTEMROOT')}
        self.env.update({k: str(self.site) for k in
                         ('USERPROFILE', 'HOME', 'LOCALAPPDATA', 'APPDATA', 'TMP', 'TEMP', 'TMPDIR')})

    def cli(self, client, *args, error=None):
        proc = subprocess.run([sys.executable, *clients.FLAGS, str(TOOLS / 'studio_clients.py'),
                               'check', '--workspace', str(self.workspace), '--portable',
                               '--client', client, *args], cwd=self.site, env=self.env,
                              capture_output=True, timeout=100)
        self.assertEqual(proc.returncode, 2 if error else 0, (proc.stdout, proc.stderr))
        self.assertEqual(proc.stderr, b'')
        self.safe(proc.stdout)
        reply = json.loads(proc.stdout)
        if error:
            self.assertEqual(reply, {'error': error})
        return reply

    def safe(self, raw):
        for secret in (PRIVATE_TEXT, self.site.name, str(TOOLS), 'a' * 64):
            self.assertNotIn(secret.encode(), raw)

    def test_selected_config_reads_project_user_or_template_without_writing(self):
        with patch.dict(os.environ, self.env, clear=True), \
                patch.object(connect, 'commit', side_effect=AssertionError), \
                patch.object(subprocess, 'Popen', side_effect=AssertionError):
            for client in check.CLIENT_CHOICES:
                with self.subTest(client=client):
                    before = snapshot(self.site)
                    value = clients.client_config(self.workspace, client)
                    self.assertEqual(value['client_execution'], 'NOT_RUN')
                    if client in ('codex', 'gemini', 'antigravity'):
                        self.assertEqual((value['scope'], value['status']), ('USER', 'MISSING'))
                        self.assertEqual(snapshot(self.site), before)
                        target = self.site / connect.PATHS[client]
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(b'other = 1' if client == 'codex' else b'{"other":true}')
                        self.assertEqual(clients.client_config(self.workspace, client)['status'], 'ENTRY_MISSING')
                        target.write_bytes(connect.merge(client, self.workspace, target.read_bytes()))
                        before = snapshot(self.site)
                    else:
                        self.assertEqual(value['scope'], 'PROJECT' if client in ('claude', 'vscode')
                                         else 'LOCAL_TEMPLATE')
                    self.assertEqual(clients.client_config(self.workspace, client)['status'], 'MATCH')
                    self.assertEqual(snapshot(self.site), before)
            target = self.site / connect.PATHS['codex']
            target.write_bytes(b'[invalid')
            self.assertEqual(clients.client_config(self.workspace, 'codex')['status'], 'INVALID')
            path = self.folder / 'MCP' / 'server.json'
            path.unlink()
            self.assertEqual(clients.client_config(self.workspace, 'mcp')['status'], 'MISSING')
            self.assertFalse(path.exists())

    def test_edited_client_commands_are_reported_and_never_launched(self):
        for client, relative, protocol in [('claude', 'Claude-Code/.mcp.json', bridge.VERSIONS[0]),
                                           ('deepseek', 'DeepSeek/serve-functions.json', 'function-jsonl')]:
            with self.subTest(client=client):
                target = self.folder / relative
                fake = {'command': 'not-a-studio-command', 'args': [PRIVATE_TEXT]}
                if client == 'claude':
                    fake = {'mcpServers': {clients.NAME: fake}}
                target.write_bytes(encoded(fake))
                before = snapshot(self.folder)
                runs = snapshot(self.workspace)
                config = self.cli(client)
                self.assertEqual(config['status'], 'CONFIG_CHECKED')
                self.assertEqual(config['config']['status'], 'CONFLICT')
                self.assertEqual(snapshot(self.workspace), runs)
                value = self.cli(client, '--exercise')
                self.assertEqual(value['status'], 'EXERCISE_OK')
                self.assertEqual(value['config'], config['config'])
                self.assertEqual((value['source'], value['selected_client'], value['protocol']),
                                 ('LOCAL_EXERCISE', client, protocol))
                self.assertEqual(value['model_request'], 'NOT_RUN')
                self.assertEqual(snapshot(self.folder), before)
                run = value['demo']['run_id']
                before = snapshot(self.site)
                proof = self.cli(client, '--verify-run', run)
                self.assertEqual(proof['client_match'], 'LOCAL_EXERCISE')
                self.assertEqual(proof['exercise_client'], client)
                self.assertEqual(proof['client_identity'], 'UNVERIFIED')
                self.assertEqual(proof['model_request'], 'UNKNOWN')
                if client == 'claude':
                    self.cli('vscode', '--verify-run', run, error='RECEIPT_CLIENT_MISMATCH')
                self.cli('claude' if client == 'deepseek' else 'deepseek', '--verify-run', run,
                         error='RECEIPT_PROTOCOL_MISMATCH')
                self.assertEqual(snapshot(self.site), before)

    def test_invalid_client_transport_pair_never_starts_work(self):
        before = snapshot(self.site)
        self.cli('codex', '--exercise', 'deepseek', error='INVALID_ARGUMENTS')
        self.cli('deepseek', '--exercise', 'mcp', error='INVALID_ARGUMENTS')
        self.assertEqual(before, snapshot(self.site))

    def test_mcp_name_is_an_unverified_hint_never_an_authentication(self):
        for declared, match, source in [('claude-code', 'HINT_MATCH', 'MCP_SESSION'),
                                        (PRIVATE_TEXT, 'UNKNOWN', 'MCP_SESSION'),
                                        ('director-desktop', 'LOCAL_ONLY', 'LOCAL_DESKTOP')]:
            with self.subTest(match=match):
                server = bridge.Server(self.workspace)
                hello = initialize('2024-11-05')
                hello['params']['clientInfo']['name'] = declared
                server.handle(hello)
                server.handle(READY)

                def invoke(ident, name, **args):
                    result = server.handle(call(ident, name, **args))['result']
                    return json.loads(result['content'][0]['text'])

                self.assertTrue(check._ready(invoke(1, 'studio_status')))
                run_id = invoke(2, 'studio_demo')['run_id']
                invoke(3, 'studio_summary', run_id=run_id)
                value = check.verify_run(self.workspace, run_id, client='claude')
                self.assertEqual((value['source'], value['client_match']), (source, match))
                self.assertEqual(value['client_identity'], 'UNVERIFIED')
                self.safe((self.receipts / (run_id + '.json')).read_bytes())
                if match == 'HINT_MATCH':
                    with self.assertRaisesRegex(check.CheckFailed, 'RECEIPT_CLIENT_MISMATCH'):
                        check.verify_run(self.workspace, run_id, client='gemini')
                    generic = check.verify_run(self.workspace, run_id, client='mcp')
                    self.assertEqual(generic['client_match'], 'PROTOCOL_ONLY')

    def test_real_external_jsonl_session_requires_its_own_matching_readback(self):
        spec = clients.function_spec(self.workspace)
        self.assertEqual(spec, json.loads((self.folder / 'DeepSeek' / 'serve-functions.json').read_bytes()))
        with ThreadPoolExecutor(max_workers=1) as reader, subprocess.Popen(
                [spec['command'], *spec['args']], cwd=self.site, env=self.env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            def invoke(ident, name, **args):
                proc.stdin.write(frame(ident, name, **args))
                proc.stdin.flush()
                raw = reader.submit(proc.stdout.readline, check.LIMIT + 1).result(timeout=75)
                self.safe(raw)
                return check._function_reply(raw, ident, name)

            try:
                self.assertTrue(check._ready(invoke('a', 'studio_status')))
                value = invoke('b', 'studio_demo', option='B')
                run_id = value['run_id']
                other = BytesIO(frame('c', 'studio_status') + frame('d', 'studio_summary', run_id=run_id))
                clients.serve_functions(self.workspace, other, BytesIO())
                with self.assertRaisesRegex(check.CheckFailed, 'RECEIPT_MISSING'):
                    check.verify_run(self.workspace, run_id)
                self.assertEqual(invoke('e', 'studio_summary', run_id=run_id), value)
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=10), 0)
                self.assertEqual(proc.stderr.read(), b'')
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
        result = self.cli('deepseek', '--verify-run', run_id)
        self.assertEqual(result['summary'], value)
        self.assertEqual((result['source'], result['transport'], result['protocol']),
                         ('FUNCTION_SESSION', 'function', 'function-jsonl'))
        self.assertEqual((result['client_hint'], result['client_match']), ('function-host', 'PROTOCOL_ONLY'))
        self.assertEqual((result['client_identity'], result['model_request']), ('UNVERIFIED', 'UNKNOWN'))
        self.assertIsNone(result['exercise_client'])
        self.cli('codex', '--verify-run', run_id, error='RECEIPT_PROTOCOL_MISMATCH')

    def test_jsonl_receipt_for_a_synthetic_permitted_preview_stays_draft_only(self):
        # Only the existing R20 inert fixture can claim this placeholder. No real grant or media.
        from test_r20_clients import PreviewReceiptChecks

        fixture = PreviewReceiptChecks()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()

        def simulate(name, args):
            raw = (frame('one', 'studio_status') + frame('two', name, **args) +
                   frame('three', 'studio_summary', run_id=fixture.key))
            output = BytesIO()
            clients.serve_functions(fixture.root, BytesIO(raw), output)
            self.assertNotIn(fixture.token.encode(), output.getvalue())
            status, created, summary = output.getvalue().splitlines()
            self.assertTrue(check._ready(check._function_reply(status, 'one', 'studio_status')))
            value = check._function_reply(created, 'two', name)
            self.assertEqual(value, check._function_reply(summary, 'three', 'studio_summary'))
            return value

        result = fixture.produce(call_preview=simulate)
        checked = check.verify_run(fixture.root, fixture.key, client='deepseek')
        self.assertEqual(checked['source'], 'FUNCTION_SESSION')
        self.assertEqual(checked['summary'], result)
        self.assertEqual((result['status'], result['acl_cleanup']), ('DRAFT_ONLY', 'REVOKED'))
        self.assertFalse(result['human_approval'] or result['final'] or result['final_master_generated'])
        self.assertEqual(result['native_reviewer'], 'NOT_RUN')
        self.assertNotIn(fixture.token, str(checked))

    def test_malformed_frames_replay_and_forbidden_actions_do_not_break_session(self):
        before = snapshot(self.site)
        permit = 'a' * 64
        raw = (b'!\n' + b'x' * (bridge.MAX_REQUEST + 1) + b'\n' +
               b'{"id":"bad","id":"duplicate"}\n' +
               frame('1', 'studio_preview', permit_id=permit) + frame('2', 'studio_status') +
               frame('2', 'studio_demo') + frame('3', 'studio_preview', permit_id=permit) +
               frame('4', 'studio_plan', transcript='../outside.txt') +
               frame('5', 'studio_preview', permit_id=permit, workspace=PRIVATE_TEXT) +
               frame('6', 'permit') + frame('7', 'studio_status'))
        output = BytesIO()
        with patch.object(preview, '_execute', side_effect=AssertionError) as execute:
            self.assertEqual(clients.serve_functions(self.workspace, BytesIO(raw), output), 0)
            execute.assert_not_called()
        self.safe(output.getvalue())
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([v['error'] for v in replies[:3]],
                         ['INVALID_CALL_OR_UNAVAILABLE', 'REQUEST_TOO_LARGE', 'INVALID_CALL_OR_UNAVAILABLE'])
        values = [json.loads(reply['content']) for reply in replies[3:]]
        self.assertEqual([value.get('error') for value in values[:4]],
                         ['STATUS_REQUIRED', None, 'DUPLICATE_CALL_ID', 'PERMIT_UNAVAILABLE'])
        self.assertIn('error', values[4])
        self.assertEqual((values[5]['error'], values[6]['error']), ('INVALID_ARGUMENTS', 'UNKNOWN_TOOL'))
        self.assertTrue(check._ready(values[-1]))
        self.assertEqual(snapshot(self.site), before)


if __name__ == '__main__':
    unittest.main()
