"""LOCAL_MEDIA_ONLY. Production requires a Windows token. Mac supports two bounded workers."""
from __future__ import annotations
import ctypes as c,os,socket,sys
from ctypes import wintypes as w
from pathlib import Path
LOCAL_MEDIA_ONLY=True
_receipt=None
def token_network_policy(pid=None):
    if os.name!='nt': raise RuntimeError('LOCAL_GUARD_UNVERIFIED: Windows AppContainer required on this installation')
    a=c.WinDLL('advapi32',use_last_error=True); k=c.WinDLL('kernel32',use_last_error=True)
    k.GetCurrentProcess.restype=w.HANDLE; k.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD]; k.OpenProcess.restype=w.HANDLE
    k.CloseHandle.argtypes=[w.HANDLE]; a.OpenProcessToken.argtypes=[w.HANDLE,w.DWORD,c.POINTER(w.HANDLE)]
    a.GetTokenInformation.argtypes=[w.HANDLE,c.c_int,c.c_void_p,w.DWORD,c.POINTER(w.DWORD)]
    a.ConvertSidToStringSidW.argtypes=[c.c_void_p,c.POINTER(w.LPWSTR)]; k.LocalFree.argtypes=[c.c_void_p]
    process=k.OpenProcess(0x1000,False,pid) if pid else k.GetCurrentProcess(); token=w.HANDLE()
    if not a.OpenProcessToken(process,8,c.byref(token)): raise c.WinError(c.get_last_error())
    try:
        yes=w.DWORD(); needed=w.DWORD()
        if not a.GetTokenInformation(token,29,c.byref(yes),4,c.byref(needed)): raise c.WinError(c.get_last_error())
        a.GetTokenInformation(token,30,None,0,c.byref(needed)); buf=c.create_string_buffer(needed.value)
        if not a.GetTokenInformation(token,30,buf,needed,c.byref(needed)): raise c.WinError(c.get_last_error())
        class SA(c.Structure): _fields_=[('Sid',c.c_void_p),('Attributes',w.DWORD)]
        count=c.cast(buf,c.POINTER(w.DWORD))[0]; offset=(4+c.alignment(SA)-1)//c.alignment(SA)*c.alignment(SA)
        caps=[]
        for item in (SA*count).from_address(c.addressof(buf)+offset):
            s=w.LPWSTR()
            if not a.ConvertSidToStringSidW(item.Sid,c.byref(s)): raise c.WinError(c.get_last_error())
            caps.append(s.value); k.LocalFree(c.cast(s,c.c_void_p))
        return {'is_appcontainer':bool(yes.value),'capability_sids':caps,'standard_network_capabilities':sorted(set(caps)&{'S-1-15-3-1','S-1-15-3-2','S-1-15-3-3'})}
    finally:
        k.CloseHandle(token)
        if pid: k.CloseHandle(process)
def activate_mac_worker(proof):
    """Authenticate this process before admitting a local macOS trial worker."""
    global _receipt
    if sys.platform != "darwin" or _receipt is not None:
        raise RuntimeError("LOCAL_GUARD_UNVERIFIED")
    from studio_mac_guard import _check_probe, _deny_test
    for item in ("parent","child"):
        _check_probe(proof[item])
    actual = _deny_test(os.environ["DIRECTOR_DENY_PROBE"])
    if actual != proof["parent"] or actual["pid"] == proof["child"]["pid"]:
        raise RuntimeError("LOCAL_GUARD_UNVERIFIED")
    _receipt = {"mode": "LOCAL_MEDIA_ONLY", "pid": os.getpid(),
                "proof_scope": "macOS interview worker only", "preflight": proof,
                "media_to_existing_codex": "text summary/metadata only", "external_inference": "DENIED"}

def require_isolated():
    global _receipt
    if _receipt is not None and _receipt.get("pid") == os.getpid(): return _receipt
    token=token_network_policy()
    if not token['is_appcontainer'] or token['standard_network_capabilities']: raise RuntimeError('LOCAL_GUARD_UNVERIFIED: no network-isolated AppContainer, media path stopped')
    # Zero-content permission probe: it must be denied by Windows, not merely time out.
    with socket.socket() as s:
        s.settimeout(2); error=s.connect_ex(('1.1.1.1',443))
    if error!=10013: raise RuntimeError('LOCAL_GUARD_UNVERIFIED: outbound denial not proven, media path stopped')
    _receipt={'mode':'LOCAL_MEDIA_ONLY','pid':os.getpid(),'token':token,'zero_payload_tcp_probe_error':error,'proof_scope':'current Windows AppContainer and inherited child token; no claim about unrelated processes','media_to_existing_codex':'text summary/metadata only','external_inference':'DENIED'}
    return _receipt
def local_file(path):
    if '://' in str(path) or str(path).startswith(('\\\\','//')): raise ValueError('remote media paths prohibited')
    p=Path(path).resolve()
    if not p.is_file(): raise ValueError('local file missing: '+str(p))
    return p
def offline_environment():
    # Children inherit the enforced OS token; these flags additionally disable provider download fallbacks.
    env=dict(os.environ)
    for key in list(env):
        if any(x in key.upper() for x in ['API_KEY','ACCESS_TOKEN','AUTH_TOKEN','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY']): env.pop(key,None)
    env.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1',DO_NOT_TRACK='1',OMP_NUM_THREADS='2')
    return env
def python_network_deny():
    def hook(event,args):
        if event in {'socket.connect','socket.getaddrinfo','socket.bind','urllib.Request'}: raise PermissionError('LOCAL_MEDIA_ONLY: Python network disabled after guard verification')
    sys.addaudithook(hook)
