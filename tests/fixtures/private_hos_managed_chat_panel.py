#!/usr/bin/env python3
"""Verify the shipped Agent Chat view against a real private HOS managed launch."""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time

from private_agent_chat_managed_acp import absolute_path
from private_hos_managed_chat import LIVE_NPU_PROMPT, MODELS, ROOT, SCRIPTS, probe, until
from private_managed_acp import require


EVIDENCE = Path("/evidence")
INSTALLED_MOD = Path("/installed-agent-chat")
INSTALLED_COMMANDS = ("hos", "hos-managed-chat")
GENERATED_EDITOR_FILES = {"gpui-kit.d.ts", "jsconfig.json"}
ASSET_SOURCES = {
    **{name: f"scripts/{name}" for name in ("hos", "hos-supervisor", "hos-gateway", "hos-managed-chat",
       "hos-managed-chat-sandbox", "hos-managed-acp", "hos-managed-acp-parent.py", "hos-pi-acp", "hos_pi_worker.py")},
    "context/managed-chat-opencode.json": "config/opencode.json",
    "hos-numbered-read.mjs": "pi-extensions/hos-numbered-read.mjs",
}
LIVE_SOCKET = ROOT / "live-gufo.sock"
LIVE_NPU_SOCKET = ROOT / "live-flm.sock"
NPU_STOP_GRACE_NS = 1_000_000_000
NPU_STOP_OBSERVATION_NS = 5_000_000_000
NPU_SAMPLE_MAX_GAP_NS = 750_000_000
POINTER, ATOM, INTEGER = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int


def terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=4)
        except sp.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def x11(display):
    lib = ctypes.CDLL("libX11.so.6")

    def bind(name, result, *args):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
        return fn

    open_display = bind("XOpenDisplay", POINTER, ctypes.c_char_p)
    close_display = bind("XCloseDisplay", INTEGER, POINTER)
    root_window = bind("XDefaultRootWindow", ATOM, POINTER)
    handle = open_display(display.encode())
    require(handle, "cannot attach to the private X server")
    return bind, handle, close_display, root_window(handle)


def clipboard_handle(display):
    """Read the action handle copied by the native view from the private X server."""
    bind, handle, close, root = x11(display)
    create_window = bind("XCreateSimpleWindow", ATOM, POINTER, ATOM, INTEGER, INTEGER,
                         ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ATOM, ATOM)
    intern = bind("XInternAtom", ATOM, POINTER, ctypes.c_char_p, INTEGER)
    convert = bind("XConvertSelection", INTEGER, POINTER, ATOM, ATOM, ATOM, ATOM, ATOM)
    get_property = bind("XGetWindowProperty", INTEGER, POINTER, ATOM, ATOM, ctypes.c_long,
                        ctypes.c_long, INTEGER, ATOM, ctypes.POINTER(ATOM), ctypes.POINTER(INTEGER),
                        ctypes.POINTER(ATOM), ctypes.POINTER(ATOM), ctypes.POINTER(POINTER))
    free = bind("XFree", INTEGER, POINTER)
    try:
        window = create_window(handle, root, 0, 0, 1, 1, 0, 0, 0)
        prop = intern(handle, b"HOS_FIXTURE_CLIPBOARD", 0)
        utf8 = intern(handle, b"UTF8_STRING", 0)
        convert(handle, intern(handle, b"CLIPBOARD", 0), utf8, prop, window, 0)

        def read():
            actual, form = ATOM(), INTEGER()
            count, rest, data = ATOM(), ATOM(), POINTER()
            code = get_property(handle, window, prop, 0, 16, 0, utf8, ctypes.byref(actual),
                                ctypes.byref(form), ctypes.byref(count), ctypes.byref(rest), ctypes.byref(data))
            try:
                require(code == 0, "private X11 clipboard read failed")
                if actual.value == utf8 and form.value == 8 and rest.value == 0 and data:
                    value = ctypes.string_at(data, count.value).decode("ascii")
                    return value if re.fullmatch(r"[a-f0-9]{32}", value) else None
                return None
            finally:
                if data:
                    free(data)

        return until(read, "the native panel did not copy an action handle", timeout=5)
    finally:
        close(handle)


def wait_button(display, x, y):
    """Wait for an enabled solid button in the pinned app's private light theme."""
    bind, handle, close, root = x11(display)
    image_at = bind("XGetImage", POINTER, POINTER, ATOM, INTEGER, INTEGER, ctypes.c_uint,
                    ctypes.c_uint, ATOM, INTEGER)
    pixel = bind("XGetPixel", ATOM, POINTER, INTEGER, INTEGER)
    destroy = bind("XDestroyImage", INTEGER, POINTER)
    try:
        def enabled():
            image = image_at(handle, root, x, y, 1, 1, ATOM(-1), 2)
            require(image, "could not sample the private panel's enabled button")
            try:
                rgb = pixel(image, 0, 0)
                return all(((rgb >> shift) & 255) < 80 for shift in (0, 8, 16))
            finally:
                destroy(image)

        until(enabled, "native managed button remained disabled", timeout=7)
    finally:
        close(handle)


