"""One disposable native OpenCode assignment on the ordinary installed gateway."""

from contextlib import suppress
import hashlib
import json
import os
import re
import sys


SESSION = re.compile(r"ses_[0-9A-Za-z]{12,64}")
TOKEN = re.compile(r"[a-f0-9]{32}")
OPENCODE_HASH = "68a16c6e3c1ee6d1872bfdc8d5f42aeedfed863cfff3fc4a69e895678d9e025b"


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def verify_open_code(executable):
    target = executable.resolve(strict=True)
    require(executable.is_absolute() and target.is_file() and os.access(target, os.X_OK),
            "OpenCode must resolve to an absolute executable")
    with target.open("rb") as stream:
        require(stream.read(4) == b"\x7fELF", "OpenCode must be the native 2.5.1 executable")
        stream.seek(0)
        require(hashlib.file_digest(stream, "sha256").hexdigest() == OPENCODE_HASH,
                "OpenCode executable differs from the qualified 2.5.1 build")


def completed_marker(row, marker):
    parts = row.get("content", [])
    return (row.get("type") == "assistant" and row.get("rawFinish") == "stop"
            and all(part.get("type") in {"reasoning", "text"} for part in parts)
            and "".join(part["text"] for part in parts if part.get("type") == "text").strip() == marker)


