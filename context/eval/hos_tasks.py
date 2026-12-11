"""Frozen read-only HOS evaluation prompts and private source-based answer keys."""

REVISION = "d285212c553599b200cca0bb6de7a0ed48f1336d"
REPOSITORY = "https://github.com/bjoernellens1/herdr-opencode-supervised.git"
HOS = "scripts/hos"
GATEWAY = "scripts/hos-gateway"
CONTROLLER = "scripts/hos-supervisor"
CONTEXT = "scripts/hos-context"
MCP = "scripts/hos-mcp"
GPU = "scripts/gpu-server"
LAUNCHER = "scripts/hos-activate"

# Each claim is keyed by the name requested in the prompt. Values, paths and source anchors are scored independently.
TASKS = (
    ("navigation-vision", "navigation",
     "Find the loaded GPU vision capability check. Return the function name as check and its HTTP path as endpoint.", {
         "check": ("gpu_vision_loaded", HOS, "def gpu_vision_loaded(env):"),
         "endpoint": ("/props", HOS, 'conn.request("GET", "/props")'),
     }),
    ("navigation-observer-slot", "navigation",
     "Locate the NPU observer admission function. Return its name as admission and the existing lease key as slot.", {
         "admission": ("reserve_observer", GATEWAY, "def reserve_observer(self, stack, model_id):"),
         "slot": ("agent-npu", GATEWAY, 'self.hos.acquire(stack, ["agent-npu"])'),
     }),
    ("navigation-cache-telemetry", "navigation",
     "Trace response usage extraction. Return the parser function name as parser and Gufo's native timings cache-hit field as native_cache_field.", {
         "parser": ("extract_usage", GATEWAY, "def extract_usage(body, strict=False):"),
         "native_cache_field": ("cache_n", GATEWAY, 'hits = timings.get("cache_n")'),
     }),
    ("navigation-graft-registration", "navigation",
     "Find the OpenCode V2 Graft registration builder. Return the function name as builder and its MCP registration key as server.", {
         "builder": ("graft_wiring", CONTEXT, "def graft_wiring(config, executable):"),
         "server": ("hos-graft", CONTEXT, 'name = "hos-graft"'),
     }),
    ("navigation-action-reservation", "navigation",
     "Find the controller function that approves or reserves a managed action. Return its name as handler and the event emitted for a newly granted reservation as journal_event.", {
         "handler": ("action_authorization", CONTROLLER, "def action_authorization(args, reserve):"),
         "journal_event": ("action_reserved", CONTROLLER, 'journal(db, args.project, "action_reserved"'),
     }),
    ("triage-warm-preemption", "triage",
     "A disposable GPU owner is warm, holds the lease and has its model listening. An experiment preemption flag is already set before the next request. Return whether the gateway may use passthrough as passthrough (boolean), and the exact refusal message as reason.", {
         "passthrough": (False, GATEWAY, "if hos.preempt_requested(self.backend):"),
         "reason": ("accelerator reserved for an experiment", GATEWAY, 'raise Unavailable("accelerator reserved for an experiment")'),
     }),
    ("triage-disappeared-owner", "triage",
     "The gateway has no lease of its own, can no longer verify a passthrough owner, and still counts one passthrough request. Return the refusal message as reason and the suggested retry interval in seconds as retry_seconds.", {
         "reason": ("waiting for requests from the previous model owner", GATEWAY, 'raise Unavailable("waiting for requests from the previous model owner", retry=5)'),
         "retry_seconds": (5, GATEWAY, 'raise Unavailable("waiting for requests from the previous model owner", retry=5)'),
     }),
    ("triage-watchdog-before-headers", "triage",
     "The only parsed stream delta so far contains the assistant role and no other data. A gateway watchdog separately triggers before any response headers are sent. Return whether the role-only delta renews progress as progress (boolean) and the pre-header HTTP status as status.", {
         "progress": (False, GATEWAY, "Role-only deltas, usage/timing frames, error frames,"),
         "status": (504, GATEWAY, "return self.reply(504, payload"),
     }),
    ("triage-cache-fallback", "triage",
     "A synthetic reply has timings.cache_n=-1, usage.prompt_tokens=200, usage.completion_tokens=16, and usage.prompt_tokens_details.cached_tokens=120. Under strict extraction return the integer values as prompt_tokens and cached_tokens.", {
         "prompt_tokens": (200, GATEWAY, 'reported = {"prompt_tokens": usage.get("prompt_tokens"),'),
         "cached_tokens": (120, GATEWAY, 'hits = details.get("cached_tokens") if isinstance(details, dict) else None'),
     }),
    ("triage-observer-refusal", "triage",
     "A synthetic observer request has valid messages and the correct model but its pause marker exists. Return the HTTP status as status and the Retry-After value in seconds as retry_seconds.", {
         "status": (503, GATEWAY, 'return self.reply(503, {"error": {"message": str(exc)}}, [("Retry-After", str(exc.retry))])'),
         "retry_seconds": (60, GATEWAY, 'raise Unavailable("background memory observer paused", retry=60)'),
     }),
    ("review-scope-default", "review",
     "Review the default managed native launch for a core with a stale inherited delegation scope. Return the env option that clears it as unset_option and the name of the controlled variable as variable.", {
         "unset_option": ("-u", LAUNCHER, 'unset = ("-u", DELEGATION_SCOPE)'),
         "variable": ("HOS_MCP_DELEGATION_WORKTREE", LAUNCHER, 'DELEGATION_SCOPE = "HOS_MCP_DELEGATION_WORKTREE"'),
     }),
    ("review-spawn-source-pin", "review",
     "An approved worker revision differs from the current revision of its otherwise valid checkout. Return the request field naming the approved revision as revision_field and whether that checkout passes scope validation as allowed (boolean).",
     {
         "revision_field": ("expected_head", MCP, 'set(a) != {"action_id", "role", "name", "task", "expected_head"}'),
         "allowed": (False, MCP, 'raise ValueError("worker checkout does not match the approved full Git HEAD")'),
     }),
    ("review-duplicate-cancel", "review",
     "A new MCP process retries a scoped cancellation whose durable reservation already resolves as applied. Return the grant field it checks as grant_field and whether this retry enters the native delivery branch as redispatch (boolean).", {
         "grant_field": ("granted", MCP, 'if reservation.get("granted") is not True:'),
         "redispatch": (False, MCP, "return scoped_worker_result(row)"),
     }),
    ("review-vision-quantization", "review",
     "A developer proposes enabling vision on the supported Q4 profile. Return the quantization required when vision is on as required_profile and the projector filename enforced by the launcher as projector_filename.", {
         "required_profile": ("q8", HOS, 'raise ValueError("HOS_GPU_VISION=1 requires HOS_GPU_QUANTIZATION=q8")'),
         "projector_filename": ("mmproj-BF16.gguf", GPU, 'if [[ "${projector_rel##*/}" != mmproj-BF16.gguf ]]; then'),
     }),
    ("review-cache-namespace", "review",
     "Two otherwise identical GPU profiles use the same weights and cache budget but different context limits. Return whether they share the persistent cache namespace as same_namespace (boolean) and the cache directory path relative to $HOME excluding the namespace as cache_base.", {
         "same_namespace": (False, GPU, '"$speculative" "$context" "$sessions" "$think"'),
         "cache_base": (".cache/hos/gufo", GPU, 'cache="$HOME/.cache/hos/gufo/$namespace"'),
     }),
    ("transfer-unresolved-action", "transfer",
     "The cloud holder and generation match, exhaustion is fresh, and a compatible lane is ready. This episode has no prior activation, but an action's native delivery remains uncertain. Return the activation plan status as status and its machine-readable reason as reason.", {
         "status": ("queued", CONTROLLER, 'return {"status": "queued", "reason": "action_reconciliation_required"'),
         "reason": ("action_reconciliation_required", CONTROLLER, 'return {"status": "queued", "reason": "action_reconciliation_required"'),
     }),
    ("transfer-preactivation-recovery", "transfer",
     "An original cloud source reports a recovery that is recent and matches the exhaustion, but the recovery timestamp is earlier than the activation updated timestamp. Return whether it qualifies for quota-based handback as qualifies (boolean) and the activation field used as the lower time bound as activation_time_field.", {
         "qualifies": (False, CONTROLLER, 'raise Conflict("original cloud source has no matching fresh recovery linked to its exhaustion")'),
         "activation_time_field": ("updated", CONTROLLER, 'row["ts"] < activation["updated"]'),
     }),
    ("transfer-old-checkpoint", "transfer",
     "A synthetic handback request names checkpoint sequence 4 and its generation is current, but the most recent checkpoint for the same holder is sequence 5. Return whether checkpoint validation succeeds as checkpoint_valid (boolean) and the exact controller error message as reason.", {
         "checkpoint_valid": (False, CONTROLLER, "tuple(row) != (local_holder, args.generation, args.checkpoint_sequence)"),
         "reason": ("approved checkpoint does not match the current local generation and sequence", CONTROLLER,
                    'raise Conflict("approved checkpoint does not match the current local generation and sequence")'),
     }),
    ("transfer-claim-generation", "transfer",
     "A staged managed handback at generation 19 passes all claim checks. Return the new generation as generation (integer) and the owner's new state as state.", {
         "generation": (20, CONTROLLER, "generation = args.generation + 1"),
         "state": ("active", CONTROLLER, "SET holder=?, generation=?, state='active', pending_holder=NULL, updated=?"),
     }),
    ("transfer-memory-provenance", "transfer",
     "Two synthetic memory artifacts have correct digests. One matches all provenance except its valid Git revision predates the checkpoint. The other claims a different project with the same checkout basename. Return the artifact status for each as revision_mismatch and project_mismatch.", {
         "revision_mismatch": ("stale", CONTROLLER, 'return {"status": "stale"}'),
         "project_mismatch": ("conflicting", CONTROLLER, 'payload.get("project") != project'),
     }),
)
