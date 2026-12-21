"""Tools exposed by the lite MCP server.

These are the *lite* tools, backed by the lite SQLite store. The Hermes
provider does not use them: it is engine-backed and exposes the engine's own
`mnemosyne_memory_*` tools (see integrations/hermes-provider/).
"""

from .plan import fallback_terms
from .redact import redact_capture_secrets
from .storage import PythonMemoryStorage
from .tooltable import ALIASES, TOOL_BY_NAME, schemas

SKIP_CONTEXTS = {"cron", "flush", "subagent", "background", "skill_loop"}


def tool_schemas():
    return schemas()


def _validate(name, arguments):
    spec = TOOL_BY_NAME[name]
    for key in spec.required:
        if key not in arguments:
            raise ValueError(f"Missing argument: {key}")
    for key, value in arguments.items():
        rule = spec.properties.get(key)
        if rule is None:
            raise ValueError(f"Unknown argument: {key}")
        if rule["type"] == "string":
            if not isinstance(value, str) or (rule.get("minLength") and not value.strip()):
                raise ValueError(
                    f"{key} must be a nonempty string"
                    if rule.get("minLength")
                    else f"{key} must be a string"
                )
        elif type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
            raise ValueError(f"Invalid {key}")


def _remember(storage, args, namespace):
    result = storage.remember(
        args["content"], namespace, args.get("importance", 5), context=args.get("context")
    )
    return {"ok": True, "results": [result], "count": 1, "namespace": namespace}


def _skip(reason, detail=None):
    """A capture that policy declined, with the rule that declined it.

    `status` stays "skipped" (the contract existing clients match on); `reason`
    names which rule fired, so an agent can tell a deterministic policy skip
    (never retry) from a transient failure (it would not see this shape).
    """
    payload = {"ok": True, "synced": False, "status": "skipped", "reason": reason}
    if detail is not None:
        payload["detail"] = detail
    return payload


def _sync_turn(storage, args, namespace):
    text = args["user_text"]
    # Checked in this order and reported one at a time: a turn with two skip
    # causes always reports the first, so the answer is stable across runs.
    context = args.get("execution_context")
    if context in SKIP_CONTEXTS:
        return _skip("execution_context", context)
    speaker = args.get("speaker", "user")
    if speaker != "user":
        return _skip("speaker", speaker)
    # "mnemosyne-rust" was the retired Rust policy owner; accepting it would let
    # a client that no longer exists capture turns here.
    owner = args.get("policy_owner", "mnemosyne")
    if owner not in ("", "mnemosyne"):
        return _skip("policy_owner", owner)
    if not text.strip():
        return _skip("blank_text")
    # A retried turn must not become a second memory. The stored row holds the
    # redacted text, so the comparison runs in that form; the same turn written
    # to another namespace is a different row, as it was before.
    existing = storage.find_sync_turn(redact_capture_secrets(text), namespace)
    if existing is not None:
        return {
            "ok": True,
            "synced": False,
            "status": "duplicate",
            "source_memory_id": existing,
        }
    result = storage.remember(
        text,
        namespace,
        5,
        context="sync_turn",
        kind="turn",
        session_id=args.get("session_id", ""),
        source="sync_turn",
    )
    return {"ok": True, "synced": True, "status": "captured", "source_memory_id": result["id"]}


def _search(storage, args, namespace, *, prefetch):
    limit = args.get("max_results", 10)
    results = storage.recall(
        args["query"],
        namespace=namespace,
        max_results=limit,
        min_importance=args.get("min_importance"),
    )
    # ponytail: bounded keyword fallback for conversational prefetch; use ranked
    # semantic retrieval only when measured recall quality justifies it.
    used_fallback = False
    if not results and prefetch:
        seen = set()
        for word in fallback_terms(args["query"]):
            for row in storage.recall(
                word,
                namespace=namespace,
                max_results=limit,
                min_importance=args.get("min_importance"),
            ):
                if row["id"] not in seen:
                    seen.add(row["id"])
                    results.append(row)
        results = sorted(results, key=lambda r: (r["importance"], r["created_at"]), reverse=True)[
            :limit
        ]
        used_fallback = True
    from .cards import DEFAULT_CARD_CHARS, render_recall_cards

    max_chars = args.get("max_chars", DEFAULT_CARD_CHARS)
    # count_matching repeats the whole match, so skip it when the LIMIT was not
    # reached: every match is already in `results` and the count is exact.
    total = (
        len(results)
        if used_fallback or len(results) < limit
        else storage.count_matching(
            args["query"],
            namespace=namespace,
            min_importance=args.get("min_importance"),
        )
    )
    indexed = storage.count()
    cards = render_recall_cards(
        results,
        args["query"],
        total,
        indexed,
        max_chars,
        total_is_bounded=used_fallback,
    )
    result = {
        "ok": True,
        "results": results,
        "count": len(results),
        "shown": len(results),
        "total": total,
        "namespace": namespace,
        "text": cards,
    }
    if used_fallback:
        result["total_is_bounded"] = True
    return result


def call_tool(storage: PythonMemoryStorage, name, arguments, namespace="default"):
    name = name.replace("mnemosyne.", "mnemosyne_", 1)
    name = ALIASES.get(name, name)
    if name not in TOOL_BY_NAME:
        raise ValueError(f"Unknown tool: {name}")
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    _validate(name, arguments)
    namespace = arguments.get("namespace", namespace)
    if name == "mnemosyne_memory_remember":
        return _remember(storage, arguments, namespace)
    if name == "mnemosyne_sync_turn":
        return _sync_turn(storage, arguments, namespace)
    return _search(storage, arguments, namespace, prefetch=name == "mnemosyne_prefetch")
