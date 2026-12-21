"""Deterministic precision and safety guards for lite recall.

Pure stdlib, precompiled regexes, no I/O. Four independent guards live here:

* **Identifier abstention** (`extract_identifiers`, `matches_all_identifiers`):
  a query naming a specific identifier no candidate contains is unanswerable;
  returning the nearest topical rows would fabricate an answer.
* **Temporal capture** (`extract_valid_until`): an explicitly written end date
  ("until 2026-06-01") becomes a UTC end-of-day epoch timestamp.
* **Correction grouping** (`extract_correction_group`, `extract_subject_group`):
  explicit corrections (`Correction:`, `Actually,`, `Update:`) carry the
  normalized subject key that groups them with the statements they correct.
* **Correction priority** (`is_historical_query`, `apply_correction_priority`):
  a subject's newest correction ranks first inside its group, unless the query
  is explicitly backward-looking.
"""

import re
from collections.abc import Iterable
from datetime import UTC, datetime

# ---------------------------------------------------------------------------
# Identifier abstention
# ---------------------------------------------------------------------------
# Same token grammar as the engine's lexical recall: words, optionally joined
# by common identifier separators, so `srv_copper12-01` stays one token while
# trailing prose punctuation is not absorbed.
_IDENTIFIER_TOKEN_RE = re.compile(r"(?u)[^\W_][\w]*(?:[_.:/+-]+[^\W_][\w]*)*")
# An identifier carries both a digit and a letter. A bare year or numeric date
# ("2031", "2026-06-01") is ordinary query vocabulary and never abstains.
_IDENTIFIER_RE = re.compile(r"^(?=.*[0-9])(?=.*[a-z])[a-z0-9][a-z0-9_-]*$")
# Opaque lowercase ids also occur without a digit: a word plus four hex chars
# ("kestrelfbcc"). That stays eligible unless the suffix is an ordinary English
# ending, where the rule would abstain on "barricade", "interface", "replaced",
# "embedded" or "proceeded" instead of on an unknown id.
_IDENTIFIER_HEX_SUFFIX_RE = re.compile(r"^[a-z]{4,}([a-f]{4})$")
_ORDINARY_HEX_SUFFIXES = frozenset(
    {
        "aced",  # replaced, surfaced, disgraced, embraced
        "aded",  # degraded, upgraded, persuaded, blockaded
        "eded",  # proceeded, exceeded, succeeded, conceded
        "ffed",  # handcuffed, overstaffed, restuffed
        "dded",  # embedded, added
        "cade",  # barricade, motorcade, cavalcade, decade
        "cede",  # precede, concede, recede, accede
        "ceed",  # succeed, proceed, exceed
        "face",  # interface, preface, surface
        "fade",
        "deed",  # indeed
        "feed",
        "bead",
        "dead",
        "cafe",
    }
)


_COMMON_TECH_TOKENS = frozenset(
    {
        "amd64",
        "arm64",
        "base32",
        "base64",
        "bf16",
        "css3",
        "ec2",
        "es6",
        "float16",
        "float32",
        "float64",
        "fp16",
        "fp32",
        "fts5",
        "h264",
        "h265",
        "html5",
        "http2",
        "http3",
        "int8",
        "int16",
        "int32",
        "int64",
        "ipv4",
        "ipv6",
        "json5",
        "k8s",
        "md5",
        "mp3",
        "mp4",
        "oauth2",
        "python3",
        "sha1",
        "sha256",
        "sha512",
        "sqlite3",
        "tls12",
        "tls13",
        "uint8",
        "uint32",
        "uint64",
        "utf8",
        "utf16",
        "utf32",
        "win32",
        "win64",
        "x86",
        "x64",
    }
)


def _identifier_shaped(token: str) -> bool:
    """True when *token* has an identifier shape rather than ordinary wording."""
    if token in _COMMON_TECH_TOKENS:
        return False
    if _IDENTIFIER_RE.match(token):
        return True
    match = _IDENTIFIER_HEX_SUFFIX_RE.match(token)
    return match is not None and match.group(1) not in _ORDINARY_HEX_SUFFIXES


