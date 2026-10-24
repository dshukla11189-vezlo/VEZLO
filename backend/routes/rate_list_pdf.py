"""
DPR → Rate Changes → Download Rate List (PDF)
=============================================

GET /api/dpr/rate-list/pdf?date=YYYY-MM-DD&lang=en|hi|mr

Produces a one-shot PDF that lists ALL active products grouped by category
with the MRP effective on the selected date. Variant shown per row = the
single variant most frequently dispatched for that product on the selected
day (across retailer_dispatches, excluding "Wholesale"). Products with no
dispatch on that day still appear with the variant column blank.

Rendering uses the system Chromium (headless) so Devanagari (Hindi &
Marathi) scripts are shaped correctly by HarfBuzz. Noto Sans Devanagari
ships with the backend under backend/assets/fonts/.
"""
from fastapi import APIRouter, HTTPException, Depends, Query
from fastapi.responses import StreamingResponse
from datetime import datetime
from pathlib import Path
import subprocess
import tempfile
import base64
import html
import io
import os
import re

from dependencies import get_current_user, HINDI_PRODUCT_NAMES, MARATHI_PRODUCT_NAMES

router = APIRouter(prefix="/api", tags=["Rate List PDF"])

# ---------------------------------------------------------------------------
# Static assets
# ---------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).resolve().parent.parent
FONT_REGULAR = BACKEND_DIR / "assets" / "fonts" / "NotoSansDevanagari-Regular.ttf"
FONT_BOLD = BACKEND_DIR / "assets" / "fonts" / "NotoSansDevanagari-Bold.ttf"
# Same high-resolution logo the admin dashboard sidebar renders
# (frontend/src/components/Sidebar.js). A local copy lives under
# backend/assets/ so the PDF generator doesn't depend on the CDN at
# runtime.
LOGO_PATH = BACKEND_DIR / "assets" / "vezlo_logo_PRINT_300dpi.webp"
LOGO_MIME = "image/webp"

# ---------------------------------------------------------------------------
# Translations (headings & table labels). We keep this co-located with the
# route rather than reaching into the frontend locale files so the PDF is
# self-contained; the actual product/category names come from the DB when
# translations are stored there (name_hi / name_mr), with fallbacks to the
# dictionaries in dependencies.py.
# ---------------------------------------------------------------------------
LABELS = {
    "en": {
        "brand": "VEZLO",
        "heading": "Rate List",
        "date": "Date",
        "category": "Category",
        "product": "Product",
        "variant": "Variant",
        "mrp": "MRP (Rs.)",
        "no_products": "No products available.",
    },
    "hi": {
        "brand": "VEZLO",
        "heading": "रेट सूची",
        "date": "दिनांक",
        "category": "श्रेणी",
        "product": "उत्पाद",
        "variant": "वेरिएंट",
        "mrp": "MRP (रु.)",
        "no_products": "कोई उत्पाद उपलब्ध नहीं है।",
    },
    "mr": {
        "brand": "VEZLO",
        "heading": "दर यादी",
        "date": "दिनांक",
        "category": "श्रेणी",
        "product": "उत्पादन",
        "variant": "व्हेरिएंट",
        "mrp": "MRP (रु.)",
        "no_products": "कोणतेही उत्पादन उपलब्ध नाही.",
    },
}

