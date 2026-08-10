# End-to-end tests (opt-in)

These tests perform a **real** YouTube upload against a **real** test channel.
They are skipped unless `TUBEKIT_E2E=1` is set, and they require a fully
bootstrapped channel (see `docs/runbooks/oauth-bootstrap.md`).

## Safety invariants (non-negotiable)

- The upload is always `privacy_status="private"`.
- `notify_subscribers=false` — subscribers are never pinged by a test.
- The video is tagged `tubekit-e2e` for manual cleanup.

## Required environment

| var | meaning |
|---|---|
| `TUBEKIT_E2E` | must equal `1` to enable the suite |
| `TUBEKIT_E2E_CHANNEL` | channel alias in your `channels/` registry (e.g. `e2e`) |
| `TUBEKIT_E2E_VIDEO` | absolute path to a tiny (<1 MB) test .mp4 |
| `TUBEKIT_STATE_DB_PATH` | a real `state.db` with the channel's refresh token |
| `TUBEKIT_MASTER_KEY_PATH` | the Fernet master key for that DB |

## Run

```bash
TUBEKIT_E2E=1 \
TUBEKIT_E2E_CHANNEL=e2e \
TUBEKIT_E2E_VIDEO=/abs/path/tiny.mp4 \
uv run pytest tests/e2e -v -m e2e
```
