"""Pure-core contract for PUT /ingest/{token} (no TestClient, no SSE).

A migrated in-memory engine carries both ingest_uploads (the one-time token) and
api_tokens (the Bearer the PUT re-authenticates). The body is fed as an async
iterator so we exercise streaming/verify/publish without a real HTTP client.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from tubekit import api_tokens
from tubekit.db import make_engine
from tubekit.ingest import ledger
from tubekit.transport.auth_middleware import TokenAuthenticator
from tubekit.transport.ingest_endpoint import run_ingest_head, run_ingest_put


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


@pytest.fixture
def ingest_dir(tmp_path: Path) -> str:
    d = tmp_path / "ingest"
    d.mkdir()
    return str(d)


def _bearer(engine) -> str:  # type: ignore[no-untyped-def]
    issued = api_tokens.issue_token(
        engine, name="mm", allowed_channels=["alpha"],
        allowed_tools=["request_ingest_upload"],
    )
    return f"Bearer {issued.plain}"


async def _aiter(data: bytes, chunk: int = 64) -> AsyncIterator[bytes]:
    for i in range(0, len(data), chunk):
        yield data[i : i + chunk]


def _issue_upload(engine, *, payload: bytes):  # type: ignore[no-untyped-def]
    return ledger.issue(
        engine, channel_alias="alpha", filename="cabin.mp4",
        size_bytes=len(payload), video_sha256=hashlib.sha256(payload).hexdigest(),
        ttl_seconds=3600,
    )


@pytest.mark.asyncio
async def test_happy_path_publishes_and_completes(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    payload = b"the whole movie" * 1000
    issued = _issue_upload(engine, payload=payload)
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out.status_code == 201
    assert out.body is not None
    assert out.body["video_path"] == f"{ingest_dir}/cabin.mp4"
    assert out.body["sha256"] == hashlib.sha256(payload).hexdigest()
    # File published into the drop zone, staging cleaned.
    assert Path(ingest_dir, "cabin.mp4").read_bytes() == payload
    assert not Path(ingest_dir, ".staging", f"{issued.record.token_id}.part").exists()
    # Token consumed.
    rec = ledger.lookup(engine, plain_token=issued.plain_token)
    assert rec is not None and rec.status == "completed"


@pytest.mark.asyncio
async def test_sha256_verify_runs_off_the_event_loop_thread(  # type: ignore[no-untyped-def]
    engine, ingest_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full-file sha256 read-back must not run on the event-loop thread.

    Regression for audit finding #1 (2026-06-15): verifying a multi-GB upload by reading
    the whole staged file back would otherwise freeze the single uvicorn event loop for
    the duration. The read-back must be offloaded to a worker thread.
    """
    from tubekit.transport import ingest_endpoint

    payload = b"the whole movie" * 1000
    issued = _issue_upload(engine, payload=payload)
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}
    real_sha = ingest_endpoint._sha256_file

    def _spy(path: str) -> str:
        seen["thread"] = threading.get_ident()
        return real_sha(path)

    monkeypatch.setattr(ingest_endpoint, "_sha256_file", _spy)
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out.status_code == 201
    assert seen["thread"] != loop_thread, "sha256 read-back ran on the event-loop thread"


@pytest.mark.asyncio
async def test_publish_does_not_overwrite_different_file_is_409(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    # No-overwrite (audit #13): the single-use gate is per-token, not per-filename,
    # so a second token declaring the same filename must NOT clobber the first
    # token's already-published media (upload_video reads it by path).
    auth = TokenAuthenticator(engine)
    bearer = _bearer(engine)
    payload_a = b"AAAA" * 100
    a = _issue_upload(engine, payload=payload_a)  # filename cabin.mp4
    out_a = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=a.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload_a),
    )
    assert out_a.status_code == 201

    payload_b = b"BBBB" * 100  # same filename, different bytes
    b = _issue_upload(engine, payload=payload_b)
    out_b = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=b.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload_b),
    )
    assert out_b.status_code == 409
    # The first file is untouched; B's staged copy is cleaned and its token stays
    # pending (a 409 here is not a single-use consumption).
    assert Path(ingest_dir, "cabin.mp4").read_bytes() == payload_a
    assert not Path(ingest_dir, ".staging", f"{b.record.token_id}.part").exists()
    rec_b = ledger.lookup(engine, plain_token=b.plain_token)
    assert rec_b is not None and rec_b.status == "pending"


