"""Dispatch Planning: Pre-plan dispatch quantities per product/retailer before
actual dispatch creation. Staff enters a target total qty at the product level,
tweaks the per-retailer allocation, variants and MRP, and saves. When the actual
dispatch form opens for a retailer, planned values pre-fill the dispatch line
items so staff only editss deltas.

Collection: `dispatch_plans` -- one doc per (plan_date, product_id).
"""
import math
from datetime import datetime, timezone
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from dependencies import get_current_user, db
from utils.variant_key import normalize_variant_key
from utils.variant_weight import resolve_variant_weight

router = APIRouter()


# ================= Models =================

class VariantIndentEntry(BaseModel):
    """Per-variant slice of a retailer's indent. Used by Auto-Allocate to
    honor multi-variant indents (e.g. 10 pkts 500g + 15 pkts 1kg)."""
    variant_id: Optional[str] = ""
    variant_name: Optional[str] = ""
    qty: float = 0


class RetailerAllocation(BaseModel):
    retailer_id: str
    retailer_name: Optional[str] = None
    indent_qty: float = 0
    planned_qty: float = 0
    variant: Optional[str] = ""       # variant NAME shown to staff, e.g. "500g"
    variant_id: Optional[str] = ""    # optional canonical variant id
    mrp: Optional[float] = 0
    # When a retailer's indent covers multiple variants of the same product,
    # this list carries the per-variant breakdown so Auto-Allocate assigns
    # each variant proportionally.
    variant_indents: Optional[List[VariantIndentEntry]] = None


class ProductVariantEntry(BaseModel):
    """One variant slot at the product level: how much of this variant is
    being planned (planned_qty), at what MRP. Multiple entries are allowed."""
    variant: Optional[str] = ""
    variant_id: Optional[str] = ""
    mrp: Optional[float] = 0
    planned_qty: float = 0


class DispatchPlanProduct(BaseModel):
    product_id: str
    product_name: Optional[str] = None
    category: Optional[str] = None
    unit: Optional[str] = "Kg"
    planned_total_qty: float = 0  # derived from variants (kept for backwards compat)
    default_variant: Optional[str] = ""  # legacy, retained for read-time back-fill
    default_mrp: Optional[float] = 0     # legacy
    not_available: bool = False          # when true, this product is HIDDEN from the dispatch modal for the date
    variants: List[ProductVariantEntry] = []
    retailers: List[RetailerAllocation] = []


class SaveDispatchPlanRequest(BaseModel):
    date: str  # YYYY-MM-DD
    products: List[DispatchPlanProduct]


class AutoAllocateRequest(BaseModel):
    """Request for the auto-allocation endpoint. The frontend passes the
    product-level pool (variants + qtys) and the current list of retailers
    for that product (as loaded from the plan). The backend computes lifetime
    rejection percentages and runs the priority algorithm."""
    date: str
    product_id: str
    variants: List[ProductVariantEntry]
    retailers: List[RetailerAllocation]


# ================= Helpers =================

async def _get_mrp_for(product_id: str, variant_id: str = "", variant_name: str = "", plan_date: str = "") -> float:
    """Look up MRP from the Stickers & MRP subtab (`daily_mrp` collection).

    Returns the most recent MRP recorded for the (product, variant) pair on or
    before plan_date. This way an MRP saved a few days ago in Stickers & MRP
    stays effective for today's plan until the admin updates it. Match order:
    (product_id, variant_id) first, else (product_id, variant_name). Returns 0
    when nothing found."""
    if not product_id or (not variant_id and not variant_name):
        return 0
    query = {"product_id": product_id}
    if variant_id:
        query["variant_id"] = variant_id
    else:
        query["variant_name"] = variant_name
    if plan_date:
        query["date"] = {"$lte": plan_date}
    doc = await db.daily_mrp.find_one(
        query, {"_id": 0, "mrp": 1}, sort=[("date", -1)],
    )
    return float(doc.get("mrp", 0)) if doc else 0


async def _build_retailer_meta_map() -> dict:
    """Retailer id -> {name, category}. category is the business tier
    (Gold / Silver / Bronze / Platinum) - used by Dispatch Planning to lock
    minimum planned qty for premium tiers."""
    users = await db.users.find(
        {"role": "retailer"},
        {"_id": 0, "id": 1, "name": 1, "company_name": 1, "category": 1},
    ).to_list(2000)
    out = {}
    for u in users:
        out[u["id"]] = {
            "name": u.get("company_name") or u.get("name") or "Unknown",
            "category": u.get("category") or "",
        }
    return out


async def _build_retailer_name_map() -> dict:
    meta = await _build_retailer_meta_map()
    return {rid: m["name"] for rid, m in meta.items()}


async def _build_variant_name_map() -> dict:
    pkgs = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(1000)
    return {p["id"]: p.get("name", "") for p in pkgs}


# ================= Endpoints =================

