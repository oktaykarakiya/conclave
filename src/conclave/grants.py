"""Agent grants: the credential and MCP server registries, and what one dispatch is granted.

Every agent starts with nothing beyond its worktree and its model. Its settings
(``agent_defaults`` / ``agent_overrides[agent]``, :class:`~conclave.config.models.AgentGrants`)
grant it credentials and MCP servers of these registries, folders of this computer and a
network; :func:`resolve_grants` turns that into what the dispatch carries
(:class:`~conclave.providers.profiles.DispatchGrants`).

A credential's value goes in and never comes out (``has_value`` only); a worker granted it gets
it as its environment variable, which the worker's commands can read. An MCP server holds no
secret: its environment and header values name its credentials as ``{env:VAR}`` (opencode
substitutes them from the worker's environment), and every one it names must be one of its own
credentials. A credential or server some settings still grant cannot be deleted (409, naming
where).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .config import ConclaveConfig, resolve_agent, resolve_project_config
from .config.models import AgentGrants, GrantName, refused_tool_path
from .db import Database, McpServer
from .db import repositories as repo
from .home import conclave_home
from .providers.profiles import DispatchGrants

MAX_CREDENTIALS = 100
MAX_MCP_SERVERS = 50
MAX_CREDENTIAL_CHARS = 20_000

_ENV_VAR_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,100}$")
_ENV_REF_RE = re.compile(r"\{env:([^}]*)\}")
# Environment variables a credential may not be given as: the sandbox's own, the engines' and
# Conclave's switches, and the loader and interpreter hooks.
_RESERVED_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TERM",
        "LANG",
        "TZ",
        "PWD",
        "NODE_OPTIONS",
        "BASH_ENV",
        "ENV",
    }
)
_RESERVED_PREFIXES = (
    "CONCLAVE_",
    "OPENCODE_",
    "CLAUDE_",
    "ANTHROPIC_",
    "LD_",
    "LC_",
    "PYTHON",
    "GIT_",
    "BASH_FUNC_",
    "DYLD_",
)


def check_env_var(value: str) -> str:
    """*value* as a credential's environment variable, or :class:`ValueError` saying why not."""
    if not _ENV_VAR_RE.match(value):
        raise ValueError(
            "env_var must be upper-case letters, digits and underscores, not starting with a "
            "digit (at most 64), e.g. GITHUB_TOKEN"
        )
    if value in _RESERVED_ENV or value.startswith(_RESERVED_PREFIXES):
        raise ValueError(
            f"{value} is reserved for the sandbox, the engines or Conclave: choose another "
            "environment variable"
        )
    return value


EnvVar = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)]


class CredentialInput(BaseModel):
    """A credential's settings (``PUT /api/credentials/{name}``): its value replaces the stored
    one when given, else the stored one is kept."""

    model_config = ConfigDict(extra="forbid")

    env_var: EnvVar
    description: str = Field(default="", max_length=300)
    value: str | None = Field(default=None, min_length=1, max_length=MAX_CREDENTIAL_CHARS)

    @field_validator("env_var")
    @classmethod
    def _env_var(cls, value: str) -> str:
        return check_env_var(value)

    @field_validator("value")
    @classmethod
    def _value(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("value must not contain a NUL character")
        return value


class CredentialCreate(CredentialInput):
    """A new credential (``POST /api/credentials``), with its value."""

    name: GrantName
    value: str = Field(min_length=1, max_length=MAX_CREDENTIAL_CHARS)


_Arg = Annotated[str, StringConstraints(min_length=1, max_length=500)]
_Value = Annotated[str, StringConstraints(max_length=2000)]


class McpServerInput(BaseModel):
    """An MCP server's settings (``PUT /api/mcp-servers/{name}``)."""

    model_config = ConfigDict(extra="forbid")

    description: str = Field(default="", max_length=300)
    kind: Literal["local", "remote"]
    command: list[_Arg] = Field(default_factory=list, max_length=30)
    url: str = Field(default="", max_length=2000)
    environment: dict[str, _Value] = Field(default_factory=dict, max_length=30)
    headers: dict[str, _Value] = Field(default_factory=dict, max_length=30)
    credentials: list[GrantName] = Field(default_factory=list, max_length=20)

    @field_validator("environment")
    @classmethod
    def _environment(cls, value: dict[str, str]) -> dict[str, str]:
        for key in value:
            if not _ENV_VAR_RE.match(key):
                raise ValueError(
                    f"environment variable {key!r} must be upper-case letters, digits and "
                    "underscores"
                )
        return value

    @field_validator("headers")
    @classmethod
    def _headers(cls, value: dict[str, str]) -> dict[str, str]:
        for key in value:
            if not _HEADER_RE.match(key):
                raise ValueError(f"header {key!r} must be letters, digits and dashes")
        return value

    @field_validator("credentials")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))

    def model_post_init(self, _context: Any) -> None:
        if self.kind == "local":
            if not self.command:
                raise ValueError("a local MCP server needs its command (the program, then args)")
            if self.url or self.headers:
                raise ValueError("a local MCP server has no url or headers")
        else:
            if not re.match(r"^https?://[^\s/]+", self.url):
                raise ValueError("a remote MCP server needs its http(s) url")
            if self.command or self.environment:
                raise ValueError("a remote MCP server has no command or environment")


