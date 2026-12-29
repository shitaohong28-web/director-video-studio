"""Asset applicability adapters for the existing Director/P0/Chunk pipeline.

No model client, alternative state machine, render engine or approval path.
"""
from __future__ import annotations
import argparse, json, os, sys, time
from pathlib import Path
import director as vd


def _speech_required(brief):
    from studio_assets import audio_requires_speech_review
    return (brief.get('content_profile') != 'non_dialogue' or audio_requires_speech_review(brief)
        or any(row['kind'] == 'video' and row.get('content_profile') in {'dialogue', 'unknown'} for row in brief['assets']))


def register_asset_speech(d):
    """Map real supplied evidence to the actual prepared pool; no ASR inference."""
    from studio_assets import speech_rows
    source = vd.read(d.job / 'source_manifest.json')
    brief = d.m['studio_task']['brief']
    for asset in brief['assets']:
        if asset['kind'] == 'audio' and (asset['role'] == 'narration' or asset['content_profile'] != 'non_dialogue'):
            if source.get('audio_tracks_embedded') is not True or not asset['gain']:
                raise vd.DirectorError('Speech transcript cannot be registered against an unmixed silent pool')
            from t05_audio_contract import pool_mix_binding
            pool_mix_binding(vd.read(d.job / vd.p0.PLAN_NAME), source)
            break
    cache = d.job / 'cache/asr' / source['sha256']
    if (cache / 'metadata.json').is_file():
        vd.p0.command_cache_asr(argparse.Namespace(project=str(d.job),source=source['media_path'],
            force=False,segments=None,words=None))
        return cache
    mapping = {row['asset_id']: row for row in source.get('mapping', []) + source.get('audio_mapping', [])}
    required = [row for row in brief['assets'] if
        (row['kind'] == 'video' and row.get('content_profile', brief['content_profile']) != 'non_dialogue') or
        (row['kind'] == 'audio' and (row['role'] == 'narration' or row['content_profile'] != 'non_dialogue'))]
    missing = [row['id'] for row in required if not row.get('speech_transcript')]
    if not required or missing:
        d.m['next_action'] = {'kind': 'LOCAL_ASR_REQUIRED' if required else 'CONTENT_PROFILE_REQUIRED', 'missing_supplied_transcripts': missing,
            'reason': 'Reuse local Whisper explicitly, or intake hash-bound supplied segments/words; no speech waiver',
            'command': [sys.executable, str(vd.MODULE / 'director.py'), 'transcribe', '--job', str(d.job)],
            'source_sha256': source['sha256']}
        d.state('PLANNING', '语音素材需要原转录缓存；显式转录完成后 resume 可继续')
        return None
    segments, words, provenance = [], [], []
    for asset in required:
        row = mapping[asset['id']]
        if asset['kind'] == 'audio':
            offset = row['program_in_sec'] - asset['in_sec']
        else:
            if row.get('audio_treatment') != 'preserved_source':
                raise vd.DirectorError('Declared dialogue must preserve the source speech before transcription')
            offset = row['source_pool_in_sec'] - asset['in_sec']
        supplied_segments, supplied_words = speech_rows(asset)
        segments.extend({**speech, 'start': round(speech['start'] + offset, 6),
                         'end': round(speech['end'] + offset, 6)} for speech in supplied_segments)
        words.extend({**word, 'start': round(word['start'] + offset, 6),
                      'end': round(word['end'] + offset, 6)} for word in supplied_words)
        provenance.append({'asset_id': asset['id'], **asset['speech_transcript']})
    supplied_dir = d.job / 'research/supplied-speech'
    vd.write(supplied_dir / 'segments.json', sorted(segments, key=lambda row: row['start']))
    vd.write(supplied_dir / 'words.json', sorted(words, key=lambda row: row['start']))
    vd.p0.command_cache_asr(argparse.Namespace(project=str(d.job), source=source['media_path'],
        force=False, segments=str(supplied_dir / 'segments.json'), words=str(supplied_dir / 'words.json'),
        timeline_plan=None, language='supplied_original'))
    vd.write(cache / 'supplied_provenance.json', {'task_hash': d.m['studio_task']['task_hash'],
        'source_sha256': source['sha256'], 'supplied': provenance, 'whisper_executed': False,
        'perceived_sync': 'PENDING', 'word_timing': 'SUPPLIED' if words else 'UNAVAILABLE_HUMAN_CUT_REVIEW_REQUIRED'})
    return cache


