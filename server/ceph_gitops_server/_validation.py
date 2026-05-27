"""Security validation and sanitization helpers."""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# Section names: alphanumeric, dots, dashes, underscores. Max 64 chars.
# Must start with alphanumeric. No path separators, no "..", no NUL.
_SECTION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Git trailer pattern: a line that looks like "Trailer-Name: value"
_TRAILER_RE = re.compile(r"^[A-Z][A-Za-z-]+:\s", re.MULTILINE)

# Sensitive parameter names whose values should be redacted in logs.
_SENSITIVE_PARAM_RE = re.compile(
    r"(password|secret|token|auth[_\s]key)\s+\S+",
    re.IGNORECASE,
)


def validate_section_name(section: str) -> bool:
    """Return True if section is a safe filesystem component.

    Rejects path traversal (``..``, ``/``, ``\\``), absolute paths,
    leading dots, NUL bytes, empty strings, and excessively long names.
    """
    if not section or "\x00" in section:
        return False
    return _SECTION_NAME_RE.match(section) is not None


def redact_for_log(text: str, *, max_length: int = 512) -> str:
    """Prepare an agent-provided string for safe inclusion in a log line.

    1. Replace control characters (``\\r``, ``\\n``, ``\\t``, C0 range)
       with spaces so the output cannot forge additional log entries.
    2. Redact values following sensitive parameter names.
    3. Truncate to *max_length* with a ``...`` suffix.
    """
    # Strip control chars (keep printable + space)
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    # Redact sensitive values
    cleaned = _SENSITIVE_PARAM_RE.sub(r"\1 ***", cleaned)
    if len(cleaned) > max_length:
        cleaned = cleaned[: max_length - 3] + "..."
    return cleaned


def sanitize_commit_field(text: str, *, max_length: int = 4096) -> str:
    """Sanitize an agent-provided field for inclusion in a git commit message.

    Preserves newlines (unlike ``redact_for_log``) but escapes any line
    that looks like a git trailer (``Signed-off-by:``, ``Co-Authored-By:``,
    etc.) by prefixing it with ``> `` so git does not parse it as metadata.

    Also strips NUL and other C0 control chars *except* ``\\n``.
    """
    # Strip C0 controls except newline
    cleaned = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", " ", text)
    # Escape trailer-looking lines
    cleaned = _TRAILER_RE.sub(lambda m: "> " + m.group(0), cleaned)
    if len(cleaned) > max_length:
        cleaned = cleaned[: max_length - 1] + "\u2026"
    return cleaned
