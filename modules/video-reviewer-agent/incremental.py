"""Scope re-review using existing CLEAN chunk fingerprints; never trust a prose diff.

Timeline changes or global audio/style changes without verified coverage fall
back to the existing full route. Localized caches remain Evidence/local_segments.
"""
from fractions import Fraction
import json
from pathlib import Path
import re
from media import read,write,sha,digest,Evidence,now
from media_policy import require_isolated
from workflow_orchestrator import DIFF, heavy_operation, validate
from revision_transaction import digest_bytes, require_local
import chunk_cache as cache

def merge_ranges(ranges):
    result=[]
    for a,b in sorted(ranges):
        if b<=a: continue
        if result and a<=result[-1][1]+.001: result[-1][1]=max(result[-1][1],b)
        else: result.append([a,b])
    return result


def _snapshot(path):
    data = path.read_bytes()
    return json.loads(data), digest_bytes(data)


def _timeline(manifest, plan):
    """Validate both the exact Program clock and its P0 frame projection."""
    timing = manifest['timing_contract']
    settings = manifest['render_settings']
    if (timing != cache.resolve_timing_contract(plan, settings)
            or cache.rational_fps(timing['fps']) != cache.rational_fps(settings['fps_rational'])
            or type(manifest['expected_frames']) is not int):
        raise ValueError('Unknown timing contract')
    cache.validate_frame_boundaries(manifest)
    cursor = Fraction(0)
    ranges = []
    for row in manifest['chunks']:
        start, end = (Fraction(str(row[key])) for key in ('timeline_start', 'timeline_end'))
        if (start != cursor or end <= start
                or Fraction(str(row['duration'])) != Fraction(str(round(float(end-start), 6)))
                or row['timing_contract_hash'] != cache.digest_json(timing)
                or row['render_settings_hash'] != cache.digest_json(settings)
                or row['start_frame'] != cache.frame_boundary(start, timing)
                or row['end_frame'] != cache.frame_boundary(end, timing)):
            raise ValueError('Inconsistent chunk placement')
        ranges.append((start, end))
        cursor = end
    return ranges


def _source_contract(job, source, source_hash, plan):
    """A Studio clone regenerates a pool under its own Job. Compare verified equivalents."""
    clock = source.get('timebase') or {}
    if clock.get('kind') != 'local_asset_pool':
        return ('manifest', source_hash)
    task = source['task_hash']
    if (clock.get('verified') is not True or not re.fullmatch('[a-f0-9]{64}',task)
            or task != plan.get('asset_task_hash') or source['sha256'] != plan['source_hash']):
        raise ValueError('Unverified Studio clock')
    def artifact(path, name, expected=None):
        local = require_local(job, 'cache/studio_assets/' + name)
        if Path(path) != local or not local.is_file() or (expected and sha(local) != expected):
            raise ValueError('Rebound Studio artifact changed')
        return local
    pool = artifact(source['media_path'], task + '-pool.mp4', source['sha256'])
    if (job / plan['source']).resolve() != pool:
        raise ValueError('Plan references a different Studio pool')
    mapping = artifact(clock['evidence'], task + '-mapping.json')
    if read(mapping) != source['mapping'] + source['audio_mapping']:
        raise ValueError('Rebound mapping differs from original receipt')
    normalized = dict(source, media_path=pool.name, timebase=dict(clock, evidence=mapping.name))
    normalized.pop('registered_at', None)
    for field in ('mapping','audio_mapping'):
        prepared = []
        for row in source[field]:
            name = Path(row['prepared_path']).name
            if not re.fullmatch(r'[a-f0-9]{64}\.(?:mp4|m4a)', name) or not re.fullmatch('[a-f0-9]{64}', row['prepared_sha256']):
                raise ValueError('Unknown Studio preparation')
            artifact(row['prepared_path'], name, row['prepared_sha256'])
            prepared.append(dict(row, prepared_path=name))
        normalized[field] = prepared
    return ('local_asset_pool', digest(normalized))