def matching_stop_scope(send_target, stop_target, worker, invocation, execution, native_session):
    scope = {"worker": worker, "invocation": invocation, "execution": execution, "session": native_session}
    encoded = json.dumps(scope, sort_keys=True, separators=(",", ":")).encode()
    return send_target == stop_target == "execution:" + hashlib.sha256(encoded).hexdigest()


def installed_commands(library):
    require(library.is_dir() and library.resolve(strict=True) == library,
            "provide the canonical installed library directory")
    commands = library.parent.parent / "bin"
    for name in INSTALLED_COMMANDS:
        command = commands / name
        require(command.is_symlink() and os.readlink(command) == str(library / name),
                f"installed command does not point to the verified library: {name}")
    return commands


def verified_assets(library):
    result = {}
    for name, source in ASSET_SOURCES.items():
        path = library / name
        require(path.is_file() and path.resolve(strict=True) == path, f"invalid installed asset: {name}")
        raw = path.read_bytes()
        require(raw == (SCRIPTS.parent / source).read_bytes(), f"installed asset differs from the reviewed checkout: {name}")
        result[name] = hashlib.sha256(raw).hexdigest()
    return result


def mod_manifest(root):
    result = {}
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink() and (path.is_dir() or path.is_file()), "unsupported installed mod entry")
        name = path.relative_to(root).as_posix()
        result[name] = None if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def installed_evidence(library):
    commands = installed_commands(library)
    return commands, {
        "installed_assets_sha256": verified_assets(library),
        "installed_command_paths": [str(commands / name) for name in INSTALLED_COMMANDS],
    }


def verify_installed_panel_receipt(result, output, evidence, manifest):
    require(all(result.get(key) == value for key, value in evidence.items()),
            "native panel did not use the exact verified installed HOS assets and commands")
    mod = json.loads((output / "installed-mod-sha256.json").read_text())
    editor = {name: manifest[name] for name in GENERATED_EDITOR_FILES if name in manifest}
    runtime = {name: digest for name, digest in manifest.items() if name not in editor}
    require(result.get("installed_mod_matches_builder") is True
            and mod == {"runtime": runtime, "generated_editor": editor},
            "native panel did not use the exact verified installed Agent Chat mod")


def probe_panel(args):
    upstream = {}
    if args.live_q4 or args.live_npu or args.live_installed_pi_q4:
        backend, relay = ("npu", LIVE_NPU_SOCKET) if args.live_npu else ("gpu", LIVE_SOCKET)
        require(relay.is_socket(), "live fixture requires the private host model relay")
        upstream = {"backend": backend, "unix_upstream": relay}
    installed, evidence = {}, {}
    if args.installed_lib:
        commands, evidence = installed_evidence(args.installed_lib)
        installed = {"scripts": args.installed_lib, "commands": commands}
    result = probe(args.hc, args.opencode, drive=panel_driver(args), pi_package=args.pi_package,
                   **upstream, **installed)
    if installed:
        result.update(evidence, installed_mod_matches_builder=True)
    return result


