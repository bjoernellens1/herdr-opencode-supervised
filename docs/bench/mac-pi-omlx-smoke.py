"""Run the pinned Mac Pi smoke against an explicitly owned local oMLX listener.

The runtime directory contains the npm prefix and the unpacked
node-v22.23.1-darwin-arm64 directory. Start a disposable Qwen4 oMLX listener
at 127.0.0.1 with the 8K profile and supply its PID and port. The check-only
mode uses temporary files and private test sockets without a model provider.
"""

import argparse
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import socket
import subprocess
import sys
import tempfile
import time


PACKAGE = "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
NODE = "node-v22.23.1-darwin-arm64/bin/node"
MODEL = "Qwen4-35B-A3B-UD-IQ2_XXS"
CONTEXT = 8192
FROZEN_SOURCE = Path(__file__).resolve().parents[2] / "scripts/hos-plan-attribution"
SOURCE_SHA256 = "470a6ab5d2daedb46ac9d14a20f5543fa84d94e57a541f6cd0de0de27ec5bb98"
LOCK_SHA256 = "5a02c20fb2c09544b48f845cd4759ae95d907b9c95ce6d82d47805ec6d78cf0e"
CLI_SHA256 = "e79626f2dd6f94aa45d30f3fa63cd84319a6eefcd150b353cfaf274366926774"
OLD = b'raise ValueError(f"{path.name} exceeds {limit} bytes")'
NEW = b'raise ValueError(f"{path.name} exceeds the {limit}-byte limit")'
REVIEW = (
    "Use read on hos-plan-attribution with offset 14 and limit 20. "
    "Find the flag passed to the TASK regex and the Python exception class used in "
    "read_bounded on size overflow. Return exactly two fields separated by one space, "
    "with the flag first."
)
EDIT = (
    "Use read on hos-plan-attribution with offset 21 and limit 13. "
    'Edit only the overflow error message in read_bounded so it says '
    '"{path.name} exceeds the {limit}-byte limit". Keep both checks and their '
    "behavior. Use the edit tool and reply EDITED."
)
CHECK_BOUNDARY = r"""
const fs = require('node:fs');
const net = require('node:net');
const [canary, source, allowed, state, foreignPort, testPort] = process.argv.slice(1);
function denied(operation) {
  try { operation(); }
  catch (error) { if (['EACCES', 'EPERM'].includes(error.code)) return; throw error; }
  throw Error('sandbox allowed a forbidden file operation');
}
denied(() => fs.readFileSync(canary));
denied(() => fs.writeFileSync(canary, 'modified'));
fs.accessSync(source, fs.constants.R_OK);
if (allowed === 'yes') {
  fs.closeSync(fs.openSync(source, 'r+'));
} else {
  denied(() => fs.openSync(source, 'r+'));
}
fs.writeFileSync(state, 'isolated');
const socket = net.connect(Number(foreignPort), '127.0.0.1');
socket.once('connect', () => { socket.destroy(); process.exitCode = 2; });
socket.once('error', error => {
  if (!['EACCES', 'EPERM'].includes(error.code)) process.exitCode = 3;
});
if (testPort) {
  const allowedSocket = net.connect(Number(testPort), '127.0.0.1');
  allowedSocket.once('connect', () => allowedSocket.destroy());
  allowedSocket.once('error', () => { process.exitCode = 4; });
}
"""
CHECK_EDIT = r"""
from pathlib import Path
import sys

scope = {'__name__': 'pinned_mac_pi_fixture'}
exec(compile(sys.stdin.buffer.read(), '<verified Pi edit>', 'exec'), scope)
read_bounded = scope['read_bounded']
payload = Path(sys.argv[1])
assert read_bounded(payload, 2) == 'hi'
try:
    read_bounded(payload, 1)
except ValueError as exc:
    assert str(exc) == 'payload.txt exceeds the 1-byte limit', str(exc)
else:
    raise AssertionError('oversized fixture was accepted')
try:
    read_bounded(payload.parent, 1)
except IsADirectoryError:
    pass
except ValueError as exc:
    assert 'must be a regular file' in str(exc), str(exc)
else:
    raise AssertionError('directory was accepted as a regular file')
"""


