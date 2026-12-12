// The question asked before a project switches between its task queue and the autonomous Bug
// Sweep (both the header and the composer switch it).

import type { ProjectMode } from "../types";
import type { ConfirmOptions } from "./feedback";

export function modeQuestion(next: ProjectMode): ConfirmOptions {
  if (next === "autonomous_bug_fixer") {
    return {
      title: "Switch to Bug Sweep?",
      body: (
        <>
          <p>
            Conclave stops taking tasks from the queue and hunts bugs in the repository on its
            own: it proves each one with a failing test, then fixes it as a task. Its agents run,
            and spend, until you switch back.
          </p>
          <p>A task already running finishes first.</p>
        </>
      ),
      confirmLabel: "Start Bug Sweep",
      tone: "primary",
    };
  }
  return {
    title: "Back to the task queue?",
    body: <p>Conclave stops hunting bugs and runs the approved tasks again. A fix already running finishes first.</p>,
    confirmLabel: "Switch to task queue",
    tone: "primary",
  };
}
