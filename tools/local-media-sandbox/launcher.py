"""Zero-media Windows AppContainer prototype. No installs, elevation or network caps.

Usage: specified-python -I -S appcontainer_launcher.py probe|revoke
`run` is an opt-in command runner. No media command is invoked by `probe`.
"""
from __future__ import annotations
import ctypes as c
from ctypes import wintypes as w
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parent
PYTHON = Path(os.environ.get('VIDEO_DIRECTOR_PYTHON', sys.executable)).resolve()
SOURCE_GUARD = ROOT.parents[1] / 'modules/video-reviewer-agent/media_policy.py'
PROFILE = 'Codex.VideoStudio.ZeroMediaProbe.20261023'
MANIFEST = ROOT / 'acl_manifest.json'
REPORT = ROOT / 'probe_report.json'
K = c.WinDLL('kernel32', use_last_error=True)
A = c.WinDLL('advapi32', use_last_error=True)
U = c.WinDLL('userenv', use_last_error=True)
P = c.c_void_p
SZ = c.c_size_t

class TRUSTEE(c.Structure):
    _fields_ = [('pMultipleTrustee', P), ('MultipleTrusteeOperation', w.DWORD),
                ('TrusteeForm', w.DWORD), ('TrusteeType', w.DWORD), ('ptstrName', P)]
class EXPLICIT_ACCESS(c.Structure):
    _fields_ = [('grfAccessPermissions', w.DWORD), ('grfAccessMode', w.DWORD),
                ('grfInheritance', w.DWORD), ('Trustee', TRUSTEE)]
class SECURITY_CAPABILITIES(c.Structure):
    _fields_ = [('AppContainerSid', P), ('Capabilities', P),
                ('CapabilityCount', w.DWORD), ('Reserved', w.DWORD)]
class STARTUPINFO(c.Structure):
    _fields_ = [('cb', w.DWORD), ('lpReserved', w.LPWSTR), ('lpDesktop', w.LPWSTR),
                ('lpTitle', w.LPWSTR), ('dwX', w.DWORD), ('dwY', w.DWORD),
                ('dwXSize', w.DWORD), ('dwYSize', w.DWORD), ('dwXCountChars', w.DWORD),
                ('dwYCountChars', w.DWORD), ('dwFillAttribute', w.DWORD),
                ('dwFlags', w.DWORD), ('wShowWindow', w.WORD), ('cbReserved2', w.WORD),
                ('lpReserved2', P), ('hStdInput', w.HANDLE),
                ('hStdOutput', w.HANDLE), ('hStdError', w.HANDLE)]
class STARTUPINFOEX(c.Structure):
    _fields_ = [('StartupInfo', STARTUPINFO), ('lpAttributeList', P)]
class PROCESS_INFORMATION(c.Structure):
    _fields_ = [('hProcess', w.HANDLE), ('hThread', w.HANDLE),
                ('dwProcessId', w.DWORD), ('dwThreadId', w.DWORD)]
class JOB_BASIC_LIMIT(c.Structure):
    _fields_ = [('PerProcessUserTimeLimit', c.c_int64), ('PerJobUserTimeLimit', c.c_int64),
                ('LimitFlags', w.DWORD), ('MinimumWorkingSetSize', SZ),
                ('MaximumWorkingSetSize', SZ), ('ActiveProcessLimit', w.DWORD),
                ('Affinity', SZ), ('PriorityClass', w.DWORD), ('SchedulingClass', w.DWORD)]
