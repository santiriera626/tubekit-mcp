from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from tubekit.db import make_engine
from tubekit.oauth.master_key import generate_master_key, load_master_key
from tubekit.oauth.sqlite_fernet import SqliteFernetTokenStore, rotate_master_key
from tubekit.oauth.store import TokenStore, fingerprint


@pytest.fixture
def engine_and_fernet(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    engine = make_engine(str(db_path))
    key_path = tmp_path / "master.key"
    generate_master_key(key_path)
    fernet = load_master_key(key_path)
    return engine, fernet, key_path


def test_satisfies_protocol(engine_and_fernet) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    store: TokenStore = SqliteFernetTokenStore(engine, fernet)
    assert isinstance(store, TokenStore)


def test_round_trip_encrypts_at_rest(engine_and_fernet) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        refresh_token="1//super-secret",
        scopes=["s"],
    )
    # At rest the value is ciphertext, never the plaintext token:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT encrypted_refresh_token, encrypted_token_fp FROM oauth_credentials")
        ).one()
    assert b"super-secret" not in bytes(row[0])
    assert row[1] == fingerprint("1//super-secret")
    # And get() decrypts it back:
    cred = store.get("alpha")
    assert cred is not None
    assert cred.refresh_token == "1//super-secret"


def test_undecryptable_ciphertext_is_a_typed_error_not_a_crypto_traceback(  # type: ignore[no-untyped-def]
    engine_and_fernet,
) -> None:
    """A tampered row must surface as CredentialUndecryptable, not raw InvalidToken.

    ``get()`` runs on every metered request (oauth_preflight + client provider);
    an unmapped ``cryptography.fernet.InvalidToken`` escapes to a JSON-RPC -32603
    with a crypto traceback — indistinguishable from a server bug, with no
    remediation. This is the exact production failure after restoring a DB whose
    master.key does not match.
    """
    from tubekit.oauth.errors import CredentialUndecryptable

    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(
        channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
        refresh_token="1//x", scopes=["s"],
    )
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE oauth_credentials SET encrypted_refresh_token = :junk"),
            {"junk": b"gAAAAA-not-a-valid-token"},
        )
    with pytest.raises(CredentialUndecryptable) as ei:
        store.get("alpha")
    assert ei.value.channel_alias == "alpha"


def test_wrong_master_key_is_a_typed_error(engine_and_fernet, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """A valid ciphertext under ANOTHER key (restored backup) maps the same way."""
    from tubekit.oauth.errors import CredentialUndecryptable

    engine, fernet, _ = engine_and_fernet
    SqliteFernetTokenStore(engine, fernet).put(
        channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
        refresh_token="1//x", scopes=["s"],
    )
    other_key = tmp_path / "other.key"
    generate_master_key(other_key)
    mismatched = SqliteFernetTokenStore(engine, load_master_key(other_key))
    with pytest.raises(CredentialUndecryptable):
        mismatched.get("alpha")


def test_credential_undecryptable_maps_to_precondition_failed() -> None:
    """to_tool_error must give the operator the dual remediation, not re-raise."""
    from tubekit.oauth.errors import CredentialUndecryptable
    from tubekit.services.errors import to_tool_error

    failure = to_tool_error(CredentialUndecryptable(channel_alias="alpha"))
    assert failure.error.code.value == "precondition_failed"
    assert failure.error.details["channel_alias"] == "alpha"
    text_all = (failure.error.message + str(failure.error.details)).lower()
    assert "master" in text_all  # names the real suspect, not just "re-auth"


def test_rotate_token_emits_audit_with_fps_only(engine_and_fernet, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    appended: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.oauth.sqlite_fernet.append_event",
        lambda engine, **kw: appended.append(kw) or 1,  # type: ignore[func-returns-value]
    )
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        refresh_token="1//old",
        scopes=["s"],
    )
    old_fp, new_fp = store.rotate("alpha", new_refresh_token="1//new")
    assert old_fp == fingerprint("1//old")
    assert new_fp == fingerprint("1//new")
    evt = next(e for e in appended if e["event_type"] == "oauth.token_refreshed")
    assert evt["payload"] == {"old_token_fp": old_fp, "new_token_fp": new_fp}
    assert "1//old" not in str(evt) and "1//new" not in str(evt)


