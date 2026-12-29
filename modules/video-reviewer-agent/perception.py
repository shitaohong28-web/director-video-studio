"""Local temporal pixels, WebRTC speech activity and cut-spectrum evidence; never aesthetic scores."""
from __future__ import annotations
import csv,json,math,os,re,subprocess,sys,time,wave
from pathlib import Path
from media import read,write,sha,digest,tc
from media_policy import require_isolated,local_file,offline_environment,token_network_policy,python_network_deny

VERSION='1.1.0'; WIDTH=192; HEIGHT=108
def intervals(flags,times,end,min_seconds=0):
    found=[]; first=None
    for i,on in enumerate(flags):
        if on and first is None: first=i
        if not on and first is not None:
            if times[i]-times[first]>=min_seconds: found.append({'start':times[first],'end':times[i]})
            first=None
    if first is not None and end-times[first]>=min_seconds: found.append({'start':times[first],'end':end})
    return found
def spectral_boundary(audio,rate,t):
    import numpy as np
    k=round(t*rate); width=round(.16*rate); a=audio[max(0,k-width):k]; b=audio[k:k+width]
    if len(a)!=width or len(b)!=width: return None
    def feature(x):
        power=abs(np.fft.rfft(x*np.hanning(len(x))))**2; f=np.fft.rfftfreq(len(x),1/rate)
        bands=np.array([sum(power[(f>=lo)&(f<hi)]) for lo,hi in [(0,200),(200,800),(800,2000),(2000,4000),(4000,8001)]])
        bands/=max(sum(bands),1e-12)
        return float(20*np.log10(max(float(np.sqrt(np.mean(x*x))),1e-9))),bands
    da,fa=feature(a); db,fb=feature(b)
    return {'time':t,'before_rms_db':round(da,2),'after_rms_db':round(db,2),'energy_step_db':round(db-da,2),'spectral_band_l1':round(float(sum(abs(fa-fb))),4),'sample_step':round(float(abs(audio[k]-audio[k-1])),5),'both_audible_signal':min(da,db)>-45,'interpretation':'candidate only; a new phoneme, genuine reply or room change also changes spectrum'}
def coverage_ratio(start,end,ranges):
    return sum(max(0,min(end,r['end'])-max(start,r['start'])) for r in ranges)/max(end-start,1e-9)
from workflow_orchestrator import heavy_operation, resolve_executable

