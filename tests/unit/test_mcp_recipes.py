"""The pilot's recipes: served by conclave_get_pilot_guide and as MCP prompts, on the daemon's
path and the stdio bridge's offline path alike, and kept true to the tools they call."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport

from conclave.db import Database
from conclave.mcp.recipes import (
    NOT_GIVEN,
    RECIPE_PROMPTS,
    RecipePrompt,
    load_pilot_recipes,
    markdown_sections,
    recipe_index,
)
from conclave.mcp.server import handle_mcp_message, handle_offline_mcp_message
from conclave.mcp.tools import MCP_TOOLS, _guide_sections, load_pilot_brief, load_pilot_guide
from conclave.providers import AgentResult, OnChunk, Provider, ResolvedProfile
from conclave.runtime import Daemon
from conclave.web import create_app

_UNREACHABLE = "Conclave daemon unreachable at http://127.0.0.1:9: refused."
_SECRET = "s3cr3t-value"
_TOOLS = {tool["name"]: tool["inputSchema"] for tool in MCP_TOOLS}
_CALL_RE = re.compile(r"\b(conclave_[a-z_]+)\(([^()]*)\)")
_ARG_NAME_RE = re.compile(r"(?:^|[\s,])([a-z_]+)=")
_PLACEHOLDER_RE = re.compile(r"<([a-z_]+)>")
_MAX_RECIPE_CHARS = 1500

_EXPECTED_PROMPTS: dict[str, list[tuple[str, bool]]] = {
    "start": [],
    "attach_repository": [("path", True), ("test_command", False)],
    "run_task": [("project", True), ("request", True)],
    "review_and_merge": [("project", True)],
    "plan_goal": [("project", True), ("goal", True)],
    "flow_proposals": [("project", True)],
    "investigate_failure": [("task_id", True)],
}


class _StubProvider(Provider):
    name = "stub"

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
        return AgentResult(ok=True, text="ok")


def _recipes() -> dict[str, str]:
    """Every ``## Recipe: <job>`` section of the recipes file by its title, in file order."""
    return {
        title: text
        for _, title, text in markdown_sections(load_pilot_recipes())
        if title.startswith("Recipe: ")
    }


def _request(method: str, params: dict[str, Any] | None = None, msg_id: int = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


async def _both_paths(daemon: Daemon, message: dict[str, Any]) -> dict[str, Any]:
    """The daemon's answer to *message*, after checking the bridge's offline answer is the
    same."""
    answer = await handle_mcp_message(daemon, message)
    assert answer is not None
    assert handle_offline_mcp_message(message, _UNREACHABLE) == answer
    return answer


def _sample_arguments(prompt: RecipePrompt) -> dict[str, str]:
    return {arg.name: f"value-of-{arg.name} with spaces" for arg in prompt.arguments}


async def test_initialize_offers_prompts(db: Database, tmp_path: Path) -> None:
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)
    answer = await _both_paths(daemon, _request("initialize", {"protocolVersion": "2025-06-18"}))
    assert answer["result"]["capabilities"]["prompts"] == {"listChanged": False}


async def test_prompts_list_names_each_recipe_with_its_arguments(
    db: Database, tmp_path: Path
) -> None:
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)
    answer = await _both_paths(daemon, _request("prompts/list"))
    prompts = answer["result"]["prompts"]
    assert [p["name"] for p in prompts] == list(_EXPECTED_PROMPTS)
    for listed in prompts:
        assert set(listed) == {"name", "title", "description", "arguments"}
        assert listed["title"] and listed["description"]
        assert [(a["name"], a["required"]) for a in listed["arguments"]] == _EXPECTED_PROMPTS[
            listed["name"]
        ]
        for argument in listed["arguments"]:
            assert set(argument) == {"name", "description", "required"}
            assert argument["description"]


@pytest.mark.parametrize("prompt", RECIPE_PROMPTS, ids=lambda p: p.name)
async def test_prompts_get_returns_the_recipe_with_its_arguments_filled_in(
    db: Database, tmp_path: Path, prompt: RecipePrompt
) -> None:
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)
    arguments = _sample_arguments(prompt)
    answer = await _both_paths(
        daemon, _request("prompts/get", {"name": prompt.name, "arguments": arguments})
    )
    result = answer["result"]
    assert result["description"] == prompt.description
    assert len(result["messages"]) == 1
    message = result["messages"][0]
    assert message["role"] == "user"
    assert message["content"]["type"] == "text"
    expected = _recipes()[prompt.heading]
    for name, value in arguments.items():
        assert f"<{name}>" in expected
        expected = expected.replace(f"<{name}>", value)
    assert message["content"]["text"] == expected
    assert message["content"]["text"].startswith(f"## Recipe: {prompt.job}\n")


