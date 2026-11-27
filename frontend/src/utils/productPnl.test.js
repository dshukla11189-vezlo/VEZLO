// Unit tests for the Product-wise P&L helpers.
//
// The important invariants these tests guard:
//   - With mixed commission rates (15% / 20% / 0%), the popup's commission
//     per day sums to the row commission across the same slice.
//   - The sum of each day's gross P&L equals the row's gross P&L within ₹0.01.
//
// These are the exact failure modes the earlier hard-coded 20% caused.

import {
  buildAliasResolver,
  buildRejectionMaps,
  convertRejectionToPurchase,
  sumLineItems,
  computeProductMetrics,
  formatInt,
  formatPct,
} from './productPnl';

// --- Test fixtures --------------------------------------------------------

const PRODUCTS = [
  { id: 'p1', name: 'Potato', cost_alias_product_id: null },
  { id: 'p2', name: 'Potato (small)', cost_alias_product_id: 'p1' }, // aliases to Potato
  { id: 'p3', name: 'Onion', cost_alias_product_id: null },
];

// Three days, same product (Potato), Retail only, with three different real
// commission rates on the line items: 15 %, 20 %, 0 %.
const DAILY_PNL = [
  {
    date: '2026-11-25',
    line_items: [
      {
        product: 'Potato',
        customer: 'Shop A',
        customer_type: 'Retail',
        revenue: 1000,
        supplied_qty: 10,
        supplied_kg: 10,
        cogs: 600,
        wastage_value: 40,
        commission: 150, // 15 %
        rejection_cogs: 0,
      },
    ],
  },
  {
    date: '2026-11-26',
    line_items: [
      {
        product: 'Potato',
        customer: 'Shop B',
        customer_type: 'Retail',
        revenue: 2000,
        supplied_qty: 20,
        supplied_kg: 20,
        cogs: 1200,
        wastage_value: 80,
        commission: 400, // 20 %
        rejection_cogs: 0,
      },
      {
        // Aliased child product — should roll up into Potato
        product: 'Potato (small)',
        customer: 'Shop B',
        customer_type: 'Retail',
        revenue: 500,
        supplied_qty: 5,
        supplied_kg: 5,
        cogs: 300,
        wastage_value: 10,
        commission: 100, // 20 %
        rejection_cogs: 0,
      },
    ],
  },
  {
    date: '2026-11-27',
    line_items: [
      {
        product: 'Potato',
        customer: 'Shop C',
        customer_type: 'Retail',
        revenue: 3000,
        supplied_qty: 30,
        supplied_kg: 30,
        cogs: 1800,
        wastage_value: 120,
        commission: 0, // 0 %
        rejection_cogs: 0,
      },
    ],
  },
];

// A rejection on an alias-child name (should still land under Potato).
const REJECTIONS = [
  {
    product_name: 'Potato (small)',
    rejection_date: '2026-11-26',
    quantity: 2,
    rejection_value: 300, // at MRP
  },
  {
    product_name: 'Potato',
    rejection_date: '2026-11-27',
    quantity: 1,
    rejection_value: 150, // at MRP
  },
];

// --- Pure helpers ---------------------------------------------------------

describe('buildAliasResolver', () => {
  const { resolveName, aliasedProductsFor } = buildAliasResolver(PRODUCTS);

  test('resolves a child product to its target name', () => {
    expect(resolveName('Potato (small)')).toBe('Potato');
  });
  test('passes through non-aliased names', () => {
    expect(resolveName('Potato')).toBe('Potato');
    expect(resolveName('Onion')).toBe('Onion');
    expect(resolveName('Unknown')).toBe('Unknown');
  });
  test('lists aliased children under a target', () => {
    expect(aliasedProductsFor('Potato').sort()).toEqual(['Potato', 'Potato (small)'].sort());
    expect(aliasedProductsFor('Onion')).toEqual(['Onion']);
  });
});

