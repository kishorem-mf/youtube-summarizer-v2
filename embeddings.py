"""Composite embeddings for DynamoDB native vector search.

Single source of truth for (a) HOW we turn a row into search text (the
"composite recipe" the offline bake-off picked) and (b) HOW we embed it
(bge-small, 384-dim, L2-normalised for cosine). Imported by the backfill
script, by save_result (embed-on-write), and by the semantic-search endpoint,
so all three stay in lock-step. If the recipe or model ever changes, the
vector index must be rebuilt — they are the index's immutable contract.
"""
from __future__ import annotations

import os
from decimal import Decimal

# ── locked index contract (do not change without rebuilding the index) ───────
MODEL_NAME   = "BAAI/bge-small-en-v1.5"
DIMENSIONS   = 384
DISTANCE     = "COSINE"
SUMMARY_CHARS = 2400          # ~600 tokens — the "truncated summary" lever
_BGE_QUERY   = "Represent this sentence for searching relevant passages: "

_model = None


def _get_model():
    """Load the embedding model once (downloads on first use, then cached)."""
    global _model
    if _model is None:
        ca = os.getenv("AWS_CA_BUNDLE")
        if ca:
            os.environ.setdefault("REQUESTS_CA_BUNDLE", ca)
            os.environ.setdefault("CURL_CA_BUNDLE", ca)
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        from fastembed import TextEmbedding
        _model = TextEmbedding(model_name=MODEL_NAME)
    return _model


# ── the composite recipe (bake-off winner) ──────────────────────────────────
def build_text(row: dict) -> str:
    """Compose the text we embed for an item: title + tags + questions +
    truncated summary, most-distilled signal first."""
    title = (row.get("title") or "").strip()
    tags  = ", ".join(str(t) for t in (row.get("tags") or []))
    qs    = " | ".join(str(q) for q in (row.get("questions") or []))
    summ  = (row.get("summary") or "")[:SUMMARY_CHARS]
    return f"{title}\nTopics: {tags}\nAnswers: {qs}\n{summ}"


def _l2(vec):
    import numpy as np
    v = np.asarray(vec, dtype="float32")
    n = float(np.linalg.norm(v))
    return (v / n) if n else v


def embed_text(text: str) -> list[float]:
    """Embed one passage → L2-normalised 384-float list."""
    vec = next(iter(_get_model().embed([text])))
    return _l2(vec).tolist()


def embed_query(query: str) -> list[float]:
    """Embed a search query (bge asymmetric instruction prepended)."""
    vec = next(iter(_get_model().embed([_BGE_QUERY + query])))
    return _l2(vec).tolist()


def embed_row(row: dict) -> list[float]:
    """Convenience: build_text + embed_text for a DynamoDB row."""
    return embed_text(build_text(row))


def to_dynamo_vector(vec: list[float]) -> list[Decimal]:
    """DynamoDB numbers are Decimal; floats must go through str to avoid
    Inexact errors. Returns the list to store under the 'embedding' attribute."""
    return [Decimal(str(round(float(x), 7))) for x in vec]
