#!/usr/bin/env python3
"""Verify the shipped Agent Chat view against a real private HOS managed launch."""

import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess as sp
import sys
import time

from private_agent_chat_managed_acp import absolute_path
from private_hos_managed_chat import PROMPT, ROOT, SCRIPTS, probe, until
from private_managed_acp import require


EVIDENCE = Path("/evidence")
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
        command(sys.executable, "-B", "/hos/context/mods/agent-chat/build.py", "--source", args.mod,
                "--client", SCRIPTS / "hos-managed-chat", "--output", apphome / "mods" / "agent-chat")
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
        click(540, 630)
        xdo("type", "--", PROMPT)
        wait_button(display, 433, 677)
        click(433, 665)
        time.sleep(.28)
        shot("send-pending.png")
        wait_button(display, 825, 678)
        click(825, 666)
        send_handle = clipboard_handle(display)
        send = request("approval", invocation=invocation, handle=send_handle)
        require(send["text"] == PROMPT and send["kind"] == "send" and send["worker"] == worker,
                "Send approval did not match the text and target selected in the native panel")
        require(request("action", invocation=invocation, handle=send_handle)["state"] == "pending"
                and not gateway.requests, "unapproved UI Prepare caused an inference request")
        approve(send_handle)
        time.sleep(1.2)
        require(request("action", invocation=invocation, handle=send_handle)["state"] == "approved"
                and not gateway.requests, "an approval delivered Send before the separate native click")
        wait_button(display, 840, 678)
        shot("send-approved.png")
        wait_button(display, 840, 678)
        click(840, 666)
        require(gateway.admitted.wait(10), "native panel delivery did not start production-route inference")
        status = until(lambda: (row if (row := request("status", invocation=invocation))["state"] == "running" else None),
                       "native OpenCode did not show a running execution")
        require(status["execution"] == send["execution"], "Send status switched the approved execution")
        time.sleep(1.2)
        shot("running.png")
        wait_button(display, 502, 650)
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
        time.sleep(1.2)
        require(request("action", invocation=invocation, handle=stop_handle)["state"] == "approved"
                and not gateway.disconnected.is_set(), "Stop was delivered before the separate native click")
        wait_button(display, 840, 678)
        shot("stop-approved.png")
        wait_button(display, 840, 678)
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
        (EVIDENCE / "panel-receipts.json").write_text(json.dumps({
            "worker": worker, "execution": send["execution"], "send": send_handle, "stop": stop_handle,
            "actual_native_clicks": ["prepare Send", "deliver Send", "prepare Stop", "deliver Stop"],
            "separate_operator_approval": True, "approval_alone_had_no_effect": True,
        }, indent=2))
        return send["execution"]

    return drive


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("hc", "opencode", "herdr-app", "mod", "display-tools", "output-dir"):
        parser.add_argument("--" + name, required=True, type=absolute_path)
    parser.add_argument("--vulkan-icd", type=absolute_path,
                        default=Path("/usr/share/vulkan/icd.d/lvp_icd.x86_64.json"))
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    if args.outside_netns:
        require(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "fixture requires private loopback and no accelerator nodes")
        result = probe(args.hc, args.opencode, drive=panel_driver(args))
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
    argv = [sandbox, "--unshare-pid", "--unshare-net", "--unshare-ipc", "--die-with-parent", "--new-session",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(ROOT),
            "--tmpfs", "/run", "--perms", "0700", "--dir", f"/run/user/{os.getuid()}",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind-try", "/etc/fonts", "/etc/fonts",
            "--ro-bind", str(SCRIPTS.parent), "/hos", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
            "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode",
            "--ro-bind", str(args.herdr_app.resolve(strict=True)), "/herdr-app",
            "--ro-bind", str(args.mod.resolve(strict=True)), "/upstream-agent-chat",
            "--ro-bind", str(args.display_tools.resolve(strict=True)), "/display-tools",
            "--ro-bind", str(args.vulkan_icd.resolve(strict=True)), "/software-icd.json",
            "--bind", str(args.output_dir.resolve()), str(EVIDENCE),
            "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(ROOT),
            "--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}",
            "--hc", "/hc", "--opencode", "/opencode", "--herdr-app", "/herdr-app", "--mod", "/upstream-agent-chat",
            "--display-tools", "/display-tools", "--vulkan-icd", "/software-icd.json", "--output-dir", str(EVIDENCE),
            "--outside-netns", os.readlink("/proc/self/ns/net")]
    return sp.run(argv, timeout=110).returncode


if __name__ == "__main__":
    sys.exit(main())
