"""In-process semantic search over stored composite embeddings.

No external vector store: embeddings live on the DynamoDB rows (written by
backfill_embeddings.py / embed-on-write). On first search we scan them once
into an in-memory matrix and rank by cosine (a single matrix-vector product).
At a few hundred–few thousand items this is sub-10ms and needs zero new infra.

Call reload() after new items are embedded to refresh the in-memory copy.
"""
from __future__ import annotations

import threading

import storage
import embeddings

_DETAIL_PRIORITY = {"medium": 0, "high": 1, "low": 2}
_lock = threading.Lock()
_cache = None  # {"mat": np.ndarray(N,384), "meta": [dict,...]}


def _scan_embedded():
    """Rows that carry an embedding, projecting only what search needs."""
    from boto3.dynamodb.conditions import Attr
    table = storage._dynamo_table()
    attrs = ("video_id, detail, title, #u, tags, source_platform, "
             "content_type, author, thumbnail, embedding")
    kwargs = {
        "ProjectionExpression": attrs,
        "ExpressionAttributeNames": {"#u": "url"},
        "FilterExpression": Attr("embedding").exists(),
    }
    items = []
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


def _build():
    import numpy as np
    rows = _scan_embedded()
    best = {}
    for it in rows:
        if not it.get("embedding"):
            continue
        vid = it.get("video_id")
        prio = _DETAIL_PRIORITY.get(it.get("detail", ""), 9)
        if vid not in best or prio < best[vid][0]:
            best[vid] = (prio, it)

    meta, vecs = [], []
    for _, it in best.values():
        vecs.append([float(x) for x in it["embedding"]])
        meta.append({
            "video_id": it.get("video_id"),
            "detail": it.get("detail"),
            "title": it.get("title", ""),
            "url": it.get("url", ""),
            "tags": [str(t) for t in (it.get("tags") or [])],
            "source_platform": it.get("source_platform", ""),
            "content_type": it.get("content_type", ""),
            "author": it.get("author", ""),
            "thumbnail": it.get("thumbnail", ""),
        })
    mat = np.asarray(vecs, dtype="float32") if vecs else np.zeros((0, embeddings.DIMENSIONS), "float32")
    return {"mat": mat, "meta": meta}


def ensure_loaded(force: bool = False):
    global _cache
    with _lock:
        if _cache is None or force:
            _cache = _build()
    return _cache


def reload():
    """Refresh the in-memory matrix (call after embedding new items)."""
    return ensure_loaded(force=True)


def count() -> int:
    return len(ensure_loaded()["meta"])


def search(query: str, top_n: int = 20, *,
           source_platform: str | None = None,
           content_type: str | None = None,
           tags_any: list[str] | None = None) -> list[dict]:
    """Return up to top_n items most similar to `query`, each with a 'score'.

    Optional exact filters (source_platform, content_type) and an OR tag filter
    (tags_any) are applied after ranking, mirroring the hybrid-retrieval design.
    """
    import numpy as np
    cache = ensure_loaded()
    mat, meta = cache["mat"], cache["meta"]
    if mat.shape[0] == 0:
        return []

    qv = np.asarray(embeddings.embed_query(query), dtype="float32")
    sims = mat @ qv                      # vectors are L2-normalised → cosine
    order = np.argsort(-sims)

    tagset = {t.lower() for t in (tags_any or [])}
    out = []
    for i in order:
        m = meta[i]
        if source_platform and m["source_platform"] != source_platform:
            continue
        if content_type and m["content_type"] != content_type:
            continue
        if tagset and not (tagset & {t.lower() for t in m["tags"]}):
            continue
        hit = dict(m)
        hit["score"] = round(float(sims[i]), 4)
        out.append(hit)
        if len(out) >= top_n:
            break
    return out


if __name__ == "__main__":
    import sys
    from dotenv import load_dotenv
    load_dotenv()
    q = " ".join(sys.argv[1:]) or "iceberg table format"
    print(f"corpus embedded: {count()}  |  query: {q!r}\n")
    for r in search(q, top_n=10):
        print(f"  {r['score']:.3f}  [{r['source_platform']:<13}] {r['title'][:70]}")
