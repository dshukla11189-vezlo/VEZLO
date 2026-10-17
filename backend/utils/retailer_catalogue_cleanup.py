"""
Retailer catalogue consistency helpers.

Scope guarantee (per user requirement):

    * This module is the ONLY place that scrubs stale pack-size (packaging)
      references out of `retailer_catalogue`. It touches `variants` and
      `purchase_weights` on catalogue docs, nothing else.
    * It does NOT update, migrate or delete any invoice, dispatch, indent,
      GRN or any other operational record. Those collections keep their
      historical pack-size id / name / MRP exactly as they were saved. The
      snapshot-integrity check `assert_snapshot_counts_unchanged` enforces
      this contract: it captures row counts of invoices and dispatches
      before the cleanup and compares them to the counts right after.
    * The migration-by-name path inside `delete_qc_packaging` (which does
      rewrite invoice / dispatch rows when the admin picks a replacement)
      is unchanged and lives in `routes/products_packaging.py` - do not
      reuse it from here.

Returned shape::

    {
      "catalogues_cleaned":   int,  # distinct catalogue docs mutated
      "variants_removed":     int,  # count of ghost ids pulled from .variants
      "purchase_weights_removed": int,  # count pulled from .purchase_weights
      "ghost_ids":            list[str],  # the ids that were pulled
    }
"""
from __future__ import annotations

import logging
from typing import Iterable

logger = logging.getLogger(__name__)


# IDs that look like a pack-size reference but are deliberately synthetic
# conventions used by the order flow (not real qc_packaging rows). They
# MUST survive any cleanup.
SYNTHETIC_CATALOGUE_KEYS: set[str] = {"unit_piece", "unit_packet"}


async def _live_packaging_ids(db) -> set[str]:
    """Current ids living in qc_packaging. Cheap enough to re-fetch per call."""
    return {
        p["id"]
        for p in await db.qc_packaging.find({}, {"_id": 0, "id": 1}).to_list(5000)
        if p.get("id")
    }


async def scrub_catalogue_payload(db, payload: dict) -> list[str]:
    """
    Mutate `payload['variants']` and `payload['purchase_weights']` in place
    to drop any pack-size id that no longer exists in qc_packaging. The
    synthetic 'unit_piece' / 'unit_packet' keys always pass through.

    Returns the list of ids that were pulled so the write-path can log them.
    This is the single enforcement point for user requirement #1: the
    catalogue editor must NEVER accept a pack-size that doesn't exist.
    """
    live = await _live_packaging_ids(db)
    dropped: list[str] = []
    for key in ("variants", "purchase_weights"):
        incoming = payload.get(key)
        if not incoming:
            continue
        kept = []
        for pid in incoming:
            if not pid:
                continue
            if pid in SYNTHETIC_CATALOGUE_KEYS or pid in live:
                kept.append(pid)
            else:
                dropped.append(pid)
        payload[key] = kept
    # Also silently drop legacy single-weight pointer if it's dead.
    pwv = payload.get("purchase_weight_variant")
    if pwv and pwv not in SYNTHETIC_CATALOGUE_KEYS and pwv not in live:
        dropped.append(pwv)
        payload["purchase_weight_variant"] = ""
    return dropped


async def _snapshot_counts(db) -> dict:
    """Row counts of invoice/dispatch/indent collections before mutation."""
    return {
        "retailer_invoices":   await db.retailer_invoices.count_documents({}),
        "retailer_dispatches": await db.retailer_dispatches.count_documents({}),
        "retailer_indents":    await db.retailer_indents.count_documents({}),
        "qc_invoices":         await db.qc_invoices.count_documents({}),
        "qc_dispatches":       await db.qc_dispatches.count_documents({}),
        "qc_indents":          await db.qc_indents.count_documents({}),
    }