def transcribe_assets(d):
    """Explicit existing Whisper execution, preserving the prepared source manifest."""
    from media_policy import require_isolated
    require_isolated()
    d.mutable()
    from studio_assets import _verify_inputs
    _verify_inputs(d.m['studio_task'])
    source = vd.read(d.job / 'source_manifest.json')
    if vd.filehash(source['media_path']) != source['sha256']:
        raise vd.DirectorError('Source changed before transcription')
    cache = d.job / 'cache/asr' / source['sha256']
    if (cache / 'metadata.json').is_file():
        return vd.p0.command_cache_asr(argparse.Namespace(project=str(d.job),source=source['media_path'],
            force=False,segments=None,words=None))
    runtime = vd.WORKSPACE.parent / 'Orkas-VideoStudio.runtime/whisper'
    cli = Path(os.environ.get('VIDEO_WHISPER_CLI', runtime / 'bin/whisper-cli.exe'))
    model = Path(os.environ.get('VIDEO_WHISPER_MODEL', runtime / 'models/ggml-small.bin'))
    if not cli.is_file() or not model.is_file():
        raise vd.DirectorError('LOCAL_WHISPER_DEPENDENCY_MISSING: provide the existing authorized local CLI/model')
    from studio_assets import _local_path
    cli, model = _local_path(cli), _local_path(model)
    timeout = min(180, d.m['studio_task']['brief']['budgets']['timeout_seconds'])
    def execute():
        started = time.monotonic()
        def remaining():
            value = timeout - (time.monotonic() - started)
            if value <= 0:
                raise vd.DirectorError('Local Whisper exhausted the explicit total time budget')
            return value
        from whisper_paths import workspace, copy_results
        staging=workspace(d.job/'research',source['sha256'])
        wav = staging / 'input.wav'
        prefix = staging / 'whisper'
        d.command(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', source['media_path'], '-vn', '-ac', '1', '-ar', '16000', str(wav)],
                  'extract_asset_asr_audio', timeout=remaining())
        d.command([str(cli), '-m', str(model), '-f', str(wav), '-l', 'auto', '-t', '2', '-osrt', '-ojf', '-of', str(prefix)],
                  'asset_whisper', timeout=remaining())
        copy_results(prefix,d.job/'research/whisper')
        prefix=d.job/'research/whisper'
        if vd.filehash(source['media_path']) != source['sha256']:
            raise vd.DirectorError('Source changed during transcription')
        result = vd.p0.command_cache_asr(argparse.Namespace(project=str(d.job), source=source['media_path'], force=False,
            segments=str(prefix) + '.srt', words=str(prefix) + '.json', timeline_plan=None, language='original',
            asr_audio_sha256=vd.filehash(wav)))
        result['whisper_executed'] = True
        return result, [cache / name for name in ['metadata.json', 'segments.json', 'words.json', 'transcript.txt', 'language.json']], [
            {'tool': str(cli), 'cli_sha256': vd.filehash(cli), 'model_sha256': vd.filehash(model),
             'source_sha256': source['sha256'], 'perceived_sync': 'PENDING'}]
    return d.stage('asr', {'source_sha256': source['sha256'], 'model_sha256': vd.filehash(model),
        'cli_sha256': vd.filehash(cli)}, execute, ['asset_prepare'])


def material_preview_valid(plan):
    preview = plan.get('readiness', {}).get('human_material_preview', {})
    return (preview.get('pass') is True and preview.get('origin') == 'human_user' and bool(preview.get('evidence'))
        and preview.get('source_sha256') == plan.get('source_hash')
        and preview.get('audio_plan_hash') == vd.p0.audio_plan_hash(plan))


