"""The pilot's recipes: step-by-step instructions for its common jobs, served by
``conclave_get_pilot_guide`` and as MCP prompts.

Each recipe is one ``## Recipe: <job>`` section of the packaged ``pilot_recipes.md``, the only
copy of its text. :data:`RECIPE_PROMPTS` names the MCP prompt of each recipe and the arguments
it takes: a prompt's argument ``x`` replaces every ``<x>`` of its recipe, and any other value in
angle brackets is one the pilot fills in itself while following it. The ``## Recipes`` index is
generated from :data:`RECIPE_PROMPTS`, so a recipe's one-line description has one copy too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib import resources
from typing import Any

# ``(number, title, text)`` of one ``## `` section: the guide's are numbered, the recipes' not.
Section = tuple[str | None, str, str]

_NUMBERED_RE = re.compile(r"^## (\d+)\.\s+(.+)$")
_PLACEHOLDER_RE = re.compile(r"<([a-z_]+)>")

RECIPE_PREFIX = "Recipe: "
RECIPES_INDEX_TITLE = "Recipes"
# What an optional argument left out fills in.
NOT_GIVEN = "(none given)"

# JSON-RPC 2.0 error codes the prompts answer with.
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


def markdown_sections(text: str) -> list[Section]:
    """Split *text* into ``(number, title, text)`` for every ``## `` heading; the text before
    the first heading belongs to none."""
    lines = text.splitlines(keepends=True)
    starts = [idx for idx, line in enumerate(lines) if line.startswith("## ")]
    sections: list[Section] = []
    for pos, start in enumerate(starts):
        end = starts[pos + 1] if pos + 1 < len(starts) else len(lines)
        body = "".join(lines[start:end]).rstrip()
        heading = lines[start].rstrip("\n")
        match = _NUMBERED_RE.match(heading)
        number = match.group(1) if match else None
        title = match.group(2) if match else heading.removeprefix("## ").strip()
        sections.append((number, title, body))
    return sections


def load_pilot_recipes() -> str:
    """Read the packaged recipes markdown (fresh on every call)."""
    return (
        resources.files("conclave.mcp").joinpath("pilot_recipes.md").read_text(encoding="utf-8")
    )


@dataclass(frozen=True)
class PromptArgument:
    name: str
    description: str
    required: bool = True


@dataclass(frozen=True)
class RecipePrompt:
    """The MCP prompt of one recipe: ``job`` is its heading after ``Recipe: ``."""

    name: str
    job: str
    title: str
    description: str
    arguments: tuple[PromptArgument, ...] = ()

    @property
    def heading(self) -> str:
        return f"{RECIPE_PREFIX}{self.job}"

    @property
    def section(self) -> str:
        """The ``section`` that fetches this recipe with ``conclave_get_pilot_guide``."""
        return f"recipe: {self.job}"


_PROJECT = PromptArgument("project", "The project's id or name (conclave_list_projects).")

# In the order of pilot_recipes.md. A free-text argument comes last: a client may split the
# arguments typed after a prompt's command at spaces.
RECIPE_PROMPTS: tuple[RecipePrompt, ...] = (
    RecipePrompt(
        "start",
        "start",
        "Start a session",
        "Start of a session: what is attached, what waits for you or the user, and which "
        "recipe comes next.",
    ),
    RecipePrompt(
        "attach_repository",
        "attach a repository",
        "Attach a repository",
        "Attach a git repository with a test command that passes on its branch.",
        (
            PromptArgument(
                "path", "Absolute path of the repository's top folder (the one holding .git)."
            ),
            PromptArgument(
                "test_command",
                "The command that runs its tests, e.g. 'pytest -q'. Left out: the recipe "
                "finds one with you.",
                required=False,
            ),
        ),
    ),
    RecipePrompt(
        "run_task",
        "run a task",
        "Run a task",
        "One change in a project: write a precise spec, run it, check the models, read the "
        "diff and merge it.",
        (_PROJECT, PromptArgument("request", "What the user wants done, in their words.")),
    ),
    RecipePrompt(
        "review_and_merge",
        "review and merge",
        "Review and merge",
        "Review every finished task that waits on its branch (ready_to_merge) and merge them "
        "one at a time.",
        (_PROJECT,),
    ),
    RecipePrompt(
        "plan_goal",
        "plan a goal",
        "Plan a goal",
        "A goal too big for one task: plan it, approve the task tree with the user, then "
        "merge its tasks in order.",
        (_PROJECT, PromptArgument("goal", "The goal to plan, in the user's words.")),
    ),
    RecipePrompt(
        "flow_proposals",
        "flow proposals",
        "Flow proposals",
        "Show the user the flow changes a flow review proposed, with their evidence, and "
        "relay the user's decision.",
        (_PROJECT,),
    ),
    RecipePrompt(
        "investigate_failure",
        "investigate a failure",
        "Investigate a failure",
        "Find why a task failed or is blocked, and propose one next step to the user.",
        (PromptArgument("task_id", "The id of the failed or blocked task."),),
    ),
)

_BY_NAME = {prompt.name: prompt for prompt in RECIPE_PROMPTS}


class PromptError(ValueError):
    """A ``prompts/get`` request answered with a JSON-RPC error (``code``)."""

    def __init__(self, message: str, code: int = INVALID_PARAMS) -> None:
        super().__init__(message)
        self.code = code


def recipe_index() -> str:
    """The ``## Recipes`` section: how to fetch a recipe, then one line per recipe."""
    lines = [
        f"## {RECIPES_INDEX_TITLE}",
        "",
        "Before any job, fetch its recipe and follow its steps in order:",
        '`conclave_get_pilot_guide(section="recipe: <job>")` returns one, e.g.',
        '`section="recipe: run a task"`. A value in angle brackets is one you fill in. MCP',
        "clients that offer prompts list each recipe as a prompt that fills in its inputs",
        "(Claude Code: `/mcp__conclave__<prompt>`).",
        "",
    ]
    lines.extend(
        f"- `{prompt.section}` (prompt `{prompt.name}`): {prompt.description}"
        for prompt in RECIPE_PROMPTS
    )
    return "\n".join(lines)


