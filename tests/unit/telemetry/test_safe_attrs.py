from __future__ import annotations

from tubekit.telemetry.safe_attrs import REDACTED, redact


def test_safe_keys_pass_through() -> None:
    out = redact({"tubekit.tool": "upload_video", "tubekit.channel.alias": "alpha"})
    assert out == {"tubekit.tool": "upload_video", "tubekit.channel.alias": "alpha"}


def test_dangerous_keys_redacted() -> None:
    out = redact(
        {
            "authorization": "Bearer tk_secret",
            "refresh_token": "1//abcd",
            "master_key": "raw",
            "Some-Secret": "v",
            "api_key": "x",
            "password": "p",
        }
    )
    for k in ("authorization", "refresh_token", "master_key", "Some-Secret", "api_key", "password"):
        assert out[k] == REDACTED


def test_fingerprint_keys_pass_through() -> None:
    out = redact({"tubekit.token.id": "01J...", "old_token_fp": "ab12cd34"})
    assert out["tubekit.token.id"] == "01J..."
    assert out["old_token_fp"] == "ab12cd34"


def test_non_dict_input_returns_empty() -> None:
    assert redact(None) == {}  # type: ignore[arg-type]
