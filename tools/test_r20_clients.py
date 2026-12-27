"""Local MCP and function hosts, client evidence and synthetic preview receipts. No model or media."""
from __future__ import annotations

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
import studio_desktop as desktop
from test_r19_agent import PRIVATE_TEXT, READY, call, encoded, fixture, initialize


def snapshot(root):
    return {f.relative_to(root): (f.stat().st_mtime_ns, f.stat().st_size) for f in root.rglob('*')}


class ClientChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="MCP 中文 & ")
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()
        self.workspace = self.site / 'agents'
        self.receipts = self.workspace / check.RECEIPTS
        self.clients = clients.ensure_clients(self.site)
        self.env = {k: v for k, v in os.environ.items() if k.upper() in ('WINDIR', 'SYSTEMROOT')}
        self.env.update({k: str(self.site) for k in
                         ('USERPROFILE', 'HOME', 'LOCALAPPDATA', 'APPDATA', 'TMP', 'TEMP', 'TMPDIR')})

    def cli(self, *args, error=None):
        proc = subprocess.run([sys.executable, *clients.FLAGS, str(TOOLS / 'studio_clients.py'),
                               'check', '--workspace', str(self.workspace), *args],
                              cwd=self.site, env=self.env, capture_output=True, timeout=240)
        self.assertEqual(proc.returncode, 2 if error else 0, (proc.stdout, proc.stderr))
        self.assertEqual(proc.stderr, b'')
        for secret in (PRIVATE_TEXT, str(self.site), self.site.name, '指定 访谈.json', str(TOOLS)):
            self.assertNotIn(secret.encode(), proc.stdout)
        result = json.loads(proc.stdout)
        if error:
            self.assertEqual(result, {'error': error})
        return result

    def session(self, name=PRIVATE_TEXT, status=True):
        server = bridge.Server(self.workspace)
        request = initialize(version='2024-11-05')
        request['params']['clientInfo']['name'] = name
        server.handle(request)
        server.handle(READY)

        def invoke(tool, **args):
            result = server.handle(call(2, tool, **args))['result']
            self.assertFalse(result['isError'])
            self.assertNotIn('structuredContent', result)
            return json.loads(result['content'][0]['text'])

        if status:
            self.assertEqual(invoke('studio_status')['status'], 'READY_OFFLINE')
        return invoke

    def test_window_uses_a_single_connection_and_keeps_receipt_separate(self):
        plan = desktop.project(self.workspace, dict(action="sample", target=36, option="B"))
        self.assertEqual(plan["status"], "PROPOSALS_READY")
        verified = check.verify_run(self.workspace, plan["run_id"])
        self.assertEqual(verified["client_hint"], "director-desktop")
        self.assertEqual(verified["client_identity"], "UNVERIFIED")
        self.assertEqual(verified["calls"], ["studio_status", "studio_plan", "studio_summary"])
        self.assertEqual(verified["summary"], {k: v for k, v in plan.items() if k != "source_name"})
        before = snapshot(self.site)
        self.assertEqual(desktop.previous(self.workspace, plan)[0], 36)
        self.assertEqual(snapshot(self.site), before)

    def test_window_refuses_drift_or_missing_readback_without_second_render(self):
        run_id = "b" * 20
        initial = dict(status="DRAFT_ONLY", run_id=run_id, frames=42)
        errors = [dict(initial, frames=41), TimeoutError("late reply")]
        for error in errors:
            with self.subTest(error=error), patch.object(check, "_mcp") as session:
                call = session.return_value.__enter__.return_value
                call.side_effect = [dict(bridge.GATES, status="READY_OFFLINE", inbox_exists=True, runs_exists=True), initial, error]
                result = desktop.rpc(self.workspace, "studio_preview", {"permit_id": "fake"})
                self.assertEqual(result["error"], "PREVIEW_READBACK_FAILED")
                self.assertEqual(result["run_id"], run_id)
                self.assertEqual([c.args[0] for c in call.call_args_list],
                                 ["studio_status", "studio_preview", "studio_summary"])
                self.assertEqual(call.call_args.args[1], {"run_id": run_id})

    def test_window_retains_timecoded_local_diagnostic_without_summary_or_retry(self):
        error = dict(error="PREVIEW_TECHNICAL_STOP", message="请检查 00:11.25 附近的原声。")
        with patch.object(check, "_mcp") as session:
            call = session.return_value.__enter__.return_value
            call.side_effect = [dict(bridge.GATES, status="READY_OFFLINE", inbox_exists=True, runs_exists=True), error]
            self.assertEqual(desktop.rpc(self.workspace, "studio_preview", {}), error)
            self.assertEqual(call.call_count, 2)

    def test_install_and_client_registration_remain_read_only_checks(self):
        before = snapshot(self.site)
        result = self.cli('--portable')
        self.assertEqual(result['status'], 'MCP_OK')
        self.assertEqual(result['tools'], list(bridge.SCHEMAS))
        self.assertFalse(result['client_attention'])
        self.assertEqual(clients.check_bridge(self.workspace), list(bridge.SCHEMAS))
        for client in ('claude', 'vscode'):
            config = connect.connect(client, self.workspace)
            self.assertEqual(config['status'], 'UNCHANGED')
            for key in ('client_execution', 'model_request', 'native_reviewer'):
                self.assertEqual(config[key], 'NOT_RUN')
        self.assertEqual(snapshot(self.site), before)

    def exercise(self, transport):
        transcript = self.workspace / 'inbox' / '指定 访谈.json'
        transcript.write_bytes(encoded(fixture()))
        result = self.cli('--portable', '--exercise', transport, '--option', 'B',
                          '--transcript', transcript.name, '--target-duration-sec', '105')
        self.assertEqual(result['status'], 'EXERCISE_OK')
        self.assertEqual(result['transport'], transport)
        self.assertEqual(result['host'], 'LOCAL_CHECK')
        self.assertEqual(result['model_request'], 'NOT_RUN')
        self.assertEqual(result['native_reviewer'], 'NOT_RUN')
        self.assertTrue(result['summary_match'])
        self.assertEqual(result['calls'], ['studio_status', 'studio_demo', 'studio_summary',
                                           'studio_plan', 'studio_summary'])
        demo, plan = result['demo'], result['plan']
        self.assertEqual((demo['status'], plan['status']), ('DEMO_READY', 'PROPOSALS_READY'))
        self.assertNotEqual(demo['run_id'], plan['run_id'])
        self.assertEqual(plan['target_duration_sec'], 105)
        self.assertEqual(plan['selected_option'], 'B')
        self.assertEqual(transcript.read_bytes(), encoded(fixture()))
        before = snapshot(self.site)
        for item in (demo, plan):
            confirmation = self.cli('--portable', '--verify-run', item['run_id'])
            self.assertEqual(confirmation['status'], 'RECEIPT_MATCH')
            self.assertEqual(confirmation['client_identity'], 'UNVERIFIED')
            self.assertEqual(confirmation['model_request'], 'UNKNOWN')
            self.assertEqual(confirmation['summary'], item)
            self.assertEqual(confirmation['transport'], transport)
            self.assertEqual(confirmation['native_reviewer'], 'NOT_RUN')
            record = self.receipts / (item['run_id'] + '.json')
            for text in (PRIVATE_TEXT, transcript.name, self.site.name):
                self.assertNotIn(text.encode(), record.read_bytes())
        self.assertEqual(snapshot(self.site), before)
        return result

    def test_mcp_real_demo_and_named_plan_reject_changed_source_or_output(self):
        result = self.exercise('mcp')
        for item, path in (
                (result['plan'], self.workspace / result['plan']['run_dir'] / 'source.json'),
                (result['demo'], self.workspace / result['demo']['outputs']['workbench_html'])):
            path.write_bytes(path.read_bytes() + b'\n')
            self.cli('--verify-run', item['run_id'], error='RECEIPT_MISMATCH')

    def test_deepseek_real_dispatch_never_launches_modified_personal_command(self):
        target = self.clients / 'DeepSeek' / 'dispatch.json'
        target.write_bytes(encoded({'command': 'unavailable', 'args': [PRIVATE_TEXT]}))
        result = self.exercise('deepseek')
        self.assertEqual(result['client_attention'], ['DeepSeek/dispatch.json'])
        self.assertEqual(json.loads(target.read_bytes())['args'], [PRIVATE_TEXT])

    def test_demo_only_never_picks_an_inbox_file(self):
        (self.workspace / 'inbox' / '不能自动选择.txt').write_text(PRIVATE_TEXT, encoding='utf-8')
        for transport in ('mcp', 'deepseek'):
            with self.subTest(transport=transport):
                result = self.cli('--portable', '--exercise', transport)
                self.assertEqual(result['calls'], ['studio_status', 'studio_demo', 'studio_summary'])
                self.assertIsNone(result['plan'])
                self.assertEqual(result['demo']['selected_option'], 'A')
                self.assertTrue(result['summary_match'])
        self.assertEqual(len(list((self.workspace / 'runs').iterdir())), 2)
        self.assertFalse(list((self.workspace / 'runs').glob('*/source.*')))

    def test_untimed_plan_is_verified_without_claiming_proposals(self):
        path = self.workspace / 'inbox' / '未标时.txt'
        path.write_text('嘉宾：' + PRIVATE_TEXT, encoding='utf-8')
        result = self.cli('--exercise', 'mcp', '--transcript', path.name)
        self.assertEqual(result['plan']['status'], 'TIMECODES_REQUIRED')
        self.assertNotIn('compare_html', result['plan']['outputs'])
        self.assertTrue(result['summary_match'])

    def test_external_legacy_session_hides_names_and_never_overwrites_receipt(self):
        invoke = self.session()
        demo = invoke('studio_demo')
        run_id = demo['run_id']
        self.cli('--verify-run', run_id, error='RECEIPT_MISSING')
        self.assertEqual(invoke('studio_summary', run_id=run_id), demo)
        result = clients.verify_run(self.workspace, run_id)
        self.assertEqual(result['client_hint'], 'other')
        self.assertEqual(result['client_identity'], 'UNVERIFIED')
        record = self.receipts / (run_id + '.json')
        self.assertNotIn(PRIVATE_TEXT.encode(), record.read_bytes())
        before = snapshot(self.site)
        self.assertEqual(invoke('studio_summary', run_id=run_id), demo)
        self.assertEqual(snapshot(self.site), before)
        original = json.loads(record.read_bytes())
        for value in (dict(original, client_hint='claude-code'), dict(original, protocol='function'),
                      dict(original, calls=['studio_demo']), dict(original, raw=PRIVATE_TEXT), []):
            record.write_bytes(encoded(value))
            self.cli('--verify-run', run_id, error='RECEIPT_MISMATCH')
        record.write_bytes(b'{"a":1,"a":2}')
        self.cli('--verify-run', run_id, error='RECEIPT_MISMATCH')

    def test_other_session_or_missing_preflight_cannot_complete_receipt(self):
        first, second = self.session('gemini-cli-mcp-client'), self.session('claude-code')
        demo = first('studio_demo')
        self.assertEqual(second('studio_summary', run_id=demo['run_id']), demo)
        self.assertFalse(self.receipts.exists())
        self.assertEqual(first('studio_summary', run_id=demo['run_id']), demo)
        result = clients.verify_run(self.workspace, demo['run_id'])
        self.assertEqual((result['client_hint'], result['client_identity']), ('gemini', 'UNVERIFIED'))
        no_status = self.session(status=False)
        other = no_status('studio_demo')
        self.assertEqual(no_status('studio_summary', run_id=other['run_id']), other)
        self.cli('--verify-run', other['run_id'], error='RECEIPT_MISSING')

    def test_a_blocked_receipt_does_not_break_existing_tools(self):
        self.receipts.write_bytes(b'occupied')
        invoke = self.session()
        demo = invoke('studio_demo')
        self.assertEqual(invoke('studio_summary', run_id=demo['run_id']), demo)
        self.assertEqual(self.receipts.read_bytes(), b'occupied')
        self.cli('--verify-run', demo['run_id'], error='RECEIPT_MISMATCH')

    def test_payload_edits_between_creation_and_summary_are_detected(self):
        invoke = self.session()
        demo = invoke('studio_demo')
        target = self.workspace / demo['outputs']['workbench_html']
        target.write_bytes(target.read_bytes() + b'\n')
        self.assertEqual(invoke('studio_summary', run_id=demo['run_id']), demo)
        self.assertFalse(self.receipts.exists())

    def test_invalid_requests_cannot_select_files_or_preview(self):
        before = snapshot(self.site)
        self.cli('--verify-run', '../secret', error='INVALID_CALL_OR_UNAVAILABLE')
        self.cli('--transcript', PRIVATE_TEXT, error='INVALID_ARGUMENTS')
        self.cli('--exercise', 'mcp', '--target-duration-sec', '12', error='INVALID_ARGUMENTS')
        self.cli('--exercise', 'deepseek', '--target-duration-sec', 'nan',
                 '--transcript', 'example.txt', error='INVALID_CALL_OR_UNAVAILABLE')
        with self.assertRaises(check.CheckFailed):
            clients.exercise(self.workspace, 'preview')
        self.assertEqual(snapshot(self.site), before)

    def test_wrong_function_id_or_role_cannot_advance_the_check(self):
        status = bridge.dispatch('studio_status', {}, self.workspace)
        valid = {'role': 'tool', 'tool_call_id': 'local-1', 'content': bridge._encode(status)}
        for reply in (dict(valid, role='assistant'), dict(valid, tool_call_id='local-2'),
                      dict(valid, content=status), dict(valid, content='{}')):
            with patch.object(check.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 0, stdout=encoded(reply))) as runner:
                with self.assertRaises(check.CheckFailed):
                    clients.exercise(self.workspace, 'deepseek')
                self.assertEqual(runner.call_count, 1)
        self.assertFalse(self.receipts.exists())


