"""A deterministic provider test-double so the full loop runs with zero LLM cost.

It inspects the assembled prompt to act as the right agent: the planner emits a JSON
plan; reviewers emit a verdict; the developer (optionally) edits a file in the worktree
cwd to produce a real diff.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from conclave.providers import AgentResult, OnChunk, QuotaExhausted, ResolvedProfile

_PASS = '```json\n{"verdict": "pass", "reason": "looks correct", "evidence": []}\n```'
_PLAN = '```json\n{"approach": "create the file", "files_to_touch": ["FEATURE.txt"]}\n```'
# The flow review's default answer: the flow stays as it is.
FLOW_REVIEW_KEEP = '```json\n{"decision": "keep", "summary": "the flow fits"}\n```'
# What the orchestrator's flow review prompt begins with (engine/flow_review.py build_prompt).
_FLOW_REVIEW_PROMPT = "FLOW REVIEW of the flow"

# A request with this marker needs input the developer cannot get: the developer writes its file,
# then stops with a BLOCKED line (BLOCKED_ANSWER), unless its prompt carries an OPERATOR STEER,
# which it takes as that input and answers as usual.
NEEDS_INPUT_MARKER = "[needs-the-finance-rate-table]"
BLOCKED_REASON = (
    "the finance rate table /srv/finance/rates.csv is not readable here; looked in /srv/finance, "
    "the repository and $HOME"
)
BLOCKED_ANSWER = (
    "The rate table is not at the stated path, so I cannot copy its rates.\n\n"
    f"**BLOCKED:** {BLOCKED_REASON}"
)

# Deterministic planning discussion responses for agent-ception tests
_PLANNING_PLANNER_INITIAL = """Here is the initial task breakdown for this feature.

```json
{
  "message": "I've broken this down into implementation tasks.",
  "task_changes": [
    {"action": "add", "parent_id": null, "title": "Add auth middleware", "description": "Auth mw"},
    {"action": "add", "parent_id": null, "title": "Set up database schema", "description": "DB"},
    {"action": "add", "parent_id": null, "title": "Write integration tests", "description": "Tests"}
  ],
  "ready": false
}
```"""

_PLANNING_PLANNER_INITIAL_NESTED = """Here is the initial task breakdown with nested metadata.

```json
{
  "message": "I've broken this down into implementation tasks with metadata.",
  "task_changes": [
    {
      "action": "add",
      "parent_id": null,
      "title": "Add auth middleware",
      "description": "Auth mw",
      "metadata": {"priority": "high", "tags": ["security", "core"]}
    },
    {
      "action": "add",
      "parent_id": null,
      "title": "Set up database schema",
      "description": "DB",
      "metadata": {"priority": "medium", "tags": ["data"]}
    },
    {
      "action": "add",
      "parent_id": null,
      "title": "Write integration tests",
      "description": "Tests",
      "metadata": {"priority": "low", "tags": ["quality"]}
    }
  ],
  "ready": false
}
```"""

_PLANNING_PLANNER_REFINE = """Thank you for the feedback. I've refined the task list accordingly.