# Category translations (keys match the product.category strings seen in DB
# and server.seed_default_categories_types_on_startup).
CATEGORY_HI = {
    "Fruits": "फल",
    "Vegetables": "सब्जियां",
    "Leafy Greens": "पत्तेदार सब्जियां",
    "Leafy": "पत्तेदार सब्जियां",
    "Root Vegetables": "कंद मूल",
    "Gourds": "लौकी वर्ग",
    "Beans & Legumes": "बीन्स और दालें",
    "Herbs": "जड़ी-बूटियां",
    "Exotic Vegetables": "विदेशी सब्जियां",
    "Exotic": "विदेशी सब्जियां",
    "Mushrooms": "मशरूम",
    "Salad Greens": "सलाद साग",
    "Sprouts": "अंकुरित",
    "Flowers": "फूल",
    "Other": "अन्य",
    "Others": "अन्य",
}
CATEGORY_MR = {
    "Fruits": "फळे",
    "Vegetables": "भाज्या",
    "Leafy Greens": "पालेभाज्या",
    "Leafy": "पालेभाज्या",
    "Root Vegetables": "कंदमुळे",
    "Gourds": "वेलवर्गीय भाज्या",
    "Beans & Legumes": "शेंगा व डाळी",
    "Herbs": "औषधी वनस्पती",
    "Exotic Vegetables": "विदेशी भाज्या",
    "Exotic": "विदेशी भाज्या",
    "Mushrooms": "अळंबी",
    "Salad Greens": "सॅलड पाने",
    "Sprouts": "मोड आलेली कडधान्ये",
    "Flowers": "फुले",
    "Other": "इतर",
    "Others": "इतर",
}

# Natural reading order; unknown categories go to the end alphabetically.
CATEGORY_ORDER = {
    "Fruits": 1,
    "Vegetables": 2,
    "Leafy Greens": 3,
    "Leafy": 3,
    "Root Vegetables": 4,
    "Gourds": 5,
    "Beans & Legumes": 6,
    "Herbs": 7,
    "Exotic Vegetables": 8,
    "Exotic": 8,
    "Sprouts": 9,
    "Mushrooms": 10,
    "Salad Greens": 11,
    "Flowers": 12,
    "Other": 99,
    "Others": 99,
}


def _localize_product(product: dict, lang: str) -> str:
    """Return product name in the requested language with fallbacks."""
    name_en = (product.get("name") or "").strip()
    if lang == "hi":
        return (
            (product.get("name_hi") or "").strip()
            or HINDI_PRODUCT_NAMES.get(name_en)
            or HINDI_PRODUCT_NAMES.get(name_en + " ")
            or name_en
        )
    if lang == "mr":
        return (
            (product.get("name_mr") or "").strip()
            or MARATHI_PRODUCT_NAMES.get(name_en)
            or MARATHI_PRODUCT_NAMES.get(name_en + " ")
            or name_en
        )
    return name_en


def _localize_category(category: str, lang: str) -> str:
    if not category:
        return ""
    if lang == "hi":
        return CATEGORY_HI.get(category, category)
    if lang == "mr":
        return CATEGORY_MR.get(category, category)
    return category


def _norm(s: str) -> str:
    return (s or "").strip().lower()


# ---- Variant / size normalisation ----
# Match sizes across daily_mrp, retailer_dispatches, and product.order_variants
# despite legacy prefixes ("Pieces of", "Packets of"), '+' markers, and the
# "500 gm Packet" vs plain "500 gm" variants. "1 Kg" is converted to "1000 gm"
# so Kg-vs-gm expressions never leak a wrong price.
_SIZE_LEADING_PREFIXES = ("pieces of ", "packets of ", "packet of ")


def _norm_size(s: str) -> str:
    if not s:
        return ""
    v = s.strip().lower()
    for pre in _SIZE_LEADING_PREFIXES:
        if v.startswith(pre):
            v = v[len(pre):].strip()
            break
    # Trailing "packet"/"packets" are decorative; "pcs/piece/bunch/dozen" are
    # NOT stripped because they distinguish an item sold by piece from grams.
    v = re.sub(r"\s+packets?\s*$", "", v).strip()
    v = v.replace("+", "").strip()
    kg_match = re.match(r"^(\d+(?:\.\d+)?)\s*kg\b", v)
    if kg_match:
        val = float(kg_match.group(1)) * 1000.0
        rest = v[kg_match.end():].strip()
        v = f"{int(val) if val == int(val) else val} gm"
        if rest:
            v = (v + " " + rest).strip()
    v = re.sub(r"\s+", " ", v)
    return v