class PreviewReceiptChecks(unittest.TestCase):
    """Reuse inert R19 child reports. No real grant, decoder, worker or ACL change."""

    def setUp(self):
        from test_r19_agent_preview import PreviewPermit, digest
        fixture_case = self.fixture = PreviewPermit()
        self.addCleanup(fixture_case.doCleanups)
        fixture_case.setUp()
        self.root = fixture_case.workspace
        self.folder = fixture_case.folder
        (self.root / 'runs').mkdir()
        self.folder.mkdir()
        (self.folder / 'issuer.key').write_bytes(b'isolated test fixture'.ljust(32, b'.'))
        (self.folder / 'preview.lock').write_bytes(b'0')
        self.doc = {
            'workspace': str(self.root), 'nonce': 'c' * 64,
            'config': str(fixture_case.config), 'media': str(fixture_case.original),
            'plan': {'transcript': fixture_case.transcript.name, 'option': 'B', 'target_duration_sec': 105,
                     'subject': '虚构讲述者', 'topic': '受控模拟'},
            'identity': {'media': digest(fixture_case.original), 'transcript': digest(fixture_case.transcript)},
            'rights_basis': '测试用文字依据', 'timebase_evidence': '模拟时间码说明',
        }
        self.token = 'd' * 64  # No permit file exists. Only the mock claim below accepts this placeholder.
        self.counter = 0
        self.server = self.session()

    def session(self):
        server = bridge.Server(self.root)
        server.handle(initialize())
        server.handle(READY)
        self.assertEqual(self.invoke(server, 'studio_status')['status'], 'READY_OFFLINE')
        return server

    def invoke(self, server, name, **args):
        self.counter += 1
        reply = server.handle(call(self.counter + 1, name, **args))['result']
        value = self.fixture.safe(reply['structuredContent'])
        self.assertEqual(json.loads(reply['content'][0]['text']), value)
        self.assertEqual(reply['isError'], 'error' in value)
        self.assertNotIn(self.token, str(value))
        self.assertNotIn(self.doc['nonce'], str(value))
        self.assertNotIn('A test.', str(value))
        return value

    def produce(self, mutate=None, call_preview=None):
        self.key = format(self.counter + 1, '020x')
        self.run = self.root / 'runs' / self.key
        self.seal = self.run / preview.PREVIEW_RECEIPT

        def child(script, args, run):
            code, result = self.fixture._fixture(script, args, run)
            if mutate and script == preview.LOCAL:
                mutate(result)
            return code, result

        source = '.txt', self.fixture.transcript.read_bytes()
        with patch.object(preview, '_claim', return_value=(self.doc, self.key)) as claim, \
                patch.object(preview, '_check_inputs', return_value=source), \
                patch.object(preview, '_execute', side_effect=child) as execute:
            if call_preview is None:
                result = self.invoke(self.server, 'studio_preview', permit_id=self.token)
            else:
                result = self.fixture.safe(call_preview('studio_preview', {'permit_id': self.token}))
            claim.assert_called_once_with(self.folder, self.token, self.root)
            self.assertEqual(execute.call_count, 2)
        return result

    def summary(self, server=None):
        with patch.object(preview, '_claim', side_effect=AssertionError) as claim, \
                patch.object(preview, '_execute', side_effect=AssertionError) as execute:
            value = self.invoke(server or self.server, 'studio_summary', run_id=self.key)
            claim.assert_not_called()
            execute.assert_not_called()
        return value

    def test_preview_same_session_preserves_the_original_projection_without_new_work(self):
        with patch.object(preview, '_execute') as blocked:
            denied = self.invoke(self.server, 'studio_preview', permit_id=self.token)
            self.assertEqual(denied['error'], 'PERMIT_UNAVAILABLE')
            blocked.assert_not_called()
        value = self.produce()
        self.assertEqual(value['status'], 'DRAFT_ONLY')
        self.assertEqual(value['acl_cleanup'], 'REVOKED')
        self.assertEqual(value['technical_review']['picture_frames'], 100)
        self.assertNotIn('issues', value['technical_review'])
        self.assertFalse(value['human_approval'] or value['final'] or value['final_master_generated'])
        self.assertEqual(value['native_reviewer'], 'NOT_RUN')
        self.assertTrue(value['human_review_required'])
        before = snapshot(self.run)
        self.fixture.original.write_bytes(b'different inert original')
        self.fixture.transcript.write_bytes(b'different inbox')
        self.assertEqual(self.summary(), value)
        self.assertEqual(bridge._summary(self.root, self.key), value)
        checked = clients.verify_run(self.root, self.key)
        self.assertEqual(checked['status'], 'RECEIPT_MATCH')
        self.assertTrue(checked['media_rendered'])
        self.assertEqual(checked['calls'], ['studio_status', 'studio_preview', 'studio_summary'])
        self.assertEqual(checked['summary'], value)
        self.assertEqual(snapshot(self.run), before)
        for file in (self.seal, self.root / check.RECEIPTS / (self.key + '.json')):
            record = self.fixture.safe(json.loads(file.read_bytes()))
            for text in (self.token, self.doc['nonce'], 'A test.', 'permit_id', 'rights_basis'):
                self.assertNotIn(text, str(record))

    def test_preview_binding_ties_the_grant_and_exact_source_to_the_run(self):
        value = self.produce()
        self.assertEqual(self.summary(), value)
        with patch.object(preview, '_sha', side_effect=AssertionError):
            self.assertTrue(preview.verify_preview_binding(self.root, self.key, self.doc))
            for section, key, wrong in ((None, 'nonce', 'f'*64), (None, 'workspace', 'other'),
                                        ('plan', 'option', 'A'), ('plan', 'target_duration_sec', 100),
                                        ('identity', 'media', '1'*64), ('identity', 'transcript', '2'*64)):
                other = json.loads(encoded(self.doc))
                (other[section] if section else other)[key] = wrong
                self.assertFalse(preview.verify_preview_binding(self.root, self.key, other))
            self.assertFalse(preview.verify_preview_binding(self.root, '../bad', self.doc))

    def test_function_host_binds_one_synthetic_preview_with_no_subprocess(self):
        observed = []

        def in_process(command, **kwargs):
            request = json.loads(kwargs['input'])
            observed.append((request['function']['name'], kwargs['timeout']))
            reply = clients.dispatch_message(kwargs['input'], self.root)
            return subprocess.CompletedProcess(command, 0, stdout=encoded(reply))

        with patch.object(check.subprocess, 'run', side_effect=in_process), \
                check._functions(self.root, clients.templates(self.root)) as invoke:
            self.assertTrue(check._ready(invoke('studio_status', {})))
            value = self.produce(call_preview=invoke)
            self.assertEqual(invoke('studio_summary', {'run_id': self.key}), value)
        checked = clients.verify_run(self.root, self.key)
        self.assertEqual(checked['transport'], 'deepseek')
        self.assertEqual(checked['client_hint'], 'local-function-check')
        self.assertEqual(observed, [('studio_status', 105), ('studio_preview', None), ('studio_summary', 105)])
        self.assertEqual(checked['summary'], value)
        self.assertNotIn(self.token, str(checked))

    def test_preview_client_checks_reject_incomplete_flags(self):
        value = self.produce()
        for name in ('studio_preview', 'studio_summary'):
            self.assertEqual(check._check(value, name), value)
            for key, wrong in (('media_rendered', False), ('acl_cleanup', 'NO_GRANTS'),
                               ('final', True), ('human_approval', 0), ('human_review_required', False),
                               ('native_reviewer', 'PASS'), ('review_master_rendered', True)):
                with self.assertRaisesRegex(check.CheckFailed, 'BAD_TOOL_REPLY'):
                    check._check({**value, key: wrong}, name)
        with self.assertRaisesRegex(check.CheckFailed, 'BAD_TOOL_REPLY'):
            check._check(value, 'studio_demo')

    def test_replacing_an_earlier_file_during_video_hashing_invalidates_the_read(self):
        value = self.produce()
        draft = self.root / value['outputs']['draft']
        original_sha = preview._sha

        def hash_then_change(path):
            result = original_sha(path)
            if path.name == 'preview.mp4':
                draft.write_bytes(draft.read_bytes() + b' ')
            return result

        with patch.object(preview, '_sha', side_effect=hash_then_change):
            self.assertEqual(self.summary()['error'], 'SUMMARY_UNAVAILABLE')
        self.assertFalse((self.root / check.RECEIPTS).exists())

    def test_each_changed_preview_artifact_legacy_output_and_receipt_are_refused(self):
        value = self.produce()
        self.assertEqual(self.summary(), value)
        paths = [self.root / p for p in value['outputs'].values()]
        paths.extend((self.run / 'source.txt', self.run / 'preview/edit_brief.json',
                      self.seal, self.folder / 'issuer.key'))
        for path in paths:
            with self.subTest(file=path.name):
                old = path.read_bytes()
                path.write_bytes(old + b'\n')
                self.assertEqual(self.summary()['error'], 'SUMMARY_UNAVAILABLE')
                with self.assertRaisesRegex(check.CheckFailed, 'RECEIPT_MISMATCH'):
                    clients.verify_run(self.root, self.key)
                path.write_bytes(old)
        self.assertEqual(self.summary(), value)
        self.seal.rename(self.run / 'unavailable.json')
        self.assertEqual(self.summary()['error'], 'SUMMARY_UNAVAILABLE')
        self.assertFalse(preview.verify_preview_binding(self.root, self.key, self.doc))

    def test_forged_preview_or_other_connection_cannot_create_a_matching_session(self):
        value = self.produce()
        self.assertEqual(self.summary(self.session()), value)
        with self.assertRaisesRegex(check.CheckFailed, 'RECEIPT_MISSING'):
            clients.verify_run(self.root, self.key)
        self.assertEqual(self.summary(), value)
        original = self.seal.read_bytes()
        counterfeit = json.loads(original)
        counterfeit['body']['technical_review']['status'] = 'A test.'
        self.seal.write_bytes(encoded(counterfeit))
        self.assertEqual(self.summary()['error'], 'SUMMARY_UNAVAILABLE')
        self.assertFalse(preview.verify_preview_binding(self.root, self.key, self.doc))
        self.produce()
        self.seal.write_bytes(original)
        self.assertEqual(self.summary()['error'], 'SUMMARY_UNAVAILABLE')

    def test_failure_or_missing_isolation_proof_never_persists_a_preview_receipt(self):
        def change_compare(_):
            (self.run / 'preview/compare.html').write_bytes(b'changed between import and verification')
        for change in (lambda r: r.update(acl_cleanup='NO_GRANTS'),
                       lambda r: r.update(acl_cleanup='FAILED'),
                       lambda r: r['launch'].update(exit_code=False),
                       lambda r: r['launch']['suspended_token'].update(capability_sids=['unexpected']),
                       lambda r: r['preflight']['proof']['child'].update(status='FAIL'),
                       lambda r: r['result'].update(final=True),
                       lambda r: r['result']['material_preview']['technical_review'].update(issue_count=91),
                       change_compare):
            value = self.produce(change)
            self.assertIn(value.get('error'), ('ACL_UNVERIFIED', 'PREVIEW_NOT_VERIFIED'))
            self.assertFalse(self.seal.exists())
            self.assertEqual(self.summary()['error'], 'SUMMARY_UNAVAILABLE')
        self.assertFalse((self.root / check.RECEIPTS).exists())


if __name__ == '__main__':
    unittest.main()