class IO_COUNTERS(c.Structure):
    _fields_ = [(name, c.c_uint64) for name in ('ReadOperationCount', 'WriteOperationCount',
                'OtherOperationCount', 'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]
class JOB_EXTENDED_LIMIT(c.Structure):
    _fields_ = [('BasicLimitInformation', JOB_BASIC_LIMIT), ('IoInfo', IO_COUNTERS),
                ('ProcessMemoryLimit', SZ), ('JobMemoryLimit', SZ),
                ('PeakProcessMemoryUsed', SZ), ('PeakJobMemoryUsed', SZ)]

K.LocalFree.argtypes = [P]
K.CloseHandle.argtypes = [w.HANDLE]
K.GetCurrentProcess.restype = w.HANDLE
A.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)]
A.GetTokenInformation.argtypes = [w.HANDLE, c.c_int, P, w.DWORD, c.POINTER(w.DWORD)]
A.ConvertSidToStringSidW.argtypes = [P, c.POINTER(w.LPWSTR)]
A.GetNamedSecurityInfoW.argtypes = [w.LPWSTR, w.DWORD, w.DWORD, P, P, c.POINTER(P), P, c.POINTER(P)]
A.GetNamedSecurityInfoW.restype = w.DWORD
A.SetNamedSecurityInfoW.argtypes = [w.LPWSTR, w.DWORD, w.DWORD, P, P, P, P]
A.SetNamedSecurityInfoW.restype = w.DWORD
A.GetSecurityDescriptorControl.argtypes = [P, c.POINTER(w.WORD), c.POINTER(w.DWORD)]
A.GetSecurityDescriptorControl.restype = w.BOOL
A.SetEntriesInAclW.argtypes = [w.DWORD, c.POINTER(EXPLICIT_ACCESS), P, c.POINTER(P)]
A.SetEntriesInAclW.restype = w.DWORD
A.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [P, w.DWORD, w.DWORD, c.POINTER(w.LPWSTR), P]
A.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD, c.POINTER(P), P]
A.GetSecurityDescriptorDacl.argtypes = [P, c.POINTER(w.BOOL), c.POINTER(P), c.POINTER(w.BOOL)]
U.CreateAppContainerProfile.argtypes = [w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, P, w.DWORD, c.POINTER(P)]
U.CreateAppContainerProfile.restype = c.c_long
U.DeriveAppContainerSidFromAppContainerName.argtypes = [w.LPCWSTR, c.POINTER(P)]
U.DeriveAppContainerSidFromAppContainerName.restype = c.c_long
U.DeleteAppContainerProfile.argtypes = [w.LPCWSTR]
U.DeleteAppContainerProfile.restype = c.c_long
A.FreeSid.argtypes = [P]
K.InitializeProcThreadAttributeList.argtypes = [P, w.DWORD, w.DWORD, c.POINTER(SZ)]
K.UpdateProcThreadAttribute.argtypes = [P, w.DWORD, SZ, P, SZ, P, P]
K.DeleteProcThreadAttributeList.argtypes = [P]
K.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, P, P, w.BOOL, w.DWORD, P, w.LPCWSTR, P, c.POINTER(PROCESS_INFORMATION)]
K.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
K.ResumeThread.argtypes = [w.HANDLE]
K.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
K.GetExitCodeProcess.argtypes = [w.HANDLE, c.POINTER(w.DWORD)]
K.CreateJobObjectW.argtypes = [P, w.LPCWSTR]
K.CreateJobObjectW.restype = w.HANDLE
K.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, P, w.DWORD]
K.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
K.CreateMutexW.argtypes = [P, w.BOOL, w.LPCWSTR]
K.CreateMutexW.restype = w.HANDLE
K.ReleaseMutex.argtypes = [w.HANDLE]

def check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())
def error_code(code):
    if code:
        raise c.WinError(code)
def write_json(path, value):
    temporary = path.with_name(path.name + '.pending')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding='utf-8')
    # Windows indexers and readers can deny replacement briefly. Keep the
    # previous complete journal readable and never reapply the grant on retry.
    for delay in (.025, .05, .1, .2, .4, None):
        try:
            os.replace(temporary, path)
            return
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)
def sid_text(sid):
    s = w.LPWSTR()
    check(A.ConvertSidToStringSidW(sid, c.byref(s)))
    try:
        return s.value
    finally:
        K.LocalFree(c.cast(s, P))
def profile_sid():
    sid = P()
    result = U.CreateAppContainerProfile(PROFILE, PROFILE, 'Zero-media local isolation probe', None, 0, c.byref(sid))
    created = result == 0
    if result & 0xffffffff == 0x800700b7:
        result = U.DeriveAppContainerSidFromAppContainerName(PROFILE, c.byref(sid))
    if result:
        raise RuntimeError(f'AppContainer profile API failed: 0x{result & 0xffffffff:08x}')
    return sid, created
