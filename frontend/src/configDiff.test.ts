import { describe, expect, it } from "vitest";
import { settingsErrorText } from "./configDiff";

describe("settingsErrorText", () => {
  it("names each refused setting with its message", () => {
    const refusal = JSON.stringify([
      {
        type: "value_error",
        loc: ["execution", "sandbox_tool_paths", 0],
        msg: "Value error, sandbox tool path '~/.ssh' is refused: it would show every sandboxed worker ~/.ssh.",
      },
      { type: "greater_than_equal", loc: ["body", "agent_defaults", "max_retries"], msg: "Input should be greater than or equal to 1" },
    ]);
    expect(settingsErrorText(refusal)).toBe(
      "Not saved. execution.sandbox_tool_paths.0: Sandbox tool path '~/.ssh' is refused: it would show every sandboxed worker ~/.ssh. agent_defaults.max_retries: Input should be greater than or equal to 1",
    );
  });

  it("keeps any other message as it is", () => {
    expect(settingsErrorText("project not found")).toBe("project not found");
    expect(settingsErrorText("[]")).toBe("[]");
  });
});
