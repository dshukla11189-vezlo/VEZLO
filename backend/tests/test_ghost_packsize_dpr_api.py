# API regression: ghost pack-size cleanup, catalogue scrub, DPR fallback ladder, auto-indent
import os
import re
import copy
import uuid
import asyncio

import pytest
import requests
from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
GHOST_ID = "d9e3e3e7-a519-45df-9f7d-bf0671e26552"
WELCOME_RID = "823d9722-94b6-4c87-a8f0-c2ad32cbf8de"
OPS = ["retailer_invoices", "retailer_dispatches", "retailer_indents",
       "qc_invoices", "qc_dispatches", "qc_indents"]


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


def _db():
    c = AsyncIOMotorClient(os.environ["MONGO_URL"])
    return c, c[os.environ["DB_NAME"]]


async def _counts():
    c, db = _db()
    try:
        return {k: await db[k].count_documents({}) for k in OPS}
    finally:
        c.close()


async def _ghost_indent():
    c, db = _db()
    try:
        return await db.retailer_indents.find_one({"items.variant_id": GHOST_ID}, {"_id": 0})
    finally:
        c.close()


async def _indent_by_id(iid):
    c, db = _db()
    try:
        return await db.retailer_indents.find_one({"id": iid}, {"_id": 0})
    finally:
        c.close()


@pytest.fixture(scope="module")
def admin():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"identifier": "admin@freshflow.com", "password": "admin123"})
    if r.status_code != 200:
        pytest.skip(f"admin login failed {r.status_code} {r.text[:200]}")
    tok = r.json().get("access_token") or r.json().get("token")
    s.headers.update({"Authorization": f"Bearer {tok}"})
    return s


# --- Cleanup endpoint + scope invariant ---
class TestCleanup:
    def test_cleanup_scope_invariant_and_indent_unchanged(self, admin):
        before = _run(_counts())
        sample_before = _run(_ghost_indent())
        r = admin.post(f"{BASE_URL}/api/qc-packaging/cleanup-ghost-ids")
        assert r.status_code == 200, r.text
        d = r.json()
        assert isinstance(d["ghost_ids_found"], list)
        assert GHOST_ID not in d["ghost_ids_found"]
        c = d["retailer_catalogue_cleanup"]
        for k in ("catalogues_cleaned", "variants_removed", "purchase_weights_removed"):
            assert isinstance(c[k], int) and c[k] >= 0
        snap = d["operational_snapshot"]
        assert snap["before"] == snap["after"]
        assert set(snap["before"].keys()) == set(OPS)
        after = _run(_counts())
        assert before == after, f"{before} != {after}"
        print("counts", before)
        # sampled indent byte-identical
        assert sample_before is not None, "expected at least one indent with ghost variant_id"
        sample_after = _run(_indent_by_id(sample_before["id"]))
        assert sample_after == sample_before
        gi = [i for i in sample_after["items"] if i.get("variant_id") == GHOST_ID]
        assert gi, "ghost variant_id should still be on indent"
        print("sample indent", sample_before["id"], [(i.get("variant_id"), i.get("variant_name"), i.get("mrp")) for i in gi])

    def test_cleanup_requires_admin(self):
        r = requests.post(f"{BASE_URL}/api/qc-packaging/cleanup-ghost-ids")
        assert r.status_code in (401, 403)

    def test_ghost_indents_count(self):
        async def _n():
            c, db = _db()
            try:
                return await db.retailer_indents.count_documents({"items.variant_id": GHOST_ID})
            finally:
                c.close()
        n = _run(_n())
        print("indents with ghost:", n)
        assert n >= 1


# --- Catalogue GET defensive filter ---
class TestCatalogue:
    def test_no_dead_ids_in_catalogue(self, admin):
        pk = admin.get(f"{BASE_URL}/api/qc-packaging")
        assert pk.status_code == 200
        pdata = pk.json()
        plist = pdata if isinstance(pdata, list) else pdata.get("items") or pdata.get("packagings") or []
        live = {p["id"] for p in plist if p.get("id")} | {"unit_piece", "unit_packet"}
        assert len(live) > 2
        r = admin.get(f"{BASE_URL}/api/retailer-catalogue")
        assert r.status_code == 200
        items = r.json()
        items = items if isinstance(items, list) else items.get("items", [])
        bad = []
        for it in items:
            for k in ("variants", "purchase_weights"):
                for v in it.get(k) or []:
                    if v not in live:
                        bad.append((it.get("product_name"), k, v))
        assert not bad, bad[:10]

    def test_defensive_filter_hides_ghost_in_db(self, admin):
        """Insert a TEST catalogue doc carrying a fake ghost id directly in DB; GET must hide it."""
        pid = f"TEST_{uuid.uuid4()}"
        fake_ghost = f"ghost-{uuid.uuid4()}"
        live_pkg = admin.get(f"{BASE_URL}/api/qc-packaging").json()
        live_pkg = live_pkg if isinstance(live_pkg, list) else live_pkg.get("items", [])
        live_id = live_pkg[0]["id"]

        async def _ins():
            c, db = _db()
            try:
                await db.retailer_catalogue.insert_one({"product_id": pid, "product_name": "TEST_ghost",
                    "variants": [fake_ghost, live_id, "unit_piece"], "purchase_weights": [fake_ghost, live_id]})
            finally:
                c.close()

        async def _del():
            c, db = _db()
            try:
                await db.retailer_catalogue.delete_many({"product_id": pid})
            finally:
                c.close()
        _run(_ins())
        try:
            items = admin.get(f"{BASE_URL}/api/retailer-catalogue").json()
            items = items if isinstance(items, list) else items.get("items", [])
            it = next(i for i in items if i.get("product_id") == pid)
            assert it["variants"] == [live_id, "unit_piece"]
            assert it["purchase_weights"] == [live_id]
        finally:
            _run(_del())

    def test_write_path_rejects_or_scrubs_dead_id(self, admin):
        """Requirement: catalogue editor must never ACCEPT a dead id."""
        pid = f"TEST_{uuid.uuid4()}"
        fake_ghost = f"ghost-{uuid.uuid4()}"

        async def _get():
            c, db = _db()
            try:
                return await db.retailer_catalogue.find_one({"product_id": pid}, {"_id": 0})
            finally:
                c.close()

        async def _del():
            c, db = _db()
            try:
                await db.retailer_catalogue.delete_many({"product_id": pid})
            finally:
                c.close()
        try:
            r = admin.post(f"{BASE_URL}/api/retailer-catalogue", json={"product_id": pid, "product_name": "TEST_w",
                           "variants": [fake_ghost], "purchase_weights": [fake_ghost]})
            stored = _run(_get())
            print("POST status", r.status_code, "stored", stored and stored.get("variants"))
            assert r.status_code >= 400 or (stored and fake_ghost not in (stored.get("variants") or [])), \
                "POST /retailer-catalogue persisted a dead pack-size id"
        finally:
            _run(_del())


