// Shared Product-wise P&L helpers used by both the per-product row (across the
// selected date range) and the date-wise popup. Keeping this logic in one place
// is what lets the popup's daily rows add up to the row they were opened from
// for sales, COGS, wastage, rejection, commission and gross P&L.
//
// Display-only helpers: no API calls, no side effects.

import { resolveVariantWeight } from './variantWeight';

/** Round for display and format with the Indian grouping (1,23,456).
 * Calculations must stay at full precision; only the UI uses this.
 */
export function formatInt(n) {
  return Math.round(n || 0).toLocaleString('en-IN');
}

/** Format a percentage with one decimal place. Nulls / NaN map to "0.0". */
export function formatPct(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return '0.0';
  return v.toFixed(1);
}

/** Build alias resolver from a product list.
 *
 * `cost_alias_product_id` on a product points to the "target" product that it
 * should aggregate under in Product-wise P&L. For example, "Potato (small)"
 * can alias to "Potato" so both roll up into one row.
 *
 * Returns:
 *   - productIdToName: { [id]: name }
 *   - resolveName(name):  child name  -> alias-target name (identity otherwise)
 *   - aliasedProductsFor(targetName): [targetName, ...child names]
 */
export function buildAliasResolver(productList) {
  const productIdToName = {};
  (productList || []).forEach((p) => {
    if (p && p.id) productIdToName[p.id] = p.name;
  });

  const aliasChildren = {}; // targetName -> [childName]
  const childToTarget = {}; // childName  -> targetName
  (productList || []).forEach((p) => {
    if (!p) return;
    if (p.cost_alias_product_id && productIdToName[p.cost_alias_product_id]) {
      const targetName = productIdToName[p.cost_alias_product_id];
      if (!aliasChildren[targetName]) aliasChildren[targetName] = [];
      aliasChildren[targetName].push(p.name);
      childToTarget[p.name] = targetName;
    }
  });

  return {
    productIdToName,
    resolveName: (name) => (name && childToTarget[name]) || name,
    aliasedProductsFor: (targetName) => [
      targetName,
      ...(aliasChildren[targetName] || []),
    ],
  };
}

/** Build rejection maps keyed by the alias-target product name, so a product
 * row and the popup see the SAME rejection bucket.
 *
 * Also accumulates `qty_kg` — the rejected kg converted via `qc_packaging`
 * weights. `rejected_kg = quantity × packaging_weight_gm / 1000`; when the
 * variant's weight can't be resolved we fall back to treating `quantity`
 * itself as kg so the money/kg does not silently vanish from the report.
 *
 * Returns:
 *   - byProduct:     { [targetName]: { qty, qty_kg, value_at_mrp } }
 *   - byProductDate: { [`${targetName}_${YYYY-MM-DD}`]:
 *                       { qty, qty_kg, value_at_mrp } }
 *
 * @param {Array}   rejections
 * @param {Function} resolveName  (rejection.product_name) -> alias target
 * @param {Object}  [opts]
 * @param {Object<string,{name:string,weight_gm:number}>} [opts.packagingsById]
 */
export function buildRejectionMaps(rejections, resolveName, opts = {}) {
  const byProduct = {};
  const byProductDate = {};
  const resolve = typeof resolveName === 'function' ? resolveName : (n) => n;
  const packagingsById = opts.packagingsById || null;

  (rejections || []).forEach((rej) => {
    if (!rej) return;
    const targetName = resolve(rej.product_name);
    const rejDate = (rej.rejection_date || '').substring(0, 10);
    const qty = rej.quantity || 0;
    const val = rej.rejection_value || 0; // qty × MRP

    // Convert quantity to kg using the same cascade the dispatch/plan
    // overlay uses, so this table reconciles on weight, not on free-text
    // variant labels.
    let qtyKg;
    if (packagingsById) {
      const weightInfo = resolveVariantWeight(
        rej.variant_name || '',
        rej.variant_id || '',
        { packagingsById },
      );
      if (weightInfo.weight && weightInfo.weight > 0) {
        qtyKg = qty * (weightInfo.weight / 1000);
      } else {
        qtyKg = qty; // Fallback: treat quantity as kg
      }
    } else {
      // No packaging map provided — treat quantity as kg, same fallback.
      qtyKg = qty;
    }

    if (!byProduct[targetName]) {
      byProduct[targetName] = { qty: 0, qty_kg: 0, value_at_mrp: 0 };
    }
    byProduct[targetName].qty += qty;
    byProduct[targetName].qty_kg += qtyKg;
    byProduct[targetName].value_at_mrp += val;

    if (rejDate) {
      const key = `${targetName}_${rejDate}`;
      if (!byProductDate[key]) {
        byProductDate[key] = { qty: 0, qty_kg: 0, value_at_mrp: 0 };
      }
      byProductDate[key].qty += qty;
      byProductDate[key].qty_kg += qtyKg;
      byProductDate[key].value_at_mrp += val;
    }
  });

  return { byProduct, byProductDate };
}

/** Convert a rejection value from MRP basis to purchase-price basis.
 *
 * rejection_at_purchase = rejection_at_mrp × (avg_purchase_price / avg_selling_price)
 *
 * When avg_selling_price is 0 we fall back to the MRP value so the money does
 * not disappear from the report.
 */