```json
{
  "message": "Refined based on reviewer feedback.",
  "task_changes": [],
  "ready": true
}
```"""

# The runner's system context for an agent without a seeded persona names the agent.
_AGENT_NAME = re.compile(r"You are the (\S+) agent")
_LIMIT_MESSAGE = "You've hit your limit"

_PLANNING_APPROVED = (
    "The plan looks complete and well-structured.\n"
    '```json\n{"verdict": "pass", "reason": "complete and well-structured"}\n```'
)
_PLANNING_CHANGES = (
    "There are some issues that need addressing.\n"
    '```json\n{"verdict": "fail", "reason": "issues need addressing"}\n```'
)


class FakeProvider:
    """Configurable fake. ``developer_writes`` controls whether the developer makes a change,
    and ``developer_content`` is what it writes (make it large to produce a large diff).

    ``reviewer_tampers`` simulates a misbehaving reviewer: because reviewers run with
    ``--dangerously-skip-permissions`` they *can* write to the worktree, so the fake writes
    a stray file and clobbers the developer's file when reviewing. It lets a test assert the
    orchestrator restores the reviewed tree before committing (ENG-2).

    ``developer_deletes`` names a worktree file the developer deletes alongside its write, e.g.
    a pre-existing test, so the test-integrity guard has something to flag.

    ``cancel_during`` (``"developer"`` or ``"reviewer"``) makes that dispatch run until the
    operator stops it: it sets ``dispatch_blocked``, waits for its cancel event, and then ends
    as a real provider's killed run does.

    Every dispatch is recorded: ``prompts`` holds its prompt and ``profiles`` the
    :class:`ResolvedProfile` it was given (e.g. to assert ``isolated``).

    ``quota_once`` names roles (see :meth:`role_of`) whose first dispatch the engine refuses
    for a five-hour rate limit (``AgentResult.quota``, session ``ses-q-<n>``) that resets at
    ``quota_resets_at`` (unknown when ``None``); ``quota_hits`` lists the refused roles in
    order. A dispatch that resumes such a session answers as the role it was refused on; a
    resume of an unknown session fails the way the CLIs report it. ``fixup_content`` is
    what the developer writes when its prompt carries a red gate's feedback (``"GATE is not
    green"``), and ``hunter_text`` what the hunter answers (else it answers as the developer).

    ``replies`` scripts a role's answers (keyed like ``quota_once``, e.g. ``"planner"`` or
    ``"reviewer:security"``): its dispatches get them in order, then the last one again. It
    applies after the usage-limit handling, so a refused role answers from its script on resume.

    ``flow_review_answer`` is what the flow reviewer (a flow's last step) answers, by default
    ``FLOW_REVIEW_KEEP``; set the attribute between tasks to change it. ``flow_review_calls``
    counts its dispatches.

    ``developer_text`` is what the developer answers after its work (else a short report). A
    request with :data:`NEEDS_INPUT_MARKER` makes it answer :data:`BLOCKED_ANSWER` instead, until
    a prompt of it carries an operator steer.
    """

    def __init__(
        self,
        *,
        developer_writes: bool = True,
        developer_content: str = "done\n",
        filename: str = "FEATURE.txt",
        reviewer_tampers: bool = False,
        use_nested_plan: bool = False,
        developer_deletes: str | None = None,
        cancel_during: str | None = None,
        quota_once: Iterable[str] = (),
        quota_resets_at: datetime | None = None,
        fixup_content: str | None = None,
        hunter_text: str | None = None,
        replies: Mapping[str, Sequence[AgentResult]] | None = None,
        flow_review_answer: str = FLOW_REVIEW_KEEP,
        developer_text: str | None = None,
    ) -> None:
        self.developer_writes = developer_writes
        self.developer_content = developer_content
        self.filename = filename
        self.reviewer_tampers = reviewer_tampers
        self.use_nested_plan = use_nested_plan
        self.developer_deletes = developer_deletes
        self.cancel_during = cancel_during
        self.dispatch_blocked = asyncio.Event()
        self.prompts: list[str] = []
        self.profiles: list[ResolvedProfile] = []
        # Count post-mortem dispatches so failure-path tests can assert the wiring.
        self.post_mortem_calls = 0
        self.quota_once = set(quota_once)
        self.quota_resets_at = quota_resets_at
        self.fixup_content = fixup_content
        self.hunter_text = hunter_text
        self.quota_hits: list[str] = []
        self._refused: dict[str, str] = {}  # session id -> the prompt the engine refused
        self.replies = {role: list(script) for role, script in (replies or {}).items() if script}
        self._replied: dict[str, int] = {}  # role -> scripted replies given so far
        self.flow_review_answer = flow_review_answer
        self.flow_review_calls = 0
        self.developer_text = developer_text

    @staticmethod
    def role_of(prompt: str) -> str:
        """The role a prompt dispatches: ``planner``, ``postmortem``, ``reviewer:<agent>``,
        ``flow_review``, ``planning:planner``, ``planning:reviewer``, ``hunter``, ``fixup`` (a
        developer prompt with a red gate's feedback) or ``developer``."""
        agent = _AGENT_NAME.search(prompt)
        # First: the flow review lists the agents not in the flow by their persona headings
        # ("Architect Agent", ...), which the planning checks below would take for their own.
        if _FLOW_REVIEW_PROMPT in prompt:
            return "flow_review"
        if "Produce a structured plan" in prompt:
            return "planner"
        # The seeded persona's heading, or the runner's context when no persona is seeded.
        if "Post-Mortem Agent" in prompt or (agent is not None and agent.group(1) == "postmortem"):
            return "postmortem"
        if "Review the changes made for this task" in prompt:
            return f"reviewer:{agent.group(1) if agent else '?'}"
        if "Planning Facilitator Agent" in prompt:
            return "planning:planner"
        planning_reviewers = ("Architect", "Tester", "Security", "Senior Reviewer", "Risk")
        if any(f"{name} Agent" in prompt for name in planning_reviewers):
            return "planning:reviewer"
        if agent is not None and agent.group(1) == "hunter":
            return "hunter"
        return "fixup" if "GATE is not green" in prompt else "developer"

    async def _run_until_cancelled(self, cancel_event: asyncio.Event | None) -> AgentResult:
        assert cancel_event is not None, "cancel_during needs a dispatch with a cancel event"
        self.dispatch_blocked.set()
        await cancel_event.wait()
        return AgentResult(ok=False, error="cancelled", cancelled=True)

    async def run_agent(
        self,
        *,
        profile: ResolvedProfile,
        prompt: str,
        timeout_seconds: int,
        cwd: Path | None = None,
        on_chunk: OnChunk | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AgentResult:
        self.prompts.append(prompt)
        self.profiles.append(profile)
        # --- usage limits: a refused role, and the resume of its session ---
        if profile.resume_session_id is not None:
            refused = self._refused.get(profile.resume_session_id)
            if refused is None:
                return AgentResult(
                    ok=False,
                    error=f"No conversation found with session ID: {profile.resume_session_id}",
                )
            prompt = refused  # the continued session answers the original request
        role = self.role_of(prompt)
        if role in self.quota_once:
            self.quota_once.discard(role)
            self.quota_hits.append(role)
            session_id = f"ses-q-{len(self.quota_hits)}"
            self._refused[session_id] = prompt
            # Built here, not at import: a hot-reload test swaps the conclave classes in place.
            limit = QuotaExhausted(
                kind="rate_limit",
                resets_at=self.quota_resets_at,
                window="five_hour",
                message=_LIMIT_MESSAGE,
            )
            return AgentResult(
                ok=False,
                text=_LIMIT_MESSAGE,
                error=_LIMIT_MESSAGE,
                quota=limit,
                session_id=session_id,
                model_reported="fake",
                cost_usd=0.0,
            )
        script = self.replies.get(role)
        if script:
            given = self._replied.get(role, 0)
            self._replied[role] = given + 1
            return script[min(given, len(script) - 1)]
        if role == "hunter" and self.hunter_text is not None:
            return AgentResult(ok=True, text=self.hunter_text, model_reported="fake")
        if role == "flow_review":
            self.flow_review_calls += 1
            return AgentResult(
                ok=True, text=self.flow_review_answer, model_reported="fake", cost_usd=0.0
            )
        # --- orchestrator flows (matched FIRST) ---
        # These discriminators are unique to the orchestrator and never appear in planning
        # prompts. They must win over the planning-persona checks below, because the code
        # reviewers reuse the same persona names ("Architect Agent", "Security Agent", …):
        # a code-review dispatch is keyed on its unique instruction so the broad planning
        # persona-name checks below don't intercept it. (Both now return a JSON verdict.)
        if "Produce a structured plan" in prompt:
            return AgentResult(ok=True, text=_PLAN, model_reported="fake", cost_usd=0.0)
        if role == "postmortem":
            # The orchestrator dispatches this on a terminal task failure when
            # post_mortem_enabled. Track it so a test can assert it ran (or didn't).
            self.post_mortem_calls += 1
            return AgentResult(
                ok=True,
                text="```yaml\nrequest: tighter, retry-friendly rewrite of the task\n```",
                model_reported="fake",
                cost_usd=0.0,
            )
        if "Review the changes made for this task" in prompt:
            if self.cancel_during == "reviewer":
                return await self._run_until_cancelled(cancel_event)
            if self.reviewer_tampers and cwd is not None:
                # A reviewer that writes despite only being asked to review: drop a stray
                # file and clobber the developer's output. The orchestrator must discard
                # both before gating/committing (ENG-2).
                (Path(cwd) / "STRAY_REVIEWER.txt").write_text("stray\n", encoding="utf-8")
                (Path(cwd) / self.filename).write_text("tampered\n", encoding="utf-8")
            return AgentResult(ok=True, text=_PASS, model_reported="fake", cost_usd=0.0)
        # --- agent-ception planning discussion ---
        if "Planning Facilitator Agent" in prompt:
            # Planner: return initial breakdown on first call, refinement later
            if "# Discussion So Far" in prompt or "## Discussion So Far" in prompt:
                return AgentResult(
                    ok=True, text=_PLANNING_PLANNER_REFINE, model_reported="fake", cost_usd=0.0,
                )
            initial = (
                _PLANNING_PLANNER_INITIAL_NESTED
                if self.use_nested_plan
                else _PLANNING_PLANNER_INITIAL
            )
            return AgentResult(
                ok=True, text=initial, model_reported="fake", cost_usd=0.0,
            )
        if "Architect Agent" in prompt or "Tester Agent" in prompt:
            return AgentResult(
                ok=True, text=_PLANNING_APPROVED, model_reported="fake", cost_usd=0.0,
            )
        if "Security Agent" in prompt:
            return AgentResult(
                ok=True, text=_PLANNING_APPROVED, model_reported="fake", cost_usd=0.0,
            )
        if "Senior Reviewer Agent" in prompt:
            return AgentResult(
                ok=True, text=_PLANNING_APPROVED, model_reported="fake", cost_usd=0.0,
            )
        if "Risk Agent" in prompt:
            return AgentResult(
                ok=True, text=_PLANNING_APPROVED, model_reported="fake", cost_usd=0.0,
            )
        # developer fallback
        if self.cancel_during == "developer":
            return await self._run_until_cancelled(cancel_event)
        if self.developer_writes and cwd is not None:
            content = (
                self.fixup_content
                if self.fixup_content is not None and role == "fixup"
                else self.developer_content
            )
            (Path(cwd) / self.filename).write_text(content, encoding="utf-8")
        if self.developer_deletes and cwd is not None:
            (Path(cwd) / self.developer_deletes).unlink(missing_ok=True)
        if NEEDS_INPUT_MARKER in prompt and "OPERATOR STEER" not in prompt:
            return AgentResult(ok=True, text=BLOCKED_ANSWER, model_reported="fake", cost_usd=0.01)
        # Stream the result in chunks (with a newline) so on_chunk-driven live output is
        # exercised: this drives the runner's bounded agent_output emission.
        if on_chunk is not None:
            await on_chunk("Implemented the change.\n")
            await on_chunk("VERDICT: PASS")
        return AgentResult(
            ok=True,
            text=(
                self.developer_text
                if self.developer_text is not None
                else "Implemented the change. VERDICT: PASS"
            ),
            model_reported="fake",
            cost_usd=0.01,
        )