def read_dacl(path):
    sd, acl, out = P(), P(), w.LPWSTR()
    error_code(A.GetNamedSecurityInfoW(str(path), 1, 4, None, None, c.byref(acl), None, c.byref(sd)))
    try:
        check(A.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 4, c.byref(out), None))
        try:
            return out.value
        finally:
            K.LocalFree(c.cast(out, P))
    finally:
        K.LocalFree(sd)

def same_dacl(left, right):
    # SetNamedSecurityInfo may add SE_DACL_AUTO_INHERITED bookkeeping when
    # restoring an inherited DACL. Compare every ACE and all other controls;
    # never ignore protection flags, access masks, SIDs or inheritance ACE bits.
    import re
    def normalized(value):
        return re.sub(r'^D:([^()]*)', lambda m: 'D:'+m.group(1).replace('AI',''), value)
    return normalized(left)==normalized(right)

def dacl_flags(descriptor):
    # SetNamedSecurityInfoW otherwise re-enables inheritance on protected
    # directories, including private 0700 folders created by Python 3.13+.
    # Mirror the original control bit both for grants and for restoration.
    control, revision = w.WORD(), w.DWORD()
    check(A.GetSecurityDescriptorControl(descriptor, c.byref(control), c.byref(revision)))
    return 4 | (0x80000000 if control.value & 0x1000 else 0)


def restore_dacl(path, sddl):
    sd, acl = P(), P()
    present, defaulted = w.BOOL(), w.BOOL()
    check(A.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, c.byref(sd), None))
    try:
        check(A.GetSecurityDescriptorDacl(sd, c.byref(present), c.byref(acl), c.byref(defaulted)))
        error_code(A.SetNamedSecurityInfoW(str(path), 1, dacl_flags(sd), None, None, acl, None))
    finally:
        K.LocalFree(sd)
def grant(path, sid, access, inheritance=0):
    sd, old, new = P(), P(), P()
    error_code(A.GetNamedSecurityInfoW(str(path), 1, 4, None, None, c.byref(old), None, c.byref(sd)))
    try:
        entry = EXPLICIT_ACCESS(access, 1, inheritance, TRUSTEE(None, 0, 0, 0, sid))
        error_code(A.SetEntriesInAclW(1, c.byref(entry), old, c.byref(new)))
        try:
            error_code(A.SetNamedSecurityInfoW(str(path), 1, dacl_flags(sd), None, None, new, None))
        finally:
            K.LocalFree(new)
    finally:
        K.LocalFree(sd)
def parent_elevation():
    token, size, elevated = w.HANDLE(), w.DWORD(), w.DWORD()
    check(A.OpenProcessToken(K.GetCurrentProcess(), 8, c.byref(token)))
    try:
        check(A.GetTokenInformation(token, 20, c.byref(elevated), 4, c.byref(size)))
        return bool(elevated.value)
    finally:
        K.CloseHandle(token)
def runtime_paths():
    # Preload exactly the modules used by probe.py, including Windows codec imports.
    import ctypes.wintypes, socket, pathlib, subprocess, traceback, encodings.gbk, encodings.utf_8, encodings.ascii
    runtime = PYTHON.parent
    # The embeddable release ships its stdlib in a ZIP and libffi beside
    # python.exe. Grant the exact files needed before the first probe only.
    py = f'python{sys.version_info.major}{sys.version_info.minor}'
    extra = (py + '.dll', 'python3.dll', 'vcruntime140.dll', 'vcruntime140_1.dll',
             'DLLs/libffi-8.dll', 'libffi-8.dll', py + '.zip', py + '._pth', 'python._pth')
    files = {PYTHON}
    for name in extra:
        candidate = runtime / name
        if candidate.is_file():
            if candidate.is_symlink() or not candidate.resolve().is_relative_to(runtime):
                raise RuntimeError('Linked Python runtime dependency: ' + name)
            files.add(candidate)
    for module in list(sys.modules.values()):
        name = getattr(module, '__file__', None)
        if name:
            path = Path(name).resolve()
            if path.is_relative_to(runtime) and path.is_file():
                files.add(path)
    dirs = {runtime}
    for file in files:
        dirs.update(p for p in file.parents if p.is_relative_to(runtime))
    return sorted(dirs, key=str), sorted(files, key=str)
