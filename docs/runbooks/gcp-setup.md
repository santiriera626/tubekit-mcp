# Runbook — Google Cloud setup from zero

Everything [`oauth-bootstrap.md`](oauth-bootstrap.md) assumes you already have:
a Google Cloud project with the YouTube APIs enabled, an OAuth consent screen,
and an OAuth client downloaded as `client_secret.json`. If you have never used
Google Cloud Console, this is the hardest part of adopting `tubekit` — budget
20–30 minutes the first time.

Nothing here is tubekit-specific; it is Google's standard OAuth onboarding,
written down because Google's own docs scatter it across half a dozen pages.

## 1. Create a project

1. Open <https://console.cloud.google.com/projectcreate> (sign in with any
   Google account — it does *not* have to be the channel's account).
2. Name it (e.g. `tubekit-mychannel`) and note the **project ID** — that is
   the value `tubekit auth setup-channel --gcp-project` wants.

No billing account is required: the YouTube Data and Analytics APIs are free
within quota.

## 2. Enable the APIs

In **APIs & Services → Library** (with your project selected), enable:

- **YouTube Data API v3** — required for everything.
- **YouTube Analytics API** — only needed for `get_analytics` and the report
  tools (`get_portfolio_report` / `get_channel_report` / `get_video_report`).

## 3. Configure the OAuth consent screen

**APIs & Services → OAuth consent screen** (Google also calls this "Google
Auth Platform → Branding/Audience" in newer consoles):

1. **User type**: *External* (unless the channel's account lives in your own
   Google Workspace org, *Internal* is not selectable).
2. App name, user support email, developer contact: fill them in — they are
   shown on the consent page to you alone while the app is in testing.
3. **Test users**: add the Google account that owns (or manages) the YouTube
   channel. Consent will fail for any account not on this list while the app
   is in *Testing* status.

### Testing vs. In production — read this before deciding

- **Testing** is enough to evaluate tubekit end-to-end, with one hard caveat:
  Google expires refresh tokens of external apps in testing after **7 days**
  ([documented](https://developers.google.com/identity/protocols/oauth2#expiration)),
  so every channel needs `tubekit auth setup-channel` re-run weekly. Do not
  operate an unattended server this way.
- **In production** removes the 7-day expiry. Publishing an app that requests
  YouTube scopes without completing Google's verification shows an
  "unverified app" warning during consent — acceptable when the only user is
  you, consenting to your own app once.
- Separately from OAuth verification, YouTube restricts **uploads from
  unaudited API projects**: for projects created after 2020-07-28 that have
  not completed the
  [YouTube API compliance audit](https://developers.google.com/youtube/v3/guides/quota_and_compliance_audits),
  videos created via `videos.insert` are locked to **private**. If you intend
  public uploads through the API, submit the audit form (free, a few weeks'
  turnaround) — or upload private and publish manually from YouTube Studio,
  which is also a defensible workflow (`upload_video` defaults to
  `privacy_status="private"` for exactly this kind of reason).

## 4. Create the OAuth client

**APIs & Services → Credentials → Create credentials → OAuth client ID.**
The client **type must match the bootstrap flow** you will use
(see [`oauth-bootstrap.md`](oauth-bootstrap.md)):

| Bootstrap flow | Required client type |
|---|---|
| Local browser (default) | **Desktop app** |
| `--web` (headless, brand channels) | **Desktop app** |
| `--device-code` (headless) | **TVs and Limited Input devices** |

Download the client as JSON and save it as `client_secret.json`. Point
`TUBEKIT_OAUTH_CLIENT_SECRETS_PATH` at this file — the server needs it at
runtime to refresh access tokens, not just at bootstrap.

> Treat `client_secret.json` like a credential: it is gitignored territory,
> never committed, never baked into an image. On the reference deployment it
> lives beside `state.db` and `master.key` under the data mount.

## 5. Quota — know your budget before the first upload

Every project gets **10,000 YouTube Data API units/day** (Pacific-midnight
reset). `upload_video` costs **1,600** — roughly six uploads a day if you do
nothing else; metadata/thumbnail writes cost 50, most reads cost 1. The
Analytics API has its own separate bucket. tubekit meters every call against
this budget (`tubekit quota status`), refuses to overdraw, and
`validate_compliance` / `check_oauth` are deliberately zero-quota so agents
can pre-flight for free. A higher ceiling goes through the same
[audit + quota extension form](https://developers.google.com/youtube/v3/guides/quota_and_compliance_audits)
mentioned above.

## Continue

With `client_secret.json` on disk you are back on the documented path:
[`oauth-bootstrap.md`](oauth-bootstrap.md) → `tubekit auth setup-channel`.
