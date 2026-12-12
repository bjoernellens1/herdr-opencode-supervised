"""Opt-in X11 acceptance fixture for the copied Agent Chat Send/Stop buttons.

Use the Agent Chat directory from upstream revision 708d89e5, signed display
tools extracted under a directory with bin/ and lib64/, and the exact native
versions listed below. Run with --help for required paths. The virtual display,
profile, terminal and scripted provider are all isolated by Bubblewrap.
"""

import argparse
import hashlib
import json
import os
import runpy
import shutil
import socket
import socketserver
import subprocess as sp
import sys
import threading
import time
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path

from native_opencode_readiness import fixture_env
from private_managed_acp import Control, NEXT, NEXT_REPLY, Provider, START, config, require

FIXTURES = Path(__file__).resolve().parent
REPO = FIXTURES.parents[1]
ROOT = Path('/tmp/hos-agent-chat-u1')
RUNTIME = ROOT / 'runtime'
EVIDENCE = Path('/tmp/hos-agent-chat-evidence')
MOD_REVISION = '708d89e5d71b5e1c3f7eaaeddd50145946c86a08'
MOD_MAIN_SHA256 = '3eeb449f322703057119b0c4c92f34d9271b9538170169b44bf2276f75e48ca7'
MOD_TREE_SHA256 = '7881c36588e73f0a070550f917dc369aa3d98dce0408cc705b55b0015b59f1eb'
VERSIONS = {'herdr_app': 'herdr-app 0.1.21', 'hc': 'hc 0.1.23', 'opencode': 'opencode v2.5.1'}
PROJECT, OWNER = 'private-u1-window', 'codex:private-u1'
A, B = '1' * 32, '2' * 32


def until(test, name, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = test()
        if value:
            return value
        time.sleep(.08)
    raise RuntimeError(name)


def replace_once(src, before, after):
    require(src.count(before) == 1, f'expected one pinned mod anchor: {before}')
    return src.replace(before, after)


def copied_mod(source, apphome):
    dest = apphome / 'mods' / 'agent-chat'
    shutil.copytree(source, dest, symlinks=True)
    tree = hashlib.sha256()
    for path in sorted(dest.rglob('*')):
        require(not path.is_symlink(), 'the pinned Agent Chat source contains a symlink')
        if path.is_dir():
            continue
        require(path.is_file(), 'the pinned Agent Chat source contains a special file')
        tree.update(path.relative_to(dest).as_posix().encode() + b'\x00')
        tree.update(hashlib.sha256(path.read_bytes()).digest())
    require(tree.hexdigest() == MOD_TREE_SHA256, 'Agent Chat files differ from the pinned source tree')
    main = dest / 'main.js'
    raw = main.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == MOD_MAIN_SHA256, 'Agent Chat main.js differs from the pinned source')
    code = raw.decode('utf-8')
    code = replace_once(code, '    this.followFocused = !p?.terminal;', '''    this.followFocused = !p?.terminal;
    this.managedFixture = p?.managedFixture || null;
    if (this.managedFixture) {
      if (!p?.terminal) throw new Error("An explicit managed terminal is required");
      this.terminal = p.terminal;
      this.managedBusy = false;
      this.managedClicks = {};
      this.managedRows = [{type: "notice", text: `Managed HOS terminal ${this.terminal}`}];
    }''')
    code = replace_once(code, '    if (checking()) return;\n\n    this.primeScreenModel(cx);', '''    if (checking()) return;

    if (this.managedFixture) {
      this.setBlocks(assignKeys(this.managedRows, []));
      return;
    }
    this.primeScreenModel(cx);''')
    adapter = (FIXTURES / 'private_agent_chat_managed_acp_adapter.js.inc').read_text()
    code = replace_once(code, '  send(cx) {',
                        adapter + '\n  send(cx) {\n    if (this.managedFixture) return this.managedClick("send", cx);')
    code = replace_once(code, '  interrupt(cx) {',
                        '  interrupt(cx) {\n    if (this.managedFixture) return this.managedClick("stop", cx);')
    main.write_text(code)


