"""The model provider registry (Settings → Model providers): what a provider's settings may be,
which settings use it, and whether its endpoint answers.

A provider is an OpenAI-compatible chat completions endpoint (``base_url``, e.g.
``https://example.com/v1``) with the models it serves, each with its context window and
optionally its output limit, its price (USD per million tokens, so usage shows a cost) and the
reasoning effort levels the endpoint accepts (``reasoning_effort``, so a seat's effort reaches
it); opencode workers use them as ``opencode/<name>/<model>``. Its key is kept in the
``secrets`` table and never returned: the API and the UI only say whether one is stored.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import __version__
from .config import PROVIDER_MODEL_RE, PROVIDER_NAME_RE, Effort, resolve_project_config
from .db import Database, ModelProvider, OffPeak
from .db import repositories as repo
from .providers.sandbox import configured_models

# The effort levels a registry model may accept, lowest first (the configurable ones).
EFFORT_LEVELS: tuple[str, ...] = tuple(e.value for e in Effort)
# The registry holds at most this many providers (the list endpoint is bounded by it).
MAX_PROVIDERS = 50
_CHECK_TIMEOUT_S = 20.0
_CHECK_MAX_IDS = 200
# Some endpoints refuse a client without a usual User-Agent (Python's own is refused often).
_USER_AGENT = f"conclave/{__version__}"


class ProviderModelInput(BaseModel):
    """One model of a provider: its id at the provider and its limits in tokens."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=160)
    context_window: int = Field(default=131072, ge=1024, le=10_000_000)
    output_limit: int | None = Field(default=None, ge=256, le=10_000_000)
    # USD per million tokens. Input and output come together; the cached-input price needs them.
    price_input: float | None = Field(default=None, ge=0, le=10_000)
    price_cached_input: float | None = Field(default=None, ge=0, le=10_000)
    price_output: float | None = Field(default=None, ge=0, le=10_000)
    # The reasoning effort levels the endpoint accepts (sent as its reasoning_effort).
    efforts: list[str] = Field(default_factory=list, max_length=len(EFFORT_LEVELS))

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        value = value.strip()
        if not PROVIDER_MODEL_RE.match(value):
            raise ValueError(
                f"model id {value!r}: letters, digits and . _ : / @ + - only, starting with a "
                "letter or digit"
            )
        return value

    @field_validator("efforts")
    @classmethod
    def _check_efforts(cls, value: list[str]) -> list[str]:
        unknown = [level for level in value if level not in EFFORT_LEVELS]
        if unknown:
            raise ValueError(
                f"effort levels {unknown}: each one of {', '.join(EFFORT_LEVELS)}"
            )
        return [level for level in EFFORT_LEVELS if level in value]  # once each, lowest first

    @model_validator(mode="after")
    def _check_limits(self) -> ProviderModelInput:
        if self.output_limit is not None and self.output_limit > self.context_window:
            raise ValueError(
                f"model {self.id}: the output limit ({self.output_limit}) exceeds the context "
                f"window ({self.context_window})"
            )
        if (self.price_input is None) != (self.price_output is None):
            raise ValueError(
                f"model {self.id}: give both the input and the output price, or neither"
            )
        if self.price_cached_input is not None and self.price_input is None:
            raise ValueError(
                f"model {self.id}: a cached-input price needs the input and output prices"
            )
        return self


