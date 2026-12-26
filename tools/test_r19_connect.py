"""Offline client registration matrix. Every process uses a disposable account."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_clients
import studio_connect as connect

COMMAND = [sys.executable, '-B', '-E', '-s', '-X', 'utf8', str(TOOLS / 'studio_connect.py')]
FIXTURE = '仅供隔离测试的旧设置'
CLIENTS = {
    'antigravity': ('.gemini/config/mcp_config.json', 'mcpServers'),
    'gemini': ('.gemini/settings.json', 'mcpServers'),
    'codex': ('.codex/config.toml', 'mcp_servers'),
    'claude': ('.mcp.json', 'mcpServers'),
    'vscode': ('.vscode/mcp.json', 'servers'),
}


def tree(root):
    return {item.relative_to(root): (item.stat().st_mtime_ns, item.read_bytes() if item.is_file() else None)
            for item in root.rglob('*')}


class ClientRegistration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="接入 O'Brien & ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / '测试 用户'
        self.project = self.root / "用户的 Project's"
        self.workspace = self.root / 'site' / 'agents'
        for folder in (self.home, self.project, self.workspace / 'inbox', self.workspace / 'runs'):
            folder.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if k.upper() in ('SYSTEMROOT', 'WINDIR')}
        self.env.update({k: str(self.home) for k in ('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA')})
        self.env.update({k: str(self.root) for k in ('TMP', 'TEMP', 'TMPDIR')})

    def test_codex_home_overrides_only_codex(self):
        special = self.root / '其他账户'
        special.mkdir()
        env = dict(self.env, CODEX_HOME=str(special))
        result = self.cli('codex', '--apply', env=env, status='APPLIED')
        self.assertEqual(Path(result['target']), special / 'config.toml')
        self.assertFalse((self.home / '.codex').exists())
        self.cli('codex', '--apply', env=dict(env, CODEX_HOME='relative'), status='BLOCKED')
        self.cli('codex', '--apply', env=env, status='UNCHANGED')

    def cli(self, name, *extra, status, project=None, workspace=None, env=None):
        args = [*COMMAND, name, '--workspace', str(workspace or self.workspace)]
        if project is not None:
            args += ['--project', str(project)]
        response = subprocess.run([*args, *extra], cwd=self.root, timeout=20,
                                  env=self.env if env is None else env, capture_output=True)
        self.assertNotIn(FIXTURE.encode(), response.stdout + response.stderr)
        self.assertEqual(response.stderr, b'')
        self.assertEqual(response.returncode, 2 if status == 'BLOCKED' else 0, response.stdout)
        result = json.loads(response.stdout)
        self.assertEqual((result['client'], result['status']), (name, status), result)
        if result['target'] is not None:
            self.assertTrue(Path(result['target']).is_relative_to(self.root))
        return result

    def entry(self, name):
        spec = studio_clients.server_spec(self.workspace)
        if name in ('claude', 'vscode'):
            spec['type'] = 'stdio'
        return spec

    @staticmethod
    def read(path):
        text = path.read_text('utf-8-sig')
        return tomllib.loads(text) if path.suffix == '.toml' else json.loads(text)

    def test_five_clients_preview_create_and_repeat(self):
        for name, (relative, section) in CLIENTS.items():
            with self.subTest(name=name):
                project = self.project if name in ('claude', 'vscode') else None
                path = (project or self.home) / relative
                before = tree(self.root)
                result = self.cli(name, project=project, status='DRY_RUN')
                self.assertEqual(result['action'], 'CREATE')
                self.assertEqual(Path(result['target']), path)
                self.assertEqual(tree(self.root), before)
                applied = self.cli(name, '--apply', project=project, status='APPLIED')
                self.assertIsNone(applied['backup'])
                self.assertTrue(applied['rollback'])
                self.assertEqual(self.read(path), {section: {'director-video': self.entry(name)}})
                before = tree(self.root)
                self.cli(name, '--apply', project=project, status='UNCHANGED')
                self.assertEqual(tree(self.root), before)
        self.assertFalse((self.home / '.agents').exists())

    def test_merge_existing_configs_preserve_data_and_rollback(self):
        for name, (relative, section) in CLIENTS.items():
            with self.subTest(name=name):
                project = self.project if name in ('claude', 'vscode') else None
                path = (project or self.home) / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if name == 'codex':
                    old = f'# comment\r\ntitle = "{FIXTURE}"\r\n[mcp_servers.other]\r\ncommand = "keep"'.encode()
                else:
                    # Nested decoy keys, escaped key and a long decimal must survive verbatim.
                    key = '\\u006dcpServers' if section == 'mcpServers' else section
                    old = ('\ufeff{\r\n "nested":{"' + section + '":1}, "title":"' + FIXTURE +
                           '", "amount":1.2345678901234567890, "' + key +
                           '" : { "other":{"command":"keep"} }\r\n}\r\n').encode()
                path.write_bytes(old)
                previous = self.read(path)
                before = tree(self.root)
                result = self.cli(name, project=project, status='DRY_RUN')
                self.assertEqual(result['action'], 'MERGE')
                self.assertEqual(tree(self.root), before)
                result = self.cli(name, '--apply', project=project, status='APPLIED')
                backup = Path(result['backup'])
                self.assertTrue(backup.is_relative_to(path.parent))
                self.assertEqual(backup.read_bytes(), old)
                self.assertTrue(result['rollback'])
                if name == 'codex':
                    self.assertTrue(path.read_bytes().startswith(old))
                else:
                    self.assertIn(b'1.2345678901234567890', path.read_bytes())
                    self.assertTrue(path.read_bytes().startswith(b'\xef\xbb\xbf'))
                expected = self.read(path)
                self.assertEqual(expected[section].pop('director-video'), self.entry(name))
                self.assertEqual(expected, previous)
                before = tree(self.root)
                self.cli(name, '--apply', project=project, status='UNCHANGED')
                self.assertEqual(tree(self.root), before)
                backup.replace(path)
                self.assertEqual(path.read_bytes(), old)

    def test_prepared_project_defaults(self):
        folder = self.workspace.parent / 'clients'
        templates = studio_clients.templates(self.workspace)
        for name, sub in [('claude', 'Claude-Code'), ('vscode', 'VS-Code')]:
            key = sub + '/' + CLIENTS[name][0]
            path = folder / key
            path.parent.mkdir(parents=True)
            path.write_bytes(templates[key])
            before = tree(self.root)
            result = self.cli(name, '--apply', status='UNCHANGED')
            self.assertEqual(Path(result['target']), path)
            self.assertEqual(tree(self.root), before)

    def test_conflicts_and_damage_never_overwritten_or_echoed(self):
        for name, cases in {
            'gemini': [b'', b'   ', b'\xff', b'[]', b'{"x":NaN}', b'{"x":1,"x":2}',
                       b'{"mcpServers":[]}', b'{"mcpServers":{"other":false}}',
                       b'{"mcpServers":{"Director-Video":{}}}',
                       ('{"mcpServers":{"director-video":{"command":"' + FIXTURE + '"}}}').encode(),
                       ('{"title":"' + FIXTURE + '"').encode()],
            'codex': [b'', b'\r\n ', b'[invalid', b'mcp_servers = {other = {command = "keep"}}',
                      b'mcp_servers = false', b'[[mcp_servers.other]]',
                      ('[mcp_servers.director-video]\ncommand="' + FIXTURE + '"').encode()],
        }.items():
            path = self.home / CLIENTS[name][0]
            path.parent.mkdir(parents=True, exist_ok=True)
            for index, data in enumerate(cases):
                with self.subTest(name=name, case=index):
                    path.write_bytes(data)
                    before = tree(self.root)
                    self.cli(name, '--apply', status='BLOCKED')
                    self.assertEqual(tree(self.root), before)

    def test_scope_and_path_checks(self):
        before = tree(self.root)
        for path in ('site/agents', self.workspace.parent, self.workspace / '..' / 'agents'):
            self.cli('gemini', '--apply', workspace=path, status='BLOCKED')
        for path in ('.', self.workspace / 'inbox', self.project / 'missing', self.project.anchor):
            self.cli('vscode', '--apply', project=path, status='BLOCKED')
        self.cli('codex', '--apply', project=self.project, status='BLOCKED')
        self.cli('gemini', '--apply', env=dict(self.env, USERPROFILE='', HOME=''), status='BLOCKED')
        response = subprocess.run([*COMMAND, 'gemini', '--workspace', str(self.workspace), '--app'],
                                  cwd=self.root, env=self.env, capture_output=True, timeout=20)
        self.assertNotEqual(response.returncode, 0)
        self.assertEqual(tree(self.root), before)

    def test_config_hard_link_is_preserved(self):
        file = self.project / '.mcp.json'
        file.write_bytes(b'{}')
        independent = self.root / 'other'
        try:
            os.link(file, independent)
        except PermissionError:
            self.skipTest('Host denies creation of a hard-link fixture')
        before = tree(self.root)
        self.cli('claude', '--apply', project=self.project, status='BLOCKED')
        self.assertEqual(tree(self.root), before)

    def test_existing_lock_is_preserved(self):
        lock = self.project / '.director-video.lock'
        lock.mkdir()
        (lock / 'new').write_text(FIXTURE, 'utf-8')
        before = tree(self.root)
        self.cli('claude', '--apply', project=self.project, status='BLOCKED')
        self.assertEqual(tree(self.root), before)

    def test_linked_parent_cannot_redirect_user_or_project(self):
        other = self.root / 'unrelated'
        other.mkdir()
        for name, path, project in [('antigravity', self.home / '.gemini', None),
                                    ('vscode', self.project / '.vscode', self.project)]:
            try:
                if os.name == 'nt':
                    import _winapi
                    _winapi.CreateJunction(str(other), str(path))
                else:
                    path.symlink_to(other, target_is_directory=True)
            except PermissionError:
                self.skipTest('Host denies creation of a linked-directory fixture')
            self.cli(name, '--apply', project=project, status='BLOCKED')
            self.assertEqual(list(other.iterdir()), [])

    def test_racing_edits_and_failed_publish_retain_originals(self):
        path = self.project / '.mcp.json'
        old = b'{"existing":true}'
        edit = b'{"concurrent":true}'
        real_move = connect.move_new
        for race in ('changed', 'occupied', 'unwritable', 'late_create', 'cannot_backup', 'stage_changed'):
            with self.subTest(race=race):
                path.unlink(missing_ok=True)
                if race != 'late_create':
                    path.write_bytes(old)

                def contested_move(source, dest):
                    if source == path and race == 'changed':
                        path.write_bytes(edit)
                    if source == path and race == 'cannot_backup':
                        raise PermissionError(FIXTURE)
                    if source == path and race == 'stage_changed':
                        (path.parent / '.director-video.lock' / 'new').write_bytes(edit)
                    if source.name == 'new':
                        if race == 'unwritable':
                            raise PermissionError(FIXTURE)
                        if race in ('occupied', 'late_create'):
                            path.write_bytes(edit)
                    real_move(source, dest)

                with patch.object(connect, 'move_new', contested_move), patch.dict(os.environ, self.env, clear=True):
                    result = connect.connect('claude', self.workspace, self.project, apply=True)
                self.assertEqual(result['status'], 'BLOCKED')
                self.assertNotIn(FIXTURE, str(result))
                self.assertEqual(path.read_bytes(), edit if race in ('changed', 'occupied', 'late_create') else old)
                self.assertFalse((self.project / '.director-video.lock').exists())
                if race == 'occupied':
                    self.assertEqual(Path(result['backup']).read_bytes(), old)
                else:
                    self.assertIsNone(result['backup'])

    def test_missing_section_and_identical_command_with_extra_fields(self):
        path = self.home / CLIENTS['gemini'][0]
        path.parent.mkdir()
        path.write_bytes(b'{  "other" : [null, 2, "keep"]  }')
        self.cli('gemini', '--apply', status='APPLIED')
        settings = self.read(path)
        self.assertEqual(settings['other'], [None, 2, 'keep'])
        settings['mcpServers']['director-video']['env'] = {'keep': FIXTURE}
        path.write_text(json.dumps(settings, ensure_ascii=False), 'utf-8')
        before = tree(self.root)
        self.cli('gemini', '--apply', status='BLOCKED')
        self.assertEqual(tree(self.root), before)


if __name__ == '__main__':
    unittest.main()
