// What the page holds that is not saved yet. A view reports its unsaved edits (`setUnsaved`);
// the app asks before leaving them (`unsavedLabels`), and the browser warns before the page
// closes or reloads while any are left.

const pending = new Map<string, string>();
let warning = false;

function onBeforeUnload(e: BeforeUnloadEvent): void {
  if (pending.size === 0) return;
  e.preventDefault();
  e.returnValue = "";
}

/** Report (*label*: what holds them, e.g. "the settings") or clear (`null`) *key*'s edits. */
export function setUnsaved(key: string, label: string | null): void {
  if (label) pending.set(key, label);
  else pending.delete(key);
  if (!warning && typeof window !== "undefined") {
    window.addEventListener("beforeunload", onBeforeUnload);
    warning = true;
  }
}

/** What holds unsaved edits now, each named once. */
export function unsavedLabels(): string[] {
  return [...new Set(pending.values())];
}