@router.get("/dispatch-plans")
async def get_dispatch_plan(date: str, current_user: dict = Depends(get_current_user)):
    """Return per-product plan for the given date.

    - Aggregates indents for the date -> product_id -> per-retailer indent_qty.
    - Overlays saved dispatch_plans docs (if any) to persist staff edits.
    - Auto-populates retailer variant + MRP defaults when no plan exists yet.
    - Enriches product category from `products` collection so grouping works.
    - Returns available packaging variants + yesterday's recent variants
      per (product, retailer) for the variant autocomplete on the UI.
    """
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    # 1. Pull indents for the date
    indent_query = {"indent_date": {"$regex": f"^{date}"}}
    indents = await db.retailer_indents.find(indent_query, {"_id": 0}).to_list(10000)

    retailer_meta_map = await _build_retailer_meta_map()
    retailer_name_map = {rid: m["name"] for rid, m in retailer_meta_map.items()}
    retailer_category_map = {rid: m["category"] for rid, m in retailer_meta_map.items()}
    variant_name_map = await _build_variant_name_map()

    # Product -> {name, category, unit}. Indent items don't carry category, look
    # it up from `products` so the UI can group by Vegetables/Fruits/Leafy/...
    product_meta = {}
    products_docs = await db.products.find({}, {"_id": 0, "id": 1, "name": 1, "category": 1, "unit": 1}).to_list(5000)
    for pd in products_docs:
        product_meta[pd["id"]] = {
            "name": pd.get("name", ""),
            "category": pd.get("category") or "Other",
            "unit": pd.get("unit") or "Kg",
        }

    # Available packaging variants for the variant dropdown.
    # IMPORTANT: qc_packaging records historically have no `unit` field, so
    # bucketing by unit (as we used to do with pkgs_by_unit[unit]) returned
    # an empty list for Dozen / Piece products like Elaichi Banana, Tender
    # Coconut, Pineapple-FK-Pcs. Instead, build ONE flat list of all packs
    # and reuse it for every product; the per-product "recent variants"
    # list below drives what shows at the top of the dropdown.
    all_pkgs = await db.qc_packaging.find({}, {"_id": 0}).to_list(1000)
    all_pkg_options = []
    seen_pkg_ids = set()
    for pk in all_pkgs:
        pk_id = pk.get("id")
        if not pk_id or pk_id in seen_pkg_ids:
            continue
        seen_pkg_ids.add(pk_id)
        all_pkg_options.append({
            "id": pk_id,
            "name": pk.get("name") or "",
            "size": pk.get("size"),
            "unit": pk.get("unit") or "",
        })
    # Keep stable alphabetical order so the dropdown reads predictably when
    # a product has no recently-used variants to pin at the top.
    all_pkg_options.sort(key=lambda o: (o.get("name") or "").lower())
    # Build a case-insensitive name -> id map so we can resolve pre-filled
    # legacy variant names (Rule 1 defaults, Stickers & MRP-style "Pieces of X"
    # / "Packets of X" strings) back to a real packaging FK.
    pkg_name_to_id = {}
    for opt in all_pkg_options:
        nm = (opt.get("name") or "").strip().lower()
        if nm and nm not in pkg_name_to_id:
            pkg_name_to_id[nm] = opt.get("id") or ""

    def _resolve_variant_id(variant_name: str) -> str:
        """
        Return the qc_packaging id for `variant_name`. Falls back by stripping
        legacy "Pieces of "/"Packets of " prefixes so default variants coming
        from the Stickers & MRP tab also resolve. Returns "" if nothing matches.
        """
        if not variant_name:
            return ""
        key = variant_name.strip().lower()
        if key in pkg_name_to_id:
            return pkg_name_to_id[key]
        for prefix in ("pieces of ", "packets of "):
            if key.startswith(prefix):
                tail = key[len(prefix):].strip()
                if tail in pkg_name_to_id:
                    return pkg_name_to_id[tail]
        return ""

    def _resolve_variant_name(variant_name: str) -> str:
        """
        Return the catalog pack name (correct casing) for `variant_name`. If
        the name already matches, return it unchanged (with original casing).
        If it has a legacy "Pieces of"/"Packets of" prefix and the tail
        matches, return the catalog name of the tail. Otherwise returns the
        input unchanged.
        """
        if not variant_name:
            return ""
        key = variant_name.strip().lower()
        for opt in all_pkg_options:
            if (opt.get("name") or "").strip().lower() == key:
                return opt.get("name") or variant_name
        for prefix in ("pieces of ", "packets of "):
            if key.startswith(prefix):
                tail = key[len(prefix):].strip()
                for opt in all_pkg_options:
                    if (opt.get("name") or "").strip().lower() == tail:
                        return opt.get("name") or variant_name
        return variant_name

    # Yesterday's dispatch variants (recent) per (product, retailer) so UI can
    # push the last-used variant to the top of the suggestions. Also compute the
    # yesterday DEFAULT (most-used variant + most-common MRP) per product for
    # auto-populating the product-level Default Variant / Default MRP fields.
    # Falls back to day-before-yesterday for products that had no yesterday
    # dispatch, so freshly-restarted product lines still get a helpful default.
    from datetime import datetime as _dt, timedelta as _td
    try:
        base = _dt.fromisoformat(date)
        yday = (base - _td(days=1)).strftime("%Y-%m-%d")
        dby = (base - _td(days=2)).strftime("%Y-%m-%d")
    except ValueError:
        yday = None
        dby = None

    recent_by_pr = {}    # (product_id, retailer_id) -> variant name
    recent_by_p = {}     # product_id -> [variant names] most-used first
    default_variant_by_p = {}  # product_id -> auto-fill variant name
    default_mrp_by_p = {}      # product_id -> MRP from Stickers & MRP subtab for that variant

    # Load daily_mrp rows dated on-or-before the plan date. The Stickers & MRP
    # subtab writes MRPs keyed by date. For each (product, variant) pair we
    # keep the MOST RECENT entry - so an MRP saved a few days ago stays
    # effective today until the admin updates it. If no historical entry
    # exists, MRP stays blank in Rule 1.
    daily_mrp_docs = await db.daily_mrp.find(
        {"date": {"$lte": date}} if date else {},
        {"_id": 0, "product_id": 1, "variant_id": 1, "variant_name": 1, "mrp": 1, "date": 1},
        sort=[("date", -1)],
    ).to_list(20000)
    dmrp_by_pv = {}     # (product_id, variant_name.lower()) -> mrp (latest)
    dmrp_by_pvid = {}   # (product_id, variant_id) -> mrp (latest)
    stickers_by_pid = {}  # product_id -> [{variant_name, variant_id, mrp}] latest per variant, insertion order = recency
    seen_pv = set()
    for m in daily_mrp_docs:
        pid_m = m.get("product_id")
        if not pid_m:
            continue
        mrp_m = float(m.get("mrp") or 0)
        if mrp_m <= 0:
            continue
        vname_m = (m.get("variant_name") or "").strip()
        vid_m = m.get("variant_id") or ""
        # De-dupe on (product_id, lower(variant_name)) since docs are sorted desc by date
        pv_key = (pid_m, vname_m.lower())
        if pv_key in seen_pv:
            continue
        seen_pv.add(pv_key)
        if vname_m:
            dmrp_by_pv[pv_key] = mrp_m
        if vid_m and (pid_m, vid_m) not in dmrp_by_pvid:
            dmrp_by_pvid[(pid_m, vid_m)] = mrp_m
        stickers_by_pid.setdefault(pid_m, []).append({
            "variant_name": vname_m,
            "variant_id": vid_m,
            "mrp": mrp_m,
        })

    # Weight parser (mirrors the frontend extractWeightGm helper) so we can
    # weight-match yesterday's most-used variant against a Sticker entry when
    # variant naming differs (e.g. "600 gm" from yesterday's dispatch vs
    # "600+ gm" in Stickers & MRP).
    import re as _re

    def _weight_gm(name: str):
        if not name:
            return None
        m = _re.match(r"\s*(\d+(?:\.\d+)?)\s*(kg|gm|g)?", str(name), flags=_re.I)
        if not m:
            return None
        try:
            num = float(m.group(1))
        except ValueError:
            return None
        if num <= 0:
            return None
        unit = (m.group(2) or "g").lower()
        return num * 1000 if unit == "kg" else num

    async def _fill_defaults_from(source_date: str, fill_only_missing: bool):
        """Scan retailer_dispatches on source_date and populate recent/default maps.
        When fill_only_missing=True, only writes to product ids not already in
        default_variant_by_p (used for the D-2 fallback pass).

        MRP for the default variant is fetched from the Stickers & MRP subtab
        entry for the PLAN date (daily_mrp where date=plan_date) - NOT from
        the source_date dispatch. If no daily_mrp row exists for the pair on
        the plan date, MRP is left unset so the frontend renders it blank."""
        if not source_date:
            return
        rows = await db.retailer_dispatches.find(
            {"dispatch_date": {"$regex": f"^{source_date}"}},
            {"_id": 0, "retailer_id": 1, "items": 1},
        ).to_list(5000)
        variant_counter_by_p = {}
        for dsp in rows:
            rid = dsp.get("retailer_id")
            for it in dsp.get("items", []):
                pid = it.get("product_id")
                if not pid:
                    continue
                if fill_only_missing and pid in default_variant_by_p:
                    continue
                vname = it.get("variant_name") or variant_name_map.get(it.get("variant_id"), "")
                if not vname:
                    continue
                if not fill_only_missing:
                    recent_by_pr[(pid, rid)] = vname
                variant_counter_by_p.setdefault(pid, {})
                variant_counter_by_p[pid][vname] = variant_counter_by_p[pid].get(vname, 0) + 1
        for pid, counts in variant_counter_by_p.items():
            ordered = [v for v, _ in sorted(counts.items(), key=lambda kv: -kv[1])]
            if not fill_only_missing:
                recent_by_p[pid] = ordered
            if not ordered:
                continue
            yday_variant = ordered[0]

            # PREFERRED SOURCE: Stickers & MRP entries for this product on the
            # plan date. Try to weight-match yesterday's most-used variant with
            # a sticker entry (handles naming differences like "600 gm" vs
            # "600+ gm"). If nothing weight-matches, use the FIRST sticker
            # entry so the variant we surface always has an MRP.
            sticker_choice = None
            sticker_list = stickers_by_pid.get(pid, [])
            if sticker_list:
                yday_wt = _weight_gm(yday_variant)
                # 1. exact case-insensitive match
                for s in sticker_list:
                    if s["variant_name"].strip().lower() == yday_variant.strip().lower():
                        sticker_choice = s
                        break
                # 2. weight-normalized match
                if not sticker_choice and yday_wt is not None:
                    for s in sticker_list:
                        if _weight_gm(s["variant_name"]) == yday_wt:
                            sticker_choice = s
                            break
                # 3. fallback - first sticker entry
                if not sticker_choice:
                    sticker_choice = sticker_list[0]

            if sticker_choice:
                default_variant_by_p[pid] = sticker_choice["variant_name"]
                default_mrp_by_p[pid] = sticker_choice["mrp"]
            else:
                # No sticker entry for this product - keep yesterday's variant
                # so the combobox still surfaces something, but leave MRP blank.
                default_variant_by_p[pid] = yday_variant

    await _fill_defaults_from(yday, fill_only_missing=False)
    # Day-before-yesterday fallback for products that had no yesterday dispatch
    await _fill_defaults_from(dby, fill_only_missing=True)

    # Final sweep: products with a Sticker entry today but NO recent dispatch
    # history (fresh product line, first-of-season, etc.). Surface the first
    # sticker variant + MRP so Rule 1 still auto-fills.
    for pid_s, sticker_list_s in stickers_by_pid.items():
        if pid_s in default_variant_by_p or not sticker_list_s:
            continue
        default_variant_by_p[pid_s] = sticker_list_s[0]["variant_name"]
        default_mrp_by_p[pid_s] = sticker_list_s[0]["mrp"]

    # 2. Aggregate per product_id -> retailer_id -> indent_qty (+ variant_id observed)
    product_agg = {}
    for ind in indents:
        rid = ind.get("retailer_id")
        for item in ind.get("items", []):
            pid = item.get("product_id")
            if not pid:
                continue
            qty = float(item.get("quantity", item.get("indent_qty", 0)) or 0)
            variant_id = item.get("variant_id") or item.get("packaging_id") or ""
            variant_name_from_item = item.get("variant_name") or ""
            meta = product_meta.get(pid) or {}
            if pid not in product_agg:
                product_agg[pid] = {
                    "product_name": item.get("product_name") or meta.get("name") or "",
                    "category": meta.get("category") or item.get("category") or "Other",
                    "unit": meta.get("unit") or item.get("unit") or "Kg",
                    "retailers": {},
                }
            r_slot = product_agg[pid]["retailers"].setdefault(
                rid,
                {
                    "indent_qty": 0,
                    "variant_id": variant_id,
                    "retailer_name": retailer_name_map.get(rid) or ind.get("retailer_name", "Unknown"),
                    # Per-variant breakdown so multi-variant indents (e.g. 10 pkts 500g + 15 pkts 1kg)
                    # can be honored during Auto-Allocate. Keyed by (variant_id, variant_name).
                    "variant_indents": [],
                },
            )
            r_slot["indent_qty"] += qty
            if not r_slot.get("variant_id") and variant_id:
                r_slot["variant_id"] = variant_id
            if qty > 0:
                # Merge into an existing entry if same variant_id+variant_name, else append.
                vname_final = variant_name_from_item or variant_name_map.get(variant_id, "")
                merged = False
                for vi in r_slot["variant_indents"]:
                    if (vi.get("variant_id") or "") == (variant_id or "") and (vi.get("variant_name") or "") == (vname_final or ""):
                        vi["qty"] = float(vi.get("qty") or 0) + qty
                        merged = True
                        break
                if not merged:
                    r_slot["variant_indents"].append({
                        "variant_id": variant_id or "",
                        "variant_name": vname_final,
                        "qty": qty,
                    })

    # 3. Load saved dispatch_plans for the date and overlay
    saved_plans = await db.dispatch_plans.find({"plan_date": date}, {"_id": 0}).to_list(5000)
    saved_by_product = {sp["product_id"]: sp for sp in saved_plans}

    # 4. Build response products list
    products = []
    for pid, agg in product_agg.items():
        saved = saved_by_product.get(pid) or {}
        # Support MULTIPLE lines per retailer_id (add another variant feature)
        saved_lines_by_rid = {}
        for r in (saved.get("retailers") or []):
            saved_lines_by_rid.setdefault(r["retailer_id"], []).append(r)

        retailer_rows = []
        indent_total = 0
        for rid, r_slot in agg["retailers"].items():
            indent_qty = round(r_slot["indent_qty"], 3)
            indent_total += indent_qty
            saved_lines = saved_lines_by_rid.get(rid) or []
            # Multi-variant indent breakdown (e.g. 10 pkts 500g + 15 pkts 1kg)
            # so Auto-Allocate can honor the variant split.
            v_indents = [
                {
                    "variant_id": vi.get("variant_id") or "",
                    "variant_name": vi.get("variant_name") or "",
                    "qty": round(float(vi.get("qty") or 0), 3),
                }
                for vi in (r_slot.get("variant_indents") or [])
                if float(vi.get("qty") or 0) > 0
            ]

            if saved_lines:
                # Fan out saved lines - preserves add-another-variant edits
                for i, saved_r in enumerate(saved_lines):
                    variant_id = saved_r.get("variant_id") or ""
                    variant_name = saved_r.get("variant") or variant_name_map.get(variant_id, "")
                    mrp = saved_r.get("mrp")
                    if mrp is None:
                        mrp = await _get_mrp_for(pid, variant_id, variant_name, date)
                    retailer_rows.append({
                        "line_id": f"{rid}-{i}",
                        "retailer_id": rid,
                        "retailer_name": r_slot.get("retailer_name") or retailer_name_map.get(rid, "Unknown"),
                        "retailer_category": retailer_category_map.get(rid, ""),
                        "indent_qty": indent_qty if i == 0 else 0,  # only first line carries indent qty
                        "is_primary": i == 0,
                        "planned_qty": round(float(saved_r.get("planned_qty") or 0), 3),
                        "variant_id": variant_id,
                        "variant": variant_name,
                        "mrp": round(float(mrp or 0), 2),
                        "variant_indents": v_indents if i == 0 else [],
                    })
            else:
                variant_id = r_slot.get("variant_id") or ""
                variant_name = variant_name_map.get(variant_id, "")
                # Prefer yesterday's variant for this retailer+product if available
                if not variant_name:
                    variant_name = recent_by_pr.get((pid, rid), "")
                mrp = await _get_mrp_for(pid, variant_id, variant_name, date)
                retailer_rows.append({
                    "line_id": f"{rid}-0",
                    "retailer_id": rid,
                    "retailer_name": r_slot.get("retailer_name") or retailer_name_map.get(rid, "Unknown"),
                    "retailer_category": retailer_category_map.get(rid, ""),
                    "indent_qty": indent_qty,
                    "is_primary": True,
                    "planned_qty": 0,  # start blank - staff sets via Auto-Allocate or manual edit
                    "variant_id": variant_id,
                    "variant": variant_name,
                    "mrp": round(float(mrp or 0), 2),
                    "variant_indents": v_indents,
                })

        # Sort retailers by name for stable UI (keep sub-lines together)
        retailer_rows.sort(key=lambda r: (r["retailer_name"] or "", r["line_id"]))

        # Product-level VARIANTS array (new schema).
        # Priority: saved variants > legacy default_variant+planned_total_qty > yesterday's picks
        saved_variants = saved.get("variants")
        if isinstance(saved_variants, list) and saved_variants:
            variants_out = []
            for v in saved_variants:
                variants_out.append({
                    "variant": v.get("variant") or "",
                    "variant_id": v.get("variant_id") or "",
                    "mrp": round(float(v.get("mrp") or 0), 2),
                    "planned_qty": round(float(v.get("planned_qty") or 0), 3),
                })
        else:
            # No saved plan yet: seed a single empty variant row. Planned qty
            # starts at 0 so the Planned Qty column is blank until staff enters
            # values (they'll drive Auto-Allocate from there).
            legacy_variant_raw = saved.get("default_variant") or default_variant_by_p.get(pid, "")
            legacy_variant = _resolve_variant_name(legacy_variant_raw)
            legacy_mrp = saved.get("default_mrp")
            if legacy_mrp is None:
                legacy_mrp = default_mrp_by_p.get(pid, 0)
            legacy_qty = saved.get("planned_total_qty")
            if legacy_qty is None:
                legacy_qty = 0  # do NOT default to indent_total - keep blank
            variants_out = [{
                "variant": legacy_variant or "",
                "variant_id": _resolve_variant_id(legacy_variant_raw),
                "mrp": round(float(legacy_mrp or 0), 2),
                "planned_qty": round(float(legacy_qty or 0), 3),
            }]

        planned_total_qty = round(sum(float(v.get("planned_qty") or 0) for v in variants_out), 3)

        # Default variant + MRP at PRODUCT level: prefer the FRESH sticker-based
        # default (auto-refreshes when admin updates Stickers & MRP). Only fall
        # back to the value stored on the saved plan when we have no fresh
        # sticker for that product. This is only used for Rule 1 auto-fill on
        # an empty first row; user-entered variants live in `variants[]` and
        # are unaffected.
        default_variant_raw = default_variant_by_p.get(pid, "") or (saved.get("default_variant") or "")
        default_variant = _resolve_variant_name(default_variant_raw)
        default_variant_id = _resolve_variant_id(default_variant_raw)
        default_mrp = default_mrp_by_p.get(pid, 0)
        if not default_mrp:
            default_mrp = float(saved.get("default_mrp") or 0)

        # Variant mix summary: "500g x 8, 1kg x 4"
        variant_counts = {}
        for r in retailer_rows:
            key = r["variant"] or "-"
            variant_counts[key] = variant_counts.get(key, 0) + r["planned_qty"]
        variant_mix = ", ".join(
            f"{v} x {int(cnt) if float(cnt).is_integer() else round(cnt, 2)}"
            for v, cnt in sorted(variant_counts.items(), key=lambda kv: -kv[1])
        )

        # Available packaging variants for the variant dropdown.
        # Full catalog is shared across products; this product's recently-used
        # variants (yesterday's picks) are pinned at the top so the common case
        # stays a single click. Matches on packaging name, case-insensitive.
        unit = agg.get("unit") or "Kg"
        prod_recent = recent_by_p.get(pid, []) or []
        top_opts, tail_opts = [], []
        seen_top = set()
        for name_lc in [n.lower() for n in prod_recent if n]:
            for opt in all_pkg_options:
                opt_name_lc = (opt.get("name") or "").lower()
                if opt_name_lc == name_lc and opt.get("id") not in seen_top:
                    top_opts.append(opt)
                    seen_top.add(opt.get("id"))
                    break
        for opt in all_pkg_options:
            if opt.get("id") in seen_top:
                continue
            tail_opts.append(opt)
        variant_options = top_opts + tail_opts

        # Detect indent drift: compare saved snapshot with the fresh retailer
        # indent qtys. If any retailer's indent has changed since the plan was
        # last saved, flag the product so the frontend can auto re-allocate.
        indent_changed = False
        saved_snapshot = saved.get("indent_snapshot") if isinstance(saved.get("indent_snapshot"), dict) else None
        if saved_snapshot is not None and saved_variants:
            # Only compare after there was a saved plan (variants were entered).
            # Build fresh {retailer_id: indent_qty} from the current retailer rows.
            fresh_indent = {}
            for r in retailer_rows:
                rid = r.get("retailer_id")
                if not rid:
                    continue
                fresh_indent[rid] = max(fresh_indent.get(rid, 0), float(r.get("indent_qty") or 0))
            # Any new retailer with indent > 0? Any old retailer whose indent shifted?
            all_rids = set(saved_snapshot.keys()) | set(fresh_indent.keys())
            for rid in all_rids:
                old_v = float(saved_snapshot.get(rid, 0) or 0)
                new_v = float(fresh_indent.get(rid, 0) or 0)
                if abs(old_v - new_v) > 0.001:
                    indent_changed = True
                    break

        products.append({
            "product_id": pid,
            "product_name": agg["product_name"],
            "category": agg["category"],
            "unit": unit,
            "indent_total_qty": round(indent_total, 3),
            "planned_total_qty": round(float(planned_total_qty), 3),
            "default_variant": default_variant or "",
            "default_variant_id": default_variant_id or "",
            "default_mrp": round(float(default_mrp or 0), 2),
            "not_available": bool(saved.get("not_available", False)),  # persisted flag - hides product from dispatch modal
            "variants": variants_out,                     # NEW: product-level variant pool
            "variant_mix": variant_mix,
            "variant_options": variant_options,           # for autocomplete dropdown
            "recent_variants": recent_by_p.get(pid, []),  # yesterday's picks first
            "surplus_deficit": round(float(planned_total_qty) - sum(r["planned_qty"] for r in retailer_rows), 3),
            "retailers": retailer_rows,
            "indent_changed": indent_changed,             # NEW: triggers auto re-allocate on the frontend
        })

    # Sort by category order then product name
    category_order = {"Fruits": 1, "Vegetables": 2, "Leafy": 3, "Exotic": 4, "Other": 5, "Sprouts": 6}
    products.sort(key=lambda p: (category_order.get(p.get("category") or "Other", 99), (p.get("product_name") or "").lower()))

    return {
        "date": date,
        "products": products,
        "product_count": len(products),
    }