def _evidence(job, manifest, manifest_hash, plan, side, diff, duration):
    # T22 checks the entire P0 chain, including chunk, concat, mux, source cuts,
    # actual presentation clocks, audio sidecar and candidate-bound PCM.
    from sync_inventory import read_sync_inventory
    from time_mapping import review_mapping_status, review_segments
    media_hash = sha(require_local(job, 'REVIEW_MASTER.mp4'))
    review = read(require_local(job, 'job_manifest.json'))['review']
    inventory = read_sync_inventory(job, media_hash)
    hashes = inventory['artifact_sha256']
    if (inventory['status'] != 'COMPLETE' or diff[side+'_media_sha256'] != media_hash
            or review['sha256'] != media_hash or review['plan_hash'] != cache.digest_json(plan)
            or inventory['plan_digest'] != review['plan_hash']
            or diff[side+'_plan_sha256'] != hashes['plan']
            or hashes['manifest'] != manifest_hash):
        raise ValueError('Revision identity or P0 evidence mismatch')
    segments = review_segments(plan)
    if not segments or review_mapping_status(segments, duration) != 'PASS':
        raise ValueError('Unknown source placement')
    concat, concat_hash = _snapshot(require_local(job, 'cache/chunks/p0-concat-certification.json'))
    candidate, candidate_hash = _snapshot(require_local(job, 'qa/p0-candidate-certification.json'))
    binding = candidate['key']['binding']
    pcm = inventory['audio_protection']['effective_pcm']
    if (candidate_hash != hashes['candidate_certification'] or concat_hash != hashes['concat_certification']
            or binding['render_mode'] != 'CHUNK_CACHE' or concat['key']['binding']['concat_mode'] != 'stream_copy'
            or manifest['audio_strategy'] != 'continuous_global_compose'
            or type(pcm['channels']) is not int or pcm['channels'] <= 0
            or not pcm['channel_layout'] or pcm['sample_format'] != 's16le'
            or abs(Fraction(pcm['sample_count'], pcm['sample_rate']) - duration) > .1):
        raise ValueError('Cannot bound re-encoded output or global audio')
    source, source_hash = _snapshot(require_local(job, 'source_manifest.json'))
    if source['sha256'] != plan['source_hash']:
        raise ValueError('Source identity mismatch')
    evidence = {'media_sha256': media_hash, 'plan_sha256': hashes['plan'],
                'subtitle_sha256': sha(require_local(job, 'subtitles/semantic-pairs.json')),
                'source_manifest_sha256': source_hash, 'receipt_set_sha256': digest(hashes)}
    global_audio = {k:v for k,v in binding['audio_inputs'].items() if k != 'chunk_audio'}
    for name in ('music', 'narration', 'audio'):
        tracks = (plan.get('tracks') or {}).get(name, [])
        if isinstance(tracks, dict):
            tracks = tracks.get('segments', [tracks])
        inputs = global_audio[name]
        if (not isinstance(inputs, list) or not isinstance(tracks, list) or len(inputs) != len(tracks)
                or not all(re.fullmatch('[0-9a-f]{64}', value) for value in inputs)):
            raise ValueError('Missing global audio dependencies')
    if 'preview' in global_audio and global_audio['preview'] != inventory['audio_protection']['parent_aac_sha256']:
        raise ValueError('Preview does not match the bound parent audio')
    invariant = (segments, _source_contract(job, source, source_hash, plan), plan.get('tracks'), manifest['render_settings'],
                 global_audio, pcm, binding['effective_audio']['parent_aac_sha256'])
    return evidence, invariant


def _chunk_output(job, row):
    expected = require_local(job, 'cache/chunks/'+row['chunk_id']+'/render.mp4')
    if (job/row['output'] != expected or row['status'] != 'CLEAN'
            or row['audio_dirty'] is not False or row['certification']['status'] != 'PASS'
            or sha(expected) != row['output_hash']):
        raise ValueError('Unverified chunk bytes or pending audio')
    return str(expected)


