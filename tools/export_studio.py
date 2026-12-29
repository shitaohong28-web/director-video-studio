"""Allowlisted, history-free local source export. Never publishes anything."""
import argparse, hashlib, json, re, os
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
FILES=[
 'public.gitignore','AGENTS.md','README.public.md','Start.html','Demo.html','DEPENDENCIES.md','THIRD_PARTY_NOTICES.md','RELEASE_CHECKLIST.md','start-studio.ps1','setup-windows.ps1',
 'modules/video-director-agent/director.py','modules/video-director-agent/studio_assets.py',
 'modules/video-director-agent/studio_pipeline.py','modules/video-director-agent/source_review.py',
 'modules/video-director-agent/cinematic.py','modules/video-director-agent/topic_guard.py',
 'modules/video-director-agent/work_index.py',
 'modules/video-director-agent/schemas/job_manifest.schema.json',
 'modules/video-reviewer-agent/reviewer.py','modules/video-reviewer-agent/media.py',
 'modules/video-reviewer-agent/media_policy.py','modules/video-reviewer-agent/intelligence.py',
 'modules/video-reviewer-agent/incremental.py','modules/video-reviewer-agent/local_audio.py',
 'modules/video-reviewer-agent/local_segments.py','modules/video-reviewer-agent/local_vlm.py',
 'modules/video-reviewer-agent/perception.py','modules/video-reviewer-agent/text_packet.py',
 'modules/video-reviewer-agent/creative_review.py','modules/video-reviewer-agent/evidence_review.py',
 'modules/video-reviewer-agent/report_commit.py',
 'modules/video-reviewer-agent/cinematic-reference-library/references.json',
 'modules/video-reviewer-agent/cinematic-reference-library/techniques.json',
 'tools/studio_profiles.py','tools/studio_context.py','tools/studio_local.py','tools/install_studio.py','tools/studio_quickstart.py','tools/studio_bootstrap.py','tools/studio_showcase.py','tools/review_capabilities.py',
 'tools/export_studio.py','tools/chunk_cache.py','tools/t04_contract.py','tools/t04_sampling.py',
 'tools/t05_audio_contract.py','tools/t05_audio_observation.py','tools/dialogue_master.py',
 'tools/video_clock.py','tools/pool_retime.py','tools/time_mapping.py','tools/broll_sampling.py',
 'tools/sync_inventory.py','tools/subtitle_guard.py','tools/cut_continuity.py','tools/interview_signals.py','tools/editorial_auto_review.py',
 'tools/plan_drafter.py','tools/story_focus.py','tools/interview_review.py','tools/t19_content_sync.py','tools/director_job_lock.py',
 'tools/evidence_revision.py','tools/revision_transaction.py','tools/revision_write_fence.py',
 'tools/studio_budget.py',
 'tools/studio_knowledge.py','tools/studio_review_context.py',
 'tools/studio_workbench_export.py','tools/studio_workbench_server.py',
 'tools/studio-ui/index.html','tools/studio-ui/styles.css','tools/studio-ui/app.js',
 'tools/video_workflow.py','tools/workflow_orchestrator.py',
 'tools/whisper_paths.py','tools/token_audit.py','tools/node_appcontainer_transport.mjs',
 'tools/local-media-sandbox/launcher.py','tools/local-media-sandbox/probe.py',
 'tools/test_studio_profiles.py','tools/test_studio_context.py',
 'tools/test_r14_long_interview_narrative.py','tools/test_r14_workbench_recovery_and_rework.py',
 'modules/video-director-agent/skill/SKILL.md','modules/video-director-agent/skill/references/edit.md',
 'modules/video-director-agent/skill/references/runtime.md','modules/video-director-agent/skill/references/startup-v1-reference.md',
 'modules/video-reviewer-agent/skill/SKILL.md','modules/video-reviewer-agent/skill/references/director-intelligence.md',
 'modules/video-director-agent/skill/references/capture.md','modules/video-director-agent/skill/references/source-research.md','modules/video-director-agent/skill/references/review-final.md',
 'modules/video-reviewer-agent/WORKFLOW_CONTRACT.md',
 'modules/video-director-agent/browser/edge-cdp.mjs','modules/video-director-agent/browser/edge-window.py',
 'modules/video-director-agent/browser/start-edge.ps1','modules/video-director-agent/browser/handoff-policy.json',
 '.agents/skills/video-director/SKILL.md','.agents/skills/video-reviewer/SKILL.md',
]
FILES += ['profiles/'+n for n in ['README.md','profile.schema.json','default.json','environment.example.json',
 'examples/documentary.example.json','examples/commercial.example.json','examples/short-video.example.json','examples/image-to-video.example.json']]
