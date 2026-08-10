"""stdio entry point (ADR D11). Runs the FastMCP app over stdio.

stdio inherits OS trust (D7): there is NO token auth on this transport.
"""

from __future__ import annotations

import argparse

from tubekit import __version__
from tubekit.config import Settings
from tubekit.process import harden_file_creation_mask
from tubekit.server import build_app


def main(argv: list[str] | None = None) -> int:
    harden_file_creation_mask()
    parser = argparse.ArgumentParser(prog="tubekit-mcp-stdio")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--channels", default=None, help="path to channels registry file")
    args = parser.parse_args(argv)
    if args.version:
        print(f"tubekit-mcp-stdio {__version__}")
        return 0

    built = build_app(
        Settings(), actor_type="stdio", actor_id="local", channels_path=args.channels
    )
    built.mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