@pytest.mark.asyncio
async def test_publish_idempotent_when_identical_file_exists_is_200(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    # The no-overwrite guard makes an exception for byte-identical content: the
    # bytes the client wanted are already published, so it is an idempotent success
    # (200), not a 409.
    auth = TokenAuthenticator(engine)
    bearer = _bearer(engine)
    payload = b"same-movie" * 100
    a = _issue_upload(engine, payload=payload)
    out_a = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=a.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out_a.status_code == 201

    b = _issue_upload(engine, payload=payload)  # same filename, identical bytes
    out_b = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=b.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out_b.status_code == 200
    assert out_b.body is not None
    assert out_b.body["video_path"] == f"{ingest_dir}/cabin.mp4"
    assert Path(ingest_dir, "cabin.mp4").read_bytes() == payload
    assert not Path(ingest_dir, ".staging", f"{b.record.token_id}.part").exists()
    rec_b = ledger.lookup(engine, plain_token=b.plain_token)
    assert rec_b is not None and rec_b.status == "completed"


def _completed_audit_rows(engine) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
    """Every `ingest.upload_completed` row in the sealed chain, oldest first."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT actor_id, channel_alias, payload_json FROM audit_events "
                "WHERE event_type = 'ingest.upload_completed' ORDER BY seq"
            )
        ).fetchall()
    return [
        {"actor_id": r.actor_id, "channel_alias": r.channel_alias, **json.loads(r.payload_json)}
        for r in rows
    ]


@pytest.mark.asyncio
async def test_idempotent_200_writes_an_audit_row(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    """The idempotent branch consumes the one-time token, so it must leave a row.

    It was the only success path that did not: the 201 audits
    `ingest.upload_completed` and all three failure paths audit
    `ingest.upload_failed`, so the append-only chain recorded every failure and
    only one of the two successes. An operator reconstructing "which uploads did
    we broker" from the chain simply did not see these. It is reachable at will
    and legitimately — request a token for a filename already published with
    those exact bytes — and `ingest_dir` is global rather than per-channel, so
    the `video_path` handed back can point at a file another channel's token
    published. That is precisely where the attribution row matters most.
    """
    auth = TokenAuthenticator(engine)
    bearer = _bearer(engine)
    payload = b"same-movie" * 100

    a = _issue_upload(engine, payload=payload)
    await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=a.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert len(_completed_audit_rows(engine)) == 1  # the 201

    b = _issue_upload(engine, payload=payload)
    out_b = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=b.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out_b.status_code == 200

    rows = _completed_audit_rows(engine)
    assert len(rows) == 2
    assert rows[1]["token_id"] == b.record.token_id
    assert rows[1]["channel_alias"] == "alpha"
    assert rows[1]["filename"] == "cabin.mp4"


@pytest.mark.asyncio
async def test_idempotent_200_does_not_audit_when_the_token_was_already_consumed(  # type: ignore[no-untyped-def]
    engine, ingest_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit only when THIS request consumed the token.

    `mark_completed_if_pending` is the atomic single-use claim. In the race where
    a concurrent PUT already consumed the token, it returns False — and emitting
    a completion row anyway would attest a brokered upload this request did not
    perform.
    """
    auth = TokenAuthenticator(engine)
    bearer = _bearer(engine)
    payload = b"same-movie" * 100

    a = _issue_upload(engine, payload=payload)
    await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=a.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    before = len(_completed_audit_rows(engine))

    # Simulate losing the claim race: the token is no longer pending by the time
    # this request tries to consume it.
    # ingest_endpoint holds `from tubekit.ingest import ledger`, i.e. the same
    # module object, so patching the attribute here reaches the call site.
    monkeypatch.setattr(ledger, "mark_completed_if_pending", lambda *a, **k: False)
    b = _issue_upload(engine, payload=payload)
    out_b = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=b.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )

    assert out_b.status_code == 200  # the bytes are published either way
    assert len(_completed_audit_rows(engine)) == before