def prepare_timeline(d):
    from media_policy import require_isolated
    require_isolated()
    plan = vd.read(d.job / vd.p0.PLAN_NAME)
    duration = d.validate(plan)
    brief = d.m['studio_task']['brief']
    speech = _speech_required(brief)
    if speech:
        if brief.get('content_profile') == 'non_dialogue':
            raise vd.DirectorError('Speech-bearing legacy asset brief needs re-intake with content_profile=dialogue; no ASR waiver')
        from t05_audio_contract import sample_boundary
        source = vd.read(d.job / 'source_manifest.json')
        complete = sample_boundary(source['mapping'][-1]['source_pool_out_sec'], 48000)
        kept = vd.p0.active_keep_segments(plan)
        if (len(kept) != 1 or sample_boundary(kept[0]['spec']['in_sec'], 48000) != 0
                or sample_boundary(kept[0]['spec']['out_sec'], 48000) != complete
                or sample_boundary(duration, 48000) != complete):
            raise vd.DirectorError('Asset speech adapter requires the complete pool; semantic recuts need explicit mapped subtitles')
        cache = register_asset_speech(d)
        if cache is None:
            return False
        speech_segments = vd.read(cache / 'segments.json')
        if not speech_segments:
            raise vd.DirectorError('Speech transcription contains no segments; inspect source/classification before continuing')
        evidence={name:vd.filehash(cache/name) for name in ('segments.json','words.json','metadata.json')}
        if plan.get('speech_evidence')!=evidence:
            if plan.get('speech_evidence'):
                raise vd.DirectorError('ASR evidence changed before preparing timeline')
            plan['entities'] = [row for row in plan.get('entities', []) if not row.get('asset_speech_caption')]
            plan['entities'].extend({'id': f'asset-speech-{index}', 'type': 'SUBTITLE', 'start': row['start'],
                'end': row['end'], 'text': row['text'], 'asset_speech_caption': True} for index, row in enumerate(speech_segments))
            plan['speech_evidence']=evidence
            vd.write(d.job / vd.p0.PLAN_NAME, plan)
            d.validate(plan)
    state = vd.p0.load_state(d.job)
    if vd.p0.STATES.index(state['status']) < vd.p0.STATES.index('PLANNED'):
        vd.p0.advance_state(d.job, 'PLANNED',
            'Existing hash-bound speech cache' if speech else 'Hash-registered non-dialogue asset timeline; speech transcription NOT_REQUIRED, not fabricated', allow_skip=not speech)
    audio_key = vd.p0.audio_plan_hash(plan)
    def preview():
        with vd.heavy_slot('audio_preview'):
            result = vd.p0.command_audio_preview(argparse.Namespace(project=str(d.job), output=None))
            outputs = [Path(result['output']), Path(result['audio_receipt'])]
            return result, outputs, [{'tool': 'video_workflow.audio-preview',
                                      'speech_asr': 'REUSED_EXISTING_CACHE' if speech else 'NOT_REQUIRED_NON_DIALOGUE'}]
    from t05_audio_contract import require_current
    from t05_audio_contract import VERSION as audio_version
    d.stage('audio_preview', {'audio_plan_hash': audio_key, 'content_profile': brief['content_profile'],
                             'producer': audio_version, 'contract_sha256': vd.filehash(vd.WORKSPACE / 'tools/t05_audio_contract.py')},
            preview, ['plan', 'asset_prepare'], pre_hit=lambda: require_current(d.job,plan))
    def audit():
        if speech:
            result = vd.p0.command_audit_cuts(argparse.Namespace(project=str(d.job)))
            if result['cut_checks']:
                raise vd.DirectorError('Unresolved speech cut boundaries; repair or review the actual source')
            report = d.job / 'qa/cut_audit.json'
            result['perceived_pronunciation'] = 'PENDING'
            vd.write(report, result)
            return result, [report], [{'tool': 'existing video_workflow.audit-cuts', 'listened': False}]
        current = vd.read(d.job / vd.p0.PLAN_NAME)
        for seg in vd.p0.active_keep_segments(current):
            vd.p0.verify_cut_protection(seg)
            # A typed absence of dialogue makes word-boundary checking inapplicable.
            # This does not assert that a human watched/listened or liked a cut.
            seg.setdefault('evidence', {})['cut_basis'] = {'content_profile': 'non_dialogue',
                'boundaries': {side: {'safe': True, 'basis': 'validated source bounds; no dialogue declared',
                                     'perceived_cut_quality': 'PENDING'} for side in ['in', 'out']}}
        vd.write(d.job / vd.p0.PLAN_NAME, current)
        report = d.job / 'qa/cut_audit.json'
        result = {'cut_checks': 0, 'duration': duration, 'speech_boundary_checks': 'NOT_REQUIRED',
                  'basis': 'explicit non_dialogue brief; source bounds and protections validated', 'continuous_listening': 'PENDING'}
        vd.write(report, result)
        return result, [report], [result]
    current = vd.read(d.job / vd.p0.PLAN_NAME)
    cut_layout = [{'id': seg.get('id'), 'spec': seg.get('spec'), 'protect': seg.get('protect', [])}
                  for seg in vd.p0.active_keep_segments(current)]
    # This stage also writes cut evidence into the Plan. A re-import can remove
    # that evidence while leaving a valid report/cache key behind. Restore the
    # postcondition rather than accepting a stale report or rerendering media.
    if not speech and any(not seg.get('evidence', {}).get('cut_basis')
                          for seg in vd.p0.active_keep_segments(current)):
        cached = d.m.get('stages', {}).get('cuts', {})
        if cached.get('status') == 'DONE':
            cached['status'] = 'STALE'
            d.event('cache_invalidated', stage='cuts', reason='current Plan lacks cached cut evidence')
    d.stage('cuts', {'audio_plan_hash': audio_key, 'asset_inputs': d.m['studio_task']['input_hashes'],
                     'cut_layout': vd.digest(cut_layout)}, audit, ['audio_preview'])
    vd.write(d.job / vd.p0.QA_NAME, {'schema_version': 1, 'mode': 'pre_render',
        'checks': {} if speech else {'speech_semantics': 'NOT_REQUIRED'}, 'metrics': {},
        'applicability': {'content_profile': brief['content_profile'], 'basis': 'supplied or local-ASR speech evidence' if speech else 'explicit brief, not speech recognition'},
        'pending_human': ['full candidate viewing and creative quality remain PENDING']})
    vd.p0.command_qa_audio(argparse.Namespace(project=str(d.job)))
    if speech:
        preview = plan.get('readiness', {}).get('human_material_preview', {})
        if not material_preview_valid(plan):
            audio,_ = require_current(d.job,plan)
            d.m['next_action'] = {'kind': 'HUMAN_MATERIAL_PREVIEW',
                'audio': str(audio), 'source_sha256': plan['source_hash'],
                'audio_plan_hash': vd.p0.audio_plan_hash(plan),
                'resume': 'Record real viewing/listening in Plan.readiness.human_material_preview with current source_sha256 and audio_plan_hash, then resume',
                'reason': 'Transcription and technical checks cannot establish mouth sync, pronunciation, or complete source understanding'}
            d.state('PLANNING', '语音预览和字幕已可检查；等待真实素材观看/听音证据后恢复')
            return False
        qa = vd.read(d.job / vd.p0.QA_NAME)
        qa['checks']['human_material_preview'] = 'PASS'
        qa['material_preview_evidence'] = preview
        vd.write(d.job / vd.p0.QA_NAME, qa)
    stop, blockers = vd.p0.scoped_stop_decision(d.job, vd.p0.load_state(d.job), vd.read(d.job / vd.p0.QA_NAME))
    if not stop:
        raise vd.DirectorError('Asset pre-render QA failed: ' + str(blockers))
    for target in ['AUDIO_LOCKED', 'STORY_LOCKED', 'VISUAL_LOCKED']:
        if vd.p0.STATES.index(vd.p0.load_state(d.job)['status']) < vd.p0.STATES.index(target):
            vd.p0.command_transition(argparse.Namespace(project=str(d.job), to=target,
                reason='Existing speech evidence + real material preview' if speech else 'Non-dialogue technical applicability + decoded audio preview; human final approval still required'))
    d.record_plan(vd.read(d.job / vd.p0.PLAN_NAME))
    return True


