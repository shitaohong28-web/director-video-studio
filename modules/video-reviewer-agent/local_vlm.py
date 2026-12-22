"""Bounded offline CPU VLM experiments. Outputs are candidates, never aesthetic verdicts."""
from __future__ import annotations
import ctypes as c,json,os,re,subprocess,time
from ctypes import wintypes as w
from pathlib import Path
from media import read,write,sha,digest
from media_policy import require_isolated,local_file,offline_environment,token_network_policy

MODEL_SHA='6f67b8036b2469fcd71728702720c6b51aebd759b78137a8120733b4d66438bc'
PROJECTOR_SHA='921dc7e259f308e5b027111fa185efcbf33db13f6e35749ddf7f5cdb60ef520b'
def peak_memory(handle):
    class Memory(c.Structure):
        _fields_=[('cb',w.DWORD),('PageFaultCount',w.DWORD)]+[(k,c.c_size_t) for k in ['PeakWorkingSetSize','WorkingSetSize','QuotaPeakPagedPoolUsage','QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage','QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage']]
    p=c.WinDLL('psapi',use_last_error=True); p.GetProcessMemoryInfo.argtypes=[w.HANDLE,c.c_void_p,w.DWORD]
    m=Memory(); m.cb=c.sizeof(m)
    if not p.GetProcessMemoryInfo(w.HANDLE(int(handle)),c.byref(m),m.cb): raise c.WinError(c.get_last_error())
    return {'peak_working_set_bytes':m.PeakWorkingSetSize,'working_set_bytes':m.WorkingSetSize,'peak_commit_bytes':m.PeakPagefileUsage}
from workflow_orchestrator import heavy_operation

@heavy_operation
def infer(runtime,images,prompt,out,timeout=90,memory_limit=2500*1024*1024):
    guard=require_isolated(); runtime=Path(runtime); out=Path(out); out.mkdir(parents=True,exist_ok=True)
    if not images or len(images)>4: raise ValueError('bounded test requires 1..4 frames')
    exe=local_file(runtime/'llama/llama-mtmd-cli.exe'); model=local_file(runtime/'models/SmolVLM2-500M-Video-Instruct-Q8_0.gguf'); proj=local_file(runtime/'models/mmproj-SmolVLM2-500M-Video-Instruct-Q8_0.gguf')
    if sha(model)!=MODEL_SHA or sha(proj)!=PROJECTOR_SHA: raise ValueError('unverified VLM weights')
    files=[local_file(i) for i in images]
    if not files or len(files)>4: raise ValueError('bounded test requires 1..4 frames')
    key=digest({'exe':sha(exe),'weights':[MODEL_SHA,PROJECTOR_SHA],'images':[sha(f) for f in files],'prompt':prompt,'timeout':timeout,'limit':memory_limit})
    receipt=out/'result.json'
    if receipt.exists():
        old=read(receipt)
        if old['key']!=key: raise ValueError('changed VLM test; use new output directory')
        if all(sha(f)==h for f,h in old['artifact_hashes'].items()): return old
    args=[str(exe),'-m',str(model),'--mmproj',str(proj),'--image',','.join(map(str,files)),'-p',prompt,'-t','2','-tb','2','-ngl','0','--device','none','--no-mmproj-offload','--no-warmup','-c','2048','-n','96','--temp','0','--seed','7','--perf','--poll','0']
    started=time.perf_counter(); peak=0; commit=0; first_output=None; stopped=None
    stdout=out/'stdout.txt'; stderr=out/'stderr.txt'
    with stdout.open('w',encoding='utf-8') as fo,stderr.open('w',encoding='utf-8') as fe:
        child=subprocess.Popen(args,stdout=fo,stderr=fe,stdin=subprocess.DEVNULL,env=offline_environment(),creationflags=0x08000000|0x00004000)
        try:
            token=token_network_policy(child.pid)
            if not token['is_appcontainer'] or token['standard_network_capabilities']: raise RuntimeError('VLM child network isolation unproven')
            while child.poll() is None:
                memory=peak_memory(child._handle); peak=max(peak,memory['peak_working_set_bytes']); commit=max(commit,memory['peak_commit_bytes'])
                if stdout.stat().st_size and first_output is None: first_output=time.perf_counter()-started
                if time.perf_counter()-started>timeout: stopped='TIMEOUT'; child.kill(); break
                if peak>memory_limit: stopped='MEMORY_LIMIT'; child.kill(); break
                time.sleep(.10)
            child.wait()
            final_memory=peak_memory(child._handle); peak=max(peak,final_memory['peak_working_set_bytes']); commit=max(commit,final_memory['peak_commit_bytes'])
        finally:
            if child.poll() is None: child.kill(); child.wait()
    error=stderr.read_text(encoding='utf-8',errors='replace'); result=stdout.read_text(encoding='utf-8',errors='replace')
    timings=re.findall(r'.*(?:load time|prompt eval time|eval time|image.*(?:ms|token)|encoding.*(?:ms|token)).*',error)
    data={'key':key,'model':'SmolVLM2-500M Q8_0','cpu_threads':2,'gpu_offload':False,'network_guard':guard,'child_token':token,'actual_input_frames':len(files),'frames':[{'path':str(f),'sha256':sha(f)} for f in files],'wall_seconds':round(time.perf_counter()-started,3),'time_to_first_stdout_seconds':first_output,'peak_working_set_bytes':peak,'peak_commit_bytes':commit,'load_and_inference_timings':timings,'exit_code':child.returncode,'fallback_reason':stopped or ('EXECUTION_ERROR' if child.returncode else None),'text':result,'status':'FALLBACK' if stopped or child.returncode else 'EXPERIMENTAL_CANDIDATE','argv':args,'artifact_hashes':{str(f.resolve()):sha(f) for f in [stdout,stderr]},'limitations':['sampled frames only','500M model is not continuous video/audio comprehension','no finding accepted without independent verification']}
    write(receipt,data); return data
if __name__=='__main__':
    import argparse
    a=argparse.ArgumentParser(); a.add_argument('--runtime',required=True); a.add_argument('--image',action='append',required=True); a.add_argument('--prompt',required=True); a.add_argument('--out',required=True); a.add_argument('--timeout',type=float,default=90); v=a.parse_args()
    print(json.dumps(infer(v.runtime,v.image,v.prompt,v.out,v.timeout),ensure_ascii=False,indent=2))
