"""Offline embedding bake-off for DynamoDB native vector search.

Goal: decide WHICH text to embed per item BEFORE we lock the (immutable)
vector index. We compare several composition strategies on the same local
embedding model (bge-small, 384-dim — the model we'd deploy) and grade each
against a query answer-key using MRR and Hit@K.

Nothing here touches the live table or creates an index. It only reads the
corpus, embeds it in-memory a few different ways, and prints a scoreboard.

Usage:
    # 1) generate an answer-key of paraphrased topic queries (uses Claude once
    #    per batch; writes queries.json you can inspect/edit by hand afterwards)
    python bakeoff.py --gen 40

    # 2) run the bake-off against queries.json
    python bakeoff.py

    # do both in one go
    python bakeoff.py --gen 40 --run
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from pathlib import Path

# ── env + certs (same bootstrap the app uses) ───────────────────────────────
from dotenv import load_dotenv
load_dotenv()
_CA = os.getenv("AWS_CA_BUNDLE")
if _CA:
    os.environ.setdefault("REQUESTS_CA_BUNDLE", _CA)
    os.environ.setdefault("CURL_CA_BUNDLE", _CA)
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

HERE = Path(__file__).resolve().parent
QUERIES_FILE = HERE / "queries.json"
CORPUS_CACHE = HERE / "corpus.json"

# Prefer this detail row when an item has several
_DETAIL_PRIORITY = {"medium": 0, "high": 1, "low": 2}
_SUMMARY_CHARS = 2400  # ~600 tokens — the "truncated summary" lever


# ── corpus loading ──────────────────────────────────────────────────────────
def load_corpus(refresh: bool = False) -> list[dict]:
    """Full scan, one row per video_id (best available detail), summary kept."""
    if CORPUS_CACHE.exists() and not refresh:
        return json.loads(CORPUS_CACHE.read_text(encoding="utf-8"))

    # import here so --help works without AWS creds
    sys.path.insert(0, str(HERE.parent.parent))
    import storage

    table = storage._dynamo_table()
    attrs = "video_id, detail, title, summary, tags, questions"
    items, kwargs = [], {"ProjectionExpression": attrs}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek

    best: dict[str, dict] = {}
    for it in items:
        if not (it.get("summary") or "").strip():
            continue
        vid = it.get("video_id")
        prio = _DETAIL_PRIORITY.get(it.get("detail", ""), 9)
        if vid not in best or prio < best[vid]["_prio"]:
            best[vid] = {
                "video_id": vid,
                "title": it.get("title", "") or "",
                "summary": it.get("summary", "") or "",
                "tags": [str(t) for t in (it.get("tags") or [])],
                "questions": [str(q) for q in (it.get("questions") or [])],
                "_prio": prio,
            }
    corpus = list(best.values())
    for c in corpus:
        c.pop("_prio", None)
    CORPUS_CACHE.write_text(json.dumps(corpus, ensure_ascii=False, indent=2), encoding="utf-8")
    return corpus


# ── the compositions under test ─────────────────────────────────────────────
def _tags(c):      return ", ".join(c["tags"])
def _questions(c): return " | ".join(c["questions"])
def _summary(c):   return c["summary"][:_SUMMARY_CHARS]

VARIANTS: dict[str, callable] = {
    "composite_with_summary": lambda c: f"{c['title']}\nTopics: {_tags(c)}\nAnswers: {_questions(c)}\n{_summary(c)}",
    "no_summary":             lambda c: f"{c['title']}\nTopics: {_tags(c)}\nAnswers: {_questions(c)}",
    "questions_tags_only":    lambda c: f"Topics: {_tags(c)}\nAnswers: {_questions(c)}",
    "summary_only":           lambda c: f"{c['title']}\n{_summary(c)}",
}

# bge wants this instruction prepended to *queries* only (asymmetric retrieval)
_BGE_QUERY = "Represent this sentence for searching relevant passages: "


# ── embedding + metrics ──────────────────────────────────────────────────────
def _embedder():
    from fastembed import TextEmbedding
    return TextEmbedding(model_name="BAAI/bge-small-en-v1.5")


def _normalize(mat):
    import numpy as np
    mat = np.asarray(mat, dtype="float32")
    n = np.linalg.norm(mat, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return mat / n


def run_bakeoff(ks=(1, 5, 10)):
    import numpy as np
    corpus = load_corpus()
    if not corpus:
        print("No items with summaries found. Nothing to test.")
        return
    if not QUERIES_FILE.exists():
        print(f"No answer-key found at {QUERIES_FILE}. Run with --gen N first.")
        return
    queries = json.loads(QUERIES_FILE.read_text(encoding="utf-8"))
    id_to_row = {c["video_id"]: i for i, c in enumerate(corpus)}
    # keep only gold ids that are actually in the corpus
    for q in queries:
        q["relevant"] = [g for g in q["relevant"] if g in id_to_row]
    queries = [q for q in queries if q["relevant"]]

    print(f"Corpus: {len(corpus)} items  |  Queries: {len(queries)}  |  Model: bge-small (384d)\n")

    model = _embedder()
    q_vecs = _normalize(list(model.embed([_BGE_QUERY + q["query"] for q in queries])))

    rows = []
    for name, fn in VARIANTS.items():
        doc_vecs = _normalize(list(model.embed([fn(c) for c in corpus])))
        sims = q_vecs @ doc_vecs.T                    # (Q, N) cosine
        order = np.argsort(-sims, axis=1)             # ranked doc indices per query

        rr, hits = [], {k: [] for k in ks}
        for qi, q in enumerate(queries):
            gold = {id_to_row[g] for g in q["relevant"]}
            ranked = order[qi]
            # reciprocal rank of first gold hit
            rank = next((r + 1 for r, d in enumerate(ranked) if d in gold), None)
            rr.append(1.0 / rank if rank else 0.0)
            for k in ks:
                topk = set(ranked[:k].tolist())
                hits[k].append(1.0 if gold & topk else 0.0)
        rows.append((name, float(np.mean(rr)), {k: float(np.mean(hits[k])) for k in ks}))

    # scoreboard, sorted by MRR
    rows.sort(key=lambda r: -r[1])
    header = f"{'variant':<26}{'MRR':>8}" + "".join(f"{'Hit@'+str(k):>9}" for k in ks)
    print(header)
    print("-" * len(header))
    for name, mrr, hk in rows:
        print(f"{name:<26}{mrr:>8.3f}" + "".join(f"{hk[k]:>9.3f}" for k in ks))
    print(f"\nWinner (by MRR): {rows[0][0]}")
    print("MRR = avg 1/rank of the true item. Hit@K = fraction of queries whose true item is in the top K.")


# ── answer-key generation (paraphrased topic queries via Claude) ─────────────
def _foundry_client():
    import anthropic, httpx
    return anthropic.Anthropic(
        api_key=os.environ["ANTHROPIC_FOUNDRY_API_KEY"],
        base_url=os.environ.get("ANTHROPIC_FOUNDRY_ENDPOINT"),
        http_client=httpx.Client(verify=False),
    ), os.environ.get("ANTHROPIC_FOUNDRY_DEPLOYMENT", "claude-opus-4-8")


def gen_queries(n: int, batch: int = 8):
    """Sample n items; for each, ask Claude for ONE short topic query a
    researcher would type to find it. The query is paraphrased (not copied) so
    no single field gets an unfair lexical edge. Gold = that item."""
    corpus = load_corpus()
    if len(corpus) == 0:
        print("Empty corpus; cannot generate queries.")
        return
    sample = random.sample(corpus, min(n, len(corpus)))
    client, model = _foundry_client()
    out = []
    for i in range(0, len(sample), batch):
        chunk = sample[i:i + batch]
        listing = "\n\n".join(
            f"[{j}] TITLE: {c['title']}\nSUMMARY: {c['summary'][:600]}"
            for j, c in enumerate(chunk)
        )
        prompt = (
            "For each numbered item below, write ONE short natural-language search "
            "query (4-9 words) that a researcher would type to find THAT item by its "
            "core topic. Do NOT copy phrases from the text; paraphrase the concept. "
            "Output exactly one line per item as `<index>\\t<query>`.\n\n" + listing
        )
        resp = client.messages.create(
            model=model, max_tokens=600,
            messages=[{"role": "user", "content": prompt}],
        )
        text = resp.content[0].text.strip()
        for line in text.splitlines():
            if "\t" not in line:
                continue
            idx, _, query = line.partition("\t")
            idx = "".join(ch for ch in idx if ch.isdigit())
            if idx == "" or not query.strip():
                continue
            j = int(idx)
            if 0 <= j < len(chunk):
                out.append({"query": query.strip(), "relevant": [chunk[j]["video_id"]]})
        print(f"  generated {len(out)} queries so far...")
    QUERIES_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {len(out)} queries to {QUERIES_FILE}")
    print("Review/edit it by hand to make the answer-key stronger, then run the bake-off.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Offline embedding bake-off for DynamoDB vector search")
    ap.add_argument("--gen", type=int, metavar="N", help="generate N paraphrased topic queries (answer-key)")
    ap.add_argument("--run", action="store_true", help="run the bake-off (default when --gen absent)")
    ap.add_argument("--refresh", action="store_true", help="re-scan the corpus from DynamoDB")
    args = ap.parse_args()

    if args.refresh:
        load_corpus(refresh=True)
    if args.gen:
        gen_queries(args.gen)
    if args.run or not args.gen:
        run_bakeoff()
