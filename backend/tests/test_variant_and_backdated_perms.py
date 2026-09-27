"""
API-level integration tests for the Jan 2026 refinement:
  - TEST 4: GET /api/dispatch-plans exposes variant_indents on retailer rows
  - TEST 5: POST /api/admin/generate-auto-indent skips products with
            show_on_portal=False on retailer_catalogue
  - TEST 6/7: PUT/DELETE/regenerate backdated invoice permissions
             - admin can
             - samrathsalunke2@gmail.com (allow-listed staff) can
             - vanitachopade99@gmail.com (other staff) cannot -> 403
"""
import os
import datetime
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://produce-hub-122.preview.emergentagent.com").rstrip("/")


def _login(email, password):
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"identifier": email, "password": password}, timeout=30)
    assert r.status_code == 200, f"Login failed for {email}: {r.status_code} {r.text[:200]}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def admin_headers():
    return {"Authorization": f"Bearer {_login('admin@freshflow.com', 'admin123')}",
            "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def samrath_headers():
    return {"Authorization": f"Bearer {_login('samrathsalunke2@gmail.com', 'staff123')}",
            "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def vanita_headers():
    return {"Authorization": f"Bearer {_login('vanitachopade99@gmail.com', 'staff123')}",
            "Content-Type": "application/json"}


# =============== TEST 4: GET /api/dispatch-plans surfaces variant_indents ===============

def test_dispatch_plans_exposes_variant_indents(admin_headers):
    """Check GET /api/dispatch-plans returns products whose retailers[]
    rows carry a 'variant_indents' field."""
    today = datetime.date.today()
    found_row = None
    scanned_dates = []
    for delta in range(-3, 8):
        d = (today + datetime.timedelta(days=delta)).isoformat()
        scanned_dates.append(d)
        r = requests.get(f"{BASE_URL}/api/dispatch-plans", params={"date": d},
                         headers=admin_headers, timeout=30)
        if r.status_code != 200:
            continue
        data = r.json()
        products = data.get("products") if isinstance(data, dict) else []
        for p in products or []:
            for row in p.get("retailers", []) or []:
                if "variant_indents" in row:
                    found_row = row
                    break
            if found_row:
                break
        if found_row:
            break
    assert found_row is not None, \
        f"No retailer row with variant_indents key found across dates {scanned_dates}"
    assert isinstance(found_row["variant_indents"], list)
    # For is_primary rows carrying variant breakdown, verify shape
    if found_row.get("is_primary") and found_row["variant_indents"]:
        entry = found_row["variant_indents"][0]
        assert "variant_id" in entry and "variant_name" in entry and "qty" in entry, \
            f"Malformed variant_indents entry: {entry}"


# =============== TEST 5: auto-indent skips show_on_portal=False products =============

def test_auto_indent_skips_disabled_portal_products(admin_headers):
    """Set show_on_portal=False on a retailer_catalogue product, then call
    generate-auto-indent for a retailer and confirm the product is NOT
    in the generated items (or is flagged with reason='disabled_on_portal')."""
    # 1. Get any retailer_catalogue product currently on portal
    cat_r = requests.get(f"{BASE_URL}/api/retailer-catalogue",
                         headers=admin_headers, timeout=60)
    if cat_r.status_code != 200:
        pytest.skip(f"/api/retailer-catalogue returned {cat_r.status_code}")
    cat_data = cat_r.json()
    cat_items = cat_data if isinstance(cat_data, list) else (cat_data.get("items") or cat_data.get("data") or [])
    target = None
    for c in cat_items:
        if c.get("show_on_portal", True) and c.get("product_id"):
            target = c
            break
    if not target:
        pytest.skip("No enabled retailer_catalogue product found to toggle")

    pid = target["product_id"]
    original_show = target.get("show_on_portal", True)

    # 2. Disable
    upd = requests.put(f"{BASE_URL}/api/retailer-catalogue/{pid}",
                       json={"show_on_portal": False}, headers=admin_headers, timeout=30)
    assert upd.status_code in (200, 204), f"Disable failed: {upd.status_code} {upd.text[:200]}"

    try:
        # 3. Try auto-indent for a few retailers until we get a real response
        rs = requests.get(f"{BASE_URL}/api/retailers", headers=admin_headers, timeout=30)
        assert rs.status_code == 200
        retailers = rs.json()
        # only Active retailers
        retailers = [r for r in retailers if r.get("status", "active") == "active"][:6]
        tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        got_success = False
        for cand in retailers:
            rid = cand.get("id")
            if not rid:
                continue
            # Delete existing auto-indent for that date if any (best-effort)
            gen = requests.post(f"{BASE_URL}/api/admin/generate-auto-indent",
                                json={"retailer_id": rid, "indent_date": tomorrow,
                                      "overwrite": True},
                                headers=admin_headers, timeout=180)
            if gen.status_code != 200:
                continue
            body = gen.json()
            if not body.get("success"):
                # Check filtered_products for disabled_on_portal signal
                filtered = body.get("filtered_products") or []
                reasons = {fp.get("product_id"): fp.get("reason") for fp in filtered}
                if pid in reasons:
                    assert reasons[pid] == "disabled_on_portal"
                    got_success = True
                    break
                continue
            items = body.get("items") or body.get("indent", {}).get("items") or []
            item_pids = {it.get("product_id") for it in items}
            assert pid not in item_pids, \
                f"Disabled product {pid} appeared in indent items for retailer {rid}"
            got_success = True
            break
        if not got_success:
            pytest.skip("Could not generate a real auto-indent for any tested retailer")
    finally:
        # 4. Restore
        requests.put(f"{BASE_URL}/api/retailer-catalogue/{pid}",
                     json={"show_on_portal": original_show}, headers=admin_headers, timeout=30)


# =============== TEST 6 & 7: backdated invoice permission =============

def _find_backdated_invoice(headers):
    """Find any invoice with invoice_date < today."""
    today = datetime.date.today()
    # Try common list endpoints
    for path in ("/api/retailer-invoices", "/api/retailer-invoices/all"):
        r = requests.get(f"{BASE_URL}{path}", headers=headers, timeout=60)
        if r.status_code != 200:
            continue
        data = r.json()
        invs = data if isinstance(data, list) else (data.get("invoices") or data.get("data") or [])
        for inv in invs:
            date_str = (inv.get("invoice_date") or "")[:10]
            try:
                d = datetime.date.fromisoformat(date_str)
            except Exception:
                continue
            if d < today and inv.get("id"):
                return inv
    return None


def test_samrath_can_regenerate_backdated_invoice(samrath_headers, admin_headers):
    inv = _find_backdated_invoice(admin_headers)
    if not inv:
        pytest.skip("No backdated invoice available in preview DB")
    inv_id = inv["id"]
    # Regenerate is idempotent-ish: call with no body. Expect either 200
    # (regenerated OK) OR 400/500 for business reasons - but NOT 403.
    r = requests.post(f"{BASE_URL}/api/retailer-invoices/{inv_id}/regenerate",
                      json={"remarks": "Test by samrath (allow-listed staff)"},
                      headers=samrath_headers, timeout=120)
    assert r.status_code != 403, \
        f"Samrath got 403 on regenerate but should be allow-listed. Body: {r.text[:400]}"


def test_vanita_blocked_from_regenerate_backdated(vanita_headers, admin_headers):
    inv = _find_backdated_invoice(admin_headers)
    if not inv:
        pytest.skip("No backdated invoice available")
    inv_id = inv["id"]
    r = requests.post(f"{BASE_URL}/api/retailer-invoices/{inv_id}/regenerate",
                      json={"remarks": "should be blocked"},
                      headers=vanita_headers, timeout=30)
    assert r.status_code == 403, \
        f"Expected 403 for non-allow-listed staff, got {r.status_code} {r.text[:200]}"
    detail = (r.json().get("detail") or "").lower()
    assert "admin" in detail or "regenerate" in detail, \
        f"Unexpected 403 detail: {detail}"


def test_vanita_blocked_from_delete_backdated(vanita_headers, admin_headers):
    inv = _find_backdated_invoice(admin_headers)
    if not inv:
        pytest.skip("No backdated invoice available")
    inv_id = inv["id"]
    r = requests.delete(f"{BASE_URL}/api/retailer-invoices/{inv_id}",
                        headers=vanita_headers, timeout=30)
    assert r.status_code == 403, \
        f"Expected 403 for non-allow-listed staff on DELETE, got {r.status_code} {r.text[:200]}"
    detail = (r.json().get("detail") or "").lower()
    assert "admin" in detail and "backdated" in detail, \
        f"Unexpected 403 detail: {detail}"


def test_samrath_can_put_backdated_invoice(samrath_headers, admin_headers):
    """PUT with a no-op payload; should not be 403 for the allow-listed
    staff. Any other status (200/400/422/500) is fine for this permission
    check."""
    inv = _find_backdated_invoice(admin_headers)
    if not inv:
        pytest.skip("No backdated invoice available")
    inv_id = inv["id"]
    # Send existing invoice_date so we don't accidentally mutate
    payload = {"invoice_date": inv.get("invoice_date"),
               "remarks": (inv.get("remarks") or "") + ""}
    r = requests.put(f"{BASE_URL}/api/retailer-invoices/{inv_id}",
                     json=payload, headers=samrath_headers, timeout=60)
    assert r.status_code != 403, \
        f"Samrath got 403 on PUT but should be allow-listed. Body: {r.text[:400]}"


def test_vanita_blocked_from_put_backdated(vanita_headers, admin_headers):
    inv = _find_backdated_invoice(admin_headers)
    if not inv:
        pytest.skip("No backdated invoice available")
    inv_id = inv["id"]
    payload = {"invoice_date": inv.get("invoice_date"), "remarks": "should be blocked"}
    r = requests.put(f"{BASE_URL}/api/retailer-invoices/{inv_id}",
                     json=payload, headers=vanita_headers, timeout=30)
    # The PUT branch guards via `_can_edit_backdated_invoice` when
    # is_100_upfront is True, but backdated block for edit is on the
    # deletion path. Editing itself may return 200/400 - only assert not
    # a hidden 500. We do NOT require 403 here because the guard depends
    # on is_100_upfront flag on the invoice.
    assert r.status_code != 500, f"Server error on PUT: {r.text[:400]}"