async def _most_used_variants_on_date(db, target_date: str) -> dict:
    """Return a {product_key: {variant_name, variant_name_hi, variant_name_mr,
    mrp}} dict picking the single most-dispatched variant on target_date,
    where product_key is the normalized product name.
    """
    stats: dict = {}
    # ``retailer_dispatches.dispatch_date`` is stored as a full ISO datetime
    # string (``2026-10-20T00:00:00+00:00``). An exact match against the
    # ``YYYY-MM-DD`` form never fires, so we match by date prefix instead.
    date_prefix = re.escape(target_date)
    cursor = db.retailer_dispatches.find(
        {
            "dispatch_date": {"$regex": f"^{date_prefix}"},
            "retailer_name": {"$ne": "Wholesale"},
        },
        {"_id": 0, "items": 1, "dispatch_date": 1},
    )
    rows = await cursor.to_list(10000)
    for d in rows:
        for it in d.get("items") or []:
            pname = (it.get("product_name") or "").strip()
            vname = (it.get("variant_name") or it.get("packaging_name") or "").strip()
            if not pname:
                continue
            pkey = _norm(pname)
            vkey = _norm(vname)
            # Dispatch quantity is persisted under ``supplied_qty`` (``qty`` /
            # ``quantity`` are legacy fallbacks).
            qty = float(it.get("supplied_qty") or it.get("qty") or it.get("quantity") or 0)
            mrp = float(it.get("mrp") or 0)
            slot = stats.setdefault(pkey, {}).setdefault(vkey, {
                "variant_name": vname,
                "variant_name_hi": it.get("variant_name_hi") or "",
                "variant_name_mr": it.get("variant_name_mr") or "",
                "count": 0,
                "qty": 0.0,
                "mrp": 0.0,
            })
            slot["count"] += 1
            slot["qty"] += qty
            if mrp > 0 and slot["mrp"] == 0:
                slot["mrp"] = mrp
    best: dict = {}
    for pkey, variants in stats.items():
        if not variants:
            continue
        chosen = max(variants.values(), key=lambda s: (s["qty"], s["count"]))
        best[pkey] = chosen
    return best


async def _effective_mrp_on_or_before(db, product_id: str, product_name: str, variant_name: str, target_date: str) -> float:
    """Lookup the MRP effective on-or-before ``target_date`` for the SAME
    size the rate-list row shows. The lookup normalises both the stored
    ``daily_mrp.variant_name`` and the requested ``variant_name`` so legacy
    labels like ``"Pieces of 500+ gm"`` match a modern ``"500 gm"`` entry.
    If a size was requested and no matching record exists, returns 0 instead
    of silently falling back to a different size (which previously produced
    the Garlic / 120 bug).
    """
    target_size = _norm_size(variant_name) if variant_name else ""

    # 1) daily_mrp overrides (admin-entered Stickers & MRP values).
    q: dict = {"date": {"$lte": target_date}, "mrp": {"$gt": 0}}
    if product_id:
        q["product_id"] = product_id
    else:
        q["product_name"] = product_name
    rows = await db.daily_mrp.find(
        q,
        {"_id": 0, "variant_name": 1, "mrp": 1, "date": 1, "updated_at": 1},
    ).sort([("date", -1), ("updated_at", -1)]).to_list(500)

    if target_size:
        for r in rows:
            if _norm_size(r.get("variant_name") or "") == target_size:
                m = float(r.get("mrp") or 0)
                if m > 0:
                    return m
    else:
        # No specific size requested; return the newest MRP for the product.
        for r in rows:
            m = float(r.get("mrp") or 0)
            if m > 0:
                return m

    # 2) Fallback: scan recent retailer_dispatches for the SAME product + size.
    # dispatch_date is a full ISO datetime, so <= compare still works for
    # lexical ``YYYY-MM-DDT...`` strings up to the end of the target day.
    cursor = db.retailer_dispatches.find(
        {
            "dispatch_date": {"$lte": target_date + "T99"},
            "retailer_name": {"$ne": "Wholesale"},
        },
        {"_id": 0, "dispatch_date": 1, "items": 1},
    ).sort("dispatch_date", -1)
    disp_rows = await cursor.to_list(5000)
    pkey = _norm(product_name)
    for d in disp_rows:
        for it in d.get("items") or []:
            if _norm(it.get("product_name")) != pkey:
                continue
            it_size = _norm_size(it.get("variant_name") or it.get("packaging_name") or "")
            if target_size and it_size != target_size:
                continue
            mrp = float(it.get("mrp") or 0)
            if mrp > 0:
                return mrp

    # Target size was requested but nothing matched -> return 0 so the UI
    # renders a blank cell rather than a stale, different-size price.
    return 0.0