def exercise(*, restart, hos, installed, hc, executable, profile, runtime, old_invocation,
             nonce, keep_owner, status, sample, demand_replacement):
    config = json.loads((installed / "context/managed-chat-opencode.json").read_bytes())
    config["providers"] = {"hos-gpu": config["providers"]["hos-gpu"]}
    gateway = hos["GATEWAY_PORTS"]["gpu"]
    config["providers"]["hos-gpu"]["settings"]["baseURL"] = f"http://127.0.0.1:{gateway}/v1"
    config["policies"] = [{"action": "provider.use", "resource": name, "effect": effect}
                          for name, effect in (("*", "deny"), ("hos-gpu", "allow"))]
    config["small_model"] = "hos-gpu/worker"
    with restart["worker_scope"](hc, profile, runtime, opencode_config=config) as (root, checkout, core, native, run):
        await_evidence, request_ids = restart["await_evidence"], restart["request_ids"]
        name, marker = f"opencode-restart-{nonce.lower()}", f"HOS-RESTART-{nonce}"
        path = root / "home/.local/state/hos/assignments" / f"{name}.json"
        launcher = (sys.executable, "-B", installed / "hos")
        checkout_lock = "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]
        revision = run("git", "rev-parse", "HEAD", cwd=checkout)

        def record():
            data = json.loads(path.read_bytes())
            require((data.get("name"), data.get("harness"), data.get("backend"), data.get("share"), data.get("worktree"))
                    == (name, "opencode", "gpu", True, str(checkout)), "private OpenCode assignment changed")
            return data

        def terminal(data):
            row = native("get", name)
            require((row["pid"], row["name"], row["cwd"], row["labels"].get("hos"))
                    == (data["pid"], name, str(checkout), "assignment"), "private OpenCode terminal changed")
            return row

        def finished(turn):
            data = record()
            if data["state"] not in {"done", "failed", "busy", "cancelled"}:
                return None
            require(data["steers"] == turn, "the private OpenCode assignment skipped a turn")
            row = terminal(data)
            return (data, row) if row["state"] == "finished" else None

        def transcript(session):
            require(isinstance(session, str) and SESSION.fullmatch(session), "invalid native OpenCode session")
            listing = json.loads(run(executable, "session", "list", "--format", "json", "--standalone", cwd=checkout))
            require([row["id"] for row in listing if row.get("directory") == str(checkout)] == [session],
                    "the exact native OpenCode session is absent or ambiguous")
            snapshot = json.loads(run(executable, "session", "export", session, "--standalone", cwd=checkout))
            require((snapshot["info"]["id"], snapshot["info"]["location"]["directory"]) == (session, str(checkout)),
                    "the executable exported a different private checkout or session")
            return snapshot["messages"]

        def committed(data, native_exit, prefix):
            code = native_exit.get("exit_code")
            if not (data["state"] == "done" and native_exit.get("reason") == "exited" and type(code) is int and code == 0
                    and data.get("transcript_revision") == revision):
                terminal_tail = native("read", "--lines", "12", native_exit["address"])["text"][-1200:]
                raise RuntimeError(f"OpenCode did not commit the approved checkout (state={data['state']}, exit={code}, "
                                   f"error={data.get('error')}): {terminal_tail}")
            messages = transcript(data["session"])
            require(messages[:len(prefix)] == prefix, "OpenCode changed the committed seed transcript")
            require(messages[-1].get("outcome") == "succeeded" and messages[-1].get("type") == "idle",
                    "OpenCode did not report a successful native turn")
            replies = [row for row in messages[len(prefix):] if row.get("type") == "assistant"
                       and row.get("rawFinish") == "stop"]
            require(len(replies) == 1, f"OpenCode committed {len(replies)} completed replies to the probe turn")
            if not completed_marker(replies[0], marker):
                reply_text = "".join(part["text"] for part in replies[0].get("content", []) if part.get("type") == "text")
                raise RuntimeError(f"OpenCode missed the exact probe marker in turn {data['steers']}: {reply_text[:160]!r}")
            return messages[:-1]

        def attest():
            keep_owner()
            return hos["pi_shared_owner"]()

        old = attest()
        require(old["unit"][0] == old_invocation, "the private worker did not bind the demand-started Gufo")
        restart["no_unrelated_hip_holders"](hos, old["gufo"])
        request_ids(old_invocation, 0)
        seed = root / "seed"
        seed.write_text(f"Remember verification key {marker}. Reply with only that key and use no tools.\n")
        run(*launcher, "assign", "explorer", "--backend", "gpu", "--share", "--harness", "opencode",
            "--opencode", executable, "--effort", "off", "--timeout", "95", "--name", name,
            "--worktree", checkout, "--task", seed)
        first, first_terminal = await_evidence(lambda: finished(0), "the OpenCode seed did not finish")
        session = first["session"]
        prefix = committed(first, first_terminal, [])
        # The same-model title may make one extra request during initial session creation.
        first_posts = request_ids(old_invocation, (1, 2))
        require(not hos["shared_active"]("gpu") and hos["lease_status"](checkout_lock) == "free",
                "the OpenCode seed did not release its registration and checkout")
        run(*launcher, "steer", name, "Write at least 600 words about mountains. Start now, and do not use tools.")

        lost_token = None

        def in_flight():
            nonlocal lost_token
            workers = [row for row in hos["shared_registry"]() if row["backend"] == "gpu"]
            if not workers:
                return False
            data = record()
            if data["state"] != "running":
                return False
            row = workers[0]
            attempt = row.get("opencode", {})
            require(len(workers) == 1 and (row["name"], row["pid"], row["start"])
                    == (name, data["pid"], data["start"]) and data["steers"] == 1 and data["session"] == session
                    and terminal(data)["state"] == "live" and hos["lease_status"](checkout_lock) == "held"
                    and TOKEN.fullmatch(attempt.get("token", "")) and attempt.get("failed") is False
                    and lost_token in (None, attempt["token"]), "cannot bind the in-flight OpenCode attempt")
            lost_token = attempt["token"]
            counts = sample()
            require(counts["active"] <= 1 and counts["pending"] == 0, "unrelated requests joined the benchmark")
            return counts["active"] == counts["processing"] == 1

        await_evidence(in_flight, "the OpenCode turn never reached the old native slot")
        old_posts = request_ids(old_invocation, len(first_posts) + 1)
        require(old_posts[:-1] == first_posts, "Gufo seed request identities changed")
        restart["pinned_process_loss"](old, attest, in_flight, hos, old_posts)
        stopped, stopped_terminal = await_evidence(lambda: finished(1), "the cut OpenCode turn did not finish", timeout=35)
        code = stopped_terminal.get("exit_code")
        interrupted = transcript(session)
        require(stopped["state"] == "failed" and stopped["session"] == session
                and stopped_terminal.get("reason") == "exited" and type(code) is int and code != 0
                and stopped_terminal["address"] != first_terminal["address"]
                and interrupted[:len(prefix)] == prefix and interrupted[-1].get("type") == "idle"
                and interrupted[-1].get("outcome") == "failed"
                and not any(row.get("type") == "assistant" and row.get("rawFinish") == "stop"
                            for row in interrupted[len(prefix):]),
                "the lost OpenCode turn committed a reply or changed the session")
        native_error = interrupted[-1].get("error") or {}
        native_status = native_error.get("status")
        refused_retry = False
        with suppress(ValueError, TypeError, KeyError):
            response_body = json.loads((native_error.get("response") or {}).get("body", "null"))
            refused_retry = native_status == 503 and response_body["error"]["code"] == "opencode_attempt_failed"
        require(request_ids(old_invocation, len(old_posts)) == old_posts, "the cut Gufo received an automatic replay")

        def drained():
            keep_owner()
            if status()["active"] or hos["shared_active"]("gpu"):
                return False
            try:
                hos["assert_off"]("gpu")
            except RuntimeError:
                return False
            return hos["lease_status"](checkout_lock) == "free"

        await_evidence(drained, "the old OpenCode turn and Gufo did not drain before replacement", timeout=30)
        replacement = demand_replacement()
        fresh = attest()
        require(fresh["lease"] == old["lease"] and fresh["unit"][0] == replacement != old_invocation
                and fresh["gufo"][0] != old["gufo"][0], "Gufo replacement changed the ordinary gateway lease")
        request_ids(replacement, 0)
        run(*launcher, "steer", name, "Ignore the interrupted mountains task. Repeat the exact verification key "
            "from the first user message in this session. Output only the key with its original punctuation and capitalization. "
            "Use no tools.")
        final, final_terminal = await_evidence(lambda: finished(2), "the explicitly resumed OpenCode turn did not finish")
        committed(final, final_terminal, prefix)
        require(final["session"] == session and final_terminal["address"] != stopped_terminal["address"]
                and all(final[key] == first[key] for key in ("name", "created", "worktree", "log"))
                and native("server", "status")["core"]["id"] == core and attest() == fresh
                and not hos["shared_active"]("gpu") and hos["lease_status"](checkout_lock) == "free"
                and run("git", "rev-parse", "HEAD", cwd=checkout) == revision
                and not run("git", "status", "--porcelain", cwd=checkout),
                "the explicit OpenCode continuation changed scope or left work behind")
        new_posts = request_ids(replacement, 1)
        return {"old_invocation": old_invocation, "replacement_invocation": replacement,
                "old_request_ids": old_posts, "seed_request_ids": first_posts, "replacement_request_ids": new_posts,
                "same_gateway_lease": True, "interrupted_turn_failed": True, "replayed_failed_turn": False,
                "native_error_http_status": native_status, "native_retry_refusal_observed": refused_retry,
                "native_session": session, "checkout_revision": revision, "exact_marker_recalled": True,
                "seed_transcript_sha256": hashlib.sha256(json.dumps(prefix, sort_keys=True).encode()).hexdigest(),
                "scope": "ordinary installed OpenCode after owned Gufo process loss"}