FILES += ['.codex/agents/'+n+'.toml' for n in ['video-director','video-reviewer','video-editor','video-research','image-to-video']]
FILES += ['modules/video-director-agent/providers/'+n for n in ['README.md','__init__.py','__main__.py','adapter.py','catalog.json']]
FILES += ['tools/workflow-contracts/'+n+'.schema.json' for n in ['dispatch','revision-diff','revision','stage']]
FILES += ['tools/test_export_studio.py','tools/public_smoke.py','tools/test_r16_public_onboarding.py','tools/test_r16_auto_review.py','tools/test_r16_narrative_restructuring.py','tools/test_r16_windows_installer.py','tools/test_r16_astra_review_mode.py','tools/test_r16_workbench_and_showcase.py']
FILES += ['tools/studio_environment.py','tools/studio_media_demo.py','tools/studio_interview_draft.py',
          'tools/studio_options_view.py','tools/subtitle_recheck.py','tools/test_r17_setup.py',
          'tools/test_r17_import.py','tools/test_r17_narrative.py','tools/test_r17_evidence.py',
          'tools/test_r17_integration.py','tools/studio_material_preview.py','tools/studio_preview_evidence.py','tools/interview_captions.py','tools/studio_preview_view.py','tools/test_r17_preview.py']
FILES += ['tools/test_r18_acl_recovery.py','tools/test_r18_alignment.py',
          'tools/test_r18_audio_records.py','tools/test_r18_dialogue.py','tools/test_r18_material.py']
FILES += ['modules/video-director-agent/editorial-quality/v3/'+n+'.md'
          for n in ('ARCHITECTURE','KNOWLEDGE','STORYTELLING','VISUAL_AESTHETICS')]
FILES += ['Setup.cmd','Studio.cmd','prepare-studio.ps1','AGENT_CLIENTS.md',
          'tools/portable-paths.ps1','tools/portable-download.ps1','tools/portable-lock.json',
          'tools/studio_agent.py','tools/studio_agent_preview.py','tools/studio_clients.py',
          'tools/studio_connect.py','tools/studio_portable.py','tools/studio_desktop.py','tools/studio_window.ps1',
          'tools/test_r19_agent.py','tools/test_r19_agent_preview.py','tools/test_r19_connect.py',
          'tools/test_r19_portable.py','tools/test_r19_desktop.py']
FILES += ['tools/studio_speech_runtime.py','tools/speech-lock.json','tools/studio_speech_worker.py',
          'tools/studio_speech.py','tools/studio_speech_view.py','tools/studio_client_check.py',
          'tools/studio_preview_audit.py','tools/test_r20_clients.py','tools/test_r20_preview_audit.py',
          'tools/test_r20_speech.py','tools/test_quote_boundary.py']
FILES += ['tools/test_r21_clients.py', 'tools/test_r21_install.py', 'tools/studio_media_import.py']
FILES += ['tools/test_r21_edit.py', 'tools/test_r21_import.py', 'tools/test_r21_delivery.py']
FILES += ['tools/studio_episode_view.py','tools/check_episode_context.mjs']
FILES += ['Studio.command','MACOS.md','tools/studio_mac.py','tools/studio_mac_runtime.py',
          'tools/studio_mac_guard.py','tools/studio_mac_timeline.py','tools/studio_mac_whisper.py','tools/test_r22_mac.py',
          'tools/test_r22_edit.py','tools/test_r22_review.py','modules/video-reviewer-agent/cut_observations.py']
