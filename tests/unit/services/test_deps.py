from __future__ import annotations

from types import ModuleType

from tubekit.services.deps import ServiceDeps


def test_servicedeps_has_canonical_fields() -> None:
    fields = ServiceDeps.__dataclass_fields__
    # Canonical Seam 9 field set — no audit/quota/idempotency objects.
    assert set(fields) == {
        "engine",
        "registry",
        "token_store",
        "youtube_for",
        "analytics_for",
        "credentials_for",
        "compliance_registry",
        "actor",
        "upload",
        "compliance",
        "thumbnail",
        "metadata",
        "status",
        "analytics_service",
        "listing",
        "ingest",
        "preflight",
        "channel_report",
        "video_report",
        "portfolio_report",
        "comments",
        "playlists",
        "ingest_dir",
        "ingest_upload",
        "ingest_purge_after_upload",
        "token_scope",
    }


def test_servicedeps_constructs(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps()
    assert isinstance(deps.compliance_registry, ModuleType)
    assert deps.actor == ("stdio", "local")
