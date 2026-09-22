/**
 * Dispatch Planning tab (Admin > Retailer Orders > Daily Requirement).
 * Staff plans the day's dispatch: sets a target total qty per product,
 * then tweaks per-retailer allocation, variant and MRP. Surplus/deficit
 * shows in green/red so nothing gets lost between the indent total and
 * what's actually going to be dispatched.
 *
 * Data source: GET /api/dispatch-plans?date=... (aggregates indents +
 * overlays saved plan). Persist via POST /api/dispatch-plans/save.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import { ChevronDown, ChevronRight, RefreshCw, Save, Search, Truck } from 'lucide-react';
import { Button } from './ui/button';
import api from '../utils/api';

const categoryOrder = { Vegetables: 1, Leafy: 2, Fruits: 3, Exotic: 4, Sprouts: 5, Other: 99 };
const categoryPill = {
  Vegetables: 'bg-emerald-50 text-emerald-700 border-emerald-200',
  Leafy: 'bg-lime-50 text-lime-700 border-lime-200',
  Fruits: 'bg-orange-50 text-orange-700 border-orange-200',
  Exotic: 'bg-fuchsia-50 text-fuchsia-700 border-fuchsia-200',
  Sprouts: 'bg-amber-50 text-amber-700 border-amber-200',
  Other: 'bg-gray-50 text-gray-700 border-gray-200',
};

export default function DispatchPlanning({ dailyReqDate }) {
  const [products, setProducts] = useState([]);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [expanded, setExpanded] = useState({});
  const [dirty, setDirty] = useState(false);
  const [search, setSearch] = useState('');

  const load = useCallback(async () => {
    if (!dailyReqDate) return;
    setLoading(true);
    try {
      const res = await api.get(`/api/dispatch-plans?date=${dailyReqDate}`);
      setProducts(res.data?.products || []);
      setDirty(false);
      // Auto-expand all rows so staff can see the full breakdown by default
      const openAll = {};
      (res.data?.products || []).forEach(p => { openAll[p.product_id] = true; });
      setExpanded(openAll);
    } catch (e) {
      toast.error(e.response?.data?.detail || 'Failed to load dispatch plan');
    } finally {
      setLoading(false);
    }
  }, [dailyReqDate]);

  useEffect(() => { load(); }, [load]);

  // -------- Editing helpers --------

  const updatePlannedTotal = (pid, val) => {
    setProducts(prev => prev.map(p => {
      if (p.product_id !== pid) return p;
      const planned = parseFloat(val) || 0;
      const allocSum = (p.retailers || []).reduce((s, r) => s + (Number(r.planned_qty) || 0), 0);
      return { ...p, planned_total_qty: planned, surplus_deficit: +(planned - allocSum).toFixed(3) };
    }));
    setDirty(true);
  };

  const updateRetailerField = (pid, rid, field, val) => {
    setProducts(prev => prev.map(p => {
      if (p.product_id !== pid) return p;
      const newRetailers = (p.retailers || []).map(r => {
        if (r.retailer_id !== rid) return r;
        const parsed = field === 'variant' ? val : (parseFloat(val) || 0);
        return { ...r, [field]: parsed };
      });
      const allocSum = newRetailers.reduce((s, r) => s + (Number(r.planned_qty) || 0), 0);
      const variantCounts = {};
      newRetailers.forEach(r => {
        const key = r.variant || '-';
        variantCounts[key] = (variantCounts[key] || 0) + (Number(r.planned_qty) || 0);
      });
      const mix = Object.entries(variantCounts)
        .sort((a, b) => b[1] - a[1])
        .map(([v, c]) => `${v} x ${Number.isInteger(c) ? c : (+c.toFixed(2))}`)
        .join(', ');
      return {
        ...p,
        retailers: newRetailers,
        variant_mix: mix,
        surplus_deficit: +(Number(p.planned_total_qty || 0) - allocSum).toFixed(3),
      };
    }));
    setDirty(true);
  };

  // -------- Save --------

  const save = async () => {
    setSaving(true);
    try {
      const payload = {
        date: dailyReqDate,
        products: products.map(p => ({
          product_id: p.product_id,
          product_name: p.product_name,
          category: p.category,
          unit: p.unit,
          planned_total_qty: Number(p.planned_total_qty || 0),
          retailers: (p.retailers || []).map(r => ({
            retailer_id: r.retailer_id,
            retailer_name: r.retailer_name,
            indent_qty: Number(r.indent_qty || 0),
            planned_qty: Number(r.planned_qty || 0),
            variant: r.variant || '',
            variant_id: r.variant_id || '',
            mrp: Number(r.mrp || 0),
          })),
        })),
      };
      const res = await api.post('/api/dispatch-plans/save', payload);
      toast.success(`Saved ${res.data?.saved || 0} product plans`);
      setDirty(false);
    } catch (e) {
      toast.error(e.response?.data?.detail || 'Failed to save dispatch plan');
    } finally {
      setSaving(false);
    }
  };

  // -------- Filter + group --------

  const grouped = useMemo(() => {
    const q = search.trim().toLowerCase();
    const rows = q ? products.filter(p => (p.product_name || '').toLowerCase().includes(q)) : products;
    const g = {};
    rows.forEach(p => {
      const cat = p.category || 'Other';
      if (!g[cat]) g[cat] = [];
      g[cat].push(p);
    });
    const sorted = Object.keys(g).sort((a, b) => (categoryOrder[a] || 99) - (categoryOrder[b] || 99));
    return { groups: g, sortedCategories: sorted, total: rows.length };
  }, [products, search]);

  const toggleExpand = (pid) => setExpanded(prev => ({ ...prev, [pid]: !prev[pid] }));

  if (!dailyReqDate) {
    return (
      <div className="text-center py-12 text-gray-500">
        <Truck size={48} className="mx-auto mb-4 opacity-30" />
        <p>Select a date to plan dispatches.</p>
      </div>
    );
  }

  return (
    <div data-testid="dispatch-planning-tab" className="space-y-3">
      {/* Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b">
        <div className="flex items-center gap-2">
          <div className="relative">
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search product..."
              data-testid="dispatch-planning-search"
              className="h-8 pl-7 pr-6 text-xs border rounded-md focus:outline-none focus:ring-1 focus:ring-emerald-500 w-56"
            />
            <Search size={12} className="absolute left-2 top-1/2 -translate-y-1/2 text-gray-400" />
            {search && (
              <button
                type="button"
                onClick={() => setSearch('')}
                className="absolute right-1 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-600 text-xs px-1"
                title="Clear"
              >×</button>
            )}
          </div>
          <span className="text-xs text-gray-500">{grouped.total} products for {dailyReqDate}</span>
        </div>
        <div className="flex items-center gap-2">
          <Button size="sm" variant="outline" onClick={load} disabled={loading} data-testid="dispatch-planning-refresh">
            <RefreshCw size={12} className={`mr-1 ${loading ? 'animate-spin' : ''}`} /> Refresh
          </Button>
          <Button
            size="sm"
            onClick={save}
            disabled={saving || !dirty}
            className="bg-[#14532D] hover:bg-[#0f3f22]"
            data-testid="dispatch-planning-save"
          >
            <Save size={12} className="mr-1" /> {saving ? 'Saving...' : dirty ? 'Save Changes' : 'Saved'}
          </Button>
        </div>
      </div>

      {loading ? (
        <div className="flex items-center justify-center h-40">
          <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-[#14532D]" />
        </div>
      ) : products.length === 0 ? (
        <div className="text-center py-12 text-gray-500">
          <Truck size={48} className="mx-auto mb-4 opacity-30" />
          <p>No indents found for {dailyReqDate}. Create indents first.</p>
        </div>
      ) : (
        <div className="space-y-4">
          {grouped.sortedCategories.map(cat => {
            const items = grouped.groups[cat];
            return (
              <div key={cat} className="border rounded-lg overflow-hidden">
                <div className={`px-3 py-2 text-xs font-semibold border-b ${categoryPill[cat] || categoryPill.Other}`}>
                  {cat} <span className="opacity-70 ml-1">({items.length})</span>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead className="bg-gray-50 text-xs text-gray-600">
                      <tr>
                        <th className="p-2 text-left w-10">#</th>
                        <th className="p-2 text-left w-8"></th>
                        <th className="p-2 text-left">Product Name</th>
                        <th className="p-2 text-left">Variant Mix</th>
                        <th className="p-2 text-center w-24">Indent Total</th>
                        <th className="p-2 text-center w-28">Planned Qty</th>
                        <th className="p-2 text-center w-32">Surplus / Deficit</th>
                      </tr>
                    </thead>
                    <tbody>
                      {items.map((p, idx) => {
                        const sd = Number(p.surplus_deficit || 0);
                        const sdColor = sd > 0.001
                          ? 'bg-emerald-100 text-emerald-700 border border-emerald-300'
                          : sd < -0.001
                            ? 'bg-red-100 text-red-700 border border-red-300'
                            : 'bg-gray-100 text-gray-600 border border-gray-200';
                        const sdLabel = sd > 0.001
                          ? `+${sd.toFixed(2)} surplus`
                          : sd < -0.001
                            ? `${sd.toFixed(2)} deficit`
                            : 'Balanced';
                        const isOpen = !!expanded[p.product_id];
                        return (
                          <React.Fragment key={p.product_id}>
                            <tr
                              className="border-b hover:bg-gray-50 cursor-pointer"
                              onClick={() => toggleExpand(p.product_id)}
                              data-testid={`dispatch-planning-row-${p.product_id}`}
                            >
                              <td className="p-2 text-xs text-gray-500">{idx + 1}</td>
                              <td className="p-2">
                                {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                              </td>
                              <td className="p-2 font-medium">{p.product_name}</td>
                              <td className="p-2 text-xs text-gray-600">{p.variant_mix || '-'}</td>
                              <td className="p-2 text-center font-semibold">{p.indent_total_qty}</td>
                              <td className="p-2 text-center" onClick={e => e.stopPropagation()}>
                                <input
                                  type="number"
                                  step="0.1"
                                  min="0"
                                  value={p.planned_total_qty}
                                  onChange={(e) => updatePlannedTotal(p.product_id, e.target.value)}
                                  className="w-20 h-8 px-1 text-center border rounded text-sm focus:outline-none focus:ring-1 focus:ring-emerald-500"
                                  data-testid={`planned-total-${p.product_id}`}
                                />
                              </td>
                              <td className="p-2 text-center">
                                <span className={`inline-block px-2 py-0.5 rounded text-[11px] font-medium ${sdColor}`}>
                                  {sdLabel}
                                </span>
                              </td>
                            </tr>
                            {isOpen && (
                              <tr className="bg-blue-50/40">
                                <td colSpan={7} className="p-0">
                                  <table className="w-full text-xs">
                                    <thead className="bg-blue-50 text-blue-700">
                                      <tr>
                                        <th className="p-2 text-left w-8"></th>
                                        <th className="p-2 text-left">Retailer</th>
                                        <th className="p-2 text-center w-24">Indent Qty</th>
                                        <th className="p-2 text-center w-28">Planned Qty</th>
                                        <th className="p-2 text-left w-40">Variant</th>
                                        <th className="p-2 text-center w-24">MRP (₹)</th>
                                      </tr>
                                    </thead>
                                    <tbody>
                                      {(p.retailers || []).map((r, ridx) => (
                                        <tr key={r.retailer_id} className="border-t border-blue-100">
                                          <td className="p-2 text-gray-400 pl-6">{ridx + 1}</td>
                                          <td className="p-2 pl-2">{r.retailer_name}</td>
                                          <td className="p-2 text-center text-gray-700">{r.indent_qty}</td>
                                          <td className="p-2 text-center">
                                            <input
                                              type="number"
                                              step="0.1"
                                              min="0"
                                              value={r.planned_qty}
                                              onChange={(e) => updateRetailerField(p.product_id, r.retailer_id, 'planned_qty', e.target.value)}
                                              className="w-20 h-7 px-1 text-center border rounded text-xs focus:outline-none focus:ring-1 focus:ring-emerald-500"
                                              data-testid={`retailer-planned-${p.product_id}-${r.retailer_id}`}
                                            />
                                          </td>
                                          <td className="p-2">
                                            <input
                                              type="text"
                                              value={r.variant || ''}
                                              onChange={(e) => updateRetailerField(p.product_id, r.retailer_id, 'variant', e.target.value)}
                                              placeholder="e.g. 500g"
                                              className="w-full h-7 px-2 border rounded text-xs focus:outline-none focus:ring-1 focus:ring-emerald-500"
                                              data-testid={`retailer-variant-${p.product_id}-${r.retailer_id}`}
                                            />
                                          </td>
                                          <td className="p-2 text-center">
                                            <input
                                              type="number"
                                              step="0.5"
                                              min="0"
                                              value={r.mrp}
                                              onChange={(e) => updateRetailerField(p.product_id, r.retailer_id, 'mrp', e.target.value)}
                                              className="w-20 h-7 px-1 text-center border rounded text-xs focus:outline-none focus:ring-1 focus:ring-emerald-500"
                                              data-testid={`retailer-mrp-${p.product_id}-${r.retailer_id}`}
                                            />
                                          </td>
                                        </tr>
                                      ))}
                                    </tbody>
                                  </table>
                                </td>
                              </tr>
                            )}
                          </React.Fragment>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