def prepare(sid, created):
    # Preserve every previous DACL before changing it; no recursive grants.
    if MANIFEST.exists():
        state = json.loads(MANIFEST.read_text(encoding='utf-8'))
        if state.get('status') == 'APPLIED':
            if state['sid'] != sid_text(sid):
                raise RuntimeError('Unexpected profile SID drift')
            return state
        if state.get('status') != 'REVOKED':
            raise RuntimeError('Previous ACL operation incomplete; inspect manifest before reapplying')
    dirs, files = runtime_paths()
    local_files = [ROOT / 'probe.py', ROOT / 'media_policy.py']
    entries = [(p, 0x1200a9) for p in dirs + files]
    entries += [(ROOT, 0x1200a9)]
    entries += [(p, 0x120089) for p in local_files]
    state = {'status': 'APPLYING', 'profile': PROFILE, 'profile_created': created,
             'sid': sid_text(sid), 'entries': [], 'scope': 'exact paths; no inheritable ACEs; no recursive ACL changes'}
    for path, mask in entries:
        state['entries'].append({'path': str(path), 'access_mask': hex(mask), 'before_sddl': read_dacl(path), 'applied': False})
    write_json(MANIFEST, state)
    for entry in state['entries']:
        grant(Path(entry['path']), sid, int(entry['access_mask'], 16))
        entry['applied'] = True
        _record_grant(state, entry)
        write_json(MANIFEST, state)
    state['status'] = 'APPLIED'
    write_json(MANIFEST, state)
    return state

def _record_grant(state, entry):
    # Only our fresh profile's ACEs may differ. Never turn somebody else's
    # concurrent change into a trusted snapshot for a later restore.
    import re
    current = read_dacl(Path(entry['path']))
    if state.get('profile_created'):
        pattern = r'\([^()]*;' + re.escape(state['sid']) + r'\)'
        if not same_dacl(re.sub(pattern, '', current), re.sub(pattern, '', entry['before_sddl'])):
            raise RuntimeError('ACL changed while granting access: ' + entry['path'])
    entry['after_sddl'] = current


def extra_grants(sid, state, args):
    """Explicit opt-in paths only. Trees are scanned and fully backed up first."""
    specs = [(Path(p).resolve(strict=True), 0x1200a9, False) for p in args.read]
    specs += [(Path(p).resolve(strict=True), 0x1200a9, True) for p in args.read_tree]
    specs += [(Path(p).resolve(strict=True), 0x1301bf, True) for p in args.write_tree]
    workspace = Path(os.environ.get('VIDEO_DIRECTOR_PRODUCTION_ROOT', str(ROOT.parents[1])))
    forbidden = {Path(p).resolve() for p in (Path.home(), Path.home().parent, workspace, workspace.parent)}
    forbidden.update(Path(p.anchor) for p,_,_ in specs)
    for path, _, tree in specs:
        if path in forbidden or (tree and not path.is_dir()):
            raise RuntimeError(f'Broad root or non-directory tree grant prohibited: {path}')
        if path.is_symlink() or path.is_junction():
            raise RuntimeError(f'Reparse root prohibited: {path}')
    by_path = {entry['path']: entry for entry in state['entries']}
    # Snapshot every affected object's DACL before the first inheritable grant.
    for path, mask, tree in specs:
        targets = [path]
        if tree:
            for directory, dirs, files in os.walk(path, followlinks=False):
                base = Path(directory)
                if any((base / name).is_symlink() or (base / name).is_junction() for name in dirs + files):
                    raise RuntimeError(f'Reparse descendant prohibited under: {base}')
                targets += [base / name for name in dirs + files]
        for target in targets:
            key = str(target)
            if key not in by_path:
                entry = {'path': key, 'before_sddl': read_dacl(target), 'applied': False,
                         'snapshot_only': target != path, 'access_mask': hex(mask)}
                state['entries'].append(entry)
                by_path[key] = entry
    state['status'] = 'APPLYING'
    state.setdefault('extra_grants', []).extend({'path': str(p), 'access_mask': hex(m), 'inherit': t} for p,m,t in specs)
    write_json(MANIFEST, state)
    for path, mask, tree in specs:
        try:
            grant(path, sid, mask, 3 if tree else 0)
        except OSError as exc:
            raise RuntimeError(f'Explicit ACL grant failed at {path}; no automatic privilege escalation') from exc
        for entry in state['entries']:
            target = Path(entry['path'])
            if target == path or (tree and target.is_relative_to(path)):
                if target.exists():
                    _record_grant(state, entry)
                    entry['applied'] = True
                else:
                    entry.update(applied=False, restore_status='PATH_REMOVED')
        write_json(MANIFEST, state)
    state['status'] = 'APPLIED'
    write_json(MANIFEST, state)
    return state

