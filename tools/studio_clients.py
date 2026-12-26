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

Use the director-video tools. Start with studio_status and studio_demo.
For a real plan, ask for the exact inbox file name. Only use user-provided
transcripts. Never inspect private directories, acquire new media, use a shell
to generate permission, or upload local outputs. A preview requires a separate
one-use identifier created by the operator. Never issue FINAL or say a human
watched a video without their own confirmation.

可先输入「调用 studio_demo，比较 A、B 版的时长与结构，汇总需复听的段数并告诉我在哪里打开本机工作台」。
真实文字稿只给文件名，不要把私有文本、配置或账号信息发给模型。
"""


def server_spec(workspace):
    return {'command': str(Path(sys.executable).resolve()),
            'args': [*FLAGS, str(ENTRY), 'serve', '--workspace', str(workspace)]}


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
    # The host executes this command with a single function call on stdin.
    # It decides whether the resulting tool message is returned to the model.
    result['DeepSeek/tools.json'] = encode(bridge.function_tools())
    result['DeepSeek/dispatch.json'] = encode({
        'command': spec['command'], 'args': [*FLAGS, str(Path(__file__).resolve()), 'dispatch',
                                           '--workspace', str(workspace)]})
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
    spec = server_spec(workspace)
    messages = [
        {'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': bridge.VERSIONS[0], 'capabilities': {},
            'clientInfo': {'name': 'studio-setup', 'version': '1'}}},
        {'method': 'notifications/initialized'}, {'id': 2, 'method': 'tools/list'},
        {'id': 3, 'method': 'tools/call', 'params': {'name': 'studio_status', 'arguments': {}}}]
    raw = b''.join((json.dumps(dict(m, jsonrpc='2.0')) + '\n').encode() for m in messages)
    result = subprocess.run([spec['command'], *spec['args']], input=raw, capture_output=True,
                            timeout=35, check=True)
    frames = [json.loads(x) for x in result.stdout.splitlines()]
    if [r.get('id') for r in frames] != [1, 2, 3] or any('error' in r for r in frames):
        raise ValueError('Invalid MCP handshake.')
    status = frames[-1]['result']['structuredContent']
    if (frames[-1]['result'].get('isError', False) or status.get('status') != 'READY_OFFLINE'
            or any(status.get(k) is not True for k in ('inbox_exists', 'runs_exists', 'offline_only'))):
        raise ValueError('Workspace preflight failed.')
    names = [t['name'] for t in frames[1]['result']['tools']]
    if names != [t['function']['name'] for t in bridge.function_tools()]:
        raise ValueError('Inconsistent tool schemas.')
    return names


def dispatch_message(raw, workspace):
    """One Chat Completions tool_calls element, no credentials or HTTP."""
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
    args = bridge._decode(fn['arguments'].encode('utf-8'))
    reply = bridge.dispatch(fn['name'], args, workspace)
    return {'role': 'tool', 'tool_call_id': data['id'], 'content': bridge._encode(reply)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['dispatch', 'check'])
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--portable', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.action == 'check':
            message = {'status': 'MCP_OK', 'tools': check_bridge(args.workspace)}
            if args.portable:
                from studio_portable import inspect_site
                message.update(inspect_site(args.workspace.parent))
        else:
            message = dispatch_message(sys.stdin.buffer.read(bridge.MAX_REQUEST + 1), args.workspace)
    except (KeyError, ValueError, OSError, TypeError, bridge.Refused,
            subprocess.SubprocessError, RecursionError):
        bridge._write(sys.stdout.buffer, {'error': 'INVALID_CALL_OR_UNAVAILABLE'})
        return 2
    bridge._write(sys.stdout.buffer, message)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