class Bridge(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            req = json.loads(self.rfile.readline(4096))
            server = self.server
            require(set(req) == {'terminal', 'action', 'text'} and req['terminal'] == server.address,
                    'the fixture bridge needs its explicit terminal and approved action')
            action = req['action']
            kind, execution, text = server.approved[action]
            require((req['text'] or None) == text, 'the submitted text differs from the exact approved message')
            duplicate = action in server.seen
            receipt = server.parent.execute(action, kind, execution, text=text)
            if kind == 'send' and not duplicate:
                server.active = execution
            if kind == 'interrupt' and not duplicate and server.active == execution and receipt['state'] == 'applied':
                server.active = None
            record = {'terminal': server.address, 'action': action, 'state': receipt['state'],
                      'running': server.active is not None, 'duplicate': duplicate,
                      'notice': ('Stop receipt replayed. Current execution remains active.' if duplicate
                                 else 'Managed Send approved.' if kind == 'send' else 'Managed Stop confirmed.')}
            server.seen.add(action)
            server.history.append(record)
            (EVIDENCE / 'ui-receipts.json').write_text(json.dumps(server.history, indent=2))
        except (ValueError, KeyError, RuntimeError, OSError) as exc:
            record = {'error': str(exc)}
            (EVIDENCE / 'bridge-error.txt').write_text(str(exc))
        self.wfile.write(json.dumps(record).encode() + b'\n')


def probe(args):
    require(args.outside_netns != os.readlink('/proc/self/ns/net')
            and {name for _, name in socket.if_nameindex()} == {'lo'}
            and not any(Path('/dev', name).exists() for name in ('dri', 'kfd', 'accel'))
            and Path('/proc').is_mount() and EVIDENCE.is_mount(),
            'the click probe needs the private Bubblewrap network, display and evidence mounts')
    ROOT.mkdir(mode=0o700)
    RUNTIME.mkdir(mode=0o700)
    with ExitStack() as stack:
        provider = stack.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), Provider))
        provider.primary, provider.titles = [], []
        provider.first_admitted, provider.first_disconnected = threading.Event(), threading.Event()
        provider.next_admitted, provider.release_next = threading.Event(), threading.Event()
        def serve(server):
            th = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
            th.start()
            stack.callback(th.join, 2)
            stack.callback(server.shutdown)
        serve(provider)
        stack.callback(provider.release_next.set)
        env = fixture_env(RUNTIME, provider.server_port)
        env.update(OPENCODE_CONFIG_CONTENT=json.dumps(config(provider.server_port)),
                   HOS_SUPERVISOR_STATE_DIR=str(RUNTIME / 'supervisor'), HOS_SUPERVISOR_AUTO_FAILOVER='1')
        checkout = RUNTIME / 'checkout'
        checkout.mkdir()
        def command(*args, environment=None, timeout=10):
            p = sp.run(args, cwd=checkout, env=environment or env, capture_output=True, text=True, timeout=timeout)
            require(p.returncode == 0, f'private {Path(args[0]).name} exit {p.returncode}: {p.stderr[-350:]}')
            return p.stdout.strip()
        def native(*argv):
            return json.loads(command(args.hc, *argv) or '{}')
        def controller(*argv):
            return json.loads(command(sys.executable, '-B', REPO / 'scripts/hos-supervisor', '--project', PROJECT, *argv) or '{}')
        versions = {name: command(getattr(args, name), '--version') for name in VERSIONS}
        require(versions == VERSIONS, f'exact native fixture versions required: {VERSIONS}, got {versions}')
        apphome = Path(env['HOME']) / 'app'
        copied_mod(args.mod, apphome)
        command('git', 'init', '-q')
        command('git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-qm', 'Fixture')
        revision = command('git', 'rev-parse', 'HEAD')
        native('server', 'start', '--json')
        stack.callback(native, 'server', 'stop', '--json')
        address = native('run', '--json', '--bg', '--name', 'managed-window-agent', '--no-parent', '--cwd', str(checkout),
                         '--label', f'hos-project={PROJECT}', '--label', 'hos-managed-acp=1', '--', '/usr/bin/sleep', '100')['address']
        terminal = native('get', address, '--json')
        core = native('server', 'status', '--json')['core']['id']
        worker = f'{core}:{address}'
        broker_log = EVIDENCE / 'broker.log'
        broker = sp.Popen((sys.executable, '-B', REPO / 'scripts/hos-managed-acp', '--opencode', args.opencode,
                           '--worktree', str(checkout), '--expect-head', revision, '--worker', worker, '--model', 'hos-gpu/worker',
                           '--agent', 'hos-light-editor', '--timeout', '35'), cwd=checkout, env=env, stdin=sp.PIPE,
                          stdout=sp.PIPE, stderr=stack.enter_context(broker_log.open('w')), text=True)
        def close_broker():
            broker.stdin.close()
            try:
                broker.wait(timeout=10)
            except sp.TimeoutExpired:
                broker.kill()
                broker.wait(timeout=4)
        stack.callback(close_broker)
        control = Control(broker, broker_log)
        pipe_calls = []
        def pipe_call(method, params):
            pipe_calls.append((method, params and params.get('execution')))
            return control.call(method, params)
        controller('init', '--holder', OWNER)
        ManagedActions = runpy.run_path(str(REPO / 'scripts/hos-managed-acp-parent.py'))['ManagedActions']
        managed = ManagedActions(project=PROJECT, holder=OWNER, generation=1, worker=worker, worktree=checkout, revision=revision,
                                 model='hos-gpu/worker', agent='hos-light-editor', native=native, controller=controller,
                                 broker_call=pipe_call, broker_finished=control.finished)
        approved = {'ui-send-a': ('send', A, START), 'ui-stop-a': ('interrupt', A, None), 'ui-send-b': ('send', B, NEXT)}
        for action, (kind, execution, text) in approved.items():
            fields = managed.approval(kind, execution, text)
            controller('action-approve', action, '--holder', OWNER, '--generation', '1', '--kind', fields['kind'],
                       '--target', fields['target'], '--payload-sha256', fields['payload_sha256'])
        socket_path = ROOT / 'control.sock'
        bridge = stack.enter_context(socketserver.UnixStreamServer(str(socket_path), Bridge))
        socket_path.chmod(0o600)
        bridge.parent, bridge.address, bridge.approved = managed, address, approved
        bridge.seen, bridge.active, bridge.history = set(), None, []
        serve(bridge)
        display_path = ROOT / 'display'
        libraries = dict(env, LD_LIBRARY_PATH=str(args.display_tools / 'lib64'))
        with display_path.open('w') as stream:
            xvfb = sp.Popen((args.display_tools / 'bin/Xvfb', '-displayfd', str(stream.fileno()), '-screen', '0', '1280x720x24', '-nolisten', 'tcp'),
                           pass_fds=(stream.fileno(),), cwd=checkout, env=libraries,
                           stdout=stack.enter_context((EVIDENCE / 'xvfb.log').open('w')), stderr=sp.STDOUT)
        def terminate(process):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except sp.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
        stack.callback(terminate, xvfb)
        display = until(lambda: display_path.read_text().strip(), 'private Xvfb did not open')
        native_bin = ROOT / 'bin'
        native_bin.mkdir()
        for name in ('hc', 'herdr-core'):
            (native_bin / name).symlink_to(args.hc)
        appenv = dict(env, PATH=f'{native_bin}:/usr/bin', DISPLAY=':' + display,
                      USERPROFILE=env['HOME'], HERDR_APP_HOME=str(apphome), XDG_SESSION_TYPE='x11',
                      VK_DRIVER_FILES=str(args.vulkan_icd), LIBGL_ALWAYS_SOFTWARE='1')
        app = sp.Popen((args.herdr_app,), cwd=checkout, env=appenv,
                       stdout=stack.enter_context((EVIDENCE / 'app.log').open('w')), stderr=sp.STDOUT)
        stack.callback(terminate, app)
        def app_alive():
            try:
                status = json.loads(command(args.herdr_app, 'status', environment=appenv, timeout=1))
                return status if 'layout' in status else None
            except (RuntimeError, ValueError, sp.TimeoutExpired):
                return None
        until(app_alive, 'private Herdr app status not ready', 18)
        command(args.herdr_app, 'do', 'space.new', '--name', 'HOS U1 fixture', '--folder', str(checkout), environment=appenv)
        client = FIXTURES / 'private_agent_chat_managed_acp_client.py'
        props = {'terminal': address, 'managedFixture': {'client': str(client), 'socket': str(socket_path),
                  'send': ['ui-send-a', 'ui-send-b'], 'stop': ['ui-stop-a', 'ui-stop-a']}}
        command(args.herdr_app, 'do', 'tab.new', '--name', 'Managed Agent Chat', '--mod', 'agent-chat', '--props', json.dumps(props), environment=appenv)
        status = until(app_alive, 'private app pane did not return status')
        (EVIDENCE / 'app-status.json').write_text(json.dumps(status, indent=2))
        require(status.get('errors') == [], 'private copied mod reported errors')
        def shot(name):
            command(args.herdr_app, 'shot', str(EVIDENCE / name), environment=appenv)
        xdo = args.display_tools / 'bin/xdotool'
        xenv = dict(libraries, DISPLAY=appenv['DISPLAY'])
        def click(x, y):
            command(xdo, 'mousemove', str(x), str(y), 'click', '1', environment=xenv)
        def send(text):
            click(466, 601)
            command(xdo, 'type', '--', text, environment=xenv)
            shot('draft.png')
            click(1118, 643)
        click(945, 87)
        time.sleep(.25)
        shot('before.png')
        send(START)
        until(lambda: len(bridge.history) == 1, 'first UI Send did not reach the private bridge')
        require(provider.first_admitted.wait(8), 'first click did not start native inference')
        shot('first-working.png')
        click(1118, 643)
        until(lambda: len(bridge.history) == 2, 'first UI Stop did not return an applied native receipt')
        require(provider.first_disconnected.wait(4), 'first hardware-free provider request did not disconnect')
        shot('after-stop.png')
        send(NEXT)
        until(lambda: len(bridge.history) == 3, 'second UI Send did not reach the private bridge')
        require(provider.next_admitted.wait(8), 'second click did not start native inference')
        click(1118, 643)
        until(lambda: len(bridge.history) == 4, 'second UI Stop did not return replay of the original receipt')
        shot('old-stop-left-working.png')
        require(bridge.history[-1]['duplicate'] and bridge.history[-1]['running'] and control.call('status', managed.scope(B))['state'] == 'running',
                'old Stop did not leave the second execution running')
        provider.release_next.set()
        finish = control.finished(B)
        after = native('get', address, '--json')
        visible = ''.join(row['text'] for row in control.messages if row.get('event') == 'execution/text' and row.get('execution') == B)
        require(finish['stopReason'] == 'end_turn' and visible == NEXT_REPLY
                and [(name, sid) for name, sid in provider.primary] == [('first', managed.session), ('next', managed.session)]
                and (after['address'], after['pid'], after['state']) == (address, terminal['pid'], 'live')
                and [item for item in pipe_calls if item[0] in ('prompt','stop')] == [('prompt', A), ('stop', A), ('prompt', B)]
                and native('server', 'status', '--json')['core']['id'] == core,
                'provider effect or live terminal identity differed from the managed UI action receipts')
        evidence = {'versions': versions, 'mod_revision': MOD_REVISION, 'mod_main_sha256': MOD_MAIN_SHA256,
                    'mod_tree_sha256': MOD_TREE_SHA256,
                    'actual_agent_chat_clicks': ['Send A', 'Stop A', 'Send B', 'replay Stop A'], 'same_live_herdr_terminal': True,
                    'same_native_opencode_session': True, 'native_stop_disconnected_a': True, 'old_stop_left_b_running': True,
                    'native_b_reply_exact': True, 'real_ledger_actions_dispatched': 3, 'private_loopback_primary_requests': 2}
        (EVIDENCE / 'verification.json').write_text(json.dumps(evidence, indent=2))
        print(json.dumps(evidence, indent=2))

