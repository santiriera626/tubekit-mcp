from __future__ import annotations

import time
from pathlib import Path

import pytest

from tubekit.api_tokens import (
    IssuedToken,
    authenticate,
    hash_token,
    issue_token,
    list_tokens,
    revoke_token,
    rotate_token,
)
from tubekit.db import make_engine


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


def test_token_has_tk_prefix_and_is_hashed_at_rest(engine) -> None:  # type: ignore[no-untyped-def]
    issued = issue_token(
        engine, name="demo", allowed_channels=["alpha"], allowed_tools=["upload_video"]
    )
    assert isinstance(issued, IssuedToken)
    assert issued.plain.startswith("tk_")
    # Only the hash is stored:
    rows = list_tokens(engine)
    assert rows[0].sha256_token == hash_token(issued.plain)
    assert rows[0].sha256_token != issued.plain


def test_authenticate_returns_record_for_valid_token(engine) -> None:  # type: ignore[no-untyped-def]
    issued = issue_token(engine, name="demo", allowed_channels=["*"], allowed_tools=["*"])
    record = authenticate(engine, issued.plain)
    assert record is not None
    assert record.token_id == issued.token_id
    assert record.scope.allows(channel="any", tool="any") is True


def test_authenticate_rejects_unknown(engine) -> None:  # type: ignore[no-untyped-def]
    assert authenticate(engine, "tk_not-a-real-token") is None


def test_authenticate_rejects_revoked(engine) -> None:  # type: ignore[no-untyped-def]
    issued = issue_token(engine, name="demo", allowed_channels=["*"], allowed_tools=["*"])
    revoke_token(engine, issued.token_id, reason="leaked")
    assert authenticate(engine, issued.plain) is None


def test_authenticate_rejects_expired(engine) -> None:  # type: ignore[no-untyped-def]
    issued = issue_token(
        engine,
        name="demo",
        allowed_channels=["*"],
        allowed_tools=["*"],
        expires_at=int(time.time()) - 1,
    )
    assert authenticate(engine, issued.plain) is None


def test_scope_is_enforced_per_channel_and_tool(engine) -> None:  # type: ignore[no-untyped-def]
    issued = issue_token(
        engine, name="demo", allowed_channels=["alpha"], allowed_tools=["validate_compliance"]
    )
    record = authenticate(engine, issued.plain)
    assert record is not None
    assert record.scope.allows(channel="alpha", tool="validate_compliance") is True
    assert record.scope.allows(channel="beta", tool="validate_compliance") is False
    assert record.scope.allows(channel="alpha", tool="upload_video") is False


def test_rotate_revokes_old_and_keeps_scopes(engine) -> None:  # type: ignore[no-untyped-def]
    first = issue_token(
        engine, name="demo", allowed_channels=["alpha"], allowed_tools=["upload_video"]
    )
    second = rotate_token(engine, first.token_id)
    assert authenticate(engine, first.plain) is None
    rotated = authenticate(engine, second.plain)
    assert rotated is not None
    assert rotated.scope.allowed_channels == ["alpha"]
    assert rotated.scope.allowed_tools == ["upload_video"]
