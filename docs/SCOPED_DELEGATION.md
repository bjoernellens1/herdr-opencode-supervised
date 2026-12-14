# Project-scoped HOS delegation

For a named managed project, the MCP adapter exposes `hos_spawn`, `hos_cancel` and `hos_send` through the F7 action ledger.
It also keeps the project's durable inbox, handover reader, acknowledgement and claim tools for cloud supervisors.
The named-project interface omits commands that would address a worker by a global Herdr name.
An unmanaged adapter and the legacy default-project interface keep their previous behavior.

For a Pi assignment that edits files, give the worker one change, the relevant source
ranges and a targeted acceptance check. HOS limits discovery output between successful
edits so a burst of reads leaves room for implementation. If the worker runs out of
inspection budget, it can make the next approved edit or report the evidence it still
needs. When the provider stops generation at its limit, HOS records a failed turn
with `output_limit` in the assignment.

## Cancel an approved worker

Pass `action_id` for the newly approved cancellation and `spawn_action_id` for the worker's
existing applied spawn. The ledger reference supplies the exact Herdr core and address.
The adapter checks that core, the native terminal's address and checkout, and the original
project, spawn and worktree labels. A current holder can approve cancellation of a worker
spawned by an earlier owner generation of the same project.

Approve `--kind cancel` with `--target terminal:<reference>`. The payload digest is SHA-256
of the UTF-8 encoding of compact JSON with sorted keys and the two fields `reference`
and `spawn_action_id`. Obtain the reference from `action-status SPAWN_ID` in the same project.
For example, the following prints the digest for the inspected values.

```bash
python3 - "$spawn_action_id" "$reference" <<'PY'
import hashlib
import json
import sys

payload = {"spawn_action_id": sys.argv[1], "reference": sys.argv[2]}
print(hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
PY
```

Only a newly granted cancellation can call `hc kill`. A matching finished terminal already
satisfies the cancellation. A lost kill response or an unverified exit leaves a durable
uncertain action. Use `action-status` and verify the same terminal before recording an outcome.
Retries never send another kill. The worker's normal HOS cleanup releases its own resources.

## Send an approved message

`hos_send` takes a new `action_id`, the worker's applied `spawn_action_id`, and the exact
`text`. It uses the same native identity checks as cancellation and requires the recorded
terminal to be live and running an interactive HOS worker template. Headless shared workers
use their original approved assignment and can be cancelled through the managed interface.

Approve `--kind send` with `--target terminal:<reference>`, using the original applied spawn
reference. Compute the payload digest from the exact message bytes to preserve whitespace
and UTF-8 characters during approval.

```bash
python3 - "$spawn_action_id" "$reference" reviewed-message.txt <<'PY'
import hashlib
import json
from pathlib import Path
import sys

message = Path(sys.argv[3]).read_bytes()
message.decode("utf-8")
payload = {"spawn_action_id": sys.argv[1], "reference": sys.argv[2],
           "message_sha256": hashlib.sha256(message).hexdigest()}
print(hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
PY
```

An acknowledged submission records `reference=<core>:<address>:turn:<N>` and returns
`delivery.submitted=true`. The turn number is Herdr's value when it accepted the input.
Check the worker's native activity or transcript separately for evidence of processing.
The action ledger stores the approved digest and receipt without the message body.

A timeout or malformed response leaves the send uncertain and blocks replay. Reconcile
using the original core, address and the exact message digest against native evidence.
An idle worker or a missing response does not establish that the message was never
submitted. Record a resolved outcome only when the evidence establishes it. A resolved
action can carry a native transcript reference when no Herdr turn number is available.

## Spawn a worker

