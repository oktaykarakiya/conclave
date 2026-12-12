"""Migration 17: the model provider registry (``model_providers``), its keys in ``secrets``."""

from __future__ import annotations

import pytest

from conclave.db import Database, ProviderModel
from conclave.db import repositories as repo


async def test_the_registry_table_exists_empty(db: Database) -> None:
    cols = {r["name"] for r in await db.fetchall("PRAGMA table_info(model_providers)")}
    # Migration 17's columns (later migrations add more, e.g. 20's offpeak_json).
    assert {
        "name", "label", "protocol", "base_url", "models_json", "secret_id", "created_at",
        "updated_at",
    } <= cols
    assert await repo.list_model_providers(db) == []


async def test_a_provider_keeps_its_key_apart_and_never_returns_it(db: Database) -> None:
    saved = await repo.save_model_provider(
        db,
        name="qwen",
        label="Qwen",
        base_url="https://example.invalid/v1",
        models=[ProviderModel(id="m", context_window=4096, output_limit=1024)],
        api_key="sk-secret",
    )
    assert saved.has_key and saved.models == [ProviderModel(id="m", context_window=4096,
                                                            output_limit=1024)]
    assert "sk-secret" not in saved.model_dump_json()
    row = await db.fetchone("SELECT * FROM model_providers WHERE name = 'qwen'")
    assert row is not None and "sk-secret" not in str(dict(row))
    assert await repo.model_provider_key(db, "qwen") == "sk-secret"

    # Saving without a key keeps it; a new key replaces it; clearing removes its secret.
    kept = await repo.save_model_provider(
        db, name="qwen", label="", base_url="https://example.invalid/v2",
        models=[ProviderModel(id="m")],
    )
    assert kept.has_key and kept.base_url.endswith("/v2") and kept.created_at == saved.created_at
    await repo.save_model_provider(
        db, name="qwen", label="", base_url="https://example.invalid/v2",
        models=[ProviderModel(id="m")], api_key="sk-new",
    )
    assert await repo.model_provider_key(db, "qwen") == "sk-new"
    assert await db.fetchval("SELECT COUNT(*) FROM secrets") == 1
    cleared = await repo.save_model_provider(
        db, name="qwen", label="", base_url="https://example.invalid/v2",
        models=[ProviderModel(id="m")], clear_key=True,
    )
    assert not cleared.has_key and await repo.model_provider_key(db, "qwen") is None
    assert await db.fetchval("SELECT COUNT(*) FROM secrets") == 0


async def test_deleting_a_provider_deletes_its_key(db: Database) -> None:
    await repo.save_model_provider(
        db, name="a", label="", base_url="https://example.invalid/v1",
        models=[ProviderModel(id="m")], api_key="k",
    )
    assert await repo.delete_model_provider(db, "a")
    assert await repo.get_model_provider(db, "a") is None
    assert await db.fetchval("SELECT COUNT(*) FROM secrets") == 0
    assert not await repo.delete_model_provider(db, "a")


@pytest.mark.parametrize("models_json", ["not json", "{}", '[{"context_window": 5}]'])
async def test_a_damaged_row_still_lists(db: Database, models_json: str) -> None:
    await db.execute(
        "INSERT INTO model_providers (name, label, protocol, base_url, models_json, created_at, "
        "updated_at) VALUES ('x', '', 'openai-chat', 'https://example.invalid', ?, 't', 't')",
        (models_json,),
    )
    (provider,) = await repo.list_model_providers(db)
    assert provider.name == "x" and provider.models == []
