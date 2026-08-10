"""Interactive OAuth bootstrap: installed-app + device-code flows (ADR D12).

Both flows end with a refresh token persisted via the configured TokenStore
and an ``oauth.token_granted`` audit event. The refresh token is NEVER printed
or returned — only ``token_fp[:8]``. ``client_secret.json`` is read once and
not persisted by tubekit.
"""

from __future__ import annotations

import json
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.engine import Engine

from tubekit.audit.events import EventType
from tubekit.audit.log import append_event
from tubekit.oauth.store import TokenStore, fingerprint

FlowName = str  # "installed_app" | "device_code" | "web"

# RFC 8628 device-authorization endpoint (Google). The token endpoint is read
# from the client config (``token_uri``) so test fixtures can override it.
_DEVICE_CODE_ENDPOINT = "https://oauth2.googleapis.com/device/code"
_DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"

# Authorization-code endpoint for the headless web flow. The loopback redirect
# is never actually served — the user pastes the code (or the redirect URL) back.
_AUTH_CODE_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
_WEB_REDIRECT_URI = "http://localhost"

_SCOPE_BASE = "https://www.googleapis.com/auth/"
# Accepted YouTube/Analytics scope shorthands, expanded to their full URLs.
_KNOWN_SHORTHANDS = (
    "youtube",
    "youtube.upload",
    "youtube.readonly",
    "youtube.force-ssl",
    "youtubepartner",
    "yt-analytics.readonly",
    "yt-analytics-monetary.readonly",
)


def normalize_scopes(raw: list[str]) -> list[str]:
    """Expand known shorthands to full scope URLs; pass ``https://`` URLs through.

    Anything else is rejected with a clear error so a typo never silently
    requests the wrong (or no) consent.
    """
    out: list[str] = []
    for scope in raw:
        if scope.startswith("https://"):
            out.append(scope)
        elif scope in _KNOWN_SHORTHANDS:
            out.append(_SCOPE_BASE + scope)
        else:
            raise ValueError(
                f"unknown OAuth scope shorthand: {scope!r} "
                f"(use a full https:// scope URL or one of {_KNOWN_SHORTHANDS})"
            )
    return out


# Each flow returns (refresh_token, granted_scopes). `None` for the scopes means
# the flow could not report them — never "nothing was granted" (see setup_channel).
_GrantedScopes = list[str] | None
_InstalledAppFlow = Callable[[dict[str, Any], list[str], int], tuple[str, _GrantedScopes]]
_HeadlessFlow = Callable[[dict[str, Any], list[str]], tuple[str, _GrantedScopes]]


@dataclass(frozen=True)
class BootstrapResult:
    """Safe-to-log result of a bootstrap. Carries no secret material."""

    channel_alias: str
    channel_id: str
    token_fp: str
    flow: FlowName
    scopes: list[str]


def _split_granted(scope_field: object) -> list[str] | None:
    """Parse an OAuth ``scope`` response field into a list, or None if absent.

    Google returns the granted scopes as a single space-delimited string. None
    means "this response did not say", which is NOT the same as "nothing was
    granted" — see :func:`setup_channel`.
    """
    if isinstance(scope_field, str) and scope_field.strip():
        return scope_field.split()
    if isinstance(scope_field, list) and scope_field:
        return [str(s) for s in scope_field]
    return None


def _default_run_installed_app(
    client_config: dict[str, Any], scopes: list[str], port: int
) -> tuple[str, list[str] | None]:
    """Real installed-app flow: local 127.0.0.1 listener + browser consent.

    Returns ``(refresh_token, granted_scopes)``. ``google_auth_oauthlib`` builds
    the Credentials with ``granted_scopes=session.token.get("scope")``, so what
    Google actually consented to is available here and must not be dropped —
    it is what gets stored and attested (audit #4). Imported lazily so tests
    need no network.
    """
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_config(client_config, scopes=scopes)
    credentials = flow.run_local_server(host="127.0.0.1", port=port, open_browser=True)
    if not credentials.refresh_token:
        raise RuntimeError(
            "Google did not return a refresh token (consent may have been re-used)"
        )
    return str(credentials.refresh_token), _split_granted(
        getattr(credentials, "granted_scopes", None)
    )


def _default_run_device_code(
    client_config: dict[str, Any],
    scopes: list[str],
    *,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, list[str] | None]:
    """Real RFC 8628 device-authorization grant for headless hosts (ADR D12).

    ``google-auth-oauthlib`` dropped ``Flow.run_console`` in 1.0.0, so we drive
    the handshake directly: request a device code, show the verification URL and
    user code, then poll the token endpoint honouring ``authorization_pending``
    and ``slow_down``. ``transport``/``sleep`` are test seams.
    """
    app = client_config.get("installed") or client_config.get("web")
    if not app:
        raise RuntimeError(
            "client_secret.json must contain an 'installed' or 'web' client "
            "of type 'TVs and Limited Input devices'"
        )
    client_id = app["client_id"]
    client_secret = app["client_secret"]
    token_uri = app.get("token_uri", _DEFAULT_TOKEN_URI)

    with httpx.Client(transport=transport) as client:
        auth = client.post(
            _DEVICE_CODE_ENDPOINT,
            data={"client_id": client_id, "scope": " ".join(scopes)},
        )
        auth.raise_for_status()
        grant = auth.json()
        verification_url = grant.get("verification_url") or grant.get("verification_uri")
        print(
            f"To authorize, visit {verification_url} and enter code: "
            f"{grant['user_code']}"
        )

        device_code = grant["device_code"]
        interval = float(grant.get("interval", 5))
        while True:
            sleep(interval)
            resp = client.post(
                token_uri,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "device_code": device_code,
                    "grant_type": _DEVICE_GRANT_TYPE,
                },
            )
            payload = resp.json()
            if resp.status_code == 200:
                refresh_token = payload.get("refresh_token")
                if not refresh_token:
                    raise RuntimeError("device-code grant did not yield a refresh token")
                # The token endpoint reports what was actually consented to in
                # `scope`; dropping it is what let a narrowed consent be recorded
                # as a full one (audit #4).
                return str(refresh_token), _split_granted(payload.get("scope"))
            error = payload.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            raise RuntimeError(f"device-code grant failed: {error}")