def test_rotate_token_lands_a_real_row_in_the_hash_chain(engine_and_fernet) -> None:  # type: ignore[no-untyped-def]
    """The audit test above monkeypatches append_event — the very writer it
    claims to verify. This one lets the REAL row land and holds the chain to it:
    the per-token rotation trail must exist in audit_events and verify."""
    from tubekit.audit.verify import verify_chain

    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(
        channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
        refresh_token="1//old", scopes=["s"],
    )
    old_fp, new_fp = store.rotate("alpha", new_refresh_token="1//new")

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT channel_alias, channel_id, actor_type, payload_json "
                "FROM audit_events WHERE event_type = 'oauth.token_refreshed'"
            )
        ).one()
    assert row.channel_alias == "alpha"
    assert row.channel_id == "UC1234567890"
    assert row.actor_type == "system"
    assert old_fp in row.payload_json and new_fp in row.payload_json
    assert "1//old" not in row.payload_json and "1//new" not in row.payload_json
    assert verify_chain(engine).ok is True


def test_revoke_hides_credential(engine_and_fernet) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        refresh_token="1//abc",
        scopes=["s"],
    )
    store.revoke("alpha")
    assert store.get("alpha") is None


def test_rotate_master_key_reencrypts_every_row(engine_and_fernet, tmp_path) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
              refresh_token="1//a", scopes=["s"])
    store.put(channel_alias="beta", channel_id="UC0987654321", gcp_project_id="p",
              refresh_token="1//b", scopes=["s"])

    new_key_path = tmp_path / "new.key"
    generate_master_key(new_key_path)
    new_fernet = load_master_key(new_key_path)

    rotate_master_key(engine, old_fernet=fernet, new_fernet=new_fernet)

    # Old key can no longer decrypt; new key can:
    new_store = SqliteFernetTokenStore(engine, new_fernet)
    assert new_store.get("alpha").refresh_token == "1//a"  # type: ignore[union-attr]
    assert new_store.get("beta").refresh_token == "1//b"  # type: ignore[union-attr]


def test_rotate_master_key_is_atomic_on_failure(engine_and_fernet, tmp_path) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
              refresh_token="1//a", scopes=["s"])

    class Boom(Exception):
        pass

    class HalfBrokenFernet:
        def encrypt(self, _data: bytes) -> bytes:
            raise Boom()

    with pytest.raises(Boom):
        rotate_master_key(engine, old_fernet=fernet, new_fernet=HalfBrokenFernet())  # type: ignore[arg-type]

    # Original key still decrypts — rollback left the row untouched:
    assert store.get("alpha").refresh_token == "1//a"  # type: ignore[union-attr]


def test_read_accessors(engine_and_fernet) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
              refresh_token="1//abc", scopes=["s"])
    assert store.get_refresh_token("alpha") == "1//abc"
    assert store.fingerprint("alpha") == fingerprint("1//abc")
    assert store.get_refresh_token("nope") is None
    assert store.fingerprint("nope") is None


# --- Master-key rotation leaves a trail (audit 2026-07-31 #1) ---------------
#
# The runbook prescribes this rotation for exactly two forensic scenarios —
# suspected key compromise, and offboarding anyone with filesystem access to
# master.key — and stated three times that it emitted a per-channel audit trail.
# It emitted nothing at all. Someone with filesystem access could read the key,
# exfiltrate every refresh token, then re-encrypt the whole table under material
# they control, and the sealed append-only chain stayed silent: `tubekit audit
# verify` exits 0 and the result is indistinguishable from "never rotated". The
# reverse hurts too — a legitimate rotation left no proof of WHEN the compromise
# window was closed.


