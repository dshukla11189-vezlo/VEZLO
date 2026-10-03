import React, { useEffect, useState, useCallback } from 'react';
import api from '../../utils/api';
import { toast } from 'sonner';
import { Button } from '../../components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '../../components/ui/card';
import { Input } from '../../components/ui/input';
import { ClipboardList, RefreshCw, Save } from 'lucide-react';

// Returns today's date in IST as YYYY-MM-DD. Uses Intl so it's correct
// regardless of the host system's timezone (the simpler +5.5h offset trick
// is only correct when the system is already UTC). The server also enforces
// today in POST /record-closing so this is defense-in-depth.
const istTodayStr = () => {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Kolkata',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(new Date());
};

/**
 * Field-team "Closing Inventory" tab.
 * Lives inside RetailerDashboard when fieldTeamMode is true. Shows ONE row
 * per product (variants collapsed) with Opening / Received / Rejection /
 * Closing. Save POSTs the combined closing values; the backend splits them
 * back into per-variant retailer_closing_inventory records proportional to
 * inflow (opening + received). The today-only guard is enforced on the
 * server too.
 */
export const FieldTeamClosingInventoryTab = ({ retailerId, retailerName }) => {
  const today = istTodayStr();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [products, setProducts] = useState([]);
  // local map of edited closing values keyed by product_id. Keeps raw strings
  // so a user mid-typing "6." isn't clobbered by parseFloat on every stroke.
  const [edited, setEdited] = useState({});

  const loadSummary = useCallback(async () => {
    if (!retailerId) return;
    setLoading(true);
    try {
      const res = await api.get(
        `/api/field-team/retailer/${retailerId}/closing-summary?date=${today}`
      );
      const payload = res.data || {};
      setProducts(payload.products || []);
      // Seed edited map from existing closings so the user can see what was
      // last saved and adjust without re-typing from scratch.
      const seed = {};
      (payload.products || []).forEach((p) => {
        if (p.has_closing) {
          seed[p.product_id] = String(p.closing_qty ?? '');
        }
      });
      setEdited(seed);
    } catch (err) {
      const msg = err?.response?.data?.detail || 'Failed to load closing summary';
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  }, [retailerId, today]);

  useEffect(() => {
    loadSummary();
  }, [loadSummary]);

  const handleQtyChange = (productId, value) => {
    setEdited((prev) => ({ ...prev, [productId]: value }));
  };

  const handleSave = async () => {
    // Build the payload: products with a non-blank closing_qty entry.
    const payload = [];
    for (const p of products) {
      const raw = edited[p.product_id];
      if (raw === '' || raw === undefined || raw === null) continue;
      const n = parseFloat(raw);
      if (!isFinite(n) || n < 0) {
        toast.error(`${p.product_name}: enter a non-negative number`);
        return;
      }
      payload.push({
        product_id: p.product_id,
        product_name: p.product_name,
        closing_qty: n,
      });
    }
    if (payload.length === 0) {
      toast.error('Enter at least one closing quantity before saving');
      return;
    }
    setSaving(true);
    try {
      const res = await api.post(
        `/api/field-team/retailer/${retailerId}/record-closing`,
        { closing_date: today, products: payload }
      );
      const data = res.data || {};
      toast.success(
        `Saved ${data.products_saved || 0} products (${data.variant_rows_written || 0} variant rows)`
      );
      // Reload so edits reflect the server's actual split + rounding.
      await loadSummary();
    } catch (err) {
      const msg = err?.response?.data?.detail || 'Save failed';
      toast.error(msg);
    } finally {
      setSaving(false);
    }
  };

  // Keep active products first (those with opening/received/rejection activity),
  // then alphabetical for the rest.
  const activeProducts = products.filter(
    (p) => (p.opening_qty || 0) > 0 || (p.received_qty || 0) > 0 || (p.rejection_qty || 0) > 0
  );
  const inactiveProducts = products.filter(
    (p) => !((p.opening_qty || 0) > 0 || (p.received_qty || 0) > 0 || (p.rejection_qty || 0) > 0)
  );
  const ordered = [...activeProducts, ...inactiveProducts];

  return (
    <Card data-testid="ft-closing-tab">
      <CardHeader className="border-b py-3 px-4">
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
          <CardTitle className="text-base flex items-center gap-2">
            <ClipboardList className="text-green-600" size={18} />
            Closing Inventory - {retailerName || 'Retailer'} ({today})
          </CardTitle>
          <div className="flex items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={loadSummary}
              disabled={loading || saving}
              data-testid="ft-closing-refresh-btn"
            >
              <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
            </Button>
            <Button
              onClick={handleSave}
              disabled={loading || saving}
              className="bg-green-600 hover:bg-green-700 h-9 text-sm px-4"
              data-testid="ft-closing-save-btn"
            >
              <Save size={14} className="mr-1.5" />
              {saving ? 'Saving...' : "Save Today's Closing"}
            </Button>
          </div>
        </div>
        <p className="text-xs text-gray-500 mt-2">
          One line per product. If a product has multiple pack sizes, the combined closing
          here is split back across variants proportionally to inflow (opening + received).
          You can only edit today's closing.
        </p>
      </CardHeader>
      <CardContent className="p-0">
        {loading ? (
          <div className="flex items-center justify-center py-10 text-gray-500">
            <RefreshCw className="w-5 h-5 animate-spin mr-2" />
            Loading...
          </div>
        ) : ordered.length === 0 ? (
          <div className="text-center py-10 text-gray-500 text-sm">
            No products supplied in the last 30 days.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm" data-testid="ft-closing-table">
              <thead className="bg-gray-50 border-b">
                <tr>
                  <th className="p-2 text-left font-medium text-gray-600 w-6">#</th>
                  <th className="p-2 text-left font-medium text-gray-600">Product</th>
                  <th className="p-2 text-right font-medium text-gray-600">Opening</th>
                  <th className="p-2 text-right font-medium text-gray-600">Received</th>
                  <th className="p-2 text-right font-medium text-gray-600">Rejection</th>
                  <th className="p-2 text-right font-medium text-green-700">Closing *</th>
                </tr>
              </thead>
              <tbody>
                {ordered.map((p, idx) => {
                  const hasActivity =
                    (p.opening_qty || 0) > 0 ||
                    (p.received_qty || 0) > 0 ||
                    (p.rejection_qty || 0) > 0;
                  return (
                    <tr
                      key={p.product_id}
                      className={`border-b ${hasActivity ? '' : 'opacity-60'}`}
                      data-testid={`ft-closing-row-${p.product_id}`}
                    >
                      <td className="p-2 text-gray-500">{idx + 1}</td>
                      <td className="p-2 font-medium text-gray-800">
                        {p.product_name}
                        {p.variants?.length > 1 && (
                          <span className="ml-2 text-[10px] text-gray-400">
                            ({p.variants.length} packs combined)
                          </span>
                        )}
                      </td>
                      <td className="p-2 text-right text-gray-700">
                        {(p.opening_qty || 0).toFixed(2)}
                      </td>
                      <td className="p-2 text-right text-gray-700">
                        {(p.received_qty || 0).toFixed(2)}
                      </td>
                      <td className="p-2 text-right text-red-600">
                        {(p.rejection_qty || 0).toFixed(2)}
                      </td>
                      <td className="p-2 text-right">
                        <Input
                          type="number"
                          step="0.01"
                          min="0"
                          placeholder="0"
                          className="h-8 w-24 text-sm text-right ml-auto"
                          value={edited[p.product_id] ?? ''}
                          onChange={(e) => handleQtyChange(p.product_id, e.target.value)}
                          data-testid={`ft-closing-input-${p.product_id}`}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </CardContent>
    </Card>
  );
};

export default FieldTeamClosingInventoryTab;