def _asset_data_url(path: Path, mime: str) -> str:
    if not path.exists():
        return ""
    data = path.read_bytes()
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def _build_html(rows_by_category: list, labels: dict, date_str: str, lang: str) -> str:
    """Build the printable HTML. rows_by_category is a list of tuples
    ``(category_label, [row_dict, ...])`` already in display order.
    row_dict keys: product_name, variant_name, mrp.
    """
    font_regular_b64 = _asset_data_url(FONT_REGULAR, "font/ttf")
    font_bold_b64 = _asset_data_url(FONT_BOLD, "font/ttf")
    logo_b64 = _asset_data_url(LOGO_PATH, LOGO_MIME)

    # Default to Noto Devanagari everywhere so Latin + Devanagari stay in a
    # single consistent typeface. The TTF has Latin glyphs too.
    css = """
    @page { size: A4; margin: 14mm 12mm 12mm 12mm; }
    @font-face { font-family: 'Noto'; font-weight: 400;
      src: url('""" + font_regular_b64 + """') format('truetype'); }
    @font-face { font-family: 'Noto'; font-weight: 700;
      src: url('""" + font_bold_b64 + """') format('truetype'); }
    * { box-sizing: border-box; }
    body { font-family: 'Noto', 'Noto Sans Devanagari', Arial, sans-serif;
           color: #111; margin: 0; padding: 0; font-size: 11pt; }
    .header { display: flex; align-items: center; gap: 14px;
              border-bottom: 2px solid #14532D; padding-bottom: 10px;
              margin-bottom: 12px; }
    .header img { height: 54px; width: auto; }
    .brand { font-size: 22pt; font-weight: 700; color: #14532D;
             letter-spacing: 2px; }
    .heading { font-size: 14pt; font-weight: 700; margin-top: 2px; }
    .date { font-size: 11pt; color: #555; margin-top: 4px; }
    .cat { margin-top: 14px; margin-bottom: 4px; font-size: 12pt;
           font-weight: 700; color: #14532D; border-bottom: 1px dashed #c7d2cf;
           padding-bottom: 3px; }
    table { width: 100%; border-collapse: collapse; margin-top: 2px;
            page-break-inside: auto; }
    thead { display: table-header-group; }
    thead tr { background: #F3F4F6; }
    th { text-align: left; font-size: 10pt; font-weight: 700; color: #374151;
         padding: 6px 8px; border-bottom: 1px solid #E5E7EB; }
    td { padding: 5px 8px; border-bottom: 1px solid #F1F5F4; vertical-align: top; }
    td.mrp, th.mrp { text-align: right; white-space: nowrap; }
    td.variant, th.variant { white-space: nowrap; }
    tr { page-break-inside: avoid; }
    .empty { color: #666; padding: 20px; text-align: center; font-style: italic; }
    .footer-note { margin-top: 12px; font-size: 9pt; color: #666;
                   text-align: center; }
    """

    def esc(s):
        return html.escape(str(s or ""), quote=True)

    parts = []
    parts.append("<!DOCTYPE html><html><head><meta charset='utf-8'>")
    parts.append("<style>" + css + "</style></head><body>")
    parts.append("<div class='header'>")
    if logo_b64:
        parts.append(f"<img src='{logo_b64}' alt='VEZLO logo' />")
    parts.append("<div>")
    parts.append(f"<div class='brand'>{esc(labels['brand'])}</div>")
    parts.append(f"<div class='heading'>{esc(labels['heading'])}</div>")
    parts.append(f"<div class='date'>{esc(labels['date'])}: {esc(date_str)}</div>")
    parts.append("</div></div>")

    total_rows = sum(len(rows) for _, rows in rows_by_category)
    if total_rows == 0:
        parts.append(f"<div class='empty'>{esc(labels['no_products'])}</div>")
    else:
        for cat_label, rows in rows_by_category:
            if not rows:
                continue
            parts.append(f"<div class='cat'>{esc(cat_label)}</div>")
            parts.append("<table><thead><tr>")
            parts.append(f"<th>{esc(labels['product'])}</th>")
            parts.append(f"<th class='variant'>{esc(labels['variant'])}</th>")
            parts.append(f"<th class='mrp'>{esc(labels['mrp'])}</th>")
            parts.append("</tr></thead><tbody>")
            for r in rows:
                mrp = r.get("mrp") or 0.0
                mrp_str = ("" if mrp <= 0 else (f"{mrp:.0f}" if abs(mrp - round(mrp)) < 1e-6 else f"{mrp:.2f}"))
                parts.append("<tr>")
                parts.append(f"<td>{esc(r.get('product_name'))}</td>")
                parts.append(f"<td class='variant'>{esc(r.get('variant_name'))}</td>")
                parts.append(f"<td class='mrp'>{esc(mrp_str)}</td>")
                parts.append("</tr>")
            parts.append("</tbody></table>")

    parts.append("</body></html>")
    return "".join(parts)


