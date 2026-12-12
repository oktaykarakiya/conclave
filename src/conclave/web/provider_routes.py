"""REST routes of the model provider registry (Settings → Model providers).

A provider's key goes in (``api_key``) and never comes out: every answer says only
``has_key``. It stays with the host it was entered for: moving the base URL to another scheme,
host or port needs the key again (or its removal). A provider some settings still use cannot be
deleted (409, naming where).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from ..db import ModelProvider, ProviderModel
from ..db import repositories as repo
from ..model_providers import (
    KEY_HOST_CHANGED,
    MAX_PROVIDERS,
    ProviderCreate,
    ProviderInput,
    check_provider,
    key_follows_new_host,
    provider_uses,
)
from ..runtime import Daemon
from .deps import get_daemon

router = APIRouter(prefix="/api/model-providers", tags=["model-providers"])


async def _require(daemon: Daemon, name: str) -> ModelProvider:
    provider = await repo.get_model_provider(daemon.db, name)
    if provider is None:
        raise HTTPException(status_code=404, detail=f"no model provider named {name!r}")
    return provider


async def _save(daemon: Daemon, name: str, body: ProviderInput) -> ModelProvider:
    return await repo.save_model_provider(
        daemon.db,
        name=name,
        label=body.label,
        base_url=body.base_url,
        models=[ProviderModel(**m.model_dump()) for m in body.models],
        api_key=body.api_key,
        clear_key=body.clear_key,
        offpeak=body.offpeak,
    )


@router.get("")
async def list_model_providers(daemon: Daemon = Depends(get_daemon)) -> list[ModelProvider]:
    """Every provider of the registry (at most :data:`MAX_PROVIDERS`), keys left out."""
    return (await repo.list_model_providers(daemon.db))[:MAX_PROVIDERS]


@router.post("", status_code=201)
async def create_model_provider(
    body: ProviderCreate, daemon: Daemon = Depends(get_daemon)
) -> ModelProvider:
    if await repo.get_model_provider(daemon.db, body.name) is not None:
        raise HTTPException(
            status_code=409, detail=f"a model provider named {body.name!r} exists already"
        )
    if len(await repo.list_model_providers(daemon.db)) >= MAX_PROVIDERS:
        raise HTTPException(
            status_code=409, detail=f"the registry holds at most {MAX_PROVIDERS} providers"
        )
    if body.clear_key:
        raise HTTPException(status_code=422, detail="a new provider has no key to clear")
    return await _save(daemon, body.name, body)


@router.put("/{name}")
async def update_model_provider(
    name: str, body: ProviderInput, daemon: Daemon = Depends(get_daemon)
) -> ModelProvider:
    """Replace the provider's settings; an omitted key keeps the stored one, but only for the
    same scheme, host and port (else 422: the key must be entered again or removed)."""
    if key_follows_new_host(await _require(daemon, name), body):
        raise HTTPException(status_code=422, detail=KEY_HOST_CHANGED)
    return await _save(daemon, name, body)


@router.delete("/{name}")
async def delete_model_provider(
    name: str, daemon: Daemon = Depends(get_daemon)
) -> dict[str, str]:
    await _require(daemon, name)
    uses = await provider_uses(daemon.db, name)
    if uses:
        raise HTTPException(
            status_code=409,
            detail=(
                f"the model provider {name!r} is still used by {', '.join(uses)}: choose "
                "other models there first"
            ),
        )
    await repo.delete_model_provider(daemon.db, name)
    return {"deleted": name}


@router.post("/{name}/check")
async def check_model_provider(
    name: str, daemon: Daemon = Depends(get_daemon)
) -> dict[str, Any]:
    """Whether the provider's endpoint answers with its key, and which of its models it lists."""
    provider = await _require(daemon, name)
    key = await repo.model_provider_key(daemon.db, name)
    return await check_provider(provider, key)