def panel_driver(args):
    def drive(*, stack, env, checkout, worker, invocation, request, approve, gateway):
        root = checkout.parent / "panel"
        root.mkdir(mode=0o700)
        apphome = root / "app"
        (apphome / "mods").mkdir(parents=True, mode=0o700)
        display_path = root / "display"

        def command(*argv, environment=env, timeout=6):
            result = sp.run(argv, cwd=checkout, env=environment, text=True, capture_output=True, timeout=timeout)
            require(result.returncode == 0, f"private panel command failed: {result.stderr[:320]}")
            return result.stdout.strip()

        require(command(args.herdr_app, "--version") == "herdr-app 0.1.21", "expected Herdr app 0.1.21")
        dest = apphome / "mods" / "agent-chat"
        builder = (sys.executable, "-B", "/hos/context/mods/agent-chat/build.py", "--source", args.mod)
        if args.installed_lib:
            commands = installed_commands(args.installed_lib)
            with tempfile.TemporaryDirectory(dir=root) as directory:
                expected = Path(directory) / "agent-chat"
                command(*builder, "--client", commands / "hos-managed-chat", "--output", expected)
                shutil.copytree(args.installed_mod, dest, symlinks=True)
                manifest = mod_manifest(dest)
                # gpui-shell creates these root editor files when the mod loads.
                editor = {name: manifest.pop(name) for name in GENERATED_EDITOR_FILES if name in manifest}
                require(all(digest is not None for digest in editor.values()) and manifest == mod_manifest(expected),
                        "installed Agent Chat runtime differs from the reviewed builder and pinned upstream")
                (EVIDENCE / "installed-mod-sha256.json").write_text(
                    json.dumps({"runtime": manifest, "generated_editor": editor}, sort_keys=True, indent=2))
        else:
            command(*builder, "--client", SCRIPTS / "hos-managed-chat", "--output", dest)
        libraries = dict(env, LD_LIBRARY_PATH=str(args.display_tools / "lib64"))
        with display_path.open("w") as stream:
            xvfb = sp.Popen((args.display_tools / "bin/Xvfb", "-displayfd", str(stream.fileno()), "-screen",
                            "0", "1280x720x24", "-nolisten", "tcp"), pass_fds=(stream.fileno(),),
                           cwd=checkout, env=libraries, stdout=stack.enter_context((EVIDENCE / "xvfb.log").open("w")),
                           stderr=sp.STDOUT)
        stack.callback(terminate, xvfb)
        display = ":" + until(lambda: display_path.read_text().strip(), "private Xvfb did not open")
        bindir = root / "bin"
        bindir.mkdir()
        for name in ("hc", "herdr-core"):
            (bindir / name).symlink_to(args.hc)
        appenv = dict(env, PATH=f"{bindir}:/usr/bin", DISPLAY=display,
                      USERPROFILE=env["HOME"], HERDR_APP_HOME=str(apphome), XDG_SESSION_TYPE="x11",
                      VK_DRIVER_FILES=str(args.vulkan_icd), LIBGL_ALWAYS_SOFTWARE="1")
        app = sp.Popen((args.herdr_app,), cwd=checkout, env=appenv,
                       stdout=stack.enter_context((EVIDENCE / "app.log").open("w")), stderr=sp.STDOUT)
        stack.callback(terminate, app)

        def app_alive():
            try:
                status = sp.run((args.herdr_app, "status"), cwd=checkout, env=appenv,
                                text=True, capture_output=True, timeout=2)
                if status.returncode == 0:
                    return json.loads(status.stdout)
            except (ValueError, sp.TimeoutExpired):
                pass
            require(app.poll() is None, "private Herdr app exited")
            return None

        until(app_alive, "private Herdr app did not provide status")

        def herdr(*argv):
            return command(args.herdr_app, *argv, environment=appenv)

        def xdo(*argv):
            return command(args.display_tools / "bin/xdotool", *argv, environment=dict(libraries, DISPLAY=display))

        def click(x, y):
            xdo("mousemove", str(x), str(y), "click", "1")

        def shot(name):
            herdr("shot", EVIDENCE / name)

        click(945, 87)
        herdr("do", "space.new", "--name", "HOS runtime fixture", "--folder", checkout)
        herdr("do", "tab.new", "--name", "Managed Agent Chat", "--mod", "agent-chat",
              "--props", json.dumps({"hosManagedWorker": worker}))
        time.sleep(1.3)
        shot("before.png")

        def send_from_panel(prompt, label, composer_y, send_y):
            previous_requests = list(gateway.requests)
            click(540, composer_y)
            xdo("type", "--", prompt)
            wait_button(display, 433, send_y + 12)
            click(433, send_y)
            time.sleep(.28)
            shot(f"{label}-pending.png")
            wait_button(display, 825, 678)
            click(825, 666)
            handle = clipboard_handle(display)
            send = request("approval", invocation=invocation, handle=handle)
            require(send["text"] == prompt and send["kind"] == "send" and send["worker"] == worker,
                    "Send approval did not match the text and target selected in the native panel")
            require(request("action", invocation=invocation, handle=handle)["state"] == "pending"
                    and gateway.requests == previous_requests, "unapproved UI Prepare caused an inference request")
            approve(handle)
            time.sleep(1.2)
            require(request("action", invocation=invocation, handle=handle)["state"] == "approved"
                    and gateway.requests == previous_requests, "an approval delivered Send before the separate native click")
            wait_button(display, 840, 678)
            shot(f"{label}-approved.png")
            wait_button(display, 840, 678)
            click(840, 666)
            return send, handle

        prompt = gateway.prompt
        send, send_handle = send_from_panel(prompt, "send", composer_y=630, send_y=665)
        require(gateway.admitted.wait(10), "native panel delivery did not start production-route inference")
        status = until(lambda: (row if (row := request("status", invocation=invocation))["state"] == "running" else None),
                       "the native harness did not show a running execution")
        require(status["execution"] == send["execution"], "Send status switched the approved execution")
        wait_button(display, 502, 650)
        shot("running.png")
        click(502, 638)
        time.sleep(.28)
        shot("stop-pending.png")
        wait_button(display, 825, 678)
        click(825, 666)
        stop_handle = clipboard_handle(display)
        stop = request("approval", invocation=invocation, handle=stop_handle)
        require(stop_handle != send_handle and stop["kind"] == "interrupt" and stop["execution"] == send["execution"],
                "Stop handle did not match the selected execution")
        require(request("action", invocation=invocation, handle=stop_handle)["state"] == "pending"
                and not gateway.disconnected.is_set(), "the pending Stop interrupted native inference")
        approve(stop_handle)
        wait_button(display, 920, 678)
        require(request("action", invocation=invocation, handle=stop_handle)["state"] == "approved"
                and not gateway.disconnected.is_set(), "Stop was delivered before the separate native click")
        shot("stop-approved.png")
        wait_button(display, 840, 678)
        stop_delivery_ns = time.monotonic_ns()
        click(840, 666)
        if not gateway.disconnected.wait(8):
            shot("stop-unconfirmed.png")
            receipt = request("action", invocation=invocation, handle=stop_handle)
            status = request("status", invocation=invocation)
            raise RuntimeError(f"approved native panel Stop did not close the selected stream. "
                               f"Action {receipt['state']}; turn {status['state']}; reason {status['stop_reason']}")
        until(lambda: request("action", invocation=invocation, handle=stop_handle)["state"] == "applied",
              "panel Stop did not leave an applied receipt")
        # Allow the panel's one-second native status poll to show the stopped turn.
        time.sleep(1.2)
        shot("stopped.png")
        result = app_alive()
        (EVIDENCE / "app-status.json").write_text(json.dumps(result, indent=2))
        require(result.get("errors") == [], "private Agent Chat window reported errors")
        evidence = {
            "worker": worker, "execution": send["execution"], "send": send_handle, "stop": stop_handle,
            "actual_native_clicks": ["prepare Send", "deliver Send", "prepare Stop", "deliver Stop"],
            "separate_operator_approval": True, "approval_alone_had_no_effect": True,
        }
        if args.live_npu:
            sessions = [session for kind, session in gateway.requests if kind == "primary"]
            require(len(sessions) == 1 and matching_stop_scope(send["target"], stop["target"], worker, invocation,
                                                               send["execution"], sessions[0]),
                    "the approved Send and Stop did not bind the real FastFlowLM stream's native session")
            evidence.update(invocation=invocation, native_session=sessions[0], stop_delivery_ns=stop_delivery_ns,
                            prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(), verified_action_scope=True)
        receipts = EVIDENCE / "panel-receipts.json"
        receipts.write_text(json.dumps(evidence, indent=2))

        def continue_from_panel(text):
            # The delivered Stop receipt adds a row below the composer.
            continued, handle = send_from_panel(text, "continuation", composer_y=603, send_y=638)
            require(handle not in (send_handle, stop_handle) and continued["execution"] != send["execution"],
                    "native continuation reused the stopped execution or its action receipt")
            until(lambda: request("action", invocation=invocation, handle=handle)["state"] == "applied",
                  "panel continuation did not leave an applied receipt")
            until(lambda: (status := request("status", invocation=invocation))["state"] == "finished"
                  and status["execution"] == continued["execution"], "the panel's continuation did not finish")
            time.sleep(1.2)
            shot("continued.png")
            require(app_alive().get("errors") == [], "private Agent Chat window reported errors during continuation")
            evidence["actual_native_clicks"].extend(("prepare continuation", "deliver continuation"))
            evidence.update(continuation=handle, continuation_execution=continued["execution"])
            receipts.write_text(json.dumps(evidence, indent=2))
            return continued

        return send["execution"], continue_from_panel

    return drive