@pytest.mark.asyncio
async def test_lock_held_through_verify_and_publish(engine, ingest_dir, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # TOCTOU hardening (audit #12): the exclusive lock on the .part must stay held
    # across verify + claim + publish, not be dropped once the bytes are written.
    # Otherwise a second concurrent PUT for the same token could truncate/rewrite
    # the .part between write and verify (spurious 422 + deletion of bytes in
    # flight). Probe the lock from a separate fd mid-verify: it must NOT acquire.
    import fcntl as _fcntl

    from tubekit.transport import ingest_endpoint

    payload = b"the movie" * 500
    issued = _issue_upload(engine, payload=payload)
    observed: dict[str, bool] = {}
    real_sha = ingest_endpoint._sha256_file

    def _spy(path: str) -> str:
        with open(path, "rb") as probe:
            try:
                _fcntl.flock(probe, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                observed["held"] = False  # acquired the lock => handler had dropped it
                _fcntl.flock(probe, _fcntl.LOCK_UN)
            except BlockingIOError:
                observed["held"] = True  # contended => handler still holds it
        return real_sha(path)

    monkeypatch.setattr(ingest_endpoint, "_sha256_file", _spy)
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out.status_code == 201
    assert observed["held"] is True


@pytest.mark.asyncio
async def test_publish_resets_retention_mtime_to_now(engine, ingest_dir, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # GC retention clock (audit #25): os.replace preserves the .part's mtime, so a
    # slowly-staged/resumed upload could be reclaimed "early" (the published GC
    # clock would start at the last staging write, not at publish). Publishing must
    # stamp a fresh mtime so the full retention window starts at publish time.
    from tubekit import clock
    from tubekit.transport import ingest_endpoint

    payload = b"movie" * 200
    issued = _issue_upload(engine, payload=payload)
    old = 1_000_000  # ~1970; far older than any retention window
    real_sha = ingest_endpoint._sha256_file

    def _spy(path: str) -> str:
        digest = real_sha(path)
        os.utime(path, (old, old))  # simulate a long-staged .part
        return digest

    monkeypatch.setattr(ingest_endpoint, "_sha256_file", _spy)
    before = clock.now_unix()
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out.status_code == 201
    published = Path(ingest_dir, "cabin.mp4")
    assert published.stat().st_mtime >= before - 5  # reset to ~publish, not 1970


@pytest.mark.asyncio
async def test_unknown_token_is_404(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token="ing_nope", auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"x"),
    )
    assert out.status_code == 404


@pytest.mark.asyncio
async def test_completed_token_is_409(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = _issue_upload(engine, payload=b"abc")
    ledger.mark_completed_if_pending(engine, token_id=issued.record.token_id)
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"abc"),
    )
    assert out.status_code == 409


@pytest.mark.asyncio
async def test_expired_token_is_410(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = ledger.issue(
        engine, channel_alias="alpha", filename="cabin.mp4", size_bytes=3,
        video_sha256=hashlib.sha256(b"abc").hexdigest(), ttl_seconds=-1,
    )
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"abc"),
    )
    assert out.status_code == 410


@pytest.mark.asyncio
async def test_sha256_mismatch_is_422_part_deleted_token_pending(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    # Declared sha256 of "abc" but the body is the right length yet wrong bytes.
    issued = ledger.issue(
        engine, channel_alias="alpha", filename="cabin.mp4", size_bytes=3,
        video_sha256=hashlib.sha256(b"abc").hexdigest(), ttl_seconds=3600,
    )
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"xyz"),
    )
    assert out.status_code == 422
    assert not Path(ingest_dir, "cabin.mp4").exists()
    assert not Path(ingest_dir, ".staging", f"{issued.record.token_id}.part").exists()
    rec = ledger.lookup(engine, plain_token=issued.plain_token)
    assert rec is not None and rec.status == "pending"  # retryable


@pytest.mark.asyncio
async def test_body_larger_than_declared_size_is_413(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = ledger.issue(
        engine, channel_alias="alpha", filename="cabin.mp4", size_bytes=3,
        video_sha256=hashlib.sha256(b"abc").hexdigest(), ttl_seconds=3600,
    )
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"abcdef"),
    )
    assert out.status_code == 413
    assert not Path(ingest_dir, ".staging", f"{issued.record.token_id}.part").exists()


