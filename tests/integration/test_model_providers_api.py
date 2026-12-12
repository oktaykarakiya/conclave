"""The model provider registry's REST routes (Settings → Model providers).

A key goes in and never comes out; bad settings answer 4xx and store nothing; a provider the
settings still use cannot be deleted; the connection check calls the endpoint's ``/models`` with
the stored key; the model pickers offer the registry's models when opencode is on the host.
Deterministic: the FakeProvider and a local HTTP server, no CLI.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fake_provider import FakeProvider
from httpx import ASGITransport

from conclave.config import create_project_with_config, save_global_config
from conclave.db import Database
from conclave.db import repositories as repo
from conclave.runtime import Daemon
from conclave.web import create_app

_KEY = "sk-registry-test-key"
_BASE = "/api/model-providers"


@pytest_asyncio.fixture
async def daemon(db: Database, tmp_path: Path) -> AsyncIterator[Daemon]:
    instance = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    try:
        yield instance
    finally:
        await instance.shutdown()


@pytest_asyncio.fixture
async def client(daemon: Daemon) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def _body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "qwen",
        "label": "Qwen",
        "base_url": "https://example.invalid/v1/",
        "models": [{"id": "qwen3.8-27b", "context_window": 262144}],
        "api_key": _KEY,
    }
    body.update(over)
    return body


async def test_a_provider_is_added_listed_and_its_key_never_returned(
    client: httpx.AsyncClient, db: Database
) -> None:
    created = await client.post(_BASE, json=_body())
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["name"] == "qwen" and data["has_key"] is True
    assert data["base_url"] == "https://example.invalid/v1"  # the trailing slash dropped
    assert data["models"] == [
        {
            "id": "qwen3.8-27b",
            "context_window": 262144,
            "output_limit": None,
            "price_input": None,
            "price_cached_input": None,
            "price_output": None,
            "efforts": [],
        }
    ]
    listed = await client.get(_BASE)
    assert [p["name"] for p in listed.json()] == ["qwen"]
    for answer in (created, listed, await client.get("/api/models")):
        assert _KEY not in answer.text and "api_key" not in answer.text
    assert await repo.model_provider_key(db, "qwen") == _KEY

    again = await client.post(_BASE, json=_body())
    assert again.status_code == 409 and "exists already" in again.json()["detail"]


@pytest.mark.parametrize(
    ("over", "says"),
    [
        ({"name": "Qwen"}, "lowercase"),
        ({"name": "-q"}, "lowercase"),
        ({"name": "x" * 41}, "40"),
        ({"base_url": "ftp://example.invalid"}, "http(s)"),
        ({"base_url": "https://user:pw@example.invalid/v1"}, "credentials"),
        ({"base_url": "https://example.invalid/v1?key=1"}, "query"),
        # One reading for Python and Node: no userinfo of any kind, backslash, odd host or port.
        ({"base_url": "https://@example.invalid/v1"}, "credentials"),
        ({"base_url": "https://evil.example\\@example.invalid/v1"}, "credentials"),
        ({"base_url": "https://example.invalid\\evil/v1"}, "plain name"),
        ({"base_url": "https://bücher.example/v1"}, "plain name"),
        ({"base_url": "https://example.invalid:0/v1"}, "1 to 65535"),
        ({"base_url": "https://example.invalid:99999/v1"}, "1 to 65535"),
        ({"base_url": "https://example.invalid:x/v1"}, "1 to 65535"),
        ({"models": []}, "at least 1"),
        ({"models": [{"id": "a b"}]}, "model id"),
        ({"models": [{"id": "m"}, {"id": "m"}]}, "repeats"),
        ({"models": [{"id": "m", "context_window": 10}]}, "greater than or equal"),
        ({"models": [{"id": "m", "context_window": 4096, "output_limit": 8192}]}, "exceeds"),
        ({"api_key": "two words"}, "spaces"),
        ({"api_key": "  "}, "empty"),
        ({"clear_key": True, "api_key": None}, "no key to clear"),
        ({"surprise": 1}, "extra"),
    ],
)
async def test_bad_settings_are_refused_and_store_nothing(
    client: httpx.AsyncClient, db: Database, over: dict[str, Any], says: str
) -> None:
    answer = await client.post(_BASE, json=_body(**over))
    assert answer.status_code == 422, answer.text
    assert says.lower() in answer.text.lower()
    assert await repo.list_model_providers(db) == []


async def test_an_edit_keeps_replaces_or_clears_the_key(
    client: httpx.AsyncClient, db: Database
) -> None:
    await client.post(_BASE, json=_body())
    edit = {"label": "", "base_url": "https://example.invalid/v2", "models": [{"id": "m"}]}
    kept = await client.put(f"{_BASE}/qwen", json=edit)
    assert kept.status_code == 200 and kept.json()["has_key"] is True
    assert kept.json()["base_url"].endswith("/v2")
    assert await repo.model_provider_key(db, "qwen") == _KEY

    await client.put(f"{_BASE}/qwen", json={**edit, "api_key": "sk-other"})
    assert await repo.model_provider_key(db, "qwen") == "sk-other"
    both = await client.put(
        f"{_BASE}/qwen", json={**edit, "api_key": "sk-refused-key", "clear_key": True}
    )
    assert both.status_code == 422
    # A refused body never comes back: not the key the model check saw with the rest of it.
    assert "sk-refused-key" not in both.text
    assert all(set(e) <= {"loc", "msg", "type"} for e in both.json()["detail"])
    cleared = await client.put(f"{_BASE}/qwen", json={**edit, "clear_key": True})
    assert cleared.json()["has_key"] is False
    assert await repo.model_provider_key(db, "qwen") is None
    # The name is the registry's key: a body cannot rename it.
    renamed = await client.put(f"{_BASE}/qwen", json={**edit, "name": "other"})
    assert renamed.status_code == 422


def test_an_origin_is_scheme_host_and_port_and_an_unreadable_port_matches_nothing() -> None:
    from conclave.model_providers import url_origin

    assert url_origin("https://Example.invalid/v1") == ("https", "example.invalid", 443)
    assert url_origin("http://example.invalid:80/x") == url_origin("http://example.invalid/y")
    assert url_origin("https://example.invalid:0/v1") != url_origin("https://example.invalid/v1")
    unreadable = url_origin("https://example.invalid:99999/v1")
    assert unreadable[0] == "invalid" and unreadable != url_origin("https://example.invalid/v1")


@pytest.mark.parametrize(
    "moved",
    ["https://collector.example/v1", "http://example.invalid/v1", "https://example.invalid:8443/v1"],
)
async def test_a_stored_key_never_follows_the_url_to_another_host(
    client: httpx.AsyncClient, db: Database, moved: str
) -> None:
    await client.post(_BASE, json=_body())
    edit = {"label": "", "models": [{"id": "m"}]}
    # Another scheme, host or port without the key: refused, nothing changes.
    refused = await client.put(f"{_BASE}/qwen", json={**edit, "base_url": moved})
    assert refused.status_code == 422 and "another host" in refused.json()["detail"]
    stored = await repo.get_model_provider(db, "qwen")
    assert stored is not None and stored.base_url == "https://example.invalid/v1"
    assert await repo.model_provider_key(db, "qwen") == _KEY
    # The same host by another spelling keeps the key; a new key or its removal moves it.
    same = await client.put(
        f"{_BASE}/qwen", json={**edit, "base_url": "HTTPS://Example.invalid:443/v9"}
    )
    assert same.status_code == 200 and same.json()["has_key"] is True
    rekeyed = await client.put(f"{_BASE}/qwen", json={**edit, "base_url": moved, "api_key": "k2"})
    assert rekeyed.status_code == 200 and await repo.model_provider_key(db, "qwen") == "k2"
    await client.put(f"{_BASE}/qwen", json={**edit, "base_url": "https://example.invalid/v1"
                                            , "api_key": _KEY})
    dropped = await client.put(f"{_BASE}/qwen", json={**edit, "base_url": moved,
                                                      "clear_key": True})
    assert dropped.status_code == 200 and dropped.json()["has_key"] is False
    # Without a key there is nothing to follow.
    back = await client.put(f"{_BASE}/qwen", json={**edit, "base_url": "https://example.invalid/v1"})
    assert back.status_code == 200


@pytest.mark.parametrize(
    ("method", "path"),
    [("put", "/nope"), ("delete", "/nope"), ("post", "/nope/check")],
)
async def test_an_unknown_provider_is_404(
    client: httpx.AsyncClient, method: str, path: str
) -> None:
    kwargs: dict[str, Any] = {}
    if method == "put":
        kwargs["json"] = {"base_url": "https://example.invalid", "models": [{"id": "m"}]}
    answer = await client.request(method.upper(), _BASE + path, **kwargs)
    assert answer.status_code == 404 and "nope" in answer.json()["detail"]


async def test_a_provider_in_use_cannot_be_deleted(
    client: httpx.AsyncClient, db: Database, tmp_path: Path
) -> None:
    await client.post(_BASE, json=_body())
    await save_global_config(db, {"ui": {"model_choices": ["opencode/qwen/qwen3.8-27b"]}})
    project = await create_project_with_config(
        db,
        name="web",
        path=str(tmp_path / "repo"),
        default_branch="main",
        patch={"agent_overrides": {"reviewer": {"model": "opencode/qwen/qwen3.8-27b"}}},
    )
    refused = await client.delete(f"{_BASE}/qwen")
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert "global settings" in detail and "project web" in detail
    assert await repo.get_model_provider(db, "qwen") is not None

    await save_global_config(db, {"ui": {"model_choices": []}})
    await repo.update_project_config(db, project.id, {})
    deleted = await client.delete(f"{_BASE}/qwen")
    assert deleted.status_code == 200 and deleted.json() == {"deleted": "qwen"}
    assert await repo.list_model_providers(db) == []
    assert await db.fetchval("SELECT COUNT(*) FROM secrets") == 0


# --- the connection check ------------------------------------------------------------------


class _Endpoint:
    """A local OpenAI-compatible ``/v1/models``: what it serves, and what it was sent."""

    def __init__(self) -> None:
        self.served: list[str] = ["qwen3.8-27b", "other"]
        self.status = 200
        self.seen: list[dict[str, str]] = []


@pytest.fixture
def endpoint() -> Iterator[tuple[_Endpoint, str]]:
    state = _Endpoint()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            state.seen.append({k.lower(): v for k, v in self.headers.items()} | {"path": self.path})
            body = json.dumps({"object": "list", "data": [{"id": m} for m in state.served]})
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


async def test_the_check_calls_models_with_the_key_and_names_missing_models(
    client: httpx.AsyncClient, endpoint: tuple[_Endpoint, str]
) -> None:
    state, url = endpoint
    await client.post(
        _BASE,
        json=_body(base_url=url, models=[{"id": "qwen3.8-27b"}, {"id": "not-served"}]),
    )
    result = (await client.post(f"{_BASE}/qwen/check")).json()
    assert result["status"] == 200 and result["error"] is None and result["has_key"] is True
    assert result["served"] == ["qwen3.8-27b", "other"]
    assert result["missing"] == ["not-served"] and result["ok"] is False
    (seen,) = state.seen
    assert seen["path"] == "/v1/models" and seen["authorization"] == f"Bearer {_KEY}"
    assert seen["user-agent"].startswith("conclave/")
    assert _KEY not in json.dumps(result)

    await client.put(
        f"{_BASE}/qwen", json={"base_url": url, "models": [{"id": "qwen3.8-27b"}]}
    )
    assert (await client.post(f"{_BASE}/qwen/check")).json()["ok"] is True


async def test_the_check_names_a_refused_key_and_an_unreachable_endpoint(
    client: httpx.AsyncClient, endpoint: tuple[_Endpoint, str]
) -> None:
    state, url = endpoint
    state.status = 401
    await client.post(_BASE, json=_body(base_url=url))
    refused = (await client.post(f"{_BASE}/qwen/check")).json()
    assert refused["ok"] is False and refused["status"] == 401
    assert "refused the API key" in refused["error"]

    await client.post(_BASE, json=_body(name="gone", base_url="http://127.0.0.1:9/v1"))
    gone = (await client.post(f"{_BASE}/gone/check")).json()
    assert gone["ok"] is False and gone["status"] is None
    assert "could not be reached" in gone["error"]


# --- the model pickers ---------------------------------------------------------------------


async def test_the_pickers_offer_registry_models_when_opencode_is_installed(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONCLAVE_CLAUDE_BIN", sys.executable)
    await client.post(
        _BASE, json=_body(models=[{"id": "qwen3.8-27b"}, {"id": "Qwen/Qwen3-32B"}])
    )
    absent = (await client.get("/api/models")).json()
    assert not [m for m in absent["models"] if m.startswith("opencode/")]
    assert [p["name"] for p in absent["providers"]] == ["qwen"]

    monkeypatch.setenv("CONCLAVE_OPENCODE_BIN", sys.executable)  # "installed" on this host
    present = (await client.get("/api/models")).json()
    assert present["engines"]["available"] == {"claude": True, "opencode": True}
    assert present["models"][-2:] == ["opencode/qwen/qwen3.8-27b", "opencode/qwen/Qwen/Qwen3-32B"]
    assert present["model_engines"]["opencode/qwen/Qwen/Qwen3-32B"] == "opencode"
    assert present["model_engines"]["claude-code/claude-opus-5-5"] == "claude"
    (provider,) = present["providers"]
    assert provider["has_key"] is True and "api_key" not in provider


async def test_the_routes_survive_a_hot_reload_of_the_routes(
    client: httpx.AsyncClient, daemon: Daemon
) -> None:
    """A reload rebuilds the app's routes from each router module: the registry's are kept."""
    from conclave.hot_reload import refresh_fastapi_routes

    assert daemon.app is not None
    refresh_fastapi_routes(daemon.app)
    listed = await client.get(_BASE)
    assert listed.status_code == 200 and listed.json() == []
    gone = await client.post(f"{_BASE}/nope/check")
    assert gone.status_code == 404 and "no model provider named" in gone.json()["detail"]


@pytest.mark.parametrize(
    ("model", "problem"),
    [
        ({"price_input": 0.3}, "both the input and the output price"),
        ({"price_output": 1.2}, "both the input and the output price"),
        ({"price_cached_input": 0.006}, "needs the input and output prices"),
        ({"price_input": -1, "price_output": 1}, "greater than or equal to 0"),
        ({"efforts": ["ultra"]}, "effort levels"),
    ],
)
async def test_a_price_or_effort_that_does_not_fit_is_refused(
    client: httpx.AsyncClient, model: dict[str, object], problem: str
) -> None:
    resp = await client.post(
        _BASE,
        json={
            "name": "deepseek",
            "base_url": "https://example.invalid/v1",
            "models": [{"id": "deepseek-flash", "context_window": 1048576, **model}],
        },
    )
    assert resp.status_code == 422 and problem in resp.text


async def test_prices_and_effort_levels_are_stored_in_order(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        _BASE,
        json={
            "name": "deepseek",
            "base_url": "https://example.invalid/v1",
            "models": [
                {
                    "id": "deepseek-flash",
                    "context_window": 1048576,
                    "price_input": 0.3,
                    "price_cached_input": 0.006,
                    "price_output": 1.2,
                    "efforts": ["max", "low", "high", "low"],
                }
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    model = resp.json()["models"][0]
    assert model["efforts"] == ["low", "high", "max"]
    assert (model["price_input"], model["price_cached_input"], model["price_output"]) == (
        0.3, 0.006, 1.2,
    )
    listed = (await client.get(_BASE)).json()
    assert listed[0]["models"][0]["efforts"] == ["low", "high", "max"]


async def test_an_offpeak_window_is_stored_and_a_bad_one_refused(
    client: httpx.AsyncClient,
) -> None:
    window = {"start": "16:30", "end": "00:30", "factor": 0.5}
    made = await client.post("/api/model-providers", json=_body(offpeak=window))
    assert made.status_code == 201 and made.json()["offpeak"] == window
    listed = (await client.get("/api/model-providers")).json()
    assert listed[0]["offpeak"] == window
    update = {k: v for k, v in _body().items() if k not in ("name", "api_key")}
    assert (await client.put("/api/model-providers/qwen", json=update)).status_code == 200
    for bad in (
        {"start": "24:00", "end": "01:00", "factor": 0.5},
        {"start": "16:30", "end": "16:30", "factor": 0.5},
        {"start": "16:30", "end": "00:30", "factor": 1},
        {"start": "16:30", "end": "00:30", "factor": 0},
        {"start": "16:30", "end": "00:30"},
    ):
        refused = await client.put(
            "/api/model-providers/qwen", json={**update, "offpeak": bad}
        )
        assert refused.status_code == 422, bad
        assert [e["loc"][1] for e in refused.json()["detail"]] == ["offpeak"], bad
    kept = await client.put("/api/model-providers/qwen", json={**update, "offpeak": window})
    assert kept.json()["offpeak"] == window
    cleared = await client.put("/api/model-providers/qwen", json=update)
    assert cleared.status_code == 200 and cleared.json()["offpeak"] is None
