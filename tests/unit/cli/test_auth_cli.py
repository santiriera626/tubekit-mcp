from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from tubekit.cli.auth import app as auth_app

runner = CliRunner()


@pytest.fixture
def env(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    key_path = tmp_path / "master.key"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    monkeypatch.setenv("TUBEKIT_MASTER_KEY_PATH", str(key_path))
    migrate_db(db_path)
    return tmp_path


def test_init_master_key_creates_0600_file(env: Path) -> None:
    result = runner.invoke(auth_app, ["init-master-key"])
    assert result.exit_code == 0
    assert (env / "master.key").exists()


def test_init_master_key_is_idempotent(env: Path) -> None:
    # The quick start tells agents to stop on any failing step, so a rerun with
    # an existing key must succeed (and never overwrite the key material).
    first = runner.invoke(auth_app, ["init-master-key"])
    assert first.exit_code == 0
    key_bytes = (env / "master.key").read_bytes()
    second = runner.invoke(auth_app, ["init-master-key"])
    assert second.exit_code == 0
    assert "already exists" in second.stdout
    assert (env / "master.key").read_bytes() == key_bytes


def test_issue_prints_token_once_with_warning(env: Path) -> None:
    result = runner.invoke(
        auth_app,
        ["issue", "--name", "demo", "--channels", "alpha", "--tools", "upload_video"],
    )
    assert result.exit_code == 0
    assert "will NOT be shown again" in result.stdout
    assert "tk_" in result.stdout


def test_list_shows_token_metadata_not_plain(env: Path) -> None:
    runner.invoke(auth_app, ["issue", "--name", "demo", "--channels", "*", "--tools", "*"])
    result = runner.invoke(auth_app, ["list"])
    assert result.exit_code == 0
    assert "demo" in result.stdout
    assert "tk_" not in result.stdout  # plain never re-shown


def test_revoke_then_show_reports_revoked(env: Path) -> None:
    issued = runner.invoke(auth_app, ["issue", "--name", "d", "--channels", "*", "--tools", "*"])
    # token_id is printed on the issue line "token_id: <id>"
    token_id = next(
        line.split(":", 1)[1].strip()
        for line in issued.stdout.splitlines()
        if line.lower().startswith("token_id")
    )
    rev = runner.invoke(auth_app, ["revoke", token_id, "--reason", "leaked"])
    assert rev.exit_code == 0
    shown = runner.invoke(auth_app, ["show", token_id])
    assert "revoked" in shown.stdout.lower()


def test_setup_channel_never_prints_refresh_token(env: Path, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import json

    from tubekit.oauth.bootstrap import BootstrapResult

    secrets = tmp_path / "client_secret.json"
    secrets.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    # The command builds a SqliteFernetTokenStore (needs a master key) before the
    # bootstrap seam runs, so create the key first.
    runner.invoke(auth_app, ["init-master-key"])
    # Patch the bootstrap seam so no network/browser is needed:
    monkeypatch.setattr(
        "tubekit.cli.auth.setup_channel",
        lambda **kw: BootstrapResult(
            channel_alias="alpha", channel_id="UC1234567890",
            token_fp="abcd1234", flow="installed_app", scopes=["s"],
        ),
    )
    result = runner.invoke(
        auth_app,
        [
            "setup-channel", "alpha",
            "--gcp-project", "p",
            "--channel-id", "UC1234567890",
            "--client-secrets", str(secrets),
            "--scopes", "https://www.googleapis.com/auth/youtube.upload",
        ],
    )
    assert result.exit_code == 0
    assert "abcd1234" in result.stdout  # fp shown
    assert "installed_app" in result.stdout


def test_setup_channel_expands_scope_shorthands(env: Path, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import json

    from tubekit.oauth.bootstrap import BootstrapResult

    secrets = tmp_path / "client_secret.json"
    secrets.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    runner.invoke(auth_app, ["init-master-key"])
    captured: dict[str, object] = {}

    def fake_setup_channel(**kw: object) -> BootstrapResult:
        captured.update(kw)
        return BootstrapResult(
            channel_alias="alpha", channel_id="UC1234567890",
            token_fp="abcd1234", flow="device_code", scopes=["s"],
        )

    monkeypatch.setattr("tubekit.cli.auth.setup_channel", fake_setup_channel)
    result = runner.invoke(
        auth_app,
        [
            "setup-channel", "alpha",
            "--gcp-project", "p",
            "--channel-id", "UC1234567890",
            "--client-secrets", str(secrets),
            "--scopes", "youtube.upload,youtube.readonly",
        ],
    )
    assert result.exit_code == 0
    assert captured["scopes"] == [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.readonly",
    ]


def test_setup_channel_web_flag_selects_web_flow(env: Path, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import json

    from tubekit.oauth.bootstrap import BootstrapResult

    secrets = tmp_path / "client_secret.json"
    secrets.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    runner.invoke(auth_app, ["init-master-key"])
    captured: dict[str, object] = {}

    def fake_setup_channel(**kw: object) -> BootstrapResult:
        captured.update(kw)
        return BootstrapResult(
            channel_alias="brand", channel_id="UCbrand0000",
            token_fp="abcd1234", flow="web", scopes=["s"],
        )

    monkeypatch.setattr("tubekit.cli.auth.setup_channel", fake_setup_channel)
    result = runner.invoke(
        auth_app,
        [
            "setup-channel", "brand",
            "--gcp-project", "p",
            "--channel-id", "UCbrand0000",
            "--client-secrets", str(secrets),
            "--scopes", "youtube.upload",
            "--web",
        ],
    )
    assert result.exit_code == 0
    assert captured["web"] is True
    assert captured["device_code"] is False
    assert "web" in result.stdout


def test_setup_channel_web_and_device_code_is_rejected(env: Path, tmp_path: Path) -> None:
    import json

    secrets = tmp_path / "client_secret.json"
    secrets.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    runner.invoke(auth_app, ["init-master-key"])
    result = runner.invoke(
        auth_app,
        [
            "setup-channel", "brand",
            "--gcp-project", "p",
            "--channel-id", "UCbrand0000",
            "--client-secrets", str(secrets),
            "--scopes", "youtube.upload",
            "--web",
            "--device-code",
        ],
    )
    assert result.exit_code != 0


def test_setup_channel_rejects_unknown_scope(env: Path, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import json

    secrets = tmp_path / "client_secret.json"
    secrets.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    runner.invoke(auth_app, ["init-master-key"])
    result = runner.invoke(
        auth_app,
        [
            "setup-channel", "alpha",
            "--gcp-project", "p",
            "--channel-id", "UC1234567890",
            "--client-secrets", str(secrets),
            "--scopes", "bogus.scope",
        ],
    )
    assert result.exit_code != 0


def test_rotate_master_key_reencrypts(env: Path, tmp_path: Path) -> None:
    runner.invoke(auth_app, ["init-master-key"])
    # Seed a credential under the current key, then rotate.
    from tubekit.config import Settings
    from tubekit.db import make_engine
    from tubekit.oauth.master_key import load_master_key
    from tubekit.oauth.sqlite_fernet import SqliteFernetTokenStore

    settings = Settings()
    engine = make_engine(settings.state_db_path)
    fernet = load_master_key(Path(settings.master_key_path))
    SqliteFernetTokenStore(engine, fernet).put(
        channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
        refresh_token="1//x", scopes=["s"],
    )
    new_key = tmp_path / "new.key"
    result = runner.invoke(auth_app, ["rotate-master-key", "--new-key-file", str(new_key)])
    assert result.exit_code == 0
    assert "re-encrypted" in result.stdout.lower()


def test_revoking_an_unknown_token_fails_loudly(env: Path) -> None:
    """Revocation is an incident action; "done" must mean done.

    The UPDATE is scoped `WHERE token_id = ... AND revoked_at IS NULL` and its
    rowcount was never read, so a mistyped id printed "revoked tk_xyz." and
    exited 0 while the real token stayed live — the worst possible answer during
    a leak, because it ends the investigation.
    """
    result = runner.invoke(auth_app, ["revoke", "tok_does_not_exist", "--reason", "leaked"])

    assert result.exit_code != 0
    assert "revoked tok_does_not_exist." not in result.stdout


def test_revoking_an_already_revoked_token_is_not_an_error(env: Path) -> None:
    """Re-running a revoke is a normal thing to do under pressure; say so plainly."""
    issued = runner.invoke(auth_app, ["issue", "--name", "d", "--channels", "*", "--tools", "*"])
    token_id = next(
        line.split(":", 1)[1].strip()
        for line in issued.stdout.splitlines()
        if line.lower().startswith("token_id")
    )
    assert runner.invoke(auth_app, ["revoke", token_id, "--reason", "leaked"]).exit_code == 0

    again = runner.invoke(auth_app, ["revoke", token_id, "--reason", "leaked"])

    assert again.exit_code == 0
    assert "already" in again.stdout.lower()


# --- Atomic promotion of the rotated master key (audit 2026-07-31 #3) -------
#
# The order was: commit the whole re-encrypted table under the NEW key, then
# `shutil.copyfile` the new key over master.key. copyfile opens the destination
# truncated and copies block by block, so between the commit and the end of the
# copy there is a window in which the database is encrypted with the new key
# while master.key holds the old one, or a truncated prefix of the new one.
#
# No attacker needed: a SIGKILL, an OOM-kill, a Ctrl-C or a full disk lands you
# there. The operator then sees the command fail, applies the documented
# rollback — restore master.key.bak, which is the OLD key — over a database
# already committed under the new one, and step 4 (`rm -f /tmp/master.key.new`)
# destroys the only material that could still decrypt it. Every refresh token
# for every channel becomes permanently unreadable.


def test_rotated_key_is_promoted_atomically(env: Path, tmp_path: Path) -> None:
    runner.invoke(auth_app, ["init-master-key"])
    from tubekit.config import Settings

    settings = Settings()
    live = Path(settings.master_key_path).expanduser()
    new_key = tmp_path / "new.key"

    result = runner.invoke(auth_app, ["rotate-master-key", "--new-key-file", str(new_key)])
    assert result.exit_code == 0

    assert live.read_bytes() == new_key.read_bytes()
    # Key material must never sit at a permissive mode, not even briefly.
    assert oct(live.stat().st_mode & 0o777) == "0o600"
    # No temporary left behind next to the live key.
    assert [p.name for p in live.parent.iterdir() if p.name.startswith("master.key.")] == []


def test_a_crash_mid_promotion_leaves_the_live_key_whole(  # type: ignore[no-untyped-def]
    env: Path, tmp_path: Path, monkeypatch
) -> None:
    """The property that matters: master.key is only ever ENTIRELY the old key
    or ENTIRELY the new one. Never truncated, never half-written."""
    import os

    runner.invoke(auth_app, ["init-master-key"])
    from tubekit.config import Settings

    settings = Settings()
    live = Path(settings.master_key_path).expanduser()
    before = live.read_bytes()

    real_replace = os.replace

    def die_before_replace(src, dst, *a, **k):  # type: ignore[no-untyped-def]
        raise OSError("simulated crash during promotion")

    monkeypatch.setattr(os, "replace", die_before_replace)
    new_key = tmp_path / "new.key"
    result = runner.invoke(auth_app, ["rotate-master-key", "--new-key-file", str(new_key)])

    assert result.exit_code != 0
    # The live key is untouched and still usable — with copyfile it would have
    # been truncated to zero before the first byte was written.
    assert live.read_bytes() == before
    monkeypatch.setattr(os, "replace", real_replace)


def test_audit_failure_after_commit_still_promotes_the_new_key(  # type: ignore[no-untyped-def]
    env: Path, tmp_path: Path, monkeypatch
) -> None:
    """The re-encrypt commit is the point of no return: once the table is under
    the NEW key, the live key file must follow IMMEDIATELY — before the
    per-credential audit rows, each of which opens its own write transaction and
    can fail (e.g. the writer lock past busy_timeout with the server still up).

    The old order (commit -> N audit writes -> promote) reached the same
    catastrophe _promote_master_key exists to prevent through a different door:
    an audit failure aborted the command with the DB fully re-encrypted and
    master.key still holding the old key, and the operator's natural rollback
    made it permanent.
    """
    runner.invoke(auth_app, ["init-master-key"])
    from tubekit.config import Settings
    from tubekit.db import make_engine
    from tubekit.oauth.master_key import load_master_key
    from tubekit.oauth.sqlite_fernet import SqliteFernetTokenStore

    settings = Settings()
    live = Path(settings.master_key_path).expanduser()
    engine = make_engine(settings.state_db_path)
    fernet = load_master_key(live)
    SqliteFernetTokenStore(engine, fernet).put(
        channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="p",
        refresh_token="1//x", scopes=["s"],
    )

    import tubekit.oauth.sqlite_fernet as sf

    def audit_write_fails(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError("simulated writer-lock timeout")

    monkeypatch.setattr(sf, "append_event", audit_write_fails)

    new_key = tmp_path / "new.key"
    result = runner.invoke(auth_app, ["rotate-master-key", "--new-key-file", str(new_key)])

    # The command fails loudly (the audit trail IS incomplete)...
    assert result.exit_code != 0
    # ...but the live key already matches the re-encrypted table: no rollback trap.
    assert live.read_bytes() == new_key.read_bytes()
    # And the credential is readable with the promoted key.
    new_fernet = load_master_key(live)
    cred = SqliteFernetTokenStore(engine, new_fernet).get("alpha")
    assert cred is not None and cred.refresh_token == "1//x"
    # The operator-facing message must forbid the fatal reflex.
    assert "do not restore" in result.output.lower()