@pytest.mark.asyncio
async def test_insufficient_disk_space_is_507(engine, ingest_dir, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # Disk-exhaustion guard (audit #4): refuse to stage bytes the filesystem can't
    # hold, before writing a single chunk — rather than filling the disk and dying
    # mid-write. 507 Insufficient Storage; the token stays pending (retry later).
    from tubekit.transport import ingest_endpoint

    payload = b"x" * 5000
    issued = _issue_upload(engine, payload=payload)
    monkeypatch.setattr(ingest_endpoint, "_free_bytes", lambda _path: 100)
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out.status_code == 507
    assert not Path(ingest_dir, ".staging", f"{issued.record.token_id}.part").exists()
    rec = ledger.lookup(engine, plain_token=issued.plain_token)
    assert rec is not None and rec.status == "pending"


@pytest.mark.asyncio
async def test_missing_bearer_is_401(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = _issue_upload(engine, payload=b"abc")
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=None,
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"abc"),
    )
    assert out.status_code == 401


@pytest.mark.asyncio
async def test_wrong_channel_scope_is_403(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = _issue_upload(engine, payload=b"abc")
    other = api_tokens.issue_token(
        engine, name="other", allowed_channels=["other"],
        allowed_tools=["request_ingest_upload"],
    )
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=f"Bearer {other.plain}",
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"abc"),
    )
    assert out.status_code == 403


@pytest.mark.asyncio
async def test_partial_then_resume_completes(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    payload = b"first-half" + b"second-half"
    issued = _issue_upload(engine, payload=payload)
    auth = TokenAuthenticator(engine)
    bearer = _bearer(engine)
    half = len(b"first-half")

    # 1) Full PUT but the client "drops" after `half` bytes (short stream).
    out1 = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=issued.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload[:half]),
    )
    assert out1.status_code == 202
    assert out1.headers["X-Ingest-Offset"] == str(half)

    # 2) Resume from `half` with Content-Range; appends the rest and completes.
    rng = f"bytes {half}-{len(payload) - 1}/{len(payload)}"
    out2 = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=issued.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=rng, body=_aiter(payload[half:]),
    )
    assert out2.status_code == 201
    assert Path(ingest_dir, "cabin.mp4").read_bytes() == payload


@pytest.mark.asyncio
async def test_content_range_wrong_start_is_416(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    payload = b"0123456789"
    issued = _issue_upload(engine, payload=payload)
    # No bytes on disk yet, but client claims to resume from offset 5.
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=f"bytes 5-9/{len(payload)}",
        body=_aiter(payload[5:]),
    )
    assert out.status_code == 416
    assert out.headers["X-Ingest-Offset"] == "0"


@pytest.mark.asyncio
async def test_malformed_content_range_is_416_not_silent_restart(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    # A present-but-unparseable range must 416, not silently truncate-from-0 and
    # re-upload a multi-GB file — a footgun for a resumable endpoint.
    payload = b"0123456789"
    issued = _issue_upload(engine, payload=payload)
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range="bytes garbage/10", body=_aiter(payload),
    )
    assert out.status_code == 416


@pytest.mark.asyncio
async def test_rate_limited_token_is_429_with_retry_after(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued1 = _issue_upload(engine, payload=b"one")
    issued2 = _issue_upload(engine, payload=b"two")
    limited = api_tokens.issue_token(
        engine, name="lim", allowed_channels=["alpha"],
        allowed_tools=["request_ingest_upload"], rate_limit_per_min=1,
    )
    bearer = f"Bearer {limited.plain}"
    auth = TokenAuthenticator(engine)  # one instance so the window persists
    out1 = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=issued1.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"one"),
    )
    assert out1.status_code == 201
    out2 = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=issued2.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"two"),
    )
    assert out2.status_code == 429
    assert "Retry-After" in out2.headers


