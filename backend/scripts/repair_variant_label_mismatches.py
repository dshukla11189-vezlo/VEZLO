"""Dry-run report of qc_packaging rows that need repair.

User requirement (Feb 2026): identify packagings whose label text and
stored ``weight_gm`` disagree, and packagings with a blank name. The
script is DRY-RUN ONLY - it only prints findings. Review the output
and apply fixes manually (or add a --apply flag in a follow-up PR).

Usage:
    cd /app/backend && python scripts/repair_variant_label_mismatches.py

Example output::

    [MISMATCH] id=29fb... name='500 gm' weight_gm=300  parsed_from_name=500gm
    [BLANK]    id=abcd... name='' weight_gm=250        canonical_suggestion='250 gm'
    [UNPARSEABLE] id=efgh... name='Loose' weight_gm=0  cannot derive weight
    Summary: 3 mismatched, 1 blank, 1 unparseable, 42 clean
"""
import asyncio
import os
import re
import sys

sys.path.insert(0, "/app/backend")

from dotenv import load_dotenv
load_dotenv()

from motor.motor_asyncio import AsyncIOMotorClient
from utils.variant_weight import _parse_weight_from_name


# Detect ranges like "450-500 gm", "240 - 260 gm", "1800 - 2000 gm".
# Captures (low, high, unit).
_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[-\u2013]\s*(\d+(?:\.\d+)?)\s*(kg|kgs|kilograms?|gm|gms|grams?|g)\b",
    re.IGNORECASE,
)


def _parse_range_from_name(name: str):
    """Return (low_gm, high_gm) if the name encodes a range, else None."""
    if not name:
        return None
    m = _RANGE_RE.search(name.lower())
    if not m:
        return None
    low, high = float(m.group(1)), float(m.group(2))
    unit = m.group(3).lower()
    if unit.startswith("kg") or unit.startswith("kilogram") or unit.startswith("kilo"):
        low, high = low * 1000, high * 1000
    if high < low:
        low, high = high, low
    return (low, high)


def _canonical_name_for_weight(weight_gm: float) -> str:
    """Produce a canonical label from a raw gram weight.
    Rounds kg correctly: 1000 -> '1 kg', 1500 -> '1.5 kg', 500 -> '500 gm'."""
    if weight_gm is None or weight_gm <= 0:
        return ""
    if weight_gm >= 1000 and abs(weight_gm - round(weight_gm / 1000) * 1000) < 1e-6:
        return f"{int(round(weight_gm / 1000))} kg"
    if weight_gm >= 1000:
        return f"{weight_gm / 1000:g} kg"
    if abs(weight_gm - round(weight_gm)) < 1e-6:
        return f"{int(round(weight_gm))} gm"
    return f"{weight_gm:g} gm"


async def main():
    mongo_url = os.environ["MONGO_URL"]
    db_name = os.environ["DB_NAME"]
    client = AsyncIOMotorClient(mongo_url)
    db = client[db_name]

    rows = await db.qc_packaging.find({}, {"_id": 0}).to_list(5000)
    print(f"Scanning {len(rows)} qc_packaging rows...\n")

    mismatches = []
    blanks = []
    unparseables = []
    clean = 0

    for r in rows:
        pid = r.get("id", "?")
        name = (r.get("name") or "").strip()
        try:
            weight = float(r.get("weight_gm") or 0)
        except (TypeError, ValueError):
            weight = 0.0

        if not name:
            canonical = _canonical_name_for_weight(weight) if weight > 0 else "<cannot derive>"
            blanks.append((pid, weight, canonical))
            continue

        # Ranges like "450-500 gm" are legitimate - the stored weight should
        # fall within [low, high]. Skip them from mismatch flagging when the
        # weight is in-range; otherwise flag as a true mismatch.
        rng = _parse_range_from_name(name)
        if rng:
            low, high = rng
            if low - 0.5 <= weight <= high + 0.5:
                clean += 1
                continue
            mismatches.append((pid, name, weight, (low + high) / 2.0, "range_out_of_bounds"))
            continue

        parsed = _parse_weight_from_name(name)

        if parsed is None:
            # Non-numeric names like "Loose" or "Bunch". Only flag when
            # weight_gm is also zero / missing - otherwise it's a valid
            # custom label.
            if weight <= 0:
                unparseables.append((pid, name))
            else:
                clean += 1
            continue

        if abs(parsed - weight) >= 1.0:
            mismatches.append((pid, name, weight, parsed, "label_weight_disagree"))
        else:
            clean += 1

    print(f"=== MISMATCH (label number != weight_gm) : {len(mismatches)} ===")
    for pid, name, weight, parsed, kind in mismatches:
        suggestion = _canonical_name_for_weight(weight)
        print(
            f"  [{kind}] id={pid}  name={name!r:30s}  weight_gm={weight:>8.1f}  "
            f"label_parses_to={parsed:>7.1f}gm  canonical_from_weight={suggestion!r}"
        )

    print(f"\n=== BLANK name : {len(blanks)} ===")
    for pid, weight, canonical in blanks:
        print(f"  id={pid}  weight_gm={weight:>8.1f}  suggestion={canonical!r}")

    print(f"\n=== UNPARSEABLE (no number in name AND weight_gm<=0) : {len(unparseables)} ===")
    for pid, name in unparseables:
        print(f"  id={pid}  name={name!r}  weight_gm=0 - cannot derive a size")

    print(
        f"\nSummary: {len(mismatches)} mismatched, {len(blanks)} blank, "
        f"{len(unparseables)} unparseable, {clean} clean "
        f"(total {len(rows)})"
    )
    print("\nDRY-RUN complete. No data modified.")


if __name__ == "__main__":
    asyncio.run(main())
