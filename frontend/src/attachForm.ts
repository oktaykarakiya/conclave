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
