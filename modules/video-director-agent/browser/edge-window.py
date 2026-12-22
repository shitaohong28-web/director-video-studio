"""Identify only the handed-off Edge window; optionally lower it without focus."""
import ctypes
import json
import re
import sys
from ctypes import wintypes
from pathlib import Path

job = Path(sys.argv[1])
h = json.loads((job / 'browser_handoff.json').read_text(encoding='utf-8-sig'))
r = json.loads(Path(h['runtime_path']).read_text(encoding='utf-8-sig'))
if h['status'] != 'ACTIVE':
    raise RuntimeError('ACTIVE_HUMAN_HANDOFF_REQUIRED')
expected = re.sub(r'^\(\d+\)\s*', '', h['target']['title'])
u = ctypes.WinDLL('user32', use_last_error=True)
u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u.IsWindowVisible.argtypes = [wintypes.HWND]
u.IsIconic.argtypes = [wintypes.HWND]
u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
windows = []
@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def visit(hwnd, _):
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value != r['pid'] or not u.IsWindowVisible(hwnd):
        return True
    title = ctypes.create_unicode_buffer(u.GetWindowTextLengthW(hwnd) + 1)
    u.GetWindowTextW(hwnd, title, len(title))
    cls = ctypes.create_unicode_buffer(256)
    u.GetClassNameW(hwnd, cls, len(cls))
    if cls.value != 'Chrome_WidgetWin_1' or expected not in title.value:
        return True
    client = wintypes.RECT(); window = wintypes.RECT()
    u.GetClientRect(hwnd, ctypes.byref(client)); u.GetWindowRect(hwnd, ctypes.byref(window))
    windows.append({'hwnd': hwnd, 'pid': pid.value, 'title': title.value, 'class': cls.value,
                    'visible': True, 'minimized': bool(u.IsIconic(hwnd)),
                    'client': [client.right-client.left, client.bottom-client.top],
                    'window': [window.left, window.top, window.right-window.left, window.bottom-window.top]})
    return True
u.EnumWindows.argtypes = [type(visit), wintypes.LPARAM]
u.EnumWindows(visit, 0)
if len(windows) != 1:
    raise RuntimeError('SPECIFIED_EDGE_WINDOW_NOT_UNIQUE')
target = windows[0]
if '--background' in sys.argv:
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    if not u.SetWindowPos(target['hwnd'], 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0200):
        raise ctypes.WinError(ctypes.get_last_error())
    target['lowered_without_activation'] = True
if '--output' in sys.argv:
    Path(sys.argv[sys.argv.index('--output') + 1]).write_text(json.dumps(target, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(target, ensure_ascii=False))
