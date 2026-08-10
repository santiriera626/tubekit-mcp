# Runbook — OAuth bootstrap for a channel (ADR D12)

> No Google Cloud project or `client_secret.json` yet? Start with
> [`gcp-setup.md`](gcp-setup.md) — it covers the Console side (project, APIs,
> consent screen, which OAuth client type each flow below needs).

Grants a channel an OAuth refresh token and stores it (Fernet-encrypted) in
`state.db`. Run once per channel before any upload/metadata tool can act on it.
`tubekit auth setup-channel` supports three flows: local installed-app,
headless device-code, and headless web (the only one that bootstraps a YouTube
**brand channel** — see the warning below).

`--scopes` accepts full `https://…` scope URLs or known shorthands
(`youtube`, `youtube.upload`, `youtube.readonly`, `youtube.force-ssl`,
`youtubepartner`, `yt-analytics.readonly`, `yt-analytics-monetary.readonly`);
any other value is rejected before consent is requested.

> **On the containerized VPS deployment**, run these `tubekit …` commands through
> the dedicated CLI service, which shares `/data` with the server but carries no
> Traefik labels:
> `docker compose -f compose.prod.yaml --profile cli run --rm tubekit-cli auth setup-channel …`.
> `run` allocates a TTY, so the interactive `--web` code paste works. Never use
> `docker compose run --rm tubekit …` (it registers a phantom Traefik backend).
> The device-code / web flows reach Google directly; the `tubekit-cli` service is
> on the project's default bridge network, so it has the outbound access it needs.

## Local flow (browser available)

Opens the system browser, runs the installed-app consent flow, and captures the
grant on a loopback callback. Use a **Desktop app** OAuth client.

```bash
tubekit auth setup-channel alpha \
  --channel-id UCxxxxxxxxxxxxxxxxxxxxxx \
  --gcp-project demo-project-prod \
  --client-secrets ./client_secret.json \
  --scopes youtube.upload,youtube.readonly
# browser opens consent; callback lands on 127.0.0.1:8080
```

## Headless flow (no browser, e.g. a server box)

Runs the RFC 8628 device-authorization grant: prints a short code to enter at
<https://www.google.com/device> and polls the token endpoint (honouring
`authorization_pending`/`slow_down`) until you approve.

```bash
tubekit auth setup-channel alpha \
  --channel-id UCxxxxxxxxxxxxxxxxxxxxxx \
  --gcp-project demo-project-prod \
  --client-secrets ./client_secret.json \
  --scopes youtube.upload,youtube.readonly \
  --device-code
# -> "To authorize, visit https://www.google.com/device and enter code: ABCD-EFGH"
```

> **Critical:** the device-code flow needs an OAuth client of type **"TVs and
> Limited Input devices"**. A Desktop or Web client returns `invalid_client`
> from the device endpoint.

## Headless brand-channel flow (web, manual code paste)

The device-code flow's consent screen does **not** surface Google's Brand
Account chooser: after authorizing, `channels.list?mine=true` returns 0 channels
and the stored token is useless for a brand channel. The web authorization-code
flow is the only one that shows the chooser. It needs no reachable local server —
you paste the code (or the full loopback redirect URL) back into the CLI. Use a
**Desktop app** OAuth client (loopback redirect).

```bash
tubekit auth setup-channel brand \
  --channel-id UCxxxxxxxxxxxxxxxxxxxxxx \
  --gcp-project demo-project-prod \
  --client-secrets ./client_secret.json \
  --scopes youtube.upload,youtube.readonly \
  --web
# -> prints a consent URL; open it, pick the BRAND account, authorize,
#    then paste the resulting code or the http://localhost/?code=... URL
```

> **Use `--web` for brand channels.** `--device-code` cannot bootstrap a brand
> channel because its consent screen omits the brand-account chooser. `--web`
> and `--device-code` are mutually exclusive.

## Outcome

All three flows end with a stored refresh token and an `oauth.token_granted`
audit event recording `flow: "installed_app" | "device_code" | "web"` (never the
token).

## Verify

```bash
tubekit channels show alpha --channels-dir ~/.config/tubekit/channels
# prints the channel config (alias, channel_id, gcp_project, quota, scopes) plus
# stored_scopes + token_fp read back from the stored grant. Those two lines ARE
# the bootstrap check: they only appear if the credential was written and
# decrypts. Needs no running server and no Bearer.

# /healthz reports whether a credential EXISTS (`oauth_grant_stored`), not
# whether it still refreshes. The per-channel detail is Bearer-gated (anonymously
# the endpoint returns liveness only) and the token's scope must cover the channel:
curl -s -H "Authorization: Bearer $TUBEKIT_ADMIN_TOKEN" \
  localhost:8080/healthz | jq '.channels[] | select(.alias=="alpha")'
# oauth_grant_stored should be true

# To prove the grant still WORKS, call check_oauth — it performs a real refresh
# against Google's token endpoint and charges zero YouTube quota. It returns
# oauth_ok plus valid_until_unix (the access token's expiry, ~1h out) and echoes
# channel_id, so it also confirms the alias points at the brand you expect.

```

## Notes

- `client_secret.json` is read once for the flow and **never persisted**.
- Re-running for an existing alias updates the credential row and appends a fresh
  `oauth.token_granted` event — audit history is preserved, not overwritten.
- The CLI never prints the refresh token; it surfaces only the fingerprint
  `token_fp[:8]`.

## Invariant

Only fingerprints leave the process. A lost `state.db`/`master.key` pair means
re-running this bootstrap for every channel (see `state-db-backup.md`).