export function convertRejectionToPurchase(valueAtMrp, avgPurchasePrice, avgSellingPrice) {
  if (!valueAtMrp) return 0;
  if (avgSellingPrice > 0) {
    return valueAtMrp * (avgPurchasePrice / avgSellingPrice);
  }
  return valueAtMrp;
}

/** Sum a set of line items into the inputs `computeProductMetrics` needs.
 *
 * - commission is pulled from each line item's `commission` field (populated
 *   from the dispatch's actual commission rate), NOT a flat % of sales. This
 *   is the fix for mixed-rate retailers (e.g. 15% / 20% / 0%).
 */
export function sumLineItems(lineItems) {
  return (lineItems || []).reduce(
    (acc, item) => {
      acc.salesAmt += item.revenue || 0;
      acc.salesQty += item.supplied_qty || 0;
      acc.salesKg += item.supplied_kg || 0;
      acc.cogsAmt += item.cogs || 0;
      acc.wastageAmt += item.wastage_value || 0;
      acc.commissionFromLineItems += item.commission || 0;
      return acc;
    },
    {
      salesAmt: 0,
      salesQty: 0,
      salesKg: 0,
      cogsAmt: 0,
      wastageAmt: 0,
      commissionFromLineItems: 0,
    },
  );
}

/** Compute the Product-wise P&L metrics for one slice (either a product across
 * the whole date range, or one day of one product). All callers should go
 * through this helper so the row and the popup agree.
 *
 * Inputs:
 *   - salesAmt, salesQty, salesKg: aggregated from line items
 *   - cogsAmt, wastageAmt:         aggregated from line items
 *   - commissionFromLineItems:     sum of each line item's `commission`
 *   - rejectionAmtAtPurchase:      rejection already converted to COGS basis
 *                                  (caller does the conversion with the ratio
 *                                  it wants — the row uses the aggregate ratio
 *                                  for the whole range, the popup reuses that
 *                                  same aggregate ratio per day so daily rows
 *                                  sum to the row)
 *   - rejectionQty:                units rejected (display only)
 *   - rejectionKg:                 rejected kg, used for rejection %
 *   - rejectionValueAtMrp:         carried through for display
 *   - vertical: 'all' | 'qc' | 'retail'; rejection and commission only count
 *               for 'retail'
 *
 * Rejection % is `rejection_kg / supplied_kg × 100`, i.e. on a weight basis.
 * The old amount / sales ratio hid chunky weight losses when SP/kg was high
 * relative to the rejection's MRP. The rejection AMOUNT itself is unchanged.
 *
 * Output: an object with sales/cogs/wastage/rejection/commission/gross_profit/
 * margin fields plus the computed commission_pct and rejection_pct.
 */
export function computeProductMetrics({
  salesAmt = 0,
  salesQty = 0,
  salesKg = 0,
  cogsAmt = 0,
  wastageAmt = 0,
  commissionFromLineItems = 0,
  rejectionAmtAtPurchase = 0,
  rejectionQty = 0,
  rejectionKg = 0,
  rejectionValueAtMrp = 0,
  vertical = 'all',
} = {}) {
  const isRetail = vertical === 'retail';

  const rejectionAmount = isRetail ? rejectionAmtAtPurchase : 0;
  const rejectionQtyOut = isRetail ? rejectionQty : 0;
  const rejectionKgOut = isRetail ? rejectionKg : 0;
  // Kg-based rejection % — the user ask (28 Nov 2026).
  const rejectionPct = isRetail && salesKg > 0
    ? (rejectionKgOut / salesKg) * 100
    : 0;

  // Commission is the sum of each line item's commission for Retail. The old
  // code hard-coded 20%, which hid retailer-specific rates like 15% and 0%.
  const commissionAmount = isRetail ? commissionFromLineItems : 0;
  const commissionPct = isRetail && salesAmt > 0 ? (commissionAmount / salesAmt) * 100 : 0;

  // QC / All: Sales - COGS - Wastage
  // Retail:   Sales - COGS - Wastage - Rejection - Commission
  const grossProfit = isRetail
    ? salesAmt - cogsAmt - wastageAmt - rejectionAmount - commissionAmount
    : salesAmt - cogsAmt - wastageAmt;
  const marginPct = salesAmt > 0 ? (grossProfit / salesAmt) * 100 : 0;

  const avgPurchasePrice = salesKg > 0 ? cogsAmt / salesKg : 0;
  const avgSellingPrice = salesKg > 0 ? salesAmt / salesKg : 0;

  return {
    sales_amount: salesAmt,
    sales_qty: salesQty,
    sales_kg: salesKg,
    purchase_amount: cogsAmt,
    wastage_amount: wastageAmt,
    rejection_amount: rejectionAmount,
    rejection_qty: rejectionQtyOut,
    rejection_kg: rejectionKgOut,
    rejection_value_at_mrp: rejectionValueAtMrp,
    rejection_pct: rejectionPct,
    commission_amount: commissionAmount,
    commission_pct: commissionPct,
    gross_profit: grossProfit,
    margin: marginPct,
    avg_purchase_price: avgPurchasePrice,
    avg_selling_price: avgSellingPrice,
  };
}