@contextmanager
def reserved_gufo(scripts=SCRIPTS):
    hos = runpy.run_path(str(scripts / "hos"))
    hos["require_exclusive_experiment_fds"]("hardware-backed Agent Chat fixture")
    require(not os.environ.get("HOS_HOST_ENV"), "use the installed host profile for the Q4 benchmark")
    config = hos["CONFIG"] / "host.env"
    original_digest = hashlib.sha256(config.read_bytes()).digest()
    settings = hos["host_env"]()
    profile = (hos["gpu_quantization"](settings), hos["gpu_speculative"](settings),
               hos["gpu_context"](settings), hos["gpu_sessions"](settings), hos["gpu_vision"](settings))
    require(profile == ("q4", "mtp", 131072, 1, False), "requires the installed Q4/MTP one-slot profile")
    floor = hos["mem_floor_gib"](settings)
    hos["assert_off"]("gpu")
    before = hos["gufo_service_epoch"]()
    require(before[0] in {"inactive", "failed"}, "managed GPU became active before the reservation check")
    holders = sp.run(["fuser", "/dev/kfd"], capture_output=True, timeout=5, env={**os.environ, "LC_ALL": "C"})
    require(holders.returncode == 1 and not holders.stdout.strip() and not holders.stderr.strip(),
            "cannot verify an idle physical GPU")
    epoch = None
    try:
        with ExitStack() as start:
            hos["start_admission"](start)
            hos["check_memory"]("gpu", settings)
            try:
                hos["ctl"]("start", hos["unit"]("gpu"))
            finally:
                current = hos["gufo_service_epoch"]()
                if current != before and current[1] and current[0] in {"active", "activating", "failed"}:
                    epoch = current[1]
            require(epoch is not None, "managed Gufo startup could not be attributed")

            def ready():
                state, current = hos["gufo_service_epoch"]()
                require(state in {"active", "activating"} and current == epoch, "GPU service changed during startup")
                require(hos["mem_available_gib"]() >= floor, "GPU memory crossed the safety floor during startup")
                return hos["gufo_probe"]("/ready")[0] == 200

            until(ready, "managed Q4 benchmark did not become ready", timeout=35)
        status, props = hos["gufo_probe"]("/props")
        model = hos["gufo_model_info"](props)
        require(status == 200 and (model["model"], model["context_per_slot_tokens"], model["configured_slots"]) ==
                ("hos-qwen4", 131072, 1) and model["vision"] in (False, None),
                "native GPU does not match the benchmark profile")
        yield hos, epoch, floor
    finally:
        state, current = hos["gufo_service_epoch"]()
        if state not in {"inactive", "failed"}:
            require(epoch is not None and current == epoch, "GPU service ownership changed before cleanup")
            hos["stop"]("gpu")
        hos["assert_off"]("gpu")
        require(hashlib.sha256(config.read_bytes()).digest() == original_digest,
                "the installed host profile changed during the benchmark")


