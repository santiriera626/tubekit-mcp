"""Brokered media ingest: one-time upload URLs + verified PUT endpoint.

MCP/JSON-RPC cannot carry multi-GB blobs (base64 inflation, message limits), so
the binary travels over a separate HTTP PUT that tubekit brokers: the
``request_ingest_upload`` tool issues a short-lived one-time token persisted in
``ingest_uploads`` (this package's ledger), and the transport-level
``PUT /ingest/{token}`` endpoint streams the body into the ingest staging area,
verifies size + sha256, and atomically publishes the file into the drop zone.
"""