def _html_to_pdf(html_str: str) -> bytes:
    """Render HTML to PDF using the system Chromium headless renderer.
    Blocks the event loop briefly; acceptable for a single-click admin PDF."""
    with tempfile.TemporaryDirectory() as tmpdir:
        html_path = os.path.join(tmpdir, "page.html")
        pdf_path = os.path.join(tmpdir, "out.pdf")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_str)
        # Chromium picks up fonts from the embedded @font-face data URLs so
        # we don't need to point --font-render-hinting etc. anywhere.
        cmd = [
            "chromium",
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--no-pdf-header-footer",
            "--virtual-time-budget=5000",
            f"--print-to-pdf={pdf_path}",
            f"file://{html_path}",
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=30)
        except FileNotFoundError:
            # Try chrome, fallback.
            cmd[0] = "google-chrome"
            subprocess.run(cmd, check=True, capture_output=True, timeout=30)
        with open(pdf_path, "rb") as f:
            return f.read()


async def _catalogue_enabled_product_ids(db) -> set:
    """Return the set of product_ids enabled on the retailer portal
    (`retailer_catalogue.is_active=True AND show_on_portal=True`). Used
    to constrain rate-list PDFs to the SKUs retailers actually see.
    """
    ids = await db.retailer_catalogue.distinct(
        "product_id", {"is_active": True, "show_on_portal": True}
    )
    return {pid for pid in ids if pid}


