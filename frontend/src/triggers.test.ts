import { describe, expect, it } from "vitest";

import { triggerProblem } from "./triggers";

describe("triggerProblem", () => {
  it("accepts path patterns and size rules", () => {
    for (const t of ["*.sql", "frontend/**", "/Makefile", "docs/", "new_files", "files>5", "lines>200"])
      expect(triggerProblem(t)).toBeNull();
  });

  it("refuses what the server refuses, saying why", () => {
    expect(triggerProblem("  ")).toMatch(/Type a path/);
    expect(triggerProblem("../secrets/**")).toMatch(/inside the repository/);
    expect(triggerProblem("src\\api")).toMatch(/never \\/);
    expect(triggerProblem("/")).toMatch(/names no path/);
    expect(triggerProblem("x".repeat(201))).toMatch(/at most 200/);
    expect(triggerProblem("files >5")).toMatch(/files>N/);
    expect(triggerProblem("lines=3")).toMatch(/files>N or lines>N/);
  });
});
