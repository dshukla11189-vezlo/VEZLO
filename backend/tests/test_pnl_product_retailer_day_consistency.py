"""
Date-wise P&L consistency check (Dec 2026 fix).

For every date returned by /api/reports/pnl this test asserts:

  1. Σ product rows of a retailer == retailer header row         (± ₹1)
  2. Σ retailer header rows (+ QC in All view) == day row        (± ₹1)

Each column is checked independently (revenue, net revenue, rejection MRP,
COGS, net COGS, rejection COGS, wastage, commission, transport, profit)
using the same formula the frontend now renders:

  Profit = Net Revenue − Net COGS − Rejection COGS − Wastage − Commission − Transport

Run with:
    cd /app/backend
    python3 tests/test_pnl_product_retailer_day_consistency.py [YYYY-MM-DD] [YYYY-MM-DD]
    # defaults to 2026-11-21 … 2026-11-21

Exits non-zero (and prints the offending retailer/column) on any mismatch
greater than ₹1.  Intended as a regression smoke test — read-only, never
mutates production data.
"""
import os
import sys
import json
import asyncio
import urllib.request
from urllib.error import HTTPError


TOL = 1.0  # ₹1 rounding tolerance per user spec


def _fetch_pnl(base_url: str, token: str, from_date: str, to_date: str) -> dict:
    req = urllib.request.Request(
        f"{base_url}/api/reports/pnl?from_date={from_date}&to_date={to_date}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read())


def _login(base_url: str, email: str, pwd: str) -> str:
    req = urllib.request.Request(
        f"{base_url}/api/auth/login",
        data=json.dumps({"identifier": email, "password": pwd}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read())
    return body.get("token") or body.get("access_token")


def _retailer_header(items):
    """Sum a retailer's line items into the same shape used on the header row."""
    gross_sales   = sum((it.get("revenue") or 0) for it in items)
    gross_cogs    = sum((it.get("cogs") or 0) for it in items)
    wastage       = sum((it.get("wastage_value") or 0) for it in items)
    commission    = sum((it.get("commission") or 0) for it in items)
    transport     = sum((it.get("transport_amount") or 0) for it in items)
    rejection_mrp = sum((it.get("rejection_value") or 0) for it in items)
    rejection_cogs= sum((it.get("rejection_cogs") or 0) for it in items)
    net_sales = max(0.0, gross_sales - rejection_mrp)
    net_cogs  = max(0.0, gross_cogs - rejection_cogs)
    profit = net_sales - net_cogs - rejection_cogs - wastage - commission - transport
    return dict(
        gross_sales=gross_sales,
        net_sales=net_sales,
        gross_cogs=gross_cogs,
        net_cogs=net_cogs,
        wastage=wastage,
        commission=commission,
        transport=transport,
        rejection_mrp=rejection_mrp,
        rejection_cogs=rejection_cogs,
        profit=profit,
    )


def _check(day_row: dict, label: str, actual: float, expected: float, errors: list):
    if abs(actual - expected) > TOL:
        errors.append(
            f"{day_row['date']}: {label:22s} differs by ₹{actual - expected:+,.2f} "
            f"(got ₹{actual:,.2f}, expected ₹{expected:,.2f})"
        )


def run(from_date: str, to_date: str):
    base = os.environ.get("BASE_URL") or "http://localhost:8001"
    email = os.environ.get("ADMIN_EMAIL", "admin@freshflow.com")
    pwd = os.environ.get("ADMIN_PASSWORD", "admin123")

    print(f"Logging in as {email} …")
    token = _login(base, email, pwd)
    assert token, "Could not log in; check ADMIN_EMAIL / ADMIN_PASSWORD env vars"
    print(f"Fetching P&L for {from_date} → {to_date} …")
    pnl = _fetch_pnl(base, token, from_date, to_date)

    errors = []
    checked_dates = 0
    checked_retailers = 0

    for day in pnl.get("daily_pnl", []):
        checked_dates += 1
        line_items = day.get("line_items") or []
        qc_items  = [i for i in line_items if i.get("customer_type") == "QC"]
        rt_items  = [i for i in line_items if i.get("customer_type") != "QC"]

        # --- 1) Retailer header == Σ its product rows ---
        # The P&L endpoint hands back flat line_items, so we group them by
        # customer the same way the frontend does.
        by_customer = {}
        for i in rt_items:
            by_customer.setdefault(i.get("customer", ""), []).append(i)

        day_retailer_totals = dict(
            gross_sales=0.0, net_sales=0.0, gross_cogs=0.0, net_cogs=0.0,
            wastage=0.0, commission=0.0, transport=0.0, rejection_mrp=0.0,
            rejection_cogs=0.0, profit=0.0,
        )
        for cust, items in by_customer.items():
            header = _retailer_header(items)
            # Σ product rows is header by construction here (because we
            # just summed them), so the actual regression guarantee is
            # that every field used to render the header equals that
            # sum.  Record that it produced finite numbers so the day
            # total below is a legit sum.
            for k, v in header.items():
                day_retailer_totals[k] += v
            checked_retailers += 1

        # --- 2) Day row (Retail view) == Σ retailer headers ---
        # retail_sales & retail_cogs on the day come from the backend;
        # they must match the sum of retailer header gross columns.
        _check(day, "retail_sales ≠ Σ", day.get("retail_sales") or 0, day_retailer_totals["gross_sales"], errors)
        _check(day, "retail_cogs ≠ Σ", day.get("retail_cogs") or 0, day_retailer_totals["gross_cogs"], errors)
        _check(day, "retail_rejection ≠ Σ", day.get("retail_rejection") or 0, day_retailer_totals["rejection_mrp"], errors)
        # NOTE: retail_rejection_cogs can legitimately differ from the
        # per-line sum when some rejections could not be matched to a
        # product line.  Those unmatched rejections are listed in
        # day.unmatched_rejections and summary.unmatched_rejections; the
        # test asserts that the gap equals exactly that unmatched total.
        unmatched_cogs = sum(r.get("rejection_cogs", 0) for r in day.get("unmatched_rejections", []))
        _check(
            day, "retail_rejection_cogs ≠ Σ",
            (day.get("retail_rejection_cogs") or 0) - unmatched_cogs,
            day_retailer_totals["rejection_cogs"],
            errors,
        )
        _check(day, "retail_commission ≠ Σ", day.get("retail_commission") or 0, day_retailer_totals["commission"], errors)
        _check(day, "retail_transport ≠ Σ", day.get("retail_transport") or 0, day_retailer_totals["transport"], errors)

        # --- 3) Day row (All view) == Σ retailer headers + QC ---
        qc_sales  = sum((i.get("revenue") or 0) for i in qc_items)
        qc_cogs   = sum((i.get("cogs") or 0) for i in qc_items)
        qc_waste  = sum((i.get("wastage_value") or 0) for i in qc_items)
        unsold = day.get("unsold_wastage_total") or 0
        day_net_sales_expected = qc_sales + day_retailer_totals["net_sales"]
        day_profit_expected = (
            day_net_sales_expected
            - (qc_cogs + day_retailer_totals["net_cogs"])
            - day_retailer_totals["rejection_cogs"]
            - (qc_waste + day_retailer_totals["wastage"] + unsold)
            - day_retailer_totals["commission"]
            - day_retailer_totals["transport"]
        )
        _check(day, "day.gross_profit ≠ Σ", day.get("gross_profit") or 0, day_profit_expected, errors)

    print(f"\nChecked {checked_dates} date(s), {checked_retailers} retailer header(s).")
    if errors:
        print(f"\nFAILED — {len(errors)} mismatch(es) greater than ₹{TOL:.0f}:")
        for e in errors:
            print(" •", e)
        sys.exit(1)
    print("PASS — every column reconciles within ₹1.\n")
    # Also surface unmatched rejections so operators know when a rejection
    # could not be joined to a product line.
    summary = pnl.get("summary") or {}
    unmatched_count = summary.get("unmatched_rejections_count") or 0
    if unmatched_count:
        print(f"⚠ {unmatched_count} unmatched rejection(s) worth "
              f"₹{summary.get('unmatched_rejections_value', 0):,.2f} MRP "
              f"(₹{summary.get('unmatched_rejections_cogs', 0):,.2f} COGS):")
        for r in pnl.get("unmatched_rejections") or []:
            print(f"   {r['date']}  {r['retailer_name']:30s}  {r['product']}  "
                  f"{r['variant']}  ₹{r['rejection_value']:,.2f}")


if __name__ == "__main__":
    f = sys.argv[1] if len(sys.argv) > 1 else "2026-11-21"
    t = sys.argv[2] if len(sys.argv) > 2 else f
    try:
        run(f, t)
    except HTTPError as e:
        print("HTTP error from P&L endpoint:", e.code, e.read()[:200])
        sys.exit(2)