@router.get("/dpr/rate-list/pdf")
async def download_rate_list_pdf(
    date: str = Query(..., description="YYYY-MM-DD"),
    lang: str = Query("en", regex="^(en|hi|mr)$"),
    current_user: dict = Depends(get_current_user),
):
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Not authorized")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except Exception:
        raise HTTPException(status_code=400, detail="date must be yyyy-mm-dd")

    from server import db

    # Pre-aggregate the "most used variant of the day" per product.
    best_variants = await _most_used_variants_on_date(db, date)

    # Only include products enabled on the retailer catalogue (what retailers
    # actually see). All other products are skipped so the PDF doesn't leak
    # internal SKUs or future items.
    enabled_pids = await _catalogue_enabled_product_ids(db)

    # Pull products that are both in the retailer catalogue and have a
    # products collection entry (needed for category + translations).
    if not enabled_pids:
        products = []
    else:
        products = await db.products.find(
            {"id": {"$in": list(enabled_pids)}}, {"_id": 0}
        ).to_list(5000)

    # Shape rows & group by category.
    labels = LABELS[lang]
    grouped: dict = {}
    for p in products:
        pname_en = (p.get("name") or "").strip()
        if not pname_en:
            continue
        pkey = _norm(pname_en)
        best = best_variants.get(pkey)
        # Variant name resolution: prefer the variant used on that date; fall
        # back to the primary order variant from the product definition.
        if best:
            variant_en = best.get("variant_name") or ""
            variant_hi = best.get("variant_name_hi") or ""
            variant_mr = best.get("variant_name_mr") or ""
            mrp = best.get("mrp") or 0.0
        else:
            variant_en = ""
            variant_hi = ""
            variant_mr = ""
            mrp = 0.0
            ovs = p.get("order_variants") or []
            if ovs:
                variant_en = (ovs[0].get("name") or "").strip()

        if mrp <= 0:
            mrp = await _effective_mrp_on_or_before(
                db, p.get("id") or "", pname_en, variant_en, date
            )
        if mrp <= 0:
            # Final fallback: product-level defaults.
            if p.get("price_per_kg"):
                mrp = float(p["price_per_kg"])
            elif p.get("price_per_packet"):
                mrp = float(p["price_per_packet"])

        if lang == "hi":
            variant = variant_hi or variant_en
        elif lang == "mr":
            variant = variant_mr or variant_en
        else:
            variant = variant_en

        pname_disp = _localize_product(p, lang)
        category_raw = (p.get("category") or "Other").strip() or "Other"
        bucket = grouped.setdefault(category_raw, [])
        bucket.append({
            "product_name": pname_disp,
            "variant_name": variant,
            "mrp": mrp,
            "_sort_key": pname_en.lower(),
        })

    # Order: known categories by CATEGORY_ORDER, unknowns alphabetical after.
    ordered: list = []
    for cat_raw in sorted(
        grouped.keys(),
        key=lambda c: (CATEGORY_ORDER.get(c, 999), c.lower()),
    ):
        rows = sorted(grouped[cat_raw], key=lambda r: r["_sort_key"])
        for r in rows:
            r.pop("_sort_key", None)
        ordered.append((_localize_category(cat_raw, lang), rows))

    html_str = _build_html(ordered, labels, date, lang)
    pdf_bytes = _html_to_pdf(html_str)

    filename = f"VEZLO-Rate-List-{date}-{lang}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )



# ---------------------------------------------------------------------------
# All-languages variant: one PDF with EN · HI · MR names side by side
# ---------------------------------------------------------------------------
ALL_LANG_LABELS = {
    "brand": "VEZLO",
    "heading": "Rate List · रेट सूची · दर यादी",
    "date": "Date · दिनांक",
    "category": "Category",
    "serial": "#",
    "product_en": "Product (English)",
    "product_hi": "हिंदी",
    "product_mr": "मराठी",
    "variant": "Variant",
    "mrp": "MRP (Rs.)",
    "no_products": "No products available.",
}