async def test_prompts_get_fills_a_missing_optional_argument_as_not_given(
    db: Database, tmp_path: Path
) -> None:
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)
    answer = await _both_paths(
        daemon,
        _request("prompts/get", {"name": "attach_repository", "arguments": {"path": "/srv/app"}}),
    )
    text = answer["result"]["messages"][0]["content"]["text"]
    assert f"The user's test command: {NOT_GIVEN}" in text
    assert "git -C /srv/app rev-parse --show-toplevel" in text
    assert "<path>" not in text and "<test_command>" not in text
    # A blank optional argument counts as left out.
    blank = await _both_paths(
        daemon,
        _request(
            "prompts/get",
            {"name": "attach_repository", "arguments": {"path": "/srv/app", "test_command": " "}},
        ),
    )
    assert blank == answer


async def test_prompts_get_fills_each_value_once(db: Database, tmp_path: Path) -> None:
    """A value that holds another argument's placeholder is not filled in again."""
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)
    answer = await _both_paths(
        daemon,
        _request(
            "prompts/get",
            {"name": "run_task", "arguments": {"project": "a<request>b", "request": "R"}},
        ),
    )
    text = answer["result"]["messages"][0]["content"]["text"]
    recipe = _recipes()["Recipe: run a task"]
    assert text.count("a<request>b") == recipe.count("<project>")
    assert "<project>" not in text


_MISSING = "Missing required argument(s) of prompt run_task: "
_UNKNOWN_ARG = "Unknown argument(s) of prompt "


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (None, "Unknown prompt name"),
        ({}, "Unknown prompt name"),
        ({"name": 5}, "Unknown prompt name"),
        ({"name": _SECRET}, "Unknown prompt name"),
        ({"name": "run_task"}, _MISSING + "project, request"),
        ({"name": "run_task", "arguments": {"project": _SECRET}}, _MISSING + "request"),
        ({"name": "run_task", "arguments": {"project": _SECRET, "request": "  "}}, _MISSING),
        (
            {"name": "run_task", "arguments": {"project": _SECRET, "request": 7}},
            "Argument(s) must be strings: request",
        ),
        ({"name": "run_task", "arguments": [_SECRET]}, "arguments must be an object"),
        (
            {"name": "start", "arguments": {"extra": _SECRET}},
            _UNKNOWN_ARG + "start: extra (its arguments: none)",
        ),
        (
            {"name": "investigate_failure", "arguments": {"task_id": "t", "task": _SECRET}},
            _UNKNOWN_ARG + "investigate_failure: task (its arguments: task_id)",
        ),
    ],
)
async def test_prompts_get_refuses_bad_params_with_invalid_params(
    db: Database, tmp_path: Path, params: dict[str, Any] | None, expected: str
) -> None:
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)
    answer = await _both_paths(daemon, _request("prompts/get", params, msg_id=7))
    assert set(answer) == {"jsonrpc", "id", "error"}
    assert answer["id"] == 7
    assert answer["error"]["code"] == -32602
    assert expected in answer["error"]["message"]
    assert _SECRET not in answer["error"]["message"]


async def test_prompts_over_http_never_answer_500(db: Database, tmp_path: Path) -> None:
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        listed = await client.post("/mcp", json=_request("prompts/list"))
        assert listed.status_code == 200
        assert len(listed.json()["result"]["prompts"]) == len(RECIPE_PROMPTS)
        got = await client.post(
            "/mcp",
            json=_request(
                "prompts/get", {"name": "investigate_failure", "arguments": {"task_id": "t-1"}}
            ),
        )
        assert got.status_code == 200
        assert "conclave_get_task(task_id=t-1)" in (
            got.json()["result"]["messages"][0]["content"]["text"]
        )
        refused = await client.post(
            "/mcp", json=_request("prompts/get", {"name": "run_task", "arguments": "x"})
        )
        assert refused.status_code == 200
        assert refused.json()["error"]["code"] == -32602


def test_every_recipe_has_a_prompt_and_every_prompt_a_recipe_in_the_same_order() -> None:
    assert [title for title in _recipes()] == [p.heading for p in RECIPE_PROMPTS]
    assert [p.name for p in RECIPE_PROMPTS] == list(_EXPECTED_PROMPTS)


