"""Local source-aware retranscription with exact declared input clock and bounded CPU."""
from __future__ import annotations
import hashlib,io,json,math,re,subprocess,time,wave
from decimal import Decimal
from pathlib import Path
from media import read,write,sha,digest
from media_policy import require_isolated,local_file,offline_environment,token_network_policy
from local_vlm import peak_memory
from workflow_orchestrator import heavy_operation


def finite_time(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def check_audio_request(start, end):
    if not (finite_time(start) and finite_time(end) and 0 <= start < end and end-start <= 120):
        raise ValueError('bounded original-audio range required')


def _measure_pcm(path):
    """Measure exactly the bytes hashed here, inside the offline media boundary."""
    require_isolated()
    with local_file(path).open('rb') as f:
        raw = f.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:  # 120s of mono 16k s16le, plus a bounded header
        raise ValueError('oversized local audio')
    try:
        with wave.open(io.BytesIO(raw), 'rb') as audio:
            channels, width, rate = audio.getnchannels(), audio.getsampwidth(), audio.getframerate()
            if (channels, width, rate, audio.getcomptype()) != (1, 2, 16000, 'NONE'):
                raise ValueError('local audio must be mono 16 kHz s16le PCM')
            declared = audio.getnframes()
            if not 0 < declared <= 120 * rate:
                raise ValueError('empty or oversized local audio')
            frames = audio.readframes(declared + 1)
            if len(frames) != declared * width:
                raise ValueError('truncated or incomplete PCM frames')
    except (wave.Error, EOFError) as exc:
        raise ValueError('invalid local PCM container') from exc
    return dict(channels=channels, sample_width_bytes=width, sample_rate_hz=rate,
                frame_count=len(frames)//width, wav_sha256=hashlib.sha256(raw).hexdigest())


def pcm_range(start, end, pcm):
    """Only claim the intersection of the request with the actual sampled duration."""
    check_audio_request(start, end)
    if (not isinstance(pcm, dict)
            or any(type(pcm.get(key)) is not int for key in
                   ('channels', 'sample_width_bytes', 'sample_rate_hz', 'frame_count'))
            or (pcm['channels'], pcm['sample_width_bytes'], pcm['sample_rate_hz']) != (1, 2, 16000)
            or not 0 < pcm['frame_count'] <= 120 * pcm['sample_rate_hz']
            or not isinstance(pcm.get('wav_sha256'), str)
            or not re.fullmatch('[0-9a-f]{64}', pcm['wav_sha256'])):
        raise ValueError('invalid local audio PCM measurement')
    # Avoid putting a 0.1 + 0.2 second window a fraction of a sample past a 0.3s cut.
    measured_end = float(Decimal(str(start)) + Decimal(pcm['frame_count']) / pcm['sample_rate_hz'])
    if measured_end <= start or measured_end > end + 1 / pcm['sample_rate_hz']:
        raise ValueError('local PCM exceeds requested range')
    return [start, min(end, measured_end)]


def sealed_wav(record):
    hashes = record.get('artifact_hashes')
    paths = [name for name in hashes if Path(name).name == 'audio.wav'] if isinstance(hashes, dict) else []
    if len(paths) != 1:
        raise ValueError('missing or ambiguous sealed PCM evidence')
    return Path(paths[0])


def verify_audio_files(record, *, cache=None):
    """Verify sealed derivatives at ingestion/cache reuse. Text export never follows these paths."""
    require_isolated()
    wav = sealed_wav(record)
    if not wav.is_absolute() or (cache is not None and wav != cache/'audio.wav'):
        raise ValueError('local audio cache mismatch')
    hashes = record['artifact_hashes']
    pcm = _measure_pcm(wav)
    timed = wav.with_name('timed_text.json')
    if (hashes.get(str(wav)) != pcm['wav_sha256'] or str(timed) not in hashes
            or ('pcm_measurement' in record and record['pcm_measurement'] != pcm)):
        raise ValueError('sealed PCM evidence changed')
    raw = local_file(timed).read_bytes()
    if (hashlib.sha256(raw).hexdigest() != hashes[str(timed)]
            or json.loads(raw.decode('utf-8-sig')) != record.get('rows')):
        raise ValueError('sealed audio text changed')
    if cache is None:
        # At ingestion the list of excerpts is assembled separately. Its key alone
        # cannot bind a WAV to a candidate or clock. Check the original receipt.
        original = read(local_file(wav.with_name('receipt.json')))
        if (not isinstance(original, dict) or any(original.get(k) != record.get(k) for k in
                ('key', 'identity', 'clock', 'rows', 'artifact_hashes'))):
            raise ValueError('local ASR record does not match original receipt')
        identity = record['identity']
        expected_range = pcm_range(identity['start'], identity['end'], pcm)
        if 'pcm_measurement' in original:
            if original['pcm_measurement'] != pcm or original.get('actual_audio_range') != expected_range:
                raise ValueError('original ASR measurement changed')
        elif original.get('actual_audio_range') != [identity['start'], identity['end']]:
            raise ValueError('invalid legacy ASR range')
    else:
        for name, expected in hashes.items():
            path = Path(name)
            if path.parent != cache or (path not in (wav, timed) and sha(local_file(path)) != expected):
                raise ValueError('sealed local ASR artifact changed')
    return pcm


@heavy_operation
def transcribe(media,start,end,out,whisper,model,clock='output'):
    guard=require_isolated(); media=local_file(media); whisper=local_file(whisper); model=local_file(model)
    check_audio_request(start, end)
    if clock not in ('output', 'source', 'local_master', 'capture_pool'):
        raise ValueError('unknown local audio input clock')
    out=Path(out).resolve()
    if out.is_relative_to(media.parent): raise ValueError('audio evidence must not be written in source directory')
    out.mkdir(parents=True,exist_ok=True); prefix=out/'asr'; receipt=out/'receipt.json'
    identity={'input_sha256':sha(media),'model_sha256':sha(model),'whisper_sha256':sha(whisper),'start':start,'end':end,'input_clock':clock,'threads':2,'no_initial_prompt':True}; key=digest(identity)
    if receipt.exists():
        old=read(receipt)
        if (old.get('key') != key or old.get('identity') != identity or old.get('clock') != clock):
            raise ValueError('changed audio range/dependency: new evidence directory required')
        pcm = verify_audio_files(old, cache=out)
        actual_range = pcm_range(start, end, pcm)
        if 'pcm_measurement' in old:
            if old.get('actual_audio_range') != actual_range:
                raise ValueError('sealed local ASR range changed')
            return old
        # Old receipts declared the request as coverage. Upgrade in memory only.
        return dict(old, pcm_measurement=pcm, actual_audio_range=actual_range)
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
        if i == 0:
            pcm = _measure_pcm(staged_wav)
            actual_range = pcm_range(start, end, pcm)
    copy_results(staged_prefix,prefix)
    if staged_wav.resolve()!=(out/'audio.wav').resolve():
        import shutil
        shutil.copy2(staged_wav,out/'audio.wav')
    actual=read(prefix.with_suffix('.json')); rows=[]
    for s in actual['transcription']:
        rows.append({'input_start':start+s['offsets']['from']/1000,'input_end':start+s['offsets']['to']/1000,'text':s['text'],'tokens':[{'text':t['text'],'probability':t.get('p'),'input_start':start+t['offsets']['from']/1000,'input_end':start+t['offsets']['to']/1000} for t in s.get('tokens',[]) if t.get('offsets') and not t['text'].startswith('[_')]})
    write(out/'timed_text.json',rows)
    result={'key':key,'identity':identity,'network_guard':guard,'child_tokens':tokens,'actual_audio_range':actual_range,'pcm_measurement':pcm,'clock':clock,'rows':rows,'wall_seconds':round(time.perf_counter()-begun,3),'peak_child_working_set_bytes':peak,'continuous_hearing':False,'limitations':['ASR is evidence from actual PCM, not human listening','token timestamps/probabilities are model estimates','speaker identity and pronoun ownership require source/context validation'],'artifact_hashes':{str(f.resolve()):sha(f) for f in out.iterdir() if f.is_file() and f!=receipt}}
    if sha(out/'audio.wav') != pcm['wav_sha256'] or sha(media) != identity['input_sha256']:
        raise ValueError('local audio input or derivative changed during transcription')
    result['artifact_hashes'][str(out/'audio.wav')] = pcm['wav_sha256']
    write(receipt,result); return result
if __name__=='__main__':
    import argparse
    a=argparse.ArgumentParser(); a.add_argument('media'); a.add_argument('--start',type=float,required=True); a.add_argument('--end',type=float,required=True); a.add_argument('--out',required=True); a.add_argument('--whisper',required=True); a.add_argument('--model',required=True); a.add_argument('--clock',default='output'); v=a.parse_args()
    r=transcribe(v.media,v.start,v.end,v.out,v.whisper,v.model,v.clock); print(json.dumps({k:r[k] for k in ['wall_seconds','peak_child_working_set_bytes','actual_audio_range','clock']},indent=2))