def _default_run_web(
    client_config: dict[str, Any],
    scopes: list[str],
    *,
    prompt: Callable[[str], str] = input,
    transport: httpx.BaseTransport | None = None,
) -> tuple[str, list[str] | None]:
    """Headless web authorization-code flow with manual code paste (ADR D12).

    This is the only flow that surfaces Google's Brand Account chooser, so it is
    the one that can bootstrap a YouTube brand channel. It needs no reachable
    local server: we print the consent URL, the operator authorizes (picking the
    brand account) and pastes either the bare ``code`` or the full loopback
    redirect URL, which we exchange for a refresh token. Requires a Desktop/Web
    OAuth client (loopback redirect). ``transport`` is a test seam.
    """
    app = client_config.get("installed") or client_config.get("web")
    if not app:
        raise RuntimeError(
            "client_secret.json must contain an 'installed' or 'web' client"
        )
    client_id = app["client_id"]
    client_secret = app["client_secret"]
    token_uri = app.get("token_uri", _DEFAULT_TOKEN_URI)

    auth_url = _AUTH_CODE_ENDPOINT + "?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": _WEB_REDIRECT_URI,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "prompt": "consent",
        }
    )
    print(
        "Open this URL, authorize (pick the brand account), then paste the "
        f"redirect URL or code:\n\n{auth_url}\n"
    )
    raw = prompt("code or redirect URL: ").strip()
    if "code=" in raw:
        codes = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query).get("code")
        if not codes:
            raise RuntimeError(
                "could not extract a 'code' query parameter from the pasted URL; "
                "paste the bare authorization code instead"
            )
        raw = codes[0]

    with httpx.Client(transport=transport) as client:
        resp = client.post(
            token_uri,
            data={
                "code": raw,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": _WEB_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
        )
        resp.raise_for_status()
        token_response = resp.json()
        refresh_token = token_response.get("refresh_token")
    if not refresh_token:
        raise RuntimeError(
            "web flow did not yield a refresh token (use prompt=consent)"
        )
    return str(refresh_token), _split_granted(token_response.get("scope"))


def setup_channel(
    *,
    engine: Engine,
    store: TokenStore,
    channel_alias: str,
    channel_id: str,
    gcp_project_id: str,
    client_secrets_path: Path,
    scopes: list[str],
    device_code: bool,
    web: bool = False,
    installed_app_port: int = 8080,
    run_installed_app: _InstalledAppFlow = _default_run_installed_app,
    run_device_code: _HeadlessFlow = _default_run_device_code,
    run_web: _HeadlessFlow = _default_run_web,
) -> BootstrapResult:
    """Run the chosen OAuth flow, persist the refresh token, audit, and return
    a secret-free :class:`BootstrapResult`.

    What gets stored and attested is what Google GRANTED, not what we asked for
    (audit #4). Google granting less than requested is ordinary — the user unticks
    a box on the consent screen — and the refresh token arrives either way, so the
    old code could not tell: it wrote an `oauth.token_granted` into the hash-sealed
    append-only chain naming a permission that had never been given. That is a
    permanent, non-repudiable attestation of something untrue, in the log ADR D3
    exists to make evidentiary; downstream `channels show` printed it as
    `granted_scopes` and `check_oauth` answered `oauth_ok: true` (it only proves
    the refresh works, not its reach), so the real failure surfaced much later as
    a 403 from the Data API.

    A narrowed consent now fails loudly instead, before anything is persisted. A
    flow that reports ``None`` could not tell us — which is not the same as
    "nothing granted" — so the requested list is stored, as before, but only in
    the case where that is genuinely unavoidable.
    """
    if web and device_code:
        raise ValueError("choose at most one of web and device_code, not both")
    client_config = json.loads(Path(client_secrets_path).read_text(encoding="utf-8"))

    if web:
        refresh_token, granted = run_web(client_config, scopes)
        flow: FlowName = "web"
    elif device_code:
        refresh_token, granted = run_device_code(client_config, scopes)
        flow = "device_code"
    else:
        refresh_token, granted = run_installed_app(client_config, scopes, installed_app_port)
        flow = "installed_app"

    if granted is not None:
        missing = [s for s in scopes if s not in granted]
        if missing:
            raise RuntimeError(
                "consent granted fewer scopes than requested: "
                f"{', '.join(missing)}; re-run and accept all of them"
            )
    effective_scopes = granted if granted is not None else scopes

    token_fp = fingerprint(refresh_token)
    store.put(
        channel_alias=channel_alias,
        channel_id=channel_id,
        gcp_project_id=gcp_project_id,
        refresh_token=refresh_token,
        scopes=effective_scopes,
    )
    append_event(
        engine,
        event_type=EventType.OAUTH_TOKEN_GRANTED,
        channel_alias=channel_alias,
        channel_id=channel_id,
        actor_type="system",
        actor_id="local",
        payload={"scopes": effective_scopes, "token_fp": token_fp, "flow": flow},
    )
    # `refresh_token` goes out of scope here; nothing else ever holds it.
    return BootstrapResult(
        channel_alias=channel_alias,
        channel_id=channel_id,
        token_fp=token_fp,
        flow=flow,
        scopes=effective_scopes,
    )