FILES += ['tools/studio_review_runtime.py','tools/review-lock.json','tools/test_r22_review_install.py']
PUBLIC_NAMES={'README.public.md':'README.md','public.gitignore':'.gitignore'}
DIRS=[]  # New files require explicit source review; never recursively export user additions.
ALLOWED_SUFFIX={'.py','.json','.md','.toml','.mjs','.ps1','.html','.css','.js'}
PATTERNS={
 'machine_path':r'(?i)(?:(?<![a-z0-9\\])[a-z]:[\\/]|/'+'Users'+r'/[^/]+|/'+'home'+r'/[^/]+)',
 'private_profile':r'source-'+'snapshots|rules-'+'ledger|human-' +r'feedback/[^\s]+\.json',
 'credential':r'(?i)(?:sk-(?:proj-)?[a-z0-9_-]{20,}|AIza[a-z0-9_-]{30,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|gh[pousr]_[a-z0-9]{30,})',
 'session_id':r'(?i)\b[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\b',
 'access_token':r'(?i)github_pat_[a-z0-9_]{30,}',
 'private_work':r'(?i)\b[a-z0-9]+-longform-v\d+\b|acceptance/'+'studio-v'+r'\d+-\d{8}',
 'email':r'(?i)[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}',
}

def scan(root):
    """Inspect plain text only. Reject links before traversing directories."""
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or root.is_junction():
        raise ValueError('Expected an existing plain directory')
    root = root.resolve()
    findings = []
    patterns = dict(PATTERNS)
    for i, marker in enumerate(filter(None, os.environ.get('VIDEO_DIRECTOR_PRIVATE_MARKERS', '').split('|'))):
        patterns[f'private_marker_{i}'] = re.escape(marker)
    def fail(error):
        raise error
    for directory, dirs, files in os.walk(root, onerror=fail):
        for name in [*dirs, *files]:
            p = Path(directory) / name
            rel = p.relative_to(root).as_posix()
            if p.is_symlink() or p.is_junction() or not p.resolve().is_relative_to(root):
                findings.append({'file': rel, 'kind': 'reparse'})
                if name in dirs:
                    dirs.remove(name)
                continue
            if name in dirs:
                continue
            if rel not in ('.gitignore', 'Setup.cmd', 'Studio.cmd', 'Studio.command') and p.suffix.lower() not in ALLOWED_SUFFIX:
                findings.append({'file': rel, 'kind': 'unapproved_type'})
                continue
            try:
                text = p.read_text('utf-8-sig')
                if '\0' in text:
                    raise ValueError('binary data')
            except ValueError:
                findings.append({'file': rel, 'kind': 'invalid_text'})
                continue
            for kind, pattern in patterns.items():
                for match in re.finditer(pattern, text):
                    findings.append({'file': rel, 'kind': kind, 'line': text[:match.start()].count('\n')+1})
    return findings


def public_bytes(source, name):
    # Public checkouts never need the development-only release experiments,
    # private workspace labels or pointers to local migration documents.
    data = source.read_bytes()
    if name == 'modules/video-director-agent/director.py':
        data, changed = re.subn(rb'pilot = "[a-z0-9-]+-longform-v\d+" in str\(self.job\).lower\(\)',
                                b'pilot = "review-only-pilot" in str(self.job).lower()', data)
        if changed > 1 or data.count(b'pilot = "review-only-pilot" in str(self.job).lower()') != 1:
            raise ValueError('Unexpected pilot policy. Inspect the Director source before export.')
        # Public builds use the job's own ASR cache and registered transcript only.
        data, count = re.subn(
            rb'(?ms)^        if not \(local / "metadata.json"\).exists\(\):\r?\n'
            rb'            # Only bounded known project cache locations,[^\n]*\n'
            rb'            for project in \[WORKSPACE / name for name in [^\n]*\n'
            rb'(?:                [^\n]*\n){4}', b'', data)
        if count > 1 or b'for project in [WORKSPACE / name for name in' in data:
            raise ValueError('Check for legacy ASR cache paths before export.')
    if name.endswith('/startup-v1-reference.md'):
        data = re.sub('请重制 [^：\\r\\n]+：'.encode(), '请重制 示例人物：'.encode(), data)
    if name == 'tools/studio_local.py':
        data = re.sub(rb",\r?\n +'experiment':'tools/studio_bench\.py'}", b'}', data)
        if b'studio_bench.py' in data:
            raise ValueError('Review private experiment dependency before export.')
    if name.endswith('/v3/KNOWLEDGE.md'):
        data = re.sub('具体导入、代码部署、备份与演练见原工作室[^\\r\\n]*'.encode(), b'', data)
    return data