def _interrupted_direct_grant(state, entry, current):
    """Recover a direct read grant only if the single extra ACE is exactly ours."""
    import re
    sid = state.get('sid', '')
    before, mask = entry['before_sddl'], entry.get('access_mask')
    if (not state.get('last_grant_error') or state.get('profile_created') is not True
            or state.get('profile') != PROFILE or entry.get('after_sddl')
            or entry.get('snapshot_only') or mask not in ('0x1200a9', '0x120089')
            or not re.fullmatch(r'S-1-15-2(?:-[0-9]+){7}', sid) or sid in before):
        return False
    rights = (mask, 'FR') if mask == '0x120089' else (mask,)
    for right in rights:
        ace = f'(A;;{right};;;{sid})'
        if current.count(ace) == 1 and same_dacl(current.replace(ace, '', 1), before):
            return True
    return False


def revoke():
    state = json.loads(MANIFEST.read_text(encoding='utf-8'))
    if state['status'] == 'REVOKED':
        return state
    # Refuse to overwrite any independent ACL edits since this prototype's grant.
    import re
    for entry in state['entries']:
        path = Path(entry['path'])
        # A later tree snapshot may include a newly-created file that inherited
        # our own grant. Remove only that profile SID; preserve its other ACEs.
        expected = re.sub(r'\([^()]*;' + re.escape(state['sid']) + r'\)', '', entry['before_sddl'])
        entry['restore_expected_sddl'] = expected
        if not path.exists():
            entry.update(applied=False, restore_status='PATH_REMOVED')
            continue
        current = read_dacl(path)
        if _interrupted_direct_grant(state, entry, current):
            entry.update(applied=True, after_sddl=current, recovered_direct_grant=True)
        if entry['applied'] and same_dacl(current, expected):
            entry.update(applied=False, restore_status='ALREADY_RESTORED')
        elif entry['applied'] and not same_dacl(entry.get('after_sddl',''), current):
            raise RuntimeError('ACL changed independently; automatic restore refused: ' + entry['path'])
    write_json(MANIFEST, state)
    # Parent first: restoring inherited root grants can itself update descendants.
    for index, entry in enumerate(sorted(state['entries'], key=lambda e: len(Path(e['path']).parts))):
        if entry['applied']:
            restore_dacl(Path(entry['path']), entry['restore_expected_sddl'])
            entry['applied'] = False
            entry['restore_status'] = 'RESTORED'
        if index % 128 == 0:
            write_json(MANIFEST, state)
    write_json(MANIFEST, state)
    mismatches = [entry['path'] for entry in state['entries']
                  if Path(entry['path']).exists() and not same_dacl(read_dacl(Path(entry['path'])), entry['restore_expected_sddl'])]
    if mismatches:
        state['restore_mismatches'] = mismatches
        write_json(MANIFEST, state)
        raise RuntimeError('Restored DACL verification failed; profile retained for recovery: ' + mismatches[0])
    if state.get('profile_created'):
        result = U.DeleteAppContainerProfile(PROFILE)
        if result:
            raise RuntimeError(f'DeleteAppContainerProfile failed: 0x{result & 0xffffffff:08x}')
    if state.get('restore_mismatches'):
        state['recovered_mismatches'] = state.pop('restore_mismatches')
    state['status'] = 'REVOKED'
    write_json(MANIFEST, state)
    return state