A trusted operator sets `HOS_SUPERVISOR_PROJECT`, `HOS_SUPERVISOR_ID`, `HOS_MCP_PROJECT_ROOT` and
`HOS_MCP_DELEGATION_WORKTREE` when registering the MCP adapter. The project root and the distinct
linked worker checkout must both be Git roots and share a Git common directory. A managed local
supervisor uses its verified native terminal checkout as the project root and requires its
original activation ID, terminal and explicit generation. Set `HOS_MCP_DELEGATION_WORKTREE`
on the `hos-activate` invocation to opt into delegation for a distinct, registered linked
worktree. The launcher validates and records the canonical path in the attested Herdr
command. The default launch clears any inherited scope. The managed child verifies the
reserved generation, the exclusive MCP tool namespace and the effective role permissions
before it opens the scoped overlay. Approval for each exact action remains in the HOS ledger.

The [OpenCode V2 permission fixture](bench/OPENCODE_SCOPED_TOOLS.md) checks the four
direct actions, approval denials and stale generations. The scoped private activation fixture
checks the actual launcher, native readiness and recorded checkout identity.

Cloud-originated spawn uses the ordinary interactive worker template and its accelerator admission.
GPU workers under the activated local supervisor use the shared path described below.

`hos_spawn` takes `action_id`, `role`, `name`, `task` and the full `expected_head`. The request cannot
specify a working directory; the adapter uses the operator-configured worktree. The operator
approves the exact request against the current holder generation. The following example computes
the target and payload digest for an operator-reviewed `request.json` containing the MCP arguments.

```bash
python3 - request.json <<'PY'
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

request = json.loads(Path(sys.argv[1]).read_text())
action_id = request.pop("action_id")
worktree = Path(os.environ["HOS_MCP_DELEGATION_WORKTREE"]).resolve(strict=True)
git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
common_dir = subprocess.check_output(
    ["git", "-C", str(worktree), "rev-parse", "--path-format=absolute", "--git-common-dir"], env=git_env, text=True,
).strip()
hc = os.environ.get("HOS_HC") or "hc"
core = json.loads(subprocess.check_output([hc, "server", "status", "--json"], text=True))["core"]["id"]
target = f"worktree:{core}:{hashlib.sha256(os.fsencode(worktree)).hexdigest()}"
request.update(cwd=str(worktree), git_common_dir=str(Path(common_dir).resolve(strict=True)),
               expected_head=request["expected_head"].lower())
# Set HOS_MCP_LOCAL_SUPERVISOR=1 here when approving a GPU worker for the
# active GPU local supervisor. For an NPU supervisor, leave it unset.
if os.environ.get("HOS_MCP_LOCAL_SUPERVISOR") == "1" and request["role"] in {"implementer", "tester", "reviewer"}:
    request["mode"] = "shared-gpu-q8"
digest = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
controller = Path.home() / ".local/lib/herdr-opencode-supervised/hos-supervisor"
subprocess.run([
    str(controller), "--project", os.environ["HOS_SUPERVISOR_PROJECT"], "action-approve", action_id,
    "--holder", os.environ["HOS_SUPERVISOR_ID"], "--generation", os.environ["HOS_SUPERVISOR_GEN"],
    "--kind", "spawn", "--target", target, "--payload-sha256", digest,
], check=True)
PY
```

Only a single grant from the ledger reaches native `hc run`. The adapter verifies the created
terminal through its address and checks its checkout and labels. It persists the core ID and
the terminal address for an applied result. A lost or contradictory native reply leaves the
action uncertain. Inspect `action-status` and reconcile against the original core, the
`hos-project`, `hos-action` and `hos-worktree` labels and the exact native terminal details.
Confirm the original dispatch has quiesced before recording absence. Reconciliation never
starts another worker. Native shell actions remain outside the ledger.

A GPU local supervisor reserves the GPU agent slot even while idle. Its approved GPU worker
uses the native HOS shared-worker entry point. The worker verifies the exact ledger request,
activation and Herdr process identity, then checks the linked checkout and full Git HEAD
under its HOS worktree lock. A cold managed gateway can warm its own lease. The worker checks
the gateway's ownership and Gufo's Q8 weights, context and slot count before and after shared
registration. It holds no GPU agent slot or accelerator lease. An experiment reservation or
an unverified model owner blocks the worker. Registration and cleanup follow normal HOS
shared-worker memory admission and leave the model's lifecycle with the gateway.
