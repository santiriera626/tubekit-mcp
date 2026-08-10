from __future__ import annotations

import json
from pathlib import Path

import pytest

from tubekit.oauth.bootstrap import BootstrapResult, setup_channel
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.oauth.store import fingerprint

CLIENT_SECRET = {
    "installed": {
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "shh",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
}


@pytest.fixture
def secrets_file(tmp_path: Path) -> Path:
    p = tmp_path / "client_secret.json"
    p.write_text(json.dumps(CLIENT_SECRET))
    return p


def test_installed_app_flow_stores_token_and_audits(secrets_file, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    store = InMemoryTokenStore()
    appended: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.oauth.bootstrap.append_event",
        lambda engine, **kw: appended.append(kw) or 1,  # type: ignore[func-returns-value]
    )

    def fake_installed_app(
        client_config: object, scopes: object, port: object
    ) -> tuple[str, list[str] | None]:
        assert client_config == CLIENT_SECRET
        return "1//granted-refresh-token", None

    result = setup_channel(
        engine=object(),  # type: ignore[arg-type]
        store=store,
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="demo-project-prod",
        client_secrets_path=secrets_file,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
        device_code=False,
        run_installed_app=fake_installed_app,
    )

    assert isinstance(result, BootstrapResult)
    assert result.token_fp == fingerprint("1//granted-refresh-token")
    assert result.flow == "installed_app"
    # Token persisted:
    assert store.get("alpha").refresh_token == "1//granted-refresh-token"  # type: ignore[union-attr]
    # Audit event carries fp + flow, never the token:
    evt = next(e for e in appended if e["event_type"] == "oauth.token_granted")
    assert evt["payload"]["flow"] == "installed_app"  # type: ignore[index]
    assert evt["payload"]["token_fp"] == result.token_fp  # type: ignore[index]
    assert "granted-refresh-token" not in json.dumps(evt["payload"])


def test_device_code_flow_selected_by_flag(secrets_file, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    store = InMemoryTokenStore()
    monkeypatch.setattr("tubekit.oauth.bootstrap.append_event", lambda engine, **kw: 1)

    def fake_device(client_config: object, scopes: object) -> tuple[str, list[str] | None]:
        return "1//device-refresh", None

    result = setup_channel(
        engine=object(),  # type: ignore[arg-type]
        store=store,
        channel_alias="beta",
        channel_id="UC0987654321",
        gcp_project_id="p",
        client_secrets_path=secrets_file,
        scopes=["s"],
        device_code=True,
        run_device_code=fake_device,
    )
    assert result.flow == "device_code"
    assert store.get("beta").refresh_token == "1//device-refresh"  # type: ignore[union-attr]


def test_web_flow_selected_by_flag(secrets_file, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    store = InMemoryTokenStore()
    monkeypatch.setattr("tubekit.oauth.bootstrap.append_event", lambda engine, **kw: 1)

    def fake_web(client_config: object, scopes: object) -> tuple[str, list[str] | None]:
        return "1//web-refresh", None

    result = setup_channel(
        engine=object(),  # type: ignore[arg-type]
        store=store,
        channel_alias="brand",
        channel_id="UCbrand0000",
        gcp_project_id="p",
        client_secrets_path=secrets_file,
        scopes=["s"],
        device_code=False,
        web=True,
        run_web=fake_web,
    )
    assert result.flow == "web"
    assert store.get("brand").refresh_token == "1//web-refresh"  # type: ignore[union-attr]


def test_web_and_device_code_both_true_is_rejected(secrets_file, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("tubekit.oauth.bootstrap.append_event", lambda engine, **kw: 1)
    with pytest.raises(ValueError, match=r"web.*device_code|device_code.*web"):
        setup_channel(
            engine=object(),  # type: ignore[arg-type]
            store=InMemoryTokenStore(),
            channel_alias="brand",
            channel_id="UCbrand0000",
            gcp_project_id="p",
            client_secrets_path=secrets_file,
            scopes=["s"],
            device_code=True,
            web=True,
        )


def test_result_repr_never_contains_refresh_token(secrets_file, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    store = InMemoryTokenStore()
    monkeypatch.setattr("tubekit.oauth.bootstrap.append_event", lambda engine, **kw: 1)
    result = setup_channel(
        engine=object(),  # type: ignore[arg-type]
        store=store,
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        client_secrets_path=secrets_file,
        scopes=["s"],
        device_code=False,
        run_installed_app=lambda *a, **k: ("1//top-secret", None),
    )
    text = repr(result) + str(result.__dict__)
    assert "top-secret" not in text
    assert result.token_fp == fingerprint("1//top-secret")


def test_missing_secrets_file_raises(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("tubekit.oauth.bootstrap.append_event", lambda engine, **kw: 1)
    with pytest.raises(FileNotFoundError):
        setup_channel(
            engine=object(),  # type: ignore[arg-type]
            store=InMemoryTokenStore(),
            channel_alias="alpha",
            channel_id="UC1234567890",
            gcp_project_id="p",
            client_secrets_path=tmp_path / "absent.json",
            scopes=["s"],
            device_code=False,
            run_installed_app=lambda *a, **k: ("x", None),
        )


# --- Granted vs requested scopes (audit 2026-07-31 #4) ---------------------
#
# All three flows threw away what Google actually granted and `setup_channel`
# stored and audited the list it had been ASKED for. Google granting less than
# requested is entirely normal — the user unticks a box on the consent screen
# and the grant comes back without youtube.upload — and the bootstrap could not
# tell, because the refresh token arrives either way. What it wrote into the
# hash-sealed append-only chain was an `oauth.token_granted` naming a permission
# that was never given: a permanent, non-repudiable attestation of something
# untrue, in the very log ADR D3 exists to make evidentiary. Downstream,
# `channels show` printed it as `granted_scopes`, `check_oauth` answered
# `oauth_ok: true` (it only proves the refresh works, not its reach), and the
# real failure surfaced much later as a 403 from the Data API.

UPLOAD = "https://www.googleapis.com/auth/youtube.upload"
READONLY = "https://www.googleapis.com/auth/youtube.readonly"


def test_scopes_actually_granted_are_what_gets_stored_and_audited(  # type: ignore[no-untyped-def]
    secrets_file, monkeypatch
) -> None:
    store = InMemoryTokenStore()
    appended: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.oauth.bootstrap.append_event",
        lambda engine, **kw: appended.append(kw) or 1,  # type: ignore[func-returns-value]
    )

    # Google routinely returns MORE than asked (openid/email ride along).
    granted = [UPLOAD, "openid"]

    result = setup_channel(
        engine=object(),  # type: ignore[arg-type]
        store=store,
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        client_secrets_path=secrets_file,
        scopes=[UPLOAD],
        device_code=False,
        run_installed_app=lambda *a, **k: ("1//tok", granted),
    )

    assert result.scopes == granted
    assert store.get("alpha").scopes == granted  # type: ignore[union-attr]
    evt = next(e for e in appended if e["event_type"] == "oauth.token_granted")
    assert evt["payload"]["scopes"] == granted  # type: ignore[index]


def test_a_narrowed_consent_fails_loudly_instead_of_being_recorded_as_full(  # type: ignore[no-untyped-def]
    secrets_file, monkeypatch
) -> None:
    """The consent screen let the user untick a box. Refuse the bootstrap rather
    than persist a grant that cannot do what the registry says it can."""
    store = InMemoryTokenStore()
    appended: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.oauth.bootstrap.append_event",
        lambda engine, **kw: appended.append(kw) or 1,  # type: ignore[func-returns-value]
    )

    with pytest.raises(RuntimeError, match=r"youtube\.upload"):
        setup_channel(
            engine=object(),  # type: ignore[arg-type]
            store=store,
            channel_alias="alpha",
            channel_id="UC1234567890",
            gcp_project_id="p",
            client_secrets_path=secrets_file,
            scopes=[UPLOAD, READONLY],
            device_code=False,
            run_installed_app=lambda *a, **k: ("1//tok", [READONLY]),
        )

    # Nothing half-written: no credential, no attestation.
    assert store.get("alpha") is None
    assert appended == []


def test_a_flow_that_cannot_report_scopes_falls_back_to_the_requested_list(  # type: ignore[no-untyped-def]
    secrets_file, monkeypatch
) -> None:
    """`None` means "this flow could not tell us", not "nothing was granted".
    Storing the requested list is then the only option — which is the pre-existing
    behaviour, now confined to the case where it is actually unavoidable."""
    store = InMemoryTokenStore()
    monkeypatch.setattr("tubekit.oauth.bootstrap.append_event", lambda engine, **kw: 1)

    result = setup_channel(
        engine=object(),  # type: ignore[arg-type]
        store=store,
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        client_secrets_path=secrets_file,
        scopes=[UPLOAD],
        device_code=False,
        run_installed_app=lambda *a, **k: ("1//tok", None),
    )

    assert result.scopes == [UPLOAD]