class ProviderInput(BaseModel):
    """A provider's settings as the UI saves them. ``api_key`` replaces the stored key when given;
    ``clear_key`` removes it; with neither the stored key is kept."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", max_length=80)
    base_url: str = Field(min_length=1, max_length=500)
    models: list[ProviderModelInput] = Field(min_length=1, max_length=50)
    api_key: str | None = Field(default=None, max_length=4096)
    clear_key: bool = False
    # Its models' prices are lower in this daily UTC window (None: never).
    offpeak: OffPeak | None = None

    @field_validator("label")
    @classmethod
    def _strip_label(cls, value: str) -> str:
        return value.strip()

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(
                "the base URL must be an http(s) URL with a host, e.g. https://example.com/v1"
            )
        if "@" in parts.netloc:
            raise ValueError("the base URL must not hold credentials: put the key in API key")
        if parts.query or parts.fragment or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError("the base URL must have no query, fragment or spaces")
        # One reading for every parser (Python here, Node in opencode): no backslash, a plain
        # host name or IP address, a port from 1 to 65535.
        if "\\" in value or "%" in parts.netloc or not _HOST.fullmatch(parts.hostname):
            raise ValueError(
                "the base URL's host must be a plain name or IP address (letters, digits, -, _ "
                "and .; an international name in its xn-- form)"
            )
        try:
            port = parts.port
        except ValueError:
            port = 0
        if port == 0 or (port is not None and port > 65535):
            raise ValueError("the base URL's port must be a number from 1 to 65535")
        return value

    @field_validator("api_key")
    @classmethod
    def _check_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("the API key is empty: leave it out to keep the stored one")
        if any(c.isspace() for c in value):
            raise ValueError("the API key must have no spaces or line breaks")
        return value

    @model_validator(mode="after")
    def _check_models(self) -> ProviderInput:
        ids = [m.id for m in self.models]
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        if repeated:
            raise ValueError(f"each model is listed once: {', '.join(repeated)} repeats")
        if self.api_key is not None and self.clear_key:
            raise ValueError("give a new API key or clear the stored one, not both")
        return self


class ProviderCreate(ProviderInput):
    """A new provider: its settings and its registry name."""

    name: str = Field(min_length=1, max_length=40)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        value = value.strip()
        if not PROVIDER_NAME_RE.match(value):
            raise ValueError(
                f"name {value!r}: lowercase letters, digits and -, starting with a letter or "
                "digit, at most 40 characters"
            )
        return value


# A base URL's host: a name or IPv4 address, or an IPv6 address (urlsplit drops its brackets).
_HOST = re.compile(r"[a-z0-9]([a-z0-9._-]*[a-z0-9])?|[0-9a-f:.]*:[0-9a-f:.]*")

# Why an update that moves a provider to another host must bring its key (or drop it).
KEY_HOST_CHANGED = (
    "the base URL now names another host: enter the API key again, or remove the stored key "
    "(a stored key is only ever sent to the host it was entered for)"
)


def url_origin(url: str) -> tuple[str, str, int | None]:
    """The scheme, host and port of *url*, lowercased, with the scheme's default port (pure). A
    URL whose port cannot be read is an origin of its own: it matches no other."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        return "invalid", url, None
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return scheme, (parts.hostname or "").lower(), port


def key_follows_new_host(current: ModelProvider, update: ProviderInput) -> bool:
    """Whether saving *update* over *current* would keep a stored key for another host: the
    base URL's scheme, host or port changes and the update neither gives a key nor drops it."""
    return (
        current.has_key
        and update.api_key is None
        and not update.clear_key
        and url_origin(current.base_url) != url_origin(update.base_url)
    )


async def provider_uses(db: Database, name: str) -> list[str]:
    """Where the settings use a model of the provider *name*: ``global settings`` and each
    project (by name) whose effective config dispatches with or offers one."""
    prefix = f"opencode/{name}/"

    def uses(config: Any) -> bool:
        models = [*configured_models(config), *config.ui.model_choices]
        return any(model.startswith(prefix) for model in models)

    found: list[str] = []
    if uses(await resolve_project_config(db, None)):
        found.append("global settings")
    for project in await repo.list_projects(db):
        if uses(await resolve_project_config(db, project)):
            found.append(f"project {project.name}")
    return found


def _get_models(base_url: str, key: str | None) -> tuple[int | None, Any, str | None]:
    """``(status, json, error)`` of ``GET <base_url>/models`` (blocking)."""
    request = urllib.request.Request(f"{base_url}/models", method="GET")
    request.add_header("User-Agent", _USER_AGENT)
    request.add_header("Accept", "application/json")
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(request, timeout=_CHECK_TIMEOUT_S) as response:
            body = response.read(2_000_000)
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code, None, f"the endpoint answered {exc.code} {exc.reason}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return None, None, f"the endpoint could not be reached: {reason}"
    try:
        return status, json.loads(body), None
    except ValueError:
        return status, None, "the endpoint's /models answer is not JSON"


async def check_provider(provider: ModelProvider, key: str | None) -> dict[str, Any]:
    """Whether *provider*'s endpoint answers ``GET /models`` with its key, how fast, and which of
    its models it serves (``served``) or does not list (``missing``)."""
    started = time.monotonic()
    status, data, error = await asyncio.to_thread(_get_models, provider.base_url, key)
    latency_ms = int((time.monotonic() - started) * 1000)
    served: list[str] = []
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        served = [
            str(item["id"])
            for item in data["data"]
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ][:_CHECK_MAX_IDS]
    elif error is None:
        error = "the endpoint's /models answer lists no models"
    configured = [m.id for m in provider.models]
    missing = [m for m in configured if served and m not in served]
    if status in (401, 403):
        error = f"the endpoint refused the API key ({status}): check the key"
    return {
        "ok": error is None and not missing,
        "status": status,
        "latency_ms": latency_ms,
        "served": served,
        "missing": missing,
        "has_key": key is not None,
        "error": error,
    }
