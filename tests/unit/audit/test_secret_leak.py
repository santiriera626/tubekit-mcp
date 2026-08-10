from __future__ import annotations

import json
from pathlib import Path

import zstandard
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit.audit import events
from tubekit.audit.log import append_event
from tubekit.audit.seal import export_window, seal_segment

# Plain secrets that must NEVER appear in any payload, anywhere.
FORBIDDEN = [
    "tk_supersecretplaintexttoken",
    "1//0gREFRESHTOKENplaintext",
    "ya29.ACCESSTOKENplaintext",
    "-----BEGIN PRIVATE KEY-----",
    "AUTHORIZATION_CODE_4/0Aabc",
]


def _build_all_events() -> list[tuple[str, dict[str, object]]]:
    """One of every event type, using ONLY the safe builder inputs (fingerprints)."""
    return [
        events.video_uploaded(
            video_id="v1", idempotency_key="k1", ai_disclosure=True, video_sha256="a" * 64
        ),
        events.video_thumbnail_set(video_id="v1", thumbnail_sha256="b" * 64),
        events.video_metadata_updated(
            video_id="v1", fields_changed={"title": {"before": "x", "after": "y"}}
        ),
        events.oauth_token_granted(scopes=["s"], token_fp="ab12cd34", flow="device_code"),
        events.oauth_token_refreshed(old_token_fp="ab12cd34", new_token_fp="ef56ab78"),
        events.oauth_token_revoked(reason="rotation"),
        events.compliance_validation_run(
            input_sha256="c" * 64, passed=True, violations=[]
        ),
        events.rate_limit_quota_exceeded(
            bucket_key="gcp-x#data", tool="upload_video",
            units_required=1600, units_remaining=0, quota_per_day=10000,
        ),
        events.oauth_token_expired_detected(
            token_fp="ab12cd34", last_refresh_attempt_at=1, upstream_error_message="invalid_grant"
        ),
        events.idempotency_conflict_detected(
            idempotency_key="k1", stored_video_sha256="a" * 64, submitted_video_sha256="d" * 64
        ),
        events.auth_token_used(tool="upload_video", client_ip="203.0.113.7", outcome="ok"),
    ]


def _append_all(engine: Engine) -> None:
    for i, (et, payload) in enumerate(_build_all_events()):
        append_event(
            engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
            channel_alias="alpha", channel_id="UC1234567890", occurred_at=i + 1,
        )


def test_no_builder_payload_contains_a_plain_secret() -> None:
    for _et, payload in _build_all_events():
        blob = json.dumps(payload)
        for secret in FORBIDDEN:
            assert secret not in blob


def test_stored_payloads_never_contain_a_plain_secret(engine: Engine) -> None:
    _append_all(engine)
    with engine.connect() as conn:
        blobs = [
            str(r.payload_json)
            for r in conn.execute(text("SELECT payload_json FROM audit_events"))
        ]
    joined = "\n".join(blobs)
    for secret in FORBIDDEN:
        assert secret not in joined


def test_full_ip_never_stored(engine: Engine) -> None:
    _append_all(engine)
    with engine.connect() as conn:
        joined = "\n".join(
            str(r.payload_json)
            for r in conn.execute(text("SELECT payload_json FROM audit_events"))
        )
    assert "203.0.113.7" not in joined  # full IP
    assert "203.0.113.0/24" in joined   # only the /24 prefix


def test_exported_and_sealed_artifacts_are_secret_free(engine: Engine, tmp_path: Path) -> None:
    _append_all(engine)
    jsonl = tmp_path / "export.jsonl"
    export_window(engine, from_unix_nanos=1, to_unix_nanos=99, fmt="jsonl", out_path=jsonl)
    text_blob = jsonl.read_text()
    for secret in FORBIDDEN:
        assert secret not in text_blob

    seal_segment(engine, segment_index=0, from_seq=1, to_seq=11, out_dir=tmp_path)
    raw = (tmp_path / "audit_seg_0.jsonl.zst").read_bytes()
    decompressed = zstandard.ZstdDecompressor().decompress(raw, max_output_size=1 << 20)
    blob = decompressed.decode("utf-8")
    for secret in FORBIDDEN:
        assert secret not in blob