def export(out):
    out = Path(out).resolve()
    if out.exists():
        raise ValueError('Export target must be new; never replace an existing candidate')
    if out.is_relative_to(ROOT):
        raise ValueError('Export outside the development checkout')
    rows = []
    if DIRS or len(set(FILES)) != len(FILES):
        raise ValueError('Require unique explicit names, no directory exports')
    out.mkdir(parents=True)
    for name in sorted(FILES):
        public_name = PUBLIC_NAMES.get(name, name)
        source = ROOT / name
        if name in PUBLIC_NAMES and not source.exists():
            source = ROOT / public_name
        if not source.is_file() or source.resolve() != source or not source.resolve().is_relative_to(ROOT):
            raise ValueError(f'Absent or indirect source file: {name}')
        dest = out / public_name
        if not dest.resolve().is_relative_to(out):
            raise ValueError('Invalid export path')
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open('xb') as handle:
            handle.write(public_bytes(source, name))
        if public_name == 'Studio.command' and os.name != 'nt':
            dest.chmod(0o755)
        rows.append({'path': public_name, 'sha256': hashlib.sha256(dest.read_bytes()).hexdigest()})
    findings = scan(out)
    manifest = {'schema_version':1, 'kind':'LOCAL_CANDIDATE_NOT_PUBLIC', 'history':'NOT_INCLUDED',
                'license_decision':'NO_LICENSE_GRANTED', 'files':rows, 'scan_findings':findings,
                'status':'SCAN_PASS_PENDING_RELEASE_REVIEW' if not findings else 'BLOCKED_SCAN'}
    (out/'EXPORT_MANIFEST.json').write_text(json.dumps(manifest, indent=2)+'\n', encoding='utf-8')
    return manifest


def verify(root):
    """Check the complete staged tree before Git initialization."""
    root = Path(root)
    findings = scan(root)
    if findings:
        return {'findings':findings}
    manifest = json.loads((root/'EXPORT_MANIFEST.json').read_text('utf-8-sig'))
    expected = {PUBLIC_NAMES.get(name, name) for name in FILES}
    actual = {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}
    if actual != expected | {'EXPORT_MANIFEST.json'}:
        findings.append({'kind':'file_set_mismatch'})
    elif (manifest.get('files') != [{'path':PUBLIC_NAMES.get(n,n),
                                      'sha256':hashlib.sha256((root/PUBLIC_NAMES.get(n,n)).read_bytes()).hexdigest()}
                                     for n in sorted(FILES)]
          or manifest.get('status') != 'SCAN_PASS_PENDING_RELEASE_REVIEW'
          or manifest.get('license_decision') != 'NO_LICENSE_GRANTED'):
        findings.append({'kind':'manifest_mismatch'})
    return {'findings':findings}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    group = p.add_mutually_exclusive_group(required=True)
    for op in ('out','scan','verify'):
        group.add_argument('--'+op)
    a = p.parse_args()
    if a.out:
        value = export(a.out)
    elif a.verify:
        value = verify(a.verify)
    else:
        value = {'findings':scan(a.scan)}
    print(json.dumps(value,ensure_ascii=False))
    if value.get('scan_findings') or value.get('findings'):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
