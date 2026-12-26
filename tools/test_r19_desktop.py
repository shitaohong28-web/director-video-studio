"""Local desktop, MCP and Chat Completions adapter. No client, provider or media required."""
from __future__ import annotations

import hashlib
from html import escape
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
import studio_clients as clients
import studio_desktop as desk
import studio_options_view as view


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode('utf-8')


def snapshot(folder):
    return {path.relative_to(folder): (path.stat().st_mtime_ns, path.read_bytes())
            for path in folder.rglob('*') if path.is_file()}


class DesktopOperator(unittest.TestCase):
    """Run the real stdio processes with disposable local paths."""
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="剪辑 O'Brien "))
        self.folder = Path(temporary).resolve()
        self.workspace = self.folder / '工具 工作区'
        self.inbox = self.workspace / 'inbox'
        self.runs = self.workspace / 'runs'
        home = self.folder / '模拟账号'
        for directory in (self.inbox, self.runs, home):
            directory.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if k.upper() in ('SYSTEMROOT', 'WINDIR')}
        env.update({k: str(home) for k in ('USERPROFILE', 'HOME', 'APPDATA', 'LOCALAPPDATA', 'CODEX_HOME')})
        env.update({k: str(self.folder) for k in ('TMP', 'TEMP', 'TMPDIR')})
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.command = [sys.executable, '-B', '-E', '-s', '-X', 'utf8',
                        str(TOOLS / 'studio_desktop.py'), '--workspace', str(self.workspace)]

    def call(self, data, error=None, *, command=None):
        result = subprocess.run(command or self.command, cwd=self.folder, capture_output=True,
                                input=data if isinstance(data, bytes) else encode(data), timeout=60)
        self.assertEqual(result.returncode, 2 if error else 0, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, b'')
        reply = json.loads(result.stdout)
        self.assertEqual(reply.get('error'), error, reply)
        for label in (str(self.folder), self.folder.as_posix()):
            self.assertNotIn(encode(label)[1:-1], encode(reply))
        return reply

    def sample(self):
        return self.call({'action': 'sample', 'target': 40, 'option': 'B'})

    def test_sample_two_real_proposals_and_relisten_map(self):
        report = self.sample()
        self.assertEqual(report['status'], 'PROPOSALS_READY')
        self.assertEqual((report['duration_seconds'], report['segment_count']), (48, 12))
        self.assertEqual((report['target_duration_sec'], report['selected_option']), (40, 'B'))
        versions = [(v['option'], v['estimated_duration_sec'], v['relisten_count']) for v in report['options']]
        self.assertEqual(versions, [('A', 44, 2), ('B', 40, 3)])
        self.assertTrue(report['offline_only'])
        self.assertFalse(report['media_rendered'])
        self.assertEqual(report['native_reviewer'], 'NOT_RUN')
        self.assertTrue(report['human_review_required'])
        self.assertFalse(report['final_master_generated'])
        self.assertNotIn(desk.EXAMPLE[0], str(report))
        page = (self.workspace / report['outputs']['compare_html']).read_text(encoding='utf-8')
        self.assertRegex(page, r'<input [^>]*id="optB"[^>]*\bchecked\b')
        self.assertNotRegex(page, r'<input [^>]*id="optA"[^>]*\bchecked\b')
        panel = page.split('id="panelB"', 1)[1]
        self.assertIn('复听清单 · 3 处', panel)
        self.assertRegex(panel, r'00:08</b>\s*回到前文\s*<span>原片\s+00:32 → 00:00')
        self.assertRegex(panel, r'00:32</b>\s*跳过一段\s*<span>原片\s+00:24 → 00:32')
        before, after = panel.split('剪口后', 1)
        self.assertIn(desk.EXAMPLE[7], before)
        self.assertIn(desk.EXAMPLE[0], after)

    def test_local_comparison_escapes_text_and_declares_mobile_layout(self):
        report = self.sample()
        brief = json.loads((self.workspace / report['outputs']['brief']).read_bytes())
        text = '<em title="演示">文字 & 标题</em>'
        options = brief['structural_options']
        option = options['options'][1]
        option['opening_hook'] = text
        option['keeps'][0]['ending_excerpt'] = text
        option['keeps'][1]['semantic_basis'] = '标题 · ' + text
        options['coherence_audits'][option['option_id']]['relisten_ranges'][0]['reason'] = text
        page = view.render_options(brief, text)
        self.assertNotIn('<em', page)
        self.assertGreaterEqual(page.count(escape(text)), 6)
        self.assertIn("default-src 'none'", page)
        self.assertIn('width=device-width', page)
        self.assertRegex(page, r'@media\s*\(max-width:\s*\d+px\)\s*\{[^}]*grid-template-columns:\s*1fr;')
        self.assertIn(':focus-visible', page)

    def test_revision_writes_one_new_copy_and_keeps_original_plan(self):
        source = self.folder / '河边 采访.SRT'
        original = desk.sample().replace(b'\n', b'\r\n')
        source.write_bytes(original)
        first = self.call({'action': 'plan', 'file': str(source), 'option': 'B', 'target': 40})
        saved = snapshot(self.workspace)
        old, new = '半米', '半公尺'
        second = self.call(dict(first, action='revise', old=old, new=new, option='B', target=10))
        updated = original.replace(old.encode(), new.encode(), 1)
        self.assertEqual(second['status'], 'PROPOSALS_READY')
        self.assertEqual(second['target_duration_sec'], 40)
        self.assertNotEqual(first['run_id'], second['run_id'])
        self.assertNotEqual(first['source_name'], second['source_name'])
        self.assertEqual((self.inbox / second['source_name']).read_bytes(), updated)
        self.assertEqual((self.runs / second['run_id'] / 'source.srt').read_bytes(), updated)
        self.assertEqual(source.read_bytes(), original)
        final = snapshot(self.workspace)
        self.assertTrue(all(final.get(name) == identity for name, identity in saved.items()))
        self.assertEqual(len(list(self.runs.iterdir())), 2)

    def test_changed_budget_uses_last_revision_even_after_original_changes(self):
        source = self.folder / '访谈.srt'
        source.write_bytes(desk.sample())
        initial = self.call({'action': 'plan', 'file': str(source), 'option': 'A', 'target': 40})
        edited = self.call(dict(initial, action='revise', old='半米', new='半公尺', option='B'))
        original = (self.inbox / edited['source_name']).read_bytes()
        source.write_bytes(b'an unrelated replacement')
        request = dict(edited, action='replan', target=36, option='A', file=str(source))
        replanned = self.call(request)
        self.assertEqual(replanned['status'], 'PROPOSALS_READY')
        self.assertEqual(replanned['target_duration_sec'], 36)
        self.assertEqual(replanned['source_name'], edited['source_name'])
        self.assertEqual((self.runs / replanned['run_id'] / 'source.srt').read_bytes(), original)
        self.assertIn('半公尺'.encode(), original)
        self.call(dict(request, source_name=initial['source_name']), 'PLAN_CHANGED')

    def test_previous_uses_timed_txt_but_revision_requires_srt(self):
        source = self.folder / '带时间码.TXT'
        source.write_text('\n'.join(f'[00:{i*4:02}-00:{i*4+4:02}] {line}'
                                    for i, line in enumerate(desk.EXAMPLE)), encoding='utf-8-sig')
        first = self.call({'action': 'plan', 'file': str(source), 'target': 40, 'option': 'A'})
        self.assertEqual(first['timing_basis'], 'transcript')
        self.assertEqual(desk.previous(self.workspace, first), (40, first['source_name'], source.read_bytes()))
        self.call(dict(first, action='revise', old='半米', new='半公尺', option='A'), 'SRT_REQUIRED')
        self.assertEqual(len(list(self.runs.iterdir())), 1)

    def test_untimed_text_does_not_unlock_preview(self):
        source = self.folder / '无时间码.txt'
        source.write_text('\n'.join(desk.EXAMPLE), encoding='utf-8')
        report = self.call({'action': 'plan', 'file': str(source), 'target': 40, 'option': 'A'})
        self.assertEqual(report['status'], 'TIMECODES_REQUIRED')
        self.call(dict(report, action='preview', rights=True, timing=True, option='A'), 'PLAN_REQUIRED')
        self.assertFalse((self.workspace / '.permits').exists())

    def test_preview_requires_two_explicit_true_values_before_media_or_permit(self):
        plan = self.sample()
        saved = snapshot(self.workspace)
        # Omit the media path so even a regression cannot start a real preview.
        for flags in ({}, {'rights': True}, {'timing': True}, {'rights': True, 'timing': False},
                      {'rights': 1, 'timing': True}, {'rights': True, 'timing': 'yes'}):
            with self.subTest(flags=flags):
                request = dict(plan, action='preview', option='B', **flags)
                self.call(request, 'CONSENT_REQUIRED')
        self.assertFalse((self.workspace / '.permits').exists())
        self.assertEqual(saved, snapshot(self.workspace))

    def test_content_address_conflict_keeps_existing_inbox_file(self):
        name = 'studio-' + hashlib.sha256(desk.sample()).hexdigest()[:24] + '.srt'
        same_name = self.inbox / name
        same_name.write_bytes(desk.sample().replace('巡查'.encode(), '观察'.encode()))
        before = snapshot(self.workspace)
        self.call({'action': 'sample', 'target': 40, 'option': 'B'}, 'NAME_CONFLICT')
        self.assertEqual(before, snapshot(self.workspace))

    def test_changed_plan_snapshot_cannot_be_revised(self):
        report = self.sample()
        snap = self.runs / report['run_id'] / 'source.srt'
        snap.write_bytes(snap.read_bytes() + b'\n')
        before = snapshot(self.workspace)
        self.call(dict(report, action='revise', old='半米', new='半公尺', option='A'), 'PLAN_CHANGED')
        self.assertEqual(before, snapshot(self.workspace))

    def test_invalid_file_or_encoding_never_creates_a_job(self):
        for suffix, data, error in (('bin', b'content', 'LOCAL_INPUT_FAILED'),
                                    ('srt', b'', 'LOCAL_INPUT_FAILED'),
                                    ('txt', b'\xff', 'INVALID_TRANSCRIPT'),
                                    ('txt', b'a' * (bridge.MAX_TRANSCRIPT + 1), 'LOCAL_INPUT_FAILED')):
            with self.subTest(suffix=suffix, size=len(data)):
                source = self.folder / ('输入.' + suffix)
                source.write_bytes(data)
                self.call({'action': 'plan', 'file': str(source), 'option': 'B', 'target': 40}, error)
        self.assertEqual(snapshot(self.workspace), {})

    def test_bad_content_does_not_leave_unusable_inbox_files(self):
        for suffix, data in (('.srt', b'missing times'), ('.txt', b'bad\0text'), ('.json', b'{}')):
            with self.subTest(suffix=suffix):
                with self.assertRaisesRegex(bridge.Refused, 'INVALID_TRANSCRIPT'):
                    desk.save_inbox(self.workspace, data, suffix)
                self.assertFalse(list(self.inbox.iterdir()))

    def test_broken_request_is_rejected_without_echoing_its_payload(self):
        for data in (b'{"action":"sample","action":"plan"}', b'private snippet',
                     b' ' * (bridge.MAX_REQUEST + 1)):
            with self.subTest(size=len(data)):
                response = self.call(data, 'LOCAL_INPUT_FAILED')
                self.assertNotIn('private snippet', str(response))
        self.assertEqual(snapshot(self.workspace), {})

    def adapter(self):
        generated = clients.templates(self.workspace)
        tools = json.loads(generated['DeepSeek/tools.json'])
        self.assertEqual([t['function']['name'] for t in tools],
                         ['studio_status', 'studio_demo', 'studio_plan', 'studio_summary', 'studio_preview'])
        spec = json.loads(generated['DeepSeek/dispatch.json'])
        self.assertEqual(Path(spec['command']), Path(sys.executable).resolve())
        return [spec['command'], *spec['args']]

    def test_function_call_dispatch_and_direct_mcp_return_the_same_summary(self):
        command = self.adapter()
        report = self.sample()
        request = {'id': 'call_test.1', 'index': 0, 'type': 'function', 'function': {
            'name': 'studio_summary', 'arguments': json.dumps({'run_id': report['run_id']})}}
        reply = self.call(request, command=command)
        self.assertEqual((reply['role'], reply['tool_call_id']), ('tool', request['id']))
        self.assertIsInstance(reply['content'], str)
        self.assertEqual(json.loads(reply['content']), {k: v for k, v in report.items() if k != 'source_name'})
        self.assertNotIn(desk.EXAMPLE[0], reply['content'])

    def test_function_call_rejects_malformed_envelopes_and_unlisted_tools(self):
        command = self.adapter()
        call = {'id': 'call_1', 'type': 'function', 'function': {'name': 'studio_status', 'arguments': '{}'}}
        for data in (b'{', dict(call, id='line\nbreak'), dict(call, extra='private'),
                     dict(call, function={'name': 'studio_status', 'arguments': {}}),
                     dict(call, function={'name': 'studio_status', 'arguments': '{"a":1,"a":2}'})):
            with self.subTest(data=data):
                self.call(data, 'INVALID_CALL_OR_UNAVAILABLE', command=command)
        for name, error in (('studio_desktop', 'UNKNOWN_TOOL'), ('studio_plan', 'INVALID_ARGUMENTS')):
            event = dict(call, function={'name': name, 'arguments': '{}'})
            reply = self.call(event, command=command)
            self.assertEqual(json.loads(reply['content'])['error'], error)
        self.assertEqual(snapshot(self.workspace), {})


