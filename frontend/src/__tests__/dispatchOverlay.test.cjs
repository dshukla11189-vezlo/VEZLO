/**
 * Node-based regression test for the dispatch-modal overlay reconciliation.
 * Mirrors the exact decision logic from RetailerOrders.js :: openDispatchModal
 * so we can lock the behaviour without spinning up a full Jest + React tree.
 *
 * Scenarios covered:
 *   1. Single indent line, variant matches plan             -> no chip
 *   2. Single indent line, variant differs (unit vs weight) -> plan_reconciled chip
 *   3. Single indent line, indent has blank variant         -> plan_reconciled chip
 *   4. Multi indent lines, one matches, one does not        -> stranded sub-row for the mismatch
 *   5. Multi indent lines, none match                       -> stranded sub-rows for all plan lines
 *   6. Plan has product the retailer never ordered          -> no sub-row, toast is fired
 *
 * Run:  node /app/frontend/src/__tests__/dispatchOverlay.test.cjs
 */

const path = require('path');

async function run() {
  const { normalizeVariantKey } = await import('/app/frontend/src/utils/variantKey.js');

  /**
   * Pure port of the openDispatchModal reconciliation logic. Returns:
   *   { items: [...], toastMessage: string|null }
   * where each item mirrors the shape we push into dispatchForm.items.
   */
  function buildDispatchFormItems(indent, planLines) {
    // Group plan by product and attach normalised key (parallel to L7667).
    const planByProduct = {};
    (planLines || []).forEach(line => {
      if (!line.product_id || Number(line.planned_qty || 0) <= 0) return;
      (planByProduct[line.product_id] = planByProduct[line.product_id] || []).push({
        ...line,
        _nkey: normalizeVariantKey(line.variant || ''),
      });
    });

    // Dedupe plan lines on normalised key + mrp.
    Object.keys(planByProduct).forEach(pid => {
      const bucket = new Map();
      planByProduct[pid].forEach(line => {
        const key = `${line._nkey}|${Number(line.mrp || 0)}`;
        const existing = bucket.get(key);
        if (existing) {
          existing.planned_qty = Number(existing.planned_qty || 0) + Number(line.planned_qty || 0);
        } else {
          bucket.set(key, { ...line });
        }
      });
      planByProduct[pid] = Array.from(bucket.values());
    });

    const items = indent.items || [];
    const productsExpandedFromPlan = new Set();
    const planLinesConsumed = new Set();
    const indentCountByProduct = {};
    items.forEach(it => {
      indentCountByProduct[it.product_id] = (indentCountByProduct[it.product_id] || 0) + 1;
    });

    const formItems = items.flatMap(item => {
      if (productsExpandedFromPlan.has(item.product_id)) return [];
      const planLinesForProduct = planByProduct[item.product_id] || [];
      const indentCountForProduct = indentCountByProduct[item.product_id] || 1;
      const indentKey = normalizeVariantKey(item.variant_name || '');

      if (planLinesForProduct.length > 0 && indentCountForProduct === 1) {
        productsExpandedFromPlan.add(item.product_id);
        return planLinesForProduct.map((pl, idx) => {
          const planKey = pl._nkey;
          const planReconciled = (indentKey !== planKey) || !indentKey || !planKey;
          planLinesConsumed.add(`${item.product_id}|${idx}`);
          return {
            product_id: item.product_id,
            variant_name: pl.variant,
            indent_qty: idx === 0 ? item.quantity : 0,
            supplied_qty: pl.planned_qty,
            mrp: pl.mrp,
            from_plan: true,
            plan_reconciled: planReconciled,
          };
        });
      }

      if (planLinesForProduct.length > 0 && indentCountForProduct > 1) {
        const matched = [];
        planLinesForProduct.forEach((pl, idx) => {
          if (planLinesConsumed.has(`${item.product_id}|${idx}`)) return;
          if (indentKey && pl._nkey && indentKey === pl._nkey) {
            planLinesConsumed.add(`${item.product_id}|${idx}`);
            matched.push(pl);
          }
        });
        if (matched.length > 0) {
          return matched.map((pl, i) => ({
            product_id: item.product_id,
            variant_name: pl.variant,
            indent_qty: i === 0 ? item.quantity : 0,
            supplied_qty: pl.planned_qty,
            mrp: pl.mrp,
            from_plan: true,
            plan_reconciled: false,
          }));
        }
        return [{
          product_id: item.product_id,
          variant_name: item.variant_name,
          indent_qty: item.quantity,
          supplied_qty: '',
          mrp: 0,
        }];
      }

      return [{
        product_id: item.product_id,
        variant_name: item.variant_name,
        indent_qty: item.quantity,
        supplied_qty: '',
        mrp: 0,
      }];
    });

    const indentProductIds = new Set(items.map(it => it.product_id));
    const unordered = [];
    Object.entries(planByProduct).forEach(([pid, lines]) => {
      if (!indentProductIds.has(pid)) {
        unordered.push(lines[0]?.product_name || pid);
        return;
      }
      lines.forEach((pl, idx) => {
        if (planLinesConsumed.has(`${pid}|${idx}`)) return;
        formItems.push({
          product_id: pid,
          variant_name: pl.variant,
          indent_qty: 0,
          supplied_qty: pl.planned_qty,
          mrp: pl.mrp,
          from_plan: true,
          plan_stranded: true,
        });
      });
    });

    return {
      items: formItems,
      toastMessage: unordered.length > 0 ? `${unordered.length}: ${unordered.join(',')}` : null,
    };
  }

  // -------------------- Scenarios --------------------

  function assert(cond, msg) {
    if (!cond) throw new Error('FAIL: ' + msg);
    console.log('OK   ' + msg);
  }

  // Scenario 1: single indent line, variant matches plan
  {
    const r = buildDispatchFormItems(
      { items: [{ product_id: 'P1', variant_name: '500 gm', quantity: 10 }] },
      [{ product_id: 'P1', variant: '500+ gm', planned_qty: 8, mrp: 20 }]
    );
    assert(r.items.length === 1, 'S1: exactly one row');
    assert(r.items[0].from_plan === true, 'S1: row is from plan');
    // 500 gm vs 500+ gm normalise to same key, so NOT reconciled
    assert(r.items[0].plan_reconciled === false, 'S1: variants align after normalisation, no chip');
    assert(r.toastMessage === null, 'S1: no toast');
  }

  // Scenario 2: single indent line in Pieces, plan in 500+ gm -> plan_reconciled true
  {
    const r = buildDispatchFormItems(
      { items: [{ product_id: 'P1', variant_name: 'Pieces', quantity: 10 }] },
      [{ product_id: 'P1', variant: '500+ gm', planned_qty: 8, mrp: 20 }]
    );
    assert(r.items.length === 1, 'S2: one row');
    assert(r.items[0].plan_reconciled === true, 'S2: unit-vs-weight mismatch -> plan_reconciled chip');
    assert(r.items[0].supplied_qty === 8, 'S2: supplied qty from plan');
    assert(r.items[0].mrp === 20, 'S2: MRP from plan');
  }

  // Scenario 3: blank indent variant
  {
    const r = buildDispatchFormItems(
      { items: [{ product_id: 'P1', variant_name: '', quantity: 10 }] },
      [{ product_id: 'P1', variant: '500+ gm', planned_qty: 8, mrp: 20 }]
    );
    assert(r.items.length === 1, 'S3: one row');
    assert(r.items[0].plan_reconciled === true, 'S3: blank indent variant -> plan_reconciled chip');
  }

  // Scenario 4: multi indent lines, one matches, one does not
  {
    const r = buildDispatchFormItems(
      {
        items: [
          { product_id: 'P1', variant_name: '500 gm', quantity: 10 },
          { product_id: 'P1', variant_name: '1 kg', quantity: 5 },
        ],
      },
      [
        { product_id: 'P1', variant: '500+ gm', planned_qty: 8, mrp: 20 },
        { product_id: 'P1', variant: '2 kg', planned_qty: 3, mrp: 60 },
      ]
    );
    // Should: emit matched row for 500gm, indent-only row for 1kg (no plan match),
    // and stranded row for 2kg plan line.
    const stranded = r.items.filter(x => x.plan_stranded);
    const planRows = r.items.filter(x => x.from_plan && !x.plan_stranded);
    const indentOnly = r.items.filter(x => !x.from_plan && !x.plan_stranded);
    assert(planRows.length === 1 && planRows[0].variant_name === '500+ gm', 'S4: 500g plan matched to 500g indent');
    assert(indentOnly.length === 1 && indentOnly[0].variant_name === '1 kg', 'S4: 1kg indent line stays as indent-only');
    assert(stranded.length === 1 && stranded[0].variant_name === '2 kg', 'S4: 2kg plan line stranded');
    assert(stranded[0].indent_qty === 0, 'S4: stranded row has indent_qty = 0');
  }

  // Scenario 5: multi indent lines, no plan match at all
  {
    const r = buildDispatchFormItems(
      {
        items: [
          { product_id: 'P1', variant_name: '500 gm', quantity: 10 },
          { product_id: 'P1', variant_name: '1 kg', quantity: 5 },
        ],
      },
      [
        { product_id: 'P1', variant: '2 kg', planned_qty: 3, mrp: 60 },
      ]
    );
    const stranded = r.items.filter(x => x.plan_stranded);
    assert(stranded.length === 1, 'S5: unmatched plan becomes 1 stranded row');
    assert(stranded[0].variant_name === '2 kg', 'S5: stranded row carries plan variant');
  }

  // Scenario 6: plan has product retailer never ordered
  {
    const r = buildDispatchFormItems(
      { items: [{ product_id: 'P1', variant_name: '500 gm', quantity: 10 }] },
      [
        { product_id: 'P1', variant: '500 gm', planned_qty: 10, mrp: 20 },
        { product_id: 'P2', product_name: 'Mystery Fruit', variant: '1 kg', planned_qty: 5, mrp: 60 },
      ]
    );
    const stranded = r.items.filter(x => x.plan_stranded);
    assert(stranded.length === 0, 'S6: no stranded row for product retailer did not order');
    assert(r.toastMessage !== null && r.toastMessage.includes('Mystery Fruit'), 'S6: toast fires with product name');
  }

  console.log('\n*** All scenarios passed ***');
}

run().catch(e => {
  console.error(e);
  process.exit(1);
});
