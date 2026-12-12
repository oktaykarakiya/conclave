import { describe, expect, it } from "vitest";

import {
  ATTACH_COMMAND_MAX_CHARS,
  attachGateError,
  attachGateFields,
  presetEffects,
} from "./attachForm";

const gate = (over: Partial<Parameters<typeof attachGateFields>[0]> = {}) => ({
  testCommand: "",
  setupCommand: "",
  allowNoTestCommand: false,
  ...over,
});

describe("attachGateError", () => {
  it("asks for a test command or the explicit box", () => {
    expect(attachGateError(gate())).toMatch(/Enter a test command, or tick "Run without/);
    expect(attachGateError(gate({ testCommand: "   " }))).not.toBeNull();
    expect(attachGateError(gate({ testCommand: "pytest -q" }))).toBeNull();
    expect(attachGateError(gate({ allowNoTestCommand: true }))).toBeNull();
  });

  it("refuses a command longer than the server accepts", () => {
    const long = "x".repeat(ATTACH_COMMAND_MAX_CHARS + 1);
    expect(attachGateError(gate({ testCommand: long }))).toMatch(/test command is too long/);
    expect(
      attachGateError(gate({ testCommand: "pytest", setupCommand: long })),
    ).toMatch(/setup command is too long/);
  });
});

describe("attachGateFields", () => {
  it("sends trimmed commands and leaves blank ones out", () => {
    expect(
      attachGateFields(gate({ testCommand: "  pytest -q ", setupCommand: " uv sync " })),
    ).toEqual({ baseline_test_command: "pytest -q", setup_command: "uv sync" });
    expect(attachGateFields(gate({ testCommand: "npm test", setupCommand: "  " }))).toEqual({
      baseline_test_command: "npm test",
    });
  });

  it("sends the box only when it is ticked", () => {
    expect(attachGateFields(gate({ allowNoTestCommand: true }))).toEqual({
      allow_no_test_command: true,
    });
    expect(attachGateFields(gate())).toEqual({});
  });
});

describe("presetEffects", () => {
  it("names each setting a preset sets, readable", () => {
    expect(
      presetEffects({
        execution: { max_parallel_tasks: 4, parallel_reviewers: true },
        experimental: { some_new_flag: false, tags: [] },
      }),
    ).toEqual([
      "tasks at once: 4",
      "parallel reviewers: on",
      "some new flag: off",
      "tags: none",
    ]);
  });
});
