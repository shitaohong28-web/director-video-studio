"""Offline checks for the per-user installer. No downloads or real tool archives."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_portable as portable


def digest(data):
    return hashlib.sha256(data).hexdigest()


def make_archive(folder, filename, entries):
    archive = folder / filename
    with ZipFile(archive, 'w') as stream:
        for name, data in entries.items():
            stream.writestr(name, data)
    return {
        'name': filename, 'size': archive.stat().st_size, 'sha256': digest(archive.read_bytes()),
        'files': {key: digest(value) for key, value in entries.items()},
        # Even if a future setup attempts to fetch a package in an offline test,
        # there is no absolute URI to request.
        'urls': ['offline'],
    }


@unittest.skipUnless(os.name == 'nt', 'Windows PowerShell 5.1 only')
class PortableSetup(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory(prefix="安装 O'Brien "))
        self.root = Path(scratch).resolve()
        self.source = self.root / '项目 [1]'
        self.home = self.root / '测试 用户'
        self.base = self.root / '安装 & 工具'
        self.cache = self.root / '本地 压缩包'
        for folder in (self.source / 'tools', self.home, self.cache):
            folder.mkdir(parents=True)
        self.setup = self.source / 'prepare-studio.ps1'
        self.start = self.source / 'start-studio.ps1'
        for path in (self.setup, self.start):
            shutil.copyfile(TOOLS.parent / path.name, path)
        for name in ('portable-download.ps1', 'portable-paths.ps1'):
            shutil.copyfile(TOOLS / name, self.source / 'tools' / name)
        self.lock = json.loads((TOOLS / 'portable-lock.json').read_bytes())
        for spec in self.lock.values():
            spec['urls'] = ['offline']
        self.write_lock()
        system = Path(os.environ['SystemRoot']) / 'System32'
        self.shell = system / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
        self.env = {key: value for key, value in os.environ.items() if key.upper() in {
            'SYSTEMROOT', 'WINDIR', 'OS', 'PROCESSOR_ARCHITECTURE', 'PROCESSOR_ARCHITEW6432',
        }}
        self.env.update({k: str(self.home) for k in ('USERPROFILE', 'HOME', 'LOCALAPPDATA', 'APPDATA')})
        self.env.update({k: str(self.root) for k in ('TMP', 'TEMP', 'TMPDIR')})
        self.env.update(PATH=os.pathsep.join((str(system), str(self.shell.parent))),
                        DVS_PORTABLE_ROOT=str(self.base), CODEX_HOME=str(self.home / '.codex'))

    def write_lock(self):
        path = self.source / 'tools' / 'portable-lock.json'
        path.write_text(json.dumps(self.lock), encoding='utf-8')

    def invoke(self, *args, input_data=b'', expected=0):
        cmd = [str(self.shell), '-NoProfile', '-ExecutionPolicy', 'Bypass', *map(str, args)]
        proc = subprocess.run(cmd, env=self.env, cwd=self.root, capture_output=True,
                              input=input_data, timeout=30)
        self.assertEqual(proc.returncode, expected, (proc.stdout, proc.stderr))
        return (proc.stdout + proc.stderr).decode('utf-8', 'replace')

    def blocked(self, reason, *args):
        response = self.invoke('-File', self.setup, *args, expected=2)
        self.assertIn('SETUP_FAILED:', response)
        self.assertIn(reason, response)
        self.assertFalse((self.base / 'sites').exists())

    def test_dry_run_builds_consistent_site_without_writes(self):
        self.env.pop('DVS_PORTABLE_ROOT')
        source_key = digest(str(self.source).lower().encode())[:16]
        for mode, expected in (('Text', ['python']), ('Preview', ['python', 'preview'])):
            with self.subTest(mode=mode):
                plan = json.loads(self.invoke('-File', self.setup, '-Mode', mode, '-DryRun'))
                self.assertIs(plan['network_used'], False)
                self.assertEqual(plan['status'], 'DRY_RUN')
                self.assertEqual(plan['packages'], [self.lock[key]['name'] for key in expected])
                self.assertEqual(Path(plan['config']), Path(plan['cache']).parent / 'sites' / source_key
                                 / (mode.lower() + '.json'))
                self.assertTrue(Path(plan['cache']).is_relative_to(self.home))
                self.assertFalse(Path(plan['cache']).parent.exists())

    def test_quoted_custom_cache_and_override_paths(self):
        plan = json.loads(self.invoke('-File', self.setup, '-Cache', self.cache, '-DryRun'))
        self.assertEqual(Path(plan['cache']), self.cache)
        self.assertTrue(Path(plan['config']).is_relative_to(self.base))
        self.assertFalse(self.base.exists())

    def test_digest_independent_of_host_powershell_utility_module(self):
        # Windows PowerShell can inherit a newer host's module path. Simulate its
        # missing Get-FileHash export without changing any machine modules.
        sample = self.cache / '校验 [1].zip'
        sample.write_bytes(b'synthetic-package')
        code = (
            "$ErrorActionPreference='Stop';"
            "function Get-FileHash { throw 'incompatible utility module' };"
            ". $env:TEST_HELPER;"
            "if (!(Test-StudioDigest $env:TEST_SAMPLE $env:TEST_SHA)){exit 21};"
            "if (Test-StudioDigest $env:TEST_SAMPLE ('0'*64)){exit 22};"
            "[IO.File]::Open($env:TEST_SAMPLE,'Open','ReadWrite','None').Dispose()"
        )
        self.env.update(TEST_HELPER=str(self.source / 'tools' / 'portable-download.ps1'),
                        TEST_SAMPLE=str(sample), TEST_SHA=digest(sample.read_bytes()).upper())
        self.invoke('-Command', code)

    def test_interactive_cancel(self):
        shutil.copyfile(TOOLS.parent / 'Setup.cmd', self.source / 'Setup.cmd')
        cmd = self.shell.parents[2] / 'cmd.exe'
        proc = subprocess.run([cmd, '/d', '/c', 'Setup.cmd'], cwd=self.source, env=self.env,
                              input=b'0\r\n\r\n', capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(b'Cancelled', proc.stdout)
        self.assertFalse(self.base.exists())

    def test_disallows_overlapping_or_relative_roots(self):
        for target, marker in ((self.source / 'nested', 'outside the source tree'),
                               (self.root, 'outside the source tree'),
                               ('relative', 'local absolute path')):
            with self.subTest(target=target):
                self.env['DVS_PORTABLE_ROOT'] = str(target)
                self.blocked(marker, '-DryRun')

    def test_git_root_rejected_before_any_runtime_write(self):
        repo = self.root / 'existing project'
        repo.mkdir()
        self.env['DVS_PORTABLE_ROOT'] = str(repo / 'scratch' / 'studio')
        marker = repo / '.git'
        marker.write_bytes(b'gitdir: alternate')
        self.blocked('PRIVATE_DIRECTORY_REQUIRED', '-Mode', 'Text')
        self.assertFalse((repo / 'scratch').exists())
        marker.unlink()
        marker.mkdir()
        self.blocked('PRIVATE_DIRECTORY_REQUIRED', '-Mode', 'Text')
        self.assertEqual(list(repo.iterdir()), [marker])

    def test_partial_cannot_append_to_another_file(self):
        part = self.base / 'archives' / (self.lock['python']['name'] + '.part')
        part.parent.mkdir(parents=True)
        other = self.root / 'unrelated'
        other.write_bytes(b'original')
        part.hardlink_to(other)
        self.blocked('LINKED_PARTIAL', '-Mode', 'Text', '-Download')
        self.assertEqual(other.read_bytes(), b'original')
        self.assertTrue(part.samefile(other))

    def test_rejects_ambiguous_unsupported_setup(self):
        self.blocked('either -Cache', '-Cache', self.cache, '-Download')
        self.env.pop('PROCESSOR_ARCHITEW6432', None)
        self.env['PROCESSOR_ARCHITECTURE'] = 'ARM64'
        self.blocked('WINDOWS_X64_REQUIRED', '-DryRun')
        self.assertFalse(self.base.exists())

    def test_offline_misses_do_not_consume_partial_archive(self):
        part = self.cache / (self.lock['python']['name'] + '.part')
        part.write_bytes(b'unfinished')
        self.blocked('OFFLINE_PACKAGE_MISSING', '-Cache', self.cache)
        self.assertEqual(part.read_bytes(), b'unfinished')
        self.assertEqual(list(self.cache.iterdir()), [part])

    def test_corrupt_cache_is_preserved_and_cannot_install(self):
        bad = self.cache / self.lock['python']['name']
        bad.write_bytes(b'wrong bytes')
        self.blocked('HASH_MISMATCH', '-Cache', self.cache)
        self.assertEqual(bad.read_bytes(), b'wrong bytes')
        self.assertFalse(any(self.base.glob('*python*')))

    def test_busy_lock_prevents_setup_and_unlock_allows_retry(self):
        self.base.mkdir()
        lock = self.base / 'setup.lock'
        lock.write_bytes(b'preserve')
        with lock.open('rb'):
            self.blocked('SETUP_BUSY_OR_DENIED', '-Cache', self.cache)
        self.blocked('OFFLINE_PACKAGE_MISSING', '-Cache', self.cache)
        self.assertEqual(lock.read_bytes(), b'preserve')

    def test_lock_metadata_is_checked_before_extraction(self):
        for key, val in (('name', '../other.zip'), ('size', 0), ('sha256', 'x')):
            with self.subTest(key=key):
                original = self.lock['python'][key]
                self.lock['python'][key] = val
                self.write_lock()
                self.blocked('Invalid package lock', '-Cache', self.cache)
                self.lock['python'][key] = original

    def test_rejects_extra_files_in_extracted_archive(self):
        spec = make_archive(self.cache, 'example.zip', {'example.txt': b'a', 'extra.txt': b'b'})
        del spec['files']['extra.txt']
        self.lock['python'] = spec
        self.write_lock()
        self.blocked('PYTHON_FILES_CHANGED', '-Mode', 'Text', '-Cache', self.cache)
        self.assertFalse(any(self.base.glob('python-*')))

    def test_cache_must_match_declared_size_as_well_as_hash(self):
        spec = make_archive(self.cache, 'example.zip', {'sample.txt': b'first'})
        spec['size'] += 1
        self.lock['python'] = spec
        self.write_lock()
        self.blocked('SIZE_MISMATCH', '-Cache', self.cache)
        self.assertFalse(any(self.base.glob('*python*')))

    def test_empty_source_list_rejected_before_creating_download_cache(self):
        self.lock['python']['urls'] = ['', None]
        self.write_lock()
        self.blocked('No package sources', '-Download')
        self.assertFalse((self.base / 'archives').exists())

    def test_corrupt_complete_partial_quarantined_without_fetching(self):
        # A full-length partial file skips the request loop. No real URL in this copy.
        cache = self.base / 'archives'
        cache.mkdir(parents=True)
        spec = make_archive(self.cache, 'example.zip', {'sample.txt': b'a'})
        self.lock['python'] = spec
        self.write_lock()
        part = cache / 'example.zip.part'
        raw = b'!' * spec['size']
        part.write_bytes(raw)
        self.blocked('HASH_MISMATCH', '-Mode', 'Text', '-Download')
        self.assertEqual(part.read_bytes(), raw)
        self.assertFalse((self.base / 'setup.lock').exists())
        plan = json.loads(self.invoke('-File', self.setup, '-Mode', 'Text', '-Download', '-DryRun'))
        self.assertTrue(plan['can_quarantine'])
        recovered = json.loads(self.invoke('-File', self.setup, '-Mode', 'Text', '-Download',
                                           '-QuarantinePartial', '-ExpectedPlan', plan['plan_id']))
        self.assertEqual(recovered['status'], 'PARTIAL_QUARANTINED')
        self.assertFalse(recovered['network_used'])
        rejected, = cache.iterdir()
        self.assertTrue(rejected.name.startswith(part.name + '.rejected-'))
        self.assertEqual(rejected.read_bytes(), raw)
        self.assertFalse(any(self.base.glob('*python*')))

    def test_file_hashes_checked_even_when_zip_matches_lock(self):
        spec = make_archive(self.cache, 'example.zip', {'example.txt': b'changed'})
        spec['files']['example.txt'] = digest(b'expected')
        self.lock['python'] = spec
        self.write_lock()
        self.blocked('PYTHON_HASH_MISMATCH', '-Mode', 'Text', '-Cache', self.cache)
        self.assertFalse(any(self.base.glob('python-*')))

    def test_staged_runtime_is_checked_again_on_retry(self):
        # A missing second package must leave no partial installation or setup lock.
        self.lock['python'] = make_archive(self.cache, 'example.zip', {'example.txt': b'first'})
        self.write_lock()
        self.blocked('OFFLINE_PACKAGE_MISSING', '-Cache', self.cache)
        self.assertFalse(self.base.exists())
        # Simulate a prior text installation. A retry must revalidate its bytes.
        runtime = self.base / 'python-3.14.11'
        runtime.mkdir(parents=True)
        marker = runtime / 'example.txt'
        marker.write_bytes(b'first')
        self.blocked('OFFLINE_PACKAGE_MISSING', '-Cache', self.cache)
        self.assertEqual(marker.read_bytes(), b'first')
        self.assertFalse((self.base / 'setup.lock').exists())
        marker.write_bytes(b'changed')
        self.blocked('PYTHON_HASH_MISMATCH', '-Cache', self.cache)
        self.assertEqual(marker.read_bytes(), b'changed')
        self.assertEqual(list(self.base.glob('python-*')), [runtime])

    def test_process_environment_restored_even_when_preview_fails(self):
        self.lock['python'] = make_archive(self.cache, 'example.zip', {'example.txt': b'first'})
        self.write_lock()
        self.env.update(TEST_SETUP=str(self.setup), TEST_CACHE=str(self.cache),
                        VIDEO_DIRECTOR_PYTHON='previous', PYTHONPATH='previous')
        out = self.invoke('-Command', """
            & $env:TEST_SETUP -Cache $env:TEST_CACHE
            if ($LASTEXITCODE -ne 2 -or $env:PYTHONPATH -ne 'previous' -or
                $env:VIDEO_DIRECTOR_PYTHON -ne 'previous' -or $env:VIDEO_DIRECTOR_HOME) { exit 3 }
            exit 0
        """)
        self.assertIn('OFFLINE_PACKAGE_MISSING', out)

    def test_launcher_does_not_fall_back_to_system_python(self):
        self.env['VIDEO_DIRECTOR_PYTHON'] = 'unavailable'
        msg = self.invoke('-File', self.start, 'portable', 'paths', expected=1)
        self.assertIn('PORTABLE_MISSING', msg)
        self.assertFalse(self.base.exists())


class SyntheticMediaPackage(unittest.TestCase):
    """Use inert bytes and stub the executable probe. No native media coverage claimed."""
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory(prefix='打包 测试 '))
        self.root = Path(scratch).resolve()
        self.enterContext(patch.dict(os.environ, {key: str(self.root) for key in
                          ('HOME', 'USERPROFILE', 'CODEX_HOME', 'LOCALAPPDATA', 'APPDATA', 'TEMP', 'TMP')}))
        self.dest = self.root / 'staged'
        self.archive = self.root / 'package.zip'
        spec = make_archive(self.root, self.archive.name, {
            'package/bin/ffmpeg.exe': b'fake sample', 'package/bin/ffprobe.exe': b'fake probe',
            'package/LICENSE': b'example license', 'package/docs/ignored.txt': b'unlisted',
        })
        del spec['files']['package/docs/ignored.txt']
        self.spec = spec
        self.probe = self.enterContext(patch.object(portable, 'run_configure_runtime', autospec=True))
        self.probe.side_effect = self.fake_stage

    def fake_stage(self, directory, *, ffmpeg, ffprobe, preview_only):
        self.assertIs(preview_only, True)
        self.assertEqual({p.name for p in Path(ffmpeg).parent.iterdir()},
                         {'ffmpeg.exe', 'ffprobe.exe', 'LICENSE'})
        files = []
        (directory / 'ffmpeg').mkdir(parents=True)
        for source in (ffmpeg, ffprobe):
            target = directory / 'ffmpeg' / Path(source).name
            shutil.copyfile(source, target)
            files.append({'path': str(target), 'sha256': digest(target.read_bytes())})
        (directory / 'installed-tools.json').write_text(json.dumps({'files': files}), encoding='utf-8')
        return {'status': 'PREVIEW_TOOLS_STAGED'}

    def test_custom_client_templates_remain_independent_of_local_runtime(self):
        site = self.root / 'sites' / 'studio'
        targets = portable.ensure_clients(site)
        first = targets / 'Gemini' / 'GEMINI.md'
        second = targets / 'VS-Code' / '.vscode' / 'mcp.json'
        first.write_text('customized', encoding='utf-8')
        second.write_bytes(b'{"servers":{"director-video":{"command":"custom"}}}')
        (targets / 'MCP' / 'server.json').unlink()
        preserved = []
        portable.ensure_clients(site, preserved=preserved)
        self.assertCountEqual(preserved, ['Gemini/GEMINI.md', 'VS-Code/.vscode/mcp.json'])
        health = portable.inspect_site(site)
        self.assertCountEqual(health['client_attention'], preserved)
        self.assertEqual(health['preview_check'], 'NOT_INSTALLED')
        self.assertFalse(health['preview_ready'])
        self.assertTrue((targets / 'MCP' / 'server.json').exists())
        self.assertEqual(first.read_bytes(), b'customized')
        self.assertEqual(json.loads(second.read_bytes())['servers']['director-video']['command'], 'custom')

    def test_check_does_not_advertise_a_broken_preview(self):
        site = self.root / 'sites' / 'studio'
        clients = portable.ensure_clients(site)
        media = self.root / 'ffmpeg-9.0.2'
        config = site / 'preview.json'
        config.write_bytes(b'not-json')
        (clients / 'Gemini' / 'GEMINI.md').unlink()
        status = portable.inspect_site(site)
        self.assertEqual(status['preview_check'], 'REPAIR_REQUIRED')
        self.assertFalse(status['preview_ready'])
        self.assertEqual(status['client_attention'], ['Gemini/GEMINI.md'])
        self.assertFalse((clients / 'Gemini' / 'GEMINI.md').exists())
        self.assertEqual(config.read_bytes(), b'not-json')
        config.write_text(json.dumps({'code_root': str(portable.ROOT), 'python': sys.executable,
                                      'production_root': str(site / 'work'), 'installed_runtime': str(media)}),
                          encoding='utf-8')
        with patch.object(portable, 'run_doctor', autospec=True) as doctor:
            self.assertFalse(portable.inspect_site(site)['preview_ready'])
            doctor.assert_not_called()
            with patch.object(portable, 'verify_pair', autospec=True) as pair:
                doctor.return_value = {'overall_status': 'READY_OFFLINE_DEMO', 'capabilities': {
                    'interview_draft': {'status': 'PREFLIGHT_REQUIRED'},
                    'appcontainer_sandbox': {'status': 'NOT_TESTED'}}}
                self.assertTrue(portable.inspect_site(site)['preview_ready'])
                self.assertEqual(pair.call_args.args[0], media)
                doctor.return_value['capabilities']['interview_draft']['status'] = 'MISSING'
                self.assertFalse(portable.inspect_site(site)['preview_ready'])

    def test_manifest_rebased_and_tools_reused_without_reextracting(self):
        self.assertEqual(portable.prepare_media(self.spec, self.dest, self.archive), 'INSTALLED')
        data = json.loads((self.dest / 'installed-tools.json').read_bytes())
        self.assertEqual(data['archive_sha256'], self.spec['sha256'])
        self.assertEqual(data['path_prefix'], [str(self.dest / 'ffmpeg')])
        self.assertEqual((self.dest / 'LICENSE').read_bytes(), b'example license')
        for row in data['files']:
            path = Path(row['path'])
            self.assertEqual(path.parent, self.dest / 'ffmpeg')
            self.assertEqual(row['source'], 'package.zip#' + path.name)
            self.assertEqual(row['sha256'], digest(path.read_bytes()))
        self.assertEqual(portable.prepare_media(self.spec, self.dest, None), 'REUSED')
        self.probe.assert_called_once()

    def test_archive_and_extracted_bytes_are_verified_before_probe(self):
        for field in ('size', 'sha256', 'files'):
            with self.subTest(field=field):
                spec = self.spec.copy()
                if field == 'size':
                    spec['size'] += 1
                elif field == 'sha256':
                    spec[field] = digest(b'changed')
                else:
                    spec[field] = {**spec[field], 'package/bin/ffprobe.exe': digest(b'changed')}
                with self.assertRaisesRegex(ValueError, 'HASH_MISMATCH'):
                    portable.prepare_media(spec, self.dest, self.archive)
                self.assertFalse(self.dest.exists())
                self.probe.assert_not_called()

    def test_failed_probe_leaves_no_half_published_runtime(self):
        self.probe.side_effect = None
        self.probe.return_value = {'status': 'FAILED'}
        with self.assertRaisesRegex(ValueError, 'BAD_FFMPEG'):
            portable.prepare_media(self.spec, self.dest, self.archive)
        self.assertEqual(list(self.root.iterdir()), [self.archive])

    def test_existing_runtime_drift_blocks_reuse_and_preserves_files(self):
        portable.prepare_media(self.spec, self.dest, self.archive)
        changed = self.dest / 'ffmpeg' / 'ffprobe.exe'
        changed.write_bytes(b'modified')
        with self.assertRaisesRegex(ValueError, 'HASH_MISMATCH'):
            portable.prepare_media(self.spec, self.dest, self.archive)
        self.assertEqual(changed.read_bytes(), b'modified')
        self.probe.assert_called_once()

    def test_configuration_bound_to_a_different_installation_is_kept(self):
        config = self.root / 'preview.json'
        raw = json.dumps({'code_root': str(self.root / 'older')}).encode()
        config.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, 'CONFIG_CONFLICT'):
            portable.verify_bindings(config, self.root, self.dest)
        self.assertEqual(config.read_bytes(), raw)


class FullReviewStartup(unittest.TestCase):
    def run_probe(self, results):
        import studio_bootstrap as setup
        with tempfile.TemporaryDirectory() as path, patch.object(
                setup.subprocess, 'run', side_effect=results) as child:
            result = setup._vendor_probe(sys.executable, Path(path))
        return result, child.call_args_list

    def test_cold_import_gets_one_bounded_retry(self):
        out, calls = self.run_probe([subprocess.TimeoutExpired('python', 15),
                                     subprocess.CompletedProcess([], 0, '11.3.0 2.2.6 4.12.0', '')])
        self.assertTrue(out['ok'], out)
        self.assertEqual([c.kwargs['timeout'] for c in calls], [15, 45])
        self.assertEqual(calls[0].args, calls[1].args)

    def test_repeated_timeout_stops_without_claiming_ready(self):
        out, calls = self.run_probe([subprocess.TimeoutExpired('python', n) for n in (15, 45)])
        self.assertFalse(out['ok'])
        self.assertEqual(len(calls), 2)
        self.assertIn('超时', out['summary'])
        self.assertNotIn('import sys', out['summary'])

    def test_missing_dependency_is_reported_immediately(self):
        out, calls = self.run_probe([subprocess.CompletedProcess([], 1, '', 'missing cv2')])
        self.assertFalse(out['ok'])
        self.assertEqual(out['summary'], 'missing cv2')
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
