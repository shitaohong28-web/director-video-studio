"""Read-only media evidence extraction. No source writes, API calls or render edits."""
from __future__ import annotations
import contextlib, hashlib, json, math, os, re, subprocess, wave, sys
from datetime import datetime, timezone
from pathlib import Path
from media_policy import require_isolated,local_file,offline_environment,LOCAL_MEDIA_ONLY

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tools'))
from workflow_orchestrator import heavy_operation, Meter, profiled_run
VERSION = '1.0.0'
def local_numpy():
    # Lazy: importing Reviewer for Director handoff must not alter Director's dependency search path.
    vendor=Path(os.environ.get('VIDEO_REVIEWER_RUNTIME', str(Path(__file__).resolve().parent/'runtime')))/'vendor'
    if (vendor/'numpy').is_dir(): sys.path.insert(0,str(vendor))
    import numpy as np
    if (vendor/'numpy').is_dir():
        portable = vendor.parent.name == 'review-win-amd64-314-v1' and sys.version_info[:2] == (3,14)
        if (np.__version__ != ('2.6.0' if portable else '2.2.6')
                or not Path(np.__file__).resolve().is_relative_to((vendor/'numpy').resolve())):
            raise RuntimeError('Reviewer NumPy already loaded from another runtime; start a fresh isolated Reviewer Python process')
    return np
def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')
def read(p): return json.loads(Path(p).read_text(encoding='utf-8-sig'))
def sha(p):
    h=hashlib.sha256()
    with Path(p).open('rb') as f:
        for b in iter(lambda:f.read(4*1024*1024),b''): h.update(b)
    return h.hexdigest()