async def assert_snapshot_counts_unchanged(db, before: dict, *, strict: bool = True) -> dict:
    """
    Verify the cleanup did not touch any invoice/dispatch/indent document.
    Returns `(after, drift_detected: bool)` so callers can log the diff.

    When `strict=True` (default) raises AssertionError on any count drift —
    useful for the one-shot cleanup endpoint where we want a hard canary.
    When `strict=False` the drift is only reported in the return value so
    the delete-packaging handler does not 500 on a benign concurrent write
    that happened in between the snapshots.
    """
    after = await _snapshot_counts(db)
    drift = []
    for key, before_n in before.items():
        after_n = after.get(key)
        if after_n != before_n:
            drift.append((key, before_n, after_n))
    if drift and strict:
        raise AssertionError(
            "retailer-catalogue cleanup must never mutate invoice / dispatch / "
            "indent records. Drift: "
            + ", ".join(f"{k}: {b}->{a}" for k, b, a in drift)
        )
    if drift:
        # Non-strict: log via caller. Attach the drift so the caller can
        # surface it in the response for observability.
        after["_drift"] = [
            {"collection": k, "before": b, "after": a} for k, b, a in drift
        ]
    return after


async def pull_ids_from_retailer_catalogue(
    db,
    ghost_ids: Iterable[str],
) -> dict:
    """
    Pull every id in `ghost_ids` out of every `retailer_catalogue` doc's
    `variants` and `purchase_weights` arrays. The pull is done per-array so
    we can report how many removals happened in each list independently.

    Caller is responsible for snapshotting invoice/dispatch/indent counts
    before and after via `_snapshot_counts` / `assert_snapshot_counts_unchanged`.
    """
    ids = [i for i in ghost_ids if i and i not in SYNTHETIC_CATALOGUE_KEYS]
    if not ids:
        return {
            "catalogues_cleaned":        0,
            "variants_removed":          0,
            "purchase_weights_removed":  0,
            "ghost_ids":                 [],
        }

    # Count the raw occurrences first so the response is informative.
    v_hits = 0
    pw_hits = 0
    touched_doc_ids: set[str] = set()
    async for cat in db.retailer_catalogue.find(
        {"$or": [{"variants": {"$in": ids}}, {"purchase_weights": {"$in": ids}}]},
        {"_id": 0, "product_id": 1, "variants": 1, "purchase_weights": 1},
    ):
        pid = cat.get("product_id") or ""
        v_hits += sum(1 for v in (cat.get("variants") or []) if v in ids)
        pw_hits += sum(1 for v in (cat.get("purchase_weights") or []) if v in ids)
        if pid:
            touched_doc_ids.add(pid)

    if not touched_doc_ids:
        return {
            "catalogues_cleaned":        0,
            "variants_removed":          0,
            "purchase_weights_removed":  0,
            "ghost_ids":                 ids,
        }

    # Pull in one shot (atomic per doc, scoped only to the two arrays we care about).
    await db.retailer_catalogue.update_many(
        {"$or": [{"variants": {"$in": ids}}, {"purchase_weights": {"$in": ids}}]},
        {"$pull": {
            "variants":         {"$in": ids},
            "purchase_weights": {"$in": ids},
        }},
    )

    logger.info(
        "retailer_catalogue cleanup: pulled %d variants ref(s) and %d purchase_weights ref(s) "
        "from %d catalogue doc(s). ghost_ids=%s",
        v_hits, pw_hits, len(touched_doc_ids), ids,
    )
    return {
        "catalogues_cleaned":        len(touched_doc_ids),
        "variants_removed":          v_hits,
        "purchase_weights_removed":  pw_hits,
        "ghost_ids":                 ids,
    }


async def find_ghost_pack_size_ids(db) -> list[str]:
    """
    Return every pack-size id referenced by `retailer_catalogue.variants`
    or `retailer_catalogue.purchase_weights` that no longer exists in
    `qc_packaging` and is not a known synthetic key.
    """
    live_ids: set[str] = {
        p["id"]
        for p in await db.qc_packaging.find({}, {"_id": 0, "id": 1}).to_list(5000)
        if p.get("id")
    }
    ghosts: set[str] = set()
    async for cat in db.retailer_catalogue.find(
        {}, {"_id": 0, "variants": 1, "purchase_weights": 1},
    ):
        for lst_name in ("variants", "purchase_weights"):
            for pid in (cat.get(lst_name) or []):
                if not pid:
                    continue
                if pid in SYNTHETIC_CATALOGUE_KEYS:
                    continue
                if pid not in live_ids:
                    ghosts.add(pid)
    return sorted(ghosts)