class McpServerCreate(McpServerInput):
    """A new MCP server (``POST /api/mcp-servers``)."""

    name: GrantName


async def check_mcp_references(db: Database, body: McpServerInput) -> str | None:
    """Why *body* is refused for its credentials, or ``None``: each credential it lists must
    exist, and every ``{env:VAR}`` its environment and header values name must be the variable
    of one of them (a server holds no secret of its own)."""
    known = {c.name: c for c in await repo.list_credentials(db)}
    missing = [name for name in body.credentials if name not in known]
    if missing:
        return f"no credential named {', '.join(missing)}: add it in Settings → Credentials"
    allowed = {known[name].env_var for name in body.credentials}
    for value in [*body.environment.values(), *body.headers.values()]:
        for var in _ENV_REF_RE.findall(value):
            if var not in allowed:
                return (
                    f"{{env:{var}}} is not the variable of a credential this server lists: "
                    "add that credential to its credentials"
                )
    return None


def _granted(config: ConclaveConfig) -> list[AgentGrants]:
    """The grants of every agent *config* sets: its defaults and each agent override."""
    found = [config.agent_defaults.grants]
    found += [resolve_agent(config, name).grants for name in config.agent_overrides]
    return found


async def grant_uses(
    db: Database, kind: Literal["credential", "mcp_server"], name: str
) -> list[str]:
    """Where the settings grant the credential or MCP server *name*: ``global settings``, each
    project (by name), and, for a credential, each MCP server that lists it."""

    def uses(config: ConclaveConfig) -> bool:
        for grants in _granted(config):
            names = grants.credentials if kind == "credential" else grants.mcp_servers
            if name in names:
                return True
        return False

    found: list[str] = []
    if uses(await resolve_project_config(db, None)):
        found.append("global settings")
    for project in await repo.list_projects(db):
        if uses(await resolve_project_config(db, project)):
            found.append(f"project {project.name}")
    if kind == "credential":
        found += [
            f"MCP server {server.name}"
            for server in await repo.list_mcp_servers(db)
            if name in server.credentials
        ]
    return found


class GrantError(Exception):
    """A grant this dispatch cannot honour: a credential or MCP server missing from its registry,
    a credential without a value, or a granted folder that does not exist or is refused."""


def _mcp_block(server: McpServer) -> dict[str, Any]:
    """*server* as an entry of opencode's ``mcp`` config: its tools offered as tools of their own
    (``codemode: false``; opencode 2.4 otherwise reaches them only through its code-mode tool)."""
    if server.kind == "remote":
        block: dict[str, Any] = {
            "type": "remote", "url": server.url, "oauth": False, "codemode": False
        }
        if server.headers:
            block["headers"] = dict(server.headers)
        return block
    block = {"type": "local", "command": list(server.command), "codemode": False}
    if server.environment:
        block["environment"] = dict(server.environment)
    return block


async def resolve_grants(db: Database, grants: AgentGrants) -> DispatchGrants:
    """What a dispatch of an agent with *grants* carries: its credentials (each as its variable,
    those its MCP servers list included), its MCP servers as opencode config, its folders and its
    network. Raises :class:`GrantError` for one it cannot honour (never silently less)."""
    if not (grants.credentials or grants.mcp_servers or grants.folders or grants.network):
        return DispatchGrants()
    servers: dict[str, dict[str, Any]] = {}
    names = list(grants.credentials)
    for server_name in grants.mcp_servers:
        server = await repo.get_mcp_server(db, server_name)
        if server is None:
            raise GrantError(
                f"the granted MCP server {server_name!r} is not in the registry: add it in "
                "Settings → MCP servers, or remove the grant"
            )
        servers[server_name] = _mcp_block(server)
        names += [n for n in server.credentials if n not in names]
    values = await repo.credential_values(db, names)
    missing = [n for n in names if n not in values]
    if missing:
        raise GrantError(
            f"the granted credential(s) {', '.join(missing)} are not in the registry or have no "
            "value: add them in Settings → Credentials, or remove the grant"
        )
    home = Path.home()
    data = conclave_home().resolve()
    folders: list[tuple[str, bool]] = []
    for folder in grants.folders:
        path = Path(os.path.normpath(os.path.expanduser(folder.path)))
        if not path.is_dir():
            raise GrantError(f"the granted folder {folder.path} does not exist")
        refused = refused_tool_path(path.resolve(), home=home.resolve(), conclave_home=data)
        if refused is not None:
            raise GrantError(f"the granted folder {folder.path} leads to {refused}")
        folders.append((str(path), folder.writable))
    return DispatchGrants(
        env={var: value for var, value in values.values()},
        mcp=servers,
        folders=tuple(folders),
        network=grants.network,
    )