def build_asset_plan(d, result):
    from pool_retime import binding
    brief = d.m['studio_task']['brief']
    duration = result['duration']
    # Source pool is preparation only. All actual editing, subtitles, chunks and QA
    # remain in the existing plan-driven engine.
    entities = []
    for i, row in enumerate(result['mapping']):
        if row.get('text'):
            entities.append({'id': f'asset-caption-{i+1}', 'type': 'SUBTITLE',
                             'start': row['source_pool_in_sec'], 'end': row['source_pool_out_sec'],
                             'text': row['text']})
    from t05_audio_contract import pool_tracks
    tracks = pool_tracks(result.get('audio_mapping', []))
    return {'master_edit_plan_version': 1, 'source': result['source_path'],
        **binding(result['mapping']),
        **({'embedded_audio_sha256': result['embedded_audio_sha256']} if 'embedded_audio_sha256' in result else {}),
        'source_hash': result['source_sha256'], 'asset_task_hash': d.m['studio_task']['task_hash'],
        'brief_hash': d.m['studio_task']['brief_hash'], 'input_hashes': d.m['studio_task']['input_hashes'],
        'workflow': {'primary_line': 'edit', 'delivery': 'hybrid' if brief.get('mode') == 'HYBRID' else 'motion_led',
                     'content_profile': brief.get('content_profile'), 'plan_is_source_of_truth': True},
        'segments': [{'id': 'asset-pool', 'source': 'edit', 'decision': 'KEEP', 'order': 0,
            'layer': 'primary', 'program_in_sec': 0, 'target_sec': duration,
            'spec': {'input_id': 'asset-pool', 'in_sec': 0, 'out_sec': duration}, 'protect': [],
            'purpose': brief['goal'], 'semantic_basis': 'Explicit asset brief and hash-bound provenance; no interview quotes asserted'}],
        'entities': entities, 'tracks': tracks, 'references': [], 'patch_revision': 0,
        'render': {'width': brief['target']['width'], 'height': brief['target']['height'],
                   'fps': brief['target']['fps'], 'preset': 'veryfast', 'crf': 20},
        'provenance': {'mapping': str(d.job / 'source_manifest.json'),
                       'generated_subject_action': False, 'motion_type': brief['motion_type']}}


