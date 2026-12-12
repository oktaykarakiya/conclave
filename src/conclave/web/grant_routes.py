"""REST routes of the registries agents are granted from (Settings → Credentials, MCP servers).

A credential's value goes in (``value``) and never comes out: every answer says only
``has_value``. A credential or MCP server some settings still grant cannot be deleted (409,
naming where); neither can a credential an MCP server lists.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from ..db import Credential, McpServer
from ..db import repositories as repo
from ..grants import (
    MAX_CREDENTIALS,
    MAX_MCP_SERVERS,
    CredentialCreate,
    CredentialInput,
    McpServerCreate,
    McpServerInput,
    check_mcp_references,
    grant_uses,
)
from ..runtime import Daemon
from .deps import get_daemon

router = APIRouter(prefix="/api", tags=["grants"])


async def _credential(daemon: Daemon, name: str) -> Credential:
    found = await repo.get_credential(daemon.db, name)
    if found is None:
        raise HTTPException(status_code=404, detail=f"no credential named {name!r}")
    return found


async def _server(daemon: Daemon, name: str) -> McpServer:
    found = await repo.get_mcp_server(daemon.db, name)
    if found is None:
        raise HTTPException(status_code=404, detail=f"no MCP server named {name!r}")
    return found


@router.get("/credentials")
async def list_credentials(daemon: Daemon = Depends(get_daemon)) -> list[Credential]:
    """Every credential (at most :data:`MAX_CREDENTIALS`), values left out."""
    return (await repo.list_credentials(daemon.db))[:MAX_CREDENTIALS]


@router.post("/credentials", status_code=201)
async def create_credential(
    body: CredentialCreate, daemon: Daemon = Depends(get_daemon)
) -> Credential:
    if await repo.get_credential(daemon.db, body.name) is not None:
        raise HTTPException(status_code=409, detail=f"a credential named {body.name!r} exists")
    if len(await repo.list_credentials(daemon.db)) >= MAX_CREDENTIALS:
        raise HTTPException(
            status_code=409, detail=f"the registry holds at most {MAX_CREDENTIALS} credentials"
        )
    return await repo.save_credential(
        daemon.db,
        name=body.name,
        env_var=body.env_var,
        description=body.description,
        value=body.value,
    )


@router.put("/credentials/{name}")
async def update_credential(
    name: str, body: CredentialInput, daemon: Daemon = Depends(get_daemon)
) -> Credential:
    """Replace the credential's settings; an omitted value keeps the stored one."""
    await _credential(daemon, name)
    return await repo.save_credential(
        daemon.db, name=name, env_var=body.env_var, description=body.description, value=body.value
    )


@router.delete("/credentials/{name}")
async def delete_credential(name: str, daemon: Daemon = Depends(get_daemon)) -> dict[str, str]:
    await _credential(daemon, name)
    uses = await grant_uses(daemon.db, "credential", name)
    if uses:
        raise HTTPException(
            status_code=409,
            detail=f"the credential {name!r} is still granted by {', '.join(uses)}: remove it "
            "there first",
        )
    await repo.delete_credential(daemon.db, name)
    return {"deleted": name}


@router.get("/mcp-servers")
async def list_mcp_servers(daemon: Daemon = Depends(get_daemon)) -> list[McpServer]:
    """Every MCP server (at most :data:`MAX_MCP_SERVERS`)."""
    return (await repo.list_mcp_servers(daemon.db))[:MAX_MCP_SERVERS]


async def _save_server(daemon: Daemon, name: str, body: McpServerInput) -> McpServer:
    refused = await check_mcp_references(daemon.db, body)
    if refused is not None:
        raise HTTPException(status_code=422, detail=refused)
    return await repo.save_mcp_server(
        daemon.db,
        name=name,
        description=body.description,
        kind=body.kind,
        command=body.command,
        url=body.url,
        environment=body.environment,
        headers=body.headers,
        credentials=body.credentials,
    )


@router.post("/mcp-servers", status_code=201)
async def create_mcp_server(
    body: McpServerCreate, daemon: Daemon = Depends(get_daemon)
) -> McpServer:
    if await repo.get_mcp_server(daemon.db, body.name) is not None:
        raise HTTPException(status_code=409, detail=f"an MCP server named {body.name!r} exists")
    if len(await repo.list_mcp_servers(daemon.db)) >= MAX_MCP_SERVERS:
        raise HTTPException(
            status_code=409, detail=f"the registry holds at most {MAX_MCP_SERVERS} MCP servers"
        )
    return await _save_server(daemon, body.name, body)


@router.put("/mcp-servers/{name}")
async def update_mcp_server(
    name: str, body: McpServerInput, daemon: Daemon = Depends(get_daemon)
) -> McpServer:
    await _server(daemon, name)
    return await _save_server(daemon, name, body)


@router.delete("/mcp-servers/{name}")
async def delete_mcp_server(name: str, daemon: Daemon = Depends(get_daemon)) -> dict[str, str]:
    await _server(daemon, name)
    uses = await grant_uses(daemon.db, "mcp_server", name)
    if uses:
        raise HTTPException(
            status_code=409,
            detail=f"the MCP server {name!r} is still granted by {', '.join(uses)}: remove it "
            "there first",
        )
    await repo.delete_mcp_server(daemon.db, name)
    return {"deleted": name}
