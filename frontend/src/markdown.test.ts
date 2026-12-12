import { describe, expect, it } from "vitest";

import { parseBlocks, parseInline } from "./markdown";

describe("parseInline", () => {
  it("reads code, bold, italics and http links, and leaves underscores alone", () => {
    expect(parseInline("run `make test` **now**, *please* — see [docs](https://x.dev/a)")).toEqual([
      { kind: "text", text: "run " },
      { kind: "code", text: "make test" },
      { kind: "text", text: " " },
      { kind: "strong", children: [{ kind: "text", text: "now" }] },
      { kind: "text", text: ", " },
      { kind: "em", children: [{ kind: "text", text: "please" }] },
      { kind: "text", text: " — see " },
      { kind: "link", href: "https://x.dev/a", children: [{ kind: "text", text: "docs" }] },
    ]);
    expect(parseInline("snake_case_name and a * b * c")).toEqual([
      { kind: "text", text: "snake_case_name and a * b * c" },
    ]);
  });

  it("never makes a link of another scheme", () => {
    expect(parseInline("[x](javascript:alert(1))")).toEqual([
      { kind: "text", text: "[x](javascript:alert(1))" },
    ]);
  });
});

describe("parseBlocks", () => {
  it("reads headings, lists, quotes, code and paragraphs", () => {
    const blocks = parseBlocks(
      [
        "## Findings",
        "",
        "1. the race in `copy()`",
        "   when two run",
        "2. a leak",
        "",
        "- loose item",
        "",
        "> quoted *text*",
        "",
        "```py",
        "x = 1",
        "```",
        "Last line",
        "and its next line",
      ].join("\n"),
    );
    expect(blocks.map((b) => b.kind)).toEqual([
      "heading",
      "list",
      "list",
      "quote",
      "code",
      "paragraph",
    ]);
    expect(blocks[1]).toMatchObject({ kind: "list", ordered: true });
    expect((blocks[1] as { items: unknown[] }).items).toHaveLength(2);
    expect(blocks[4]).toEqual({ kind: "code", lang: "py", text: "x = 1" });
    expect(blocks[5]).toEqual({
      kind: "paragraph",
      inline: [{ kind: "text", text: "Last line\nand its next line" }],
    });
  });

  it("keeps an unclosed fence's text as code", () => {
    expect(parseBlocks("```\nhalf")).toEqual([{ kind: "code", lang: "", text: "half" }]);
  });
});
