import { describe, expect, it } from "vitest";

import { bugActions } from "./bugActions";

describe("bugActions", () => {
  it("offers try-again for parked, handed-over and dismissed candidates", () => {
    expect(bugActions("deferred")).toEqual(["retry", "close"]);
    expect(bugActions("declined_needs_human")).toEqual(["retry", "close"]);
    expect(bugActions("dismissed_false_positive")).toEqual(["retry"]);
  });
  it("offers close for open candidates", () => {
    expect(bugActions("discovered")).toEqual(["close"]);
    expect(bugActions("reproduced")).toEqual(["close"]);
  });
  it("offers nothing while a fix runs or once fixed", () => {
    expect(bugActions("fixing")).toEqual([]);
    expect(bugActions("fixed")).toEqual([]);
  });
});