def gpu_progress(hos):
    status, body = hos["gufo_probe"]("/slots")
    totals = hos["gufo_slot_totals"](body)
    require(status == 200 and totals["slots"] == 1 and totals["processing_slots"] in (0, 1),
            "unverifiable native GPU slot telemetry")
    return totals["processing_slots"]


def gpu_drained(hos):
    status, body = hos["gufo_probe"]("/metrics")
    counters = hos["gufo_metric_totals"](body)
    return status == 200 and counters["queued_requests"] == 0 and gpu_progress(hos) == 0


@contextmanager
def reserved_npu():
    npu = runpy.run_path(str(SCRIPTS.parent / "docs/bench/npu-qualification.py"))
    hos = npu["load_script"]("panel_npu_hos", SCRIPTS / "hos")
    hos.require_exclusive_experiment_fds("physical NPU Agent Chat fixture")
    require(not os.environ.get("HOS_HOST_ENV"), "use the installed host profile for the NPU benchmark")
    model = hos.NPU_PROFILES["light"]
    require(model == MODELS["npu"], "the installed NPU light profile does not match the panel model")
    selector = hos.STATE / "npu.env"
    saved = npu["selection_snapshot"](selector)
    settings = hos.host_env()
    read_xdna = runpy.run_path(str(SCRIPTS / "hos_xdna_activity.py"))["read_xdna_activity"]
    device = npu["NPU_DEVICE"]
    hos.assert_off("gpu")
    hos.assert_off("npu")
    npu["require_npu_no_visible_holders"]()
    require(not read_xdna(device), "the NPU still has hardware contexts before the panel trial")
    try:
        with ExitStack() as owner:
            with ExitStack() as startup:
                hos.start_admission(startup)
                hos.guard_exclusive_start("npu")
                hos.check_memory("light", settings)
                epoch = owner.enter_context(npu["owned_npu_invocation"](hos, model))
            service = hos.overlap_systemd_invocation("npu")
            require(service[0] == epoch, "cannot attribute the running NPU service to this panel")
            _, pid, start, group = service
            members = hos.overlap_scope_pids(group, pid, start)

            def sample():
                started = time.monotonic_ns()
                require(npu["require_invocation"](hos, epoch) == epoch
                        and hos.overlap_scope_pids(group, pid, start) == members,
                        "managed NPU invocation or process identity changed")
                activity = read_xdna(device)
                require(all(owner_pid in members for owner_pid, _ in activity),
                        "a foreign XDNA hardware context appeared during the panel trial")
                require(hos.overlap_scope_pids(group, pid, start) == members,
                        "managed NPU process identity changed during sampling")
                return {"started_ns": started, "ended_ns": time.monotonic_ns(),
                        "completed": {f"{owner_pid}:{context}": counts[0]
                                      for (owner_pid, context), counts in activity.items()}}

            yield hos, model, epoch, hos.mem_floor_gib(settings), sample
    finally:
        hos.assert_off("npu")
        npu["require_npu_no_visible_holders"]()
        require(npu["selection_snapshot"](selector) == saved, "the installed NPU selector was not restored")


def score_npu_stop(samples, started, disconnected):
    require(type(started) is int and type(disconnected) is int and started < disconnected,
            "cannot correlate XDNA counters without the real partial response and disconnect timestamps")
    active = [sample["completed"] for sample in samples
              if started <= sample["started_ns"] <= sample["ended_ns"] <= disconnected]
    deltas = [right[key] - left[key] for left, right in zip(active, active[1:])
              for key in left.keys() & right.keys()]
    require(all(delta >= 0 for delta in deltas), "an attributed XDNA completion counter regressed")
    progress = sum(deltas)
    require(progress > 0, "no attributed XDNA completions advanced during the interrupted stream")
    quiet = [sample for sample in samples if sample["started_ns"] >= disconnected + NPU_STOP_GRACE_NS]
    require(len(quiet) >= 2 and quiet[-1]["ended_ns"] >= disconnected + NPU_STOP_OBSERVATION_NS
            and quiet[0]["started_ns"] <= disconnected + NPU_STOP_GRACE_NS + NPU_SAMPLE_MAX_GAP_NS
            and all(right["ended_ns"] - left["ended_ns"] <= NPU_SAMPLE_MAX_GAP_NS
                    for left, right in zip(quiet, quiet[1:])),
            "the NPU post-Stop observation window was incomplete")
    require(quiet[0]["completed"] and all(row["completed"] == quiet[0]["completed"] for row in quiet[1:]),
            "FastFlowLM XDNA counters kept advancing or could not be tracked after the Stop grace period")
    return progress