def launch(sid, command_args=None, cwd=None, timeout=20, log_prefix='probe', memory_mib=2048):
    import msvcrt
    # -I -S removes user site and startup hooks; only the unchanged guard is imported explicitly.
    command_args = command_args or [str(PYTHON), '-I', '-S', '-B', str(ROOT / 'probe.py')]
    if not Path(command_args[0]).is_absolute():
        raise ValueError('Executable path must be absolute')
    executable = Path(command_args[0]).resolve(strict=True)
    command_args = [str(executable), *command_args[1:]]
    command = subprocess.list2cmdline(command_args)
    env = {key: value for key, value in os.environ.items()
           if not any(part in key.upper() for part in ('TOKEN', 'SECRET', 'PASSWORD', 'API_KEY', 'PROXY'))}
    env.update(PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1', HF_HUB_OFFLINE='1',
               TRANSFORMERS_OFFLINE='1', DO_NOT_TRACK='1', OMP_NUM_THREADS='2',
               TEMP=os.environ.get('VIDEO_MEDIA_TEMP', str(ROOT)), TMP=os.environ.get('VIDEO_MEDIA_TEMP', str(ROOT)))
    envbuf = c.create_unicode_buffer('\0'.join(f'{k}={v}' for k,v in sorted(env.items(), key=lambda kv: kv[0].upper())) + '\0\0')
    size = SZ()
    K.InitializeProcThreadAttributeList(None, 2, 0, c.byref(size))
    attrs = c.create_string_buffer(size.value)
    check(K.InitializeProcThreadAttributeList(attrs, 2, 0, c.byref(size)))
    caps = SECURITY_CAPABILITIES(sid, None, 0, 0)
    try:
        check(K.UpdateProcThreadAttribute(attrs, 0, 0x20009, c.byref(caps), c.sizeof(caps), None, None))
        si, pi = STARTUPINFOEX(), PROCESS_INFORMATION()
        si.StartupInfo.cb = c.sizeof(si)
        si.StartupInfo.dwFlags = 0x100
        si.lpAttributeList = c.cast(attrs, P)
        with open(os.devnull, 'rb') as null, open(ROOT / (log_prefix + '.stdout.log'), 'wb') as out, open(ROOT / (log_prefix + '.stderr.log'), 'wb') as err:
            handles = [msvcrt.get_osfhandle(f.fileno()) for f in (null, out, err)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = handles
            handle_list = (w.HANDLE * len(handles))(*handles)
            check(K.UpdateProcThreadAttribute(attrs, 0, 0x20002, handle_list, c.sizeof(handle_list), None, None))
            try:
                check(K.CreateProcessW(str(executable), c.create_unicode_buffer(command), None, None, True,
                                       0x80000 | 0x400 | 0x08000000 | 4, envbuf, str(cwd or ROOT), c.byref(si), c.byref(pi)))
            finally:
                for handle in handles:
                    os.set_handle_inheritable(handle, False)
            try:
                job = K.CreateJobObjectW(None, None)
                check(job)
                limits = JOB_EXTENDED_LIMIT()
                limits.BasicLimitInformation.LimitFlags = 0x2000 | 0x200  # KILL_ON_JOB_CLOSE + total job commit limit.
                limits.JobMemoryLimit = int(memory_mib) * 1024 * 1024
                try:
                    check(K.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)))
                    check(K.AssignProcessToJobObject(job, pi.hProcess))
                except Exception:
                    K.TerminateProcess(pi.hProcess, 97)
                    K.CloseHandle(job)
                    job = None
                    raise
                sys.path.insert(0, str(ROOT))
                import media_policy
                token = media_policy.token_network_policy(pi.dwProcessId)
                if not token['is_appcontainer'] or token['capability_sids']:
                    K.TerminateProcess(pi.hProcess, 99)
                    raise RuntimeError('Suspended process failed zero-capability AppContainer check')
                if K.ResumeThread(pi.hThread) == 0xffffffff:
                    raise c.WinError(c.get_last_error())
                wait = K.WaitForSingleObject(pi.hProcess, int(timeout * 1000))
                if wait != 0:
                    K.TerminateProcess(pi.hProcess, 98)
                    raise RuntimeError(f'Command exceeded {timeout}-second bound: {wait}')
                code = w.DWORD()
                check(K.GetExitCodeProcess(pi.hProcess, c.byref(code)))
                return {'pid': pi.dwProcessId, 'suspended_token': token, 'exit_code': code.value,
                        'command': command, 'kill_on_job_close': True, 'memory_limit_mib': memory_mib,
                        'inherited_handles': 'stdin/stdout/stderr only'}
            finally:
                if 'job' in locals() and job:
                    K.CloseHandle(job)
                K.CloseHandle(pi.hThread)
                K.CloseHandle(pi.hProcess)
    finally:
        K.DeleteProcThreadAttributeList(attrs)