def _identifier_appears(token: str, haystack: str) -> bool:
    """True when *token* appears in *haystack* at a non-alphanumeric boundary.

    A plain substring test reads "copper12" as present in "copper120". Only a
    non-alphanumeric boundary counts: "copper12-01" and "srv_copper12" match,
    "copper120" and "x_copper1200" do not.
    """
    return re.search(rf"(?<![0-9a-z]){re.escape(token)}(?![0-9a-z])", haystack) is not None


def extract_identifiers(query: str) -> tuple[str, ...]:
    """Return the distinct identifier-shaped tokens in *query*, lowercased."""
    if not query:
        return ()
    seen: set[str] = set()
    found: list[str] = []
    for token in _IDENTIFIER_TOKEN_RE.findall(query.lower()):
        if len(token) < 4 or token in seen or not _identifier_shaped(token):
            continue
        seen.add(token)
        found.append(token)
    return tuple(found)


def matches_all_identifiers(query: str, texts: Iterable[object]) -> bool:
    """True when every identifier named by *query* appears in *texts*.

    *texts* is any iterable of strings (use it with the candidate rows'
    contents). A query without identifiers always passes: there is nothing to
    abstain on.
    """
    identifiers = extract_identifiers(query)
    if not identifiers:
        return True
    haystack = "\n".join(str(text or "") for text in texts).lower()
    return all(_identifier_appears(token, haystack) for token in identifiers)


# ---------------------------------------------------------------------------
# Temporal capture
# ---------------------------------------------------------------------------
_DATE_PATTERN = r"(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})"
# Only an explicit end-date phrase sets an expiry. A plain date in prose
# ("the release is on 2026-06-01") is not an expiry and must not match.
_UNTIL_RE = re.compile(
    rf"\b(?:valid\s+until|valid\s+through|expires?(?:\s+on)?|until|through|thru|"
    rf"till|no\s+later\s+than)\s+({_DATE_PATTERN})",
    re.IGNORECASE,
)


def _parse_date(text: str):
    cleaned = " ".join(text.replace(",", " ").replace("/", "-").split())
    if not cleaned:
        return None
    if cleaned[0].isalpha():
        for pattern in ("%B %d %Y", "%b %d %Y"):
            try:
                return datetime.strptime(cleaned.title(), pattern).date()
            except ValueError:
                continue
        return None
    parts = cleaned.split("-")
    if len(parts) != 3:
        return None
    try:
        return datetime(int(parts[0]), int(parts[1]), int(parts[2])).date()
    except ValueError:
        return None


def extract_valid_until(content: str) -> float | None:
    """Parse an explicit end-date phrase into a UTC end-of-day epoch float.

    Recognised phrasing includes ``until``, ``valid until``, ``valid through``,
    ``expires``, ``expires on``, ``thru``, ``till`` and ``no later than``
    followed by a date. The timestamp is 23:59:59 UTC on that date. Plain
    prose dates without end-date phrasing, and invalid dates, return ``None``.
    """
    if not content:
        return None
    match = _UNTIL_RE.search(content)
    if match is None:
        return None
    parsed = _parse_date(match.group(1))
    if parsed is None:
        return None
    return datetime(parsed.year, parsed.month, parsed.day, 23, 59, 59, tzinfo=UTC).timestamp()


# ---------------------------------------------------------------------------
# Correction grouping and priority
# ---------------------------------------------------------------------------
# A leading bracketed speaker label is metadata, not part of the subject.
_SPEAKER_LABEL_RE = re.compile(r"^\s*\[[A-Za-z]+\]\s*")
_CORRECTION_RE = re.compile(
    r"^\s*(?:\[[A-Za-z]+\]\s*|[A-Za-z_]+:\s*)*"
    r"(?:(?:correction|update|to\s+correct)\b[\s,:]+|actually[\s,:]+)",
    re.IGNORECASE,
)
# The subject ends at the first copula or delimiter:
# is/are/was/were/has/have/uses, comma/semicolon/colon, = or -.
_SUBJECT_END_RE = re.compile(
    r"\b(?:is|are|was|were|be|been|becomes?|will|has|have|had|uses|use)\b|"
    r"[,;:]|[=]|[-–—]",
    re.IGNORECASE,
)
_SUBJECT_PUNCT_RE = re.compile(r"[^a-z0-9 ]+")
# Explicit backward-looking wording asks for the old value; newest-correction
# priority stays out of that answer. Bare "was"/"were" are intentionally
# excluded so ordinary questions like "What was the port for svc7?" still
# surface the latest correction unless historical framing is explicit.
_QUERY_HISTORICAL_RE = re.compile(
    r"\b(?:before|previously|previous|earlier|originally|formerly|history|"
    r"at\s+the\s+time|back\s+then|used\s+to|changed\s+from|old\s+value)\b",
    re.IGNORECASE,
)

