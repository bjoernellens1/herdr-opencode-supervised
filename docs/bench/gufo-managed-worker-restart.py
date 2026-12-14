"""One disposable Pi assignment on an installed gateway-owned Gufo process."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time


POST = re.compile(r"\brequest=(r[1-9][0-9]{0,11}) event=received method=POST path=(\S+) body_bytes=(\d+)\b")
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def native_pi_reply(output, session):
    """Extract one attested turn from a mixed Pi stdout/stderr log segment."""
    require(isinstance(session, str) and UUID.fullmatch(session), "invalid native Pi session")

    def unique_fields(pairs):
        row = dict(pairs)
        require(len(row) == len(pairs), "duplicate field in a native Pi event")
        return row

    started, messages = False, []
    for line in output.splitlines():
        # The driver emits JSON objects, while its merged stderr is plain diagnostics.
        if not line.lstrip().startswith(b"{"):
            continue
        try:
            row = json.loads(line, object_pairs_hook=unique_fields)
        except ValueError as exc:
            raise RuntimeError("malformed native Pi event") from exc
        require(row.get("sessionID") == session, "native Pi event does not match the approved session")
        kind = row.get("type")
        if kind == "pi_session":
            require(not started and row.keys() == {"type", "sessionID"}, "invalid native Pi turn marker")
            started = True
        else:
            part = row.get("part")
            require(started and kind == "text" and row.keys() == {"type", "sessionID", "part"}
                    and isinstance(part, dict) and part.keys() == {"text"} and isinstance(part["text"], str),
                    "invalid native Pi text event")
            messages.append(part["text"])
    require(started, "missing native Pi turn marker")
    return "".join(messages).strip()


def owned_transcript(path, session):
    def stamp(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns)

    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) & 0o077 == 0, "unsafe private Pi transcript")
        data = stream.read()
        require(stamp(path.lstat()) == stamp(os.fstat(stream.fileno())) == stamp(info) and len(data) == info.st_size,
                "the private Pi transcript changed during readback")
    header_line, _, messages = data.partition(b"\n")
    header = json.loads(header_line)
    require(isinstance(header, dict) and (header.get("type"), header.get("version"), header.get("id"), header.get("cwd"))
            == ("session", 3, session, "/work") and "parentSession" not in header and messages,
            "private Pi transcript does not match the owned session")
    return (path, info.st_dev, info.st_ino), data, messages


def committed_answer(events):
    require(events.endswith(b"\n"), "missing or incomplete native Pi transcript append")
    assistants = []
    for line in events.splitlines():
        row = json.loads(line)
        message = row.get("message") if isinstance(row, dict) and row.get("type") == "message" else None
        if isinstance(message, dict) and message.get("role") == "assistant":
            assistants.append(message)
    require(len(assistants) == 1 and assistants[0].get("stopReason") == "stop",
            "native Pi transcript does not contain one completed assistant reply")
    parts = assistants[0].get("content")
    require(isinstance(parts, list) and all(isinstance(part, dict) for part in parts),
            "invalid native Pi assistant content")
    text = [part.get("text") for part in parts if part.get("type") == "text"]
    require(all(isinstance(value, str) for value in text), "invalid native Pi assistant text")
    return "".join(text).strip()


def committed_marker(events, marker, *, phase="native Pi"):
    answer = committed_answer(events)
    if answer != marker:
        code_fence = answer.startswith("```")
        raise RuntimeError(f"{phase} transcript is missing the exact assistant marker "
                           f"(chars={len(answer)}, lines={len(answer.splitlines())}, marker_offset={answer.find(marker)}, "
                           f"code_fence={code_fence}, sha256={hashlib.sha256(answer.encode()).hexdigest()})")


def marker_padding(label):
    return "".join(f"{label} archive {index}: meadow folded canvas slate.\n" for index in range(350))


def seed_marker_prompt(marker, *, padded):
    padding = "\n" + marker_padding("Seed") if padded else ""
    return f"Remember verification key {marker}. {padding}Reply with only that key and use no tools.\n"


def recall_marker_prompt():
    return marker_padding("Recall") + "Return the verification key from the original seed. Return only that key and use no tools."


def await_evidence(observe, detail, *, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := observe():
            return result
        time.sleep(0.1)
    raise RuntimeError(detail)


def request_ids(invocation, expected):
    require(re.fullmatch(r"[a-f0-9]{32}", invocation), "invalid Gufo invocation")
    text = subprocess.check_output(
        ["/usr/bin/journalctl", "--user", "-u", "hos-gpu.service", "--no-pager", "-o", "cat",
         "_SYSTEMD_INVOCATION_ID=" + invocation], text=True, timeout=6,
    )
    posts = list(dict.fromkeys(match.groups() for match in POST.finditer(text)))
    counts = expected if isinstance(expected, tuple) else (expected,)
    require(len(posts) in counts and all(row[1] == "/v1/chat/completions" for row in posts),
            "Gufo journal did not prove the exact expected worker request count")
    return [row[0] for row in posts]


def pinned_process_loss(before, attest, in_flight, hos, expected_posts):
    """Signal only the exact container member witnessed in the running trial."""
    container, pid, start, group = before["gufo"]
    require(re.fullmatch(r"[a-f0-9]{64}", container)
            and type(pid) is int and pid > 1 and start and group, "invalid Gufo process pin")
    descriptor = os.pidfd_open(pid)
    try:
        # A PID reused before pidfd_open must fail the full post-open recheck.
        require(attest() == before and in_flight(),
                "Gufo ownership or worker activity changed before the injected loss")
        require(request_ids(before["unit"][0], len(expected_posts)) == expected_posts,
                "Gufo request identity changed before the injected loss")
        no_unrelated_hip_holders(hos, before["gufo"])
        require(in_flight() and attest() == before,
                "Gufo ownership or worker activity changed at the cut")
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
    finally:
        os.close(descriptor)


def no_unrelated_hip_holders(hos, gufo):
    _, pid, start, group = gufo
    own = hos["overlap_scope_pids"](group, pid, start)
    observed = subprocess.run(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)
    holders = observed.stdout.split()
    require(observed.returncode == 0 and holders and all(value.isdigit() for value in holders)
            and {int(value) for value in holders} <= own.keys(),
            "an unrelated or unverifiable HIP holder appeared outside the attested Gufo scope")


@contextmanager
def worker_scope(hc, profile, runtime, *, opencode_config=None, after_stop=None):
    """Separate home, Herdr core, Git worktree and assignments, with real HOS locks."""
    with tempfile.TemporaryDirectory(prefix="hos-restart-") as directory:
        root = Path(directory).resolve()
        home, repo, checkout = root / "home", root / "repo", root / "checkout"
        home.mkdir()
        repo.mkdir()
        sock = root / "hc.sock"
        env = {"HOME": str(home), "TMPDIR": str(root), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TERM": "xterm-256color",
               "HC_SOCKET": str(sock), "HC_SESSION": root.name, "HOS_HC": str(hc),
               "HOS_HOST_ENV": str(profile), "XDG_RUNTIME_DIR": str(runtime),
               "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime / 'bus'}",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

        if opencode_config is not None:
            config_home = home / ".config/hos/opencode-v2"
            config_dir = config_home / "opencode"
            config_dir.mkdir(parents=True, mode=0o700)
            (config_dir / "opencode.json").write_text(json.dumps(opencode_config))
            env["XDG_CONFIG_HOME"] = str(config_home)
            for feature in ("AUTOUPDATE", "MODELS_FETCH", "FREE_MODELS", "PROJECT_CONFIG", "CLAUDE_CODE"):
                env[f"OPENCODE_DISABLE_{feature}"] = "1"

        def run(*argv, cwd=repo, extra_env=None, data=None, check=True):
            input_options = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
            result = subprocess.run(argv, cwd=cwd, env={**env, **(extra_env or {})}, text=True, **input_options,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
            if not check:
                return result
            require(result.returncode == 0, f"private {Path(argv[0]).name} failed: {result.stderr[:400]}")
            return result.stdout.strip()

        def native(*args):
            return json.loads(run(hc, "--json", *args))

        run("git", "init", "-q")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "Private restart fixture")
        run("git", "worktree", "add", "--detach", str(checkout))
        try:
            native("server", "start")
            require(sock.is_socket(), "private Herdr server did not bind its exact socket")
            core = native("server", "status")["core"]["id"]
            require(isinstance(core, str) and re.fullmatch(r"[a-f0-9]{32}", core),
                    "private Herdr server did not report its core identity")
            yield root, checkout, core, native, run
        finally:
            if sock.is_socket():
                native("server", "stop")
                await_evidence(lambda: not sock.exists(), "private Herdr socket survived cleanup", timeout=5)
            if after_stop is not None:
                after_stop(checkout)


def exercise(*, hos, installed, hc, package, profile, runtime, old_invocation,
             nonce, keep_owner, status, sample, demand_replacement=None, healthy=False, operator_default=False):
    require(healthy != (demand_replacement is not None), "choose healthy sharing or owned process loss")
    require(not operator_default or healthy, "operator default requires healthy shared Pi")
    with worker_scope(hc, profile, runtime) as (root, checkout, core, native, run):
        name = f"restart-{nonce.lower()}"
        assignment_dir = root / "home/.local/state/hos/assignments"
        path = assignment_dir / f"{name}.json"
        marker = f"HOS-RESTART-{nonce}"
        launcher = (sys.executable, "-B", installed / "hos")
        checkout_lock = "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]

        def record():
            data = json.loads(path.read_bytes())
            require((data.get("harness"), data.get("share"), data.get("worktree"), data.get("pi_core"))
                    == ("pi", True, str(checkout), core), "the private Pi assignment identity changed")
            return data

        def terminal(data):
            row = native("get", data["pi_terminal"])
            require((row["address"], row["pid"], row["name"], row["cwd"]) ==
                    (data["pi_terminal"], data["pi_native_pid"], name, str(checkout))
                    and row["labels"].get("hos-pi-turn") == data["pi_turn"],
                    "the native terminal no longer matches the private assignment")
            return row

        def finished(turn):
            data = record()
            if data["state"] not in {"done", "failed", "busy", "cancelled"}:
                return None
            require(data["steers"] == turn, "the native assignment skipped an approved turn")
            native_exit = terminal(data)
            if native_exit["state"] != "finished":
                return None
            if healthy:
                code = native_exit.get("exit_code")
                require(native_exit.get("reason") == "exited" and type(code) is int and code == 0,
                        "the healthy Pi turn did not exit cleanly in Herdr")
            return data

        def transcript_path(data):
            session = data.get("session")
            require(isinstance(session, str) and UUID.fullmatch(session), "invalid native Pi session")
            job = data.get("pi_job_id")
            require(isinstance(job, str) and re.fullmatch(r"[a-f0-9]{32}", job), "invalid Pi job")
            entries = list((assignment_dir / ".pi" / job / "sessions").iterdir())
            require(len(entries) == 1 and entries[0].name.endswith(f"_{session}.jsonl"),
                    "ambiguous private Pi transcript")
            return entries[0]

        def transcript(data):
            return transcript_path(data).read_bytes()

        def reply(data, offset):
            return native_pi_reply(Path(data["log"]).read_bytes()[offset:], data.get("session"))

        def attest():
            keep_owner()
            return hos["pi_shared_owner"]()

        def in_flight(turn, session=None):
            data = record()
            workers = [entry for entry in hos["shared_registry"]() if entry["backend"] == "gpu"]
            if not workers:
                return False
            require(len(workers) == 1 and workers[0]["name"] == name,
                    "an unrelated shared worker joined the installed benchmark lane")
            registration = workers[0]
            pin = registration.get("pi", {})
            info = checkout.stat()
            require(pin.get("owner") == old and pin.get("worktree") == str(checkout)
                    and pin.get("checkout") == [info.st_dev, info.st_ino]
                    and (registration["pid"], registration["start"])
                    == (data["pi_native_pid"], data["pi_native_start"]),
                    "the in-flight registration belongs to another checkout or Gufo owner")
            if data["state"] != "running":
                return False
            require(data["steers"] == turn and (session is None or data["session"] == session)
                    and terminal(data)["state"] == "live", "the registered worker is not the expected native turn")
            if healthy:
                require(hos["lease_status"](checkout_lock) == "held", "the native Pi turn lost its checkout lock")
            counts = sample()
            require(counts["active"] <= 1 and counts["pending"] == 0, "unexpected gateway traffic")
            return counts if counts["active"] == counts["processing"] == 1 else None

        old = attest()
        require(old["unit"][0] == old_invocation, "Pi worker did not bind the demand-started invocation")
        if healthy:
            before = sample()
            require((before["active"], before["pending"], before["processing"]) == (0, 0, 0),
                    "healthy shared Pi requires an idle managed model")
            no_unrelated_hip_holders(hos, old["gufo"])
            request_ids(old_invocation, 0)
        seed = root / "seed"
        seed.write_text(seed_marker_prompt(marker, padded=healthy))
        harness = [] if operator_default else ["--harness", "pi"]
        run(*launcher, "assign", "explorer", "--backend", "gpu", "--share", *harness,
            "--pi-package", package, "--effort", "off", "--timeout", "90",
            "--name", name, "--worktree", checkout, "--task", seed)
        if healthy:
            seed_active = await_evidence(lambda: in_flight(0), "the healthy Pi seed never occupied the native slot")
        first = await_evidence(lambda: finished(0), "the private seed did not finish")
        require(first["state"] == "done" and reply(first, 0) == marker,
                "the private worker failed to commit the seed marker")
        if healthy:
            transcript_identity, original, seed_events = owned_transcript(transcript_path(first), first["session"])
            committed_marker(seed_events, marker)
        else:
            original = transcript(first)
        first_offset = Path(first["log"]).stat().st_size
        require(marker.encode() in original and not hos["shared_active"]("gpu"),
                "the original native transcript or registration was not settled")

        if healthy:
            require(attest() == old, "the installed model owner changed after the seed turn")
            first_posts = request_ids(old_invocation, 1)
            run(*launcher, "steer", name, recall_marker_prompt())
            recall_active = await_evidence(lambda: in_flight(1, first["session"]),
                                           "the healthy Pi recall never occupied the native slot")
            final = await_evidence(lambda: finished(1), "the healthy Pi recall did not finish")
            after = sample()
            require(final["state"] == "done" and final["session"] == first["session"]
                    and final["pi_job_id"] == first["pi_job_id"] and final["pi_terminal"] != first["pi_terminal"]
                    and reply(final, first_offset) == marker
                    and not run("git", "-C", checkout, "status", "--porcelain")
                    and not hos["shared_active"]("gpu") and native("server", "status")["core"]["id"] == core
                    and hos["lease_status"](checkout_lock) == "free"
                    and (after["active"], after["pending"], after["processing"]) == (0, 0, 0)
                    and attest() == old, "healthy Pi sharing did not preserve the exact session, owner and cleanup")
            final_identity, recalled, _ = owned_transcript(transcript_path(final), final["session"])
            require(final_identity == transcript_identity and len(recalled) > len(original) and recalled.startswith(original),
                    "healthy Pi recall did not append to the exact committed transcript")
            committed_marker(recalled[len(original):], marker)
            posts = request_ids(old_invocation, 2)
            require(posts[:1] == first_posts and len(set(posts)) == 2, "healthy Pi request identities changed")
            return {"scope": "healthy installed shared Pi", "same_gateway_lease": True,
                    "operator_default_selected": operator_default,
                    "native_session": first["session"], "request_ids": posts, "gpu_container_id": old["gufo"][0],
                    "seed_transcript_sha256": hashlib.sha256(original).hexdigest(), "exact_marker_recalled": True,
                    "native_slot_observed_on_both_turns": True, "queue_drained": True,
                    "minimum_available_gib": round(min(row["memory"] for row in (before, seed_active, recall_active, after)), 3)}

        run(*launcher, "steer", name,
            "Write at least 500 words about mountains. Start now, and do not use tools.")

        def fault_target():
            return in_flight(1, first["session"])

        await_evidence(fault_target, "the private shared turn never reached the old native slot")
        old_posts = request_ids(old_invocation, 2)
        pinned_process_loss(old, attest, fault_target, hos, old_posts)
        interrupted = await_evidence(lambda: finished(1), "the interrupted private worker did not settle")
        require(interrupted["state"] == "failed" and interrupted["session"] == first["session"]
                and terminal(interrupted)["exit_code"] != 0
                and transcript(interrupted).startswith(original)
                and reply(interrupted, first_offset) != marker,
                "the interruption was promoted to a successful turn or replaced the native session")
        require(request_ids(old_invocation, 2) == old_posts, "the faulted invocation received a retry")

        def drained():
            keep_owner()
            if status()["active"] or hos["shared_active"]("gpu"):
                return False
            try:
                hos["assert_off"]("gpu")
            except RuntimeError:
                return False
            return True

        await_evidence(drained, "the installed lane did not drain before replacement", timeout=30)
        previous_offset = Path(interrupted["log"]).stat().st_size
        fresh_invocation = demand_replacement()
        fresh = attest()
        require(fresh["lease"] == old["lease"] and fresh["unit"][0] == fresh_invocation != old_invocation
                and fresh["gufo"][0] != old["gufo"][0], "the gateway did not replace Gufo under its original lease")
        request_ids(fresh_invocation, 0)
        run(*launcher, "steer", name, "Return the verification key from the original seed. Return only that key.")
        final = await_evidence(lambda: finished(2), "the explicitly resumed private worker did not finish")
        require(final["state"] == "done" and final["session"] == first["session"]
                and final["pi_job_id"] == first["pi_job_id"] and final["pi_terminal"] != interrupted["pi_terminal"]
                and transcript(final).startswith(original) and reply(final, previous_offset) == marker
                and not run("git", "-C", checkout, "status", "--porcelain")
                and not hos["shared_active"]("gpu") and native("server", "status")["core"]["id"] == core,
                "the replacement did not recover the exact committed Pi seed without edits")
        new_posts = request_ids(fresh_invocation, 1)
        return {"old_invocation": old_invocation, "replacement_invocation": fresh_invocation,
                "old_request_ids": old_posts, "replacement_request_ids": new_posts,
                "same_gateway_lease": True, "interrupted_turn_failed": True,
                "native_session": first["session"], "seed_transcript_sha256": hashlib.sha256(original).hexdigest(),
                "exact_marker_recalled": True, "scope": "owned Gufo process loss"}