def revision_scope(oldjob, newjob, diff):
    changes = diff.get('changes') if isinstance(diff, dict) else None
    def fallback(reason):
        return {'mode':'FULL','reason':reason,'changes':changes if isinstance(changes, list) else [],
                'global_checks':['new media hash','decode','audio duration/sync','complete subtitle bounds','source mapping']}
    try:
        jobs = [Path(j).resolve() for j in (oldjob, newjob)]
        paths = [require_local(j, str(cache.MANIFEST_REL)) for j in jobs]
        (before, before_hash), (after, after_hash) = map(_snapshot, paths)
        old, new = before['chunks'], after['chunks']
        if any(m['safety']['safe'] is not True for m in (before, after)):
            return fallback('Existing chunk safety requires full route')
        # Keep the historical duration diagnostic even for pre-P0 manifests.
        if abs(sum(Fraction(str(c['duration'])) for c in old)
               - sum(Fraction(str(c['duration'])) for c in new)) > Fraction(1, 1000):
            return fallback('Duration changed; exact PTS/subtitle remap required before bounded re-review')
        validate(diff, DIFF)
        if not changes or jobs[0] == jobs[1] or diff['before_media_sha256'] == diff['after_media_sha256']:
            return fallback('No distinct revision identity')
        diff_path = require_local(jobs[1], 'REVISION_DIFF.json')
        saved_diff, diff_hash = _snapshot(diff_path) if diff_path.is_file() else (diff, digest(diff))
        if saved_diff != diff:
            return fallback('Director revision diff mismatch')
        plans = [read(require_local(j, cache.PLAN_NAME)) for j in jobs]
        spans = _timeline(before, plans[0])
        if (before['timing_contract'] != after['timing_contract'] or spans != _timeline(after, plans[1])
                or [r['chunk_id'] for r in old] != [r['chunk_id'] for r in new]):
            return fallback('Chunk ownership or timing contract changed')
        duration = float(spans[-1][1])
        prior, first = _evidence(jobs[0], before, before_hash, plans[0], 'before', diff, duration)
        current, second = _evidence(jobs[1], after, after_hash, plans[1], 'after', diff, duration)
        if first != second:
            return fallback('Source mapping, global audio or render settings changed')
        preserved, dirty, proofs = [], [], []
        fields = ('output_hash', *cache.HASH_FIELDS, *cache.AUDIO_HASH_FIELDS)
        for a, b, span in zip(old, new, spans):
            ap, bp = _chunk_output(jobs[0], a), _chunk_output(jobs[1], b)
            interval = list(map(float, span))
            if all(a[k] == b[k] for k in fields):
                preserved.append(interval)
                proofs.append({'before':ap,'after':bp,'sha256':b['output_hash'],'range':interval})
            else:
                dirty.append(interval)
        if not dirty or not any(a['output_hash'] != b['output_hash'] for a,b in zip(old,new)):
            return fallback('Media changed without localized video proof')
        if sum(b-a for a,b in dirty) >= duration*.8:
            return fallback('Most of the actual output changed')
        for change in changes:
            for key in ('before_range','after_range'):
                left, right = change[key]
                if not 0 <= left < right <= duration or any(a < right and b > left for a,b in preserved):
                    return fallback('Reported change extends outside proven dirty chunks')
        affected = merge_ranges([[max(0,a-1),min(duration,b+1)] for a,b in dirty])
        chapters = [{'start':x['start'],'text':x.get('text','')} for x in plans[1].get('entities',[])
                    if str(x.get('id','')).startswith('chapter-')]
        return {'mode':'DELTA','reason':'Same timeline and effective audio; verified localized changes',
                'duration':duration,'dirty_ranges':dirty,'analysis_ranges':affected,'unchanged_ranges':preserved,
                'chunk_proofs':proofs,'before_chunk_manifest':str(paths[0]),'before_chunk_manifest_sha256':before_hash,
                'after_chunk_manifest':str(paths[1]),'after_chunk_manifest_sha256':after_hash,
                'before_identity':prior,'after_identity':current,'changes':changes,'revision_diff_sha256':diff_hash,
                'affected_story_relations':'Read revised excerpts plus chapter/expectation context; never inherit aesthetic approval',
                'chapter_markers':chapters,
                'global_checks':['Director exact-version technical QA','global probe/audio duration','all subtitle ranges/order','all source mapping/PTS; no global offset guesses'],
                'inherited_perception_meaning':'historical measurements belong to previous media; only byte-proven unchanged intervals reusable, not new full viewing'}
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, OSError, ArithmeticError, RuntimeError):
        return fallback('Incomplete or inconsistent chunk, timeline or audio evidence')


def _recheck_scope(prior, job, media, scope):
    """Derive the scope again from the actual jobs before reading or reusing evidence."""
    old = Path(prior['director_job']).resolve()
    if (Path(prior['media']).resolve() != old/'REVIEW_MASTER.mp4' or media != job/'REVIEW_MASTER.mp4'
            or not prior['artifact_hashes'] or any(prior['identity'].get(key) != scope['before_identity'][key]
                for key in ('media_sha256', 'plan_sha256', 'subtitle_sha256'))):
        raise ValueError('Historical package does not match revision inputs')
    diff = {'schema_version':1, 'changes':scope['changes']}
    for side in ('before','after'):
        for key in ('media_sha256','plan_sha256'):
            diff[side+'_'+key] = scope[side+'_identity'][key]
    fresh = revision_scope(old, job, diff)
    if fresh['mode'] != 'DELTA' or digest(fresh) != digest(scope):
        raise ValueError('Revision scope or its dependencies changed; full review required')
    for path,h in prior['artifact_hashes'].items():
        if not Path(path).is_file() or sha(path) != h:
            raise ValueError('Historical evidence changed')


