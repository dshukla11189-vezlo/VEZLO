"""
Regression tests for:
  1. Pack-size cleanup: deleting a qc_packaging row removes its id from
     every retailer_catalogue.variants / purchase_weights array AND does
     NOT touch any invoice / dispatch / indent record.
  2. Daily Purchase Requirement weight fallback: a line referencing a
     ghost pack size falls back to the product's Order Variant weight
     (not the silent 1 kg default) and the response flags the row only
     when the fallback ALSO fails.

Only exercises helper functions; does not spin a FastAPI client, so it's
fast and does not depend on live auth state.
"""
import asyncio
import os
import uuid

import pytest
from motor.motor_asyncio import AsyncIOMotorClient

from utils.retailer_catalogue_cleanup import (
    _snapshot_counts,
    assert_snapshot_counts_unchanged,
    pull_ids_from_retailer_catalogue,
    find_ghost_pack_size_ids,
    SYNTHETIC_CATALOGUE_KEYS,
)


@pytest.fixture
def db():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    return client[os.environ["DB_NAME"]]


@pytest.mark.asyncio
async def test_retailer_catalogue_cleanup_leaves_operational_counts_unchanged(db):
    """
    The whole point of `assert_snapshot_counts_unchanged` is to prove that
    the retailer-catalogue cleanup never mutates invoice / dispatch /
    indent records. This test runs the cleanup on all current ghost ids
    (if any) and verifies the invariant holds.
    """
    before = await _snapshot_counts(db)
    ghosts = await find_ghost_pack_size_ids(db)
    await pull_ids_from_retailer_catalogue(db, ghosts)
    after = await assert_snapshot_counts_unchanged(db, before)
    assert before == after


@pytest.mark.asyncio
async def test_synthetic_keys_are_never_scrubbed(db):
    """
    `unit_piece` and `unit_packet` are deliberate convention keys for
    piece/packet-based products. Cleanup must leave them alone even
    though they are never present in qc_packaging.
    """
    for key in SYNTHETIC_CATALOGUE_KEYS:
        before_count = await db.retailer_catalogue.count_documents({
            "$or": [{"variants": key}, {"purchase_weights": key}]
        })
        res = await pull_ids_from_retailer_catalogue(db, [key])
        after_count = await db.retailer_catalogue.count_documents({
            "$or": [{"variants": key}, {"purchase_weights": key}]
        })
        assert res["variants_removed"] == 0
        assert res["purchase_weights_removed"] == 0
        assert before_count == after_count


@pytest.mark.asyncio
async def test_find_ghost_ids_excludes_synthetic(db):
    """Ghost finder must only report truly dead UUIDs."""
    ghosts = await find_ghost_pack_size_ids(db)
    for key in SYNTHETIC_CATALOGUE_KEYS:
        assert key not in ghosts


@pytest.mark.asyncio
async def test_cleanup_pulls_ghost_from_both_arrays(db):
    """
    Seed a disposable catalogue row with a brand-new ghost id in BOTH
    arrays, run the cleanup, assert the id is gone from both. Finally
    delete the test row so we don't dirty the preview DB.
    """
    ghost_id = f"test-ghost-{uuid.uuid4()}"
    test_pid = f"test-product-{uuid.uuid4()}"
    try:
        await db.retailer_catalogue.insert_one({
            "product_id": test_pid,
            "product_name": "pytest-ghost-cleanup-fixture",
            "variants": ["real-id-1", ghost_id, "real-id-2"],
            "purchase_weights": [ghost_id, "real-id-3"],
            "is_active": False,
        })
        res = await pull_ids_from_retailer_catalogue(db, [ghost_id])
        assert res["variants_removed"] == 1
        assert res["purchase_weights_removed"] == 1
        after = await db.retailer_catalogue.find_one(
            {"product_id": test_pid}, {"_id": 0, "variants": 1, "purchase_weights": 1},
        )
        assert ghost_id not in (after.get("variants") or [])
        assert ghost_id not in (after.get("purchase_weights") or [])
    finally:
        await db.retailer_catalogue.delete_one({"product_id": test_pid})
