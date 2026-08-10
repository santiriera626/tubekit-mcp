"""Tamper-evident, hash-chained audit log (ADR D3).

This package is pure Python persistence: it depends only on ``tubekit.db`` and
``tubekit.models``. It MUST NOT import FastMCP (ADR D10 hexagonal split).
"""
