"""Private matched oMLX MTP and DFlash2 arm with native acceptance evidence."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import signal
import socket
import subprocess
import threading
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("root", type=Path)
parser.add_argument("mount", type=Path)
parser.add_argument("mode", choices=("mtp", "dflash2"))
parser.add_argument("model", type=Path)
parser.add_argument("manifest", type=Path)
parser.add_argument("draft", type=Path)
parser.add_argument("--pi-runtime", type=Path, help="pinned native Pi runtime for both file-scoped smoke tasks")
parser.add_argument("--pi-source", type=Path, help="frozen HOS source used by the Pi smoke tasks")
args = parser.parse_args()
if (args.pi_runtime is None) != (args.pi_source is None):
    parser.error("provide both --pi-runtime and --pi-source for a Pi smoke")
root = args.root.resolve(strict=True)
mount = args.mount.resolve(strict=True)
mode = args.mode
model = args.model.resolve(strict=True)
manifest = json.loads(args.manifest.read_text())
assert manifest["runtime"]["version"] == "0.8.6rc2"
model_id = manifest["model"]["repository"].split("/")[-1]
assert model.name == model_id
models = model.parent
assert all(p == model or p.name.startswith(".") for p in models.iterdir())
draft = args.draft.resolve(strict=True)
scratch = root / f"omlx-native-{mode}"
scratch.mkdir(mode=0o700)

def verify_inputs(folder, pins):
    for pin in pins:
        path = folder / pin["path"]
        assert path.resolve(strict=True) == path and path.is_file(), path
        assert path.stat().st_size == pin["size_bytes"], path
        with path.open("rb") as stream:
            if "lfs_sha256" in pin:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
                assert actual == pin["lfs_sha256"], path
            else:
                value = stream.read()
                actual = hashlib.sha1(f"blob {len(value)}\0".encode() + value).hexdigest()
                assert actual == pin["git_blob_sha1"], path

verify_inputs(model, manifest["model"]["files"])
if mode == "dflash2":
    verify_inputs(draft, manifest["draft"]["files"])
settings = {
    "sampling": {"max_context_window_policy": 4096},
    "usage": {"usage_history": False},
}
(scratch / "settings.json").write_text(json.dumps(settings))
model_settings = {
    "max_context_window": 4096, "enable_thinking": False,
    "qwen4_ple_ssd_offload": True, "moe_expert_offload_enabled": False,
    "trust_remote_code": True, "mtp_enabled": mode == "mtp",
    "dflash_enabled": mode == "dflash2",
}
if mode == "dflash2":
    model_settings["dflash_draft_model"] = str(draft)
(scratch / "model_settings.json").write_text(json.dumps({
    "version": 3, "models": {model_id: model_settings},
}))
for folder in ("home", "tmp"):
    (scratch / folder).mkdir(mode=0o700)
with socket.socket() as reserve:
    reserve.bind(("127.0.0.1", 0))
    port = reserve.getsockname()[1]
env = {
    "HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp"),
    "PATH": "/usr/bin:/bin:/usr/sbin", "HF_HUB_OFFLINE": "1",
    "OMLX_HEADLESS": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
    "SPLASH_DATA_DIR": str(scratch / "home" / "splash-data"),
}
profile = ('(version 1) (allow default) (deny network*) '
           '(allow network-bind (local ip "localhost:*")) '
           '(allow network-inbound (local ip "localhost:*")) '
           '(allow network-outbound (remote ip "localhost:*"))')

def pressure():
    return int(subprocess.check_output(
        ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"], text=True
    ))

def memory():
    swap = subprocess.check_output(["/usr/sbin/sysctl", "-n", "vm.swapusage"], text=True, timeout=1)
    used = re.search(r"used\s*=\s*([0-9.]+)([MG])", swap)
    amount = float(used[1]) * (1024 if used[2] == "G" else 1)
    return {"pressure_level": pressure(), "swap_used_mib": amount}

def get(method, path, body=None, timeout=1):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, None if body is None else json.dumps(body),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        data = response.read()
        if response.status != 200:
            raise RuntimeError(f"{path} returned {response.status}: {data[:500]!r}")
        return json.loads(data)
    finally:
        conn.close()

SUMMARY = re.compile(
    r"MTP\[(?P<uid>[^]]+)\] finish=(?P<finish>\S+) tokens=(?P<tokens>\d+) "
    r"cycles=(?P<cycles>\d+) tok/cycle=[0-9.]+ accept=(?P<accepted>\d+)/(?P<proposed>\d+)(?P<detail>[^\r\n]*)"
)
SAMPLES = {
    "code": "Write Python 3 code for a bounded LRU cache with get and put. Include tests for insertion, eviction, and replacing an existing entry. Start directly with code.",
    "prose": "Explain to a teammate how a workload can have high decode throughput but poor wall time. Cover queue wait, prefill, output length, and quality. Include a short example.",
}

def native_drafts(log):
    rows = []
    for match in SUMMARY.finditer(log):
        summary = match.groupdict()
        detail = summary.pop("detail")
        for field in ("tokens", "cycles", "accepted", "proposed"):
            summary[field] = int(summary[field])
        buckets = re.search(r"\bdepth\[([^]]+)\]", detail)
        depths = re.findall(r"d\d+=(\d+)/(\d+)", buckets[1]) if buckets else []
        summary["depth_accepted"] = sum(int(accepted) for accepted, _ in depths)
        summary["depth_proposed"] = sum(int(proposed) for _, proposed in depths)
        copy = re.search(r"\bcopy=(\d+)/(\d+) in (\d+)", detail)
        if copy:
            summary["copy"] = dict(zip(("accepted", "proposed", "cycles"), (int(value) for value in copy.groups())))
        rows.append(summary)
    return rows


def stream_decode(prompt):
    log_file = scratch / "server.log"
    offset = log_file.stat().st_size
    began = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=100)
    first, usage, finish = None, None, None
    ended = False
    try:
        private = {
            "model": model_id, "temperature": 0, "max_tokens": 192,
            "seed": 20261213, "ignore_eos": True, "stream": True,
            "stream_options": {"include_usage": True},
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{"role": "user", "content": prompt}],
        }
        conn.request("POST", "/v1/chat/completions", json.dumps(private),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        assert response.status == 200, (response.status, response.read()[:512])
        for line in response:
            if not line.startswith(b"data: "):
                continue
            value = line[6:].strip()
            if value == b"[DONE]":
                ended = True
                break
            event = json.loads(value)
            usage = event.get("usage") or usage
            for choice in event.get("choices", []):
                if choice.get("delta", {}).get("content") and first is None:
                    first = time.monotonic()
                finish = choice.get("finish_reason") or finish
    finally:
        conn.close()
    finished = time.monotonic()
    wall = finished - began
    assert ended and first is not None and usage is not None and finish, (ended, usage, finish)
    matches = []
    deadline = time.monotonic() + 2
    while not matches and time.monotonic() < deadline:
        with log_file.open("rb") as handle:
            handle.seek(offset)
            matches = native_drafts(handle.read().decode(errors="replace"))
        if not matches:
            time.sleep(0.05)
    return {"ttft_s": round(first - began, 3), "wall_s": round(wall, 3),
            "first_to_end_s": round(finished - first, 3),
            "usage": usage, "finish": finish,
            "count_reached": usage["completion_tokens"] == 192,
            "native_drafts": matches,
            "active_speculation": any(row["cycles"] > 0 and row["depth_proposed"] > 0 for row in matches)}

def verified_mode(arm, log, rows):
    attached = re.findall(r"DFlash drafter attached to engine:[^\n]*\(kind=([^,)]+)", log)
    expected = {"dflash2"} if arm == "dflash2" else set()
    rows = tuple(rows)
    return len(rows) == len(SAMPLES) and set(attached) == expected and all(
        row["active_speculation"] and row["count_reached"] and row["finish"] == "length" for row in rows
    )

receipt = {"mode": mode, "model": model_id, "requested_context": 4096, "inference_run": False}
receipt["memory_before"] = memory()
assert receipt["memory_before"]["pressure_level"] == 1
with (scratch / "server.log").open("xb") as log:
    now = time.monotonic()
    proc = subprocess.Popen(
        ["/usr/bin/sandbox-exec", "-p", profile,
         str(mount / "oMLX.app/Contents/MacOS/omlx-cluster-python"), "-B", "-c",
         'import sys; from omlx.cli import main; sys.argv[0]="omlx"; main()',
         "serve", "--base-path", str(scratch), "--model-dir", str(models),
         "--host", "127.0.0.1", "--port", str(port),
         "--max-concurrent-requests", "1", "--memory-guard-gb", "18",
         "--no-cache", "--headless", "--log-level", "info"],
        cwd=scratch, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )
    receipt.update(listener_port=port, service_pid=proc.pid)
    samples = []
    stopping = threading.Event()
    def monitor():
        while not stopping.is_set() and proc.poll() is None:
            try:
                current = memory()
                samples.append(current)
                if current["pressure_level"] >= 4:
                    raise RuntimeError("native memory pressure reached critical")
            except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as error:
                receipt["monitor_stop"] = str(error)
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                return
            stopping.wait(0.5)
    sampler = threading.Thread(target=monitor)
    sampler.start()
    try:
        while True:
            assert proc.poll() is None, proc.returncode
            assert time.monotonic() - now < 75, "oMLX API startup timed out"
            try:
                status = get("GET", "/health")
            except (OSError, RuntimeError, http.client.HTTPException):
                time.sleep(0.25)
                continue
            assert status["pid"] == proc.pid, status
            break
        receipt["api_ready_s"] = round(time.monotonic() - now, 3)
        visible = get("GET", "/v1/models")
        [selected] = [row for row in visible["data"] if row["id"] == model_id]
        assert selected["max_model_len"] == 4096, selected
        receipt["api_model"] = selected
        discovered = get("GET", "/v1/models/status")
        status_rows = discovered if isinstance(discovered, list) else (
            discovered.get("models") or discovered["data"]
        )
        [entry] = [row for row in status_rows if row["id"] == model_id]
        assert entry["loaded"] is False, entry
        receipt["unloaded_before_inference"] = True
        if mode in {"mtp", "dflash2"}:
            receipt["inference_run"] = True
            started = time.monotonic()
            text = get("POST", "/v1/chat/completions", {
                "model": model_id, "temperature": 0, "max_tokens": 16,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [{"role": "user", "content": "The active code is LIME, and the archived code is AMBER. Reply only with the active code."}],
            }, timeout=150)
            receipt["text"] = {"wall_s": round(time.monotonic() - started, 3),
                               "usage": text.get("usage"), "choice": text["choices"][0]}
            plain_content = text["choices"][0]["message"].get("content")
            receipt["text_accepted"] = isinstance(plain_content, str) and plain_content.strip() == "LIME"
            receipt["decode"] = {name: stream_decode(prompt) for name, prompt in SAMPLES.items()}
            native_log = (scratch / "server.log").read_text(errors="replace")
            receipt["mode_verified"] = verified_mode(mode, native_log, receipt["decode"].values())
            tools = [{"type": "function", "function": {
                "name": "lookup_record", "description": "Retrieve the status of an exact record ID.",
                "parameters": {"type": "object", "properties": {"record_id": {"type": "string"}},
                               "required": ["record_id"], "additionalProperties": False},
            }}]
            messages = [{"role": "user", "content": "Use lookup_record to look up HOS-27. When it responds, reply only with its status value."}]
            payload = {"model": model_id, "temperature": 0, "max_tokens": 96,
                       "chat_template_kwargs": {"enable_thinking": False},
                       "tools": tools, "tool_choice": "auto"}
            first = time.monotonic()
            tool_turn = get("POST", "/v1/chat/completions", dict(payload, messages=messages), timeout=80)
            message = tool_turn["choices"][0]["message"]
            receipt["tool"] = {"choice": tool_turn["choices"][0], "usage": tool_turn.get("usage"),
                               "wall_s": round(time.monotonic() - first, 3)}
            calls = message.get("tool_calls") or []
            receipt["tool_accepted"] = False
            if len(calls) == 1 and calls[0]["function"]["name"] == "lookup_record":
                try:
                    tool_arguments = json.loads(calls[0]["function"]["arguments"])
                except (TypeError, ValueError):
                    tool_arguments = None
                if tool_arguments == {"record_id": "HOS-27"}:
                    turns = messages + [message, {"role": "tool", "tool_call_id": calls[0]["id"],
                                                 "name": "lookup_record", "content": '{"status":"READY"}'}]
                    last = time.monotonic()
                    followup = get("POST", "/v1/chat/completions", dict(payload, messages=turns), timeout=80)
                    content = followup["choices"][0]["message"].get("content")
                    receipt["tool_followup"] = {"choice": followup["choices"][0], "usage": followup.get("usage"),
                                                "wall_s": round(time.monotonic() - last, 3)}
                    receipt["tool_accepted"] = isinstance(content, str) and content.strip() == "READY"
        if args.pi_runtime is not None:
            fixture = runpy.run_path(str(Path(__file__).with_name("mac-pi-omlx-smoke.py")))
            runtime = args.pi_runtime.resolve(strict=True)
            source = args.pi_source.resolve(strict=True)
            original = fixture["pinned_inputs"](runtime, source)
            evidence = scratch / "pi-probe"
            evidence.mkdir(mode=0o700)
            prior_drafts = len(native_drafts((scratch / "server.log").read_text(errors="replace")))
            receipt["pi"] = fixture["run"](runtime, original, source, evidence, port, proc.pid,
                                            model_id=model_id, context=4096)
            pi_drafts = native_drafts((scratch / "server.log").read_text(errors="replace"))[prior_drafts:]
            receipt["pi"]["active_draft_summaries"] = sum(
                row["cycles"] > 0 and row["depth_proposed"] > 0 for row in pi_drafts
            )
    finally:
        stopping.set()
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=6)
        with socket.socket() as check:
            check.settimeout(1)
            receipt["listener_closed"] = check.connect_ex(("127.0.0.1", port)) != 0
        sampler.join(timeout=3)
        receipt["memory_after"] = memory()
        receipt["pressure_max"] = max((x["pressure_level"] for x in samples), default=None)
        receipt["peak_swap_mib"] = max((x["swap_used_mib"] for x in samples), default=None)
        print(json.dumps(receipt), flush=True)
