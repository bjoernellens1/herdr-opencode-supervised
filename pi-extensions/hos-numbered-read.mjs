// Opt in with `pi --extension /absolute/path/to/hos-numbered-read.mjs`.
export default function numberedRead(pi) {
  pi.on("tool_result", (event) => {
    if (event.toolName !== "read" || event.isError || event.content.length !== 1) return;
    const [block] = event.content;
    if (block.type !== "text" || typeof event.structuredContent !== "string") return;
    const raw = block.text;
    if (raw !== event.structuredContent || !raw || /[\0\uFFFD]/.test(raw) || raw.startsWith("Read image file [")) return;

    // Match Pi 1.10.0's 1-based selection. Leave its unusual fractional and negative-limit slices alone.
    const { offset = 1, limit } = event.input;
    if (!Number.isSafeInteger(offset) || (limit !== undefined && (!Number.isSafeInteger(limit) || limit < 1))) return;
    const start = Math.max(1, offset);
    const truncation = event.details?.truncation;
    if (truncation?.firstLineExceedsLimit) return;

    let body = raw;
    let footer = "";
    if (truncation?.truncated) {
      body = truncation.content;
      if (!raw.startsWith(`${body}\n\n[Showing lines `)) return;
      footer = raw.slice(body.length);
    } else if (limit !== undefined) {
      const notice = /\n\n\[\d+ more lines in file\. Use offset=(\d+) to continue\.\]$/.exec(raw);
      if (notice && Number(notice[1]) === start + limit && raw.slice(0, notice.index).split("\n").length === limit) {
        body = raw.slice(0, notice.index);
        footer = notice[0];
      }
    }

    const lines = body.split("\n");
    const finalNewline = !footer && body.endsWith("\n");
    if (finalNewline) lines.pop();
    const text = lines.map((line, index) => `${start + index}: ${line}`).join("\n")
      + (finalNewline ? "\n" : "") + footer;
    return { content: [{ ...block, text }], structuredContent: event.structuredContent };
  });
}
