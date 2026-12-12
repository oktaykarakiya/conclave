// An optional flow step's triggers as the editor checks them before adding one: the same rules
// the server applies when the flow is saved (src/conclave/config/triggers.py). Pure.

export const TRIGGER_MAX_CHARS = 200;
const SIZE_RULE = /^(files|lines)>\d{1,7}$/;

/** Why *trigger* cannot be added, or null: a path pattern or size rule it can be. */
export function triggerProblem(trigger: string): string | null {
  const t = trigger.trim();
  if (!t) return "Type a path pattern or a size rule.";
  if (t.length > TRIGGER_MAX_CHARS) return `A trigger has at most ${TRIGGER_MAX_CHARS} characters.`;
  if (/[\u0000-\u001f\u007f]/.test(t)) return "A trigger cannot hold control characters.";
  if (t === "new_files" || SIZE_RULE.test(t)) return null;
  if (/^(files|lines)\s*[<>=]/.test(t)) return "A size rule is files>N or lines>N.";
  if (t.includes("\\")) return "Paths use /, never \\.";
  if (t.split("/").includes("..")) return "A pattern stays inside the repository (.. is refused).";
  if (/^\/+$/.test(t)) return "That names no path.";
  return null;
}
