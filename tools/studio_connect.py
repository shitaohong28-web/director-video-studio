"""Preview one local MCP registration. Only --apply changes a client file."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import tomllib

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_agent as agent
import studio_clients as clients

NAME = clients.NAME
LIMIT = 4 * 1024 * 1024
# Relative to the selected project for project clients, to HOME otherwise.
PATHS = {
    'antigravity': '.gemini/config/mcp_config.json',
    'gemini': '.gemini/settings.json',
    'claude': '.mcp.json',
    'vscode': '.vscode/mcp.json',
    'codex': '.codex/config.toml',
}
PROJECTS = {'claude': 'Claude-Code', 'vscode': 'VS-Code'}


class Blocked(Exception):
    """Only fixed, local reason codes can reach the caller."""


def local_dir(value):
    path = Path(value)
    if (not path.is_absolute() or path == path.parent or path.anchor.startswith(('\\\\', '//'))
            or os.pathsep in str(path) or path.is_relative_to(TOOLS.parent)
            or any(part in ('.', '..') or part.casefold() == '.git' or not part.isprintable()
                   or (os.name == 'nt' and (':' in part or part.endswith((' ', '.'))
                                           or (os.path.isreserved(part) if hasattr(os.path, 'isreserved') else Path(part).is_reserved())))
                   for part in path.parts[1:])):
        raise Blocked('UNSAFE_PATH')
    for parent in [*reversed(path.parents), path]:
        agent._plain(parent, directory=True)
    return path


def locations(client, workspace, project):
    workspace = local_dir(workspace)
    if workspace.name != 'agents' or workspace.parent == workspace.parent.parent:
        raise Blocked('EXPECTED_SITE_AGENTS')
    agent._workspace(workspace)
    for sub in ('inbox', 'runs'):
        agent._plain(workspace / sub, directory=True)
    if client in PROJECTS:
        base = local_dir(project if project is not None else
                         workspace.parent / 'clients' / PROJECTS[client])
    else:
        if project is not None:
            raise Blocked('USER_SCOPE_ONLY')
        # Never fall back to another account or the current working directory.
        base = local_dir(os.environ.get('USERPROFILE' if os.name == 'nt' else 'HOME', ''))
    relative = PATHS[client]
    if client == 'codex' and os.environ.get('CODEX_HOME'):
        base = local_dir(os.environ['CODEX_HOME'])
        relative = 'config.toml'
    if base.is_relative_to(workspace):
        raise Blocked('UNSAFE_PATH')
    target = base / relative
    return workspace, target


def json_insert(text, section, present, addition):
    """Insert one member without reserializing any existing value or number."""
    def skip(i):
        while i < len(text) and text[i] in ' \t\r\n':
            i += 1
        return i

    # The entire document has already passed strict JSON and duplicate-key checks.
    pos = skip(0) + 1
    if present:
        decoder = json.JSONDecoder()
        while True:
            key, pos = decoder.raw_decode(text, skip(pos))
            pos = skip(skip(pos) + 1)  # colon and surrounding whitespace
            if key == section:
                pos += 1  # opening brace of this object
                break
            _, end = decoder.raw_decode(text, pos)
            pos = skip(end) + 1
    member = json.dumps(addition, ensure_ascii=False)[1:-1]
    comma = '' if text[skip(pos)] == '}' else ','
    return text[:pos] + member + comma + text[pos:]


def merge(client, workspace, raw):
    spec = clients.server_spec(workspace)
    if client in PROJECTS:
        spec['type'] = 'stdio'
    toml = client == 'codex'
    section = 'mcp_servers' if toml else ('servers' if client == 'vscode' else 'mcpServers')
    text = raw.decode('utf-8') if raw is not None else ''
    if raw is not None and not text.strip():
        raise Blocked('INVALID_CONFIG')
    data = {} if raw is None else (tomllib.loads(text) if toml else agent._decode(raw))
    if not isinstance(data, dict) or not isinstance(data.get(section, {}), dict):
        raise Blocked('INVALID_CONFIG')
    servers = data.get(section, {})
    if not all(isinstance(item, dict) for item in servers.values()):
        raise Blocked('INVALID_CONFIG')
    matches = [key for key in servers if key.casefold() == NAME.casefold()]
    if matches:
        if matches == [NAME] and servers[NAME] == spec:
            return raw
        raise Blocked('SERVER_CONFLICT')

    if toml:
        # JSON strings and this string array also use TOML basic string syntax.
        # Reparse the entire result, including any pre-existing inline tables.
        newline = '\r\n' if '\r\n' in text else '\n'
        lines = [f'[{section}.{NAME}]', *(f'{key} = {json.dumps(value, ensure_ascii=False)}'
                                           for key, value in spec.items())]
        candidate = (text + (newline if text else '') + newline.join(lines) + newline).encode()
        parsed = tomllib.loads(candidate.decode())
    else:
        addition = {NAME: spec} if section in data else {section: {NAME: spec}}
        if raw is None:
            candidate = (json.dumps(addition, ensure_ascii=False, indent=2) + '\n').encode()
        else:
            bom = '\ufeff' if text.startswith('\ufeff') else ''
            candidate = (bom + json_insert(text[len(bom):], section, section in data, addition)).encode()
        parsed = agent._decode(candidate)
    if len(candidate) > LIMIT or parsed[section][NAME] != spec:
        raise Blocked('INVALID_CONFIG')
    return candidate


def snapshot(path):
    try:
        before = agent._plain(path)
    except FileNotFoundError:
        return None
    raw = agent._read(path, LIMIT)
    after = agent._plain(path)
    if not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns:
        raise Blocked('CONFIG_CHANGED')
    return after.st_dev, after.st_ino, after.st_mtime_ns, raw


def move_new(source, dest):
    # os.replace would overwrite a client edit made after the last check.
    if os.name == 'nt':
        os.rename(source, dest)  # Windows refuses an existing destination
    else:
        os.link(source, dest, follow_symlinks=False)
        source.unlink()


def commit(target, before, candidate, dirs, result):
    def check_dirs():
        for path, original in dirs.items():
            if not os.path.samestat(agent._plain(path, directory=True), original):
                raise Blocked('DIRECTORY_CHANGED')

    check_dirs()
    for path in reversed(target.parents):
        if path not in dirs:
            path.mkdir(mode=0o700)
            dirs[path] = agent._plain(path, directory=True)
    check_dirs()
    lock = target.parent / '.director-video.lock'
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise Blocked('CONFIG_BUSY') from None
    stage = lock / 'new'
    stage_id = folder = None
    try:
        dirs[lock] = agent._plain(lock, directory=True)
        with os.fdopen(os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0),
                               0o600), 'wb') as f:
            stage_id = os.fstat(f.fileno())
            f.write(candidate)
            f.flush()
            os.fsync(f.fileno())
        check_dirs()
        if snapshot(target) != before:
            raise Blocked('CONFIG_CHANGED')
        if before is not None:
            folder = Path(tempfile.mkdtemp(prefix='.director-', dir=target.parent))
            dirs[folder] = agent._plain(folder, directory=True)
            backup = folder / (target.name + '.bak')
            check_dirs()
            move_new(target, backup)
            result['backup'] = str(backup)
            result['rollback'] = '关闭客户端，核对后用备份恢复。若有后续改动，仅移除新增的 director-video 条目。'
        try:
            check_dirs()
            if before is not None and snapshot(backup) != before:
                raise Blocked('CONFIG_CHANGED')
            if (not os.path.samestat(stage_id, agent._plain(stage))
                    or agent._read(stage, LIMIT) != candidate):
                raise Blocked('STAGED_FILE_CHANGED')
            move_new(stage, target)
        except BaseException:
            if before is not None:
                # Preserve both versions if another process has recreated the file.
                check_dirs()
                move_new(backup, target)
                result.update(backup=None, rollback=None)
            raise
        if before is None:
            result['rollback'] = '关闭客户端，仅移除 director-video 条目。确认没有其他设置时可删除新文件。'
    finally:
        check_dirs()
        if stage_id is not None and stage.exists() and os.path.samestat(stage_id, agent._plain(stage)):
            stage.unlink()
        lock.rmdir()
        if folder in dirs and result['backup'] is None:
            folder.rmdir()


def connect(client, workspace, project=None, apply=False):
    result = dict(status='BLOCKED', client=client, target=None, action=None, backup=None, rollback=None,
                  client_execution='NOT_RUN', model_request='NOT_RUN', native_reviewer='NOT_RUN')
    reason = 'UNSAFE_PATH'
    try:
        workspace, target = locations(client, workspace, project)
        result['target'] = str(target)
        dirs = {}
        for path in reversed(target.parents):
            try:
                dirs[path] = agent._plain(path, directory=True)
            except FileNotFoundError:
                break
        reason = 'INVALID_CONFIG'
        before = snapshot(target)
        raw = before[-1] if before else None
        candidate = merge(client, workspace, raw)
        if raw == candidate:
            return dict(result, status='UNCHANGED', action='NONE')
        result['action'] = 'CREATE' if raw is None else 'MERGE'
        if not apply:
            return dict(result, status='DRY_RUN')
        reason = 'WRITE_FAILED_OR_CONFIG_CHANGED'
        commit(target, before, candidate, dirs, result)
        return dict(result, status='APPLIED')
    except Blocked as exc:
        reason = str(exc)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError, agent.Refused):
        pass  # Never echo parser diagnostics, previous settings or OS error text.
    return dict(result, error=reason)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('client', choices=PATHS)
    parser.add_argument('--workspace', required=True, help='已安装的本机绝对路径 <site>/agents')
    parser.add_argument('--project', help='Claude 或 VS Code 项目绝对路径，默认使用安装时生成的独立项目')
    parser.add_argument('--apply', action='store_true', help='确认写入单个配置文件，不自动信任或启动客户端')
    result = connect(**vars(parser.parse_args(argv)))
    agent._write(sys.stdout.buffer, result)
    return 2 if result['status'] == 'BLOCKED' else 0


if __name__ == '__main__':
    raise SystemExit(main())