def _build_all_languages_html(rows_by_category: list, date_str: str) -> str:
    """Catalogue-style HTML with 6 columns: #, Product EN, हिंदी, मराठी,
    Variant, MRP. Reuses the same Noto Devanagari embedded fonts + sidebar
    logo as the single-language PDFs so Devanagari glyphs shape correctly.
    """
    font_regular_b64 = _asset_data_url(FONT_REGULAR, "font/ttf")
    font_bold_b64 = _asset_data_url(FONT_BOLD, "font/ttf")
    logo_b64 = _asset_data_url(LOGO_PATH, LOGO_MIME)

    css = """
    @page { size: A4; margin: 14mm 10mm 12mm 10mm; }
    @font-face { font-family: 'Noto'; font-weight: 400;
      src: url('""" + font_regular_b64 + """') format('truetype'); }
    @font-face { font-family: 'Noto'; font-weight: 700;
      src: url('""" + font_bold_b64 + """') format('truetype'); }
    * { box-sizing: border-box; }
    body { font-family: 'Noto', 'Noto Sans Devanagari', Arial, sans-serif;
           color: #111; margin: 0; padding: 0; font-size: 10.5pt; }
    .header { display: flex; align-items: center; gap: 14px;
              border-bottom: 2px solid #14532D; padding-bottom: 10px;
              margin-bottom: 10px; }
    .header img { height: 56px; width: auto; }
    .brand { font-size: 22pt; font-weight: 700; color: #14532D;
             letter-spacing: 2px; }
    .heading { font-size: 13pt; font-weight: 700; margin-top: 2px; }
    .date { font-size: 10pt; color: #555; margin-top: 4px; }
    .cat { margin-top: 12px; margin-bottom: 4px; font-size: 12pt;
           font-weight: 700; color: #14532D; border-bottom: 1px dashed #c7d2cf;
           padding-bottom: 3px; }
    .cat .cat-count { font-size: 9pt; color: #6b7280; font-weight: 500;
                      margin-left: 6px; }
    table { width: 100%; border-collapse: collapse; margin-top: 2px;
            page-break-inside: auto; table-layout: fixed; }
    thead { display: table-header-group; }
    thead tr { background: #F3F4F6; }
    th { text-align: left; font-size: 9.5pt; font-weight: 700; color: #374151;
         padding: 6px 6px; border-bottom: 1px solid #E5E7EB; }
    td { padding: 5px 6px; border-bottom: 1px solid #F1F5F4; vertical-align: top;
         word-wrap: break-word; }
    td.sn, th.sn { width: 5%; color: #9ca3af; }
    td.en, th.en { width: 22%; font-weight: 600; }
    td.hi, th.hi { width: 20%; }
    td.mr, th.mr { width: 20%; }
    td.variant, th.variant { width: 20%; white-space: nowrap; color: #374151; }
    td.mrp, th.mrp { width: 13%; text-align: right; white-space: nowrap;
                     font-weight: 600; }
    tr { page-break-inside: avoid; }
    .empty { color: #666; padding: 20px; text-align: center; font-style: italic; }
    """

    def esc(s):
        return html.escape(str(s or ""), quote=True)

    parts = []
    parts.append("<!DOCTYPE html><html><head><meta charset='utf-8'>")
    parts.append("<style>" + css + "</style></head><body>")
    parts.append("<div class='header'>")
    if logo_b64:
        parts.append(f"<img src='{logo_b64}' alt='VEZLO logo' />")
    parts.append("<div>")
    parts.append(f"<div class='brand'>{esc(ALL_LANG_LABELS['brand'])}</div>")
    parts.append(f"<div class='heading'>{esc(ALL_LANG_LABELS['heading'])}</div>")
    parts.append(f"<div class='date'>{esc(ALL_LANG_LABELS['date'])}: {esc(date_str)}</div>")
    parts.append("</div></div>")

    total_rows = sum(len(rows) for _, rows in rows_by_category)
    if total_rows == 0:
        parts.append(f"<div class='empty'>{esc(ALL_LANG_LABELS['no_products'])}</div>")
    else:
        for cat_label, rows in rows_by_category:
            if not rows:
                continue
            parts.append(
                f"<div class='cat'>{esc(cat_label)}"
                f"<span class='cat-count'>{len(rows)} items</span></div>"
            )
            parts.append("<table><thead><tr>")
            parts.append(f"<th class='sn'>{esc(ALL_LANG_LABELS['serial'])}</th>")
            parts.append(f"<th class='en'>{esc(ALL_LANG_LABELS['product_en'])}</th>")
            parts.append(f"<th class='hi'>{esc(ALL_LANG_LABELS['product_hi'])}</th>")
            parts.append(f"<th class='mr'>{esc(ALL_LANG_LABELS['product_mr'])}</th>")
            parts.append(f"<th class='variant'>{esc(ALL_LANG_LABELS['variant'])}</th>")
            parts.append(f"<th class='mrp'>{esc(ALL_LANG_LABELS['mrp'])}</th>")
            parts.append("</tr></thead><tbody>")
            for idx, r in enumerate(rows, 1):
                mrp = r.get("mrp") or 0.0
                mrp_str = (
                    "" if mrp <= 0
                    else (f"{mrp:.0f}" if abs(mrp - round(mrp)) < 1e-6 else f"{mrp:.2f}")
                )
                parts.append("<tr>")
                parts.append(f"<td class='sn'>{idx}</td>")
                parts.append(f"<td class='en'>{esc(r.get('product_en'))}</td>")
                parts.append(f"<td class='hi'>{esc(r.get('product_hi'))}</td>")
                parts.append(f"<td class='mr'>{esc(r.get('product_mr'))}</td>")
                parts.append(f"<td class='variant'>{esc(r.get('variant_name'))}</td>")
                parts.append(f"<td class='mrp'>{esc(mrp_str)}</td>")
                parts.append("</tr>")
            parts.append("</tbody></table>")

    parts.append("</body></html>")
    return "".join(parts)