describe('buildRejectionMaps', () => {
  const { resolveName } = buildAliasResolver(PRODUCTS);
  const { byProduct, byProductDate } = buildRejectionMaps(REJECTIONS, resolveName);

  test('groups aliased rejection under the target product name', () => {
    expect(byProduct['Potato'].qty).toBe(3);
    expect(byProduct['Potato'].value_at_mrp).toBe(450);
    expect(byProduct['Potato (small)']).toBeUndefined();
  });
  test('date-keyed map also uses the target name', () => {
    expect(byProductDate['Potato_2026-11-26'].value_at_mrp).toBe(300);
    expect(byProductDate['Potato_2026-11-27'].value_at_mrp).toBe(150);
    expect(byProductDate['Potato (small)_2026-11-26']).toBeUndefined();
  });
});

describe('convertRejectionToPurchase', () => {
  test('applies pp/sp ratio', () => {
    // avgPP = 60, avgSP = 100 → ratio 0.6
    expect(convertRejectionToPurchase(500, 60, 100)).toBeCloseTo(300, 6);
  });
  test('falls back to MRP when selling price is zero', () => {
    expect(convertRejectionToPurchase(500, 60, 0)).toBe(500);
  });
  test('returns 0 for zero input', () => {
    expect(convertRejectionToPurchase(0, 60, 100)).toBe(0);
  });
});

describe('computeProductMetrics', () => {
  test('Retail commission comes from line items, not a flat 20 %', () => {
    // Mixed 15/20/0 % line items:
    //   Sales 1000 @ 15% = 150
    //   Sales 2500 @ 20% = 500
    //   Sales 3000 @ 0%  = 0
    const sums = sumLineItems([
      { revenue: 1000, supplied_qty: 10, supplied_kg: 10, cogs: 600, wastage_value: 40, commission: 150 },
      { revenue: 2500, supplied_qty: 25, supplied_kg: 25, cogs: 1500, wastage_value: 90, commission: 500 },
      { revenue: 3000, supplied_qty: 30, supplied_kg: 30, cogs: 1800, wastage_value: 120, commission: 0 },
    ]);
    const m = computeProductMetrics({
      salesAmt: sums.salesAmt,
      salesQty: sums.salesQty,
      salesKg: sums.salesKg,
      cogsAmt: sums.cogsAmt,
      wastageAmt: sums.wastageAmt,
      commissionFromLineItems: sums.commissionFromLineItems,
      vertical: 'retail',
    });
    expect(m.commission_amount).toBe(650);
    // Weighted average: 650 / 6500 = 10 %
    expect(m.commission_pct).toBeCloseTo(10, 6);
  });

  test('QC vertical zeroes out commission and rejection', () => {
    const m = computeProductMetrics({
      salesAmt: 1000, salesKg: 10, cogsAmt: 600, wastageAmt: 40,
      commissionFromLineItems: 150, rejectionAmtAtPurchase: 100, rejectionQty: 2,
      vertical: 'qc',
    });
    expect(m.commission_amount).toBe(0);
    expect(m.commission_pct).toBe(0);
    expect(m.rejection_amount).toBe(0);
    expect(m.gross_profit).toBe(1000 - 600 - 40);
  });

  test('Retail gross profit subtracts rejection and commission', () => {
    const m = computeProductMetrics({
      salesAmt: 1000, salesKg: 10, cogsAmt: 600, wastageAmt: 40,
      commissionFromLineItems: 150, rejectionAmtAtPurchase: 100, rejectionQty: 2,
      vertical: 'retail',
    });
    expect(m.gross_profit).toBe(1000 - 600 - 40 - 100 - 150);
  });
});

// --- Row-vs-popup parity --------------------------------------------------

/** Simulate the row calculation: aggregate all line items for the product
 * across the whole range, then compute metrics.
 */
