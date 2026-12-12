// The attach dialog's green-gate fields: a test command, or running without one on purpose.
// Pure: no React, no DOM. The server checks the same (`attach_gate_settings`).

/** The longest command the server accepts (`ATTACH_COMMAND_MAX_CHARS`). */
export const ATTACH_COMMAND_MAX_CHARS = 4000;

export interface AttachGate {
  testCommand: string;
  setupCommand: string;
  allowNoTestCommand: boolean;
}

export interface AttachGateFields {
  baseline_test_command?: string;
  setup_command?: string;
  allow_no_test_command?: boolean;
}

/** Why the gate fields cannot be submitted, or null when they can. */
export function attachGateError(gate: AttachGate): string | null {
  const test = gate.testCommand.trim();
  if (!test && !gate.allowNoTestCommand) {
    return (
      'Enter a test command, or tick "Run without a test command": without either, ' +
      "every task would stop before it runs."
    );
  }
  if (test.length > ATTACH_COMMAND_MAX_CHARS) {
    return `The test command is too long (at most ${ATTACH_COMMAND_MAX_CHARS} characters).`;
  }
  if (gate.setupCommand.trim().length > ATTACH_COMMAND_MAX_CHARS) {
    return `The setup command is too long (at most ${ATTACH_COMMAND_MAX_CHARS} characters).`;
  }
  return null;
}

/** The request fields for *gate*: blank commands are left out, the box only when ticked. */
export function attachGateFields(gate: AttachGate): AttachGateFields {
  const fields: AttachGateFields = {};
  const test = gate.testCommand.trim();
  const setup = gate.setupCommand.trim();
  if (test) fields.baseline_test_command = test;
  if (setup) fields.setup_command = setup;
  if (gate.allowNoTestCommand) fields.allow_no_test_command = true;
  return fields;
}

/** The store's settings preset that is the global layer itself: never applied to a project. */
export const GLOBAL_PRESET = "global-defaults";

const SETTING_LABELS: Record<string, string> = {
  "execution.max_parallel_tasks": "tasks at once",
  "execution.parallel_reviewers": "parallel reviewers",
  "execution.require_full_green": "full green gate",
  "execution.review_rounds_max": "review rounds",
  "experimental.grounding_checks": "grounding checks",
  "experimental.planner_enabled": "planner",
  "experimental.cross_attempt_memory": "memory across attempts",
  "agent_defaults.model": "model",
  "agent_defaults.effort": "effort",
};

function shown(value: unknown): string {
  if (value === true) return "on";
  if (value === false) return "off";
  if (Array.isArray(value)) return value.map(shown).join(", ") || "none";
  return String(value);
}

/** What a settings preset sets: one "label: value" per setting, in its order. */
export function presetEffects(payload: Record<string, unknown>, prefix = ""): string[] {
  const out: string[] = [];
  for (const [key, value] of Object.entries(payload)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (value && typeof value === "object" && !Array.isArray(value)) {
      out.push(...presetEffects(value as Record<string, unknown>, path));
    } else {
      out.push(`${SETTING_LABELS[path] ?? key.replace(/_/g, " ")}: ${shown(value)}`);
    }
  }
  return out;
}
