#!/usr/bin/env python3
"""Verify one attested Claude or Codex assignment through the ordinary installed NPU gateway."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

from private_claude_handover import probe_handback_resume, require_private_runtime
from private_claude_npu_dispatch import NpuDispatch, require, wait_for
from private_claude_pi_dispatch import ORDINARY_PROJECT, RESTART_PATH, sandbox_command
from private_hos_physical_native_worker_report import PROMPT


ROOT = Path(__file__).resolve().parents[2]
ACTION = "fixture-approved-npu"
WORKER = "fixture-npu-explorer"
MODEL = "qwen3.5:4b"
DEVICE = Path("/dev/accel/accel0")
ASSETS = {
    **{name: f"scripts/{name}" for name in (
        "hos", "hos-supervisor", "hos-mcp", "hos-cloud-resume", "hos-cloud-session-hook", "hos-handover-capture",
        "hos-plan-attribution", "hos-gateway",
        "hos-managed-acp-parent.py", "hos-managed-chat-sandbox", "hos-native-report", "hos_xdna_activity.py", "npu-server",
    )},
    "context/managed-chat-opencode.json": "config/opencode.json",
}


class OrdinaryNpuDispatch(NpuDispatch):
    def __init__(self, *args, opencode, core):
        super().__init__(*args, opencode=opencode, task=PROMPT)
        self.expected_core = core

    def native(self, *args):
        return json.loads(self.run(os.environ["HOS_HC"], *args))

    @contextmanager
    def serve(self):
        self.approve()
        require(self.core == self.expected_core, "the ordinary NPU action reached a different native core")
        yield self

    def finish(self, original_report):
        action = self.action()
        self.check_spawn(action)

        def finish():
            row = self.child(action)
            return row if row["state"] == "finished" else None

        terminal = wait_for(finish, "approved ordinary NPU worker did not finish", seconds=34)
        require(terminal.get("exit_code") == 0 and terminal.get("reason") == "exited"
                and terminal.get("parent") is None and terminal["cwd"] == str(self.worker)
                and terminal["labels"] == {"hos-project": self.project, "hos-action": self.spawn["action_id"],
                                           "hos-worktree": self.worktree_id},
                "ordinary OpenCode did not finish as the pinned worker")
        report = self.verified_report(original_report, action)
        screen = self.native("read", "--json", "--lines", "1200", terminal["address"])["text"]
        compact = "".join(screen.split())
        require("storedreport" + report["id"] in compact, "native OpenCode did not receive the exact durable tool receipt")
        steps = compact.count('"type":"step_start"')
        require(steps == 2 and compact.count('"type":"tool_use"') == 1 and '"tool":"shell"' in compact,
                "native OpenCode did not complete exactly one shell tool call and one follow-up")
        return {"native_npu_reference": action["reference"], "npu_report": report["id"], "native_shell_reports": 1,
                "native_primary_steps": 1, "native_tool_followup_steps": steps - 1,
                "checkpoint_sequence": self.sequence, "opencode": self.run(str(self.opencode), "--version")}, report


def child(root, installed, opencode, core, outside):
    require_private_runtime(outside)
    require(Path.home() == root / "claude-home" and not Path.home().exists()
            and all(name not in os.environ for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CONFIG_DIR"))
            and not Path(os.environ["HOS_HOST_ENV"]).exists()
            and not (Path(os.environ["XDG_RUNTIME_DIR"]) / "bus").exists(),
            "ordinary NPU Claude requires an isolated, credential-free client profile")
    hos = runpy.run_path(str(installed / "hos"))
    with hos["authenticated_herdr_connection"](5) as (connection, deadline):
        require(hos["herdr_source_core"](connection, deadline) == core,
                "the private Claude namespace cannot authenticate its disposable core")

    def trial(*args):
        return OrdinaryNpuDispatch(*args, opencode=opencode, core=core)

    return probe_handback_resume(outside, npu_dispatch=True,
                                 ordinary=SimpleNamespace(root=root, installed=installed, opencode=opencode, trial=trial))


def pinned_assets(installed):
    hashes = {}
    for relative, reviewed in ASSETS.items():
        path = installed / relative
        data = path.read_bytes()
        require(path.resolve(strict=True) == path and data == (ROOT / reviewed).read_bytes(),
                f"installed asset differs from the reviewed checkout: {relative}")
        hashes[relative] = hashlib.sha256(data).hexdigest()
    return hashes


def require_gpu_reservation(hos):
    missing = set()
    for name in ("gpu", hos["experiment_lock"]("gpu")):
        info = (hos["STATE"] / (name + ".lock")).lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1,
                "invalid GPU experiment lock")
        missing.add((info.st_dev, info.st_ino))
    for entry in Path("/proc/self/fdinfo").iterdir():
        try:
            fd = int(entry.name)
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            if identity in missing and re.search(r"^lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+WRITE\s+",
                                                 entry.read_text(), re.MULTILINE):
                os.set_inheritable(fd, False)
                missing.remove(identity)
        except OSError:
            continue
    require(not missing and not hos["preempt_requested"]("npu"),
            "ordinary NPU delegation requires inherited GPU-only hos experiment leases")


def gateway_identity(hos, installed):
    unit = hos["ctl"]("show", "hos-gateway.service", "-p", "ActiveState", "-p", "InvocationID", "-p", "MainPID").stdout
    fields = dict(line.split("=", 1) for line in unit.splitlines() if "=" in line)
    epoch, pid = fields.get("InvocationID", ""), int(fields.get("MainPID") or 0)
    require(fields.get("ActiveState") == "active" and re.fullmatch(r"[a-f0-9]{32}", epoch) and epoch != "0" * 32
            and pid > 1 and os.fsencode(installed / "hos-gateway") in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0"),
            "the ordinary installed gateway must already be running")
    start = hos["proc_start"](pid, live=True)
    require(start is not None, "the installed gateway process disappeared")
    return epoch, pid, start


def request(port, route, timeout, *, bound=8192):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", route)
        with connection.getresponse() as response:
            require(response.status == 200, f"ordinary installed NPU {route} returned HTTP {response.status}")
            body = response.read(bound + 1)
            require(len(body) <= bound, f"ordinary installed NPU {route} exceeded {bound} bytes")
        return json.loads(body)
    finally:
        connection.close()


def gateway_status():
    row = request(18091, "/hos/status", 40)
    require(isinstance(row, dict) and row.get("backend") == "npu" and type(row.get("held")) is bool
            and type(row.get("active")) is int and row["active"] >= 0 and row.get("passthrough_active") == 0,
            "installed NPU gateway is busy in passthrough or returned invalid status")
    return row


def idle(hos):
    row = gateway_status()
    return not row["held"] and row["active"] == 0 and not hos["port_open"]("npu")


def current_config(gateway):
    environ = Path(f"/proc/{gateway[1]}/environ").read_bytes().split(b"\0")
    home = Path.home()
    require(os.fsencode("HOME=" + str(home)) in environ and not any(
        line.startswith(b"HOS_HOST_ENV=") for line in environ), "use the ordinary installed gateway profile")
    files = (home / ".config/hos/host.env", home / ".config/hos/opencode-v2/opencode/opencode.json")
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None for path in files}


def restore_selector(hos, path, original, published):
    with ExitStack() as locks:
        hos["acquire"](locks, ["agent-npu", "admission", "npu", "model-start"])
        require(not hos["preempt_requested"]("npu") and idle(hos), "ordinary NPU still owns requests or a reservation")
        hos["assert_off"]("npu")
        current = hos["npu_selection_snapshot"](path)
        if current == original:
            return
        require(published is not None and current == published,
                "NPU selector changed outside the attested installed invocation")
        if original is None:
            path.unlink()
        else:
            data, mode = original[:2]
            with hos["stage_npu_selection"](path, data, mode) as staged:
                require(hos["npu_selection_snapshot"](path) == published, "NPU selector changed before restoration")
                os.replace(staged, path)
        final = hos["npu_selection_snapshot"](path)
        require((None if final is None else final[:2]) == (None if original is None else original[:2]),
                "original NPU selector contents or mode were not restored")


def metrics_since(path, before):
    require(path.is_file(), "ordinary gateway metrics are unavailable")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        offset = 0 if before is None else before.st_size
        require(before is None or (before.st_dev, before.st_ino) == (info.st_dev, info.st_ino),
                "ordinary gateway metrics were replaced")
        require(0 < info.st_size - offset <= 1024 * 1024, "ordinary gateway emitted no bounded metric data")
        stream.seek(offset)
        data = stream.read(info.st_size - offset)
    require(data.endswith(b"\n"), "gateway metrics ended with a partial response record")
    return [row for line in data.splitlines() if (row := json.loads(line)).get("backend") == "npu"]


def request_breakdown(requests, expected_steps):
    # The Light profile supplies 2048 output tokens to task steps. The
    # OpenCode auxiliary call lacks that cap and may retry without effort.
    steps = [row for row in requests if row.get("req_output_limit") == 2048]
    auxiliary = [row for row in requests if row.get("req_output_limit") is None]
    shape = [(row.get("status"), row.get("req_reasoning_effort")) for row in auxiliary]
    require(all(row.get("source") == "agent" for row in requests)
            and len(steps) + len(auxiliary) == len(requests)
            and len(steps) == expected_steps
            and all(row.get("status") == 200 for row in steps)
            and shape in ([], [(200, None)], [(200, "low")], [(400, "low"), (200, None)]),
            "ordinary NPU gateway recorded unexpected native requests")
    return {"gateway_npu_requests": len(requests), "unclassified_ancillary_requests": len(auxiliary),
            "ancillary_retry": shape == [(400, "low"), (200, None)]}


def attested_worker(native, core, checkout, *, project=ORDINARY_PROJECT, action=ACTION, holder="claude:private-resume"):
    worktree_id = hashlib.sha256(os.fsencode(checkout)).hexdigest()
    labels = {"hos-project": project, "hos-action": action, "hos-worktree": worktree_id}
    row, = [item for item in native("ls", "--all")["terminals"] if item.get("name") == WORKER]
    terminal = native("get", row["address"])
    require(terminal["state"] == "live" and terminal["cwd"] == str(checkout)
            and terminal["labels"] == labels and terminal.get("parent") is None,
            "ordinary NPU is serving a different native child")
    request = json.loads(terminal["argv"][-1].removeprefix("--request="))
    require((request["core"], request["holder"], request["generation"], request["profile"], request["task"])
            == (core, holder, 3, "light", PROMPT),
            "ordinary NPU native child lost its approved profile or generation")
    return terminal


def exercise(args, hos, installed, gateway, profile, runtime):
    restart = runpy.run_path(str(RESTART_PATH))
    activity = runpy.run_path(str(installed / "hos_xdna_activity.py"))["read_xdna_activity"]
    selector = hos["STATE"] / "npu.env"
    saved = hos["npu_selection_snapshot"](selector)
    metrics = hos["METRICS"]
    before = metrics.stat() if metrics.is_file() else None
    floor = hos["mem_floor_gib"](hos["host_env"]())
    ttl = float(hos["host_env"]().get("HOS_WARM_TTL") or 120)
    require(5 <= ttl <= 180, "expected the ordinary NPU warm TTL to be bounded")
    published = invocation = reference = previous = None
    completions, brackets = 0, 0
    minimum_memory = hos["mem_available_gib"]()
    asset = args.opencode.resolve(strict=True)
    if args.codex:
        from private_codex_ordinary_npu import WORKER_SCOPE, sandbox_command as codex_command

        actor = args.codex.resolve(strict=True)
        supervisor_command, entrypoint, scope = codex_command, "private_codex_ordinary_npu.py", WORKER_SCOPE
    else:
        actor = args.claude.resolve(strict=True)
        supervisor_command, entrypoint, scope = sandbox_command, Path(__file__).name, {}
    lock_name = None
    try:
        with restart["worker_scope"](args.hc.resolve(strict=True), profile, runtime) as (root, checkout, core, native, _run):
            lock_name = "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]
            command = supervisor_command(root, installed, args.hc.resolve(strict=True), asset,
                                         actor, profile, runtime, core, entrypoint=entrypoint)
            with ThreadPoolExecutor(max_workers=1) as executor:
                result = executor.submit(subprocess.run, command, capture_output=True, text=True, timeout=100)
                while not result.done():
                    row = gateway_status()
                    require(gateway_identity(hos, installed) == gateway and not hos["preempt_requested"]("npu"),
                            "ordinary NPU gateway or reservation changed during the trial")
                    minimum_memory = min(minimum_memory, hos["mem_available_gib"]())
                    require(minimum_memory >= floor, "the ordinary NPU trial crossed the memory floor")
                    if row["active"]:
                        require(row["active"] <= 2 and row["held"] and row["profile"] == "light"
                                and hos["lease_status"]("npu") == "held" and hos["lease_status"]("agent-npu") == "held"
                                and hos["lease_status"](lock_name) == "held", "ordinary NPU is missing its bound leases")
                        service = hos["overlap_systemd_invocation"]("npu")
                        require(invocation in (None, service), "ordinary NPU invocation changed")
                        worker = attested_worker(native, core, checkout, **scope)
                        expected_ref = f"{core}:{worker['address']}"
                        require(reference in (None, expected_ref), "ordinary NPU worker identity changed")
                        reference = expected_ref
                        selection = hos["npu_selection_snapshot"](selector)
                        require(selection is not None and selection[0] == hos["npu_selection_bytes"](MODEL)
                                and published in (None, selection), "ordinary NPU selector changed during admission")
                        published = selection
                        if invocation is None:
                            models = request(hos["PORTS"]["npu"], "/v1/models", 4, bound=1024 * 1024)
                            require(any(row.get("id") == MODEL for row in models["data"]),
                                    "the running FastFlowLM service did not advertise the approved Light model")
                        invocation = service
                        members = hos["overlap_scope_pids"](service[3], service[1], service[2])
                        sample = {key: counts[0] for key, counts in activity(DEVICE).items()}
                        require(all(pid in members for pid, _ in sample), "a foreign XDNA context appeared")
                        if gateway_status()["active"] and hos["overlap_systemd_invocation"]("npu") == service:
                            if previous is not None:
                                deltas = [sample[key] - previous[key] for key in sample.keys() & previous.keys()]
                                require(all(delta >= 0 for delta in deltas), "attributed XDNA counters regressed")
                                completions += sum(deltas)
                                brackets += any(delta > 0 for delta in deltas)
                            previous = sample
                        else:
                            previous = None
                    else:
                        previous = None
                    time.sleep(.045)
                outcome = result.result()
            require(outcome.returncode == 0, f"ordinary native cloud dispatch failed: {outcome.stderr.strip()[-900:]}")
            proof = json.loads(outcome.stdout)
            require(proof["ordinary_npu_report_acknowledgment"] and proof["report_acknowledged_generation"] == 3
                    and reference == proof["native_npu_reference"] and completions > 0,
                    "ordinary native cloud dispatch lacks a bound report or positive attributed XDNA")
    finally:
        restart["await_evidence"](lambda: idle(hos), "ordinary NPU did not idle-unload", timeout=ttl + 45)
        restore_selector(hos, selector, saved, published)
        hos["require_idle_overlap_npu"](DEVICE)
        require(not activity(DEVICE) and hos["lease_status"]("npu") == hos["lease_status"]("agent-npu") == "free"
                and (lock_name is None or hos["lease_status"](lock_name) == "free"),
                "ordinary NPU device, agent or checkout did not release")
    requests = metrics_since(metrics, before)
    steps = proof["native_primary_steps"] + proof["native_tool_followup_steps"]
    breakdown = request_breakdown(requests, steps)
    return {**proof, "ordinary_npu_gateway": gateway[0], "fastflowlm_invocation": invocation[0],
            **breakdown,
            "attributed_xdna_completions": completions, "positive_xdna_brackets": brackets,
            "minimum_available_memory_gib": round(minimum_memory, 3), "npu_selector_restored": True,
            "npu_and_worker_leases_released": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="check the installed GPU and NPU lanes are cold")
    mode.add_argument("--approved-ordinary-npu-window", action="store_true")
    client = parser.add_mutually_exclusive_group()
    client.add_argument("--claude", type=Path)
    client.add_argument("--codex", type=Path)
    for name in ("hc", "opencode", "output"):
        parser.add_argument(f"--{name}", type=Path)
    args = parser.parse_args()
    require(not os.environ.get("HOS_HOST_ENV"), "use the ordinary installed HOS profile")
    installed = Path.home() / ".local/lib/herdr-opencode-supervised"
    pins = pinned_assets(installed)
    hos = runpy.run_path(str(installed / "hos"))
    gateway = gateway_identity(hos, installed)
    config = current_config(gateway)
    if args.preflight:
        require(hos["lease_status"]("gpu") == hos["lease_status"]("agent-gpu") == "free"
                and not hos["preempt_requested"]("gpu"), "GPU is not cold and unreserved")
        hos["assert_off"]("gpu")
    else:
        require_gpu_reservation(hos)
    require(idle(hos) and hos["lease_status"]("npu") == hos["lease_status"]("agent-npu") == "free"
            and not hos["preempt_requested"]("npu"), "ordinary NPU is not cold and unreserved")
    hos["assert_off"]("npu")
    hos["require_idle_overlap_npu"](DEVICE)
    if args.preflight:
        print(json.dumps({"preflight": True, "gateway": gateway[0]}))
        return
    require(all(path and path.is_absolute() and path.is_file() and os.access(path, os.X_OK)
                for path in (args.claude or args.codex, args.hc, args.opencode)) and args.output is not None
            and args.output.is_absolute() and args.output.parent.is_dir() and not args.output.exists(),
            "supply absolute native executable paths and a fresh output")
    runtime = hos["STATE"].parent
    profile = Path.home() / ".config/hos/host.env"
    require(profile.is_file() and profile.resolve(strict=True) == profile, "the installed HOS profile must be canonical")
    proof = exercise(args, hos, installed, gateway, profile, runtime)
    require(pinned_assets(installed) == pins and current_config(gateway) == config
            and gateway_identity(hos, installed) == gateway, "installed runtime, gateway or configuration changed")
    receipt = {**proof, "installed_asset_sha256": pins, "configuration_sha256": config, "accepted": True}
    with args.output.open("x") as stream:
        json.dump(receipt, stream, indent=2)
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    try:
        if sys.argv[1:2] and not sys.argv[1].startswith("-"):
            root, installed_root, executable, core, outside = sys.argv[1:]
            print(json.dumps(child(Path(root), Path(installed_root), Path(executable), core, outside)))
        else:
            main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
