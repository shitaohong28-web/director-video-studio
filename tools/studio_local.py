"""A local-process launcher over existing Director/Reviewer/Workflow CLIs.

No Agent/model client, media engine, state machine or cloud fallback lives here.
"""
from __future__ import annotations
import argparse, hashlib, json, os, runpy, subprocess, sys
from pathlib import Path

# The Windows embeddable interpreter deliberately excludes the script directory.
# Add only the adjacent tools, never the working directory or global packages.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from studio_profiles import home as profile_home
from studio_environment import absolute_path, read_config, resolve_config_path, runtime_layout, work_root_for

ROOT = Path(__file__).resolve().parents[1]
ENTRIES = {'director':'modules/video-director-agent/director.py',
           'reviewer':'modules/video-reviewer-agent/reviewer.py',
           'workflow':'tools/workflow_orchestrator.py',
           'p0':'tools/video_workflow.py',
           'media-demo':'tools/studio_media_demo.py',
           'interview-draft':'tools/studio_interview_draft.py',
           'preview-review':'tools/studio_preview_evidence.py',
           'transcribe':'tools/studio_speech_worker.py'}

def asr_environment(config, outer_timeout):
    timeout=config.get('asr_timeout_seconds',600)
    threads=config.get('asr_threads',2)
    if type(timeout) is not int or not 1 <= timeout <= 1800:
        raise ValueError('asr_timeout_seconds must be an integer within 1..1800')
    if type(threads) is not int or not 1 <= threads <= 8:
        raise ValueError('asr_threads must be an integer within 1..8')
    return {'VIDEO_ASR_TIMEOUT':str(min(timeout,outer_timeout)),
            'VIDEO_WHISPER_THREADS':str(threads)}


def guard_managed_p0(args):
    from video_workflow import build_parser
    from chunk_cache import project_dir

    request=build_parser().parse_args(args)
    project=getattr(request,'project',None)
    if not project or request.func.__name__ in {'command_status','command_chunk_status'}:
        return
    receipt=project_dir(project)/'revision_task.receipt.json'
    if receipt.is_file() and json.loads(receipt.read_text('utf-8-sig')).get('workflow_kind')=='REVIEWER_REVISION':
        raise ValueError('SCOPED_REVISION_MANAGED_JOB: use the fenced revision executor')


def validate_draft_target(raw_output, raw_media):
    # Validate an import before granting Modify to any directory, including an
    # accidental parent folder of the selected source. Hashes only, no decode.
    from studio_interview_draft import validate_import, selected_brief
    from video_workflow import sha256_file
    target, original = Path(raw_output).absolute(), Path(raw_media).absolute()
    if (not target.is_dir() or target.is_symlink() or target.is_junction() or
            target != target.resolve(strict=True) or str(target).startswith(("//", "\\\\"))):
        raise ValueError("请选择导入时使用的本地目录，不能通过目录链接进入。")
    media = original.resolve(strict=True)
    if (not media.is_file() or str(media).startswith(("//", "\\\\")) or media.is_relative_to(target)
            or media.stat().st_nlink > 1):
        raise ValueError("请把原片单独存放在导入目录之外，使用独立的本地文件。")
    _, research = validate_import(target, media, sha256_file(media))
    selected_brief(target, research)
    return media


_launch_attempted = False


