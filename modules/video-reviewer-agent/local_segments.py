"""Dense local color/edge evidence with original PTS; no global seek offset assumption."""
import json,re,subprocess,time
from pathlib import Path
from media import read,write,sha,digest
from media_policy import require_isolated,local_file,offline_environment,token_network_policy
from local_vlm import peak_memory
from workflow_orchestrator import heavy_operation, resolve_executable

@heavy_operation
def analyze(media,start,end,out,vendor):
    start=float(start); end=float(end)
    import sys
    require_isolated(); media=local_file(media); sys.path.insert(0,str(Path(vendor).resolve()))
    import numpy as np,cv2
    if not 0<=start<end or end-start>45: raise ValueError('dense segment limit 45 seconds')
    out=Path(out).resolve()
    if out.is_relative_to(media.parent): raise ValueError('no source-directory writes')
    out.mkdir(parents=True,exist_ok=True); receipt=out/'segment.json'; key=digest({'input':sha(media),'range':[start,end],'cv2':cv2.__version__,'size':[320,180]})
    if receipt.exists():
        old=read(receipt)
        if old['key']!=key: raise ValueError('changed segment input')
        if all(sha(f)==h for f,h in old['artifact_hashes'].items()): return old
    args=['ffmpeg','-hide_banner','-nostdin','-threads','2','-filter_threads','1','-protocol_whitelist','file,pipe','-ss',str(start),'-t',str(end-start),'-copyts','-i',str(media),'-an','-vf','scale=320:180,format=bgr24,showinfo','-pix_fmt','bgr24','-fps_mode','passthrough','-f','rawvideo','pipe:1']
    log=out/'decode.log'; rows=[]; begun=time.perf_counter(); peak=0; previous=None
    with log.open('w',encoding='utf-8') as f:
        child=subprocess.Popen(resolve_executable(args),stdout=subprocess.PIPE,stderr=f,stdin=subprocess.DEVNULL,env=offline_environment(),creationflags=0x08000000|0x00004000)
        try:
            token=token_network_policy(child.pid)
            if not token['is_appcontainer'] or token['standard_network_capabilities']: raise RuntimeError('dense child isolation unproven')
            while True:
                data=child.stdout.read(320*180*3)
                if not data: break
                if len(data)!=320*180*3: raise RuntimeError('partial BGR frame')
                image=np.frombuffer(data,dtype=np.uint8).reshape(180,320,3); hsv=cv2.cvtColor(image,cv2.COLOR_BGR2HSV)
                warm=((hsv[:,:,0]<30)|(hsv[:,:,0]>170))&(hsv[:,:,1]>100)&(hsv[:,:,2]>90)
                gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
                rows.append({'frame_in_segment':len(rows),'warm_saturated_pixel_ratio':round(float(np.mean(warm)),4),'brightness':round(float(np.mean(gray)),3),'pixel_change':round(float(np.mean(abs(image.astype(np.int16)-previous.astype(np.int16)))),3) if previous is not None else None,'edge_density':round(float(np.mean(cv2.Canny(gray,80,180)>0)),4)})
                previous=image.copy()
                if len(rows)%30==0: peak=max(peak,peak_memory(child._handle)['peak_working_set_bytes'])
            if child.wait(): raise RuntimeError('dense decode failed')
        finally:
            if child.poll() is None: child.kill(); child.wait()
            child.stdout.close()
    times=[float(t) for t in re.findall(r'\bn:\s*\d+\s+pts:.*?pts_time:([0-9.]+)',log.read_text(encoding='utf-8'))]
    if len(times)!=len(rows) or not times or abs(times[0]-start)>.05 or times[-1]>end+.05: raise ValueError('original PTS not preserved; do not guess a global seek offset')
    for row,t in zip(rows,times): row['actual_pts_seconds']=t
    write(out/'metrics.json',rows)
    data={'key':key,'actual_pts_range':[times[0],times[-1]],'actual_frames':len(rows),'requested_range':[start,end],'wall_seconds':round(time.perf_counter()-begun,3),'peak_decoder_working_set_bytes':peak,'network_token':token,'max_warm_ratio':max(r['warm_saturated_pixel_ratio'] for r in rows),'warm_peak_time':max(rows,key=lambda r:r['warm_saturated_pixel_ratio'])['actual_pts_seconds'],'limitations':['warm pixels/edges are candidates, not an aesthetic judgment','subtitles/exposure/stills affect metrics','no OCR or continuous hearing in this operation'],'artifact_hashes':{str(f.resolve()):sha(f) for f in [log,out/'metrics.json']}}
    write(receipt,data); return data
if __name__=='__main__':
    import argparse
    a=argparse.ArgumentParser(); a.add_argument('media'); a.add_argument('--start',type=float,required=True); a.add_argument('--end',type=float,required=True); a.add_argument('--out',required=True); a.add_argument('--vendor',required=True); v=a.parse_args(); print(json.dumps(analyze(v.media,v.start,v.end,v.out,v.vendor),ensure_ascii=False,indent=2))