class SingleCaption(unittest.TestCase):
    def test_unique_revision_preserves_bom_line_endings_and_timecodes(self):
        raw = b'\xef\xbb\xbf' + desk.sample().replace(b'\n', b'\r\n')
        expected = raw.replace('半米'.encode(), '半公尺'.encode(), 1)
        self.assertEqual(desk.revise(raw, '半米', '半公尺'), expected)

    def test_index_or_timecode_is_never_a_replacement_target(self):
        for old in ('12', '00:00:00,000', '00:00:48,000', '水位计', '未出现的句子'):
            with self.subTest(old=old):
                with self.assertRaisesRegex(bridge.Refused, 'AMBIGUOUS_TEXT'):
                    desk.revise(desk.sample(), old, '替换')

    def test_ambiguous_overlapping_match_is_rejected(self):
        source = '1\n00:00:00,000 --> 00:00:02,000\n哈哈哈\n'.encode()
        with self.assertRaisesRegex(bridge.Refused, 'AMBIGUOUS_TEXT'):
            desk.revise(source, '哈哈', '一笑')

    def test_invalid_edits_cannot_insert_new_cues(self):
        for new in ('半米', '', ' ', '第一行\n第二行', '-->', '字' * 161, None):
            with self.subTest(new=new):
                with self.assertRaisesRegex(bridge.Refused, 'INVALID_LINE'):
                    desk.revise(desk.sample(), '半米', new)


if __name__ == '__main__':
    unittest.main()
