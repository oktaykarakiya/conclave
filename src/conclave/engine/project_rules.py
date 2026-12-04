"""Project rule files: read once, sent to an agent only when its engine does not load them.

A dispatch's PROJECT RULES (:func:`~conclave.engine.runner.assemble_prompt`) come from the
workspace-level ``AGENTS.md`` beside the attached checkout (``repo_path.parent``) and from the
rule file of the checkout's root: the first of ``AGENTS.md``, ``CONCLAVE.md`` and ``CLAUDE.md``
that exists. The engine never reaches the workspace file (a task worktree is its own git root,
where native loading stops), but it may load root rule files itself, and a file the prompt
repeats reaches the model twice. :func:`read_project_rules` reads the files once (per task, or
per planning turn) and :func:`rules_for_dispatch` picks, for each dispatch, the files its engine
does not load. Nothing is cut: a file is left out only for an engine that receives it already.

- Claude Code loads ``CLAUDE.md`` with the files it imports (``@path``) and, through a built-in
  plugin, ``AGENTS.md``; ``CLAUDE_CODE_DISABLE_CLAUDE_MDS`` turns both off. Worker isolation sets
  it, so an isolated worker gets the selected file, the root ``CLAUDE.md`` and its imports from
  Conclave, resolved as Claude Code resolves them. A worker that is not isolated loads
  ``CLAUDE.md`` itself and still gets ``AGENTS.md`` from Conclave: whether Claude Code loads that
  depends on the CLI version, and the duplicate is accepted when isolation is off.
- opencode, in the worker sandbox, loads none: its project config is off (the repository's
  ``AGENTS.md``, ``opencode.json`` and ``.opencode/``), as are its Claude Code files, and its
  home is the sandbox's own. So it gets every file from Conclave, as an isolated Claude Code
  worker does, and then :data:`SANDBOX_NOTE`.
- A Claude Code worker in the worker sandbox (``execution.sandbox_claude_code``) chooses as one on
  the host does, from the environment the sandbox gives it (built, not the daemon's), and then
  gets :data:`SANDBOX_NOTE` too.
- ``CONCLAVE.md`` is read by Conclave only, so it reaches every engine.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..providers import ResolvedProfile, build_invocation

# The root rule file Conclave sends is the first of these that exists.
_ROOT_RULE_FILES = ("AGENTS.md", "CONCLAVE.md", "CLAUDE.md")
_AGENTS_MD = "AGENTS.md"
_CLAUDE_MD = "CLAUDE.md"

# The variable that turns Claude Code's own rule-file loading off.
_CLAUDE_MDS_OFF = "CLAUDE_CODE_DISABLE_CLAUDE_MDS"
# Every value read as true. A doubt costs a duplicate in the prompt, never a file.
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "y"})

# Claude Code's imports (2.1.326): ``@path`` at the start of a line or after whitespace, ``\ `` for
# a space, a ``#fragment`` dropped. A path starting with ``/`` or ``~`` stays literal text here
# (it is outside the worktree), as does any start Claude Code does not take for a path.
_IMPORT_RE = re.compile(r"(?:^|\s)@((?:[^\s\\]|\\ )+)")
_IMPORT_START_RE = re.compile(r"[A-Za-z0-9._-]")
# Imports nest at most four hops below CLAUDE.md: five files deep, Claude Code's limit.
_IMPORT_MAX_DEPTH = 4
# Claude Code imports only a file with one of these extensions, or with none.
_IMPORT_SUFFIXES = frozenset(
    ".md .txt .text .json .yaml .yml .toml .xml .csv .html .htm .css .scss .sass .less .js .ts "
    ".tsx .jsx .mjs .cjs .mts .cts .py .pyi .pyw .rb .erb .rake .go .rs .java .kt .kts .scala .c "
    ".cpp .cc .cxx .h .hpp .hxx .cs .swift .sh .bash .zsh .fish .ps1 .bat .cmd .env .ini .cfg "
    ".conf .config .properties .sql .graphql .gql .proto .vue .svelte .astro .ejs .hbs .pug .jade "
    ".php .pl .pm .lua .r .dart .ex .exs .erl .hrl .clj .cljs .cljc .edn .hs .lhs .elm .ml .mli "
    ".f .f90 .f95 .for .cmake .make .makefile .gradle .sbt .rst .adoc .asciidoc .org .tex .latex "
    ".lock .log .diff .patch".split()
)
# Never scanned for imports: fenced code blocks (``` or ~~~, closed by a run of the same character
# at least as long) and code spans (a backtick run closed by one of the same length, on one line).
_FENCE_OPEN_RE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")
_FENCE_CLOSE_RE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*")
_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")


@dataclass(frozen=True)
class ProjectRules:
    """The rule files of one checkout (:func:`read_project_rules`), from which :meth:`select`
    picks the PROJECT RULES of each dispatch. ``ProjectRules()`` holds none."""

    workspace: str = ""  # the workspace-level AGENTS.md, stripped
    selected: str = ""  # the root rule file Conclave sends ("" when the root has none)
    selected_text: str = ""
    claude_md: str = ""  # the root CLAUDE.md, when it exists and is not the selected file
    imports: tuple[tuple[str, str], ...] = ()  # CLAUDE.md's imports: (root-relative path, text)
    extra: str = ""  # appended for every engine (the orchestrator's worktree environment notes)

    def select(self, env: Mapping[str, str]) -> str:
        """The PROJECT RULES of a Claude Code dispatch whose environment is *env* (pure): the
        workspace file, the root files Claude Code does not load itself, each import under a
        ``# <path>`` heading, then :attr:`extra`. A section that is empty, or whose stripped
        text (for an import, its file's) was sent already, is dropped."""
        sections = [self.workspace]
        imports: tuple[tuple[str, str], ...] = ()
        if _truthy(env.get(_CLAUDE_MDS_OFF)):  # no native loading: Conclave is the only source
            sections += [self.selected_text, self.claude_md]
            imports = self.imports
        elif self.selected != _CLAUDE_MD:  # Claude Code loads CLAUDE.md itself
            sections.append(self.selected_text)
        parts = [(text, text) for text in sections]
        parts += [(text, f"# {path}\n{text}") for path, text in imports]
        kept: list[str] = []
        sent: set[str] = set()
        for text, section in parts:
            key = text.strip()
            if key and key not in sent:
                sent.add(key)
                kept.append(section)
        return "\n\n".join(kept) + self.extra


def read_project_rules(root: Path, repo_path: Path | None = None) -> ProjectRules:
    """Read the rule files of the checkout *root* (a task worktree, or the project checkout for a
    planning turn) and the workspace-level ``AGENTS.md`` beside *repo_path*, the attached
    checkout. The root file is selected by existence: an empty one still hides the next."""
    workspace = ""
    if repo_path is not None and repo_path.parent != repo_path:
        ws_agents = repo_path.parent / _AGENTS_MD
        if ws_agents.is_file():
            workspace = _read(ws_agents).strip()
    selected = next((name for name in _ROOT_RULE_FILES if (root / name).is_file()), "")
    if not selected:
        return ProjectRules(workspace=workspace)
    selected_text = _read(root / selected)
    claude_path = root / _CLAUDE_MD
    if not claude_path.is_file():
        return ProjectRules(workspace=workspace, selected=selected, selected_text=selected_text)
    claude_text = selected_text if selected == _CLAUDE_MD else _read(claude_path)
    return ProjectRules(
        workspace=workspace,
        selected=selected,
        selected_text=selected_text,
        claude_md="" if selected == _CLAUDE_MD else claude_text,
        imports=_imports(root, claude_path, claude_text),
    )


# What a worker in the sandbox is told after the rule files.
SANDBOX_NOTE = (
    "WORKER SANDBOX: you run in a sandbox. The repository's git data is read-only, so do not "
    "stage, commit, stash or switch branches: Conclave commits your changes. Your home folder "
    "is a private one; only the system folders, the folder you work in and the configured tool "
    "folders exist."
)


def rules_for_dispatch(rules: ProjectRules, profile: ResolvedProfile) -> str:
    """The PROJECT RULES of one dispatch of *profile*. On Claude Code the environment decides,
    as its provider passes these variables: the daemon's own (none of them in the worker sandbox,
    whose environment is built), then the overrides of
    :func:`~conclave.providers.build_invocation` (isolation, then ``extra_env``); a sandboxed
    worker then gets :data:`SANDBOX_NOTE`. On opencode (``profile.opencode``) every file is sent,
    then :data:`SANDBOX_NOTE`."""
    if profile.opencode is not None:
        selected = rules.select({_CLAUDE_MDS_OFF: "1"})
    elif profile.sandbox is not None:
        selected = rules.select(build_invocation(profile).env)
    else:
        return rules.select({**os.environ, **build_invocation(profile).env})
    return f"{selected}\n\n{SANDBOX_NOTE}" if selected else SANDBOX_NOTE


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in _TRUE_VALUES


def _imports(root: Path, claude_path: Path, claude_md: str) -> tuple[tuple[str, str], ...]:
    """The files the root CLAUDE.md (*claude_path*, text *claude_md*) imports, as Claude Code
    resolves them: relative to the importing file, depth first with each file after the one
    importing it, and each file once, so cycles add nothing. An imported root rule file is
    followed into its own imports; :meth:`ProjectRules.select` then drops its repeated text."""
    top = Path(os.path.normpath(root.absolute()))
    real_top = top.resolve()
    seen = {claude_path.resolve()}
    found: list[tuple[str, str]] = []

    def visit(directory: Path, text: str, depth: int) -> None:
        if depth == _IMPORT_MAX_DEPTH:
            return
        for name in _import_paths(text):
            loaded = _load_import(top, real_top, directory, name, seen)
            if loaded is not None:
                path, body = loaded
                found.append((path.relative_to(top).as_posix(), body))
                visit(path.parent, body, depth + 1)

    visit(top, claude_md, 0)
    return tuple(found)


def _import_paths(text: str) -> list[str]:
    """The paths *text* imports (``@path``), in order: outside fenced code blocks and code spans,
    with a ``#fragment`` dropped and ``\\ `` read as a space."""
    paths: list[str] = []
    fence = ""  # the opening run of the fenced code block being skipped
    for line in text.splitlines():
        if fence:
            closing = _FENCE_CLOSE_RE.fullmatch(line)
            if closing and closing[1][0] == fence[0] and len(closing[1]) >= len(fence):
                fence = ""
            continue
        opening = _FENCE_OPEN_RE.match(line)
        if opening:
            fence = opening[1]
            continue
        for match in _IMPORT_RE.finditer(_CODE_SPAN_RE.sub(" ", line)):
            path = match[1].partition("#")[0].replace("\\ ", " ")
            if path:
                paths.append(path)
    return paths


def _load_import(
    top: Path, real_top: Path, directory: Path, name: str, seen: set[Path]
) -> tuple[Path, str] | None:
    """The path and text of the file that ``@name`` in a file of *directory* imports, recorded in
    *seen*. ``None``, the ``@name`` staying literal text, when it imports nothing Conclave sends:
    an absolute or ``~`` path, a path leaving the worktree *top* (also through a symlink), no
    text file, or a file sent already."""
    if not _IMPORT_START_RE.match(name):
        return None
    path = Path(os.path.normpath(directory / name))
    suffix = path.suffix.lower()
    if not path.is_relative_to(top) or (suffix and suffix not in _IMPORT_SUFFIXES):
        return None
    try:
        real = path.resolve()
        if real in seen or not real.is_relative_to(real_top) or not real.is_file():
            return None
        body = _read(real)
    except (OSError, RuntimeError):  # unreadable, or a symlink loop (RuntimeError on Python 3.12)
        return None
    seen.add(real)
    return path, body
