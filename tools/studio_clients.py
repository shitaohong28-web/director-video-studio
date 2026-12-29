"""Generate local, separate client workspaces. Never edit a user's global settings."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_agent as bridge
from studio_client_check import (CLIENT_CHOICES, LOCAL_PREFIX, CheckFailed, SessionReceipt,
                                 check_stdio, exercise, verify_run)

ENTRY = TOOLS / 'studio_agent.py'
FLAGS = ['-B', '-E', '-s', '-X', 'utf8']
NAME = 'director-video'
CLIENTS = {
    'Claude-Code/.mcp.json': ('mcpServers', True),
    'Antigravity/.agents/mcp_config.json': ('mcpServers', False),
    'Gemini/.gemini/settings.json': ('mcpServers', False),
    'VS-Code/.vscode/mcp.json': ('servers', True),
    'MCP/server.json': ('mcpServers', False),
}
INSTRUCTIONS = """# Director Video Studio

Use the director-video tools. Call studio_status, then studio_demo. Pass its
exact run_id to studio_summary in the same connection and compare the results.
For a real plan, ask for the exact inbox file name. Only use user-provided
transcripts. Never inspect private directories, acquire new media, use a shell
to generate permission, or upload local outputs. A preview requires a separate
one-use identifier created by the operator. Never issue FINAL or say a human
watched a video without their own confirmation.

