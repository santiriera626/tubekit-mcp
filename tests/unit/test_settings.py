from __future__ import annotations

from pathlib import Path

import pytest

from tubekit.config import Settings


def test_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for k in list(monkeypatch.__dict__):
        pass
    for env in [
        "TUBEKIT_TOKEN_BACKEND",
        "TUBEKIT_OTLP_ENDPOINT",
        "TUBEKIT_LOG_LEVEL",
        "TUBEKIT_LOG_FORMAT",
        "TUBEKIT_AUDIT_RETENTION_DAYS",
        "TUBEKIT_ENV",
    ]:
        monkeypatch.delenv(env, raising=False)

    s = Settings()
    assert s.token_backend == "sqlite_fernet"
    assert s.otlp_endpoint is None
    assert s.log_level == "INFO"
    assert s.log_format == "json"
    assert s.audit_retention_days == 365
    assert s.env == "dev"


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "in_memory")
    monkeypatch.setenv("TUBEKIT_LOG_LEVEL", "DEBUG")
    s = Settings()
    assert s.token_backend == "in_memory"
    assert s.log_level == "DEBUG"


def test_invalid_backend_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "bogus")
    with pytest.raises(Exception):
        Settings()


def test_oauth_client_secrets_path_defaults_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TUBEKIT_OAUTH_CLIENT_SECRETS_PATH", raising=False)
    assert Settings().oauth_client_secrets_path is None


def test_oauth_client_secrets_path_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_OAUTH_CLIENT_SECRETS_PATH", "/data/cs.json")
    assert Settings().oauth_client_secrets_path == "/data/cs.json"


def test_ingest_dir_defaults_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TUBEKIT_INGEST_DIR", raising=False)
    assert Settings().ingest_dir is None


def test_ingest_dir_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_INGEST_DIR", "/ingest")
    assert Settings().ingest_dir == "/ingest"


def test_ingest_upload_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for env in [
        "TUBEKIT_INGEST_UPLOAD_URL_BASE",
        "TUBEKIT_INGEST_UPLOAD_TTL_SECONDS",
        "TUBEKIT_INGEST_MAX_BYTES",
    ]:
        monkeypatch.delenv(env, raising=False)
    s = Settings()
    assert s.ingest_upload_url_base is None
    assert s.ingest_upload_ttl_seconds == 3600
    assert s.ingest_max_bytes == 21_474_836_480  # 20 GiB


def test_ingest_upload_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_INGEST_UPLOAD_URL_BASE", "https://tubekit.example.com")
    monkeypatch.setenv("TUBEKIT_INGEST_UPLOAD_TTL_SECONDS", "7200")
    monkeypatch.setenv("TUBEKIT_INGEST_MAX_BYTES", "1073741824")
    s = Settings()
    assert s.ingest_upload_url_base == "https://tubekit.example.com"
    assert s.ingest_upload_ttl_seconds == 7200
    assert s.ingest_max_bytes == 1_073_741_824


def test_http_sse_resumability_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for env in ["TUBEKIT_HTTP_SSE_RESUMABLE", "TUBEKIT_HTTP_SSE_RETRY_INTERVAL_MS"]:
        monkeypatch.delenv(env, raising=False)
    s = Settings()
    # Off by default — the streamable-HTTP transport is byte-for-byte unchanged
    # until an operator opts in (the session-drop recovery half).
    assert s.http_sse_resumable is False
    assert s.http_sse_retry_interval_ms == 2000


def test_http_sse_resumability_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_HTTP_SSE_RESUMABLE", "true")
    monkeypatch.setenv("TUBEKIT_HTTP_SSE_RETRY_INTERVAL_MS", "5000")
    s = Settings()
    assert s.http_sse_resumable is True
    assert s.http_sse_retry_interval_ms == 5000


def test_sqlite_busy_timeout_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TUBEKIT_SQLITE_BUSY_TIMEOUT_MS", raising=False)
    # Matches the implicit pysqlite default — explicit so it is configurable (audit #26).
    assert Settings().sqlite_busy_timeout_ms == 5000


def test_sqlite_busy_timeout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_SQLITE_BUSY_TIMEOUT_MS", "30000")
    assert Settings().sqlite_busy_timeout_ms == 30000