@router.post("/dispatch-plans/save")
async def save_dispatch_plan(input: SaveDispatchPlanRequest, current_user: dict = Depends(get_current_user)):
    """Upsert dispatch plan for each product on the given date.
    MRP is optional per line - staff can save partial plans and fill MRP later."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    now = datetime.now(timezone.utc).isoformat()
    saved = 0
    for p in input.products:
        retailers = [r.model_dump() for r in (p.retailers or [])]
        variants = [v.model_dump() for v in (p.variants or [])]
        # Compute product-level planned total from the variants array (source of truth).
        planned_total = round(sum(float(v.get("planned_qty") or 0) for v in variants), 3) if variants else float(p.planned_total_qty or 0)
        # Snapshot the retailer indent qtys used at save time. Later loads
        # compare against fresh indent qtys to auto-reallocate when they drift.
        indent_snapshot = {}
        for r in retailers:
            if not r.get("retailer_id"):
                continue
            iq = float(r.get("indent_qty") or 0)
            if iq > 0 or r["retailer_id"] not in indent_snapshot:
                indent_snapshot[r["retailer_id"]] = max(indent_snapshot.get(r["retailer_id"], 0), iq)
        doc = {
            "plan_date": input.date,
            "product_id": p.product_id,
            "product_name": p.product_name,
            "category": p.category,
            "unit": p.unit,
            "planned_total_qty": planned_total,
            "default_variant": p.default_variant or "",
            "default_mrp": float(p.default_mrp or 0),
            "not_available": bool(p.not_available),
            "variants": variants,
            "retailers": retailers,
            "indent_snapshot": indent_snapshot,
            "updated_at": now,
            "updated_by": current_user.get("user_id"),
        }
        result = await db.dispatch_plans.update_one(
            {"plan_date": input.date, "product_id": p.product_id},
            {"$set": doc, "$setOnInsert": {"created_at": now, "created_by": current_user.get("user_id")}},
            upsert=True,
        )
        saved += 1 if (result.upserted_id or result.modified_count) else 0

    # Orphan cleanup pass (user ask, Feb 2026): any dispatch_plans doc on
    # this date whose retailers list contains entries for retailers who
    # don't have that product on an active indent any more is tidied so
    # Bulk Invoice doesn't block on a stale plan. Products referenced by
    # ANY active indent on this date are kept.
    try:
        await _cleanup_orphan_plan_retailers(plan_date=input.date)
    except Exception:
        import logging as _lg
        _lg.exception("dispatch_plans orphan cleanup failed")

    return {"success": True, "saved": saved, "total": len(input.products)}


@router.get("/dispatch-plans/dpr-report")
async def dpr_report(date: str, current_user: dict = Depends(get_current_user)):
    """READ-ONLY report. Per shop and product for `date`, returns:
      - indent_qty: sum across every active indent the retailer has
      - planned_qty: sum of dispatch_plans.retailers entries for that
        (retailer_id, product_id)
      - invoiced_qty: sum of supplied_qty across dispatches that are
        actually attached to an invoice for that date

    No writes. Feb 2026 user ask.
    """
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    rows: dict[tuple[str, str], dict] = {}

    # 1) Indent qty.
    async for i in db.retailer_indents.find(
        {"indent_date": {"$regex": f"^{date}"}},
        {"_id": 0, "retailer_id": 1, "retailer_name": 1, "items": 1},
    ):
        rid = i.get("retailer_id") or ""
        rname = i.get("retailer_name") or ""
        for it in (i.get("items") or []):
            pid = it.get("product_id") or ""
            pname = it.get("product_name") or ""
            if not rid or not pid:
                continue
            key = (rid, pid)
            row = rows.setdefault(key, {
                "retailer_id": rid, "product_id": pid,
                "retailer_name": rname, "product_name": pname,
                "indent_qty": 0.0, "planned_qty": 0.0, "invoiced_qty": 0.0,
            })
            row["indent_qty"] += float(it.get("quantity") or 0)
            if not row["retailer_name"]:
                row["retailer_name"] = rname
            if not row["product_name"]:
                row["product_name"] = pname

    # 2) Planned qty.
    async for p in db.dispatch_plans.find(
        {"plan_date": date},
        {"_id": 0, "product_id": 1, "product_name": 1, "retailers": 1},
    ):
        pid = p.get("product_id") or ""
        pname = p.get("product_name") or ""
        for r in (p.get("retailers") or []):
            rid = r.get("retailer_id") or ""
            if not rid or not pid:
                continue
            key = (rid, pid)
            row = rows.setdefault(key, {
                "retailer_id": rid, "product_id": pid,
                "retailer_name": r.get("retailer_name") or "",
                "product_name": pname,
                "indent_qty": 0.0, "planned_qty": 0.0, "invoiced_qty": 0.0,
            })
            row["planned_qty"] += float(r.get("planned_qty") or 0)
            if not row["retailer_name"]:
                row["retailer_name"] = r.get("retailer_name") or ""
            if not row["product_name"]:
                row["product_name"] = pname

    # 3) Invoiced qty - only count dispatches that are linked to an invoice.
    invoiced_dispatch_ids: set[str] = set()
    async for inv in db.retailer_invoices.find(
        {"invoice_date": {"$regex": f"^{date}"}},
        {"_id": 0, "dispatch_ids": 1},
    ):
        for did in (inv.get("dispatch_ids") or []):
            if did:
                invoiced_dispatch_ids.add(did)

    if invoiced_dispatch_ids:
        async for d in db.retailer_dispatches.find(
            {"id": {"$in": list(invoiced_dispatch_ids)}},
            {"_id": 0, "retailer_id": 1, "retailer_name": 1, "items": 1},
        ):
            rid = d.get("retailer_id") or ""
            rname = d.get("retailer_name") or ""
            for it in (d.get("items") or []):
                pid = it.get("product_id") or ""
                pname = it.get("product_name") or ""
                if not rid or not pid:
                    continue
                key = (rid, pid)
                row = rows.setdefault(key, {
                    "retailer_id": rid, "product_id": pid,
                    "retailer_name": rname, "product_name": pname,
                    "indent_qty": 0.0, "planned_qty": 0.0, "invoiced_qty": 0.0,
                })
                row["invoiced_qty"] += float(it.get("supplied_qty") or 0)
                if not row["retailer_name"]:
                    row["retailer_name"] = rname
                if not row["product_name"]:
                    row["product_name"] = pname

    # Fill any still-missing retailer names from users (scoped $in).
    missing_rids = {k[0] for k, v in rows.items() if not v["retailer_name"]}
    if missing_rids:
        async for u in db.users.find(
            {"id": {"$in": list(missing_rids)}},
            {"_id": 0, "id": 1, "name": 1, "company_name": 1},
        ):
            nm = u.get("company_name") or u.get("name")
            if nm:
                for (rid, pid), row in rows.items():
                    if rid == u["id"] and not row["retailer_name"]:
                        row["retailer_name"] = nm

    # Round to 2dp and sort for a predictable, printable table.
    result = []
    for row in rows.values():
        result.append({
            "retailer_id": row["retailer_id"],
            "retailer_name": row["retailer_name"] or "Unknown",
            "product_id": row["product_id"],
            "product_name": row["product_name"] or "?",
            "indent_qty": round(row["indent_qty"], 2),
            "planned_qty": round(row["planned_qty"], 2),
            "invoiced_qty": round(row["invoiced_qty"], 2),
        })
    result.sort(key=lambda r: ((r["retailer_name"] or "").lower(), (r["product_name"] or "").lower()))

    distinct_retailers = len({r["retailer_id"] for r in result})
    distinct_products = len({r["product_id"] for r in result})
    totals = {
        "indent_qty": round(sum(r["indent_qty"] for r in result), 2),
        "planned_qty": round(sum(r["planned_qty"] for r in result), 2),
        "invoiced_qty": round(sum(r["invoiced_qty"] for r in result), 2),
    }
    return {
        "date": date,
        "row_count": len(result),
        "distinct_retailers": distinct_retailers,
        "distinct_products": distinct_products,
        "totals": totals,
        "rows": result,
    }


async def _cleanup_orphan_plan_retailers(plan_date: str):
    """Walk every dispatch_plans doc on `plan_date` and drop any retailer
    entry that no longer has that product on an active indent for that
    date. Match on (retailer_id, product_id) ONLY; the plan row's
    variant (allocated pack size) and the indent's variant (ordered
    size) are deliberately different and must NOT be compared here.
    Feb 2026 fix.
    """
    # (retailer_id, product_id) set from active indents.
    active = set()
    async for idnt in db.retailer_indents.find(
        {"indent_date": plan_date},
        {"_id": 0, "retailer_id": 1, "items": 1},
    ):
        rid = idnt.get("retailer_id")
        if not rid:
            continue
        for it in (idnt.get("items") or []):
            pid = it.get("product_id") or ""
            if not pid:
                continue
            qty = float(it.get("quantity") or 0)
            if qty <= 0:
                continue
            active.add((rid, pid))

    plans = await db.dispatch_plans.find(
        {"plan_date": plan_date},
        {"_id": 0, "product_id": 1, "retailers": 1, "not_available": 1},
    ).to_list(5000)
    now = datetime.now(timezone.utc).isoformat()
    for p in plans:
        pid = p.get("product_id") or ""
        retailers = list(p.get("retailers") or [])
        keep = []
        for r in retailers:
            rid = r.get("retailer_id") or ""
            if (rid, pid) in active:
                keep.append(r)
        if len(keep) != len(retailers):
            await db.dispatch_plans.update_one(
                {"plan_date": plan_date, "product_id": pid},
                {"$set": {"retailers": keep, "updated_at": now}},
            )


@router.get("/dispatch-plans/for-retailer")
async def get_plan_for_retailer(date: str, retailer_id: str, current_user: dict = Depends(get_current_user)):
    """Return a flat list of {product_id, variant_id, variant, planned_qty, mrp}
    for the given (date, retailer). Used by the dispatch form to auto-fill line items.
    Falls back to an empty list when no plan is saved."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    plans = await db.dispatch_plans.find({"plan_date": date}, {"_id": 0}).to_list(5000)
    lines = []
    not_available_product_ids = []
    for p in plans:
        # Products marked "Not Available" on Dispatch Planning are hidden
        # from the dispatch modal for that date. Skip their plan lines here
        # and surface the ids separately so the frontend can also filter
        # indent-only items (products with no dispatch plan lines).
        if p.get("not_available"):
            if p.get("product_id"):
                not_available_product_ids.append(p["product_id"])
            continue
        for r in (p.get("retailers") or []):
            if r.get("retailer_id") != retailer_id:
                continue
            if float(r.get("planned_qty") or 0) <= 0:
                continue
            lines.append({
                "product_id": p.get("product_id"),
                "product_name": p.get("product_name"),
                "variant_id": r.get("variant_id"),
                "variant": r.get("variant"),
                "planned_qty": float(r.get("planned_qty") or 0),
                "mrp": float(r.get("mrp") or 0),
            })
    return {
        "date": date,
        "retailer_id": retailer_id,
        "lines": lines,
        "line_count": len(lines),
        "not_available_product_ids": not_available_product_ids,
    }


