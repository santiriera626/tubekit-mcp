"""The one-time ingest token must not survive in uvicorn's access log (#8).

`PUT /ingest/<token>` carries a bearer credential in the URL path, and uvicorn's
default access logger writes the request line verbatim: in prod that lands on
stdout, into the json-file driver (30 MB of retained history readable with
`docker logs`), while the token is still live — its default TTL is an hour.

These tests drive the REAL uvicorn logging objects rather than a hand-rolled
stand-in, because the whole defect class here is getting uvicorn's internals
wrong: the first proposed fix redacted `record.args[1]`, which is the HTTP
method, and would have hidden nothing at all.
"""

from __future__ import annotations

import logging
import logging.config
from collections.abc import Iterator

import pytest
import uvicorn.config
from uvicorn.logging import AccessFormatter

from tubekit.transport.http_main import _RedactIngestToken, install_access_log_redaction


def _installed_filters(logger: logging.Logger) -> list[_RedactIngestToken]:
    """The redaction filters currently on ``logger`` (a Logger's filter list is
    typed as accepting bare callables too, so narrow it explicitly)."""
    return [f for f in logger.filters if isinstance(f, _RedactIngestToken)]


def _access_record(path: str) -> logging.LogRecord:
    """Build the record uvicorn itself emits.

    Both protocol implementations log identically —
    `access_logger.info('%s - "%s %s HTTP/%s" %d', client_addr, method, path,
    http_version, status)` (uvicorn/protocols/http/{h11,httptools}_impl.py) — so
    the path is `args[2]`. AccessFormatter.formatMessage unpacks exactly these
    five positionally, which is what pins the index below.
    """
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("1.2.3.4:5", "PUT", path, "1.1", 200),
        exc_info=None,
    )


@pytest.fixture
def access_logger() -> Iterator[logging.Logger]:
    logger = logging.getLogger("uvicorn.access")
    before = list(logger.filters)
    yield logger
    logger.filters = before


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        pytest.param(
            "/ingest/ing_s3cr3ttokenvalue",
            "/ingest/<redacted>",
            id="put-token-is-redacted",
        ),
        pytest.param(
            "/ingest/ing_s3cr3t?probe=1",
            "/ingest/<redacted>",
            id="query-string-is-redacted-too",
        ),
        pytest.param("/mcp/", "/mcp/", id="mcp-path-untouched"),
        pytest.param("/healthz", "/healthz", id="healthz-untouched"),
        pytest.param("/ingestible", "/ingestible", id="prefix-lookalike-untouched"),
    ],
)
def test_only_the_ingest_path_is_redacted(
    access_logger: logging.Logger, path: str, expected: str
) -> None:
    install_access_log_redaction()
    record = _access_record(path)

    for f in _installed_filters(access_logger):
        assert f.filter(record) is True  # never drops the line, only rewrites it

    # Format through uvicorn's own formatter: this asserts on the line an
    # operator actually reads, so a wrong args index cannot pass.
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').formatMessage(
        record
    )
    assert f"PUT {expected} HTTP/1.1" in line
    assert "s3cr3t" not in line


def test_filter_survives_the_dictconfig_uvicorn_applies_on_run(
    access_logger: logging.Logger,
) -> None:
    """`uvicorn.run` calls `logging.config.dictConfig(LOGGING_CONFIG)` internally,
    AFTER `main()` has installed the filter. dictConfig resets a logger's
    handlers but not its filters, which is the only reason installing it before
    `uvicorn.run` works — pin that, since it is an implementation detail of the
    stdlib we are relying on."""
    install_access_log_redaction()
    logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)

    record = _access_record("/ingest/ing_s3cr3ttokenvalue")
    for f in _installed_filters(logging.getLogger("uvicorn.access")):
        f.filter(record)
    assert isinstance(record.args, tuple)
    assert record.args[2] == "/ingest/<redacted>"


def test_installing_twice_does_not_stack_filters(access_logger: logging.Logger) -> None:
    """`main()` is called once per process, but tests and embedders may not be;
    a duplicate filter is harmless but the growth is not."""
    install_access_log_redaction()
    install_access_log_redaction()
    assert len(_installed_filters(access_logger)) == 1


def test_malformed_args_are_left_alone(access_logger: logging.Logger) -> None:
    """A record shaped unlike uvicorn's access line must pass through untouched
    rather than raise — a logging filter that throws takes down the request."""
    install_access_log_redaction()
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="something else entirely",
        args=None,
        exc_info=None,
    )
    for f in _installed_filters(access_logger):
        assert f.filter(record) is True
    assert record.args is None