# Stopwords stripped only during natural-language fallback when strict FTS5
# AND returns zero hits.
_NL_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "being",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "earlier",
        "for",
        "formerly",
        "from",
        "had",
        "has",
        "have",
        "history",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "of",
        "old",
        "on",
        "or",
        "originally",
        "our",
        "previous",
        "previously",
        "should",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "used",
        "user",
        "value",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)
_NL_TOKEN_RE = re.compile(r"(?u)[^\W_][\w-]*")


def extract_nl_content_terms(query: str) -> tuple[str, ...]:
    """Return informative terms for natural-language FTS fallback, or ().

    Returns a non-empty tuple only when *query* actually contained natural-
    language framing (at least one stopword or trailing question mark) that
    caused strict all-token FTS matching to miss. Plain keyword/phrase queries
    keep their exact all-token semantics.
    """
    if not query:
        return ()
    tokens = _NL_TOKEN_RE.findall(query.lower())
    if len(tokens) < 2:
        return ()
    has_nl_framing = "?" in query or any(tok in _NL_STOPWORDS for tok in tokens)
    if not has_nl_framing:
        return ()
    content = tuple(
        dict.fromkeys(tok for tok in tokens if tok not in _NL_STOPWORDS and len(tok) >= 2)
    )
    return content


def extract_subject_group(content: str) -> str | None:
    """Return the normalized subject of a statement, or None when empty.

    Strips a leading speaker label and correction marker, keeps the words
    before the first copula or delimiter, lowercases them, strips punctuation
    and collapses whitespace. Base statements and corrections about the same
    subject produce the same key.
    """
    text = _SPEAKER_LABEL_RE.sub("", content or "").strip()
    text = _CORRECTION_RE.sub("", text).strip().lower()
    if not text:
        return None
    match = _SUBJECT_END_RE.search(text)
    if match:
        text = text[: match.start()]
    subject = " ".join(_SUBJECT_PUNCT_RE.sub(" ", text).split())
    return subject or None


def extract_correction_group(content: str) -> str | None:
    """Return the subject group when *content* is an explicit correction."""
    if not content or _CORRECTION_RE.match(content) is None:
        return None
    return extract_subject_group(content)


def is_historical_query(query: str) -> bool:
    """True when the query explicitly asks for a previous value."""
    return bool(query) and _QUERY_HISTORICAL_RE.search(query) is not None


def _row_time(row: dict) -> float:
    value = row.get("created_at")
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def apply_correction_priority(rows: list[dict], query: str) -> list[dict]:
    """Place each subject's newest correction first among its own group rows.

    A group exists only when a candidate row is an explicit correction with a
    usable subject. Corrections sort newest first; base statements sharing the
    subject follow in their original order. Only the result slots the group
    already occupied are reordered, so unrelated rows keep their rank.
    Historical queries leave the list untouched.
    """
    if not rows or is_historical_query(query):
        return list(rows)
    corrections: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        content = str(row.get("content") or "")
        group = row.get("correction_group") or extract_correction_group(content)
        if not group:
            continue
        corrections.setdefault(str(group), []).append(index)
    if not corrections:
        return list(rows)
    slots: dict[str, list[int]] = {group: [] for group in corrections}
    for index, row in enumerate(rows):
        content = str(row.get("content") or "")
        group = row.get("correction_group") or extract_subject_group(content)
        if group is not None and str(group) in slots:
            slots[str(group)].append(index)
    ordered = list(rows)
    for group, indexes in slots.items():
        if len(indexes) < 2:
            continue
        correction_indexes = set(corrections[group])
        newest_first = sorted(
            corrections[group],
            key=lambda i: (_row_time(rows[i]), i),
            reverse=True,
        )
        base_indexes = [i for i in indexes if i not in correction_indexes]
        reordered = newest_first + base_indexes
        for slot, source in zip(indexes, reordered, strict=True):
            ordered[slot] = rows[source]
    return ordered
