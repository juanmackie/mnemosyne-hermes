"""Capture-time secret redaction for the lite store.

Stdlib only. The shapes mirror the pinned engine's own capture boundary
(``_redact_capture_secrets`` in ``integrations/engine-patches/core-beam.py.patch``),
plus the private-key block that the MnemoBench capture guard matches. Using the
same shapes on both surfaces means text the engine refuses to store as-is is
also redacted before it reaches the lite store.

Two entry points:

* :func:`redact_capture_secrets` for free text (content and prose metadata).
  It redacts known credential shapes, URL userinfo and whole labeled values,
  then a high-entropy bare token.
* :func:`redact_metadata` for a nested metadata value. Every string still gets
  the known-shape rules; the entropy heuristic only runs on strings containing
  whitespace (free text), because a single token is structured identity data
  (an opaque id or label), never prose.
"""

import math
import re

REDACTED = "[REDACTED]"

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    r"[\s\S]*?"
    r"-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
)
_TOKEN_RE = re.compile(
    r"\b(?:gh[pous]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16,})\b"
)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE)
# Userinfo is everything between "://" and "@" when it carries a colon:
# `scheme://user:pass@host` and `scheme://:pass@host`. The span covers only
# the credentials, leaving the scheme and host readable.
_URL_USERINFO_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://([^\s/@:]*):([^\s/@]+)@")
# A labeled assignment: optional `foo_` prefix, credential label, then `:` or
# `=` and the whole value (quoted or unquoted). The engine's table only matched
# `=` and truncated values; this covers the shapes listed in P81.
_ASSIGNMENT_LABEL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:[A-Za-z0-9]+[_-])?"
    r"(?:db[_-]?pass|secret[_-]?key|auth[_-]?token|api[_-]?secret|api[_ -]?key|"
    r"access[_-]?key|private[_-]?key|password|passwd|passphrase|pwd|secret|token|credential)"
    r"(?![A-Za-z0-9])[ \t]*[:=][ \t]*"
)
_UNQUOTED_VALUE_RE = re.compile(r"[^\s'\"]+")

# A bare token-shaped blob of 32+ characters. Entropy decides: an ordinary long
# identifier (`a_very_long_descriptive_function_name`) is not in the class,
# and a hex/base64 secret is.
_HIGH_ENTROPY_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9+/=]{32,}(?![A-Za-z0-9])")
_ENTROPY_MIN = 4.0

# Necessary-condition gates for the patterns above, checked with plain
# substring search (C speed) before a regex scan runs. Each gate names a
# literal every match of its pattern must contain, so a pattern whose gate
# is absent cannot match and skipping it changes nothing:
#
# * the private-key pattern contains "-----BEGIN";
# * each token-shape alternative starts with one of these prefixes;
# * the bearer pattern is case-insensitive, so its gate runs on lowered text
#   -- but only for ASCII content. Unicode case folding matches letters that
#   .lower() does not fold to ASCII (the pattern matches "ſecret" as
#   "secret"), so non-ASCII content always runs those patterns ungated;
# * every assignment label contains one of the label triggers below;
# * a URL credential contains "://";
# * a high-entropy run is 32+ characters from a class with no whitespace, so
#   it fits inside one whitespace-free chunk of at least 32 characters.
_TOKEN_PREFIXES = ("ghp_", "gho_", "ghu_", "ghs_", "github_pat_", "sk-", "AKIA")
_LABEL_TRIGGERS = (
    "api",
    "secret",
    "token",
    "pass",
    "pwd",
    "credential",
    "access",
    "private",
)


def _shannon_entropy(value: str) -> float:
    return -sum(
        (count / len(value)) * math.log2(count / len(value))
        for count in (value.count(char) for char in set(value))
    )


def _replace_spans(content: str, spans: list[tuple[int, int]]) -> str:
    """Merge overlapping spans, then replace each from the end."""
    if not spans:
        return content
    merged: list[tuple[int, int]] = []
    for start, stop in sorted(spans):
        if stop <= start:
            continue
        if merged and start <= merged[-1][1]:
            if stop > merged[-1][1]:
                merged[-1] = (merged[-1][0], stop)
        else:
            merged.append((start, stop))
    for start, stop in reversed(merged):
        content = content[:start] + REDACTED + content[stop:]
    return content


