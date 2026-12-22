"""Offline installation check; no downloads, account setup or media processing."""
import argparse, json, sys
from pathlib import Path
from studio_profiles import context, install, home

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--profile'); p.add_argument('--activate',action='store_true')
    a=p.parse_args()
    if sys.version_info<(3,12): raise SystemExit('Python 3.12 or later is required')
    root=Path(__file__).resolve().parents[1]
    if a.profile: install(a.profile,a.activate)
    value=context()
    print(json.dumps({'status':'METADATA_READY','core':str(root),'private_home':str(home()),
                      'profile':value['profile_id'],'media_runtime':'NOT_CONFIGURED_UNLESS_EXPLICITLY_INSTALLED',
                      'cloud_provider':'DISABLED_BY_DEFAULT'},ensure_ascii=False))

if __name__=='__main__':main()
