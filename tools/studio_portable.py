"""Finish a pinned per-user Windows install after the PowerShell preflight."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_agent as agent
from studio_bootstrap import configure_isolated_runtime
from studio_clients import check_bridge, ensure_clients
from studio_environment import outside_source, read_config
from studio_quickstart import run_configure_runtime, run_doctor

ROOT = TOOLS.parent


def check_file(path, digest):
    agent._plain(path)
    with path.open('rb') as s:
        if hashlib.file_digest(s, 'sha256').hexdigest() != digest:
            raise ValueError(f'HASH_MISMATCH: {path.name}')


def verify_pair(root, package):
    agent._directory(root)
    agent._directory(root / 'ffmpeg')
    if {f.name for f in root.iterdir()} != {'ffmpeg', 'LICENSE', 'installed-tools.json'}:
        raise ValueError('MEDIA_DIRECTORY_CHANGED: use a new DVS_PORTABLE_ROOT.')
    if {f.name for f in (root / 'ffmpeg').iterdir()} != {'ffmpeg.exe', 'ffprobe.exe'}:
        raise ValueError('MEDIA_FILES_CHANGED: use a new DVS_PORTABLE_ROOT.')
    agent._plain(root / 'installed-tools.json')
    for entry, digest in package['files'].items():
        name = Path(entry).name
        check_file(root / name if name == 'LICENSE' else root / 'ffmpeg' / name, digest)


def prepare_media(package, dest, archive):
    if os.path.lexists(dest):
        verify_pair(dest, package)
        return 'REUSED'
    if archive is None:
        raise ValueError('OFFLINE_PACKAGE_MISSING: ' + package['name'])
    if not dest.is_absolute() or dest.is_relative_to(ROOT):
        raise ValueError('Expected private runtime directory outside the source tree.')
    agent._plain(archive)
    with TemporaryDirectory(prefix='.media-', dir=dest.parent) as folder:
        scratch = Path(folder)
        raw, mirror = scratch / 'source', scratch / 'staged'
        raw.mkdir()
        with archive.open('rb') as f:
            if (os.fstat(f.fileno()).st_size != package['size']
                    or hashlib.file_digest(f, 'sha256').hexdigest() != package['sha256']):
                raise ValueError('HASH_MISMATCH: media archive.')
            f.seek(0)
            with ZipFile(f) as z:
                for entry, digest in package['files'].items():
                    # Ignore ffplay, documents and all unlisted archive entries.
                    target = raw / Path(entry).name
                    with z.open(entry) as src, target.open('xb') as writer:
                        shutil.copyfileobj(src, writer)
                    check_file(target, digest)
        result = run_configure_runtime(mirror, ffmpeg=str(raw / 'ffmpeg.exe'),
                                       ffprobe=str(raw / 'ffprobe.exe'), preview_only=True)
        if result.get('status') != 'PREVIEW_TOOLS_STAGED':
            raise ValueError('BAD_FFMPEG: pair did not pass the normal preview runtime check.')
        shutil.copyfile(raw / 'LICENSE', mirror / 'LICENSE')
        manifest = mirror / 'installed-tools.json'
        obj = json.loads(manifest.read_bytes())
        for row in obj['files']:
            row['path'] = str(dest / Path(row['path']).relative_to(mirror))
            row['source'] = package['name'] + '#' + Path(row['path']).name
        obj.update(path_prefix=[str(dest / 'ffmpeg')], archive_sha256=package['sha256'],
                   provenance='PINNED_UPSTREAM_ARCHIVE')
        manifest.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
        verify_pair(mirror, package)
        mirror.rename(dest)
    return 'INSTALLED'


def verify_bindings(config, site, media):
    if not os.path.lexists(config):
        return
    agent._plain(config)
    doc = read_config(config)
    required = {'code_root': ROOT, 'python': Path(sys.executable).resolve(),
                'production_root': site / 'work'}
    if media:
        required['installed_runtime'] = media
    for field, expected in required.items():
        raw = doc.get(field) if isinstance(doc, dict) else None
        if not isinstance(raw, str) or Path(raw) != expected:
            raise ValueError(f'CONFIG_CONFLICT: kept existing {config.name} ({field}).')


def speech_state(site):
    from studio_speech_runtime import state
    return state(site)


def inspect_site(site):
    """Read-only startup check. No config writes, downloads, execution of client settings or media."""
    attention = []
    try:
        ensure_clients(site, preserved=attention, create=False)
    except (OSError, ValueError, agent.Refused):
        attention = ['CLIENT_PATH_UNAVAILABLE']
    result = {'speech_check': speech_state(site), 'client_attention': attention, 'preview_ready': False, 'preview_check': 'NOT_INSTALLED'}
    config = site / 'preview.json'
    if not os.path.lexists(config):
        return result
    try:
        media = site.parent.parent / 'ffmpeg-9.0.2'
        verify_bindings(config, site, media)
        package = json.loads((TOOLS / 'portable-lock.json').read_bytes())['preview']
        verify_pair(media, package)
        info = run_doctor(config)
        if (info['overall_status'] != 'READY_OFFLINE_DEMO' or
                info['capabilities']['interview_draft']['status'] != 'PREFLIGHT_REQUIRED' or
                info['capabilities']['appcontainer_sandbox']['status'] != 'NOT_TESTED'):
            raise ValueError('CONFIG_CHECK_FAILED')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
            agent.Refused, subprocess.SubprocessError):
        result.update(preview_check='REPAIR_REQUIRED')
    else:
        result.update(preview_ready=True, preview_check='PREFLIGHT_REQUIRED')
    return result


def setup(site, mode, media_root=None, archive=None, *, speech=False, speech_archive=None,
          speech_model=None, speech_from=None, repair_speech=False):
    if repair_speech and not speech:
        raise ValueError("SPEECH_REPAIR_REQUIRES_SPEECH")
    if not site.is_absolute() or site == site.parent:
        raise ValueError('Use an absolute private site.')
    site = outside_source(site)
    config = site / (mode + '.json')
    workspace = site / 'agents'
    agent._workspace(workspace, create=True)
    media = None
    if mode == 'preview':
        if media_root is None:
            raise ValueError('Missing media root.')
        media = outside_source(media_root)
    verify_bindings(config, site, media)
    state = 'NOT_REQUESTED'
    if media:
        package = json.loads((TOOLS / 'portable-lock.json').read_bytes())['preview']
        state = prepare_media(package, media, archive)
    result = configure_isolated_runtime(config_path=config, runtime_dir=media,
                                        python_exe=sys.executable, work_root=site / 'work')
    if result['status'] != 'READY_OFFLINE_DEMO':
        raise ValueError('Offline configuration did not pass validation.')
    doctor = run_doctor(config)
    preview = doctor['capabilities']['interview_draft']['status']
    if (doctor['overall_status'] != 'READY_OFFLINE_DEMO' or (media and (
            preview != 'PREFLIGHT_REQUIRED' or doctor['capabilities']['appcontainer_sandbox']['status'] != 'NOT_TESTED'))):
        raise ValueError('CONFIG_CHECK_FAILED: inspect the local doctor report.')
    speech_package = "NOT_REQUESTED"
    if speech:
        if mode != "preview":
            raise ValueError("SPEECH_NEEDS_PREVIEW")
        from studio_speech_runtime import install
        speech_package = install(site, speech_archive, speech_model, speech_from, repair=repair_speech)
    attention = []
    clients = ensure_clients(site, preserved=attention)
    names = check_bridge(workspace)
    health = ({'preview_ready': True, 'preview_check': preview, 'client_attention': attention}
              if media else inspect_site(site))
    return {**health, 'status': 'READY_FOR_PREVIEW_PREFLIGHT' if media else 'READY_OFFLINE_DEMO',
            'config_action': result['config_action'], 'config': str(config),
            'media_pair': state, 'media_preflight': preview,
            'client_projects': str(clients), 'inbox': str(workspace / 'inbox'),
            'mcp_tools': names, 'mcp': 'STATUS_CALL_PASSED',
            'speech_check': speech_state(site), 'speech_package': speech_package,
            'models_or_credentials_installed': speech_package in ("INSTALLED", "REPAIRED_WITH_BACKUP"), 'rendered': False,
            'full_studio_runtime': 'OPTIONAL_NOT_INSTALLED',
            'native_review': 'EXTERNAL_SESSION_REQUIRED'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', required=True, type=Path)
    parser.add_argument('--mode', choices=['text', 'preview'], required=True)
    parser.add_argument('--media-root', type=Path)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--speech', action='store_true')
    parser.add_argument('--repair-speech', action='store_true')
    parser.add_argument('--speech-archive', type=Path)
    parser.add_argument('--speech-model', type=Path)
    parser.add_argument('--speech-from', type=Path)
    args = parser.parse_args()
    try:
        result = setup(**vars(args))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, BadZipFile,
            agent.Refused, subprocess.SubprocessError) as exc:
        result = {'status': 'SETUP_FAILED', 'reason': str(exc) or 'Invalid or linked path.'}
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(result['status'] == 'SETUP_FAILED')


if __name__ == '__main__':
    raise SystemExit(main())