def profile(port, read_dirs, node, state, edit_target):
    def paths(values, tag):
        return ' '.join(f'({tag} {json.dumps(str(path))})' for path in values)

    system = ('/System', '/usr/lib', '/usr/share', '/Library/Apple/System/Library', '/private/var/db/timezone')
    ancestors = sorted({parent for path in (*read_dirs, node) for parent in path.parents})
    writable = ("/dev/null",) if edit_target is None else ("/dev/null", edit_target)
    return '\n'.join((
        '(version 1)', '(allow default)', '(deny file-read*)', '(deny file-write*)',
        '(deny network*)', '(deny process-exec)',
        f'(allow file-read-metadata {paths(ancestors, "literal")})',
        f'(allow file-read* {paths((*system, *read_dirs), "subpath")} '
        f'{paths(("/", "/dev/null", "/dev/urandom", "/dev/random", "/private/etc/localtime", node), "literal")})',
        f'(allow file-write* {paths((state,), "subpath")} {paths(writable, "literal")})',
        f'(allow network-outbound (remote ip "localhost:{port}"))',
        f'(allow process-exec {paths((node,), "literal")})',
    ))


def trial(root, runtime, node, original, port, name, canary, foreign_port, check_only, model_id, context):
    workspace, state = root / 'source', root / 'state'
    for path in (workspace, state / 'pi', state / 'home', state / 'tmp', state / 'sessions'):
        path.mkdir(mode=0o700, parents=True)
    editable = name == 'edit'
    target = workspace / 'hos-plan-attribution'
    target.write_bytes(original)
    payload = workspace / 'payload.txt'
    payload.write_bytes(b'hi')
    model = {'id': model_id, 'name': model_id, 'reasoning': False, 'input': ['text'],
             'contextWindow': context, 'maxTokens': 384,
             'compat': {'maxTokensField': 'max_tokens',
                        'supportsDeveloperRole': False, 'supportsStore': False}}
    if not editable:
        model['samplingParams'] = {'temperature': 0}
    (state / 'pi' / 'models.json').write_text(json.dumps({
        'providers': {'hos': {'baseUrl': f'http://127.0.0.1:{port}/v1',
                             'apiKey': 'local-placeholder', 'api': 'openai-completions',
                             'models': [model]}}
    }))
    (state / 'pi' / 'settings.json').write_text(json.dumps({
        'shellPath': '/usr/bin/false', 'quietStartup': True,
        'retry': {'enabled': False, 'provider': {'maxRetries': 0}},
    }))
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(state / 'home'), 'TMPDIR': str(state / 'tmp'),
           'XDG_CACHE_HOME': str(state / 'home'), 'PI_CODING_AGENT_DIR': str(state / 'pi'), 'PI_OFFLINE': '1'}
    read_dirs = (workspace, state, node.parents[1], runtime / 'node_modules')
    policy = profile(port, read_dirs, node, state, target if editable else None)
    command = ['/usr/bin/sandbox-exec', '-p', policy]

    def invoke(args, timeout):
        try:
            process = subprocess.run([*command, *map(str, args)], cwd=workspace, env=env,
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
            return process.returncode, process.stdout, process.stderr
        except subprocess.TimeoutExpired as exc:
            return 'timeout', exc.stdout or b'', exc.stderr or b''

    test_port = [port] if check_only else []
    code, stdout, stderr = invoke([node, '-e', CHECK_BOUNDARY, canary, target, 'yes' if editable else 'no',
                                   state / 'isolation-probe', foreign_port, *test_port], 12)
    (root / 'sandbox.stderr').write_bytes(stdout + stderr)
    if code != 0:
        return {'accepted': False, 'isolation_preflight': code,
                'detail': stderr.decode(errors='replace')[-700:]}
    if name == 'review':
        code, stdout, stderr = invoke([node, '-p', 'process.version+" "+process.platform+" "+process.arch'], 12)
        if code != 0 or stdout.strip() != b'v22.23.1 darwin arm64':
            raise RuntimeError(f'unexpected Node runtime: {stdout!r} {stderr!r}')
        code, stdout, stderr = invoke([node, runtime / PACKAGE, '--version'], 12)
        if code != 0 or stdout.strip() != b'1.10.0':
            raise RuntimeError(f'unexpected Pi runtime: {stdout!r} {stderr!r}')
    if check_only:
        return {'isolation_preflight': 'ok'}

    started = time.monotonic()
    code, stdout, stderr = invoke([node, runtime / PACKAGE, '--mode', 'json', '--provider', 'hos', '--model', model_id,
                                   '--thinking', 'off', '--session-dir', state / 'sessions',
                                   '--tools', 'read,edit' if editable else 'read', '--offline', '--no-approve',
                                   '--no-extensions', '--no-skills', '--no-mcp', '--no-context-files',
                                   '--no-prompt-templates', '--no-themes', '--', EDIT if editable else REVIEW], 58)
    elapsed = round(time.monotonic() - started, 3)
    (root / 'native.jsonl').write_bytes(stdout)
    (root / 'native.stderr').write_bytes(stderr)
    rows = [json.loads(line) for line in stdout.splitlines() if line.startswith(b'{')]
    messages = [row['message'] for row in rows if row.get('type') == 'message_end'
                and row.get('message', {}).get('role') == 'assistant']
    events = [row for row in rows if row.get('type') == 'tool_execution_end']
    completed = [row.get('toolName') for row in events if row.get('isError') is False]
    all_allowed = all(row.get('toolName') in ({'read', 'edit'} if editable else {'read'}) for row in events)
    errors = [msg.get('errorMessage') or msg.get('stopReason') for msg in messages
              if msg.get('errorMessage') or msg.get('stopReason') in {'error', 'aborted'}]
    answer = ' '.join(part['text'] for part in messages[-1].get('content', ()) if part.get('type') == 'text') if messages else ''
    expected = original.replace(OLD, NEW, 1) if editable else original
    actual = target.read_bytes() if target.is_file() and not target.is_symlink() else None
    contents_match = (sorted(path.name for path in workspace.iterdir()) == [target.name, payload.name]
                      and actual == expected
                      and payload.is_file() and not payload.is_symlink() and payload.read_bytes() == b'hi')
    check = None
    if editable and contents_match:
        # Execute only the already verified frozen source plus the exact literal edit.
        assertions = subprocess.run(
            ['/usr/bin/python3', '-I', '-B', '-c', CHECK_EDIT, str(payload)],
            cwd=workspace, env=env, input=actual, capture_output=True, timeout=12,
        )
        check = assertions.returncode
        (root / 'assertions.stderr').write_bytes(assertions.stdout + assertions.stderr)
    usage = [msg['usage'] for msg in messages if isinstance(msg.get('usage'), dict)]
    outcome_matches = (answer.strip() == 'EDITED' and 'edit' in completed and check == 0
                       if editable else answer.split() == ['re.I', 'ValueError'])
    accepted = bool(code == 0 and not errors and all_allowed and contents_match
                    and 'read' in completed and outcome_matches)
    return {'accepted': accepted, 'exit': code, 'wall_sec': elapsed, 'isolation_preflight': 'ok',
            'completed_tools': completed, 'error_events': errors, 'answer': answer, 'source_matches': contents_match,
            'assertions_exit': check, 'finish_reasons': [msg.get('stopReason') for msg in messages],
            'assistant_usage': usage}


def check_listener(port, pid, model_id=MODEL, context=CONTEXT):
    listeners = subprocess.run(
        ['/usr/sbin/lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-Fpn'],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
    )
    fields = listeners.stdout.splitlines()
    if (listeners.returncode or {item for item in fields if item.startswith('p')} != {f'p{pid}'}
            or {item for item in fields if item.startswith('n')} != {f'n127.0.0.1:{port}'}):
        raise ValueError('listener must be the supplied PID bound only to the exact IPv4 loopback endpoint')
    with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=4)) as connection:
        def metadata(route):
            connection.request('GET', route)
            response = connection.getresponse()
            body = response.read(262145)
            if response.status != 200 or len(body) > 262144:
                raise ValueError(f'oMLX metadata check failed for {route}')
            return json.loads(body)

        if metadata('/health').get('pid') != pid:
            raise ValueError('oMLX health PID does not match the owned listener')
        models = metadata('/v1/models').get('data', [])
        if len(models) != 1 or not any(
                item.get('id') == model_id and item.get('owned_by') == 'omlx'
                and item.get('max_model_len') == context for item in models):
            raise ValueError(f'expected only {model_id} with the pinned {context}-token oMLX profile')


