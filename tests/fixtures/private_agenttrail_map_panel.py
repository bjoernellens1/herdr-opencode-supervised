"""Capture the installed Agenttrail Map in a disposable native Herdr window."""

import hashlib
import json
from pathlib import Path
import subprocess as sp
import time

from private_hc_delegation import fail_unless, wait_for
from private_hc_routing import core_env


def terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=4)
        except sp.TimeoutExpired:
            process.kill()
            process.wait(timeout=4)


def copy_reviewed_mod(installed, reviewed, destination):
    destination.mkdir(parents=True, mode=0o700)
    manifest = {}
    for source in sorted(reviewed.iterdir()):
        fail_unless(source.is_file() and not source.is_symlink(), "unexpected reviewed Map asset")
        installed_asset = installed / source.name
        fail_unless(installed_asset.is_file() and not installed_asset.is_symlink(),
                    f"missing regular installed Map asset: {source.name}")
        data = installed_asset.read_bytes()
        fail_unless(data == source.read_bytes(), f"installed Map asset differs from the reviewed copy: {source.name}")
        (destination / source.name).write_bytes(data)
        manifest[source.name] = hashlib.sha256(data).hexdigest()
    fail_unless({"feed.js", "graph.js", "main.js", "mod.json"} <= manifest.keys(), "missing reviewed Map runtime")
    return manifest


def start_map_panel(args, scratch, plan, port, cleanup):
    output = args.map_output_dir
    output.mkdir(mode=0o700)
    apphome = scratch / "map-app"
    reviewed = args.agenttrail_cli.parent.parent / "herdr/agenttrail/mods/agenttrail"
    manifest = copy_reviewed_mod(args.agenttrail_mod, reviewed, apphome / "mods/agenttrail")
    (output / "installed-map-sha256.json").write_text(json.dumps(manifest, indent=2) + "\n")

    env = core_env(scratch / "map-home", str(args.hc))

    def stop_private_core():
        socket_path = Path(env["HC_SOCKET"])
        if socket_path.is_socket():
            stopped = sp.run([args.hc, "--json", "server", "stop"], env=env, stdin=sp.DEVNULL,
                             capture_output=True, timeout=5)
            fail_unless(stopped.returncode == 0 and json.loads(stopped.stdout).get("stopped") is True,
                        "the private Map core did not acknowledge Stop")
            wait_for(lambda: not socket_path.exists(), "the private Map core socket survived Stop", 6)

    cleanup.callback(stop_private_core)
    libraries = dict(env, LD_LIBRARY_PATH=str(args.display_tools / "lib64"))
    display_path = scratch / "map-display"
    with display_path.open("w") as stream:
        xvfb = sp.Popen([args.display_tools / "bin/Xvfb", "-displayfd", str(stream.fileno()), "-screen",
                         "0", "1280x820x24", "-nolisten", "tcp"], pass_fds=(stream.fileno(),),
                        env=libraries, stdin=sp.DEVNULL,
                        stdout=cleanup.enter_context((output / "xvfb.log").open("w")), stderr=sp.STDOUT)
    cleanup.callback(terminate, xvfb)
    display = ":" + wait_for(lambda: display_path.read_text().strip(), "private Map display never opened")
    appenv = dict(env, DISPLAY=display, HERDR_APP_HOME=str(apphome), USERPROFILE=env["HOME"],
                  XDG_SESSION_TYPE="x11", VK_DRIVER_FILES=str(args.vulkan_icd), LIBGL_ALWAYS_SOFTWARE="1")
    display_env = dict(libraries, DISPLAY=display)

    def click(x, y):
        sp.run([args.display_tools / "bin/xdotool", "mousemove", str(x), str(y), "click", "1"],
               env=display_env, stdin=sp.DEVNULL, capture_output=True, check=True, timeout=5)

    def herdr(*argv, expect=True):
        try:
            result = sp.run([args.herdr_app, *argv], cwd=plan, env=appenv, stdin=sp.DEVNULL,
                            capture_output=True, text=True, timeout=5 if expect else 1)
        except sp.TimeoutExpired:
            if not expect:
                return None
            raise
        if expect:
            fail_unless(result.returncode == 0, f"private Herdr {argv[0]} failed: {result.stderr[:320]}")
        return result.stdout.strip() if result.returncode == 0 else None

    fail_unless(herdr("--version") == "herdr-app 0.1.21", "expected Herdr app 0.1.21 for private Map")
    app = sp.Popen([args.herdr_app], cwd=plan, env=appenv, stdin=sp.DEVNULL,
                   stdout=cleanup.enter_context((output / "app.log").open("w")), stderr=sp.STDOUT)
    cleanup.callback(terminate, app)
    wait_for(lambda: herdr("status", expect=False), "private Herdr Map application did not provide status", 12)
    herdr("do", "space.new", "--name", "Private worker plan", "--folder", plan)
    tab = json.loads(herdr("do", "tab.new", "--name", "Private Map", "--mod", "agenttrail",
                          "--props", json.dumps({"port": port, "debug": True, "expanded": True})))
    herdr("do", "tab.select", "--id", tab["tab"])
    herdr("do", "pane.focus", "--pane", tab["pane"])

    def native_map_state():
        for path in apphome.glob("map-stats-*.json"):
            try:
                stats = json.loads(path.read_text())
            except json.JSONDecodeError:
                continue
            if stats["state"]["kind"] == "map" and stats["state"]["port"] == port and stats.get("size"):
                return stats
        return None

    wait_for(native_map_state, "the native Map never drew the pinned private board", 10)
    if "frame-welcome" in json.loads(herdr("status"))["overlays"]:
        click(945, 137)

    def capture(phase, board, expected):
        # A proven board transition is upstream of the native Map's three-second poll.
        time.sleep(3.2)
        status = json.loads(herdr("status"))
        stats = native_map_state()
        screenshot = output / f"{phase}.png"
        herdr("shot", screenshot)
        fail_unless(stats and status["tab"] == tab["tab"] and status["focused_pane"] == tab["pane"]
                    and not status["errors"] and not status["overlays"],
                    f"the private Map is not the focused native tab: {status['focused_pane']}, {status['errors']}, {status['overlays']}")
        if expected is not None:
            age = time.time_ns() // 1_000_000 - expected["observed_unix_ms"]
            fail_unless(0 <= age <= 20_000, "the remote worker board sample expired before the native Map capture")
        data = screenshot.read_bytes()
        fail_unless(data.startswith(b"\x89PNG\r\n\x1a\n"), "Herdr did not capture a native Map screenshot")
        receipt = {"board": board, "expected_remote_worker": expected, "native_map": stats,
                   "focused_tab": status["tab"], "focused_pane": status["focused_pane"],
                   "screenshot_sha256": hashlib.sha256(data).hexdigest()}
        (output / f"{phase}.json").write_text(json.dumps(receipt, indent=2) + "\n")

    return capture