@heavy_operation
def prepare_delta(media,out,job,scope,previous):
    guard=require_isolated(); out=Path(out).resolve(); job=Path(job).resolve(); media=Path(media).resolve()
    if out.is_relative_to(job): raise ValueError('review evidence inside Director job')
    prior, prior_hash = _snapshot(Path(previous))
    _recheck_scope(prior, job, media, scope)
    out.mkdir(parents=True,exist_ok=True)
    identity = {'version':'delta-1','scope_sha256':digest(scope),'previous_package_sha256':prior_hash,
                **{k:scope['after_identity'][k] for k in ('media_sha256','plan_sha256','subtitle_sha256')}}
    target=out/'package.json'
    if target.exists():
        p=read(target)
        if (p['identity'] != identity or p.get('review_scope') != scope or p.get('media') != str(media)
                or p.get('director_job') != str(job) or not p.get('artifact_hashes')
                or any(sha(f)!=v for f,v in p['artifact_hashes'].items())):
            raise ValueError('delta evidence changed')
        return target
    ev=Evidence(out,digest(identity))
    probe=json.loads(ev.command(['ffprobe','-v','error','-show_format','-show_streams','-of','json',str(media)],'probe'))
    dur=float(probe['format']['duration']); write(out/'probe.json',probe)
    if abs(dur-scope['duration'])>.1: raise ValueError('global duration mismatch')
    plan=read(job/'MASTER_EDIT_PLAN.json'); cues=read(job/'subtitles/semantic-pairs.json')
    if isinstance(cues,dict): cues=cues.get('cues',cues.get('segments',[]))
    last=0
    for c in cues:
        if not 0<=c['start']<c['end']<=dur+.05 or c['start']<last-.05: raise ValueError('global subtitle bounds/order')
        last=c['start']
    write(out/'subtitles.json',cues)
    from time_mapping import review_segments, review_mapping_status
    segs=review_segments(plan)
    if not segs or review_mapping_status(segs,dur)!='PASS':
        raise ValueError('unverified source transform cannot inherit prior review coverage')
    write(out/'mapping.json',{'segments':segs,'references':plan.get('references',[]),'source_time_domain':'per-segment actual source; no constant URL offset'})
    markers=[{'id':'cold-open','start':0,'title':'Cold open'}]+[{'id':x['id'],'start':x['start'],'title':x.get('text','')} for x in plan.get('entities',[]) if str(x.get('id','')).startswith('chapter-') and x['start']>0]
    markers.sort(key=lambda c:c['start']); chapters=[dict(c,end=markers[i+1]['start'] if i+1<len(markers) else dur) for i,c in enumerate(markers)]
    write(out/'chapters.json',chapters); write(out/'onscreen_text.json',[]); write(out/'review_scope.json',scope)
    from local_segments import analyze
    dense=[]; audio=[]
    from perception import spectral_boundary
    import wave
    from media import local_numpy
    np=local_numpy()
    for i,(a,b) in enumerate(scope['analysis_ranges']):
        cursor=a; part=0
        while cursor<b-.001:
            end=min(b,cursor+45); dense.append(analyze(media,cursor,end,out/f'dense-{i}-{part}',Path(__file__).parent/'runtime/vendor')); cursor=end; part+=1
        wav=out/f'audio-{i}.wav'; ev.command(['ffmpeg','-v','error','-nostdin','-n','-ss',str(a),'-i',str(media),'-t',str(b-a),'-vn','-ac','1','-ar','16000',str(wav)],f'audio_local_{i}',[wav])
        with wave.open(str(wav),'rb') as f: rate=f.getframerate(); samples=np.frombuffer(f.readframes(f.getnframes()),dtype='<i2').astype(np.float32)/32768
        boundaries=[]
        for t in [v for s in segs for v in [s['start'],s['end']] if a+.2<v<b-.2]:
            row=spectral_boundary(samples,rate,t-a)
            if row: row['time']=t; boundaries.append(row)
        audio.append({'actual_range':[a,a+len(samples)/rate],'spectral_boundaries':boundaries,'listening':'PENDING','vad':'not rerun; previous source evidence retained, output coverage PENDING'})
    write(out/'dense-records.json',dense); write(out/'audio_metrics.json',audio); write(out/'frames.json',[]); write(out/'asr.json',[])
    p={'schema_version':1,'identity':identity,'media':str(media),'duration':dur,'director_job':str(job),'prepared_at':now(),'chapters':chapters,'frame_count':sum(x['actual_frames'] for x in dense),'sheets':[],'audio_asr_ranges':[],'initial_inputs':['subtitles.json','chapters.json','review_scope.json','audio_metrics.json'],'later_context':str(job),'capabilities':{'full_decode':False,'full_audio_measurement':False,'frame_sampling':True,'local_asr':False,'continuous_audiovisual_perception':False},'codex_text_only':True,'review_scope':scope,'local_dense_records':str(out/'dense-records.json'),'visual_route':{'selected':'LIGHTWEIGHT_LOCAL_DELTA','vlm_autouse':False},'privacy_policy':{'mode':'LOCAL_MEDIA_ONLY','guard':guard,'codex_input':'selected text and metadata only'},'artifact_hashes':{str(f.resolve()):sha(f) for f in out.rglob('*') if f.is_file() and f.name!='package.json'}}
    write(target,p); return target
