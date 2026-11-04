"""
DRY-RUN: List every invoice_number in `retailer_invoices` that appears more
than once, together with its id(s), invoice_date(s), dispatches,
payments and credit notes. Also prints a cleanup PROPOSAL for the
JAY-INV-24OCT2026-001 incident.

READ-ONLY. Makes no writes. Safe to run against any environment.

Usage (preview):
    cd /app/backend
    python scripts/dry_run_duplicate_invoices.py

Usage (production or alt DB):
    MONGO_URL=mongodb://... DB_NAME=... python scripts/dry_run_duplicate_invoices.py
"""
import asyncio
import os
import sys
from collections import defaultdict
from datetime import datetime

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

# Load backend/.env
load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))

MONGO_URL = os.environ.get("MONGO_URL")
DB_NAME = os.environ.get("DB_NAME")

if not MONGO_URL or not DB_NAME:
    print("ERROR: MONGO_URL / DB_NAME not set in backend/.env")
    sys.exit(1)


def _fmt_money(val):
    try:
        return f"\u20b9{float(val or 0):.2f}"
    except Exception:
        return str(val)


def _fmt_date(val):
    if not val:
        return "-"
    try:
        return str(val)[:10]
    except Exception:
        return str(val)


async def main():
    client = AsyncIOMotorClient(MONGO_URL)
    db = client[DB_NAME]

    print("=" * 90)
    print(f"DRY-RUN  duplicate invoice audit  -  db={DB_NAME}  at {datetime.utcnow().isoformat()}Z")
    print("=" * 90)

    # Aggregate invoice_number -> count
    pipeline = [
        {"$match": {"invoice_number": {"$ne": None}}},
        {"$group": {"_id": "$invoice_number", "count": {"$sum": 1}, "ids": {"$push": "$id"}}},
        {"$match": {"count": {"$gt": 1}}},
        {"$sort": {"_id": 1}},
    ]
    duplicates = await db.retailer_invoices.aggregate(pipeline).to_list(None)

    print()
    print(f"TOTAL DUPLICATE INVOICE NUMBERS: {len(duplicates)}")
    print()

    if not duplicates:
        print("  No duplicates found. \u2705")
    else:
        for i, dup in enumerate(duplicates, 1):
            inv_num = dup["_id"]
            inv_ids = dup["ids"]
            print("-" * 90)
            print(f"[{i}] invoice_number = {inv_num}   ({dup['count']} copies)")
            print("-" * 90)

            for inv_id in inv_ids:
                inv = await db.retailer_invoices.find_one({"id": inv_id}, {"_id": 0})
                if not inv:
                    continue

                dispatch_ids = inv.get("dispatch_ids") or []
                dispatches = await db.retailer_dispatches.find(
                    {"id": {"$in": dispatch_ids}},
                    {"_id": 0, "id": 1, "invoice_number": 1, "invoice_id": 1, "dispatch_date": 1},
                ).to_list(None)

                # Payments pointing at this invoice id
                payments = await db.retailer_payments.find(
                    {"$or": [
                        {"invoice_id": inv_id},
                        {"invoice_number": inv_num},
                    ]},
                    {"_id": 0, "id": 1, "amount": 1, "payment_date": 1, "invoice_id": 1, "invoice_number": 1, "needs_relinking": 1},
                ).to_list(None)

                # Credit notes: (a) created from this invoice, (b) adjusted against this invoice
                cns_created_from = await db.retailer_credit_notes.find(
                    {"$or": [
                        {"original_invoice_id": inv_id},
                        {"original_invoice_number": inv_num},
                    ]},
                    {"_id": 0, "id": 1, "credit_note_number": 1, "amount": 1, "status": 1,
                     "source": 1, "revision_number": 1, "original_invoice_id": 1,
                     "original_invoice_number": 1, "adjusted_amount": 1, "pending_amount": 1},
                ).to_list(None)

                cns_adjusted_in = await db.retailer_credit_notes.find(
                    {"adjusted_in_invoices.invoice_id": inv_id},
                    {"_id": 0, "id": 1, "credit_note_number": 1, "amount": 1, "status": 1,
                     "source": 1, "adjusted_in_invoices": 1},
                ).to_list(None)

                print()
                print(f"  id              : {inv_id}")
                print(f"  retailer_id     : {inv.get('retailer_id', '-')}")
                print(f"  retailer_name   : {inv.get('retailer_name', '-')}")
                print(f"  invoice_date    : {_fmt_date(inv.get('invoice_date'))}")
                print(f"  net_payable     : {_fmt_money(inv.get('net_payable'))}")
                print(f"  final_payable   : {_fmt_money(inv.get('final_payable'))}")
                print(f"  paid_amount     : {_fmt_money(inv.get('paid_amount'))}")
                print(f"  status          : {inv.get('status', '-')}")
                print(f"  is_revised      : {inv.get('is_revised', False)}  rev={inv.get('revision_number', 0)}")
                print(f"  created_at      : {_fmt_date(inv.get('created_at'))}")
                print(f"  dispatch_ids    : {dispatch_ids}")
                for d in dispatches:
                    marker = "<-- points at this id" if d.get("invoice_id") == inv_id else ""
                    print(f"      dispatch {d.get('id', '-')} date={_fmt_date(d.get('dispatch_date'))} "
                          f"inv_id={d.get('invoice_id') or '-'} inv_no={d.get('invoice_number') or '-'} {marker}")
                print(f"  payments ({len(payments)})")
                for p in payments:
                    marker = "<-- points at this id" if p.get("invoice_id") == inv_id else "<-- different id"
                    print(f"      pay {p.get('id', '-')} amt={_fmt_money(p.get('amount'))} "
                          f"date={_fmt_date(p.get('payment_date'))} inv_id={p.get('invoice_id') or '-'} "
                          f"needs_relinking={p.get('needs_relinking', False)} {marker}")
                print(f"  credit_notes created-from this invoice ({len(cns_created_from)})")
                for cn in cns_created_from:
                    print(f"      CN {cn.get('credit_note_number', '-')} amt={_fmt_money(cn.get('amount'))} "
                          f"src={cn.get('source', '-')} rev={cn.get('revision_number', '-')} "
                          f"status={cn.get('status', '-')} id={cn.get('id', '-')}")
                print(f"  credit_notes adjusted-into this invoice id ({len(cns_adjusted_in)})")
                for cn in cns_adjusted_in:
                    print(f"      CN {cn.get('credit_note_number', '-')} amt={_fmt_money(cn.get('amount'))} "
                          f"status={cn.get('status', '-')} id={cn.get('id', '-')}")
            print()

    # ------------------------------------------------------------------
    # CLEANUP PROPOSAL for JAY-INV-24OCT2026-001
    # ------------------------------------------------------------------
    print("=" * 90)
    print("CLEANUP PROPOSAL   invoice_number = JAY-INV-24OCT2026-001")
    print("=" * 90)

    target_num = "JAY-INV-24OCT2026-001"
    rev_num = "JAY-INV-01NOV2026-001"

    jay_copies = await db.retailer_invoices.find({"invoice_number": target_num}, {"_id": 0}).to_list(None)
    if not jay_copies:
        print(f"  No invoice with number {target_num} found. Nothing to propose.")
    else:
        print(f"  Found {len(jay_copies)} copies of {target_num}.")
        # Pick a keeper: prefer the one that already has the \u20b9209.1 payment pointing at it,
        # else the earliest created.
        pay_hits = await db.retailer_payments.find(
            {"$or": [
                {"invoice_number": target_num},
                {"original_invoice_number": target_num},
            ]},
            {"_id": 0, "id": 1, "amount": 1, "invoice_id": 1, "invoice_number": 1,
             "original_invoice_id": 1, "original_invoice_number": 1, "needs_relinking": 1},
        ).to_list(None)

        target_payment = None
        for p in pay_hits:
            if abs(float(p.get("amount") or 0) - 209.1) < 0.01:
                target_payment = p
                break

        # Keeper heuristics
        if target_payment and target_payment.get("invoice_id"):
            keeper_id = target_payment.get("invoice_id")
        else:
            # earliest created_at
            def _created_sort_key(x):
                return str(x.get("created_at") or "9999")
            keeper = sorted(jay_copies, key=_created_sort_key)[0]
            keeper_id = keeper.get("id")

        extra_copies = [c for c in jay_copies if c.get("id") != keeper_id]

        print(f"  KEEP   invoice.id = {keeper_id}")
        print(f"  DELETE ids       = {[c.get('id') for c in extra_copies]}")

        # Payments and dispatches that currently point at non-keeper ids
        if target_payment:
            print(f"  RE-LINK payment id={target_payment.get('id')} "
                  f"(\u20b9{target_payment.get('amount')}) \u2192 invoice_id={keeper_id}")
        else:
            print(f"  (No \u20b9209.1 payment found in retailer_payments for {target_num}; skipping payment re-link)")

        # Find dispatches
        keeper_doc = await db.retailer_invoices.find_one({"id": keeper_id}, {"_id": 0}) or {}
        keeper_dispatch_ids = keeper_doc.get("dispatch_ids") or []
        all_dispatch_ids = set(keeper_dispatch_ids)
        for c in extra_copies:
            for did in (c.get("dispatch_ids") or []):
                all_dispatch_ids.add(did)
        print(f"  RE-LINK dispatches {sorted(list(all_dispatch_ids))} \u2192 invoice_id={keeper_id}, invoice_number={target_num}")

        # Credit notes to void
        print()
        print(f"  CN cleanup - extra CNs produced by the duplicate regenerate loop")

        extra_cns = await db.retailer_credit_notes.find({
            "$or": [
                {"original_invoice_number": target_num, "source": "overpayment_on_regeneration"},
                {"original_invoice_number": rev_num, "source": "overpayment_on_regeneration"},
            ]
        }, {"_id": 0}).to_list(None)

        # Sort by created_at and keep the earliest; void the rest.
        extra_cns.sort(key=lambda c: str(c.get("created_at") or "9999"))
        if len(extra_cns) <= 1:
            print(f"      Only {len(extra_cns)} overpayment CN found - no voids needed.")
        else:
            keeper_cn = extra_cns[0]
            void_cns = extra_cns[1:]
            print(f"      KEEP   CN {keeper_cn.get('credit_note_number', '-')} "
                  f"amt=\u20b9{keeper_cn.get('amount')} id={keeper_cn.get('id', '-')} "
                  f"(earliest overpayment CN - leave untouched)")
            print(f"      VOID {len(void_cns)} extras, reverse each on the invoice it was adjusted into:")
            for cn in void_cns:
                adjusted_entries = cn.get('adjusted_in_invoices') or []
                print(f"        \u2022 CN {cn.get('credit_note_number', '-')} amt=\u20b9{cn.get('amount')} "
                      f"status={cn.get('status')} id={cn.get('id', '-')}")
                print(f"            created_at: {_fmt_date(cn.get('created_at'))}")
                if adjusted_entries:
                    for adj in adjusted_entries:
                        print(f"            REVERSE on invoice {adj.get('invoice_number', '-')} "
                              f"(id={adj.get('invoice_id', '-')}): subtract \u20b9{adj.get('adjusted_amount', 0)} "
                              f"from total_credit_adjusted, restore CN pending by same amount")
                else:
                    print(f"            (not adjusted into any invoice - safe to mark voided)")
                print(f"            then set CN status='voided', pending_amount=0, add voided_at + void_reason")
        print()
        print(f"  NOTE: No writes performed. Re-run with the (future) --execute flag to apply.")

    print()
    print("=" * 90)
    print("END OF DRY-RUN")
    print("=" * 90)

    client.close()


if __name__ == "__main__":
    asyncio.run(main())
