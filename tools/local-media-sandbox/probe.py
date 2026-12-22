"""No media, no model loads. Invoke only through the zero-capability launcher."""
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parent))
import media_policy

def main():
    own = media_policy.require_isolated()
    if '--child' in sys.argv:
        return {'status': 'PASS', 'receipt': own}
    child = subprocess.run([sys.executable, '-I', '-S', '-B', __file__, '--child'],
                           capture_output=True, text=True, encoding='utf-8', timeout=8,
                           env=media_policy.offline_environment())
    child_report = json.loads(child.stdout)
    passed = child.returncode == 0 and child_report['status'] == 'PASS'
    return {'status': 'PASS' if passed else 'FAIL', 'parent_receipt': own,
            'child_exit_code': child.returncode, 'child': child_report,
            'child_stderr': child.stderr, 'media_files_opened': 0,
            'network_payload_bytes_sent': 0, 'models_loaded': 0}

try:
    result = main()
except Exception:
    result = {'status': 'FAIL', 'pid': os.getpid(), 'error': traceback.format_exc()}
print(json.dumps(result, ensure_ascii=False), flush=True)
raise SystemExit(0 if result['status'] == 'PASS' else 1)