可先输入「在同一连接中依次调用 studio_status、studio_demo、studio_summary。用演示返回的 run_id 复查，比较 A、B 版的时长与结构，告诉我任务编号和工作台相对路径。」
真实文字稿只给文件名，不要把私有文本、配置或账号信息发给模型。
"""


def server_spec(workspace):
    return {'command': str(Path(sys.executable).resolve()),
            'args': [*FLAGS, str(ENTRY), 'serve', '--workspace', str(workspace)]}


def function_spec(workspace, action='serve-functions'):
    return {'command': str(Path(sys.executable).resolve()),
            'args': [*FLAGS, str(Path(__file__).resolve()), action, '--workspace', str(workspace)]}


def templates(workspace):
    spec = server_spec(workspace)

    def encode(obj):
        return (json.dumps(obj, ensure_ascii=False, indent=2) + '\n').encode('utf-8')

    result = {}
    for rel, (root, typed) in CLIENTS.items():
        entry = dict(spec, type='stdio') if typed else spec
        result[rel] = encode({root: {NAME: entry}})
    for rel in ('Claude-Code/CLAUDE.md', 'Antigravity/AGENTS.md', 'Gemini/GEMINI.md'):
        result[rel] = INSTRUCTIONS.encode('utf-8')
    # The host chooses one-shot or persistent stdio and whether to relay any result.
    result['DeepSeek/tools.json'] = encode(bridge.function_tools())
    for action in ('dispatch', 'serve-functions'):
        result[f'DeepSeek/{action}.json'] = encode(function_spec(workspace, action))
    result['README.md'] = (
        '# 本机 Agent 项目\n\n将相应子文件夹作为独立工作区打开，在客户端检查工具配置并按提示信任。'
        '客户端只支持用户级配置时，将对应 JSON 中的 director-video 条目合并到已有配置，切勿整份覆盖。'
        '配置包含本机绝对路径，请勿分享。移动源码后要重新运行安装。\n\n'
        f'转录放在 {workspace / "inbox"}。工作结果位于 {workspace / "runs"}。\n\n' +
        INSTRUCTIONS).encode('utf-8')
    return result


def ensure_clients(site, *, preserved=None, create=True):
    """Personal edits stay local, and are never launched during the bridge test."""
    site = bridge._workspace(site / 'agents', create=create).parent
    out = site / 'clients'
    files = templates(site / 'agents')
    # Report changes separately from the status of the local runtime. Reject
    # links and unusual file types even when checking a customized workspace.
    for rel, data in files.items():
        file = out / rel
        for parent in reversed(file.parents):
            if parent == site or not parent.is_relative_to(site):
                continue
            bridge._directory(parent, create=False)
        if os.path.lexists(file):
            info = bridge._plain(file)
            differs = info.st_size != len(data) or bridge._read(file, len(data)) != data
        else:
            differs = not create
        if differs:
            if preserved is None:
                raise ValueError(f'CLIENT_CONFIG_CONFLICT: {rel}. No user setting was overwritten.')
            preserved.append(rel)
    if not create:
        return out
    for rel, data in files.items():
        file = out / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        if not os.path.lexists(file):
            with file.open('xb') as stream:
                stream.write(data)
    return out


def check_bridge(workspace):
    return check_stdio(server_spec(workspace))


def client_config(workspace, client):
    """Read just the intended registration or local templates. Never return paths or commands."""
    import studio_connect as connect

    if client not in CLIENT_CHOICES:
        raise CheckFailed('INVALID_ARGUMENTS')
    if client in connect.PATHS:
        scope = 'PROJECT' if client in connect.PROJECTS else 'USER'
        result = connect.connect(client, workspace, apply=False)
        if result['status'] == 'UNCHANGED':
            state = 'MATCH'
        elif result['status'] == 'DRY_RUN':
            state = 'MISSING' if result['action'] == 'CREATE' else 'ENTRY_MISSING'
        else:
            state = {'SERVER_CONFLICT': 'CONFLICT', 'INVALID_CONFIG': 'INVALID'}.get(
                result.get('error'), 'UNAVAILABLE')
    else:
        scope = 'LOCAL_TEMPLATE'
        files = ('MCP/server.json',) if client == 'mcp' else (
            'DeepSeek/tools.json', 'DeepSeek/serve-functions.json', 'DeepSeek/dispatch.json')
        state = 'MATCH'
        try:
            root = bridge._workspace(workspace)
            if root.name != 'agents':
                raise ValueError
            expected = templates(root)
            for relative in files:
                path = root.parent / 'clients' / relative
                for directory in (path.parent.parent, path.parent):
                    bridge._plain(directory, directory=True)
                current = connect.snapshot(path)
                if current is None:
                    state = 'MISSING'
                    break
                if current[-1] != expected[relative]:
                    state = 'CONFLICT'
        except FileNotFoundError:
            state = 'MISSING'
        except (OSError, ValueError, TypeError, bridge.Refused, connect.Blocked):
            state = 'UNAVAILABLE'
    return {'scope': scope, 'status': state, 'client_execution': 'NOT_RUN'}


def _function_call(raw):
    if len(raw) > bridge.MAX_REQUEST:
        raise ValueError('Call too large')
    data = bridge._decode(raw)
    if (not isinstance(data, dict) or not set(data) <= {'id', 'type', 'function', 'index'}
            or data.get('type') != 'function' or not isinstance(data.get('id'), str)
            or not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,160}', data['id'])):
        raise ValueError('Invalid tool call')
    fn = data.get('function')
    if (not isinstance(fn, dict) or set(fn) != {'name', 'arguments'}
            or not isinstance(fn.get('name'), str) or not isinstance(fn.get('arguments'), str)):
        raise ValueError('Invalid function')
    return data['id'], fn['name'], bridge._decode(fn['arguments'].encode('utf-8'))


def _tool_message(ident, reply):
    return {'role': 'tool', 'tool_call_id': ident, 'content': bridge._encode(reply)}


def dispatch_message(raw, workspace):
    """One Chat Completions tool_calls element, no credentials or HTTP."""
    ident, name, args = _function_call(raw)
    return _tool_message(ident, bridge.dispatch(name, args, workspace))


def serve_functions(workspace, stream, output, *, local_exercise=False):
    """One local JSONL session. Never accept caller-supplied identity or workspace in a frame."""
    hint = LOCAL_PREFIX + 'deepseek' if local_exercise else None
    session = SessionReceipt(workspace, hint, 'function-jsonl')
    seen = set()
    while line := stream.readline(bridge.MAX_REQUEST + 1):
        if len(line) > bridge.MAX_REQUEST:
            while line and not line.endswith(b'\n'):
                line = stream.readline(bridge.MAX_REQUEST + 1)
            bridge._write(output, {'error': 'REQUEST_TOO_LARGE'})
            continue
        try:
            ident, name, args = _function_call(line)
        except (ValueError, TypeError, RecursionError):
            bridge._write(output, {'error': 'INVALID_CALL_OR_UNAVAILABLE'})
            continue
        if ident in seen:
            reply = {'error': 'DUPLICATE_CALL_ID'}
        elif len(seen) >= 4096:
            reply = {'error': 'SESSION_LIMIT'}
        else:
            seen.add(ident)
            if name == 'studio_preview' and not session.ready:
                reply = {'error': 'STATUS_REQUIRED'}
            else:
                reply = bridge.dispatch(name, args, workspace)
                session.observe(name, reply)
        bridge._write(output, _tool_message(ident, reply))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('action', choices=['dispatch', 'serve-functions', 'check'])
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--portable', action='store_true')
    parser.add_argument('--client', choices=CLIENT_CHOICES, help='要检查的客户端或函数宿主')
    parser.add_argument('--local-exercise', action='store_true', help=argparse.SUPPRESS)
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument('--exercise', nargs='?', const='selected', choices=[*CLIENT_CHOICES, 'selected'],
                        help='用本地 MCP 或函数宿主实调演示和同一编号的摘要，不使用模型')
    checks.add_argument('--verify-run', help='只读核对本地调用记录、摘要和对应文件')
    parser.add_argument('--transcript', help='仅在演练时追加处理指定收件箱文件')
    parser.add_argument('--target-duration-sec', type=float)
    parser.add_argument('--option', choices=['A', 'B'])
    args = parser.parse_args(argv)
    try:
        if (not args.exercise and any(v is not None for v in
                (args.transcript, args.target_duration_sec, args.option))) or (
                args.action != 'check' and (args.exercise or args.verify_run is not None or args.client
                                            or args.portable)) or (
                args.local_exercise and args.action != 'serve-functions'):
            raise CheckFailed('INVALID_ARGUMENTS')
        if args.action == 'check':
            if args.exercise not in (None, 'selected', 'mcp', 'deepseek'):
                if args.client and args.client != args.exercise:
                    raise CheckFailed('INVALID_ARGUMENTS')
                args.client = args.exercise
            if args.exercise:
                if args.exercise == 'selected' and not args.client:
                    raise CheckFailed('INVALID_ARGUMENTS')
                transport = ('deepseek' if args.client == 'deepseek' else 'mcp') if args.client else args.exercise
                if args.exercise not in ('selected', transport, args.client):
                    raise CheckFailed('INVALID_ARGUMENTS')
            config = client_config(args.workspace, args.client) if args.client else None
            if args.exercise:
                message = exercise(args.workspace, transport, client=args.client, transcript=args.transcript,
                                   target_duration_sec=args.target_duration_sec, option=args.option or 'A')
            elif args.verify_run is not None:
                message = verify_run(args.workspace, args.verify_run, client=args.client)
            elif args.client:
                message = {'status': 'CONFIG_CHECKED', 'selected_client': args.client,
                           'model_request': 'NOT_RUN', 'native_reviewer': 'NOT_RUN'}
            else:
                message = {'status': 'MCP_OK', 'tools': check_bridge(args.workspace)}
            if config is not None:
                message['config'] = config
            elif args.portable and args.verify_run is None:
                from studio_portable import inspect_site
                message.update(inspect_site(args.workspace.parent))
        elif args.action == 'serve-functions':
            return serve_functions(args.workspace, sys.stdin.buffer, sys.stdout.buffer,
                                   local_exercise=args.local_exercise)
        else:
            message = dispatch_message(sys.stdin.buffer.read(bridge.MAX_REQUEST + 1), args.workspace)
    except CheckFailed as exc:
        bridge._write(sys.stdout.buffer, {'error': str(exc)})
        return 2
    except (KeyError, ValueError, OSError, TypeError, bridge.Refused,
            subprocess.SubprocessError, RecursionError, AttributeError):
        bridge._write(sys.stdout.buffer, {'error': 'INVALID_CALL_OR_UNAVAILABLE'})
        return 2
    bridge._write(sys.stdout.buffer, message)
    return 0


if __name__ == '__main__':
    sys.modules['studio_clients'] = sys.modules[__name__]
    raise SystemExit(main())