def resume_assets(d):
    from studio_assets import prepare_assets
    if d.m['studio_task']['brief']['motion_type'] == 'GENERATIVE_IMAGE_TO_VIDEO':
        prior = d.m.get('provider_preflight', {})
        if prior.get('quote_path') and Path(prior['quote_path']).is_file():
            quote = vd.read(prior['quote_path'])
            ledger = d.job/'generation'/prior['quote_sha256']/'receipt.json'
            if ledger.is_file():
                submitted = vd.read(ledger)
                d.m['next_action'] = {'kind':'PROVIDER_TASK_RESUME_OR_RECONCILE',
                    'receipt':str(ledger), 'status':submitted.get('status'),
                    'task_id':submitted.get('task_id'), 'resubmit_allowed':False}
                d.save()
                return d.m['next_action']
            if quote.get('expires_at', 0) > time.time() and d.m.get('next_action', {}).get('kind') == 'HUMAN_PROVIDER_APPROVAL':
                return d.m['next_action']
        d.blocked('asset_prepare', {'task_hash': d.m['studio_task']['task_hash']}, [],
                  'BLOCKED_BY_CAPABILITY: no locally validated engine within hardware/disk/privacy budgets', ['intake'])
        d.m['next_action'] = {'kind': 'PROVIDER_PREFLIGHT_REQUIRED', 'capability': 'GENERATIVE_IMAGE_TO_VIDEO',
                             'catalog': str(Path(__file__).parent/'providers/catalog.json'),
                             'command': 'director.py provider-preflight --job JOB --file REQUEST.json',
                             'cloud_media_upload_authorized': False, 'photo_motion_is_not_a_substitute': True,
                             'quality_status': 'NO_PROVIDER_LIVE_QUALITY_TEST_PASSED'}
        d.state('SOURCE_BLOCKED', '生成式任务先完成 Provider 成本/素材预检与真实授权；不交付运镜替代品')
        return d.m['next_action']
    result = prepare_assets(d)
    plan_path = d.job / vd.p0.PLAN_NAME
    if not plan_path.is_file():
        authored = d.job / 'work/authored-assets-plan.json'
        vd.write(authored, build_asset_plan(d, result))
        d.import_plan(authored)
    if not d.preparation():
        d.delivery()
        return d.m['next_action']
    plan = vd.read(plan_path)
    state = vd.p0.load_state(d.job)
    qa_path = d.job / vd.p0.QA_NAME
    qa_doc = vd.read(qa_path) if qa_path.is_file() else None
    if not qa_path.is_file() or (isinstance(qa_doc, dict) and qa_doc.get("plan_hash") != vd.digest(plan) and state.get("dirty_scopes")):
        action = vd.p0.build_delta_qa_next_action(d.job, plan, state, qa_doc, blockers=["QA_MISSING_OR_STALE"])
        d.m["next_action"] = action
        d.save()
        raise vd.DirectorError(f"Delta QA 缺失或已过期，请先生成增量 QA ({action['phase']})")
    gate = vd.p0.command_stop_check(argparse.Namespace(project=str(d.job)))
    if not gate["stop"]:
        state = vd.p0.load_state(d.job)
        qa_doc = vd.read(qa_path) if qa_path.is_file() else None
        d.m["next_action"] = vd.p0.build_delta_qa_next_action(d.job, plan, state, qa_doc, blockers=gate["blockers"])
        d.save()
        raise vd.DirectorError(f"Delta QA 未完成 {gate['blockers']}")
    d.render()
    return d.qa()


def provider_preflight(d, request):
    """Quote an existing normalized image; never opens media or performs network IO."""
    d.mutable()
    from providers.__main__ import job_context, image_metadata, generation_root
    from providers import RunwayProvider, ClipcatProvider
    _, task, runtime = job_context(d.job)
    if task.get('motion_type') != 'GENERATIVE_IMAGE_TO_VIDEO':
        raise ValueError('Provider preflight requires an explicit generative Job; preserve existing REVIEW tasks')
    provider_name = request.get('provider', 'RUNWAY')
    if provider_name == 'CLIPCAT':
        return ClipcatProvider().quote(request)
    if provider_name != 'RUNWAY':
        raise ValueError('Unknown or unapproved Provider')
    metadata = image_metadata(d.job, task, request['image_id'], request)
    provider = RunwayProvider(d.job)
    provider.root = generation_root(d.job)
    quote = provider.quote(metadata, request['model'], request['duration'], request['ratio'], request['prompt'])
    quote_path = provider.root/'quotes'/(quote['quote_sha256']+'.json')
    d.m['provider_preflight'] = {'provider': provider_name, 'quote_path': str(quote_path),
                                'quote_sha256': quote['quote_sha256'], 'max_cost_usd': quote['max_cost_usd'],
                                'account_balance': 'UNKNOWN', 'quality_status': 'NOT_LIVE_TESTED'}
    d.m['next_action'] = {'kind': 'HUMAN_PROVIDER_APPROVAL', **d.m['provider_preflight'],
                         'statement': provider.approval_statement(quote), 'media_uploaded': False,
                         'max_submissions': 1, 'auto_recharge': False,
                         'reason': 'Separate native human approval for this media and cost is required before upload or generation'}
    d.state('SOURCE_BLOCKED', '等待本任务具体素材外发与费用批准；预检不产生云端任务')
    d.event('provider_preflight', provider=provider_name, quote_sha256=quote['quote_sha256'])
    return d.m['next_action']


