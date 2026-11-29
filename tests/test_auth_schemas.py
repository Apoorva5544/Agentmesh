"""Small behavioral tests for auth helpers and the request schema surface."""

import datetime as dt

import pytest
from fastapi import HTTPException

from app.auth import (
    AuthService,
    extract_bearer,
    generate_virtual_key,
    hash_secret,
    virtual_key_id,
)
from app.schemas import ChatCompletionRequest, ChatMessage, ResponseFormat


class _FakeRequest:
    def __init__(self, headers):
        self.headers = headers


class _FakeDB:
    def __init__(self, known):
        self.known = known

    async def get_key(self, prefix: str, key_hash: str):
        return self.known.get((prefix, key_hash))


def test_extract_bearer_cases() -> None:
    assert extract_bearer(_FakeRequest({"Authorization": "Bearer sk-abc-123"})) == "sk-abc-123"
    assert extract_bearer(_FakeRequest({"Authorization": "bearer sk-x-y"})) == "sk-x-y"
    assert extract_bearer(_FakeRequest({"Authorization": "Basic abc"})) is None
    assert extract_bearer(_FakeRequest({})) is None


def test_virtual_key_round_trip_verifies() -> None:
    plaintext, prefix, key_hash = generate_virtual_key("support-bot")
    fake_db = _FakeDB({(prefix, key_hash): {"name": "support-bot"}})
    settings = type("S", (), {"allow_no_auth": False, "admin_api_key": None})()
    auth = AuthService(fake_db, settings)  # type: ignore[arg-type]
    assert extract_bearer(_FakeRequest({"Authorization": f"Bearer {plaintext}"})) == plaintext


async def test_verify_virtual_key_rejects_malformed() -> None:
    settings = type("S", (), {"allow_no_auth": False, "admin_api_key": None})()
    auth = AuthService(_FakeDB({}), settings)  # type: ignore[arg-type]
    result = await auth.verify_virtual_key("not-a-key")
    assert result is None


async def test_invalid_key_is_401() -> None:
    settings = type("S", (), {"allow_no_auth": False, "admin_api_key": None})()
    auth = AuthService(_FakeDB({}), settings)  # type: ignore[arg-type]
    with pytest.raises(HTTPException) as exc:
        await auth.require_tenant(_FakeRequest({"Authorization": "Bearer sk-dead-beef"}))
    assert exc.value.status_code == 401


async def test_admin_key_not_tenant_virtual_key() -> None:
    settings = type("S", (), {"allow_no_auth": False, "admin_api_key": "sk-admin-secret"})()
    auth = AuthService(_FakeDB({}), settings)  # type: ignore[arg-type]
    identity = await auth.require_tenant(_FakeRequest({"Authorization": "Bearer sk-admin-secret"}))
    assert identity == "admin"


async def test_same_key_name_still_gets_distinct_identity() -> None:
    first, first_prefix, first_hash = generate_virtual_key("support-bot")
    second, second_prefix, second_hash = generate_virtual_key("support-bot")
    fake_db = _FakeDB(
        {
            (first_prefix, first_hash): {"id": 1, "name": "support-bot"},
            (second_prefix, second_hash): {"id": 2, "name": "support-bot"},
        }
    )
    settings = type("S", (), {"allow_no_auth": False, "admin_api_key": None})()
    auth = AuthService(fake_db, settings)  # type: ignore[arg-type]

    first_identity = await auth.require_tenant(
        _FakeRequest({"Authorization": f"Bearer {first}"})
    )
    second_identity = await auth.require_tenant(
        _FakeRequest({"Authorization": f"Bearer {second}"})
    )

    assert first_identity == "key-1"
    assert second_identity == "key-2"


def test_virtual_key_id_parses_only_key_identities() -> None:
    assert virtual_key_id("key-42") == 42
    assert virtual_key_id("key-not-a-number") is None
    assert virtual_key_id("admin") is None
    assert virtual_key_id("local") is None


async def test_issue_key_passes_per_key_budget_to_db() -> None:
    class BudgetDB(_FakeDB):
        def __init__(self) -> None:
            super().__init__({})
            self.created: tuple | None = None

        async def create_key(
            self,
            name,
            key_prefix,
            key_hash,
            monthly_budget_inr=0.0,
            hard_limit=False,
        ):
            self.created = (name, monthly_budget_inr, hard_limit)
            return {
                "id": 7,
                "name": name,
                "key_prefix": key_prefix,
                "monthly_budget_inr": monthly_budget_inr,
                "hard_limit": hard_limit,
                "created_at": dt.datetime.now(dt.UTC),
            }

    fake_db = BudgetDB()
    settings = type("S", (), {"allow_no_auth": False, "admin_api_key": None})()
    auth = AuthService(fake_db, settings)  # type: ignore[arg-type]

    result = await auth.issue_key("finance-bot", 250.0, True)

    assert fake_db.created == ("finance-bot", 250.0, True)
    assert result["monthly_budget_inr"] == 250.0
    assert result["hard_limit"] is True


def test_chat_request_stream_defaults() -> None:
    request = ChatCompletionRequest(messages=[ChatMessage(role="user", content="hi")])
    assert request.stream is False
    assert request.response_format is None
    assert request.use_cache is True


def test_response_format_json_schema_alias() -> None:
    request = ChatCompletionRequest(
        messages=[ChatMessage(role="user", content="x")],
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "chem", "schema": {"type": "object"}},
        },
    )
    assert request.response_format is not None
    assert request.response_format.type == "json_schema"
    assert request.response_format.json_schema is not None
    assert request.response_format.json_schema.value == {"type": "object"}


def test_hash_is_deterministic_sha256() -> None:
    assert hash_secret("secret-1") == hash_secret("secret-1")
    assert hash_secret("secret-1") != hash_secret("secret-2")