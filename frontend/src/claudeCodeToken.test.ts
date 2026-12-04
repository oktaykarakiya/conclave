import { describe, expect, it } from "vitest";
import { checkOutcome, codeSpans, savedText, tokenProblem } from "./claudeCodeToken";

describe("tokenProblem", () => {
  it("accepts a token, spaces around it included", () => {
    expect(tokenProblem(`  sk-ant-oat01-${"a".repeat(40)}\n`)).toBeNull();
  });

  it("asks for a token when there is none", () => {
    expect(tokenProblem("   ")).toMatch(/^Paste the token/);
  });

  it("refuses an API key and names the command", () => {
    expect(tokenProblem(`sk-ant-api03-${"k".repeat(40)}`)).toMatch(/API key.*claude setup-token/);
  });

  it("refuses text that is no one-line token", () => {
    expect(tokenProblem("short")).toMatch(/20 to 4096 characters/);
    expect(tokenProblem(`sk-ant-oat01-has a space-${"x".repeat(20)}`)).toMatch(/without spaces/);
    expect(tokenProblem(`sk-ant-oat01-${"x".repeat(20)}\nsecond line`)).toMatch(/one line/);
  });
});

describe("checkOutcome", () => {
  const base = { ok: true, ms: 4210, model: "claude-haiku-5-5", detail: null };

  it("says the token works and its commands cannot read it", () => {
    expect(checkOutcome({ ...base, ran_command: true, token_hidden: true })).toEqual({
      tone: "ok",
      text: "Works: Claude Code logged in and ran a command in the sandbox in 4.2 s (claude-haiku-5-5). The commands it runs cannot read the token.",
    });
  });

  it("warns when the commands can read the token", () => {
    const out = checkOutcome({ ...base, model: null, ran_command: true, token_hidden: false });
    expect(out.tone).toBe("warn");
    expect(out.text).toBe(
      "Claude Code logged in and ran a command in the sandbox in 4.2 s, but the commands it runs can read the token.",
    );
  });

  it("warns when it answered without running the command", () => {
    const out = checkOutcome({ ...base, ran_command: false, token_hidden: null });
    expect(out.tone).toBe("warn");
    expect(out.text).toMatch(/did not run the check's command.*Check again\.$/);
  });

  it("says why it did not work", () => {
    const failed = { ok: false, ms: 1500, model: null, ran_command: false, token_hidden: null };
    expect(checkOutcome({ ...failed, detail: "refused" })).toEqual({
      tone: "error",
      text: "Did not work after 1.5 s: refused",
    });
    expect(checkOutcome({ ...failed, ms: 0, detail: null }).text).toBe(
      "Did not work after 0.0 s: no answer",
    );
  });
});

describe("savedText", () => {
  it("names when the token was saved", () => {
    expect(savedText("2026-12-04T16:05:00+00:00", "en-GB")).toMatch(/^saved 4 Dec 2026/);
  });

  it("is empty without a date or with one it cannot read", () => {
    expect(savedText(null)).toBe("");
    expect(savedText("not a date")).toBe("");
  });
});

describe("codeSpans", () => {
  it("marks what stands between backticks as code", () => {
    expect(codeSpans("run `claude setup-token` and paste it")).toEqual([
      { code: false, text: "run " },
      { code: true, text: "claude setup-token" },
      { code: false, text: " and paste it" },
    ]);
  });

  it("keeps text without a closed pair as it is", () => {
    expect(codeSpans("no code here")).toEqual([{ code: false, text: "no code here" }]);
    expect(codeSpans("one ` tick")).toEqual([{ code: false, text: "one ` tick" }]);
    expect(codeSpans("")).toEqual([]);
  });
});