def validate_human_approval_text(approval, user_text):
    token='REVIEW-'+approval['review_sha256'][:12]+'-'+approval['plan_hash'][:12]
    statements={f'我已完整观看 {token}，批准生成 FINAL',
                f'I watched all of {token} and approve FINAL'}
    # Quoting or negating an approval sentence is not an approval event.
    if approval['statement'] not in statements or user_text.strip() != approval['statement']:
        raise vd.DirectorError('Human message must explicitly confirm full viewing and FINAL approval of '+token)


HUMAN_ROUTES = {"READY_FOR_HUMAN_REVIEW", "HUMAN_REVIEW_REQUIRED"}


def _review_metadata(d, state):
    """Compare the Coordinator decision, owner and evidence references to this job."""
    import workflow_orchestrator as flow
    ind = d.m["independent_review"]
    review = d.m["review"]
    coord = state["coordination"]
    route, technical = coord["delivery"], coord["technical"]
    current = state["rounds"][-1]
    job = d.job.resolve()
    owner = current.get("director_job") or state.get("director_job")
    media = job / "REVIEW_MASTER.mp4"
    report = Path(current["report"])
    dependencies = current["review_dependencies"]
    artifacts = dependencies["artifacts"]
    evidence = ind["execution_evidence"]
    if (not owner or state.get("pilot") is not False or coord.get("pending")
            or coord.get("independent_review") != evidence
            or Path(owner).resolve() != job or Path(dependencies["job"]).resolve() != job
            or Path(current["media"]).resolve() != media or (job/review["path"]).resolve() != media
            or current["media_sha256"] != review["sha256"] or ind["media_sha256"] != review["sha256"]
            or technical["media_sha256"] != review["sha256"]
            or not (artifacts[vd.p0.PLAN_NAME] == ind["plan_sha256"] == vd.filehash(job / vd.p0.PLAN_NAME))
            or not (artifacts["source_manifest.json"] == ind["source_manifest_sha256"] == vd.filehash(job / "source_manifest.json"))
            or Path(ind["report"]).resolve() != report.resolve()
            or report.resolve() != Path(ind["workflow"]).resolve() / f"round-{current['round']:02}" / "REVIEW_FINDINGS.json"
            or not (vd.filehash(report) == ind["report_sha256"] == evidence["report_sha256"])
            or evidence["status"] != "INDEPENDENT_REVIEW_COMPLETE"
            or evidence["media_sha256"] != review["sha256"]
            or not (current["status"] == ind["status"] == ind["reviewer_verdict"] == route["reviewer_verdict"])
            or ind.get("independent_review_completed") is not True):
        raise ValueError("stale review, owner or dependencies")
    if (route.get("state") not in HUMAN_ROUTES or route.get("state") != ind.get("delivery_state")
            or route.get("plan_available") is not True or technical.get("hard_blockers")
            or (d.m.get("next_action") or {}).get("kind") in ("TECHNICAL_BLOCKED", "P0_CERTIFICATION_BLOCKED")):
        raise ValueError("review has no current human route")
    checks = technical["checks"]
    silent = (d.m.get("studio_task") or {}).get("brief", {}).get("audio_policy") == "intentional_silence"
    flow.require_candidate_qa_checks(checks, silent=silent)
    if any(checks.get(k) != "PASS" for k in ("subtitle_bounds", "source_mapping")):
        raise ValueError("incomplete subtitle or source placement checks")
    return route


class _TechnicalMismatch(ValueError):
    pass


def _verify_route(d, folder, state, route, reviewer, flow):
    """Caller holds the reviewer lock. Verify the native seal and recompute the exact route."""
    r = state["rounds"][-1]
    review = d.m["review"]
    verified = reviewer.independent_review_evidence(folder, with_snapshot=True)
    snapshot = verified.get("snapshot", {})
    report = snapshot.get("report") or {}
    if (verified.get("status") != "INDEPENDENT_REVIEW_COMPLETE"
            or verified.get("media_sha256") != review["sha256"]
            or verified.get("report_sha256") != d.m["independent_review"]["report_sha256"]
            or verified.get("phases") != d.m["independent_review"]["execution_evidence"].get("phases")
            or snapshot.get("round") != r["round"] or snapshot.get("delivery") != route
            or report.get("verdict") != r["status"] or report.get("media_sha256") != review["sha256"]):
        raise ValueError("independent proof or sealed round mismatch")
    try:
        current = flow.technical_receipt(state, r["package"])
        expected = flow.delivery_decision(state, report, current)
        if current != state["coordination"]["technical"] or dict(expected, plan_available=True) != route:
            raise ValueError("technical review changed after dispatch")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise _TechnicalMismatch(str(exc)) from exc