# --- DPR fallback ---
class TestDPR:
    def _calc(self, admin, d="2026-10-17"):
        r = admin.get(f"{BASE_URL}/api/retailer-daily-requirement/calculate", params={"target_date": d}, timeout=120)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        rows = data.get("products") or data.get("items") or data.get("requirements") or []
        return data, rows

    def test_ginger_2kg(self, admin):
        data, rows = self._calc(admin)
        g = [x for x in rows if (x.get("product_name") or "").strip().lower() == "ginger"]
        assert g, f"no ginger row; keys={list(data.keys())}"
        g = g[0]
        print("ginger", {k: g.get(k) for k in ("qty_kg", "total_kg", "total_units", "variants", "unresolved_size", "unresolved_size_units")})
        qty = g.get("qty_kg", g.get("total_kg"))
        assert abs(qty - 2.0) < 0.05
        assert g.get("unresolved_size") is False
        assert g.get("unresolved_size_units") == 0

    def test_unresolvable_edge_case(self, admin):
        pid = f"TEST_prod_{uuid.uuid4()}"
        iid = f"TEST_ind_{uuid.uuid4()}"

        async def _ins():
            c, db = _db()
            try:
                await db.products.insert_one({"id": pid, "name": "TEST_Unresolvable", "category": "Vegetables", "order_variants": []})
                await db.retailer_indents.insert_one({"id": iid, "retailer_id": WELCOME_RID, "retailer_name": "TEST",
                    "indent_date": "2026-10-17", "delivery_date": "2026-10-17", "date": "2026-10-17", "status": "submitted",
                    "items": [{"product_id": pid, "product_name": "TEST_Unresolvable", "variant_id": f"ghost-{uuid.uuid4()}",
                               "variant_name": "Unknown Variant", "quantity": 5, "mrp": 10}]})
            finally:
                c.close()

        async def _cleanup():
            c, db = _db()
            try:
                await db.retailer_indents.delete_many({"id": iid})
                await db.products.delete_many({"id": pid})
            finally:
                c.close()
        _run(_ins())
        try:
            data, rows = self._calc(admin)
            row = [x for x in rows if x.get("product_id") == pid]
            if not row:
                pytest.fail(f"inserted indent not picked up by DPR (query mismatch?) rows={len(rows)}")
            row = row[0]
            print("edge row", row)
            assert row["unresolved_size"] is True
            assert row["unresolved_size_units"] == 5
            assert (row.get("qty_kg", row.get("total_kg")) or 0) == 0
            # no other row flagged with 0 units
            for x in rows:
                if x.get("unresolved_size"):
                    assert x.get("unresolved_size_units", 0) > 0
        finally:
            _run(_cleanup())


# --- Startup backfill log ---
def test_startup_backfill_log():
    txt = open("/var/log/supervisor/backend.err.log", errors="ignore").read()
    m = re.findall(r"Startup order_variants backfill: seeded=(\d+), had_ov=(\d+), no_history=(\d+)", txt)
    assert m
    s, h, n = map(int, m[-1])

    async def _pc():
        c, db = _db()
        try:
            return await db.products.count_documents({})
        finally:
            c.close()
    total = _run(_pc())
    print("backfill", s, h, n, "products", total)
    assert s + h + n == total


# --- Auto indent ---
def test_generate_auto_indent(admin):
    r = admin.post(f"{BASE_URL}/api/admin/generate-auto-indent",
                   json={"retailer_id": WELCOME_RID, "target_date": "2026-10-18", "basis": "sales"}, timeout=120)
    print(r.status_code, r.text[:500])
    assert r.status_code == 200
    d = r.json()
    print("keys", list(d.keys()))