def check_fresh_run():
    """Called under the launcher mutex. Never take over another run's grants."""
    if MANIFEST.exists():
        old = json.loads(MANIFEST.read_text(encoding='utf-8'))
        if old.get('status') != 'REVOKED':
            raise RuntimeError('Previous ACLs are still active or incomplete. Inspect acl_manifest.json '
                               'and use studio_local.py --revoke for that run before continuing.')


def finish_temporary_run(report):
    """Undo this run before releasing the mutex, including preflight and worker failure."""
    try:
        state = json.loads(MANIFEST.read_text(encoding='utf-8')) if MANIFEST.exists() else None
        if state and state.get('status') != 'REVOKED':
            if state.get('sid') != report['sid'] or not state.get('profile_created'):
                raise RuntimeError('ACL ownership mismatch; refusing to revoke unrelated grants')
            report['acl_cleanup'] = revoke()['status']
        else:
            # prepare() could fail before its first ACL change or manifest write.
            result = U.DeleteAppContainerProfile(PROFILE)
            if result:
                raise RuntimeError(f'DeleteAppContainerProfile failed: 0x{result & 0xffffffff:08x}')
            report['acl_cleanup'] = 'NO_GRANTS'
    except Exception:
        report.update(status='FAIL', acl_cleanup='FAILED', acl_cleanup_error=traceback.format_exc())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['probe', 'run', 'revoke'])
    parser.add_argument('--auto-revoke', action='store_true', help='Use fresh grants, restore and verify them before returning')
    parser.add_argument('--read', action='append', default=[], help='Exact existing file/directory RX, not recursive')
    parser.add_argument('--read-tree', action='append', default=[], help='Explicit code/dependency directory RX inherited; all DACLs backed up')
    parser.add_argument('--write-tree', action='append', default=[], help='Explicit dedicated output directory Modify inherited; must already exist')
    parser.add_argument('--cwd', type=Path)
    parser.add_argument('--timeout', type=float, default=120)
    parser.add_argument('--memory-mib', type=int, default=2048)
    argv = sys.argv[1:]
    separator = argv.index('--') if '--' in argv else len(argv)
    args = parser.parse_args(argv[:separator])
    args.command = argv[separator + 1:]
    if not 256 <= args.memory_mib <= 4096 or not 0 < args.timeout <= 1800:
        parser.error('memory budget 256..4096 MiB and timeout 0..1800 seconds required')
    if args.mode == 'revoke':
        print(json.dumps({'status': revoke()['status']}))
        return
    if args.mode == 'run' and not args.command:
        parser.error('run requires -- followed by an absolute executable and arguments')
    if args.auto_revoke:
        check_fresh_run()
    if Path(sys.executable).resolve() != PYTHON.resolve():
        raise RuntimeError('Use the specified Codex Python runtime')
    if parent_elevation():
        raise RuntimeError('Elevated caller prohibited for this prototype')
    # No source edits or source ACL changes: byte-identical guard copy in the test directory.
    guard = SOURCE_GUARD.read_bytes()
    (ROOT / 'media_policy.py').write_bytes(guard)
    sid, created = profile_sid()
    if args.auto_revoke and not created:
        A.FreeSid(sid)
        raise RuntimeError('Another AppContainer profile is still present. Revoke it from its owning checkout first.')
    report = {'mode': 'ZERO_MEDIA_PROBE_ONLY', 'parent_elevated': False, 'profile': PROFILE,
              'sid': sid_text(sid), 'capabilities_requested': [], 'guard_source': str(SOURCE_GUARD),
              'guard_sha256': hashlib.sha256(guard).hexdigest(), 'utc_started': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    try:
        state = prepare(sid, created)
        if args.mode == 'run':
            # A zero-media guard preflight must pass before caller-supplied code starts.
            preflight = launch(sid)
            raw_stdout = (ROOT / 'probe.stdout.log').read_text(encoding='utf-8', errors='replace')
            raw_stderr = (ROOT / 'probe.stderr.log').read_text(encoding='utf-8', errors='replace')
            try:
                proof = json.loads(raw_stdout) if raw_stdout.strip().startswith('{') else {'raw_stdout': raw_stdout}
            except json.JSONDecodeError:
                proof = {'raw_stdout': raw_stdout}
            if preflight['exit_code'] or proof.get('status') != 'PASS':
                report['preflight'] = {'launch': preflight, 'proof': proof, 'stderr': raw_stderr}
                raise RuntimeError(
                    f"Zero-media AppContainer/10013/child-token preflight failed "
                    f"(exit_code={preflight['exit_code']}): {raw_stderr.strip() or raw_stdout.strip() or 'empty probe output'}"
                )
            report['preflight'] = {'launch': preflight, 'proof': proof}
            state = extra_grants(sid, state, args)
        report['acl_exact_path_count'] = len(state['entries'])
        prefix = 'probe' if args.mode == 'probe' else 'run-' + str(time.time_ns())
        report['launch'] = launch(sid, args.command if args.mode == 'run' else None, args.cwd,
                                  20 if args.mode == 'probe' else args.timeout, prefix, args.memory_mib)
        stdout_path, stderr_path = ROOT / (prefix + '.stdout.log'), ROOT / (prefix + '.stderr.log')
        report['stdout_path'], report['stderr_path'] = str(stdout_path), str(stderr_path)
        if args.mode == 'probe':
            stdout = stdout_path.read_text(encoding='utf-8', errors='replace')
            report['stderr'] = stderr_path.read_text(encoding='utf-8', errors='replace')
            report['probe'] = json.loads(stdout) if stdout.strip().startswith('{') else {'raw_stdout': stdout}
            report['status'] = 'PASS' if report['launch']['exit_code'] == 0 and report['probe'].get('status') == 'PASS' else 'FAIL'
        else:
            report['mode'] = 'ZERO_CAPABILITY_COMMAND'
            report['status'] = 'PASS' if report['launch']['exit_code'] == 0 else 'FAIL'
    except Exception:
        report['status'] = 'FAIL'
        report['error'] = traceback.format_exc()
        # Keep the last trusted snapshots. A concurrent writer may already
        # have changed a previous path. Revoke verifies any missing evidence.
        if MANIFEST.exists():
            failed_state = json.loads(MANIFEST.read_text(encoding='utf-8'))
            if failed_state.get('status') == 'APPLYING':
                failed_state['status'] = 'APPLIED'
                failed_state['last_grant_error'] = report['error']
                write_json(MANIFEST, failed_state)
    finally:
        if args.auto_revoke:
            finish_temporary_run(report)
        A.FreeSid(sid)
        write_json(REPORT if args.mode == 'probe' else ROOT / ('run-report-' + str(time.time_ns()) + '.json'), report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report['status'] != 'PASS':
        if args.auto_revoke:
            failed_code = report.get('launch', {}).get('exit_code', 0)
            if 0 < failed_code < 256:
                raise SystemExit(failed_code)
        raise SystemExit(1)

if __name__ == '__main__':
    mutex = K.CreateMutexW(None, False, 'Local\\' + PROFILE + '.Launcher')
    check(mutex)
    if K.WaitForSingleObject(mutex, 0) not in (0, 0x80):
        K.CloseHandle(mutex)
        raise SystemExit('Another prototype command is active; ACL mutations are serialized')
    try:
        main()
    finally:
        K.ReleaseMutex(mutex)
        K.CloseHandle(mutex)