def review_status(d):
    """Read-only UI summary. Only the live proof check below can authorize a transition."""
    ind = d.m.get("independent_review") or {}
    if ind.get("delivery_state") == "TECHNICAL_BLOCKED":
        return "TECHNICAL_BLOCKED"
    if not ind.get("workflow") or not ind.get("independent_review_completed"):
        return "INDEPENDENT_REVIEW_PENDING"
    try:
        import workflow_orchestrator as flow
        folder = Path(ind["workflow"]).resolve()
        reviewer = flow.reviewer_module()
        with reviewer.lock(folder, create=False):
            state = vd.read(folder / "workflow.json")
            route = _review_metadata(d, state)
            _verify_route(d, folder, state, route, reviewer, flow)
            return route["state"]
    except _TechnicalMismatch:
        return "TECHNICAL_BLOCKED"
    except (OSError, ValueError, KeyError, AttributeError, TypeError, IndexError, RuntimeError):
        return "REVIEW_UNVERIFIED"


def candidate_qa(d, plan_hash, review, state, delta, auto):
    """Shared technical status for the report, workbench, preflight and G6."""
    import workflow_orchestrator as flow
    dirty = state.get("dirty_scopes") if isinstance(state, dict) else None
    blockers, failures = [], {}
    if review or auto:
        from studio_preview_evidence import check_material_if_present
        try:
            check_material_if_present(d, vd.read(d.job / vd.p0.PLAN_NAME))
        except (TypeError, ValueError, AttributeError, KeyError, OSError, RuntimeError):
            blockers.append("MATERIAL_REVIEW_MISMATCH")
    if dirty != []:
        blockers.append("DIRTY_OR_MISSING_STATE")
    if isinstance(delta, dict):
        try:
            if (review or auto) and (delta.get("mode") not in vd.p0.VALID_QA_MODES
                                    or not isinstance(delta.get("checks"), dict) or not delta["checks"]):
                blockers.append("DELTA_QA_INVALID")
            if delta.get("plan_hash") != plan_hash:
                blockers.append("QA_PLAN_MISMATCH")
            _, reasons = vd.p0.scoped_stop_decision(d.job, state or {}, delta)
            blockers.extend(reasons)
        except (TypeError, ValueError, AttributeError, KeyError, OSError, RuntimeError):
            blockers.append("DELTA_QA_INVALID")
    elif delta is not None or (d.job / vd.p0.QA_NAME).exists():
        blockers.append("DELTA_QA_INVALID")
    elif review or auto:
        blockers.append("SCOPE_QA_MISSING")
    for row in (delta, auto):
        if not isinstance(row, dict):
            continue
        try:
            fields, _ = flow._check_fields(row["checks"])
            for name, verdict in fields.items():
                if verdict not in ("PASS", "NOT_REQUIRED"):
                    if verdict == "FAIL" or name not in failures:
                        failures[name] = verdict
        except (KeyError, ValueError, TypeError):
            blockers.append("INVALID_QA_CHECKS")
    if not isinstance(auto, dict):
        if review or auto is not None or (d.job/"qa/automated.json").exists():
            blockers.append("COMPLETE_QA_MISSING")
    else:
        try:
            path = d.job / "qa/automated.json"
            stage = d.m["stages"]["qa"]
            edition = {"review_sha256":review["sha256"], "plan_hash":plan_hash}
            if (not plan_hash or review.get("plan_hash") != plan_hash
                    or any(auto.get(k) != v or stage["input"].get(k) != v for k, v in edition.items())
                    or stage.get("status") != "DONE" or stage.get("result") != auto
                    or [v for k,v in stage["output_hashes"].items() if Path(k) == path] != [vd.filehash(path)]
                    or not flow._complete_qa(d.job, auto, auto["checks"])):
                raise ValueError("stale or incomplete QA")
            # Legacy frame rows may still be read, but cannot authorize a new delivery.
            if not isinstance(auto["frames"], list) or any(not isinstance(row, dict)
                    or not row.get("sha256") or not row.get("path") for row in auto["frames"]):
                raise ValueError("unbound QA frame")
            flow.verify_qa_frame_bindings(d.job, auto)
        except (OSError, KeyError, ValueError, TypeError, AttributeError, RuntimeError):
            blockers.append("CANDIDATE_QA_UNVERIFIED")
    if ((d.m.get("independent_review") or {}).get("delivery_state") == "TECHNICAL_BLOCKED"
            or (d.m.get("next_action") or {}).get("kind") in ("TECHNICAL_BLOCKED", "P0_CERTIFICATION_BLOCKED")):
        blockers.append("TECHNICAL_BLOCKED")
    status = "FAIL_OR_PENDING" if (failures or blockers) else ("PASS" if auto else "NOT_RUN")
    return {"status":status, "dirty_scopes":dirty or [], "failed_or_pending":failures,
            "blockers":list(dict.fromkeys(blockers))}


