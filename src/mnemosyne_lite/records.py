"""Small records shared by the pure lite planning functions.

Plain slotted classes instead of dataclasses: importing ``dataclasses`` pulls
in ``inspect`` and ``ast`` and cost about 20 ms of cold-import time for four
value objects that need only a constructor.
"""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any


class Query:
    __slots__ = (
        "match",
        "literal",
        "namespace",
        "min_importance",
        "session_id",
        "include_global",
        "scope",
        "kinds",
        "include_expired",
        "include_superseded",
        "now",
    )

    def __init__(
        self,
        match: str | None,
        literal: str,
        namespace: str | None = None,
        min_importance: int | None = None,
        *,
        session_id: str | None = None,
        include_global: bool = True,
        scope: str | None = None,
        kinds: tuple[str, ...] | None = None,
        include_expired: bool = False,
        include_superseded: bool = False,
        now: float | None = None,
    ) -> None:
        self.match = match
        self.literal = literal
        self.namespace = namespace
        self.min_importance = min_importance
        self.session_id = session_id
        self.include_global = include_global
        self.scope = scope
        self.kinds = kinds
        self.include_expired = include_expired
        self.include_superseded = include_superseded
        self.now = now


class ThreadState:
    __slots__ = (
        "conn",
        "recall_cache",
        "pending",
        "folded_accesses",
        "pending_hits",
        "ignored_changes",
        "checkpoint_counter",
        "merge_counter",
    )

    def __init__(self) -> None:
        self.conn: Any = None
        self.recall_cache: dict[Any, Any] | None = None
        self.pending: list[tuple[str, ...]] | None = None
        self.folded_accesses: dict[str, int] | None = None
        self.pending_hits = 0
        self.ignored_changes = 0
        self.checkpoint_counter = 0
        self.merge_counter = 0


class ConsolidationPlan:
    __slots__ = ("delete_ids",)

    def __init__(self, delete_ids: tuple[str, ...]) -> None:
        self.delete_ids = delete_ids


class ToolSpec:
    __slots__ = ("name", "description", "properties", "required")

    def __init__(
        self,
        name: str,
        description: str,
        properties: dict[str, dict[str, Any]],
        required: tuple[str, ...],
    ) -> None:
        self.name = name
        self.description = description
        self.properties = properties
        self.required = required
