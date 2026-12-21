"""Pure SQL planning for lite memory queries. No SQLite dependency."""

import re

from .records import ConsolidationPlan, Query


def fold_accesses(batches: tuple[tuple[str, ...], ...] | list[tuple[str, ...]]) -> dict[str, int]:
    """Aggregate buffered recall id batches into per-memory hit increments."""
    counts: dict[str, int] = {}
    for ids in batches:
        for memory_id in ids:
            counts[memory_id] = counts.get(memory_id, 0) + 1
    return counts


def fallback_terms(query: str, *, limit: int = 8) -> tuple[str, ...]:
    """Extract distinct, bounded keyword candidates for prefetch fallback."""
    return tuple(dict.fromkeys(re.findall(r"\w{4,}", query.lower())))[:limit]


def plan_consolidation(delete_ids: tuple[str, ...] | list[str]) -> ConsolidationPlan:
    """Freeze SQLite's already-ranked duplicate losers into a delete plan."""
    return ConsolidationPlan(tuple(dict.fromkeys(delete_ids)))


def filters(query: Query, *, alias: str = "m") -> tuple[str, tuple[object, ...]]:
    """Return the shared non-match filter clauses and ordered parameters.

    Every clause refers only to columns carried by ``memories`` and by the
    covering ``recall_keys`` table, so the same planner drives full-text rank
    filtering (alias ``k``), literal scanning (alias ``m``) and prefetch's
    category query (alias ``m``).
    """
    clauses: list[str] = []
    params: list[object] = []
    if query.namespace:
        clauses.append(f"{alias}.namespace = ?")
        params.append(query.namespace)
    if query.min_importance is not None:
        clauses.append(f"{alias}.importance >= ?")
        params.append(query.min_importance)
    if query.scope == "global":
        clauses.append(f"{alias}.scope = 'global'")
    elif query.scope == "session":
        clauses.append(f"{alias}.scope = 'session'")
        if query.session_id is not None:
            clauses.append(f"{alias}.session_id = ?")
            params.append(query.session_id)
    elif query.session_id is not None:
        if query.include_global:
            clauses.append(f"({alias}.session_id = ? OR {alias}.scope = 'global')")
            params.append(query.session_id)
        else:
            clauses.append(f"{alias}.scope != 'global' AND {alias}.session_id = ?")
            params.append(query.session_id)
    if query.kinds is not None:
        if query.kinds:
            placeholders = ", ".join("?" for _ in query.kinds)
            clauses.append(f"{alias}.kind IN ({placeholders})")
            params.extend(query.kinds)
        else:
            clauses.append("0")
    if query.now is not None and not query.include_expired:
        clauses.append(f"({alias}.valid_until IS NULL OR {alias}.valid_until > ?)")
        params.append(query.now)
    if not query.include_superseded:
        clauses.append(f"{alias}.superseded_by IS NULL")
    return " AND ".join(clauses), tuple(params)


def predicate(query: Query, *, alias: str = "m") -> tuple[str, tuple[object, ...]]:
    """Return the shared recall/count WHERE predicate and ordered parameters."""
    if query.match is None:
        clause = f"instr(lower({alias}.content), lower(?)) > 0"
        params: list[object] = [query.literal]
    else:
        clause = "memories_fts MATCH ?"
        params = [query.match]
    extra, extra_params = filters(query, alias=alias)
    if extra:
        clause += f" AND {extra}"
    params.extend(extra_params)
    return clause, tuple(params)


def count_sql(query: Query) -> tuple[str, tuple[object, ...]]:
    if query.match is None:
        clause, params = predicate(query, alias="m")
        return f"SELECT COUNT(*) FROM memories m WHERE {clause}", params
    clause, params = predicate(query, alias="k")
    sql = (
        "SELECT COUNT(*) FROM memories_fts "
        "JOIN recall_keys k ON k.rowid = memories_fts.rowid "
        f"WHERE {clause}"
    )
    return sql, params
