"""Optional int8 vector quantization and cosine scoring for the lite store.

Pure stdlib: ``struct`` packs signed 8-bit values, ``math`` computes norms and
the dot product, and a float scale per vector reconstructs the magnitude. No
numpy or fastembed dependency is required; numpy is used only when the caller
explicitly asks for it (``use_numpy=True``) and it is already installed.

``storage.py`` imports this module lazily, only inside ``store_vector()`` and
``vector_search()``, so a keyword-only store never pays for it.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Iterable

# Created lazily by PythonMemoryStorage.store_vector()/vector_search(), never
# by the base schema initializer.
MEMORY_VECTORS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS memory_vectors (
        memory_id TEXT PRIMARY KEY,
        dim INTEGER NOT NULL,
        vector BLOB NOT NULL,
        scale REAL NOT NULL,
        created_at REAL NOT NULL DEFAULT 0
    )
"""


def ensure_memory_vectors_table(conn: object) -> None:
    """Create the optional ``memory_vectors`` table if it does not exist yet."""
    conn.execute(MEMORY_VECTORS_SCHEMA)  # type: ignore[attr-defined]


def pack_int8(vec: Iterable[float]) -> tuple[bytes, float]:
    """Quantize a float vector to signed int8 bytes plus its float scale.

    ``scale = max(abs(v)) / 127.0`` (or 0.0 for an all-zero vector), and each
    stored byte is ``round(v / scale)`` clamped to [-127, 127]. Reconstructing
    with ``byte * scale`` keeps the direction and magnitude of the input.
    """
    values = [float(value) for value in vec]
    if not values:
        raise ValueError("vector cannot be empty")
    for value in values:
        if not math.isfinite(value):
            raise ValueError("vector values must be finite")
    peak = max(abs(value) for value in values)
    scale = peak / 127.0 if peak > 0.0 else 0.0
    if scale == 0.0:
        quantized = [0] * len(values)
    else:
        quantized = [
            max(-127, min(127, int(round(value / scale)))) for value in values
        ]
    return struct.pack(f"<{len(quantized)}b", *quantized), scale


def cosine_int8(
    q_bytes: bytes,
    q_scale: float,
    d_bytes: bytes,
    d_scale: float,
    *,
    use_numpy: bool = False,
) -> float:
    """Calibrated cosine similarity between two int8-packed vectors.

    The decoded vectors are ``q_byte * q_scale`` and ``d_byte * d_scale``;
    the scales cancel for positive vectors but are kept in the formula so the
    result is the true cosine of the reconstructed vectors. Zero or mismatched
    inputs behave predictably: mismatched lengths raise ``ValueError``, empty
    or zero vectors return ``0.0``. With ``use_numpy=True`` numpy is imported
    only if it is installed, and silently falls back to the stdlib loop.
    """
    count = len(q_bytes)
    if count != len(d_bytes):
        raise ValueError("vectors must have the same length")
    if count == 0:
        return 0.0
    q_scale = float(q_scale)
    d_scale = float(d_scale)
    if not (math.isfinite(q_scale) and math.isfinite(d_scale)):
        return 0.0
    if use_numpy:
        numpy_result = _cosine_numpy(q_bytes, q_scale, d_bytes, d_scale)
        if numpy_result is not None:
            return numpy_result
    q_values = struct.unpack(f"<{count}b", q_bytes)
    d_values = struct.unpack(f"<{count}b", d_bytes)
    sumprod = getattr(math, "sumprod", None)
    if sumprod is not None:
        dot = sumprod(q_values, d_values)
        q_sq = sumprod(q_values, q_values)
        d_sq = sumprod(d_values, d_values)
    else:
        dot = q_sq = d_sq = 0
        for q_value, d_value in zip(q_values, d_values, strict=True):
            dot += q_value * d_value
            q_sq += q_value * q_value
            d_sq += d_value * d_value
    if q_sq == 0 or d_sq == 0:
        return 0.0
    q_norm = math.sqrt(q_sq) * abs(q_scale)
    d_norm = math.sqrt(d_sq) * abs(d_scale)
    if q_norm == 0.0 or d_norm == 0.0:
        return 0.0
    score = (dot * q_scale * d_scale) / (q_norm * d_norm)
    return max(-1.0, min(1.0, score))


def _cosine_numpy(
    q_bytes: bytes, q_scale: float, d_bytes: bytes, d_scale: float
) -> float | None:
    """Optional numpy fast path. Returns None when numpy is not installed."""
    try:
        import numpy as np
    except ImportError:
        return None
    q = np.frombuffer(q_bytes, dtype=np.int8).astype(np.float64)
    d = np.frombuffer(d_bytes, dtype=np.int8).astype(np.float64)
    q_norm = float(np.linalg.norm(q)) * abs(q_scale)
    d_norm = float(np.linalg.norm(d)) * abs(d_scale)
    if q_norm == 0.0 or d_norm == 0.0:
        return 0.0
    score = float(np.dot(q, d)) * q_scale * d_scale / (q_norm * d_norm)
    return max(-1.0, min(1.0, score))