@router.get("/dispatch-plans/uninvoiced-for-date")
async def get_uninvoiced_plan_lines(date: str, current_user: dict = Depends(get_current_user)):
    """Return every dispatch_plan retailer entry for `date` that still has
    remaining planned qty (planned_qty − dispatched_qty > 0), across ALL
    retailers. Powers the "Add uninvoiced item" picker in the dispatch
    modal so staff can pull a plan line off another retailer when needed.

    A line is only emitted when the plan doc is NOT marked `not_available`
    and the retailer entry's planned_qty > already supplied qty for that
    (date, retailer, product, variant). "Supplied" = sum of supplied_qty
    on retailer_dispatches on this date for the same retailer + product +
    variant, *plus* any plan-line items on other retailers' dispatches that
    point back to this source retailer. Feb 2026."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    plans = await db.dispatch_plans.find({"plan_date": date}, {"_id": 0}).to_list(5000)
    if not plans:
        return {"date": date, "lines": []}

    # Pre-aggregate supplied qty per (retailer_id, product_id, variant_id).
    # Two sources count against a plan line:
    #   (a) Direct supply by the retailer who owns the plan line (non plan-
    #       borrow items on their own dispatches).
    #   (b) Plan-line items on ANOTHER retailer's dispatch that still point
    #       back to this source retailer via source_plan_retailer_id.
    supplied: dict = {}
    day_dispatches = await db.retailer_dispatches.find(
        {"dispatch_date": {"$regex": f"^{date}"}},
        {"_id": 0, "retailer_id": 1, "items": 1},
    ).to_list(5000)
    for d in day_dispatches:
        drid = d.get("retailer_id")
        for di in d.get("items", []) or []:
            pid = di.get("product_id")
            vid = di.get("variant_id") or ""
            qty = float(di.get("supplied_qty") or 0)
            if not pid or qty <= 0:
                continue
            if di.get("from_plan_line"):
                src_rid = di.get("source_plan_retailer_id")
                if src_rid:
                    supplied[(src_rid, pid, vid)] = supplied.get((src_rid, pid, vid), 0.0) + qty
            else:
                if drid:
                    supplied[(drid, pid, vid)] = supplied.get((drid, pid, vid), 0.0) + qty

    # Retailer name map (fallback when the plan entry doesn't carry a name).
    name_map = await _build_retailer_name_map()

    lines = []
    for p in plans:
        if p.get("not_available"):
            continue
        pid = p.get("product_id")
        pname = p.get("product_name")
        for r in (p.get("retailers") or []):
            rid = r.get("retailer_id")
            if not rid:
                continue
            planned = float(r.get("planned_qty") or 0)
            if planned <= 0:
                continue
            vid = r.get("variant_id") or ""
            vname = r.get("variant") or ""
            key = (rid, pid, vid)
            already = supplied.get(key, 0.0)
            remaining = planned - already
            if remaining <= 1e-6:
                continue
            lines.append({
                "product_id": pid,
                "product_name": pname,
                "variant_id": vid,
                "variant_name": vname,
                "mrp": float(r.get("mrp") or 0),
                "planned_qty": planned,
                "dispatched_qty": already,
                "remaining_qty": round(remaining, 3),
                "source_retailer_id": rid,
                "source_retailer_name": r.get("retailer_name") or name_map.get(rid, "Unknown"),
            })

    # Stable sort: source retailer, then product, then variant.
    lines.sort(key=lambda x: (
        (x.get("source_retailer_name") or "").lower(),
        (x.get("product_name") or "").lower(),
        (x.get("variant_name") or "").lower(),
    ))
    return {"date": date, "lines": lines, "line_count": len(lines)}


@router.get("/dispatch-plans/retailer-categories")
async def get_retailer_categories(current_user: dict = Depends(get_current_user)):
    """Fresh map of retailer_id -> category (Gold, Silver, Bronze, Platinum).
    Dispatch Planning uses this to enforce Gold-tier floor with live data, so
    profile changes are reflected without re-loading the plan (which would
    discard the staff's in-progress edits)."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")
    meta = await _build_retailer_meta_map()
    return {rid: (m.get("category") or "") for rid, m in meta.items()}

@router.get("/dispatch-plans/last-mrp")
async def get_last_mrp_for_variant(
    product_id: str,
    variant: str = "",
    variant_id: str = "",
    date: str = "",
    current_user: dict = Depends(get_current_user),
):
    """Return the MRP recorded in the Stickers & MRP subtab (daily_mrp) for a
    (product, variant) pair. Returns the most recent entry on or before the
    given plan date - so an MRP saved a few days ago stays effective today
    until the admin updates it. Returns 0 when no historical entry exists."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    if not product_id or (not variant and not variant_id):
        return {"mrp": 0, "source": "none"}

    query = {"product_id": product_id}
    if variant_id:
        query["variant_id"] = variant_id
    else:
        query["variant_name"] = variant
    if date:
        query["date"] = {"$lte": date}

    doc = await db.daily_mrp.find_one(query, {"_id": 0, "mrp": 1, "date": 1}, sort=[("date", -1)])
    if doc and float(doc.get("mrp") or 0) > 0:
        return {"mrp": round(float(doc["mrp"]), 2), "source": "daily_mrp", "date": doc.get("date")}

    return {"mrp": 0, "source": "none"}



async def _lifetime_rejection_pct_for_product(product_id: str) -> dict:
    """Return {retailer_id: rejection_pct} for a product across ALL history.
    rejection_pct = total_rejected_qty / total_supplied_qty * 100 (0-100).
    A retailer with no supply history is treated as 100.0 (deprioritised)."""
    # Sum supplied qty per retailer for this product
    supplied = {}
    cursor = db.retailer_dispatches.find(
        {"items.product_id": product_id},
        {"_id": 0, "retailer_id": 1, "items": 1},
    )
    async for d in cursor:
        rid = d.get("retailer_id")
        if not rid:
            continue
        for it in (d.get("items") or []):
            if it.get("product_id") != product_id:
                continue
            supplied[rid] = supplied.get(rid, 0.0) + float(it.get("supplied_qty") or 0)

    # Sum rejected qty per retailer for this product
    rejected = {}
    rej_cursor = db.retailer_rejections.find(
        {"product_id": product_id},
        {"_id": 0, "retailer_id": 1, "quantity": 1, "rejected_qty": 1},
    )
    async for r in rej_cursor:
        rid = r.get("retailer_id")
        if not rid:
            continue
        qty = float(r.get("quantity") or r.get("rejected_qty") or 0)
        rejected[rid] = rejected.get(rid, 0.0) + qty

    out = {}
    for rid, sup in supplied.items():
        if sup <= 0:
            out[rid] = 100.0
        else:
            out[rid] = min(100.0, (rejected.get(rid, 0.0) / sup) * 100.0)
    return out


def _match_variant_in_stock(
    variant_indent: dict,
    variant_stock: list,
    packagings_by_id: Optional[dict] = None,
    retailer_catalogue_entry: Optional[dict] = None,
) -> Optional[dict]:
    """Match a retailer's variant_indent entry to one of the pool's variant
    stock entries.

    Priority (first hit wins):
      1. Exact variant_id match (clean primary path).
      2. Case-insensitive exact name match (legacy behaviour, still useful
         when both sides already share identical lowercase names).
      3. Weight-based match: resolve both sides to grams via
         ``resolve_variant_weight`` and match on exact weight equality
         (SAME size only - 500gm and 1000gm never collide). This is the
         robust fallback that reconciles '500 gm' vs '500+ gm' vs
         'Pieces of 500 gm' vs the unit variant 'Pieces' when the
         retailer's catalogue maps 'Pieces' to a 500gm packaging.
      4. Normalised-text key fallback (text drift when no weight is
         resolvable on either side).

    Returns the matched pool entry (dict) or None if nothing matched.
    """
    vid = (variant_indent.get("variant_id") or "").strip()
    vname_raw = variant_indent.get("variant_name") or ""
    vname_lower = vname_raw.strip().lower()

    # 1. Exact id match
    if vid:
        for s in variant_stock:
            if (s.get("variant_id") or "") == vid:
                return s

    # 2. Exact lowercase name match
    if vname_lower:
        for s in variant_stock:
            if ((s.get("variant") or "").strip().lower()) == vname_lower:
                return s

    # 3. Weight-based match - resolve each side's weight and compare.
    if packagings_by_id:
        indent_weight, _ = resolve_variant_weight(
            vname_raw, vid,
            product_id=variant_indent.get("product_id") or "",
            packagings_by_id=packagings_by_id,
            retailer_catalogue_entry=retailer_catalogue_entry,
        )
        if indent_weight is not None:
            for s in variant_stock:
                s_weight, _ = resolve_variant_weight(
                    s.get("variant") or "",
                    s.get("variant_id") or "",
                    product_id=variant_indent.get("product_id") or "",
                    packagings_by_id=packagings_by_id,
                    retailer_catalogue_entry=retailer_catalogue_entry,
                )
                if s_weight is not None and abs(s_weight - indent_weight) < 0.5:
                    return s

    # 4. Normalised-text key fallback.
    if vname_raw:
        nkey = normalize_variant_key(vname_raw)
        if nkey:
            for s in variant_stock:
                if normalize_variant_key(s.get("variant") or "") == nkey:
                    return s

    return None


def _split_alloc_across_variants(alloc_qty: float, variant_indents: list, variant_stock: list) -> Optional[list]:
    """Distribute `alloc_qty` across the variants the retailer specifically
    asked for (variant_indents), proportional to their per-variant indent.
    Respects and mutates variant_stock[]['remaining'].

    Returns a list of {variant, variant_id, mrp, planned_qty} rows or None
    if no matching variant stock could be found (caller then falls back to
    the legacy single-variant assignment).
    """
    matched = []
    total_req = 0.0
    for vi in (variant_indents or []):
        req = float(vi.get("qty") or 0)
        if req <= 0:
            continue
        stock = _match_variant_in_stock(vi, variant_stock)
        if stock is None:
            continue
        matched.append({"stock": stock, "req": req})
        total_req += req

    if not matched or total_req <= 0 or alloc_qty <= 0:
        return None

    # Integer allocations use largest-remainder rounding so the split sums
    # exactly to alloc_qty. Float allocs use proportional rounding.
    is_int = abs(alloc_qty - round(alloc_qty)) < 1e-9
    rows = []
    if is_int:
        int_qty = int(round(alloc_qty))
        proportions = [int_qty * m["req"] / total_req for m in matched]
        floors = [int(math.floor(p)) for p in proportions]
        # Cap each by remaining stock (integer floor of remaining)
        for i, m in enumerate(matched):
            cap = int(math.floor(m["stock"]["remaining"] + 1e-9))
            if floors[i] > cap:
                floors[i] = cap
        remainder = int_qty - sum(floors)
        # Distribute the remainder to entries with largest fractional part
        # that still have stock available. Loop guards against runaway.
        fracs_order = sorted(range(len(matched)), key=lambda i: -(proportions[i] - math.floor(proportions[i])))
        while remainder > 0:
            placed = False
            for i in fracs_order:
                cap = int(math.floor(matched[i]["stock"]["remaining"] + 1e-9)) - floors[i]
                if cap > 0:
                    floors[i] += 1
                    remainder -= 1
                    placed = True
                    if remainder == 0:
                        break
            if not placed:
                break
        for i, m in enumerate(matched):
            if floors[i] <= 0:
                continue
            m["stock"]["remaining"] = round(m["stock"]["remaining"] - floors[i], 3)
            rows.append({
                "variant": m["stock"]["variant"],
                "variant_id": m["stock"]["variant_id"],
                "mrp": m["stock"]["mrp"],
                "planned_qty": floors[i],
            })
    else:
        remaining_to_give = alloc_qty
        for m in matched:
            if remaining_to_give <= 0.001:
                break
            share = alloc_qty * m["req"] / total_req
            take = round(min(share, m["stock"]["remaining"], remaining_to_give), 3)
            if take <= 0:
                continue
            m["stock"]["remaining"] = round(m["stock"]["remaining"] - take, 3)
            remaining_to_give -= take
            rows.append({
                "variant": m["stock"]["variant"],
                "variant_id": m["stock"]["variant_id"],
                "mrp": m["stock"]["mrp"],
                "planned_qty": take,
            })

    return rows if rows else None


def _run_auto_allocation(
    variants: list,
    retailers: list,
    category_map: dict,
    rejection_pct_map: dict,
    exact_retailer_ids: set | None = None,
) -> list:
    """Variant-aware priority allocation (Feb 2026 rewrite).

    Retailers are ordered by LOWEST lifetime rejection %; ties keep the
    input order. The outer rules are unchanged:
      STEP 1 - ceil(indent/2) to each retailer.
      STEP 2 - top up to full indent.
      STEP 3 - 1-unit round-robin extras, lowest-rejection first.

    `exact_retailer_ids` (user ask, Dec 2026): retailers in this set are
    treated as "exact as per indent — no extra qty". They still take part
    in Pass 1 Steps 1 & 2 (which naturally cap at `indent_qty`) but are
    skipped by Step 3 round-robin extras and both Pass 2 phases. Net
    effect: they get exactly `min(indent_qty, available_stock)` and no
    more, regardless of leftover stock.

    New wrinkle: steps 1-3 run UNIT-BY-UNIT and each unit may only come
    from a size the retailer can take.

    PASS 1 (ordered sizes):
      (a) A weight-size order line can only draw from THAT exact size.
      (b) A unit-type order line (variant_id ``unit_piece``/``unit_packet``
          or name ``Pieces``/``Packets``) or a line with a blank size can
          draw from ANY size - prefer a size the retailer already has,
          else the size with the most stock remaining.
      (c) When a retailer orders two sizes, each unit goes to the size
          with the most still-unfilled quantity. Step-3 extras come only
          from the retailer's ordered sizes that still have stock.

    PASS 2 (leftover):
      If any stock is still left, first fill retailers still below their
      full indent (lowest rejection first) from any size (prefer one they
      already have, else the size with the most stock). Then hand out the
      rest 1 unit at a time round-robin, lowest rejection first, until
      every unit is allocated. Only retailers who ordered this product
      receive anything.

    Each emitted row carries the MRP of the size actually given.

    variants:  [{variant, variant_id, mrp, planned_qty}]
    retailers: [{retailer_id, retailer_name, indent_qty, variant_indents?}]
    Returns  : [{retailer_id, retailer_name, indent_qty, planned_qty, variant, variant_id, mrp}]
    """
    eligible = [r for r in retailers if float(r.get("indent_qty") or 0) > 0]
    if not eligible or not variants:
        return []

    # ---- stock, keyed by variant_id (fallback: variant name) ----
    stock_items = []
    for v in variants:
        raw_key = (v.get("variant_id") or v.get("variant") or "").strip()
        key = raw_key or f"__anon_{len(stock_items)}"
        stock_items.append({
            "key": key,
            "variant": v.get("variant") or "",
            "variant_id": v.get("variant_id") or "",
            "mrp": float(v.get("mrp") or 0),
            "remaining": float(v.get("planned_qty") or 0),
        })
    stock_by_key = {s["key"]: s for s in stock_items}
    total_pool = sum(s["remaining"] for s in stock_items)
    if total_pool <= 0:
        return []

    def rej(rid):
        return float(rejection_pct_map.get(rid, 100.0))

    # ---- classify each retailer's lines into locked (weight-size) caps
    # per key and a flexible (unit-type / blank) overall cap. Retailers
    # without variant_indents at all are treated as entirely flexible so
    # the legacy single-variant path keeps working.
    _UNIT_NAMES = {"pieces", "packets", "piece", "packet", "pcs", "pkts"}
    _UNIT_IDS = {"unit_piece", "unit_packet"}

    locked_caps: dict = {r["retailer_id"]: {} for r in eligible}
    flexible_cap: dict = {r["retailer_id"]: 0.0 for r in eligible}
    for r in eligible:
        rid = r["retailer_id"]
        vis = r.get("variant_indents") or []
        if not vis:
            flexible_cap[rid] = float(r.get("indent_qty") or 0)
            continue
        for vi in vis:
            qty = float(vi.get("qty") or 0)
            if qty <= 0:
                continue
            vid = (vi.get("variant_id") or "").strip()
            vname = (vi.get("variant_name") or vi.get("variant") or "")
            name_lower = vname.strip().lower()
            is_unit = (vid in _UNIT_IDS) or (name_lower in _UNIT_NAMES)
            is_blank = (not vid) and (not name_lower)
            if is_unit or is_blank:
                flexible_cap[rid] += qty
                continue
            # Weight-size: resolve to a stock key.
            matched = _match_variant_in_stock(vi, stock_items)
            if matched:
                mkey = matched["key"]
                locked_caps[rid][mkey] = locked_caps[rid].get(mkey, 0.0) + qty
            else:
                # No match (e.g. 'Unknown Variant' or a stale size): treat as a flexible
                # line so it still takes part in Steps 1-3 from any size in stock.
                flexible_cap[rid] += qty

    filled: dict = {r["retailer_id"]: {s["key"]: 0.0 for s in stock_items} for r in eligible}
    flex_used: dict = {r["retailer_id"]: 0.0 for r in eligible}

    def retailer_total(rid):
        return sum(filled[rid].values())

    def charge_unit(rid, k, amount=1.0):
        """Decrement one unit of `k` from stock and credit it to filled[rid].
        Accounts the unit against the retailer's locked cap first (if any
        unfilled locked cap on that key), else against their flexible cap."""
        stock_by_key[k]["remaining"] -= amount
        prior = filled[rid][k]
        filled[rid][k] = prior + amount
        cap_here = locked_caps[rid].get(k, 0.0)
        locked_room = max(0.0, cap_here - prior)
        if locked_room >= amount:
            return  # fully absorbed by the locked cap
        flex_used[rid] += (amount - locked_room)

    def _best_locked_for(rid):
        """Weight-locked key with the largest still-unfilled gap and stock > 0.
        Ties broken by first-appearance order in locked_caps[rid]."""
        best = None
        best_unfilled = 0.0
        for k, cap in locked_caps[rid].items():
            if stock_by_key[k]["remaining"] <= 0:
                continue
            unfilled = cap - filled[rid][k]
            if unfilled > best_unfilled:
                best_unfilled = unfilled
                best = k
        return best

    def _best_flex_any(rid):
        """Any stock key: prefer one the retailer already has stock on
        (filled > 0), else the key with the most remaining stock. Ties
        broken by first-appearance order in stock_items."""
        prefer = None
        prefer_stock = 0.0
        fallback = None
        fallback_stock = 0.0
        for s in stock_items:
            if s["remaining"] <= 0:
                continue
            k = s["key"]
            if filled[rid][k] > 0 and s["remaining"] > prefer_stock:
                prefer_stock = s["remaining"]
                prefer = k
            if s["remaining"] > fallback_stock:
                fallback_stock = s["remaining"]
                fallback = k
        return prefer or fallback

    def pick_pass1(rid):
        """Pick a stock key for one Pass-1 unit. Locked lines win first;
        flexible budget is spent on 'size they already have, else max stock'."""
        lk = _best_locked_for(rid)
        if lk is not None:
            return lk
        if flexible_cap[rid] - flex_used[rid] > 1e-9:
            return _best_flex_any(rid)
        return None

    def pick_pass1_step3(rid):
        """Step 3 extras: only from the retailer's ordered sizes that still
        have stock. For a retailer with locked_caps, 'ordered sizes' are
        those keys. For a pure-flex retailer (no locked keys), any key with
        stock is on-plate - preferring one they already have, else max stock."""
        if locked_caps[rid]:
            best = None
            best_stock = 0.0
            for k in locked_caps[rid]:
                s = stock_by_key[k]
                if s["remaining"] > best_stock:
                    best_stock = s["remaining"]
                    best = k
            return best
        if flexible_cap[rid] > 0:
            return _best_flex_any(rid)
        return None

    def pick_pass2(rid):
        """Pass 2 pick: any stock key, prefer one the retailer already has
        stock on, else max-stock key."""
        return _best_flex_any(rid)

    # Exact-as-indent retailers (user ask, Dec 2026) get served FIRST,
    # independent of their rejection %. They never receive more than their
    # indent, so prioritising them does not eat into anyone else's
    # guaranteed share — it only means the leftover-extras pool is
    # smaller.
    _exact_ids = exact_retailer_ids or set()
    by_rej = sorted(
        eligible,
        key=lambda r: (0 if r["retailer_id"] in _exact_ids else 1, rej(r["retailer_id"])),
    )

    # ---- PASS 1 Step 1: ceil(indent/2) ----
    for r in by_rej:
        rid = r["retailer_id"]
        indent = float(r.get("indent_qty") or 0)
        target = min(indent, float(math.ceil(indent / 2.0)))
        while retailer_total(rid) + 1e-9 < target:
            k = pick_pass1(rid)
            if not k:
                break
            charge_unit(rid, k, 1.0)

    # ---- PASS 1 Step 2: top up to full indent ----
    for r in by_rej:
        rid = r["retailer_id"]
        indent = float(r.get("indent_qty") or 0)
        while retailer_total(rid) + 1e-9 < indent:
            k = pick_pass1(rid)
            if not k:
                break
            charge_unit(rid, k, 1.0)

    # ---- PASS 1 Step 3: round-robin extras from ordered sizes ----
    while any(s["remaining"] > 0 for s in stock_items):
        distributed = False
        for r in by_rej:
            # Exception rule: retailers flagged as "exact as per indent"
            # don't get any extra beyond their indent.
            if r["retailer_id"] in _exact_ids:
                continue
            k = pick_pass1_step3(r["retailer_id"])
            if not k:
                continue
            charge_unit(r["retailer_id"], k, 1.0)
            distributed = True
            if not any(s["remaining"] > 0 for s in stock_items):
                break
        if not distributed:
            break

    # ---- PASS 2a: fill retailers still below indent from ANY size ----
    for r in by_rej:
        rid = r["retailer_id"]
        if rid in _exact_ids:
            # Already got exact (or less, when stock ran out). No cross-
            # variant fill — keep their plan precisely as indent asked.
            continue
        indent = float(r.get("indent_qty") or 0)
        while retailer_total(rid) + 1e-9 < indent:
            k = pick_pass2(rid)
            if not k:
                break
            stock_by_key[k]["remaining"] -= 1.0
            filled[rid][k] += 1.0
            # Pass 2 is cross-variant - account against flex for bookkeeping,
            # though no cap applies in this phase.
            flex_used[rid] += 1.0

    # ---- PASS 2b: round-robin leftover across any size ----
    while any(s["remaining"] > 0 for s in stock_items):
        distributed = False
        for r in by_rej:
            rid = r["retailer_id"]
            if rid in _exact_ids:
                continue
            k = pick_pass2(rid)
            if not k:
                continue
            stock_by_key[k]["remaining"] -= 1.0
            filled[rid][k] += 1.0
            flex_used[rid] += 1.0
            distributed = True
            if not any(s["remaining"] > 0 for s in stock_items):
                break
        if not distributed:
            break

    # ---- Emit rows. One row per (retailer, key) with planned_qty > 0.
    # indent_qty sits on the retailer's largest row; the rest carry 0.
    # Retailers who ended up with 0 still emit a single 0-row carrying
    # the first stock entry (preserves current frontend grid behaviour).
    result = []
    # Retailers sorted by total allocation DESC so the heavier recipients
    # appear first in the output (matches legacy ordering).
    totals = [(r, retailer_total(r["retailer_id"])) for r in eligible]
    totals.sort(key=lambda t: -t[1])

    for r, tot in totals:
        rid = r["retailer_id"]
        retailer_name = r.get("retailer_name", "")
        indent = float(r.get("indent_qty") or 0)
        if tot <= 1e-9:
            s0 = stock_items[0]
            result.append({
                "retailer_id": rid,
                "retailer_name": retailer_name,
                "indent_qty": indent,
                "planned_qty": 0,
                "variant": s0["variant"],
                "variant_id": s0["variant_id"],
                "mrp": s0["mrp"],
            })
            continue
        rows = []
        for s in stock_items:  # preserve stock input order for ties
            qty = filled[rid][s["key"]]
            if qty <= 1e-9:
                continue
            rows.append({
                "retailer_id": rid,
                "retailer_name": retailer_name,
                "indent_qty": 0.0,
                "planned_qty": round(qty, 3),
                "variant": s["variant"],
                "variant_id": s["variant_id"],
                "mrp": s["mrp"],
            })
        rows.sort(key=lambda row: -row["planned_qty"])
        rows[0]["indent_qty"] = indent
        result.extend(rows)

    return result


@router.post("/dispatch-plans/auto-allocate")
async def auto_allocate_dispatch_plan(input: AutoAllocateRequest, current_user: dict = Depends(get_current_user)):
    """Take a product-level variant pool + the current retailer list, run the
    priority-based auto-allocation algorithm and return the fanned-out retailer
    rows (ready to drop back into the Dispatch Planning grid)."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    # Fresh category map + product-specific rejection percentages
    meta = await _build_retailer_meta_map()
    category_map = {rid: (m.get("category") or "") for rid, m in meta.items()}
    rejection_pct_map = await _lifetime_rejection_pct_for_product(input.product_id)

    # Exception rules (user ask, Dec 2026): retailers tagged "exact as per
    # indent, no extra qty" are served first and never get extras. Loaded
    # here so every trigger path — line-item, top-level, or
    # save-triggered re-allocate — honours the rule.
    exact_doc = await db.dispatch_exception_rules.find_one(
        {"rule_type": "exact_as_indent"},
        {"_id": 0, "retailer_ids": 1},
    )
    exact_retailer_ids = set((exact_doc or {}).get("retailer_ids") or [])

    # Dedupe retailer list by retailer_id (multiple sub-lines from add-another-variant).
    # Preserve the retailer's per-variant indent breakdown when provided so the
    # allocator can honor multi-variant requests.
    seen = {}
    for r in input.retailers:
        rid = r.retailer_id
        v_indents_raw = r.variant_indents or []
        v_indents = [
            {
                "variant_id": (vi.variant_id or ""),
                "variant_name": (vi.variant_name or ""),
                "qty": float(vi.qty or 0),
            }
            for vi in v_indents_raw
            if float(vi.qty or 0) > 0
        ]
        if rid not in seen:
            seen[rid] = {
                "retailer_id": rid,
                "retailer_name": r.retailer_name or meta.get(rid, {}).get("name", ""),
                "indent_qty": float(r.indent_qty or 0),
                "variant_indents": v_indents,
            }
        else:
            # Aggregate indent from primary sub-line (only first carries it)
            seen[rid]["indent_qty"] = max(seen[rid]["indent_qty"], float(r.indent_qty or 0))
            # Preserve variant_indents from whichever sub-line carried them.
            if v_indents and not seen[rid].get("variant_indents"):
                seen[rid]["variant_indents"] = v_indents
    retailers_deduped = list(seen.values())

    variants_in = [v.model_dump() for v in (input.variants or [])]
    allocated = _run_auto_allocation(
        variants=variants_in,
        retailers=retailers_deduped,
        category_map=category_map,
        rejection_pct_map=rejection_pct_map,
        exact_retailer_ids=exact_retailer_ids,
    )

    # Enrich for frontend consumption (line_id, retailer_category, is_primary)
    counters = {}
    enriched = []
    # Build a lookup so we can echo the retailer's variant_indents back on
    # their primary row - subsequent re-allocations still see the multi-
    # variant breakdown.
    v_indents_by_rid = {r["retailer_id"]: (r.get("variant_indents") or []) for r in retailers_deduped}
    # Group by retailer to assign line_id + is_primary correctly
    ordered = []
    for row in allocated:
        rid = row["retailer_id"]
        idx = counters.get(rid, 0)
        counters[rid] = idx + 1
        enriched.append({
            **row,
            "line_id": f"{rid}-{idx}-{int(datetime.now(timezone.utc).timestamp() * 1000)}",
            "retailer_category": category_map.get(rid, ""),
            "is_primary": idx == 0,
            "indent_qty": row.get("indent_qty", 0) if idx == 0 else 0,
            "variant_indents": v_indents_by_rid.get(rid, []) if idx == 0 else [],
        })
        ordered.append(rid)

    # Ensure every retailer with indent > 0 appears at least once even if they got 0
    covered = set(counters.keys())
    for r in retailers_deduped:
        if r["retailer_id"] in covered:
            continue
        enriched.append({
            "retailer_id": r["retailer_id"],
            "retailer_name": r["retailer_name"],
            "retailer_category": category_map.get(r["retailer_id"], ""),
            "indent_qty": r["indent_qty"],
            "is_primary": True,
            "line_id": f"{r['retailer_id']}-0-{int(datetime.now(timezone.utc).timestamp() * 1000)}",
            "planned_qty": 0,
            "variant": variants_in[0]["variant"] if variants_in else "",
            "variant_id": variants_in[0]["variant_id"] if variants_in else "",
            "mrp": variants_in[0]["mrp"] if variants_in else 0,
            "variant_indents": r.get("variant_indents") or [],
        })

    # Sort by retailer_name for stable display, keeping sub-lines together
    enriched.sort(key=lambda r: ((r.get("retailer_name") or "").lower(), r.get("line_id") or ""))

    # Build a small debug summary staff can eyeball
    total_alloc = round(sum(float(r.get("planned_qty") or 0) for r in enriched), 3)
    total_pool = round(sum(float(v.get("planned_qty") or 0) for v in variants_in), 3)

    return {
        "product_id": input.product_id,
        "retailers": enriched,
        "total_allocated": total_alloc,
        "total_pool": total_pool,
        "unallocated": round(total_pool - total_alloc, 3),
        "retailer_count": len({r["retailer_id"] for r in enriched}),
    }