@pytest.mark.parametrize("prompt", RECIPE_PROMPTS, ids=lambda p: p.name)
def test_each_recipe_names_its_arguments_and_one_guide_section(prompt: RecipePrompt) -> None:
    text = _recipes()[prompt.heading]
    placeholders = set(_PLACEHOLDER_RE.findall(text))
    assert {arg.name for arg in prompt.arguments} <= placeholders
    assert len(text) <= _MAX_RECIPE_CHARS, f"{prompt.heading}: {len(text)} characters"
    # The one guide section it points to for details exists.
    details = re.findall(r'^Details: `conclave_get_pilot_guide\(section="(\d+)"\)`\.$', text, re.M)
    assert len(details) == 1, prompt.heading
    numbers = {number for number, _, _ in _guide_sections(load_pilot_guide())}
    assert details[0] in numbers
    assert re.search(r"^Never: ", text, re.M), f"{prompt.heading} says what never to do"
    assert re.search(r"^1\. ", text, re.M), f"{prompt.heading} has numbered steps"


def test_every_tool_call_in_the_recipes_and_brief_uses_real_tools_and_arguments() -> None:
    """Every conclave_* name is a tool; every call names only arguments of that tool's schema,
    all of its required ones included."""
    texts = {
        "recipes": load_pilot_recipes(),
        "recipe index": recipe_index(),
        "brief": load_pilot_brief(),
    }
    calls = 0
    for source, text in texts.items():
        # A tool as a client may show it, the server's name in front, is that tool.
        unknown = {
            name if name in _TOOLS else name.removeprefix("conclave_")
            for name in re.findall(r"\bconclave_[a-z_]+\b", text)
        } - set(_TOOLS)
        assert not unknown, f"{source} names unknown tools: {sorted(unknown)}"
        for tool, raw_args in _CALL_RE.findall(text):
            schema = _TOOLS[tool]
            used = set(_ARG_NAME_RE.findall(raw_args))
            assert used <= set(schema["properties"]), (
                f"{source}: {tool}({raw_args}) uses {sorted(used - set(schema['properties']))}"
            )
            assert set(schema["required"]) <= used, (
                f"{source}: {tool}({raw_args}) lacks {sorted(set(schema['required']) - used)}"
            )
            calls += 1
    assert calls >= 40


async def test_get_pilot_guide_serves_the_index_and_exactly_one_recipe(
    db: Database, tmp_path: Path
) -> None:
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)

    async def guide(section: str) -> str:
        answer = await handle_mcp_message(
            daemon,
            _request(
                "tools/call",
                {"name": "conclave_get_pilot_guide", "arguments": {"section": section}},
            ),
        )
        assert answer is not None
        assert answer["result"]["isError"] is False, answer
        text = answer["result"]["content"][0]["text"]
        assert isinstance(text, str)
        return text

    index = await guide("recipes")
    assert index.startswith("## Recipes\n")
    assert index.startswith(recipe_index())
    for prompt in RECIPE_PROMPTS:
        assert f"- `{prompt.section}` (prompt `{prompt.name}`): {prompt.description}" in index
        for query in (prompt.section, prompt.section.upper(), f"Recipe: {prompt.job}"):
            text = await guide(query)
            body = text[: text.index("---\n\n**Live environment**")].rstrip()
            assert body == _recipes()[prompt.heading]
            assert body.count("\n## ") == 0
            assert "Live environment" in text
    # The whole guide stays the guide: the recipes are fetched apart.
    whole = await handle_mcp_message(
        daemon, _request("tools/call", {"name": "conclave_get_pilot_guide", "arguments": {}})
    )
    assert whole is not None
    assert "## Recipe: " not in whole["result"]["content"][0]["text"]


async def test_an_unknown_section_lists_the_recipes_too(db: Database, tmp_path: Path) -> None:
    daemon = Daemon(db, tmp_path, _StubProvider(), workers_enabled=False)
    answer = await handle_mcp_message(
        daemon,
        _request(
            "tools/call",
            {"name": "conclave_get_pilot_guide", "arguments": {"section": "no such thing"}},
        ),
    )
    assert answer is not None
    assert answer["result"]["isError"] is True
    text = answer["result"]["content"][0]["text"]
    assert "Recipes" in text
    for prompt in RECIPE_PROMPTS:
        assert prompt.heading in text


def test_the_brief_points_small_models_at_the_recipes() -> None:
    brief = load_pilot_brief()
    assert len(brief) <= 2500
    assert 'conclave_get_pilot_guide(section="recipes")' in brief
    # A client that puts the server's name before each tool still finds the tools named here.
    assert "`conclave_conclave_list_projects`" in brief
    guide_tool = _TOOLS["conclave_get_pilot_guide"]
    description = next(
        t["description"] for t in MCP_TOOLS if t["name"] == "conclave_get_pilot_guide"
    )
    # A client that drops the brief still shows the model this tool's description.
    assert 'section="recipes"' in description
    assert "recipe: <job>" in guide_tool["properties"]["section"]["description"]