def _rotation_rows(engine) -> list[dict[str, object]]:  # type: ignore[no-untyped-def]
    import json

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT channel_alias, channel_id, actor_type, payload_json "
                "FROM audit_events WHERE event_type = 'oauth.master_key_rotated' "
                "ORDER BY seq"
            )
        ).fetchall()
    return [
        {
            "channel_alias": r.channel_alias,
            "channel_id": r.channel_id,
            "actor_type": r.actor_type,
            **json.loads(r.payload_json),
        }
        for r in rows
    ]


def test_rotation_audits_one_row_per_channel(engine_and_fernet, tmp_path) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
              refresh_token="1//a", scopes=["s"])
    store.put(channel_alias="beta", channel_id="UC0987654321", gcp_project_id="p",
              refresh_token="1//b", scopes=["s"])

    new_key_path = tmp_path / "new.key"
    generate_master_key(new_key_path)
    rotate_master_key(engine, old_fernet=fernet, new_fernet=load_master_key(new_key_path))

    rows = _rotation_rows(engine)
    assert [r["channel_alias"] for r in rows] == ["alpha", "beta"]
    # channel_id matters: append_event binds BOTH alias and id into the row_hash,
    # so a row with channel_id=None would drop exactly the attribution the chain
    # exists to guarantee.
    assert [r["channel_id"] for r in rows] == ["UC1234567890", "UC0987654321"]
    for row in rows:
        # Groups the per-channel rows of one rotation into a single operation.
        assert row["rows_rotated"] == 2
        assert row["actor_type"] == "system"


def test_rotation_records_the_fingerprint_which_does_not_change(  # type: ignore[no-untyped-def]
    engine_and_fernet, tmp_path
) -> None:
    """The fingerprint is taken over the PLAINTEXT refresh token, so rotating the
    master key leaves it unchanged. That is why this is not an `old_fp -> new_fp`
    transition like `oauth.token_refreshed`: nothing about the grant changed, only
    the key it sits under. Recording it anyway identifies which credential each
    row is about."""
    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
              refresh_token="1//a", scopes=["s"])
    before = store.fingerprint("alpha")

    new_key_path = tmp_path / "new.key"
    generate_master_key(new_key_path)
    rotate_master_key(engine, old_fernet=fernet, new_fernet=load_master_key(new_key_path))

    assert _rotation_rows(engine)[0]["token_fp"] == before
    assert store.fingerprint("alpha") == before


def test_rotation_with_no_credentials_writes_no_rows(engine_and_fernet, tmp_path) -> None:  # type: ignore[no-untyped-def]
    engine, fernet, _ = engine_and_fernet
    new_key_path = tmp_path / "new.key"
    generate_master_key(new_key_path)

    assert rotate_master_key(engine, old_fernet=fernet,
                             new_fernet=load_master_key(new_key_path)) == 0
    assert _rotation_rows(engine) == []


def test_a_failed_rotation_audits_nothing(engine_and_fernet, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The re-encryption runs in one BEGIN IMMEDIATE transaction, so a failure
    rolls the whole thing back. The audit rows are emitted after that commit —
    both because append_event would deadlock against the held write lock, and so
    a rolled-back rotation cannot attest one that never happened."""
    engine, fernet, _ = engine_and_fernet
    store = SqliteFernetTokenStore(engine, fernet)
    store.put(channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
              refresh_token="1//a", scopes=["s"])

    wrong_key_path = tmp_path / "wrong.key"
    generate_master_key(wrong_key_path)
    unrelated = tmp_path / "unrelated.key"
    generate_master_key(unrelated)

    # Decrypting with a key the rows were never encrypted under fails per row.
    with pytest.raises(Exception):
        rotate_master_key(
            engine,
            old_fernet=load_master_key(wrong_key_path),
            new_fernet=load_master_key(unrelated),
        )

    assert _rotation_rows(engine) == []
