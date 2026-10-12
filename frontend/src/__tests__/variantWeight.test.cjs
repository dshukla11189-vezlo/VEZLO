/**
 * Regression: resolveVariantWeight must mirror backend behaviour -
 * variant_id -> packaging -> weight_gm (primary), then catalogue lookup
 * for unit variants, then normalized-name match, then parsed name, else
 * null. 500gm and 1000gm MUST NEVER collide.
 *
 * Run:  node /app/frontend/src/__tests__/variantWeight.test.cjs
 */

async function run() {
  const { resolveVariantWeight } = await import('/app/frontend/src/utils/variantWeight.js');

  const PKGS = {
    P500:  { id: 'P500',  name: '500 gm',   weight_gm: 500 },
    P500B: { id: 'P500B', name: '500+ gm',  weight_gm: 500 },
    P1000: { id: 'P1000', name: '1000 gm',  weight_gm: 1000 },
    P1KG:  { id: 'P1KG',  name: '1 Kg',     weight_gm: 1000 },
    P250:  { id: 'P250',  name: '250 gm',   weight_gm: 250 },
  };

  function assert(cond, msg) {
    if (!cond) throw new Error('FAIL: ' + msg);
    console.log('OK   ' + msg);
  }

  // ---- cascade ----
  {
    const r = resolveVariantWeight('', 'P500', { packagingsById: PKGS });
    assert(r.weight === 500 && r.source === 'variant_id', 'variant_id direct hit');
  }
  {
    const r = resolveVariantWeight('Pieces of 500+ gm', '', { packagingsById: PKGS });
    assert(r.weight === 500 && r.source === 'name_normalized', 'normalised name hit for 500gm cluster');
  }
  {
    const r = resolveVariantWeight('1500 gm', '', { packagingsById: {} });
    assert(r.weight === 1500 && r.source === 'parsed_name', 'parsed from label as last resort');
  }
  {
    const cat = { purchase_weight_variant: 'P500' };
    const r = resolveVariantWeight('Pieces', 'unit_piece', { packagingsById: PKGS, retailerCatalogueEntry: cat });
    assert(r.weight === 500 && r.source === 'catalogue', 'Pieces resolves via retailer catalogue to 500gm');
  }
  {
    const cat = { purchase_weight_variant: '', purchase_weights: ['P1KG', 'P500'] };
    const r = resolveVariantWeight('Packets', 'unit_packet', { packagingsById: PKGS, retailerCatalogueEntry: cat });
    assert(r.weight === 1000 && r.source === 'catalogue', 'falls back to first purchase_weights entry');
  }
  {
    // Unit variant without catalogue -> unresolved (we never guess a size)
    const r = resolveVariantWeight('Pieces', 'unit_piece', { packagingsById: PKGS });
    assert(r.weight === null && r.source === 'unresolved', 'Pieces unresolved without catalogue entry');
  }
  {
    const r = resolveVariantWeight('', '', { packagingsById: PKGS });
    assert(r.weight === null, 'blank variant is unresolved');
  }
  {
    const r = resolveVariantWeight('Loose', '', { packagingsById: PKGS });
    assert(r.weight === null, 'pure-text label without a number is unresolved');
  }

  // ---- same weight collapses, different weight stays distinct ----
  {
    const a = resolveVariantWeight('500 gm', '', { packagingsById: PKGS });
    const b = resolveVariantWeight('500+ gm', '', { packagingsById: PKGS });
    const c = resolveVariantWeight('Pieces of 500+ gm', '', { packagingsById: PKGS });
    assert(a.weight === 500 && b.weight === 500 && c.weight === 500, 'all 500-gm spellings collapse to 500');
  }
  {
    const a = resolveVariantWeight('500 gm', '', { packagingsById: PKGS });
    const b = resolveVariantWeight('1 kg', '', { packagingsById: PKGS });
    assert(a.weight !== b.weight && a.weight === 500 && b.weight === 1000, '500gm and 1kg stay distinct');
  }
  {
    // 1 Kg and 1000 gm resolve to the same weight -> same key
    const a = resolveVariantWeight('1 kg', '', { packagingsById: PKGS });
    const b = resolveVariantWeight('1000 gm', '', { packagingsById: PKGS });
    assert(a.weight === 1000 && b.weight === 1000, '1 Kg and 1000 gm collapse to 1000');
  }

  // ---- unit parsing ----
  {
    assert(resolveVariantWeight('500+ gm', '', { packagingsById: {} }).weight === 500, '500+ gm parses');
    assert(resolveVariantWeight('Pack of 500 gm', '', { packagingsById: {} }).weight === 500, 'Pack of 500 gm parses');
    assert(resolveVariantWeight('1.5 Kg', '', { packagingsById: {} }).weight === 1500, '1.5 Kg parses to 1500');
    assert(resolveVariantWeight('500 ml', '', { packagingsById: {} }).weight === 500, '500 ml parses to 500');
    assert(resolveVariantWeight('1 l', '', { packagingsById: {} }).weight === 1000, '1 L parses to 1000');
  }

  console.log('\n*** All variantWeight scenarios passed ***');
}

run().catch(e => { console.error(e); process.exit(1); });
