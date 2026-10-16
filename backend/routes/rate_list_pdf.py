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

from dependencies import get_current_user, HINDI_PRODUCT_NAMES, MARATHI_PRODUCT_NAMES

router = APIRouter(prefix="/api", tags=["Rate List PDF"])

# ---------------------------------------------------------------------------
# Static assets
# ---------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).resolve().parent.parent
FONT_REGULAR = BACKEND_DIR / "assets" / "fonts" / "NotoSansDevanagari-Regular.ttf"
FONT_BOLD = BACKEND_DIR / "assets" / "fonts" / "NotoSansDevanagari-Bold.ttf"
LOGO_PATH = BACKEND_DIR.parent / "frontend" / "public" / "vezlo-logo.png"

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


async def _most_used_variants_on_date(db, target_date: str) -> dict:
    """Return a {product_key: {variant_name, variant_name_hi, variant_name_mr,
    mrp}} dict picking the single most-dispatched variant on target_date,
    where product_key is the normalized product name.
    """
    stats: dict = {}
    cursor = db.retailer_dispatches.find(
        {"dispatch_date": target_date, "retailer_name": {"$ne": "Wholesale"}},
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
            qty = float(it.get("qty") or it.get("quantity") or 0)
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
        chosen = max(variants.values(), key=lambda s: (s["count"], s["qty"]))
        best[pkey] = chosen
    return best


async def _effective_mrp_on_or_before(db, product_id: str, product_name: str, variant_name: str, target_date: str) -> float:
    """Lookup MRP effective on/<= target_date. Prefers daily_mrp overrides
    for the exact variant; falls back to the most recent prior retailer_dispatch
    line for the same product+variant. 0.0 if nothing found."""
    # daily_mrp overrides keyed by product_id + variant_name (admin-entered).
    q1 = {"date": {"$lte": target_date}, "mrp": {"$gt": 0}}
    if product_id:
        q1["product_id"] = product_id
    else:
        q1["product_name"] = product_name
    if variant_name:
        q1["variant_name"] = variant_name
    row = await db.daily_mrp.find_one(q1, sort=[("date", -1), ("updated_at", -1)])
    if row and float(row.get("mrp") or 0) > 0:
        return float(row["mrp"])
    # Fallback: scan retailer_dispatches rows for the same product + variant.
    cursor = db.retailer_dispatches.find(
        {"dispatch_date": {"$lte": target_date}, "retailer_name": {"$ne": "Wholesale"}},
        {"_id": 0, "dispatch_date": 1, "items": 1},
    ).sort("dispatch_date", -1)
    rows = await cursor.to_list(5000)
    pkey = _norm(product_name)
    vkey = _norm(variant_name) if variant_name else ""
    for d in rows:
        for it in d.get("items") or []:
            if _norm(it.get("product_name")) != pkey:
                continue
            if vkey and _norm(it.get("variant_name") or it.get("packaging_name") or "") != vkey:
                continue
            mrp = float(it.get("mrp") or 0)
            if mrp > 0:
                return mrp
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
    logo_b64 = _asset_data_url(LOGO_PATH, "image/png")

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

    # Pull all products (treated as active - no is_active flag in schema).
    products = await db.products.find({}, {"_id": 0}).to_list(5000)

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
