import { describe, expect, it } from "vitest";

import { filesNotShown, parseUnifiedDiff, statPaths, statSummary } from "./taskDiff";

const DIFF = `diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,4 +1,5 @@
 def add(a, b):
-    return a+b
+    return a + b
+

 # end
@@ -10,2 +11,2 @@ def other():
--- not a header: a removed line starting with dashes
+++ not a header: an added line starting with pluses
diff --git a/new.txt b/new.txt
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+hello
\\ No newline at end of file
diff --git a/gone.txt b/gone.txt
deleted file mode 100644
index 4444444..0000000
--- a/gone.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-one
-two
diff --git a/old name.md b/docs/new name.md
similarity index 90%
rename from old name.md
rename to docs/new name.md
index 5555555..6666666 100644
--- "a/old name.md"
+++ "b/docs/new name.md"
@@ -1 +1 @@
-x
+y
diff --git a/logo.png b/logo.png
index 7777777..8888888 100644
Binary files a/logo.png and b/logo.png differ
`;

describe("parseUnifiedDiff", () => {
  const files = parseUnifiedDiff(DIFF);

  it("splits the diff into its files, in order", () => {
    expect(files.map((f) => f.path)).toEqual([
      "src/app.py",
      "new.txt",
      "gone.txt",
      "docs/new name.md",
      "logo.png",
    ]);
  });

  it("counts each file's added and removed lines from its hunks only", () => {
    expect(files.map((f) => [f.additions, f.deletions])).toEqual([
      [3, 2],
      [1, 0],
      [0, 2],
      [1, 1],
      [0, 0],
    ]);
  });

  it("reads lines that look like headers inside a hunk as content", () => {
    const app = files[0];
    expect(app.lines.filter((l) => l.kind === "del").map((l) => l.text)).toContain(
      "-- not a header: a removed line starting with dashes",
    );
    expect(app.lines.filter((l) => l.kind === "add").map((l) => l.text)).toContain(
      "++ not a header: an added line starting with pluses",
    );
    expect(app.lines.filter((l) => l.kind === "hunk")).toHaveLength(2);
  });

  it("marks added, deleted, renamed and binary files", () => {
    expect(files.map((f) => f.status)).toEqual([
      "modified",
      "added",
      "deleted",
      "renamed",
      "modified",
    ]);
    expect(files[3].oldPath).toBe("old name.md");
    expect(files[4].binary).toBe(true);
    expect(files[1].lines.at(-1)).toEqual({
      kind: "note",
      text: "\\ No newline at end of file",
      oldNo: null,
      newNo: null,
    });
  });

  it("numbers each line on its side, from its hunk's header", () => {
    const numbered = files[0].lines.map((l) => [l.kind, l.oldNo, l.newNo]);
    expect(numbered.slice(0, 7)).toEqual([
      ["hunk", null, null],
      ["ctx", 1, 1],
      ["del", 2, null],
      ["add", null, 2],
      ["add", null, 3],
      ["ctx", 3, 4],
      ["ctx", 4, 5],
    ]);
    expect(numbered.slice(7)).toEqual([
      ["hunk", null, null],
      ["del", 10, null],
      ["add", null, 11],
    ]);
  });

  it("keeps what a diff cut short has, the last file as far as it got", () => {
    const cut = DIFF.slice(0, DIFF.indexOf("+hello"));
    const shown = parseUnifiedDiff(cut);
    expect(shown.map((f) => f.path)).toEqual(["src/app.py", "new.txt"]);
    expect(shown[1].additions).toBe(0);
  });

  it("returns nothing for an empty diff", () => {
    expect(parseUnifiedDiff("")).toEqual([]);
  });
});

const STAT = ` src/app.py                     |  5 +++--
 new.txt                        |  1 +
 .../very/long/path/to/file.ts  | 12 ++++++------
 {old => docs}/name.md          |  2 +-
 4 files changed, 11 insertions(+), 9 deletions(-)
`;

describe("--stat", () => {
  it("reads the totals line", () => {
    expect(statSummary(STAT)).toEqual({ files: 4, insertions: 11, deletions: 9 });
    expect(statSummary(" 1 file changed, 1 deletion(-)\n")).toEqual({
      files: 1,
      insertions: 0,
      deletions: 1,
    });
    expect(statSummary("")).toBeNull();
  });

  it("lists the file names", () => {
    expect(statPaths(STAT)).toEqual([
      "src/app.py",
      "new.txt",
      ".../very/long/path/to/file.ts",
      "{old => docs}/name.md",
    ]);
  });

  it("names the files a cut diff does not show", () => {
    const shown = parseUnifiedDiff(DIFF.slice(0, DIFF.indexOf("diff --git a/gone.txt")));
    expect(filesNotShown(STAT, shown)).toEqual([
      ".../very/long/path/to/file.ts",
      "{old => docs}/name.md",
    ]);
  });
});