def digest(o): return hashlib.sha256(json.dumps(o,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
def write(p,o):
    p=Path(p); p.parent.mkdir(parents=True,exist_ok=True)
    tmp=p.with_name(p.name+'.tmp'); tmp.write_text(json.dumps(o,ensure_ascii=False,indent=2)+'\n',encoding='utf-8'); os.replace(tmp,p)
def tc(t):
    ms=round(t*1000); s,ms=divmod(ms,1000); m,s=divmod(s,60); h,m=divmod(m,60)
    return f'{h:02}:{m:02}:{s:02}.{ms:03}'
# The same thread can reenter a workflow lock. Other threads and processes still
# contend on the same nonblocking OS lock.
from threading import local

_locks = local()


def lock_held(folder):
    return Path(folder).resolve() in getattr(_locks,'held',set())


@contextlib.contextmanager
def lock(folder, *, create=True):
    folder=Path(folder).resolve()
    if lock_held(folder):
        yield
        return
    if create:
        folder.mkdir(parents=True,exist_ok=True)
    path=folder/'.reviewer.lock'
    with path.open('rb' if not create or path.is_file() and path.stat().st_size else 'a+b') as f:
        f.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            if not os.fstat(f.fileno()).st_size:
                if not create: raise ValueError('SCOPED_REVISION_UNINITIALIZED_WORKFLOW_LOCK')
                f.write(b'0'); f.flush()
            if not hasattr(_locks,'held'):
                _locks.held=set()
            _locks.held.add(folder)
            try:
                yield
            finally:
                _locks.held.remove(folder)
        finally:
            f.seek(0)
            if os.name=='nt': msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else: fcntl.flock(f,fcntl.LOCK_UN)

class Evidence:
    def __init__(self,root,input_key=''): self.root=Path(root); self.input_key=input_key
    def command(self,args,label,outputs=()):
        guard=require_isolated()
        args=list(map(str,args))
        if Path(args[0]).stem.lower() in {'ffmpeg','ffprobe'} and '-protocol_whitelist' not in args: args=args[:1]+['-protocol_whitelist','file,pipe']+args[1:]
        if Path(args[0]).stem.lower()=='ffmpeg' and '-threads' not in args: args=args[:1]+['-threads','2','-filter_threads','1']+args[1:]
        receipt=self.root/'logs'/f'{label}.json'
        key=digest({'version':VERSION,'input_key':self.input_key,'args':args})
        if receipt.exists():
            old=read(receipt)
            if old.get('key')==key and old.get('exit_code')==0 and all(Path(p).exists() and sha(p)==h for p,h in old.get('outputs',{}).items()):
                return (self.root/'logs'/f'{label}.log').read_text(encoding='utf-8')
        receipt.parent.mkdir(parents=True,exist_ok=True)
        # Only derivative outputs inside this evidence directory may be removed after an interrupted command.
        for p in map(Path,outputs):
            if not p.resolve().is_relative_to(self.root.resolve()): raise ValueError('derivative outside reviewer evidence root')
            if p.exists(): p.unlink()
        meter=Meter()
        with (self.root/'logs'/f'{label}.log').open('w',encoding='utf-8') as f:
            r=profiled_run(args,stdout=f,stderr=subprocess.STDOUT,encoding='utf-8',errors='replace',shell=False,env=offline_environment(),creationflags=0x08000000|0x00004000 if os.name=='nt' else 0)
        write(receipt,{'key':key,'argv':args,'exit_code':r.returncode,'at':now(),'network_guard':guard,'metrics':meter.end(outputs),'outputs':{str(p):sha(p) for p in outputs if Path(p).exists()}})
        text=(self.root/'logs'/f'{label}.log').read_text(encoding='utf-8')
        if r.returncode: raise RuntimeError(f'{label} failed ({r.returncode}); {receipt}')
        return text

def parse_srt(path):
    text=Path(path).read_text(encoding='utf-8-sig')
    def sec(s):
        h,m,v=s.replace(',','.').split(':'); return int(h)*3600+int(m)*60+float(v)
    cues=[]
    for b in re.split(r'\r?\n\s*\r?\n',text.strip()):
        lines=b.splitlines(); ix=next((i for i,x in enumerate(lines) if '-->' in x),None)
        if ix is None: continue
        a,z=lines[ix].split('-->'); cues.append({'id':str(len(cues)+1),'start':sec(a.strip()),'end':sec(z.strip().split()[0]),'text':'\n'.join(lines[ix+1:])})
    return cues

@heavy_operation
def safe_sample_times(times, duration, probe):
    """A timestamp inside container duration may already be past the last video PTS."""
    from fractions import Fraction
    video=next((s for s in probe.get("streams",[]) if s.get("codec_type")=="video"),{})
    try:
        rate=Fraction(video.get("avg_frame_rate") or video.get("r_frame_rate") or 0)
        period=float(1/rate) if rate>0 else .1
    except (ValueError,TypeError,ZeroDivisionError):
        period=.1
    try:
        stop=min(duration,float(video.get("duration")))
    except (ValueError,TypeError):
        stop=duration
    latest=max(0., math.floor((stop-period)*1000+1e-6)/1000)
    return sorted({min(latest,max(0.,t)) for t in times})


def prepare(media,out,job=None,subtitles=None,chapters=None,focus=(),interval=30,whisper=None,model=None,asr_ranges=(),material_source=None):
    guard=require_isolated()
    media=local_file(media); out=Path(out).resolve(); job=Path(job).resolve() if job else None
    if not media.is_file(): raise ValueError('media file missing')
    if out==media.parent or (job and out.is_relative_to(job)): raise ValueError('Reviewer evidence must be separate from Director production')
    mh=sha(media); plan=read(job/'MASTER_EDIT_PLAN.json') if job and (job/'MASTER_EDIT_PLAN.json').exists() else None
    sp=Path(subtitles) if subtitles else (job/'subtitles/semantic-pairs.json' if job and (job/'subtitles/semantic-pairs.json').exists() else None)
    identity={'version':VERSION,'media_sha256':mh,'subtitle_sha256':sha(sp) if sp else None,'plan_sha256':sha(job/'MASTER_EDIT_PLAN.json') if plan else None,'chapters_sha256':sha(chapters) if chapters else None,'focus':list(focus),'interval':interval,'asr_ranges':list(asr_ranges),'model_sha256':sha(model) if model and asr_ranges else None}
    audit=None
    if material_source is not None:
        from studio_preview_evidence import bound_inputs
        if job or sp!=media.with_suffix('.srt') or chapters:
            raise ValueError('Material review must be a separate preview with its original subtitles')
        raw=local_file(material_source)
        plan,audit=bound_inputs(raw,media)
        identity.update(plan_sha256=audit['draft_sha256'],material_report_sha256=audit['preview_report_sha256'],
                        material_source_sha256=audit['source_sha256'], material_cut_audit_sha256=digest(audit))
    existing=out/'package.json'
    if existing.exists():
        prior=read(existing)
        if prior['identity']!=identity: raise ValueError('existing evidence belongs to different inputs/settings; use new output directory')
        if all(Path(p).exists() and sha(p)==h for p,h in prior['artifact_hashes'].items()): return prior
    out.mkdir(parents=True,exist_ok=True); ev=Evidence(out,digest(identity))
    probe=json.loads(ev.command(['ffprobe','-v','error','-show_format','-show_streams','-of','json',str(media)],'probe'))
    dur=float(probe['format']['duration']); write(out/'probe.json',probe)
    cues=read(sp) if sp and sp.suffix.lower()=='.json' else (parse_srt(sp) if sp else [])
    if isinstance(cues,dict): cues=cues.get('cues',cues.get('segments',[]))
    cues=[dict(c,id=c.get('id') or f'cue-{i+1:04}') for i,c in enumerate(cues)]
    write(out/'subtitles.json',cues)
    from time_mapping import review_segments
    segs=review_segments(plan)
    write(out/'mapping.json',{'segments':segs,'references':plan.get('references',[]) if plan else [],'source_time_domain':'Do not assume URL time equals noncontiguous capture-pool time.'})
    # Actual on-screen chapter/text entities, excluding Director's story and self-evaluation.
    actual=[]
    for x in plan.get('entities',[]) if plan else []:
        if x.get('track_role')=='EDITORIAL_TEXT' and x.get('text'): actual.append({k:x[k] for k in ('id','type','start','end','text') if k in x})
    write(out/'onscreen_text.json',actual)
    ch=read(chapters) if chapters else []
    if not ch and any(x.get('id','').startswith('chapter-') for x in actual):
        markers=[{'id':'cold-open','start':0,'title':'Cold open'}]+[{'id':x['id'],'start':x['start'],'title':x['text']} for x in actual if x.get('id','').startswith('chapter-')]
        markers.sort(key=lambda c:c['start'])
        ch=[dict(c,end=markers[i+1]['start'] if i+1<len(markers) else dur) for i,c in enumerate(markers)]
    if not ch:
        # A continuous neutral coverage grid works for unknown standalone files; do not invent acts.
        ch=[{'id':f'coverage-{i+1}','start':t,'end':min(dur,t+300),'title':f'Coverage {tc(t)}'} for i,t in enumerate(range(0,math.ceil(dur),300))]
    last=0
    for c in sorted(ch,key=lambda c:c['start']):
        if abs(c['start']-last)>0.05 or c['end']<=c['start']: raise ValueError('chapters must cover whole output continuously')
        last=c['end']
    if abs(last-dur)>0.1: raise ValueError('chapter coverage does not end at media duration')
    write(out/'chapters.json',ch)
    # One complete decode pass detects actual visual cuts/black spans; these are candidates, not aesthetic failures.
    log=ev.command(['ffmpeg','-hide_banner','-nostdin','-v','info','-i',str(media),'-an','-vf',"scale=320:-2,blackdetect=d=0.08:pix_th=0.10,select='gt(scene,0.30)',showinfo",'-fps_mode','vfr','-f','null','-'],'scenes_decode')
    cuts=sorted(set(float(x) for x in re.findall(r'pts_time:([0-9.]+)',log)))
    blacks=[{'start':float(a),'end':float(b),'duration':float(c)} for a,b,c in re.findall(r'black_start:([0-9.]+) black_end:([0-9.]+) black_duration:([0-9.]+)',log)]
    write(out/'shots.json',{'threshold':0.30,'detected_cuts':cuts,'black_candidates':blacks,'complete_decode':True,'semantic_shot_detection':'PENDING; threshold misses subtle edits'})
    wav=out/'audio.wav'
    ev.command(['ffmpeg','-v','error','-nostdin','-n','-i',str(media),'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(wav)],'audio_decode',[wav])
    loud=ev.command(['ffmpeg','-hide_banner','-nostdin','-i',str(media),'-vn','-af','ebur128=peak=true','-f','null','-'],'loudness')
    np=local_numpy()
    with wave.open(str(wav),'rb') as w: rate=w.getframerate(); audio=np.frombuffer(w.readframes(w.getnframes()),dtype='<i2').astype(np.float32)/32768
    n=rate//10; windows=audio[:len(audio)//n*n].reshape(-1,n); rms=np.sqrt(np.mean(windows*windows,axis=1)); db=20*np.log10(np.maximum(rms,1e-9))
    silent=[]; start=None
    for i,quiet in enumerate(db < -50):
        if quiet and start is None: start=i
        if not quiet and start is not None:
            if (i-start)*.1>=.4: silent.append({'start':round(start*.1,3),'end':round(i*.1,3)})
            start=None
    if start is not None and len(db)*.1-start*.1>=.4: silent.append({'start':round(start*.1,3),'end':round(len(db)*.1,3)})
    boundaries=sorted(set(cuts+[s['start'] for s in segs if s['start']>0]))
    metrics=[]
    for t in boundaries:
        k=int(t*rate); a=audio[max(0,k-int(.2*rate)):k]; b=audio[k:k+int(.2*rate)]
        if not len(a) or not len(b): continue
        before=20*np.log10(max(float(np.sqrt(np.mean(a*a))),1e-9)); after=20*np.log10(max(float(np.sqrt(np.mean(b*b))),1e-9))
        metrics.append({'time':t,'before_rms_db':round(before,2),'after_rms_db':round(after,2),'step_db':round(after-before,2),'sample_step':round(float(abs(audio[k]-audio[k-1])),5),'interpretation':'candidate; speech dynamics and phase can create steps without an audible edit error'})
    summary=loud[loud.rfind('Summary:'):]
    write(out/'audio_metrics.json',{'decoded_range':[0,len(audio)/rate],'sample_rate':rate,'peak_dbfs':round(20*math.log10(max(float(np.max(np.abs(audio))),1e-9)),2),'mono_downmix_clipped_samples':int(np.sum(abs(audio)>=.9999)),'silence_candidates':silent,'boundaries':metrics,'loudness_summary':summary,'continuous_listening':'PENDING','lip_sync':'PENDING'})
    times=set(round(min(dur-.05,t),3) for t in range(0,math.ceil(dur),interval))
    times.update(round((a+b)/2,3) for a,b in zip([0]+cuts,cuts+[dur]))
    times.update(round((s['start']+s['end'])/2,3) for s in segs)
    for c in ch: times.update([round(c['start']+.1,3),round(c['end']-.1,3)])
    for t in list(focus)+[s['start'] for s in segs if s['start']>0]:
        times.update(round(t+d,3) for d in [-.5,-.1,0,.1,.5] if 0<=t+d<dur)
    frames=[]; (out/'frames').mkdir(exist_ok=True)
    for i,requested in enumerate(safe_sample_times(times,dur,probe)):
        # An irregular final interval can still end before the estimated last PTS.
        # Record the actual retry position instead of labelling it as the tail.
        for attempt,t in enumerate(dict.fromkeys((requested,max(0.,requested-1)))):
            p=out/'frames'/f'{i:04}_{t:.3f}.jpg'
            label=f'frame_{i:04}'+('_earlier' if attempt else '')
            ev.command(['ffmpeg','-v','error','-nostdin','-n','-ss',str(t),'-i',str(media),'-frames:v','1','-q:v','2',str(p)],label,[p])
            if p.is_file() and p.stat().st_size:
                break
        else:
            raise ValueError(f'No sample frame near {requested}s')
        frame={'time':t,'timecode':tc(t),'path':str(p)}
        if t!=requested: frame['unavailable_requested_time']=requested
        frames.append(frame)
    write(out/'frames.json',frames)
    from PIL import Image,ImageDraw,ImageFont
    sheets=[]
    font_path=Path(os.environ.get('WINDIR', ''))/'Fonts/arial.ttf'
    font=ImageFont.truetype(str(font_path),20) if font_path.is_file() else ImageFont.load_default()
    (out/'sheets').mkdir(exist_ok=True)
    for offset in range(0,len(frames),12):
        batch=frames[offset:offset+12]; sheet=Image.new('RGB',(1440,4*295),(20,20,20)); draw=ImageDraw.Draw(sheet)
        for j,f in enumerate(batch):
            x=(j%3)*480; y=(j//3)*295
            im=Image.open(f['path']); im.thumbnail((480,270)); sheet.paste(im,(x,y)); draw.text((x+8,y+271),f['timecode'],font=font,fill='white')
        p=out/'sheets'/f'sheet_{offset//12:03}.jpg'; sheet.save(p,quality=92); sheets.append(str(p))
    asr=[]
    for a,b in asr_ranges:
        if not whisper or not model: raise ValueError('local whisper binary and model required')
        p=out/f'asr_{a:.3f}_{b:.3f}.wav'; prefix=out/f'asr_{a:.3f}_{b:.3f}'
        ev.command(['ffmpeg','-v','error','-nostdin','-n','-ss',str(a),'-i',str(media),'-t',str(b-a),'-vn','-ac','1','-ar','16000',str(p)],'asr_audio_'+str(a),[p])
        ev.command([str(whisper),'-m',str(model),'-f',str(p),'-l','en','-t','2','-osrt','-ojf','-of',str(prefix)],'asr_'+str(a),[Path(str(prefix)+'.srt'),Path(str(prefix)+'.json')])
        asr.append({'output_range':[a,b],'local_zero':a,'srt':str(prefix)+'.srt','json':str(prefix)+'.json','model_sha256':sha(model),'not_continuous_listening':True})
    write(out/'asr.json',asr)
    if audit is not None:
        from studio_preview_evidence import caption_summary
        from t19_content_sync import verify_segment_content_sync
        from studio_material_preview import pcm_windows
        from fractions import Fraction
        report=read(media.parent/'report.json')
        checks=pcm_windows(report["runs"],Fraction(report["measurements"]["fps_rational"]))
        if verify_segment_content_sync(raw,media,checks)!=report['measurements']['audio']:
            raise ValueError('Source audio windows could not be reproduced')
        if (sha(raw)!=identity['material_source_sha256'] or sha(sp)!=identity['subtitle_sha256']
                or bound_inputs(raw,media)!=(plan,audit)):
            raise ValueError('Preview evidence changed during extraction')
        audit['caption_summary']=caption_summary(cues,audit['program_boundaries'])
        write(out/'preview-audit.json',audit)
    artifacts=[p for p in out.rglob('*') if p.is_file() and p.name not in {'package.json','.reviewer.lock'} and '.tmp' not in p.name]
    result={'schema_version':1,'identity':identity,'media':str(media),'duration':dur,'director_job':str(job) if job else None,'prepared_at':now(),'chapters':ch,'frame_count':len(frames),'sheets':sheets,'audio_asr_ranges':asr,'initial_inputs':['probe.json','subtitles.json','mapping.json','onscreen_text.json','chapters.json','shots.json','audio_metrics.json','frames.json','asr.json'],'later_context':str(job) if job else None,'capabilities':{'full_decode':True,'full_audio_measurement':True,'frame_sampling':True,'local_asr':bool(asr),'continuous_audiovisual_perception':False},'artifact_hashes':{str(p):sha(p) for p in artifacts}}
    if sha(media)!=mh: raise ValueError('source media changed during extraction')
    result['privacy_policy']={'mode':'LOCAL_MEDIA_ONLY','network_guard':guard,'codex_input':'text summary and metadata only','external_inference':'DENIED'}
    write(existing,result); return result