def main():
    global _launch_attempted
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', help='Exact environment.json; otherwise use the same configuration as doctor')
    p.add_argument('--code-root')
    p.add_argument('--output-root')
    p.add_argument('--media', action='append', default=[])
    p.add_argument('--write-job', action='append', default=[], help='Explicit existing mutable legacy Job outside the task output root')
    p.add_argument('--timeout', type=int, default=600)
    p.add_argument('--memory-mib', type=int, default=2048)
    p.add_argument('--revoke', action='store_true')
    p.add_argument('--isolated-worker', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('component', choices=list(ENTRIES), nargs='?')
    p.add_argument('args', nargs=argparse.REMAINDER)
    a=p.parse_args()
    if sys.platform == "darwin":
        from studio_mac_guard import launch
        def mark_attempt():
            global _launch_attempted
            _launch_attempted=True
        return launch(a, mark_attempt)
    if a.component=='media-demo':
        if a.media or a.write_job or a.args or a.revoke:
            raise ValueError('media-demo only accepts synthetic input: omit --media, --write-job and component arguments')
        if not a.isolated_worker:
            if not a.output_root:
                raise ValueError('media-demo requires --output-root pointing to an existing empty directory')
            target=Path(a.output_root)
            if target.is_symlink() or target.is_junction() or not target.is_dir() or any(target.iterdir()):
                raise ValueError('media-demo requires an existing empty output directory without links')
    config=resolve_config_path(a.config)
    c=read_config(config)
    if c is None:
        raise ValueError(
            f"Missing environment config: {config}. "
            "Run `python -B tools/studio_quickstart.py init` and `doctor` to configure local paths."
        )
    os.environ['VIDEO_DIRECTOR_ENVIRONMENT_CONFIG']=str(config)
    os.environ['VIDEO_DIRECTOR_HOME']=str(config.parent.parent if config.parent.name=='config' else config.parent)
    # The mixed production workspace is a broad-grant boundary; it is distinct
    # from the code-only checkout whose files the worker must be able to read.
    production=work_root_for(c)
    code=Path(a.code_root).resolve() if a.code_root else absolute_path(c,'code_root')
    python=absolute_path(c,'python')
    if not code or not python:
        raise ValueError(f'Invalid code_root or python in {config}. Use start-studio.ps1 doctor.')
    if production:
        os.environ['VIDEO_DIRECTOR_PRODUCTION_ROOT']=str(production)
    os.environ['VIDEO_DIRECTOR_PYTHON']=str(python)
    launcher=code/'tools/local-media-sandbox/launcher.py'
    director_entry=code/'modules/video-director-agent/director.py'
    has_valid_checkout=director_entry.is_file() and (code/'tools/video_workflow.py').is_file()
    if not has_valid_checkout or not python.is_file() or not launcher.is_file():
        raise ValueError('Configured code directory / existing Python / sandbox launcher unavailable (Git metadata is optional for ZIP exports)')
    if a.revoke:
        if a.isolated_worker: raise ValueError('revoke must run outside the sandbox')
        return subprocess.call([str(python),'-B',str(launcher),'revoke'])
    if not a.output_root or not a.component:
        p.error('--output-root and component required')
    if not production or not (code/ENTRIES[a.component]).is_file():
        raise ValueError(f'Missing production root or component {a.component}. Check configuration and ZIP contents.')
    output=Path(a.output_root).resolve()
    if not output.is_dir(): raise ValueError('Dedicated task output directory must already exist')
    if not 1 <= a.timeout <= 1800 or not 256 <= a.memory_mib <= 4096:
        raise ValueError('Invalid bounded time or memory budget')
    asr=asr_environment(c,a.timeout)
    speech=a.component=='transcribe'
    portable_review = a.component=='preview-review' and config.name=='preview.json' and config.parent.parent.name=='sites'
    preview=a.component=='interview-draft' or speech or portable_review
    paths,issues=runtime_layout(c,verify_files=not a.isolated_worker,preview=preview)
    if issues:
        raise ValueError(f'{config}: ' + ' | '.join(issues) + ' Run start-studio.ps1 doctor.')
    runtime=paths['installed_runtime']
    vendor=paths.get('reviewer_runtime')
    if portable_review:
        from studio_review_runtime import location as review_location, verify as verify_review, check_pair
        if code != ROOT or 'preview_manifest' not in paths:
            raise ValueError('REVIEW_SITE_INVALID')
        vendor=review_location(config,c,worker=a.isolated_worker)
        if not a.isolated_worker:
            check_pair(runtime)
        # Verify again inside the restricted worker before changing its import path.
        verify_review(vendor,worker=a.isolated_worker)
    lock=paths['heavy_lock']
    whisper=absolute_path(c,'whisper_runtime') or runtime/'whisper'
    if speech:
        from studio_speech_runtime import location as speech_location, VERSION
        # The outer process verifies each ancestor. The restricted worker
        # receives the named package tree, not permission to inspect the drive.
        whisper = (config.parent.parent.parent / VERSION if a.isolated_worker
                   else speech_location(config.parent))
    scratch=None if preview else paths['ascii_media_work']/hashlib.sha256(str(output).encode('utf-8')).hexdigest()[:20]
    if scratch and not str(scratch).isascii(): raise ValueError('ASR task scratch must use an ASCII path')
    if a.isolated_worker:
        sys.path.insert(0,str(code/'modules/video-reviewer-agent'))
        from media_policy import require_isolated, offline_environment
        guard=require_isolated()
        # Use the same dependencies that setup and doctor actually probed.
        if vendor: sys.path.insert(0,str(vendor/'vendor'))
        sys.path.insert(0,str(code/'tools'))
        os.environ.update({
            'PATH':os.pathsep.join(str(x) for x in [runtime/'bin',runtime/'ffmpeg',runtime/'node',python.parent,Path(os.environ['SystemRoot'])/'System32']),
            'VIDEO_DIRECTOR_WORKSPACE':str(code),'VIDEO_STUDIO_OUTPUT_ROOT':str(output),'VIDEO_DIRECTOR_JOBS':c['director_jobs'],
            'VIDEO_REVIEWER_JOBS':c['reviewer_jobs'],
            'VIDEO_OVS_NODE':str(runtime/'node/node.exe'),
            'VIDEO_OVS_CLI':str(runtime/'orkas-cli-v2/node_modules/@orkas/video-studio/dist/index.js'),
            'VIDEO_OVS_PRELOAD':str(code/'tools/node_appcontainer_transport.mjs'),
            'OVS_FFMPEG_PATH':str(runtime/'ffmpeg/ffmpeg.exe'),
            'OVS_FFPROBE_PATH':str(runtime/'ffmpeg/ffprobe.exe'),
            'VIDEO_HEAVY_LOCK':str(lock),'TEMP':str(output/'temp'),'TMP':str(output/'temp')})
        if preview:
            os.environ['PATH']=os.pathsep.join(str(x) for x in [runtime/'ffmpeg',python.parent,Path(os.environ['SystemRoot'])/'System32'])
            for key in ('VIDEO_OVS_NODE','VIDEO_OVS_CLI','VIDEO_OVS_PRELOAD','VIDEO_REVIEWER_RUNTIME',
                        'VIDEO_WHISPER_CLI','VIDEO_WHISPER_MODEL','VIDEO_ASR_WORK_ROOT'):
                os.environ.pop(key,None)
        if vendor:
            os.environ['VIDEO_REVIEWER_RUNTIME']=str(vendor)
        if portable_review:
            os.environ['OPENBLAS_NUM_THREADS']='1'
        # Reviewer output for a task stays in the same explicit write boundary.
        os.environ['VIDEO_REVIEWER_JOBS']=str(output/'reviewer-jobs')
        if a.component=='media-demo':
            os.environ['VIDEO_DIRECTOR_HOME']=str(output/'demo-home')
            os.environ['VIDEO_DIRECTOR_JOBS']=str(output/'director-jobs')
            for key in ('VIDEO_DIRECTOR_HOME','VIDEO_DIRECTOR_JOBS','VIDEO_REVIEWER_JOBS'):
                Path(os.environ[key]).mkdir(exist_ok=True)
        os.environ['VIDEO_SOURCE_REVIEW_ROOT']=str(output/'reviewer-jobs')
        os.environ['VIDEO_SOURCE_REGISTRY']=str(output/'source_registry.json')
        if speech or portable_review or a.component=='media-demo':
            os.environ.pop('VIDEO_SOURCE_REGISTRY_FALLBACK',None)
        elif c.get('source_registry'):
            os.environ['VIDEO_SOURCE_REGISTRY_FALLBACK']=c['source_registry']
        if (not preview or speech) and (whisper/'models/ggml-small.bin').is_file() and (whisper/'bin/whisper-cli.exe').is_file():
            os.environ['VIDEO_WHISPER_CLI']=str(whisper/'bin/whisper-cli.exe')
            os.environ['VIDEO_WHISPER_MODEL']=str(whisper/'models/ggml-small.bin')
            os.environ.update(asr)
            if scratch:
                os.environ['VIDEO_ASR_WORK_ROOT']=str(scratch)
        (output/'temp').mkdir(exist_ok=True)
        os.environ['VIDEO_DIRECTOR_INDEX_ONLY']='1'
        os.environ.update(offline_environment())
        print(json.dumps({'local_media_guard':guard,'code_root':str(code),'component':a.component},ensure_ascii=False),flush=True)
        if a.component=='p0':
            guard_managed_p0(a.args)
        entry=code/ENTRIES[a.component]
        sys.path.insert(0,str(entry.parent))
        sys.argv=[str(entry),*a.args]
        runpy.run_path(str(entry),run_name='__main__')
        return 0
    if speech:
        from studio_agent_preview import _local, _sha
        from studio_speech_runtime import verify
        from studio_speech_worker import LANGUAGES
        if (len(a.media)!=1 or a.write_job or len(a.args)!=4 or
                a.args[0]!='--language' or a.args[1] not in LANGUAGES or a.args[2]!='--source-sha256'):
            raise ValueError('Use the portable transcribe entry with exactly one local file.')
        speech_input=_local(a.media[0])
        if (_local(a.output_root, directory=True) != output or any(output.iterdir()) or
                output.parent!=config.parent/'transcripts' or config.name!='preview.json' or
                not output.name.startswith('asr-') or speech_input.is_relative_to(output) or
                speech_input.is_relative_to(code) or code!=ROOT or _sha(speech_input)!=a.args[3]):
            raise ValueError('SPEECH_INPUT_CHANGED')
        verify(whisper)
        os.environ['VIDEO_IMPORT_SOURCE']=str(speech_input)
    if a.component=='preview-review':
        from studio_preview_evidence import attachments
        if len(a.media)!=2 or a.write_job or a.args or not os.environ.get('CODEX_THREAD_ID'):
            raise ValueError('Use a Codex session, --media preview.mp4 --media ORIGINAL and an empty output folder.')
        if (Path(a.output_root).absolute()!=output or output.is_junction() or output.is_symlink()
                or str(output).startswith(('\\\\','//')) or any(output.iterdir())):
            raise ValueError('Choose an empty local folder outside the import.')
        movie, source = [Path(raw).absolute() for raw in a.media]
        extra = attachments(movie)
        if (output.is_relative_to(movie.parent.parent) or movie == source or
                any(str(m).startswith(('\\\\','//')) or m != m.resolve(strict=True)
                    or m.stat().st_nlink != 1 or not m.is_file() for m in [movie, source, *extra])):
            raise ValueError('Choose separate local files without links and a separate empty output folder.')
        a.media.extend(map(str, extra))
        os.environ['VIDEO_PREVIEW_FILE']=str(movie)
        os.environ['VIDEO_PREVIEW_ORIGINAL']=str(source)
    if a.component=='interview-draft':
        if len(a.media)!=1 or a.write_job:
            raise ValueError('interview-draft requires exactly one --media and no additional jobs')
        source_media = validate_draft_target(a.output_root, a.media[0])
        sys.path.insert(0,str(code/'modules/video-director-agent'))
        import topic_guard
        os.environ['VIDEO_DIRECTOR_WORK_INDEX']=str(profile_home()/'works_index.json')
        topic_guard.refresh_index()
        os.environ['VIDEO_IMPORT_SOURCE']=str(source_media)
    lock.parent.mkdir(parents=True,exist_ok=True)
    if not lock.exists():
        with lock.open('xb') as f: f.write(b'0')
    if scratch: scratch.mkdir(parents=True,exist_ok=True)
    command=[str(python),'-X','utf8','-B',str(launcher),'run','--auto-revoke','--read-tree',str(code),
        '--read-tree',str(python.parent),'--read-tree',str(runtime),
        '--read',str(lock.parent),'--read',str(lock),
        '--read',str(config),'--write-tree',str(output),
        '--cwd',str(code),'--timeout',str(a.timeout),'--memory-mib',str(a.memory_mib)]
    if vendor: command+=['--read-tree',str(vendor/'vendor')]
    if scratch: command+=['--write-tree',str(scratch)]
    if not speech and not portable_review:
        # Grant only the selected profile and its applicable rule packs, never all memory/assets.
        from studio_profiles import selected, read as profile_read, confined
        if a.component=='media-demo':
            os.environ['VIDEO_DIRECTOR_HOME']=str(output/'demo-home')
        settings=profile_home()/'settings.json'
        # Only the compact history metadata enters isolated production, not legacy media trees.
        work_index=profile_home()/'works_index.json'
        if work_index.is_file(): command+=['--read',str(work_index)]
        if settings.is_file():
            command+=['--read',str(settings)]
            current=selected()
            command+=['--read',str(current)]
            from studio_profiles import context as profile_context
            needed=set()
            for mode in ('documentary','image-to-video'):
                needed.update(r['id'] for r in profile_context(mode=mode,role='reviewer',phase='review')['loaded_rules'])
            for item in profile_read(current).get('rule_index',[]):
                if item['id'] in needed: command+=['--read',str(confined(profile_home(),item['path']))]
    if (not preview or speech) and whisper.is_dir(): command+=['--read-tree',str(whisper)]
    if vendor and not portable_review and (vendor/'vlm-policy.json').is_file(): command+=['--read',str(vendor/'vlm-policy.json')]
    registry=Path(c['source_registry']) if c.get('source_registry') else None
    if not speech and not portable_review and a.component!='media-demo' and registry and registry.is_file(): command+=['--read',str(registry)]
    for raw in a.write_job:
        job=Path(raw).resolve(strict=True)
        manifest=job/'job_manifest.json'
        if not manifest.is_file(): raise ValueError('--write-job must be an actual existing Director Job')
        m=json.loads(manifest.read_text('utf-8-sig'))
        state=json.loads((job/'STATE.json').read_text('utf-8-sig')) if (job/'STATE.json').is_file() else {}
        if m.get('state')=='FINALIZED' or state.get('final_master_frozen'):
            raise ValueError('Frozen legacy Job cannot receive a write grant')
        if output.is_relative_to(job): raise ValueError('Reviewer evidence must be outside the production Job')
        command+=['--write-tree',str(job)]
    for raw in a.media:
        media=Path(raw).resolve(strict=True)
        if not media.is_file() or str(media).startswith(('\\\\','//')):
            raise ValueError('Each --media must be an explicitly authorized local file')
        command+=['--read',str(media)]
    command+=['--',str(python),'-X','utf8','-B',str(code/'tools/studio_local.py'),
        '--isolated-worker','--config',str(config),'--code-root',str(code),
        '--output-root',str(output),'--timeout',str(a.timeout),
        '--memory-mib',str(a.memory_mib),a.component,*a.args]
    if a.component not in {'media-demo','interview-draft','preview-review','transcribe'}:
        return subprocess.call(command)
    # Keep the launch receipt intact and surface the worker's own outcome.
    _launch_attempted = True
    run = subprocess.run(command, stdout=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
    try:
        receipt = json.loads(run.stdout)
        ok = run.returncode == 0 and receipt.get('status') == 'PASS' and receipt.get('acl_cleanup') == 'REVOKED'
        if not ok and not receipt.get('stderr_path'):
            # A failed zero-media preflight has no worker stderr file.
            # Preserve the real error and ACL cleanup result in the receipt.
            receipt['status'] = 'FAIL'
            preflight = receipt.get('preflight')
            reason = preflight.get('stderr') if isinstance(preflight, dict) else None
            receipt['worker_error'] = str(reason or receipt.get('error') or
                                          'Sandbox preflight failed before worker launch')[-1000:]
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
            return run.returncode or 2
        log = Path(receipt['stdout_path' if ok else 'stderr_path']).resolve()
        if log.parent != launcher.parent.resolve() or not log.name.startswith('run-') or log.stat().st_size > 2000000:
            raise ValueError('Unexpected sandbox result location')
        lines = log.read_text('utf-8', errors='replace').splitlines()
        if ok:
            result = json.loads(lines[-1])
            expected = {'media-demo':'PASS','interview-draft':'DRAFT_ONLY','preview-review':'PILOT_TASK_READY','transcribe':'TRANSCRIPT_READY'}[a.component]
            if result.get('status') != expected:
                raise ValueError('Worker did not finish validation')
            receipt['result'] = result
        else:
            receipt['status'] = 'FAIL'
            receipt['worker_error'] = '\\n'.join(lines[-3:])[-1000:]
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0 if ok else run.returncode or 2
    except (ValueError, KeyError, IndexError, OSError, TypeError, AttributeError) as e:
        print(run.stdout, file=sys.stderr)
        raise ValueError(f'Local worker report unavailable. Check the launch and cleanup logs. {e}') from e


if __name__=='__main__':
    if hasattr(sys.stdout,'reconfigure'): sys.stdout.reconfigure(encoding='utf-8')
    if hasattr(sys.stderr,'reconfigure'): sys.stderr.reconfigure(encoding='utf-8')
    try: raise SystemExit(main())
    except (OSError,ValueError) as e:
        if not _launch_attempted:
            # A distinct, path-free preflight refusal. Once the launcher is
            # attempted, only its cleanup receipt may attest to the ACL state.
            print(json.dumps({'status':'PREFLIGHT_BLOCKED','acl_cleanup':'NO_GRANTS'}))
        print(json.dumps({'status':'BLOCKED','reason':str(e)},ensure_ascii=False),file=sys.stderr)
        raise SystemExit(5 if isinstance(e,PermissionError) else 2)