function computeRow(dailyPnl, targetName, products, vertical, rejections) {
  const { resolveName, aliasedProductsFor } = buildAliasResolver(products);
  const aliasedProducts = aliasedProductsFor(targetName);
  const { byProduct } = buildRejectionMaps(rejections, resolveName);

  const items = [];
  dailyPnl.forEach((day) => {
    (day.line_items || []).forEach((it) => {
      if (!aliasedProducts.includes(it.product)) return;
      if (vertical === 'retail' && it.customer_type !== 'Retail') return;
      if (vertical === 'qc' && it.customer_type !== 'QC') return;
      items.push(it);
    });
  });

  const sums = sumLineItems(items);
  const avgPP = sums.salesKg > 0 ? sums.cogsAmt / sums.salesKg : 0;
  const avgSP = sums.salesKg > 0 ? sums.salesAmt / sums.salesKg : 0;
  const rej = byProduct[targetName] || { qty: 0, value_at_mrp: 0 };
  const rejectionAmtAtPurchase = convertRejectionToPurchase(rej.value_at_mrp, avgPP, avgSP);

  return {
    metrics: computeProductMetrics({
      salesAmt: sums.salesAmt,
      salesQty: sums.salesQty,
      salesKg: sums.salesKg,
      cogsAmt: sums.cogsAmt,
      wastageAmt: sums.wastageAmt,
      commissionFromLineItems: sums.commissionFromLineItems,
      rejectionAmtAtPurchase,
      rejectionQty: rej.qty,
      rejectionValueAtMrp: rej.value_at_mrp,
      vertical,
    }),
    avgPP,
    avgSP,
  };
}

/** Simulate the popup: one metrics object per day, using the SAME aggregate
 * pp/sp ratio for rejection conversion so days add up to the row.
 */
function computePopupDays(dailyPnl, targetName, products, vertical, rejections) {
  const { resolveName, aliasedProductsFor } = buildAliasResolver(products);
  const aliasedProducts = aliasedProductsFor(targetName);
  const { byProductDate } = buildRejectionMaps(rejections, resolveName);

  // Aggregate pp/sp (same as the row would compute)
  let aggCogs = 0, aggSales = 0, aggKg = 0;
  dailyPnl.forEach((d) =>
    (d.line_items || []).forEach((it) => {
      if (it.customer_type !== 'Retail') return;
      if (!aliasedProducts.includes(it.product)) return;
      aggCogs += it.cogs || 0;
      aggSales += it.revenue || 0;
      aggKg += it.supplied_kg || 0;
    }),
  );
  const rowAvgPP = aggKg > 0 ? aggCogs / aggKg : 0;
  const rowAvgSP = aggKg > 0 ? aggSales / aggKg : 0;

  return dailyPnl
    .map((day) => {
      const items = (day.line_items || []).filter((it) => {
        if (!aliasedProducts.includes(it.product)) return false;
        if (vertical === 'retail' && it.customer_type !== 'Retail') return false;
        if (vertical === 'qc' && it.customer_type !== 'QC') return false;
        return true;
      });
      if (items.length === 0) return null;
      const sums = sumLineItems(items);
      const rej = byProductDate[`${targetName}_${day.date}`] || { qty: 0, value_at_mrp: 0 };
      const rejectionAmtAtPurchase =
        vertical === 'retail'
          ? convertRejectionToPurchase(rej.value_at_mrp, rowAvgPP, rowAvgSP)
          : 0;

      return computeProductMetrics({
        salesAmt: sums.salesAmt,
        salesQty: sums.salesQty,
        salesKg: sums.salesKg,
        cogsAmt: sums.cogsAmt,
        wastageAmt: sums.wastageAmt,
        commissionFromLineItems: sums.commissionFromLineItems,
        rejectionAmtAtPurchase,
        rejectionQty: rej.qty,
        rejectionValueAtMrp: rej.value_at_mrp,
        vertical,
      });
    })
    .filter(Boolean);
}

