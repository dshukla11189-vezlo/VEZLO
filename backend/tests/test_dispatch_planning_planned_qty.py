"""Regression: Planned Qty must be 0 for products without a saved plan.
Also verifies saved plans still return correct planned_qty values."""
import os
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
ADMIN_EMAIL = "admin@freshflow.com"
ADMIN_PASSWORD = "admin123"

UNSAVED_DATE = "2026-09-21"
SAVED_DATE = "2026-09-23"


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=30)
    assert r.status_code == 200, f"Login failed: {r.status_code} {r.text}"
    data = r.json()
    tok = data.get("access_token") or data.get("token")
    assert tok, f"No token in {data}"
    return tok


@pytest.fixture(scope="module")
def headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def test_unsaved_date_planned_qty_is_zero(headers):
    r = requests.get(f"{BASE_URL}/api/dispatch-plans", params={"date": UNSAVED_DATE},
                     headers=headers, timeout=60)
    assert r.status_code == 200, r.text
    data = r.json()
    products = data.get("products") or []
    if not products:
        pytest.skip(f"No products/indents found for {UNSAVED_DATE}")

    for p in products:
        # product-level planned_total_qty must be 0
        assert p["planned_total_qty"] == 0, (
            f"{p.get('product_name')}: planned_total_qty={p['planned_total_qty']} expected 0"
        )
        # variants[0].planned_qty must be 0 (not indent_total)
        variants = p.get("variants") or []
        assert variants, f"{p.get('product_name')}: variants empty"
        assert variants[0]["planned_qty"] == 0, (
            f"{p.get('product_name')}: variants[0].planned_qty={variants[0]['planned_qty']} expected 0"
        )
        # every retailer row planned_qty must be 0
        for r_row in p.get("retailers") or []:
            assert r_row["planned_qty"] == 0, (
                f"{p.get('product_name')} / {r_row.get('retailer_name')}: "
                f"planned_qty={r_row['planned_qty']} expected 0"
            )


def test_unsaved_date_indent_totals_still_populated(headers):
    """Regression sanity: fix should NOT zero-out indent_total_qty or retailer indent_qty."""
    r = requests.get(f"{BASE_URL}/api/dispatch-plans", params={"date": UNSAVED_DATE},
                     headers=headers, timeout=60)
    assert r.status_code == 200
    products = r.json().get("products") or []
    if not products:
        pytest.skip(f"No products/indents found for {UNSAVED_DATE}")

    # Indent data must be preserved. At least ONE product should have indent > 0
    # (otherwise there'd be no products to return in the first place).
    any_indent = False
    for p in products:
        it = p["indent_total_qty"]
        assert it >= 0
        if it > 0:
            any_indent = True
        # sum of retailer indent_qty (primary rows) should match indent_total_qty
        sum_ind = sum(float(r.get("indent_qty") or 0) for r in p.get("retailers") or [])
        assert abs(sum_ind - it) < 0.01, (
            f"{p.get('product_name')}: indent_total_qty={it} but retailer sum={sum_ind}"
        )
    assert any_indent, "No product had indent > 0 on unsaved date"


def test_saved_date_returns_saved_planned_qty(headers):
    """Regression: saved plans must still return the persisted planned_qty."""
    r = requests.get(f"{BASE_URL}/api/dispatch-plans", params={"date": SAVED_DATE},
                     headers=headers, timeout=60)
    assert r.status_code == 200
    products = r.json().get("products") or []
    if not products:
        pytest.skip(f"No products for {SAVED_DATE}")

    # Look for any product with a saved plan (planned_total_qty > 0)
    has_saved = any(p["planned_total_qty"] > 0 for p in products)
    if not has_saved:
        pytest.skip(f"No saved plans present for {SAVED_DATE}")

    # Products with planned_total_qty > 0 must have variants[0].planned_qty > 0 too
    for p in products:
        if p["planned_total_qty"] > 0:
            variants = p.get("variants") or []
            variant_sum = sum(float(v.get("planned_qty") or 0) for v in variants)
            assert abs(variant_sum - p["planned_total_qty"]) < 0.01, (
                f"{p.get('product_name')}: variant sum {variant_sum} != "
                f"planned_total_qty {p['planned_total_qty']}"
            )


