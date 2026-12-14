import { createConnection } from "node:net";
import { isAbsolute } from "node:path";

const knownTools = new Set(["hos_handover", "hos_rebind", "hos_spawn", "hos_cancel", "hos_send", "hos_worker_result"]);
const maxReply = 512 * 1024;
const unavailable = "HOS bridge unavailable. Check the exact action receipt before retrying.";

function request(path, row, timeout, signal) {
  signal?.throwIfAborted();
  return new Promise((resolve, reject) => {
    const socket = createConnection(path);
    const chunks = [];
    let bytes = 0;
    const abort = () => socket.destroy(new Error(unavailable));
    const timer = setTimeout(abort, timeout);
    signal?.addEventListener("abort", abort, { once: true });
    socket.once("connect", () => socket.end(JSON.stringify(row) + "\n"));
    socket.on("data", (chunk) => {
      bytes += chunk.length;
      if (bytes > maxReply) abort();
      else chunks.push(chunk);
    });
    socket.once("error", () => reject(new Error(unavailable)));
    socket.once("end", () => {
      try {
        const reply = Buffer.concat(chunks).toString("utf8");
        if (!reply.endsWith("\n") || reply.indexOf("\n") !== reply.length - 1) throw new Error();
        resolve(JSON.parse(reply));
      } catch {
        reject(new Error(unavailable));
      }
    });
    socket.once("close", () => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
      reject(new Error(unavailable));
    });
  });
}

export default async function supervisorBridge(pi) {
  const path = process.env.HOS_PI_SUPERVISOR_BRIDGE;
  if (!path || !isAbsolute(path)) throw new Error(unavailable);
  const { tools } = await request(path, { method: "tools/list" }, 3500);
  if (!Array.isArray(tools) || tools.length < 2 || tools.length > knownTools.size
      || new Set(tools.map((tool) => tool.name)).size !== tools.length
      || !tools.some((tool) => tool.name === "hos_handover") || !tools.some((tool) => tool.name === "hos_rebind")
      || tools.some((tool) => !knownTools.has(tool.name) || typeof tool.description !== "string"
        || tool.parameters?.type !== "object" || tool.parameters.additionalProperties !== false)) {
    throw new Error(unavailable);
  }
  for (const { name, description, parameters } of tools) {
    pi.registerTool({
      name, label: name, description, parameters,
      async execute(_id, args, signal) {
        const reply = await request(path, { method: "tools/call", name, arguments: args }, 120_000, signal);
        if (typeof reply.text !== "string") {
          throw new Error(typeof reply.error === "string" ? reply.error : unavailable);
        }
        return { content: [{ type: "text", text: reply.text }], details: {} };
      },
    });
  }
  pi.registerCommand("hos-bridge-ready", {
    description: "The pinned HOS bridge loaded its scoped tools.",
    async handler() {},
  });
}
