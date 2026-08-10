from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tubekit.compliance import registry as compliance_registry
from tubekit.db import make_engine
from tubekit.models.cfg import ChannelConfig
from tubekit.models.video import VideoMetadata
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.services import (
    analytics as analytics_service,
)
from tubekit.services import (
    channel_report as channel_report_service,
)
from tubekit.services import (
    comments as comments_service,
)
from tubekit.services import (
    compliance as compliance_service,
)
from tubekit.services import (
    ingest as ingest_service,
)
from tubekit.services import (
    listing as listing_service,
)
from tubekit.services import (
    metadata as metadata_service,
)
from tubekit.services import (
    playlists as playlists_service,
)
from tubekit.services import (
    portfolio_report as portfolio_report_service,
)
from tubekit.services import (
    preflight as preflight_service,
)
from tubekit.services import (
    status as status_service,
)
from tubekit.services import (
    thumbnail as thumbnail_service,
)
from tubekit.services import (
    upload as upload_service,
)
from tubekit.services import (
    video_report as video_report_service,
)
from tubekit.services.deps import IngestUploadConfig, ServiceDeps


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


@pytest.fixture
def channel() -> ChannelConfig:
    return ChannelConfig(
        alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="demo-project-prod",
        quota_per_day=10000,
        oauth_scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )


@pytest.fixture
def token_store(channel: ChannelConfig) -> InMemoryTokenStore:
    store = InMemoryTokenStore()
    store.put(
        channel_alias=channel.alias,
        channel_id=channel.channel_id,
        gcp_project_id=channel.gcp_project_id,
        refresh_token="1//valid-refresh",
        scopes=channel.oauth_scopes,
    )
    return store


@pytest.fixture
def good_metadata() -> VideoMetadata:
    return VideoMetadata(
        title="A quiet instrumental mix",
        description="Background instrumental track.",
        tags=["music", "instrumental"],
        ai_disclosure=True,
        made_for_kids=False,
        category_id="10",
    )


class _AliveCredentials:
    """Stub satisfying the ``Credentials`` protocol (deps.py) for the default
    ``credentials_for``. Tests that don't probe expiry want the OAuth liveness
    check to simply pass; ``oauth_preflight`` ignores the returned value, so the
    concrete token/expiry never matter here. Tests asserting a dead grant inject
    their own raising provider instead."""

    token: str | None = "ya29.stub-access-token"
    expiry: datetime | None = None


class _StubRegistry:
    """Minimal ChannelRegistry stand-in: resolves a single known channel."""

    def __init__(self, channels: dict[str, ChannelConfig]) -> None:
        self._channels = channels

    def resolve(self, alias: str) -> ChannelConfig:
        from tubekit.channels.errors import UnknownChannel

        try:
            return self._channels[alias]
        except KeyError:
            raise UnknownChannel(alias, suggestions=[]) from None

    def aliases(self) -> list[str]:
        return list(self._channels)


@pytest.fixture
def make_deps(engine, channel, token_store):  # type: ignore[no-untyped-def]
    """Factory: build a canonical ServiceDeps with injectable upstream clients.

    `youtube` / `analytics` may be passed as ready-made fake clients; they are
    exposed through per-channel providers (`deps.youtube_for(alias)` /
    `deps.analytics_for(alias)`) that return the same fake for every alias.
    """

    def _build(
        *,
        youtube: Any = None,
        analytics: Any = None,
        registry_channels: dict[str, ChannelConfig] | None = None,
        store: Any = None,
        actor: tuple[str, str] = ("stdio", "local"),
        ingest_dir: str | None = None,
        ingest_upload: IngestUploadConfig | None = None,
        ingest_purge_after_upload: bool = True,
        credentials_for: Any = None,
    ) -> ServiceDeps:
        chans = registry_channels if registry_channels is not None else {channel.alias: channel}
        return ServiceDeps(
            engine=engine,
            registry=_StubRegistry(chans),  # type: ignore[arg-type]
            token_store=store if store is not None else token_store,
            youtube_for=lambda _alias: youtube,
            analytics_for=lambda _alias: analytics,
            credentials_for=(
                credentials_for if credentials_for is not None else (lambda _alias: _AliveCredentials())
            ),
            compliance_registry=compliance_registry,
            actor=actor,
            upload=upload_service,
            compliance=compliance_service,
            thumbnail=thumbnail_service,
            metadata=metadata_service,
            status=status_service,
            analytics_service=analytics_service,
            listing=listing_service,
            ingest=ingest_service,
            preflight=preflight_service,
            channel_report=channel_report_service,
            video_report=video_report_service,
            portfolio_report=portfolio_report_service,
            comments=comments_service,
            playlists=playlists_service,
            ingest_dir=ingest_dir,
            ingest_upload=ingest_upload,
            ingest_purge_after_upload=ingest_purge_after_upload,
        )

    return _build