@heavy_operation
def enhance(package,out,vendor=None):
    guard=require_isolated(); p=read(package); media=local_file(p['media']); base=Path(package).parent; out=Path(out).resolve()
    if p.get('director_job') and out.is_relative_to(Path(p['director_job']).resolve()): raise ValueError('no perception writes in Director production')
    if sha(media)!=p['identity']['media_sha256']: raise ValueError('master input changed')
    if vendor: sys.path.insert(0,str(Path(vendor).resolve()))
    import numpy as np,cv2,webrtcvad
    python_network_deny()
    key=digest({'version':VERSION,'media':p['identity']['media_sha256'],'audio':sha(base/'audio.wav'),'cues':sha(base/'subtitles.json'),'cv2':cv2.__version__,'numpy':np.__version__,'vad':webrtcvad.__version__,'size':[WIDTH,HEIGHT]})
    cut_inputs = None
    if 'material_cut_audit_sha256' in p['identity']:
        # Scene detections are distinct from planned joins even when their times nearly coincide.
        cut_inputs = {name: sha(base/name) for name in ('mapping.json', 'shots.json')}
        if any(p['artifact_hashes'].get(str((base/name).resolve())) != value for name,value in cut_inputs.items()):
            raise ValueError('unsealed material cut inputs')
        key = digest([key, p['identity']['material_cut_audit_sha256'], cut_inputs])
    out.mkdir(parents=True,exist_ok=True); receipt=out/'perception.json'
    if receipt.exists():
        old=read(receipt)
        if old['key']!=key: raise ValueError('different perception dependency; use a new revision output')
        if all(Path(f).exists() and sha(f)==h for f,h in old['artifact_hashes'].items()): return old
    start_clock=time.perf_counter(); log=out/'all_frames.log'
    args=['ffmpeg','-hide_banner','-nostdin','-threads','2','-filter_threads','1','-protocol_whitelist','file,pipe','-i',str(media),'-an','-vf',f'scale={WIDTH}:{HEIGHT},format=gray,showinfo','-pix_fmt','gray','-fps_mode','passthrough','-f','rawvideo','pipe:1']
    checkpoint=out/'decoded.json'
    if checkpoint.exists():
        saved=read(checkpoint)
        if saved['media_sha256']!=p['identity']['media_sha256'] or saved['size']!=[WIDTH,HEIGHT] or any(sha(f)!=h for f,h in saved['artifact_hashes'].items()): raise ValueError('invalid temporal checkpoint')
        with (out/'frame_metrics.csv').open(encoding='utf-8') as f: rows=list(csv.DictReader(f))
        times=[float(r['actual_pts_seconds']) for r in rows]; means=np.array([float(r['gray_mean']) for r in rows]); changes=np.array([float(r['mean_absolute_pixel_change']) for r in rows]); blacks=[bool(int(r['near_black'])) for r in rows]; exact=[bool(int(r['near_identical_to_previous'])) for r in rows]
        movements=saved.get('global_motion_samples',[]); child_token=saved['child_token']; video_end=saved['video_end']
    else:
        means=[]; changes=[]; blacks=[]; exact=[]; movements=[]; previous=None; reference=None
        with log.open('w',encoding='utf-8') as error:
            child=subprocess.Popen(resolve_executable(args),stdout=subprocess.PIPE,stderr=error,env=offline_environment(),creationflags=0x08000000|0x00004000)
            try:
                child_token=token_network_policy(child.pid)
                if not child_token['is_appcontainer'] or child_token['standard_network_capabilities']: child.kill(); raise RuntimeError('child network isolation not proven')
                while True:
                    data=child.stdout.read(WIDTH*HEIGHT)
                    if not data: break
                    if len(data)!=WIDTH*HEIGHT: raise RuntimeError('partial raw frame')
                    frame=np.frombuffer(data,dtype=np.uint8).reshape(HEIGHT,WIDTH); index=len(means)
                    means.append(float(np.mean(frame))); blacks.append(float(np.mean(frame<16))>.985)
                    delta=abs(frame.astype(np.int16)-previous.astype(np.int16)) if previous is not None else np.zeros_like(frame,dtype=np.int16)
                    changes.append(float(np.mean(delta))); exact.append(bool(np.max(delta)<=1))
                    if index%30==0:
                        if reference is not None:
                            shift,response=cv2.phaseCorrelate(reference,frame.astype(np.float32)); movements.append({'frame':index,'dx':round(shift[0],3),'dy':round(shift[1],3),'response':round(response,4),'meaning':'global shift candidate; moving people, lighting and cuts can fool phase correlation'})
                        reference=frame.astype(np.float32)
                    previous=frame.copy()
                if child.wait()!=0: raise RuntimeError('full frame decode failed: '+str(log))
            finally:
                if child.poll() is None: child.kill(); child.wait()
                child.stdout.close()
        times=[float(t) for t in re.findall(r'\bn:\s*\d+\s+pts:.*?pts_time:([0-9.]+)',log.read_text(encoding='utf-8'))]
        if len(times)!=len(means): raise RuntimeError(f'PTS/raw frame mismatch {len(times)} != {len(means)}')
        if any(b<=a for a,b in zip(times,times[1:])): raise RuntimeError('non-monotonic original video PTS')
        video_end=times[-1]+(times[-1]-times[-2]); means=np.array(means); changes=np.array(changes)
        with (out/'frame_metrics.csv').open('w',newline='',encoding='utf-8') as f:
            writer=csv.writer(f); writer.writerow(['frame','actual_pts_seconds','gray_mean','mean_absolute_pixel_change','near_black','near_identical_to_previous'])
            writer.writerows((i,t,round(float(means[i]),4),round(float(changes[i]),4),int(blacks[i]),int(exact[i])) for i,t in enumerate(times))
        write(checkpoint,{'media_sha256':p['identity']['media_sha256'],'size':[WIDTH,HEIGHT],'video_end':video_end,'child_token':child_token,'global_motion_samples':movements,'artifact_hashes':{str(f.resolve()):sha(f) for f in [out/'frame_metrics.csv',log]}})
    black=intervals(blacks,times,video_end,.065); freeze=intervals(exact,times,video_end,.5)
    for x in freeze: x['interpretation']='near-identical pixel candidate; an intentional archive still is not a playback failure'
    flash_flags=np.zeros(len(times),dtype=bool)
    for i in range(15,len(times)-15):
        left=float(np.median(means[i-15:i-4])); right=float(np.median(means[i+4:i+15])); baseline=(left+right)/2
        flash_flags[i]=abs(left-right)<10 and means[i]-baseline>20
    flash=[dict(x,interpretation='brightness pulse candidate; not proof of an erroneous inserted flash') for x in intervals(flash_flags,times,video_end,.025) if x['end']-x['start']<=1.2]
    ramps=[]
    for i in range(0,len(times)-30,10):
        sample=means[i:i+30]; d=np.diff(sample); amplitude=float(sample[-1]-sample[0])
        monotonic=max(float(np.mean(d>.1)),float(np.mean(d<-.1)))
        if abs(amplitude)>22 and monotonic>.7: ramps.append({'start':times[i],'end':times[i+29],'amplitude':round(amplitude,2),'kind':'gradual_brightness_transition_candidate','confidence':'candidate','limitation':'may be fade, exposure change or light effect; dissolve type remains unconfirmed'})
    shots=read(base/'shots.json')['detected_cuts']; mapping=read(base/'mapping.json')['segments']
    cut_times=sorted(set(shots+[s['start'] for s in mapping if s['start']>0]))
    cuts=[]
    for t in cut_times:
        i=int(np.searchsorted(times,t)); nearby=[{'frame':j,'pts':times[j],'delta':round(float(changes[j]),3),'brightness':round(float(means[j]),3)} for j in range(max(0,i-8),min(len(times),i+9))]
        cuts.append({'time':t,'timecode':tc(t),'actual_frame_window':nearby,'continuity':'candidate evidence only; continuity aesthetics requires context'})
    for m in movements: m['time']=times[m['frame']]
    # Local original PCM is reused. WebRTC decides activity, not identity, words or emotion.
    with wave.open(str(base/'audio.wav'),'rb') as w:
        rate=w.getframerate(); pcm=w.readframes(w.getnframes())
    audio=np.frombuffer(pcm,dtype='<i2').astype(np.float32)/32768; audio_end=len(audio)/rate
    vad=webrtcvad.Vad(2); step=int(rate*.02); flags=[vad.is_speech(pcm[k*2:(k+step)*2],rate) for k in range(0,len(audio)-step+1,step)]
    vt=[i*.02 for i in range(len(flags))]; speech=intervals(flags,vt,len(flags)*.02,.02)
    voiced_seconds=sum(r['end']-r['start'] for r in speech)
    boundaries=[v for t in cut_times for v in [spectral_boundary(audio,rate,t)] if v]
    cues=read(base/'subtitles.json'); align=[]; turns=[]
    for cue in cues:
        a,b=cue['start'],cue['end']; en=cue.get('en',cue.get('text','')); ratio=coverage_ratio(a,b,speech)
        if ratio<.12 and b-a>.4: align.append({'id':cue['id'],'start':a,'end':b,'speech_activity_ratio':round(ratio,3),'caption':en,'confidence':'candidate','reason':'little WebRTC speech activity; soft voice, laughter or an ASR cue can be valid'})
        if en.strip().endswith('?'): turns.append({'start':a,'end':b,'basis':'question-form output text; actual speaker identity unverified','confidence':'candidate'})
    short_speech=[dict(r,kind='short_activity_candidate',meaning='not a proven cut word; laughs and quiet replies can be short') for r in speech if r['end']-r['start']<.12]
    chapter=[]
    for c in p['chapters']:
        ix=(np.array(times)>=c['start'])&(np.array(times)<c['end']); count=sum(c['start']<=t<c['end'] for t in shots)
        chapter.append({'id':c['id'],'start':c['start'],'end':c['end'],'decoded_frames':int(sum(ix)),'actual_video_pts_range':[float(np.array(times)[ix][0]),float(np.array(times)[ix][-1])],'cut_count':count,'cuts_per_minute':count*60/(c['end']-c['start']),'pixel_change_mean':round(float(np.mean(changes[ix])),4),'speech_activity_seconds':round(coverage_ratio(c['start'],min(c['end'],audio_end),speech)*(min(c['end'],audio_end)-c['start']),3),'audio_range':[c['start'],min(c['end'],audio_end)],'semantic_audiovisual_perception':'PENDING','never_an_aesthetic_score':True})
    # Face/layout candidates use raw local cached frames, not cloud vision. Haar misses profiles; no identity inference.
    # OpenCV native fopen cannot reliably load Chinese Windows paths. Python reads bytes/text first.
    cascade_xml=(Path(cv2.data.haarcascades)/'haarcascade_frontalface_default.xml').read_text(encoding='utf-8')
    storage=cv2.FileStorage(cascade_xml,cv2.FILE_STORAGE_READ|cv2.FILE_STORAGE_MEMORY)
    face_detector=cv2.CascadeClassifier(); face_detector.read(storage.getFirstTopLevelNode()); storage.release(); face_rows=[]
    if face_detector.empty(): raise RuntimeError('local Haar dependency missing')
    selected=read(base/'frames.json'); selected=[r for i,r in enumerate(selected) if i%4==0 or any(abs(r['time']-x)<1 for x in [193.95,485.083,1031,1140,1165.783,1205.367,1517.54,1736.233,1938.733])]
    for row in selected:
        image=cv2.imdecode(np.frombuffer(Path(row['path']).read_bytes(),dtype=np.uint8),cv2.IMREAD_COLOR)
        if image is None: raise ValueError('local cached frame decode failed')
        h,width=image.shape[:2]; scaled=cv2.resize(image,(640,round(h*640/width))); gray=cv2.cvtColor(scaled,cv2.COLOR_BGR2GRAY)
        faces=face_detector.detectMultiScale(gray,1.1,4,minSize=(35,35)); boxes=[[round(float(x)/640,4),round(float(y)/scaled.shape[0],4),round(float(w)/640,4),round(float(hh)/scaled.shape[0],4)] for x,y,w,hh in faces]
        overlap=[box for box in boxes if box[1]+box[3]>.80]
        face_rows.append({'time':row['time'],'frame_path':row['path'],'frame_sha256':sha(row['path']),'frontal_face_boxes_normalized':boxes,'subtitle_lower_zone_overlap_candidates':overlap,'limitation':'Haar detects frontal faces only; lower zone is a geometry hint, not OCR-confirmed subtitle occlusion'})
    write(out/'visual_candidates.json',{'all_frame_count':len(times),'actual_pts_range':[times[0],times[-1]],'video_end':video_end,'black':black,'freeze':freeze,'flash':flash,'gradual_transition_candidates':ramps,'cut_continuity':cuts,'global_motion_samples':movements,'face_layout_samples':face_rows})
    write(out/'audio_candidates.json',{'actual_pcm_range':[0,audio_end],'vad_tested_range':[0,len(flags)*.02],'vad_provider':'webrtcvad-wheels mode 2, 20ms mono PCM16k','activity_seconds':voiced_seconds,'activity_intervals':speech,'spectral_boundaries':boundaries,'caption_alignment_candidates':align,'question_turn_candidates':turns,'short_activity_candidates':short_speech,'continuous_listening':'PENDING','diarization':'PENDING: question candidates do not identify speakers','lip_sync':'PENDING'})
    write(out/'chapter_coverage.json',chapter)
    result={'schema_version':1,'version':VERSION,'key':key,'media_sha256':p['identity']['media_sha256'],'package':str(Path(package).resolve()),'local_media_only':True,'network_guard':guard,'child_token':child_token,'cv2_version':cv2.__version__,'all_frame_count':len(times),'visual_candidates':{'black':len(black),'freeze':len(freeze),'flash':len(flash),'gradual':len(ramps)},'audio_activity_seconds':round(voiced_seconds,3),'wall_seconds':round(time.perf_counter()-start_clock,3),'limitations':['candidate metrics do not judge quality','continuous hearing, visual semantics and lip sync not completed','Haar layout estimates are not verified occlusion','WebRTC VAD may miss soft speech'],'artifact_hashes':{str(f.resolve()):sha(f) for f in out.iterdir() if f.is_file() and f.name!='perception.json'}}
    if sha(media)!=p['identity']['media_sha256']: raise ValueError('master changed during analysis')
    if cut_inputs is not None:
        if any(sha(base/name) != value for name,value in cut_inputs.items()):
            raise ValueError('material cut inputs changed during analysis')
        result['material_cut_inputs'] = cut_inputs
    result['numpy_version']=np.__version__; result['vad_version']=webrtcvad.__version__
    write(receipt,result); return result
if __name__=='__main__':
    import argparse
    ap=argparse.ArgumentParser(); ap.add_argument('--package',required=True); ap.add_argument('--out',required=True); ap.add_argument('--vendor',required=True); a=ap.parse_args()
    print(json.dumps(enhance(a.package,a.out,a.vendor),ensure_ascii=False,indent=2))
