"""A local-process launcher over existing Director/Reviewer/Workflow CLIs.

No Agent/model client, media engine, state machine or cloud fallback lives here.
"""
from __future__ import annotations
import argparse, hashlib, json, os, runpy, subprocess, sys
from pathlib import Path
from studio_profiles import home as profile_home

ROOT = Path(__file__).resolve().parents[1]
ENTRIES = {'director':'modules/video-director-agent/director.py',
           'reviewer':'modules/video-reviewer-agent/reviewer.py',
           'workflow':'tools/workflow_orchestrator.py',
           'p0':'tools/video_workflow.py'}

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


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', default=str(profile_home()/'environment.json'))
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
    config=Path(a.config).resolve()
    c=json.loads(config.read_text('utf-8-sig'))
    os.environ['VIDEO_DIRECTOR_ENVIRONMENT_CONFIG']=str(config)
    # The mixed production workspace is a broad-grant boundary; it is distinct
    # from the code-only checkout whose files the worker must be able to read.
    os.environ['VIDEO_DIRECTOR_PRODUCTION_ROOT']=c.get('production_root',str(Path(c['director_jobs']).resolve().parents[2]))
    code=Path(a.code_root or c['code_root']).resolve()
    python=Path(c['python']).resolve()
    launcher=code/'tools/local-media-sandbox/launcher.py'
    if not (code/'.git').exists() or not python.is_file() or not launcher.is_file():
        raise ValueError('Configured code-only Git checkout / existing Python / sandbox launcher unavailable')
    if a.revoke:
        if a.isolated_worker: raise ValueError('revoke must run outside the sandbox')
        return subprocess.call([str(python),'-B',str(launcher),'revoke'])
    if not a.output_root or not a.component:
        p.error('--output-root and component required')
    output=Path(a.output_root).resolve()
    if not output.is_dir(): raise ValueError('Dedicated task output directory must already exist')
    if not 1 <= a.timeout <= 1800 or not 256 <= a.memory_mib <= 4096:
        raise ValueError('Invalid bounded time or memory budget')
    asr=asr_environment(c,a.timeout)
    runtime=Path(c['installed_runtime']).resolve()
    vendor=Path(c['reviewer_runtime']).resolve()
    if not (runtime/'installed-tools.json').is_file() or not (vendor/'vendor').is_dir():
        raise ValueError('Existing verified local runtime unavailable; no install/download fallback')
    lock=Path(c['heavy_lock']).resolve()
    whisper=Path(c.get('whisper_runtime',str(runtime/'whisper'))).resolve()
    scratch=Path(c['ascii_media_work']).resolve()/hashlib.sha256(str(output).encode('utf-8')).hexdigest()[:20]
    if not str(scratch).isascii(): raise ValueError('ASR task scratch must use an ASCII path')
    if a.isolated_worker:
        os.environ.update({
            'PATH':os.pathsep.join(str(x) for x in [runtime/'bin',runtime/'ffmpeg',runtime/'node',python.parent,Path(os.environ['SystemRoot'])/'System32']),
            'VIDEO_DIRECTOR_WORKSPACE':str(code),'VIDEO_STUDIO_OUTPUT_ROOT':str(output),'VIDEO_DIRECTOR_JOBS':c['director_jobs'],
            'VIDEO_REVIEWER_RUNTIME':str(vendor),'VIDEO_REVIEWER_JOBS':c['reviewer_jobs'],
            'VIDEO_OVS_NODE':str(runtime/'node/node.exe'),
            'VIDEO_OVS_CLI':str(runtime/'orkas-cli-v2/node_modules/@orkas/video-studio/dist/index.js'),
            'VIDEO_OVS_PRELOAD':str(code/'tools/node_appcontainer_transport.mjs'),
            'OVS_FFMPEG_PATH':str(runtime/'ffmpeg/ffmpeg.exe'),
            'OVS_FFPROBE_PATH':str(runtime/'ffmpeg/ffprobe.exe'),
            'VIDEO_HEAVY_LOCK':str(lock),'TEMP':str(output/'temp'),'TMP':str(output/'temp')})
        # Reviewer output for a task stays in the same explicit write boundary.
        os.environ['VIDEO_REVIEWER_JOBS']=str(output/'reviewer-jobs')
        os.environ['VIDEO_SOURCE_REVIEW_ROOT']=str(output/'reviewer-jobs')
        os.environ['VIDEO_SOURCE_REGISTRY']=str(output/'source_registry.json')
        if c.get('source_registry'): os.environ['VIDEO_SOURCE_REGISTRY_FALLBACK']=c['source_registry']
        if (whisper/'models/ggml-small.bin').is_file():
            os.environ['VIDEO_WHISPER_CLI']=str(whisper/'bin/whisper-cli.exe')
            os.environ['VIDEO_WHISPER_MODEL']=str(whisper/'models/ggml-small.bin')
            os.environ.update(asr)
            os.environ['VIDEO_ASR_WORK_ROOT']=str(scratch)
        (output/'temp').mkdir(exist_ok=True)
        sys.path.insert(0,str(code/'modules/video-reviewer-agent'))
        from media_policy import require_isolated, offline_environment
        guard=require_isolated()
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
    lock.parent.mkdir(parents=True,exist_ok=True)
    if not lock.exists():
        with lock.open('xb') as f: f.write(b'0')
    scratch.mkdir(parents=True,exist_ok=True)
    command=[str(python),'-B',str(launcher),'run','--read-tree',str(code),
        '--read-tree',str(python.parent),'--read-tree',str(runtime),
        '--read-tree',str(vendor/'vendor'),'--read',str(lock.parent),'--read',str(lock),
        '--read',str(config),'--write-tree',str(output),
        '--write-tree',str(scratch),
        '--cwd',str(code),'--timeout',str(a.timeout),'--memory-mib',str(a.memory_mib)]
    # Grant only the selected profile and its applicable rule packs, never all memory/assets.
    from studio_profiles import selected, read as profile_read, confined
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
    policy=vendor/'vlm-policy.json'
    if whisper.is_dir(): command+=['--read-tree',str(whisper)]
    if policy.is_file(): command+=['--read',str(policy)]
    registry=Path(c['source_registry']) if c.get('source_registry') else None
    if registry and registry.is_file(): command+=['--read',str(registry)]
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
    command+=['--',str(python),'-B',str(code/'tools/studio_local.py'),
        '--isolated-worker','--config',str(config),'--code-root',str(code),
        '--output-root',str(output),'--timeout',str(a.timeout),
        '--memory-mib',str(a.memory_mib),a.component,*a.args]
    return subprocess.call(command)


if __name__=='__main__':
    if hasattr(sys.stdout,'reconfigure'): sys.stdout.reconfigure(encoding='utf-8')
    if hasattr(sys.stderr,'reconfigure'): sys.stderr.reconfigure(encoding='utf-8')
    try: raise SystemExit(main())
    except (OSError,ValueError) as e:
        print(json.dumps({'status':'BLOCKED','reason':str(e)},ensure_ascii=False),file=sys.stderr)
        raise SystemExit(2)