@pytest.mark.asyncio
async def test_head_missing_bearer_is_401(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = _issue_upload(engine, payload=b"abc")
    out = await run_ingest_head(
        engine=engine, ingest_dir=ingest_dir, authenticator=TokenAuthenticator(engine),
        plain_token=issued.plain_token, auth_header=None, client_ip="10.0.0.1",
    )
    assert out.status_code == 401


@pytest.mark.asyncio
async def test_head_wrong_channel_scope_is_403(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = _issue_upload(engine, payload=b"abc")
    other = api_tokens.issue_token(
        engine, name="other", allowed_channels=["other"],
        allowed_tools=["request_ingest_upload"],
    )
    out = await run_ingest_head(
        engine=engine, ingest_dir=ingest_dir, authenticator=TokenAuthenticator(engine),
        plain_token=issued.plain_token, auth_header=f"Bearer {other.plain}",
        client_ip="10.0.0.1",
    )
    assert out.status_code == 403


@pytest.mark.asyncio
async def test_head_reports_zero_offset_before_any_bytes(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = _issue_upload(engine, payload=b"0123456789")
    out = await run_ingest_head(
        engine=engine, ingest_dir=ingest_dir, authenticator=TokenAuthenticator(engine),
        plain_token=issued.plain_token, auth_header=_bearer(engine), client_ip="10.0.0.1",
    )
    assert out.status_code == 200
    assert out.headers["X-Ingest-Offset"] == "0"


@pytest.mark.asyncio
async def test_head_reports_partial_offset_after_drop(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    payload = b"first-half" + b"second-half"
    issued = _issue_upload(engine, payload=payload)
    auth = TokenAuthenticator(engine)
    bearer = _bearer(engine)
    half = len(b"first-half")
    await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9, authenticator=auth,
        registry=None, plain_token=issued.plain_token, auth_header=bearer,
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload[:half]),
    )
    out = await run_ingest_head(
        engine=engine, ingest_dir=ingest_dir, authenticator=auth,
        plain_token=issued.plain_token, auth_header=bearer, client_ip="10.0.0.1",
    )
    assert out.headers["X-Ingest-Offset"] == str(half)


@pytest.mark.asyncio
async def test_publish_rejects_unsafe_stored_filename(engine, ingest_dir, tmp_path) -> None:  # type: ignore[no-untyped-def]
    # Defense-in-depth: the endpoint must not trust the DB filename blindly. Simulate
    # a future/relaxed issuance path that stored a traversal filename directly.
    payload = b"escape" * 10
    issued = ledger.issue(
        engine, channel_alias="alpha", filename="../escape.mp4",
        size_bytes=len(payload), video_sha256=hashlib.sha256(payload).hexdigest(),
        ttl_seconds=3600,
    )
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_aiter(payload),
    )
    assert out.status_code == 422
    # Nothing escaped the drop zone; staging cleaned; token still pending.
    assert not Path(tmp_path, "escape.mp4").exists()
    assert not Path(ingest_dir, ".staging", f"{issued.record.token_id}.part").exists()
    rec = ledger.lookup(engine, plain_token=issued.plain_token)
    assert rec is not None and rec.status == "pending"


@pytest.mark.asyncio
async def test_concurrent_consume_loses_race_is_409(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    # Deterministically simulate the TOCTOU window: our handler's lookup sees the
    # token pending, but a "concurrent" PUT consumes it mid-stream (here, the body
    # generator flips it to completed after the bytes are read). The atomic claim
    # must lose the race → 409, and must NOT double-publish.
    payload = b"racey" * 10
    issued = _issue_upload(engine, payload=payload)

    async def _body_then_consume() -> AsyncIterator[bytes]:
        for i in range(0, len(payload), 64):
            yield payload[i : i + 64]
        ledger.mark_completed_if_pending(engine, token_id=issued.record.token_id)

    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=_bearer(engine),
        client_ip="10.0.0.1", content_range=None, body=_body_then_consume(),
    )
    assert out.status_code == 409
    assert not Path(ingest_dir, "cabin.mp4").exists()
    assert not Path(ingest_dir, ".staging", f"{issued.record.token_id}.part").exists()


@pytest.mark.asyncio
async def test_completed_token_without_bearer_is_401_not_409(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    # Token state must sit behind auth: an unauthenticated caller learns 401, not
    # the completed/expired lifecycle (no state oracle for a leaked URL token).
    issued = _issue_upload(engine, payload=b"abc")
    ledger.mark_completed_if_pending(engine, token_id=issued.record.token_id)
    out = await run_ingest_put(
        engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
        authenticator=TokenAuthenticator(engine), registry=None,
        plain_token=issued.plain_token, auth_header=None,
        client_ip="10.0.0.1", content_range=None, body=_aiter(b"abc"),
    )
    assert out.status_code == 401


@pytest.mark.asyncio
async def test_head_unknown_token_is_404(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    """HEAD repeats the PUT's three terminal gates; the PUT tests them, HEAD did not.

    A resume probe that answered 200-with-offset for a completed or expired
    token would send a client uploading bytes the PUT then refuses.
    """
    out = await run_ingest_head(
        engine=engine, ingest_dir=ingest_dir, authenticator=TokenAuthenticator(engine),
        plain_token="ing_nope", auth_header=_bearer(engine), client_ip="10.0.0.1",
    )
    assert out.status_code == 404


@pytest.mark.asyncio
async def test_head_completed_token_is_409(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = _issue_upload(engine, payload=b"abc")
    ledger.mark_completed_if_pending(engine, token_id=issued.record.token_id)
    out = await run_ingest_head(
        engine=engine, ingest_dir=ingest_dir, authenticator=TokenAuthenticator(engine),
        plain_token=issued.plain_token, auth_header=_bearer(engine), client_ip="10.0.0.1",
    )
    assert out.status_code == 409


@pytest.mark.asyncio
async def test_head_expired_token_is_410(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    issued = ledger.issue(
        engine, channel_alias="alpha", filename="cabin.mp4", size_bytes=3,
        video_sha256=hashlib.sha256(b"abc").hexdigest(), ttl_seconds=-1,
    )
    out = await run_ingest_head(
        engine=engine, ingest_dir=ingest_dir, authenticator=TokenAuthenticator(engine),
        plain_token=issued.plain_token, auth_header=_bearer(engine), client_ip="10.0.0.1",
    )
    assert out.status_code == 410


@pytest.mark.asyncio
async def test_head_completed_token_without_bearer_is_401_not_409(engine, ingest_dir) -> None:  # type: ignore[no-untyped-def]
    """Auth runs before the state gates, so token state is never leaked unauthenticated."""
    issued = _issue_upload(engine, payload=b"abc")
    ledger.mark_completed_if_pending(engine, token_id=issued.record.token_id)
    out = await run_ingest_head(
        engine=engine, ingest_dir=ingest_dir, authenticator=TokenAuthenticator(engine),
        plain_token=issued.plain_token, auth_header=None, client_ip="10.0.0.1",
    )
    assert out.status_code == 401


@pytest.mark.asyncio
async def test_a_second_concurrent_put_is_refused_without_destroying_the_first(  # type: ignore[no-untyped-def]
    engine, ingest_dir
) -> None:
    """The loser of the race must not take the winner's bytes down with it.

    The .part was opened with mode "wb", which TRUNCATES, and only then was the
    flock attempted. So the second PUT emptied the first one's file to 0 bytes
    and *afterwards* returned its 409: the refusal was correct and the damage
    was already done. The first writer kept appending at its own offset into the
    now-truncated file, so what published was a corrupt hole-punched blob whose
    sha256 could only fail.
    """
    import anyio

    # Bigger than Python's write buffer: the first chunk must actually reach the
    # disk before the intruder truncates, which is the real-world case (multi-GB
    # video masters), not an artificial one.
    payload = b"0123456789" * 20_000  # 200 KB
    issued = _issue_upload(engine, payload=payload)
    first_holds_lock = anyio.Event()
    second_finished = anyio.Event()
    second_status: list[int] = []

    async def _slow_body() -> AsyncIterator[bytes]:
        yield payload[:100_000]
        # This line runs on the SECOND pull, i.e. after chunk 1 was written under
        # the exclusive flock — the overlap the test needs is now guaranteed even
        # though the handler awaits (thread-offloaded auth) before locking.
        first_holds_lock.set()
        # Hold the write open until the intruder has had its turn.
        with anyio.fail_after(5):
            await second_finished.wait()
        yield payload[100_000:]

    async def _intruder() -> None:
        with anyio.fail_after(5):
            await first_holds_lock.wait()
        out = await run_ingest_put(
            engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
            authenticator=TokenAuthenticator(engine), registry=None,
            plain_token=issued.plain_token, auth_header=_bearer(engine),
            client_ip="10.0.0.2", content_range=None, body=_aiter(payload),
        )
        second_status.append(out.status_code)
        second_finished.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_intruder)
        first = await run_ingest_put(
            engine=engine, ingest_dir=ingest_dir, max_bytes=10**9,
            authenticator=TokenAuthenticator(engine), registry=None,
            plain_token=issued.plain_token, auth_header=_bearer(engine),
            client_ip="10.0.0.1", content_range=None, body=_slow_body(),
        )

    assert second_status == [409], "the concurrent PUT must be refused"
    assert first.status_code == 201, (
        f"the first upload must survive the refused one, got {first.status_code}"
    )
    published = Path(ingest_dir) / "cabin.mp4"
    assert published.exists()
    assert published.read_bytes() == payload