def hardware_npu_panel(argv, output):
    samples, readings = [], []
    try:
        with reserved_npu() as (hos, model, epoch, floor, sample), \
                tempfile.TemporaryDirectory(prefix="hos-panel-npu-relay-") as directory, ExitStack() as cleanup:
            scratch = Path(directory)
            relay_path = scratch / "flm.sock"
            role_config = scratch / "opencode.json"
            config = json.loads((SCRIPTS.parent / "config/opencode.json").read_text())
            config["agents"]["hos-light-editor"]["system"] = (
                "Draft a complete checklist in chat, starting immediately. Do not inspect files or call tools."
            )
            role_config.write_text(json.dumps(config))
            relay_factory = runpy.run_path(str(SCRIPTS / "hos-managed-chat-sandbox"))["GatewayRelay"]
            relay = cleanup.enter_context(relay_factory(str(relay_path), hos.PORTS["npu"], model))
            thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
            thread.start()
            cleanup.callback(thread.join, 2)
            cleanup.callback(relay.shutdown)

            def observe():
                available = hos.mem_available_gib()
                readings.append(available)
                require(available >= floor, "hardware Agent Chat crossed the NPU memory floor")
                samples.append(sample())

            observe()
            command = argv.index("--")
            child = [*argv[:command], "--ro-bind", str(relay_path), str(LIVE_NPU_SOCKET),
                     "--ro-bind", str(role_config), "/hos/config/opencode.json", *argv[command:], "--live-npu"]
            panel = sp.Popen(child)
            cleanup.callback(terminate, panel)
            deadline = time.monotonic() + 110
            while panel.poll() is None:
                require(time.monotonic() < deadline, "native NPU Agent Chat fixture timed out")
                observe()
                time.sleep(.15)
            require(panel.returncode == 0, "native NPU Agent Chat panel failed; inspect private evidence")
            result = json.loads((output / "verification.json").read_text())
            actions = json.loads((output / "panel-receipts.json").read_text())
            required = ("actual_hos_agent_entrypoint", "approval_before_gateway_dispatch", "actual_hos_gateway_drained",
                        "managed_panel_used", "matched_native_terminal_and_execution", "native_stop_disconnected_gateway",
                        "private_runtime_removed_after_terminal_exit")
            require(all(result.get(key) is True for key in required) and result.get("primary_requests") == 1,
                    "expected one native approved FastFlowLM request with a drained HOS gateway")
            started, disconnected = (result.get(key) for key in ("primary_started_ns", "primary_disconnected_ns"))
            require(actions.get("verified_action_scope") is True
                    and actions.get("native_session") == result["native_session"]
                    and actions.get("prompt_sha256") == hashlib.sha256(LIVE_NPU_PROMPT.encode()).hexdigest()
                    and type(started) is int and type(disconnected) is int
                    and started < actions["stop_delivery_ns"] < disconnected,
                    "the approved native Stop did not close the selected prompt, session and execution")
            while not samples or samples[-1]["ended_ns"] < disconnected + NPU_STOP_OBSERVATION_NS:
                observe()
                time.sleep(.15)
            progress = score_npu_stop(samples, started, disconnected)
            receipt = {"model": model, "npu_invocation": epoch, "memory_floor_gib": floor,
                       "minimum_available_gib": min(readings), "primary_requests": 1,
                       "same_native_session_and_execution": True, "native_xdna_completions_during_stream": progress,
                       "native_xdna_quiet_after_stop_grace_s": NPU_STOP_GRACE_NS / 1e9,
                       "native_xdna_observation_after_disconnect_s": NPU_STOP_OBSERVATION_NS / 1e9}
    finally:
        (output / "npu-activity.json").write_text(json.dumps(samples, indent=2) + "\n")
    receipt["managed_npu_released_and_selector_restored"] = True
    (output / "hardware-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))
    return 0


def hardware_panel(argv, output, *, pi_chat=False, installed=None):
    scripts = SCRIPTS
    if installed:
        scripts, mod = installed
        _, evidence = installed_evidence(scripts)
        manifest = mod_manifest(mod)
    with reserved_gufo(scripts) as (hos, epoch, floor), tempfile.TemporaryDirectory(prefix="hos-panel-relay-") as directory:
        scratch = Path(directory)
        relay_path = scratch / "gufo.sock"
        mounts = ["--ro-bind", str(relay_path), str(LIVE_SOCKET)]
        mode = "--live-installed-pi-q4" if installed else "--live-q4"
        if not installed:
            role_config = scratch / "opencode.json"
            config = json.loads((SCRIPTS.parent / "config/opencode.json").read_text())
            config["agents"]["hos-light-editor"]["system"] = (
                "You write a complete draft in chat from the user's requirements. "
                "This is a documentation example for a streaming benchmark. Start the draft immediately. "
                "The example does not need repository inspection, tool calls, or any file edits."
            )
            role_config.write_text(json.dumps(config))
            mounts.extend(("--ro-bind", str(role_config), "/hos/config/opencode.json"))
        relay_factory = runpy.run_path(str(scripts / "hos-managed-chat-sandbox"))["GatewayRelay"]
        require(gpu_drained(hos), "the managed GPU did not start idle")
        with ExitStack() as cleanup:
            relay = cleanup.enter_context(relay_factory(str(relay_path), hos["PORTS"]["gpu"], hos["MODELS"]["gpu"]))
            thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
            thread.start()
            cleanup.callback(thread.join, 2)
            cleanup.callback(relay.shutdown)
            command = argv.index("--")
            argv = [*argv[:command], *mounts, *argv[command:], mode]
            panel = sp.Popen(argv)
            cleanup.callback(terminate, panel)
            readings, active_samples, idle_samples = [], [], []
            deadline = time.monotonic() + 110
            while panel.poll() is None:
                require(time.monotonic() < deadline, "native hardware Agent Chat fixture timed out")
                require(hos["gufo_service_epoch"]() == ("active", epoch), "managed Gufo changed during the panel test")
                available = hos["mem_available_gib"]()
                readings.append(available)
                require(available >= floor, "hardware Agent Chat crossed the GPU memory floor")
                if gpu_progress(hos):
                    active_samples.append(time.monotonic_ns())
                elif pi_chat:
                    idle_samples.append(time.monotonic_ns())
                time.sleep(.15)
            require(panel.returncode == 0, "native hardware Agent Chat fixture failed")
            result = json.loads((output / "verification.json").read_text())
            required = ("actual_hos_agent_entrypoint", "approval_before_gateway_dispatch", "actual_hos_gateway_drained",
                        "managed_panel_used", "matched_native_terminal_and_execution", "native_stop_disconnected_gateway",
                        "private_runtime_removed_after_terminal_exit")
            require(all(result.get(key) is True for key in required) and result.get("primary_requests") == 1,
                    "the native panel receipt does not match the approved Stop benchmark")
            started, stopped = (result.get(key) for key in ("primary_started_ns", "primary_disconnected_ns"))
            require(type(started) is int and type(stopped) is int and
                    any(started <= stamp <= stopped for stamp in active_samples),
                    "no real Gufo slot was observed processing the interrupted primary stream")
            if pi_chat:
                continued = result.get("continuation_started_ns")
                require(result.get("same_pi_session_continued") is True and result.get("exact_live_pi_markers") is True
                        and result.get("title_requests") == 0 and type(continued) is int
                        and any(stopped <= stamp < continued for stamp in idle_samples),
                        "the physical Pi continuation did not retain the session after the original Gufo slot drained")
            until(lambda: gpu_drained(hos), "the real Gufo slot or queue did not drain", timeout=10)
            require(hos["gufo_service_epoch"]() == ("active", epoch), "Gufo restarted instead of draining the selected request")
        receipt = {"model": "Q4/MTP 128K single slot", "gpu_invocation": epoch,
                   "minimum_available_gib": min(readings), "memory_floor_gib": floor,
                   "native_gpu_processing_before_stop": True, "native_gpu_idle_after_stop": True,
                   "primary_requests": 1, "same_native_session_and_execution": True}
        if pi_chat:
            receipt.update(same_pi_session_continued=True, exact_live_pi_markers=True, native_gpu_idle_between_turns=True)
    if installed:
        require(installed_evidence(scripts)[1] == evidence and mod_manifest(mod) == manifest,
                "installed HOS assets or Agent Chat mod changed during the benchmark")
        verify_installed_panel_receipt(result, output, evidence, manifest)
        manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        receipt.update(evidence, installed_mod_matches_builder=True,
                       installed_mod_manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                       native_pi_session=result["native_session"])
    receipt["managed_gpu_released"] = True
    (output / "hardware-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))
    return 0


def interrupted(signum, _frame):
    raise KeyboardInterrupt(f"hardware-backed Agent Chat interrupted by signal {signum}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("hc", "herdr-app", "mod", "display-tools", "output-dir"):
        parser.add_argument("--" + name, required=True, type=absolute_path)
    runtimes = parser.add_mutually_exclusive_group(required=True)
    runtimes.add_argument("--opencode", type=absolute_path)
    runtimes.add_argument("--pi-package", type=absolute_path, help="run the pinned Pi package on the Q4 route")
    parser.add_argument("--vulkan-icd", type=absolute_path,
                        default=Path("/usr/share/vulkan/icd.d/lvp_icd.x86_64.json"))
    live = parser.add_mutually_exclusive_group()
    live.add_argument("--live-q4", action="store_true", help="use the installed Q4/MTP service under hos experiment --exclusive")
    live.add_argument("--live-npu", action="store_true", help="use FastFlowLM light under hos experiment --exclusive")
    live.add_argument("--live-installed-pi-q4", action="store_true",
                      help="qualify installed HOS and Agent Chat with native Pi on the reserved Q4/MTP service")
    parser.add_argument("--installed-lib", type=absolute_path, help="verify and mount the actual installed HOS library")
    parser.add_argument("--installed-mod", type=absolute_path, help="verify and copy the actual installed Agent Chat mod")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if bool(args.installed_lib) != bool(args.installed_mod):
        parser.error("installed-library panel mode needs both installed paths")
    if args.live_installed_pi_q4 and (not args.pi_package or not args.installed_lib):
        parser.error("--live-installed-pi-q4 requires --pi-package, --installed-lib and --installed-mod")
    if args.installed_lib and (args.live_q4 or args.live_npu):
        parser.error("use --live-installed-pi-q4 to pair installed assets with live inference")
    if args.pi_package and args.live_npu:
        parser.error("--pi-package does not support the live NPU route")
    runtime = args.pi_package or args.opencode
    runtime_arg = "--pi-package" if args.pi_package else "--opencode"
    runtime_mount = "/pi-package" if args.pi_package else "/opencode"
    os.umask(0o077)
    if args.outside_netns:
        require(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "fixture requires private loopback and no accelerator nodes")
        result = probe_panel(args)
        (EVIDENCE / "verification.json").write_text(json.dumps(result, indent=2))
        print(json.dumps(result, indent=2))
        return 0

    sandbox = shutil.which("bwrap")
    if not sandbox:
        parser.error("Bubblewrap is required")
    try:
        args.output_dir.mkdir(mode=0o700)
    except OSError as error:
        parser.error(f"provide a new private evidence directory: {error}")
    installed_mounts, installed_args = [], []
    if args.installed_lib:
        commands = installed_commands(args.installed_lib)
        require(args.installed_mod.is_dir() and args.installed_mod.resolve(strict=True) == args.installed_mod,
                "provide the canonical installed Agent Chat directory")
        installed_mounts = ["--ro-bind", str(args.installed_lib), str(args.installed_lib),
                            "--ro-bind", str(args.installed_mod), str(INSTALLED_MOD)]
        for name in INSTALLED_COMMANDS:
            installed_mounts += ["--symlink", str(args.installed_lib / name), str(commands / name)]
        installed_args = ["--installed-lib", str(args.installed_lib), "--installed-mod", str(INSTALLED_MOD)]
    argv = [sandbox, "--unshare-pid", "--unshare-net", "--unshare-ipc", "--die-with-parent", "--new-session",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(ROOT),
            "--tmpfs", "/run", "--perms", "0700", "--dir", f"/run/user/{os.getuid()}",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind-try", "/etc/fonts", "/etc/fonts",
            "--ro-bind", str(SCRIPTS.parent), "/hos", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
            "--ro-bind", str(runtime.resolve(strict=True)), runtime_mount,
            "--ro-bind", str(args.herdr_app.resolve(strict=True)), "/herdr-app",
            "--ro-bind", str(args.mod.resolve(strict=True)), "/upstream-agent-chat",
            "--ro-bind", str(args.display_tools.resolve(strict=True)), "/display-tools",
            "--ro-bind", str(args.vulkan_icd.resolve(strict=True)), "/software-icd.json",
            "--bind", str(args.output_dir.resolve()), str(EVIDENCE), *installed_mounts,
            "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(ROOT),
            "--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}",
            "--hc", "/hc", runtime_arg, runtime_mount, "--herdr-app", "/herdr-app", "--mod", "/upstream-agent-chat",
            "--display-tools", "/display-tools", "--vulkan-icd", "/software-icd.json", "--output-dir", str(EVIDENCE),
            *installed_args, "--outside-netns", os.readlink("/proc/self/ns/net")]
    if args.live_q4 or args.live_npu or args.live_installed_pi_q4:
        signals = (signal.SIGTERM, signal.SIGHUP)
        previous = {sig: signal.signal(sig, interrupted) for sig in signals}
        try:
            if args.live_npu:
                return hardware_npu_panel(argv, args.output_dir)
            installed = (args.installed_lib, args.installed_mod) if args.live_installed_pi_q4 else None
            return hardware_panel(argv, args.output_dir, pi_chat=args.pi_package is not None, installed=installed)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    return sp.run(argv, timeout=110).returncode


if __name__ == "__main__":
    sys.exit(main())