describe('popup days vs row parity (mixed 15/20/0 % commissions)', () => {
  const row = computeRow(DAILY_PNL, 'Potato', PRODUCTS, 'retail', REJECTIONS);
  const days = computePopupDays(DAILY_PNL, 'Potato', PRODUCTS, 'retail', REJECTIONS);

  test('every day is present (three days with activity)', () => {
    expect(days).toHaveLength(3);
  });

  test('popup commission per day sums exactly to the row commission', () => {
    const popupCommission = days.reduce((s, d) => s + d.commission_amount, 0);
    // 150 + (400 + 100) + 0 = 650
    expect(popupCommission).toBe(650);
    expect(popupCommission).toBe(row.metrics.commission_amount);
  });

  test('row commission percentage is the real weighted average', () => {
    // 650 / 6500 total retail sales = 10 %
    expect(row.metrics.commission_amount).toBe(650);
    expect(row.metrics.commission_pct).toBeCloseTo(10, 6);
  });

  test('sum of daily gross P&L equals row gross P&L within ₹0.01', () => {
    const popupGross = days.reduce((s, d) => s + d.gross_profit, 0);
    expect(Math.abs(popupGross - row.metrics.gross_profit)).toBeLessThan(0.01);
  });

  test('sum of daily rejection equals row rejection within ₹0.01', () => {
    const popupRej = days.reduce((s, d) => s + d.rejection_amount, 0);
    expect(Math.abs(popupRej - row.metrics.rejection_amount)).toBeLessThan(0.01);
  });

  test('rejection on an aliased child name rolls up to the parent row', () => {
    // 300 + 150 = 450 at MRP → converted with aggregate pp/sp
    // aggregate PP = 3900/65 = 60, aggregate SP = 6500/65 = 100, ratio 0.6
    // 450 × 0.6 = 270
    expect(row.metrics.rejection_amount).toBeCloseTo(270, 6);
  });
});

// --- Nov 28 2026: kg-based rejection %, formatters, packaging weights -----

describe('formatInt / formatPct', () => {
  test('formatInt rounds and groups in the Indian style', () => {
    expect(formatInt(1234.567)).toBe('1,235');
    expect(formatInt(0)).toBe('0');
    expect(formatInt(null)).toBe('0');
    expect(formatInt(123456)).toBe('1,23,456');
  });
  test('formatPct keeps one decimal, defaults to 0.0', () => {
    expect(formatPct(2.0237)).toBe('2.0');
    expect(formatPct(null)).toBe('0.0');
    expect(formatPct(NaN)).toBe('0.0');
    expect(formatPct(13.95)).toBe('13.9'); // toFixed banker-ish rounding
  });
});

