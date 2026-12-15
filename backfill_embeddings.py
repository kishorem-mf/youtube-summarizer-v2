"""Backfill composite embeddings onto existing rows.

For every video_id we pick ONE row (best available detail) and write the
`embedding` attribute onto just that row — so the vector index holds one entry
per video, not one per detail level. Rows left without the attribute simply
aren't indexed. Additive and idempotent: re-running only fills gaps unless
--force is given.

    python backfill_embeddings.py              # dry run: report what WOULD change
    python backfill_embeddings.py --write       # actually write embeddings
    python backfill_embeddings.py --write --force  # re-embed even rows that have one
"""
from __future__ import annotations

import argparse
import sys

from dotenv import load_dotenv
load_dotenv()

import storage
import embeddings

_DETAIL_PRIORITY = {"medium": 0, "high": 1, "low": 2}


def _scan_all():
    table = storage._dynamo_table()
    attrs = "video_id, detail, title, summary, tags, questions, embedding"
    items, kwargs = [], {"ProjectionExpression": attrs}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


def _pick_best(items):
    """One row per video_id, preferring medium > high > low, summary required."""
    best = {}
    for it in items:
        if not (it.get("summary") or "").strip():
            continue
        vid = it.get("video_id")
        prio = _DETAIL_PRIORITY.get(it.get("detail", ""), 9)
        if vid not in best or prio < best[vid]["_prio"]:
            it["_prio"] = prio
            best[vid] = it
    return list(best.values())


def main():
    ap = argparse.ArgumentParser(description="Backfill composite embeddings")
    ap.add_argument("--write", action="store_true", help="actually write (default: dry run)")
    ap.add_argument("--force", action="store_true", help="re-embed rows that already have one")
    args = ap.parse_args()

    rows = _pick_best(_scan_all())
    todo = [r for r in rows if args.force or not r.get("embedding")]
    print(f"videos with a summary : {len(rows)}")
    print(f"needing an embedding   : {len(todo)}  ({'force' if args.force else 'missing only'})")
    if not args.write:
        print("\nDRY RUN — no writes. Re-run with --write to apply.")
        for r in todo[:5]:
            print(f"  would embed {r['video_id']} [{r.get('detail')}] :: {(r.get('title') or '')[:60]}")
        if len(todo) > 5:
            print(f"  ... and {len(todo) - 5} more")
        return

    table = storage._dynamo_table()
    done = 0
    for r in todo:
        try:
            vec = embeddings.to_dynamo_vector(embeddings.embed_row(r))
            table.update_item(
                Key={"video_id": r["video_id"], "detail": r["detail"]},
                UpdateExpression="SET embedding = :e, embed_model = :m, embed_dims = :d",
                ExpressionAttributeValues={
                    ":e": vec,
                    ":m": embeddings.MODEL_NAME,
                    ":d": embeddings.DIMENSIONS,
                },
            )
            done += 1
            if done % 25 == 0:
                print(f"  ...{done}/{len(todo)}")
        except Exception as e:
            print(f"  ERROR {r.get('video_id')}: {e}", file=sys.stderr)
    print(f"\nEmbedded {done}/{len(todo)} rows.")


if __name__ == "__main__":
    main()
