"""Stable codes for the error text that operations return.

Operations report a failure as text starting with ``error:`` or ``not found:``. That text is
the wire format and never changes, so ``code_of`` recognizes it by its prefix and names a
code an agent can branch on. An error with no code gives None: read the text.
"""
from __future__ import annotations

PREFIXES = ("error:", "not found:")

# code -> the message prefixes that carry it. One code per distinct recovery; prefixes of
# different codes never overlap, so the order of the table does not matter.
CODES: dict[str, tuple[str, ...]] = {
    "E_DESCRIPTION_REQUIRED": ("error: description is required",),
    "E_TEXT_REQUIRED": ("error: text is required",),
    "E_NO_RESOLVED_LINK": ("error: no [[wiki-link]] resolves",
                           "error: note must link to at least one existing note",
                           "error: the result would have no [[wiki-link]]"),
    "E_SYSTEM_FOLDER": ("error: system folders are off-limits",),
    "E_PATH_ESCAPES": ("error: path escapes the vault",),
    "E_EXISTS": ("error: note already exists",),
    "E_CONFLICT": ("error: conflict: note changed",),
    "E_BAD_DATE": ("error: day must be an ISO date", "error: updated_since must be an ISO date",
                   "error: updated_until must be an ISO date", "error: as_of must be an ISO date"),
    "E_LIMIT": ("error: limit must be", "error: k must be", "error: max_chars must be"),
    "E_NOT_FOUND": ("not found:",),
    # Frontmatter's own two messages, then how ruamel opens a parser message; the parser's
    # context lines follow and are not matched.
    "E_MALFORMED_YAML": ("error: invalid or unclosed YAML frontmatter",
                         "error: frontmatter must be a YAML mapping",
                         "error: while parsing a", "error: while scanning",
                         "error: while constructing a", "error: mapping values are not allowed here",
                         "error: expected <", "error: did not find expected",
                         "error: found undefined alias", "error: unacceptable character"),
    "E_UNAVAILABLE": ("error: not available in this build",),
}


def is_error(text: str) -> bool:
    return text.startswith(PREFIXES)


def code_of(text: str) -> str | None:
    """Code of an error string, or None when the text is not a classified error."""
    return next((code for code, prefixes in CODES.items() if text.startswith(prefixes)), None)