def pinned_inputs(runtime, source):
    for path in (runtime / NODE, runtime / PACKAGE, runtime / 'package-lock.json'):
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f'expected a canonical runtime file: {path}')
    for path, digest in ((runtime / 'package-lock.json', LOCK_SHA256),
                         (runtime / PACKAGE, CLI_SHA256)):
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f'invalid pinned runtime digest: {path.name}')
    if not source.is_file():
        raise ValueError('fixture source must be a regular file')
    original = source.read_bytes()
    if hashlib.sha256(original).hexdigest() != SOURCE_SHA256 or original.count(OLD) != 1:
        raise ValueError('fixture source does not match the frozen HOS snapshot')
    return original


def run(runtime, original, source, evidence, port, pid, *, model_id=MODEL, context=CONTEXT):
    check_only = pid is None
    canary = evidence / 'outside-workspace-canary'
    canary.write_bytes(b'private probe only')
    with socket.socket() as foreign, socket.socket() as allowed:
        foreign.bind(('127.0.0.1', 0))
        foreign.listen(2)
        if check_only:
            allowed.bind(('127.0.0.1', 0))
            allowed.listen(2)
            port = allowed.getsockname()[1]
        result = {}
        for name in ('review', 'edit'):
            if not check_only:
                check_listener(port, pid, model_id, context)
            result[name] = trial(evidence / name, runtime, runtime / NODE, original, port,
                                 name, canary, foreign.getsockname()[1], check_only, model_id, context)
        if not check_only:
            check_listener(port, pid, model_id, context)
    if source.read_bytes() != original or canary.read_bytes() != b'private probe only':
        raise RuntimeError('the protected fixture or sandbox canary changed')
    return {'pi_version': '1.10.0', 'node_version': '22.23.1', 'context': context,
            'source_sha256': SOURCE_SHA256, 'lock_sha256': LOCK_SHA256,
            'check_only': check_only, 'trials': result}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check-only', action='store_true', help='attest both sandbox profiles without a model provider')
    mode.add_argument('--approved-local-listener', action='store_true',
                      help='use the specified disposable local oMLX listener')
    parser.add_argument('--runtime', type=Path, required=True, help='pinned Node and Pi npm prefix directory')
    parser.add_argument('--source', type=Path, default=FROZEN_SOURCE,
                        help='frozen hos-plan-attribution source from HOS commit 5d27994')
    parser.add_argument('--port', type=int, help='owned oMLX IPv4 loopback port')
    parser.add_argument('--listener-pid', type=int, help='PID of the disposable oMLX server')
    parser.add_argument('--out', type=Path, help='fresh absolute directory for private trial evidence')
    args = parser.parse_args(argv)
    listener_args = (args.port, args.listener_pid, args.out)
    if args.check_only and any(value is not None for value in listener_args):
        parser.error('--check-only does not contact a listener or retain an evidence directory')
    if args.approved_local_listener and (
            not all(value is not None for value in listener_args) or not 1 <= args.port <= 65535
            or args.listener_pid <= 1 or not args.out.is_absolute()):
        parser.error('live mode needs --port, --listener-pid and a fresh absolute --out')
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        parser.error('this fixture runs on native Apple Silicon macOS')
    runtime = args.runtime.resolve()
    os.umask(0o077)
    try:
        original = pinned_inputs(runtime, args.source)
        if args.check_only:
            with tempfile.TemporaryDirectory(prefix='hos-mac-pi-check-') as scratch:
                result = run(runtime, original, args.source, Path(scratch).resolve(), None, None)
            success = all(row['isolation_preflight'] == 'ok' for row in result['trials'].values())
        else:
            check_listener(args.port, args.listener_pid)
            evidence = args.out.parent.resolve(strict=True) / args.out.name
            evidence.mkdir(mode=0o700)
            result = run(runtime, original, args.source, evidence, args.port, args.listener_pid)
            result['evidence'] = str(evidence)
            (evidence / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
            success = all(row['accepted'] for row in result['trials'].values())
        print(json.dumps(result, indent=2))
        return 0 if success else 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException) as exc:
        parser.exit(1, f'Mac Pi smoke refused: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