# =========================================================================
# Exception Rules (user ask, Dec 2026)
# -------------------------------------------------------------------------
# A small admin-managed override layer that shapes auto-allocation without
# changing the per-product dispatch plans themselves. Today we support one
# rule type — `exact_as_indent` (retailer gets exactly indent qty, no
# extras). Stored as one doc per rule_type so adding more rule types later
# is cheap.
# =========================================================================

class ExceptionRuleUpdate(BaseModel):
    rule_type: str  # currently only "exact_as_indent"
    retailer_ids: List[str]


@router.get("/dispatch-planning/exception-rules")
async def get_exception_rules(current_user: dict = Depends(get_current_user)):
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")
    rules = {}
    async for doc in db.dispatch_exception_rules.find({}, {"_id": 0}):
        rt = doc.get("rule_type") or ""
        if not rt:
            continue
        rules[rt] = {
            "retailer_ids": doc.get("retailer_ids") or [],
            "updated_at": doc.get("updated_at"),
            "updated_by": doc.get("updated_by"),
        }
    # Always expose the known rule types so the admin UI can render even
    # when no doc exists yet.
    rules.setdefault("exact_as_indent", {"retailer_ids": [], "updated_at": None, "updated_by": None})
    return {"rules": rules}


@router.put("/dispatch-planning/exception-rules")
async def set_exception_rule(payload: ExceptionRuleUpdate, current_user: dict = Depends(get_current_user)):
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")
    if payload.rule_type not in {"exact_as_indent"}:
        raise HTTPException(status_code=400, detail=f"Unknown rule_type: {payload.rule_type}")
    now_iso = datetime.now(timezone.utc).isoformat()
    retailer_ids = [rid for rid in (payload.retailer_ids or []) if rid]
    # Keep only retailer_ids that still exist as users to avoid stale refs.
    if retailer_ids:
        valid = set()
        async for u in db.users.find(
            {"id": {"$in": retailer_ids}, "role": "retailer"},
            {"_id": 0, "id": 1},
        ):
            valid.add(u["id"])
        retailer_ids = [rid for rid in retailer_ids if rid in valid]
    await db.dispatch_exception_rules.update_one(
        {"rule_type": payload.rule_type},
        {"$set": {
            "rule_type": payload.rule_type,
            "retailer_ids": retailer_ids,
            "updated_at": now_iso,
            "updated_by": current_user.get("user_id"),
        }},
        upsert=True,
    )
    return {"ok": True, "rule_type": payload.rule_type, "retailer_ids": retailer_ids}