@router.get("/dpr/rate-list/pdf/all-languages")
async def download_rate_list_pdf_all_languages(
    date: str = Query(..., description="YYYY-MM-DD"),
    current_user: dict = Depends(get_current_user),
):
    """
    Rate list PDF with the English, Hindi and Marathi product name shown
    side by side (one row per product). Uses the SAME catalogue filter and
    variant/MRP picking logic as the single-language PDFs.
    """
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Not authorized")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except Exception:
        raise HTTPException(status_code=400, detail="date must be yyyy-mm-dd")

    from server import db

    best_variants = await _most_used_variants_on_date(db, date)
    enabled_pids = await _catalogue_enabled_product_ids(db)
    products = []
    if enabled_pids:
        products = await db.products.find(
            {"id": {"$in": list(enabled_pids)}}, {"_id": 0}
        ).to_list(5000)

    grouped: dict = {}
    for p in products:
        pname_en = (p.get("name") or "").strip()
        if not pname_en:
            continue
        pkey = _norm(pname_en)
        best = best_variants.get(pkey)
        if best:
            variant_en = best.get("variant_name") or ""
            mrp = best.get("mrp") or 0.0
        else:
            variant_en = ""
            mrp = 0.0
            ovs = p.get("order_variants") or []
            if ovs:
                variant_en = (ovs[0].get("name") or "").strip()

        if mrp <= 0:
            mrp = await _effective_mrp_on_or_before(
                db, p.get("id") or "", pname_en, variant_en, date
            )
        if mrp <= 0:
            if p.get("price_per_kg"):
                mrp = float(p["price_per_kg"])
            elif p.get("price_per_packet"):
                mrp = float(p["price_per_packet"])

        category_raw = (p.get("category") or "Other").strip() or "Other"
        bucket = grouped.setdefault(category_raw, [])
        bucket.append({
            "product_en": _localize_product(p, "en"),
            "product_hi": _localize_product(p, "hi"),
            "product_mr": _localize_product(p, "mr"),
            "variant_name": variant_en,
            "mrp": mrp,
            "_sort_key": pname_en.lower(),
        })

    ordered: list = []
    for cat_raw in sorted(
        grouped.keys(),
        key=lambda c: (CATEGORY_ORDER.get(c, 999), c.lower()),
    ):
        rows = sorted(grouped[cat_raw], key=lambda r: r["_sort_key"])
        for r in rows:
            r.pop("_sort_key", None)
        # Header carries the English category name for the trilingual PDF.
        ordered.append((cat_raw, rows))

    html_str = _build_all_languages_html(ordered, date)
    pdf_bytes = _html_to_pdf(html_str)

    filename = f"VEZLO-Rate-List-{date}-all-languages.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
