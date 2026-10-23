# Dispatch Planning: full packaging catalog in variant_options + variant_id save round-trip
import os
import pytest
import requests

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL').rstrip('/')
DATE = "2026-10-18"


@pytest.fixture(scope="module")
def client():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"identifier": "admin@freshflow.com", "password": "admin123"})
    if r.status_code != 200:
        pytest.skip("admin login failed")
    d = r.json()
    s.headers.update({"Authorization": f"Bearer {d.get('token') or d.get('access_token')}"})
    return s


@pytest.fixture(scope="module")
def plan(client):
    r = client.get(f"{BASE_URL}/api/dispatch-plans", params={"date": DATE})
    assert r.status_code == 200
    return r.json()


class TestVariantOptions:
    def test_every_product_has_options(self, plan):
        ps = plan["products"]
        assert len(ps) > 0
        empty = [p["product_name"] for p in ps if not p.get("variant_options")]
        assert empty == []

    def test_dozen_piece_products_have_options(self, plan):
        nonkg = [p for p in plan["products"] if p.get("unit") in ("Dozen", "Piece")]
        assert len(nonkg) > 0
        for p in nonkg:
            assert len(p["variant_options"]) > 0, p["product_name"]

    def test_options_have_id_and_name(self, plan):
        for p in plan["products"]:
            for o in p["variant_options"]:
                assert isinstance(o.get("id"), str) and o["id"]
                assert isinstance(o.get("name"), str)

    def test_no_duplicate_ids(self, plan):
        for p in plan["products"]:
            ids = [o["id"] for o in p["variant_options"]]
            assert len(ids) == len(set(ids))

    def test_recent_pinned_on_top(self, plan):
        for p in plan["products"]:
            names_lc = [o["name"].lower() for o in p["variant_options"]]
            recent = [r.lower() for r in (p.get("recent_variants") or []) if r and r.lower() in names_lc]
            if recent:
                assert names_lc[0] in recent


class TestSaveRoundTrip:
    def test_save_variant_id_roundtrip_and_blank(self, client, plan):
        p = next(p for p in plan["products"] if p["product_name"].startswith("Elaichi"))
        opt = p["variant_options"][0]
        r0 = p["retailers"][0]
        payload = {"date": DATE, "products": [{
            "product_id": p["product_id"], "product_name": p["product_name"], "category": p["category"],
            "unit": p["unit"], "default_variant": p["default_variant"], "default_mrp": p["default_mrp"],
            "variants": [{"variant": opt["name"], "variant_id": opt["id"], "mrp": 50, "planned_qty": 2},
                         {"variant": "", "variant_id": "", "mrp": 0, "planned_qty": 0}],
            "retailers": [{"retailer_id": r0["retailer_id"], "retailer_name": r0.get("retailer_name"),
                           "indent_qty": r0.get("indent_qty") or 0, "planned_qty": 2,
                           "variant": opt["name"], "variant_id": opt["id"], "mrp": 50}],
        }]}
        r = client.post(f"{BASE_URL}/api/dispatch-plans/save", json=payload)
        assert r.status_code == 200 and r.json()["success"] is True
        g = client.get(f"{BASE_URL}/api/dispatch-plans", params={"date": DATE}).json()
        gp = next(x for x in g["products"] if x["product_id"] == p["product_id"])
        assert gp["variants"][0]["variant"] == opt["name"]
        assert gp["variants"][0]["variant_id"] == opt["id"]
        rr = next(x for x in gp["retailers"] if x["retailer_id"] == r0["retailer_id"])
        assert rr["variant"] == opt["name"] and rr["variant_id"] == opt["id"]