def recipe_sections() -> list[Section]:
    """The ``## Recipes`` index, then every ``## Recipe: <job>`` section of the recipes file."""
    recipes = [
        section
        for section in markdown_sections(load_pilot_recipes())
        if section[1].startswith(RECIPE_PREFIX)
    ]
    return [(None, RECIPES_INDEX_TITLE, recipe_index()), *recipes]


def recipe_text(prompt: RecipePrompt) -> str:
    """The text of *prompt*'s recipe section, its heading included."""
    for _, title, text in markdown_sections(load_pilot_recipes()):
        if title == prompt.heading:
            return text
    raise PromptError(f"the recipe of prompt {prompt.name} is missing", INTERNAL_ERROR)


def fill_recipe(text: str, values: dict[str, str]) -> str:
    """*text* with every ``<name>`` of *values* replaced by its value, in one pass (a value is
    never filled in again); any other value in angle brackets stays."""
    return _PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), text)


def prompt_definitions() -> list[dict[str, Any]]:
    """The ``prompts/list`` entries (MCP 2025-06-18)."""
    return [
        {
            "name": prompt.name,
            "title": prompt.title,
            "description": prompt.description,
            "arguments": [
                {"name": arg.name, "description": arg.description, "required": arg.required}
                for arg in prompt.arguments
            ],
        }
        for prompt in RECIPE_PROMPTS
    ]


def get_prompt(params: dict[str, Any]) -> dict[str, Any]:
    """The ``prompts/get`` result for *params* (``name``, ``arguments``): the recipe with its
    arguments filled in, as one user message. An unknown name, an argument that is not a string
    or not the prompt's, or a required one missing or blank is a :class:`PromptError`, which
    never repeats a value sent."""
    name = params.get("name")
    prompt = _BY_NAME.get(name) if isinstance(name, str) else None
    if prompt is None:
        raise PromptError("Unknown prompt name; prompts: " + ", ".join(_BY_NAME))
    raw = params.get("arguments")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PromptError("arguments must be an object of strings")
    known = {arg.name for arg in prompt.arguments}
    unknown = sorted(str(key) for key in raw if key not in known)
    if unknown:
        accepted = ", ".join(arg.name for arg in prompt.arguments) or "none"
        raise PromptError(
            f"Unknown argument(s) of prompt {prompt.name}: {', '.join(unknown)} "
            f"(its arguments: {accepted})"
        )
    not_text = sorted(str(key) for key, value in raw.items() if not isinstance(value, str))
    if not_text:
        raise PromptError(f"Argument(s) must be strings: {', '.join(not_text)}")
    values = {key: value.strip() for key, value in raw.items()}
    missing = [arg.name for arg in prompt.arguments if arg.required and not values.get(arg.name)]
    if missing:
        raise PromptError(
            f"Missing required argument(s) of prompt {prompt.name}: {', '.join(missing)}"
        )
    for arg in prompt.arguments:
        if not values.get(arg.name):
            values[arg.name] = NOT_GIVEN
    return {
        "description": prompt.description,
        "messages": [
            {
                "role": "user",
                "content": {"type": "text", "text": fill_recipe(recipe_text(prompt), values)},
            }
        ],
    }
