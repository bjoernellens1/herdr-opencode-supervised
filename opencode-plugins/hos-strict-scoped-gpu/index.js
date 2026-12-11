import { realpathSync, statSync } from "node:fs";
import { isAbsolute } from "node:path";
import { Plugin } from "@opencode/plugin";

// Only the trusted standalone HOS launcher should provide this snapshot.
// This hook describes tool grammar. HOS MCP still authorizes each effect.
const MANIFEST = "HOS_OPENCODE_STRICT_SCOPED_MANIFEST";
const ENDPOINT = "http://127.0.0.1:18090/v1/chat/completions";
const ROLE = "hos-local-supervisor";
const FIELDS = {
  "hos-scope_hos_spawn": ["action_id", "expected_head", "name", "role", "task"],
  "hos-scope_hos_send": ["action_id", "spawn_action_id", "text"],
  "hos-scope_hos_cancel": ["action_id", "spawn_action_id"],
  "hos-scope_hos_rebind": ["generation"],
};

function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]));
  }
  return value;
}

function same(left, right) {
  return JSON.stringify(canonical(left)) === JSON.stringify(canonical(right));
}

function canonicalDirectory(path) {
  return typeof path === "string" && isAbsolute(path) && realpathSync(path) === path && statSync(path).isDirectory();
}

function scopedManifest(location) {
  const raw = process.env[MANIFEST];
  if (!raw || raw.length > 16384 || process.env.HOS_MCP_LOCAL_SUPERVISOR !== "1"
      || process.env.HOS_MCP_HANDOVER_ONLY === "1") return;
  try {
    const manifest = JSON.parse(raw);
    const pins = {
      project: process.env.HOS_SUPERVISOR_PROJECT,
      holder: process.env.HOS_SUPERVISOR_ID,
      generation: process.env.HOS_SUPERVISOR_GEN,
      activation: process.env.HOS_SUPERVISOR_ACTIVATION_ID,
      terminal: process.env.HC_TERMINAL_ID,
      policy: process.env.HOS_SUPERVISOR_POLICY,
      supervisorWorktree: location,
      workerWorktree: process.env.HOS_MCP_DELEGATION_WORKTREE,
    };
    if (manifest.version !== 1 || !same(manifest.pins, pins)
        || !/^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$/.test(pins.project ?? "") || pins.project === "default"
        || !/^local(?:[-:][a-zA-Z0-9][a-zA-Z0-9._:-]*)?$/.test(pins.holder ?? "")
        || !/^[1-9][0-9]{0,18}$/.test(pins.generation ?? "")
        || !/^[a-f0-9]{32}$/.test(pins.activation ?? "") || !/^t[0-9a-z]+$/.test(pins.terminal ?? "")
        || !["auto-failover", "local-first", "local-only"].includes(pins.policy)
        || !canonicalDirectory(pins.supervisorWorktree) || !canonicalDirectory(pins.workerWorktree)
        || pins.supervisorWorktree === pins.workerWorktree
        || !same(Object.keys(manifest.schemas).sort(), Object.keys(FIELDS).sort())) return;
    for (const [name, fields] of Object.entries(FIELDS)) {
      const schema = manifest.schemas[name];
      if (schema.type !== "object" || !same(Object.keys(schema.properties).sort(), fields)
          || !same([...schema.required].sort(), fields) || !Object.keys(schema).every(
            key => ["type", "properties", "required", "additionalProperties"].includes(key))
          || (schema.additionalProperties !== undefined && schema.additionalProperties !== false)
          || fields.some(field => schema.properties[field].type !== (field === "generation" ? "integer" : "string"))) return;
    }
    return manifest;
  } catch {
    return;
  }
}

export default Plugin.define({
  id: "hos.strict-scoped-gpu",
  async setup(ctx) {
    const manifest = scopedManifest(ctx.location?.directory);
    if (!manifest) return;
    await ctx.session.hook("http.request", async event => {
      if (event.kind !== "primary" || event.agent !== ROLE || event.request.method !== "POST"
          || event.request.url !== ENDPOINT) return;
      const session = await ctx.session.get({ sessionID: event.sessionID });
      if (session.location?.directory !== manifest.pins.supervisorWorktree) return;
      const body = await event.request.clone().json();
      if (body.model !== "hos-qwen4" || body.stream !== true || !Array.isArray(body.tools)) return;
      const seen = new Set();
      for (const tool of body.tools) {
        const fn = tool.function;
        if (!fn || !Object.hasOwn(manifest.schemas, fn.name)) continue;
        if (tool.type !== "function" || seen.has(fn.name) || !same(fn.parameters, manifest.schemas[fn.name])) {
          throw new Error("HOS strict tool schema differs from the trusted launch manifest");
        }
        seen.add(fn.name);
      }
      if (seen.size !== Object.keys(FIELDS).length) {
        throw new Error("HOS strict tool declarations are incomplete");
      }
      for (const tool of body.tools) {
        const fn = tool.function;
        if (!fn || !seen.has(fn.name)) continue;
        fn.strict = true;
        fn.parameters = { ...fn.parameters, additionalProperties: false };
      }
      const headers = new Headers(event.request.headers);
      headers.delete("content-length");
      event.request = new Request(event.request, { headers, body: JSON.stringify(body) });
    }, { providerID: "hos-gpu" });
  },
});
