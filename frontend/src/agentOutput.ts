// Agent output made readable. The engines print JSON event lines (opencode `run --format json`,
// Claude Code `stream-json`): each becomes one short line (what the agent said, the tool it ran
// and on what), or nothing when it is bookkeeping (a step started, a tool's result). Any other
// line stays as it is; an unknown JSON line is cut to a readable length.

type Json = Record<string, unknown>;

const MAX_UNKNOWN = 200;

function obj(value: unknown): Json {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Json) : {};
}

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function clip(text: string, max = MAX_UNKNOWN): string {
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/** What a tool call worked on: its command, path or pattern. */
function toolTarget(input: Json): string {
  for (const key of ["command", "filePath", "file_path", "path", "pattern", "url", "query"]) {
    const value = str(input[key]);
    if (value) return clip(value.split("\n")[0], 160);
  }
  return "";
}

function toolLine(name: string, input: Json, failed = false): string {
  const tool = name.toLowerCase();
  const target = toolTarget(input);
  const head = tool === "shell" || tool === "bash" ? `$ ${target}` : `${name} ${target}`.trim();
  return `▸ ${head}${failed ? "  (failed)" : ""}`;
}

/** One engine event: its readable line, `null` for bookkeeping, `undefined` when unknown. */
function engineEvent(event: Json): string | null | undefined {
  const type = str(event.type);
  const part = obj(event.part);
  switch (type) {
    // opencode
    case "step_start":
    case "step_finish":
      return null;
    case "text":
      return str(part.text) || null;
    case "reasoning":
      return null;
    case "tool_use": {
      const state = obj(part.state);
      return toolLine(str(part.tool) || "tool", obj(state.input), str(state.status) === "error");
    }
    case "error": {
      const error = obj(event.error);
      const data = obj(error.data);
      return `error: ${clip(str(data.message) || str(error.message) || str(error.name) || "unknown")}`;
    }
    // Claude Code
    case "system":
    case "user":
      return null;
    case "assistant": {
      const lines: string[] = [];
      const content = obj(event.message).content;
      for (const item of Array.isArray(content) ? content : []) {
        const block = obj(item);
        if (block.type === "text" && str(block.text)) lines.push(str(block.text));
        if (block.type === "tool_use") lines.push(toolLine(str(block.name), obj(block.input)));
      }
      return lines.length ? lines.join("\n") : null;
    }
    case "result": {
      if (event.is_error) return `failed: ${clip(str(event.result) || str(event.subtype))}`;
      const cost = typeof event.total_cost_usd === "number" ? event.total_cost_usd : null;
      return cost === null ? "done" : `done ($${cost.toFixed(4)})`;
    }
    default:
      return undefined;
  }
}

/** *text* (one or more output lines) as the operator should read it. */
export function readableOutput(text: string): string {
  const out: string[] = [];
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    if (line.startsWith("{")) {
      let parsed: unknown;
      try {
        parsed = JSON.parse(line);
      } catch {
        out.push(clip(line)); // a piece of a line the window cut
        continue;
      }
      const shown = typeof obj(parsed).type === "string" ? engineEvent(obj(parsed)) : undefined;
      if (shown === null) continue;
      out.push(shown === undefined ? clip(line) : shown);
      continue;
    }
    out.push(raw.trimEnd());
  }
  return out.join("\n");
}