def require_review_gate(d, approval, *, frozen=False):
    """Require current G5 completion AND current technical eligibility for this job and Plan."""
    import workflow_orchestrator as flow
    reviewer = flow.reviewer_module()
    try:
        folder = Path(d.m["independent_review"]["workflow"]).resolve()
        with reviewer.lock(folder, create=False):
            state = vd.read(folder / "workflow.json")
            route = _review_metadata(d, state)
            review = d.m["review"]
            plan_hash = vd.digest(vd.read(d.job / vd.p0.PLAN_NAME))
            if (approval["review_sha256"] != review["sha256"] or approval["plan_hash"] != plan_hash
                    or plan_hash != review["plan_hash"] or d.is_local_test() or d.m.get("test_only")):
                raise ValueError("candidate cannot use this approval")
            _verify_route(d, folder, state, route, reviewer, flow)
            # A frozen transaction has already bound the exact QA and revision hashes.
            if not frozen:
                delta = d.job / vd.p0.QA_NAME
                audit = candidate_qa(d, plan_hash, review, vd.p0.load_state(d.job),
                                     vd.read(delta) if delta.is_file() else None,
                                     vd.read(d.job / "qa/automated.json"))
                if audit["status"] != "PASS":
                    raise ValueError("current technical QA is not complete")
    except (ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, RuntimeError) as exc:
        raise vd.DirectorError("REVIEW_GATE: " + str(exc)) from exc


def production_rights(rights):
    """Unscoped legacy editing grants remain valid. Local trials never authorize FINAL."""
    return (isinstance(rights, dict) and rights.get("editable") is True
            and isinstance(rights.get("basis"), str) and bool(rights["basis"].strip())
            and not rights.get("revoked")
            and str(rights.get("scope", "")).strip().lower() not in {"isolated_test", "public_offline_demo"})


def verify_final_source(d):
    """Use the same source and permission checks for a prompt and for an actual approval."""
    plan = vd.read(d.job / vd.p0.PLAN_NAME)
    source = vd.read(d.job / "source_manifest.json")
    rights = source.get("rights")
    if (not production_rights(rights) or not isinstance(rights.get("inputs", []), list)
            or not all(production_rights(item) for item in rights.get("inputs", []))):
        raise vd.DirectorError("PRODUCTION_RIGHTS_REQUIRED: current source lacks production editing rights")
    if d.m.get("studio_task"):
        from studio_assets import validate_asset_plan
        if not all(production_rights(asset.get("rights")) for asset in d.m["studio_task"]["brief"]["assets"]):
            raise vd.DirectorError("PRODUCTION_RIGHTS_REQUIRED: invalid asset permission")
        validate_asset_plan(d, plan)
    elif (vd.filehash(source["media_path"]) != source.get("sha256")
            or plan.get("source_hash") != source.get("sha256")):
        raise vd.DirectorError("Current source bytes / rights no longer match the approved Plan")


def verify_final_authority(d, approval, *, frozen=False):
    """Verify current independent and human evidence for the bound candidate."""
    proof = d.m.get('independent_review', {})
    if not proof.get('workflow'):
        raise vd.DirectorError('INDEPENDENT_REVIEW_REQUIRED before FINAL approval')
    if frozen:
        d._frozen_receipt(approval)
    else:
        d.require_candidate_certification()
    require_review_gate(d, approval, frozen=frozen)
    verify_final_source(d)
    verify_human_event(d, approval)


def verify_human_event(d, approval):
    """Read the exact sealed message once. Do not infer approval from a summary flag."""
    import hashlib
    event = approval.get('human_event')
    if not event or not event.get("path"):
        raise vd.DirectorError('Exact-version approval requires sealed native userMessage evidence')
    raw = Path(event['path']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != event.get('sha256'):
        raise vd.DirectorError('Exact-version approval requires sealed native userMessage evidence')
    record = json.loads(raw)
    item = record.get('observed_item', {})
    runtime = d.m.get('studio_task', {}).get('director_runtime') or d.m.get('director_runtime') or {}
    if runtime.get('agent_id') != '/root' or not runtime.get('thread_id'):
        raise vd.DirectorError('Director runtime identity must be bound before approval')
    if item.get('type') != 'userMessage' or not item.get('id') or record.get('source_thread_id') != runtime.get('thread_id'):
        raise vd.DirectorError('Approval evidence must identify a real human message in the Director chat')
    text = '\n'.join(c.get('text', '') for c in item.get('content', []) if c.get('type') == 'text')
    validate_human_approval_text(approval,text)
    if record.get('review_sha256') != approval['review_sha256'] or record.get('plan_hash') != approval['plan_hash']:
        raise vd.DirectorError('Human evidence is not bound to the approved version')