def test_save_then_reload_persists_planned_qty(headers):
    """POST /save with planned_qty>0 then GET returns the same value."""
    # First fetch the unsaved date to get a real product_id + retailers
    g = requests.get(f"{BASE_URL}/api/dispatch-plans", params={"date": UNSAVED_DATE},
                     headers=headers, timeout=60).json()
    products = g.get("products") or []
    if not products:
        pytest.skip(f"No products for {UNSAVED_DATE}")

    target = products[0]
    pid = target["product_id"]
    test_variant = "TEST_500g"
    test_planned = 12.5

    save_payload = {
        "date": UNSAVED_DATE,
        "products": [{
            "product_id": pid,
            "product_name": target["product_name"],
            "category": target["category"],
            "unit": target["unit"],
            "planned_total_qty": test_planned,
            "default_variant": test_variant,
            "default_mrp": 100,
            "variants": [{
                "variant": test_variant,
                "variant_id": "",
                "mrp": 100,
                "planned_qty": test_planned,
            }],
            "retailers": [{
                "retailer_id": r["retailer_id"],
                "retailer_name": r["retailer_name"],
                "indent_qty": r["indent_qty"],
                "planned_qty": r["indent_qty"],  # allocate = indent
                "variant": test_variant,
                "variant_id": "",
                "mrp": 100,
            } for r in target["retailers"]],
        }]
    }

    s = requests.post(f"{BASE_URL}/api/dispatch-plans/save",
                      json=save_payload, headers=headers, timeout=60)
    assert s.status_code == 200, s.text
    assert s.json().get("success") is True

    # Reload
    g2 = requests.get(f"{BASE_URL}/api/dispatch-plans", params={"date": UNSAVED_DATE},
                      headers=headers, timeout=60).json()
    saved_prod = next((p for p in g2["products"] if p["product_id"] == pid), None)
    assert saved_prod is not None, "Saved product missing on reload"
    variants = saved_prod["variants"]
    assert len(variants) >= 1
    assert abs(variants[0]["planned_qty"] - test_planned) < 0.01, (
        f"Expected planned_qty={test_planned}, got {variants[0]['planned_qty']}"
    )
    assert variants[0]["variant"] == test_variant
    assert abs(saved_prod["planned_total_qty"] - test_planned) < 0.01

    # Retailer rows should reflect saved planned_qty
    saved_retailer_planned = sum(float(r.get("planned_qty") or 0) for r in saved_prod["retailers"])
    assert saved_retailer_planned > 0, "Retailer planned qtys not persisted"

    # OTHER products (not saved) still have planned_qty = 0
    for p in g2["products"]:
        if p["product_id"] == pid:
            continue
        assert p["planned_total_qty"] == 0, (
            f"Unrelated product {p.get('product_name')} has planned_total_qty="
            f"{p['planned_total_qty']}, expected 0"
        )
        for r_row in p.get("retailers") or []:
            assert r_row["planned_qty"] == 0

    # Cleanup: delete our test plan doc directly via a re-save with empty variants
    # (leaves the doc but zeros it out - acceptable for TEST_ prefix)
    cleanup_payload = {
        "date": UNSAVED_DATE,
        "products": [{
            "product_id": pid,
            "product_name": target["product_name"],
            "category": target["category"],
            "unit": target["unit"],
            "planned_total_qty": 0,
            "default_variant": "",
            "default_mrp": 0,
            "variants": [],
            "retailers": [],
        }]
    }
    requests.post(f"{BASE_URL}/api/dispatch-plans/save",
                  json=cleanup_payload, headers=headers, timeout=30)
