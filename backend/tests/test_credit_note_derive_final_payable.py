"""Regression tests: final_payable and total_credit_adjusted must be derived
from credit_note_adjustments at read time so the Payment Summary card and the
payment subtab can never diverge from the CN records.

Mirrors the reconcile endpoint (~lines 4474-4520) and payment-delete path
(~lines 2636-2662) in backend/routes/retailer_portal.py.
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from routes.retailer_portal import compute_invoice_payment_buckets  # noqa: E402


def _base_invoice(**overrides):
    inv = {
        "id": "INV-1",
        "retailer_id": "R1",
        "invoice_date": "2026-02-10",
        "gross_value": 1000.0,
        "rejection_amount": 0,
        "commission_percentage": 15,
        "commission_amount": 150.0,
        "net_payable": 850.0,
        "paid_amount": 0.0,
    }
    inv.update(overrides)
    return inv


def test_final_payable_derived_from_credit_note_adjustments_array():
    """When credit_note_adjustments has entries, sum them - ignore stale stored total."""
    inv = _base_invoice(
        # Stored total is stale (e.g. old drift): says 100 but actual adjustments say 300
        total_credit_adjusted=100.0,
        credit_note_adjustments=[
            {"credit_note_id": "cn1", "adjusted_amount": 200.0},
            {"credit_note_id": "cn2", "adjusted_amount": 100.0},
        ],
    )
    buckets = compute_invoice_payment_buckets(inv, date(2026, 2, 10))
    # 850 - (200 + 100) = 550, not 850 - 100 = 750
    assert buckets["final_payable"] == 550.0, buckets
    assert buckets["outstanding"] == 550.0


def test_final_payable_falls_back_to_stored_total_when_array_empty():
    """Legacy invoices without credit_note_adjustments array should still work."""
    inv = _base_invoice(total_credit_adjusted=150.0, credit_note_adjustments=[])
    buckets = compute_invoice_payment_buckets(inv, date(2026, 2, 10))
    assert buckets["final_payable"] == 700.0, buckets


def test_final_payable_handles_missing_credit_fields():
    """Invoice with neither array nor stored total → final_payable = net_payable."""
    inv = _base_invoice()
    buckets = compute_invoice_payment_buckets(inv, date(2026, 2, 10))
    assert buckets["final_payable"] == 850.0


def test_adjusted_amount_alias_amount_key():
    """Older adjustment records used `amount` instead of `adjusted_amount` - accept both."""
    inv = _base_invoice(
        credit_note_adjustments=[
            {"credit_note_id": "cn1", "amount": 250.0},  # legacy key
        ],
    )
    buckets = compute_invoice_payment_buckets(inv, date(2026, 2, 10))
    assert buckets["final_payable"] == 600.0, buckets


def test_non_dict_entries_are_ignored():
    """String entries in credit_note_adjustments (legacy) shouldn't break sum."""
    inv = _base_invoice(
        credit_note_adjustments=[
            "cn-legacy-string",
            {"credit_note_id": "cn2", "adjusted_amount": 400.0},
        ],
    )
    buckets = compute_invoice_payment_buckets(inv, date(2026, 2, 10))
    assert buckets["final_payable"] == 450.0, buckets


if __name__ == "__main__":
    test_final_payable_derived_from_credit_note_adjustments_array()
    test_final_payable_falls_back_to_stored_total_when_array_empty()
    test_final_payable_handles_missing_credit_fields()
    test_adjusted_amount_alias_amount_key()
    test_non_dict_entries_are_ignored()
    print("All 5 tests passed")
