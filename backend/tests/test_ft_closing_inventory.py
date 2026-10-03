"""Field Team Closing Inventory - E2E backend tests.

Covers:
  - Auth as field_team user (ayaz.shaikh2025@gmail.com)
  - GET /api/field-team/portfolio-summary -> list of assigned retailers
  - GET /api/retailer-closing-inventory/today-summary -> status per retailer
  - GET /api/field-team/retailer/{id}/closing-summary -> product rows w/ last-30d filter
  - POST /api/field-team/retailer/{id}/record-closing (success + variant split)
  - POST with non-today date -> 403 today-only guard
  - Regression: counter increments after a save (today-summary status becomes 'complete')
"""
import os
import datetime
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    # Fallback: read from frontend env
    try:
        with open("/app/frontend/.env") as fh:
            for line in fh:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    BASE_URL = line.split("=", 1)[1].strip().rstrip("/")
    except Exception:
        pass

FT_EMAIL = "ayaz.shaikh2025@gmail.com"
FT_PASSWORD = "fieldteam123"


def ist_today():
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")


@pytest.fixture(scope="module")
def session():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"identifier": FT_EMAIL, "password": FT_PASSWORD}, timeout=30)
    assert r.status_code == 200, f"FT login failed: {r.status_code} {r.text[:200]}"
    data = r.json()
    token = data.get("token") or data.get("access_token")
    assert token, f"No token in login resp: {data}"
    s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    return s


def test_portfolio_summary(session):
    r = session.get(f"{BASE_URL}/api/field-team/portfolio-summary", timeout=30)
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert "retailer_summaries" in d
    assert isinstance(d["retailer_summaries"], list)
    assert len(d["retailer_summaries"]) > 0, "FT user should have at least one assigned retailer"


def test_today_summary_shape(session):
    r = session.get(f"{BASE_URL}/api/retailer-closing-inventory/today-summary", timeout=30)
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert "retailers" in d
    assert isinstance(d["retailers"], list)
    # Each row has retailer_id + status
    for row in d["retailers"][:5]:
        assert "retailer_id" in row
        assert "status" in row


@pytest.fixture(scope="module")
def pending_retailer(session):
    """Pick an assigned retailer that is NOT already 'complete' today so we can save."""
    port = session.get(f"{BASE_URL}/api/field-team/portfolio-summary", timeout=30).json()
    assigned_ids = {r["retailer_id"] for r in port["retailer_summaries"]}
    today = session.get(f"{BASE_URL}/api/retailer-closing-inventory/today-summary", timeout=30).json()
    done_ids = {
        x["retailer_id"]
        for x in today.get("retailers", [])
        if (x.get("status") or "").lower() == "complete" and x["retailer_id"] in assigned_ids
    }
    pending = [rid for rid in assigned_ids if rid not in done_ids]
    if not pending:
        pytest.skip("No pending retailer for FT; all closings already recorded.")
    # Prefer one with recent dispatches so closing-summary returns products
    for rid in pending:
        s = session.get(
            f"{BASE_URL}/api/field-team/retailer/{rid}/closing-summary",
            params={"date": ist_today()},
            timeout=30,
        )
        if s.status_code == 200 and len(s.json().get("products", [])) > 0:
            return rid, s.json()["products"]
    # fallback: first pending even if empty
    return pending[0], []


def test_closing_summary_structure(session, pending_retailer):
    rid, products = pending_retailer
    r = session.get(
        f"{BASE_URL}/api/field-team/retailer/{rid}/closing-summary",
        params={"date": ist_today()},
        timeout=30,
    )
    assert r.status_code == 200, r.text[:300]
    d = r.json()
    assert d["retailer_id"] == rid
    assert d["closing_date"] == ist_today()
    assert isinstance(d["products"], list)
    for p in d["products"][:5]:
        for k in ("product_id", "product_name", "opening_qty", "received_qty", "rejection_qty", "variants"):
            assert k in p, f"missing {k} in product row {p}"


def test_record_closing_rejects_non_today(session, pending_retailer):
    rid, products = pending_retailer
    if not products:
        pytest.skip("No products to send")
    yesterday = (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    body = {
        "closing_date": yesterday,
        "products": [{"product_id": products[0]["product_id"], "product_name": products[0]["product_name"], "closing_qty": 1.0}],
    }
    r = session.post(f"{BASE_URL}/api/field-team/retailer/{rid}/record-closing", json=body, timeout=30)
    assert r.status_code == 403, f"expected 403 for non-today, got {r.status_code}: {r.text[:200]}"


def test_record_closing_success_and_variant_split(session, pending_retailer):
    rid, products = pending_retailer
    if not products:
        pytest.skip("No products available for save test")
    # Pick a product that has multi-variants with inflow if possible, else the first.
    target = None
    for p in products:
        variants = p.get("variants") or []
        inflow = sum(float(v.get("opening_qty") or 0) + float(v.get("received_qty") or 0) for v in variants)
        if len(variants) >= 2 and inflow > 0:
            target = p
            break
    if target is None:
        target = products[0]

    c_total = 7.37  # choose a value that will show rounding
    body = {
        "closing_date": ist_today(),
        "products": [
            {"product_id": target["product_id"], "product_name": target["product_name"], "closing_qty": c_total}
        ],
    }
    r = session.post(f"{BASE_URL}/api/field-team/retailer/{rid}/record-closing", json=body, timeout=60)
    assert r.status_code == 200, f"save failed: {r.status_code} {r.text[:400]}"
    data = r.json()
    assert data.get("products_saved", 0) == 1
    assert data.get("variant_rows_written", 0) >= 1

    # Re-fetch and verify closing_qty == c_total within rounding (<= 0.01 drift).
    r2 = session.get(
        f"{BASE_URL}/api/field-team/retailer/{rid}/closing-summary",
        params={"date": ist_today()},
        timeout=30,
    )
    assert r2.status_code == 200
    rows = {p["product_id"]: p for p in r2.json()["products"]}
    assert target["product_id"] in rows
    saved = rows[target["product_id"]]
    assert saved["has_closing"] is True
    assert saved["closing_qty"] is not None
    assert abs(float(saved["closing_qty"]) - c_total) < 0.02, f"combined closing drift: {saved['closing_qty']} vs {c_total}"

    # Per-variant sum should also match within rounding tolerance.
    per_v_sum = sum(float(v.get("closing_qty") or 0) for v in saved["variants"] if v.get("closing_qty") is not None)
    assert abs(per_v_sum - c_total) < 0.02, f"variant split drift: {per_v_sum} vs {c_total}"


def test_today_summary_counter_after_save(session, pending_retailer):
    rid, _ = pending_retailer
    r = session.get(f"{BASE_URL}/api/retailer-closing-inventory/today-summary", timeout=30)
    assert r.status_code == 200
    found = next((x for x in r.json().get("retailers", []) if x["retailer_id"] == rid), None)
    assert found is not None, f"retailer {rid} missing in today-summary"
    assert (found.get("status") or "").lower() == "complete", f"status should be 'complete' after save, got {found}"