def _assignment_spans(content: str) -> list[tuple[int, int]]:
    """Whole-value spans for `LABEL=value` / `LABEL: value` assignments."""
    spans: list[tuple[int, int]] = []
    for match in _ASSIGNMENT_LABEL_RE.finditer(content):
        start = match.start()
        index = match.end()
        if index >= len(content):
            spans.append((start, index))
            continue
        quote = content[index]
        if quote in "'\"":
            index += 1
            while index < len(content):
                char = content[index]
                if char == "\\":
                    index += 2
                    continue
                index += 1
                if char == quote:
                    break
            spans.append((start, min(index, len(content))))
            continue
        value = _UNQUOTED_VALUE_RE.match(content, index)
        spans.append((start, value.end() if value else index))
    return spans


def _known_spans(content: str) -> list[tuple[int, int]]:
    """Spans matched by known credential shapes (never the entropy heuristic)."""
    spans: list[tuple[int, int]] = []
    if "-----BEGIN" in content:
        spans.extend((m.start(), m.end()) for m in _PRIVATE_KEY_RE.finditer(content))
    if any(prefix in content for prefix in _TOKEN_PREFIXES):
        spans.extend((m.start(), m.end()) for m in _TOKEN_RE.finditer(content))
    ascii_only = content.isascii()
    lowered = content.lower() if ascii_only else ""
    if not ascii_only or "bearer" in lowered:
        spans.extend((m.start(), m.end()) for m in _BEARER_RE.finditer(content))
    if "://" in content:
        spans.extend(
            (m.start(1), m.end(2)) for m in _URL_USERINFO_RE.finditer(content)
        )
    if not ascii_only or any(trigger in lowered for trigger in _LABEL_TRIGGERS):
        spans.extend(_assignment_spans(content))
    return spans


def _entropy_spans(content: str) -> list[tuple[int, int]]:
    return [
        (m.start(), m.end())
        for m in _HIGH_ENTROPY_TOKEN_RE.finditer(content)
        if _shannon_entropy(m.group()) >= _ENTROPY_MIN
    ]


def _redact_structured(content: str) -> str:
    """Known credential shapes only: no entropy heuristic."""
    return _replace_spans(content, _known_spans(content))


def redact_capture_secrets(content: str) -> str:
    """Replace credential-shaped spans with ``[REDACTED]``, leaving the rest as-is.

    Every replacement is shorter than the span it replaces, so a caller's
    empty/whitespace/length validation belongs on the text passed in here, not
    on the result. Redaction is idempotent: no pattern matches its own output.
    """
    spans = _known_spans(content)
    if any(len(chunk) >= 32 for chunk in content.split()):
        spans.extend(_entropy_spans(content))
    return _replace_spans(content, spans)


def redact_metadata(value: object) -> object:
    """Recursively redact credentials inside caller metadata.

    Dicts, lists and tuples are rebuilt (the input is never mutated); non-string
    values are preserved. Every string gets the known credential shapes; a
    string containing whitespace is treated as free text and also gets the
    high-entropy token heuristic. A single-token value keeps opaque ids and
    labels intact unless a known shape matches.
    """
    if isinstance(value, str):
        if any(character.isspace() for character in value):
            return redact_capture_secrets(value)
        return _redact_structured(value)
    if isinstance(value, dict):
        redacted: dict[object, object] = {}
        for key, item in value.items():
            new_key = _redact_structured(key) if isinstance(key, str) else key
            if new_key in redacted and isinstance(new_key, str):
                suffix = 2
                while True:
                    candidate = f"{new_key}_{suffix}"
                    if candidate not in redacted and candidate not in value:
                        break
                    suffix += 1
                new_key = candidate
            redacted[new_key] = redact_metadata(item)
        return redacted
    if isinstance(value, list):
        return [redact_metadata(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_metadata(item) for item in value)
    return value
