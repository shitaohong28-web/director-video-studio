"""Offline installation check. No downloads, account setup or media processing."""
import argparse
import json
from pathlib import Path
import sys

from studio_environment import ConfigError, resolve_config_path
from studio_profiles import context, home, install


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--profile')
    p.add_argument('--activate', action='store_true')
    p.add_argument('--doctor', action='store_true', help='Run read-only per-capability readiness checks')
    p.add_argument('--init', action='store_true', help='Initialize configuration outside the repository')
    p.add_argument('--config', type=Path, help='Exact environment.json location')
    p.add_argument('--demo-out', help='Generate an offline viewable demo in this directory')
    args = p.parse_args()
    if sys.version_info < (3, 12):
        p.error('Python 3.12 or later is required')
    if args.doctor and args.profile and not args.init:
        p.error('Run profile installation separately from the read-only doctor command.')
    if args.profile:
        install(args.profile, args.activate)
    if args.doctor or args.init or args.demo_out:
        import studio_quickstart as sq
        out = {}
        status = 0
        if args.init:
            out['init'] = sq.run_init(config_path=args.config)
            status = out['init']['exit_code']
        if args.doctor:
            report = out['doctor'] = sq.run_doctor(args.config)
            if report['config_corrupt']:
                status = sq.EXIT_CONFIG_ERROR
            elif report['overall_status'] == 'BLOCKED':
                status = status or sq.EXIT_NOT_READY
        if args.demo_out and not status:
            out['demo'] = sq.run_demo(Path(args.demo_out))
            status = out['demo'].get('exit_code', 0)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return status
    value = context()
    path = resolve_config_path(args.config)
    print(json.dumps({
        'status': 'METADATA_READY',
        'core': str(Path(__file__).resolve().parents[1]),
        'private_home': str(home()),
        'profile': value['profile_id'],
        'config_path': str(path),
        'config_present': path.is_file(),
        'media_runtime': 'NOT_TESTED',
        'cloud_provider': 'DISABLED_BY_DEFAULT',
        'quickstart_hint': 'start-studio.ps1 doctor',
    }, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        print(json.dumps({'status': 'BLOCKED', 'reason': str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(5 if isinstance(exc, PermissionError) else 3 if isinstance(exc, ConfigError) else 4)
