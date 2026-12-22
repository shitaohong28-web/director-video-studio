"""Hash-bound source-sample dispatch; media preparation stays in Reviewer sandbox."""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WORKSPACE / 'tools'))
from workflow_orchestrator import artifact, digest, sha, write


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def select(value, names):
    return {name: value[name] for name in names if name in value}


def source_context(job, source):
    """Select provenance and numeric technical facts, never old creative opinions."""
    import director
    job = Path(job).resolve()
    manifest = read(job / 'job_manifest.json')
    expected_url = director.normalize_url(manifest['source_url'])[0]
    rights = source.get('rights') or {}
    capture = source.get('capture_evidence') or {}
    sample = capture.get('preview') or {}
    if rights.get('editable') is not True or not rights.get('basis'):
        raise ValueError('SOURCE_REVIEW_RIGHTS_REQUIRED')
    for value in [source.get('source_url'), rights.get('source_url'), capture.get('source_url')]:
        if value and director.normalize_url(value)[0] != expected_url:
            raise ValueError('SOURCE_REVIEW_SOURCE_IDENTITY_MISMATCH')
    media = Path(sample.get('path', '')).resolve()
    if not media.is_file() or not sample.get('sha256') or sha(media) != sample['sha256']:
        raise ValueError('SOURCE_REVIEW_SAMPLE_HASH_MISMATCH')
    if capture.get('technical_pass') is not True:
        raise ValueError('SOURCE_REVIEW_TECHNICAL_CONTEXT_REQUIRED')
    quality_path = Path(capture.get('quality_report_path', '')).resolve()
    if not quality_path.is_file():
        raise ValueError('SOURCE_REVIEW_QUALITY_RECEIPT_REQUIRED')
    quality = read(quality_path)
    preview = quality.get('preview') or {}
    if preview.get('sha256') != sample['sha256'] or preview.get('technical_pass') is not True or preview.get('decode_pass') is not True:
        raise ValueError('SOURCE_REVIEW_QUALITY_SAMPLE_MISMATCH')
    duration = preview.get('duration')
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
        raise ValueError('SOURCE_REVIEW_DURATION_REQUIRED')
    technical = select(preview, ['sha256', 'duration', 'decode_pass', 'technical_pass'])
    technical['video'] = select(preview.get('video', {}), ['width', 'height', 'fps', 'frames', 'changing_frames', 'dark_frames', 'pts_gaps_over_50ms'])
    technical['audio'] = select(preview.get('audio', {}), ['codec', 'channels', 'sample_rate', 'rms_dbfs', 'peak_dbfs', 'non_silent'])
    technical['sync'] = select(preview.get('sync', {}), ['stream_start_delta'])
    context = {
        'schema_version': 1, 'kind': 'SOURCE_CAPTURE_CONTEXT', 'source_url': expected_url,
        'sample_sha256': sample['sha256'], 'sample_duration': duration,
        'rights': select(rights, ['origin', 'editable', 'basis', 'statement', 'scope', 'copyright_ownership_claim', 'public_distribution_authorized', 'cloud_media_upload_authorized']),
        'capture': select(capture, ['kind', 'source_title', 'person', 'publisher_observed', 'source_duration_seconds', 'technical_pass', 'technical_scope', 'full_capture_done']),
        'timebase': select(capture.get('timebase', {}), ['kind', 'source_start_observed', 'source_end_observed', 'raw_duration_seconds', 'raw_local_preview_interval', 'frame_exact_source_mapping']),
        'technical_measurements': technical,
        'technical_receipt': artifact(quality_path),
        'human_sync_review': 'PENDING', 'final_approved': False,
        'limitations': ['Technical decode, stream timing and PCM correspondence do not establish perceived lip sync or aesthetic quality.',
                        'This sample does not establish full-source capture, exact URL clock mapping, or a completed story.'],
    }
    return media, context, manifest


def request_source_review(job, source, review_root=None):
    """Create/reuse one standalone workflow; never decode media or spawn an Agent."""
    media, context, manifest = source_context(job, source)
    key = digest({'sample_sha256': context['sample_sha256'], 'source_context_sha256': digest(context)})[:32]
    root = Path(review_root or os.environ.get('VIDEO_SOURCE_REVIEW_ROOT') or os.environ.get('VIDEO_REVIEWER_JOBS') or str(WORKSPACE / 'modules/video-reviewer-agent/jobs')).resolve()
    folder = root / ('source-' + key)
    context_path = folder / 'source-context.json'
    if context_path.is_file():
        if read(context_path) != context: raise ValueError('sealed source context changed')
    else:
        write(context_path, context)
    sys.path.insert(0, str(WORKSPACE / 'modules/video-reviewer-agent'))
    import reviewer
    reviewer.start(media, folder, job=None, review_type='SOURCE_QUALITY_REVIEW',
                   source_context=context_path, defer_prepare=True,
                   director_runtime=(manifest.get('studio_task') or {}).get('director_runtime') or manifest.get('director_runtime'))
    state = read(folder / 'workflow.json')
    if state['rounds'][-1].get('report'):
        proof = reviewer.independent_review_evidence(folder,with_snapshot=True)
        if proof['status'] == 'INDEPENDENT_REVIEW_COMPLETE':
            snapshot=proof.pop('snapshot')
            report=snapshot['report']
            route=snapshot['delivery']
            human = report.get('pending', [])
            needs_human = report['verdict'] != 'PASS' or bool(human) or route.get('state') != 'READY_FOR_HUMAN_REVIEW'
            return {'kind': 'HUMAN_SOURCE_REVIEW' if needs_human else 'DIRECTOR_SOURCE_CAPTURE',
                'review_type':'SOURCE_QUALITY_REVIEW', 'workflow':str(folder),
                'report':snapshot['artifact'], 'sample':artifact(media),
                'source_context':artifact(context_path), 'execution_evidence':proof,
                'independent_review_completed':True, 'source_registered':False,
                'human_sync_review':'PENDING' if needs_human else 'NOT_APPLICABLE_OR_OBSERVED',
                'human_requirements':human, 'final_approved':False,
                'reason':'Only unavailable perception gates are escalated after actual independent review; full source remains unregistered.'}
    action = {
        'kind': 'VIDEO_REVIEWER_DISPATCH', 'review_type': 'SOURCE_QUALITY_REVIEW',
        'workflow': str(folder), 'source_context': artifact(context_path),
        'sample': artifact(media), 'source_registered': False,
        'command': [sys.executable, str(WORKSPACE / 'tools/workflow_orchestrator.py'), 'advance', '--workflow', str(folder)],
        'native_execution_started': False, 'independent_reviewer_pending': True,
        'execution_policy': 'Run advance/media preparation only in the existing no-network local Reviewer sandbox; native claim/spawn/bind/complete remains the Codex bridge.',
        'human_sync_review': 'PENDING', 'final_approved': False,
    }
    return action