describe('buildRejectionMaps with packaging weights', () => {
  const ONION_PRODUCTS = [{ id: 'oni', name: 'Onion', cost_alias_product_id: null }];
  // Packagings: `g1000` is a 1000 g packet, `g500` is a 500 g packet.
  // Rejection records use just `variant_name` (that's how the collection
  // stores them for most retailers), so the resolver will fall through to
  // the normalized-name match / name parse branches.
  const PACKAGINGS_BY_ID = {
    g1000: { id: 'g1000', name: '1000 gm Packet', weight_gm: 1000 },
    g500: { id: 'g500', name: '500 gm Packet', weight_gm: 500 },
  };

  const SUPPLIED_LINE_ITEMS = [
    // 528 × 1000 g = 528 kg
    { product: 'Onion', customer: 'A', customer_type: 'Retail', revenue: 10000, supplied_qty: 528, supplied_kg: 528, cogs: 7000, wastage_value: 0, commission: 0 },
    // 353 × 500 g = 176.5 kg
    { product: 'Onion', customer: 'B', customer_type: 'Retail', revenue: 4000, supplied_qty: 353, supplied_kg: 176.5, cogs: 2500, wastage_value: 0, commission: 0 },
    // 24 × 500 g = 12 kg
    { product: 'Onion', customer: 'C', customer_type: 'Retail', revenue: 400, supplied_qty: 24, supplied_kg: 12, cogs: 240, wastage_value: 0, commission: 0 },
  ];
  const SUPPLIED_KG = 528 + 176.5 + 12; // 716.5

  const REJECTIONS = [
    // 10 × 1000 g rejected = 10 kg (day 1)
    { product_name: 'Onion', variant_name: '1000 gm', rejection_date: '2026-11-25', quantity: 10, rejection_value: 200 },
    // 9 × 500 g rejected = 4.5 kg (day 2)
    { product_name: 'Onion', variant_name: '500 gm', rejection_date: '2026-11-26', quantity: 9, rejection_value: 90 },
  ];

  test('sums rejected kg from the packaging cascade', () => {
    const { resolveName } = buildAliasResolver(ONION_PRODUCTS);
    const { byProduct, byProductDate } = buildRejectionMaps(REJECTIONS, resolveName, { packagingsById: PACKAGINGS_BY_ID });
    expect(byProduct.Onion.qty_kg).toBeCloseTo(14.5, 6);
    // Daily sums must equal the row.
    const dailyKg =
      (byProductDate['Onion_2026-11-25'].qty_kg || 0) +
      (byProductDate['Onion_2026-11-26'].qty_kg || 0);
    expect(dailyKg).toBeCloseTo(14.5, 6);
    expect(Math.abs(dailyKg - byProduct.Onion.qty_kg)).toBeLessThan(0.001);
  });

  test('falls back to quantity-as-kg when weight cannot be resolved', () => {
    const { resolveName } = buildAliasResolver(ONION_PRODUCTS);
    const weird = [
      // Unresolvable variant → treated as 3 kg.
      { product_name: 'Onion', variant_name: 'Loose', rejection_date: '2026-11-27', quantity: 3, rejection_value: 50 },
    ];
    const { byProduct } = buildRejectionMaps(weird, resolveName, { packagingsById: PACKAGINGS_BY_ID });
    expect(byProduct.Onion.qty_kg).toBe(3);
  });

  test('kg-based rejection % and unchanged amount for the Onion case', () => {
    const { resolveName } = buildAliasResolver(ONION_PRODUCTS);
    const { byProduct } = buildRejectionMaps(REJECTIONS, resolveName, { packagingsById: PACKAGINGS_BY_ID });
    const sums = sumLineItems(SUPPLIED_LINE_ITEMS);
    expect(sums.salesKg).toBeCloseTo(SUPPLIED_KG, 6);

    // Simulate the row: aggregate pp/sp ratio only matters for the AMOUNT.
    const avgPP = sums.cogsAmt / sums.salesKg;
    const avgSP = sums.salesAmt / sums.salesKg;
    const rejectionAmtAtPurchase = convertRejectionToPurchase(
      byProduct.Onion.value_at_mrp,
      avgPP,
      avgSP,
    );
    const metrics = computeProductMetrics({
      salesAmt: sums.salesAmt,
      salesKg: sums.salesKg,
      cogsAmt: sums.cogsAmt,
      wastageAmt: sums.wastageAmt,
      commissionFromLineItems: sums.commissionFromLineItems,
      rejectionAmtAtPurchase,
      rejectionQty: byProduct.Onion.qty,
      rejectionKg: byProduct.Onion.qty_kg,
      rejectionValueAtMrp: byProduct.Onion.value_at_mrp,
      vertical: 'retail',
    });

    // Rejection % = 14.5 / 716.5 × 100 = 2.0237...
    expect(metrics.rejection_pct).toBeCloseTo(2.02, 1);
    // Rejection AMOUNT is untouched by the %-formula change.
    expect(metrics.rejection_amount).toBeCloseTo(rejectionAmtAtPurchase, 6);
  });
});
