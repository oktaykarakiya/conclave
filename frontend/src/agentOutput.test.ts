import { describe, expect, it } from "vitest";

import { readableOutput } from "./agentOutput";

const line = (o: unknown) => JSON.stringify(o);

describe("readableOutput", () => {
  it("reads opencode's events: text and tools, never the bookkeeping", () => {
    const text = [
      line({ type: "step_start", part: { type: "step-start" } }),
      line({
        type: "tool_use",
        part: { tool: "shell", state: { status: "completed", input: { command: "pytest -q\nmore" } } },
      }),
      line({ type: "tool_use", part: { tool: "read", state: { input: { path: "/workspace/a.py" } } } }),
      line({ type: "tool_use", part: { tool: "edit", state: { status: "error", input: { filePath: "b.py" } } } }),
      line({ type: "text", part: { type: "text", text: "All tests pass." } }),
      line({ type: "step_finish", part: { cost: 0.003, tokens: { input: 10 } } }),
    ].join("\n");
    expect(readableOutput(text)).toBe(
      ["▸ $ pytest -q", "▸ read /workspace/a.py", "▸ edit b.py  (failed)", "All tests pass."].join(
        "\n",
      ),
    );
  });

  it("reads Claude Code's stream-json", () => {
    const text = [
      line({ type: "system", subtype: "init" }),
      line({
        type: "assistant",
        message: {
          content: [
            { type: "text", text: "Looking." },
            { type: "tool_use", name: "Bash", input: { command: "ls" } },
          ],
        },
      }),
      line({ type: "user", message: { content: [{ type: "tool_result" }] } }),
      line({ type: "result", total_cost_usd: 0.01234 }),
    ].join("\n");
    expect(readableOutput(text)).toBe(["Looking.", "▸ $ ls", "done ($0.0123)"].join("\n"));
  });

  it("keeps plain lines and cuts a JSON line it cannot read", () => {
    const cut = `{"type":"tool_use","part":{"p${"x".repeat(300)}`;
    const out = readableOutput(`plain output\n${cut}\n${line({ type: "mystery", a: 1 })}`).split("\n");
    expect(out[0]).toBe("plain output");
    expect(out[1].length).toBe(201);
    expect(out[2]).toBe('{"type":"mystery","a":1}');
  });
});
