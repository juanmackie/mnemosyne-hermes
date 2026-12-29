"""Capture-time secret redaction for the unified memory store.

Stdlib only. Applied on every write boundary (content, context, source, and
recursive metadata) so credentials never persist in SQLite or FTS5.

Two entry points:

* :func:`redact_capture_secrets` for free text (content, context, and prose
  metadata). Redacts known credential shapes, URL userinfo, labeled/JSON
  credential assignments, and high-entropy secret tokens.
* :func:`redact_metadata` for nested metadata structures. Every string gets
  the known-shape rules, credential-named dict keys always redact their
  non-empty string values, and whitespace-containing prose also gets the
  entropy heuristic.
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
# Userinfo sits between "://" and the LAST "@" before the authority ends
# (handling passwords that themselves contain "@").
_URL_USERINFO_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://([^\s/@:]*):([^\s/]+)@(?=[^\s/@])")
# A labeled assignment (plain or JSON-quoted key): optional `foo_` prefix,
# credential label, optional closing quote, then `:` or `=` and the whole value.
_CREDENTIAL_KEY_RE = re.compile(
    r"(?i)^(?:[A-Za-z0-9]+[_-])?"
    r"(?:db[_-]?pass|secret[_-]?key|auth[_-]?token|api[_-]?secret|api[_ -]?key|"
    r"access[_-]?key|private[_-]?key|password|passwd|passphrase|pwd|secret|token|credential)$"
)
_ASSIGNMENT_LABEL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])['\"]?"
    r"(?:[A-Za-z0-9]+[_-])?"
    r"(?:db[_-]?pass|secret[_-]?key|auth[_-]?token|api[_-]?secret|api[_ -]?key|"
    r"access[_-]?key|private[_-]?key|password|passwd|passphrase|pwd|secret|token|credential)"
    r"['\"]?(?![A-Za-z0-9])[ \t]*[:=][ \t]*"
)
_UNQUOTED_VALUE_RE = re.compile(r"[^\s'\",}\]]+")

# A bare token-shaped blob of 32+ characters carrying at least one digit or
# base64 symbol (+, /, =). Requiring a digit/symbol prevents ordinary pure-alpha
# CamelCase identifiers from false-positiving while catching hex/base64 secrets.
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
        spans.extend((m.start(1), m.end(2)) for m in _URL_USERINFO_RE.finditer(content))
    if not ascii_only or any(trigger in lowered for trigger in _LABEL_TRIGGERS):
        spans.extend(_assignment_spans(content))
    return spans


def _entropy_spans(content: str) -> list[tuple[int, int]]:
    return [
        (m.start(), m.end())
        for m in _HIGH_ENTROPY_TOKEN_RE.finditer(content)
        # All matched chars are ASCII [A-Za-z0-9+/=], so not isalpha() is an
        # exact, linear-time check for at least one digit or base64 symbol.
        if not (token := m.group()).isalpha() and _shannon_entropy(token) >= _ENTROPY_MIN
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
            key_is_secret = (
                isinstance(key, str) and _CREDENTIAL_KEY_RE.match(key.strip()) is not None
            )
            new_key = _redact_structured(key) if isinstance(key, str) else key
            if new_key in redacted and isinstance(new_key, str):
                suffix = 2
                while True:
                    candidate = f"{new_key}_{suffix}"
                    if candidate not in redacted and candidate not in value:
                        break
                    suffix += 1
                new_key = candidate
            if key_is_secret and isinstance(item, str) and item.strip():
                redacted[new_key] = REDACTED
            else:
                redacted[new_key] = redact_metadata(item)
        return redacted
    if isinstance(value, list):
        return [redact_metadata(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_metadata(item) for item in value)
    return value
