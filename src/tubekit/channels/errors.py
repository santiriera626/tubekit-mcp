"""Channel registry errors (ADR D1)."""

from __future__ import annotations


class UnknownChannel(Exception):
    """Raised when an alias is not in the registry.

    ``suggestions`` carries the closest known aliases by Levenshtein distance ≤ 2
    (ADR D1 "UX-before-error"). It is empty when nothing is close enough.
    """

    def __init__(self, alias: str, *, suggestions: list[str]) -> None:
        self.alias = alias
        self.suggestions = suggestions
        hint = (
            f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        )
        super().__init__(f"unknown channel alias {alias!r}.{hint}")
