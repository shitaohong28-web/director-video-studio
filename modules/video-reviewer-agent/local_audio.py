"""Local source-aware retranscription with exact declared input clock and bounded CPU."""
from __future__ import annotations
import json,subprocess,time
from pathlib import Path
from media import read,write,sha,digest
from media_policy import require_isolated,local_file,offline_environment,token_network_policy
from local_vlm import peak_memory
from workflow_orchestrator import heavy_operation

@heavy_operation
def transcribe(media,start,end,out,whisper,model,clock='output'):
    guard=require_isolated(); media=local_file(media); whisper=local_file(whisper); model=local_file(model)
    if not 0<=start<end or end-start>120: raise ValueError('bounded original-audio range required')
    out=Path(out).resolve()
    if out.is_relative_to(media.parent): raise ValueError('audio evidence must not be written in source directory')
    out.mkdir(parents=True,exist_ok=True); prefix=out/'asr'; receipt=out/'receipt.json'
    identity={'input_sha256':sha(media),'model_sha256':sha(model),'whisper_sha256':sha(whisper),'start':start,'end':end,'input_clock':clock,'threads':2,'no_initial_prompt':True}; key=digest(identity)
    if receipt.exists():
        old=read(receipt)
        if old['key']!=key: raise ValueError('changed audio range/dependency: new evidence directory required')
        if all(sha(f)==h for f,h in old['artifact_hashes'].items()): return old
    from whisper_paths import workspace,copy_results
    staging=workspace(out,key); staged_wav=staging/'audio.wav'; staged_prefix=staging/'asr'
    begun=time.perf_counter(); logs=[]; peak=0; tokens=[]
    commands=[['ffmpeg','-v','error','-nostdin','-n','-protocol_whitelist','file,pipe','-ss',str(start),'-i',str(media),'-t',str(end-start),'-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(staged_wav)],[str(whisper),'-m',str(model),'-f',str(staged_wav),'-l','en','-t','2','-osrt','-ojf','-of',str(staged_prefix)]]
    for i,args in enumerate(commands):
        log=out/f'process-{i}.log'; logs.append(log)
        # Only an interrupted, unsealed derivative may be replaced; original media never appears as an output.
        if i==0 and staged_wav.exists(): staged_wav.unlink()
        with log.open('w',encoding='utf-8') as f:
            child=subprocess.Popen(args,stdout=f,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL,env=offline_environment(),creationflags=0x08000000|0x00004000)
            try:
                token=token_network_policy(child.pid); tokens.append(token)
                if not token['is_appcontainer'] or token['standard_network_capabilities']: raise RuntimeError('audio child network isolation unproven')
                while child.poll() is None:
                    peak=max(peak,peak_memory(child._handle)['peak_working_set_bytes'])
                    if time.perf_counter()-begun>600: raise TimeoutError('local ASR timeout; no automatic infinite retry')
                    time.sleep(.1)
                if child.returncode:
                    write(out/'failure.json',{'exit_code':child.returncode,'log':str(log),'argv':args,
                        'wall_seconds':time.perf_counter()-begun,'peak_child_working_set_bytes':peak,
                        'network_guard':guard,'child_tokens':tokens,'status':'FAILED_NOT_TRANSCRIBED'})
                    raise RuntimeError('local audio process failed ('+str(child.returncode)+'): '+str(log))
            finally:
                if child.poll() is None: child.kill(); child.wait()
    copy_results(staged_prefix,prefix)
    if staged_wav.resolve()!=(out/'audio.wav').resolve():
        import shutil
        shutil.copy2(staged_wav,out/'audio.wav')
    actual=read(prefix.with_suffix('.json')); rows=[]
    for s in actual['transcription']:
        rows.append({'input_start':start+s['offsets']['from']/1000,'input_end':start+s['offsets']['to']/1000,'text':s['text'],'tokens':[{'text':t['text'],'probability':t.get('p'),'input_start':start+t['offsets']['from']/1000,'input_end':start+t['offsets']['to']/1000} for t in s.get('tokens',[]) if t.get('offsets') and not t['text'].startswith('[_')]})
    write(out/'timed_text.json',rows)
    result={'key':key,'identity':identity,'network_guard':guard,'child_tokens':tokens,'actual_audio_range':[start,end],'clock':clock,'rows':rows,'wall_seconds':round(time.perf_counter()-begun,3),'peak_child_working_set_bytes':peak,'continuous_hearing':False,'limitations':['ASR is evidence from actual PCM, not human listening','token timestamps/probabilities are model estimates','speaker identity and pronoun ownership require source/context validation'],'artifact_hashes':{str(f.resolve()):sha(f) for f in out.iterdir() if f.is_file() and f!=receipt}}
    write(receipt,result); return result
if __name__=='__main__':
    import argparse
    a=argparse.ArgumentParser(); a.add_argument('media'); a.add_argument('--start',type=float,required=True); a.add_argument('--end',type=float,required=True); a.add_argument('--out',required=True); a.add_argument('--whisper',required=True); a.add_argument('--model',required=True); a.add_argument('--clock',default='output'); v=a.parse_args()
    r=transcribe(v.media,v.start,v.end,v.out,v.whisper,v.model,v.clock); print(json.dumps({k:r[k] for k in ['wall_seconds','peak_child_working_set_bytes','actual_audio_range','clock']},indent=2))