def absolute_path(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError('provide an absolute path')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--herdr-app', required=True, type=absolute_path, help='Herdr app 0.1.21 executable')
    parser.add_argument('--hc', required=True, type=absolute_path, help='Herdr core 0.1.23 hc executable')
    parser.add_argument('--opencode', required=True, type=absolute_path, help='OpenCode 2.5.1 executable')
    parser.add_argument('--mod', required=True, type=absolute_path, help='pinned upstream mods/agent-chat directory')
    parser.add_argument('--display-tools', required=True, type=absolute_path, help='root containing bin/Xvfb and bin/xdotool')
    parser.add_argument('--vulkan-icd', type=absolute_path, default=Path('/usr/share/vulkan/icd.d/lvp_icd.x86_64.json'),
                        help='software Vulkan ICD JSON path')
    parser.add_argument('--output-dir', required=True, type=absolute_path, help='new private directory for receipts, screenshots and logs')
    parser.add_argument('--outside-netns', help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    if args.outside_netns:
        probe(args)
        return 0

    hidden_mounts = (Path('/tmp'), Path('/run/user'))
    executables = (args.herdr_app, args.hc, args.opencode, args.display_tools / 'bin/Xvfb', args.display_tools / 'bin/xdotool')
    for path in executables + (REPO, args.mod, args.display_tools, args.vulkan_icd):
        if any(location.is_relative_to(hidden) for location in (path, path.resolve()) for hidden in hidden_mounts):
            parser.error(f'fixture inputs must be outside the private /tmp and /run/user mounts: {path}')
    for path in executables:
        if not path.is_file() or not os.access(path, os.X_OK):
            parser.error(f'executable is missing: {path}')
    if not (args.mod / 'main.js').is_file() or not args.vulkan_icd.is_file():
        parser.error('the pinned Agent Chat directory and software Vulkan ICD JSON must exist')
    sandbox = shutil.which('bwrap')
    if sandbox is None:
        parser.error('Bubblewrap (bwrap) is required')
    try:
        args.output_dir.mkdir(mode=0o700)
    except OSError as exc:
        parser.error(f'could not create the private evidence directory: {exc}')

    command = [sandbox, '--die-with-parent', '--unshare-pid', '--unshare-net', '--unshare-ipc',
               '--clearenv', '--setenv', 'PATH', '/usr/bin:/bin', '--ro-bind', '/', '/',
               '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp', '--tmpfs', '/run/user',
               '--bind', str(args.output_dir), str(EVIDENCE),
               sys.executable, '-B', str(Path(__file__).resolve()), *sys.argv[1:],
               '--outside-netns', os.readlink('/proc/self/ns/net')]
    return sp.run(command, timeout=100, check=False).returncode


if __name__ == '__main__':
    raise SystemExit(main())
