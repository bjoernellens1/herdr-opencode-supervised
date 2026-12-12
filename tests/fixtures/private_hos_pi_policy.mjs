import { realpathSync, statSync } from "node:fs";
import { isAbsolute, relative, resolve, sep } from "node:path";

export default function policy(pi) {
  pi.on("tool_call", (event, context) => {
    if (!["read", "edit"].includes(event.toolName)) {
      return { block: true, reason: "Tool outside fixture policy" };
    }
    try {
      const root = realpathSync(context.cwd);
      const target = realpathSync(resolve(root, event.input.path));
      const local = relative(root, target);
      if (local && local !== ".." && !local.startsWith(`..${sep}`) && !isAbsolute(local) && statSync(target).isFile()) {
        return;
      }
    } catch {
      // The fixture grants access to existing, canonical regular worktree paths only.
    }
    return { block: true, reason: "Path outside fixture worktree" };
  });
}
