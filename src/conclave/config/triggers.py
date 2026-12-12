"""When an optional step of a flow runs: the paths a change touches, or its visible size.

A flow runs exactly as drawn. An optional step (a node marked ``optional``, or one reached
through an ``on_diff_trigger`` edge) runs when one of its triggers matches the change, and
never otherwise; nothing is added to or removed from a task's flow behind the operator's back.

A trigger is either

* a **path pattern**, matched against every path the change touches (added, changed, deleted,
  renamed from or to), case-insensitively:

  - a pattern without ``/`` matches a file *name* in any folder (``*.sql``, ``Dockerfile``);
  - a pattern with ``/`` matches from the repository root (``frontend/**``, ``src/api/*.py``);
    a leading ``/`` only anchors (``/Makefile`` is the root's Makefile alone);
  - ``*`` and ``?`` stay within a folder, ``**`` spans folders (``**/migrations/**`` is a
    ``migrations`` folder at any depth), ``[abc]`` is a class, and a trailing ``/`` means
    everything below (``docs/`` = ``docs/**``);

* or a **size rule**: ``new_files`` (the change adds a file), ``files>N`` (it touches more than
  N files) or ``lines>N`` (more than N lines added or removed).

Triggers named after words (``api_change``, ``auth_change``, ...), which matched the word
anywhere in the diff's text, are converted to path patterns wherever a flow is read
(:data:`LEGACY_TRIGGERS`), so stored flows keep working; ``loop_operation`` has no path
meaning (any code has loops) and is dropped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

TRIGGER_MAX_CHARS = 200
TRIGGERS_MAX = 50

NEW_FILES = "new_files"
_SIZE_RULE = re.compile(r"^(files|lines)>(\d{1,7})$")

# The old word triggers, as the path patterns and size rules that say what they meant.
_MANIFESTS = (
    "package.json", "requirements*.txt", "pyproject.toml", "Pipfile", "Cargo.toml", "go.mod",
    "pom.xml", "build.gradle*", "Gemfile", "composer.json",
)
_DATABASE = ("**/migrations/**", "**/alembic/**", "*.sql", "schema.prisma")
LEGACY_TRIGGERS: dict[str, tuple[str, ...]] = {
    "new_files": (NEW_FILES,),
    "files_gt_5": ("files>5",),
    "complexity_medium_plus": ("files>3",),
    "dockerfile": ("Dockerfile", "Dockerfile.*", "*.dockerfile", "docker-compose*.y*ml",
                   "compose.y*ml"),
    "env_var": (".env", ".env.*"),
    "db_schema": _DATABASE,
    "db_change": _DATABASE,
    "migration": ("**/migrations/**", "**/alembic/**"),
    "api_change": ("**/api/**", "**/routes/**", "**/endpoints/**", "**/controllers/**",
                   "api.*", "routes.*", "*_routes.*"),
    "new_dependency": _MANIFESTS,
    "frontend_bundle": ("package.json", "vite.config.*", "webpack.config.*", "rollup.config.*"),
    "auth_change": ("**/auth/**", "*auth*", "*login*", "*password*", "*jwt*", "*oauth*"),
    "payment_change": ("*payment*", "*billing*", "*checkout*", "*stripe*", "*invoice*"),
    "user_data_change": ("*user*", "*profile*", "*privacy*", "*gdpr*", "*account*"),
    "third_party_api": ("**/integrations/**", "**/clients/**", "*_client.*"),
    "deploy_config": (".github/workflows/**", ".gitlab-ci.yml", "Jenkinsfile", "**/deploy/**",
                      "**/deployment/**", "Procfile", "*.service"),
    "new_service": ("**/services/**", "**/workers/**", "*.service"),
    "loop_operation": (),
    "infra_change": ("*.tf", "**/terraform/**", "**/ansible/**", "**/k8s/**",
                     "**/kubernetes/**", "**/helm/**", "**/charts/**"),
}


class TriggerError(ValueError):
    """A trigger that is neither a valid path pattern nor a size rule."""


def check_trigger(trigger: str) -> str:
    """*trigger* as stored, or :class:`TriggerError` saying why it cannot be."""
    t = trigger.strip()
    if not t:
        raise TriggerError("a trigger cannot be empty")
    if len(t) > TRIGGER_MAX_CHARS:
        raise TriggerError(f"a trigger has at most {TRIGGER_MAX_CHARS} characters")
    if any(ord(c) < 32 or c == "\x7f" for c in t):
        raise TriggerError("a trigger cannot hold control characters")
    if t == NEW_FILES or _SIZE_RULE.match(t):
        return t
    if "\\" in t:
        raise TriggerError(f"{t!r}: paths use '/', never '\\'")
    if any(part == ".." for part in t.split("/")):
        raise TriggerError(f"{t!r}: a pattern stays inside the repository ('..' is refused)")
    if t.strip("/") == "":
        raise TriggerError(f"{t!r} names no path")
    try:
        _pattern(t)
    except re.error as exc:
        raise TriggerError(f"{t!r} is not a valid path pattern ({exc.msg})") from None
    return t


def normalize_triggers(value: Any) -> Any:
    """A node's (or conditional agent's) triggers as stored: old word triggers converted,
    each one checked, duplicates dropped. Anything but a list is left to the model's own
    validation."""
    if not isinstance(value, list):
        return value
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return value  # the model reports the wrong type
        key = item.strip()
        expanded = LEGACY_TRIGGERS.get(key, (key,))
        for t in expanded:
            checked = check_trigger(t)
            if checked not in out:
                out.append(checked)
    if len(out) > TRIGGERS_MAX:
        raise TriggerError(f"at most {TRIGGERS_MAX} triggers per step")
    return out


@lru_cache(maxsize=1024)
def _pattern(pattern: str) -> re.Pattern[str]:
    """The regular expression of path *pattern* (see the module docstring)."""
    p = pattern.strip()
    anchored = "/" in p.rstrip("/")
    p = p.lstrip("/")
    if p.endswith("/"):
        p += "**"
    out: list[str] = []
    i = 0
    while i < len(p):
        c = p[i]
        if c == "*":
            if p.startswith("**", i):
                if p.startswith("**/", i):
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            end = p.find("]", i + 2)
            if end == -1:
                out.append(re.escape(c))
            else:
                body = p[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = end + 1
                continue
        else:
            out.append(re.escape(c))
        i += 1
    body = "".join(out)
    return re.compile(("^" if anchored else "^(?:.*/)?") + body + "$", re.IGNORECASE)


@dataclass(frozen=True)
class ChangeSet:
    """What a change touches, as its triggers see it."""

    paths: tuple[str, ...]
    new_files: bool
    files: int
    lines: int


_HEADER = "diff --git "


def _unquote(s: str) -> str:
    """A path as git prints it: C-quoted (``"a/caf\\303\\251"``) when it holds special
    characters."""
    if not (len(s) >= 2 and s.startswith('"') and s.endswith('"')):
        return s
    body = s[1:-1]
    out = bytearray()
    escapes = {"n": b"\n", "t": b"\t", '"': b'"', "\\": b"\\", "a": b"\a", "b": b"\b",
               "f": b"\f", "r": b"\r", "v": b"\v"}
    i = 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            n = body[i + 1]
            if n in "01234567":
                out.append(int(body[i + 1 : i + 4], 8) & 0xFF)
                i += 4
                continue
            out += escapes.get(n, n.encode())
            i += 2
            continue
        out += c.encode()
        i += 1
    return out.decode("utf-8", "replace")


def change_set_from_diff(diff: str) -> ChangeSet:
    """The :class:`ChangeSet` of a ``git diff`` (with or without ``a/``/``b/`` prefixes)."""
    paths: list[str] = []
    files = 0
    lines = 0
    new_files = False
    prefixed = True

    def add(raw: str, side: str) -> None:
        value = _unquote(raw.rstrip("\t").rstrip())
        if not value or value == "/dev/null":
            return
        if prefixed and value.startswith(side):
            value = value[len(side):]
        if value not in paths:
            paths.append(value)

    in_header = False  # between a file's "diff --git" line and its first hunk
    for line in diff.split("\n"):
        if line.startswith(_HEADER):
            files += 1
            in_header = True
            rest = line[len(_HEADER):]
            prefixed = rest.startswith(("a/", '"a/'))
            # A change without ---/+++ lines (a binary file, a mode change) names its path
            # only here: "a/<p> b/<p>" when the name is the same on both sides.
            if not rest.startswith('"') and prefixed and (len(rest) - 5) % 2 == 0:
                half = rest[2 : 2 + (len(rest) - 5) // 2]
                if rest == f"a/{half} b/{half}":
                    add(half, "")
            continue
        if line.startswith("@@"):
            in_header = False
            continue
        if in_header:
            if line.startswith("--- "):
                add(line[4:], "a/")
            elif line.startswith("+++ "):
                add(line[4:], "b/")
            elif line.startswith("rename from "):
                add(line[len("rename from "):], "")
            elif line.startswith("rename to "):
                add(line[len("rename to "):], "")
            elif line.startswith("new file mode"):
                new_files = True
        elif line.startswith("+") or line.startswith("-"):
            lines += 1
    return ChangeSet(paths=tuple(paths), new_files=new_files, files=files, lines=lines)


def trigger_matches(trigger: str, change: ChangeSet) -> str | None:
    """Why *trigger* matches *change* (``"src/api/x.py"``, ``"adds a file"``, ``"12 files"``),
    or ``None``."""
    t = trigger.strip()
    if t == NEW_FILES:
        return "adds a file" if change.new_files else None
    size = _SIZE_RULE.match(t)
    if size:
        what, limit = size.group(1), int(size.group(2))
        count = change.files if what == "files" else change.lines
        return f"{count} {what}" if count > limit else None
    try:
        rx = _pattern(t)
    except re.error:
        return None
    return next((p for p in change.paths if rx.match(p)), None)


def matching_triggers(triggers: list[str], change: ChangeSet) -> list[str]:
    """Each of *triggers* that matches *change*, as ``"<trigger>: <why>"``."""
    out: list[str] = []
    for t in triggers:
        why = trigger_matches(t, change)
        if why is not None:
            out.append(f"{t}: {why}")
    return out


def triggers_match(triggers: list[str], change: ChangeSet) -> bool:
    """Whether any of *triggers* matches *change*."""
    return any(trigger_matches(t, change) is not None for t in triggers)
