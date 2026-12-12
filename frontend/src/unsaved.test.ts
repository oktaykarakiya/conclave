import { describe, expect, it } from "vitest";

import { setUnsaved, unsavedLabels } from "./unsaved";

describe("unsaved", () => {
  it("names what holds unsaved edits, once each, until they are cleared", () => {
    expect(unsavedLabels()).toEqual([]);
    setUnsaved("settings", "the settings");
    setUnsaved("canvas", "the flow on the canvas");
    setUnsaved("settings-raw", "the settings");
    expect(unsavedLabels()).toEqual(["the settings", "the flow on the canvas"]);
    setUnsaved("settings", null);
    setUnsaved("settings-raw", null);
    setUnsaved("canvas", null);
    expect(unsavedLabels()).toEqual([]);
  });
});
