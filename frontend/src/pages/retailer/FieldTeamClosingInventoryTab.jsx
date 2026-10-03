import React, { useEffect, useState, useCallback, useRef } from 'react';
import api from '../../utils/api';
import { toast } from 'sonner';
import { Button } from '../../components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '../../components/ui/card';
import { Input } from '../../components/ui/input';
import { ClipboardList, RefreshCw, Check, Loader2, AlertCircle, Lock, Calendar } from 'lucide-react';

// Returns today's date in IST as YYYY-MM-DD. Uses Intl so it's correct
// regardless of the host system's timezone. Backend also enforces today on
// POST /record-closing so this is defense-in-depth.
const istTodayStr = () => {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Kolkata',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(new Date());
};

// Debounce ms for auto-save after the user stops typing on a product row.
const AUTOSAVE_DEBOUNCE_MS = 1000;

/**
 * Field-team "Closing Inventory" tab.
 *
 * Shows ONE row per product (variants collapsed) with Opening / Received /
 * Rejection / Closing. Each row auto-saves 1s after typing stops; a status
 * dot next to the input shows idle / saving / saved / error. Save hits
 * POST /api/field-team/retailer/{id}/record-closing with ONLY that product
 * so other products' closings on the same date are untouched.
 *
 * Historical dates (date != today): rows are read-only. The backend
 * `record-closing` endpoint rejects non-today dates for field_team role, so
 * the client just locks the UI and shows "View only" context.
 */
export const FieldTeamClosingInventoryTab = ({ retailerId, retailerName }) => {
  const today = istTodayStr();
  const [viewDate, setViewDate] = useState(today);
  const [loading, setLoading] = useState(true);
  const [products, setProducts] = useState([]);
  // local map of edited closing values keyed by product_id. Keeps raw strings
  // so a user mid-typing "6." isn't clobbered by parseFloat on every stroke.
  const [edited, setEdited] = useState({});
  // Per-row save status: 'idle' | 'saving' | 'saved' | 'error'
  const [saveStatus, setSaveStatus] = useState({});
  // Last-saved value per product so we don't re-POST on every blur.
  const lastSavedRef = useRef({});
  // Per-product debounce timers.
  const timersRef = useRef({});
  // "Saved" badge auto-fades after 2s per row.
  const savedBadgeTimersRef = useRef({});

  const isHistorical = viewDate !== today;

  const clearRowTimers = (productId) => {
    if (timersRef.current[productId]) {
      clearTimeout(timersRef.current[productId]);
      delete timersRef.current[productId];
    }
    if (savedBadgeTimersRef.current[productId]) {
      clearTimeout(savedBadgeTimersRef.current[productId]);
      delete savedBadgeTimersRef.current[productId];
    }
  };

  // Clear all timers on unmount / retailer switch / date switch.
  useEffect(() => {
    return () => {
      Object.values(timersRef.current).forEach(clearTimeout);
      Object.values(savedBadgeTimersRef.current).forEach(clearTimeout);
      timersRef.current = {};
      savedBadgeTimersRef.current = {};
    };
  }, [retailerId, viewDate]);

  const loadSummary = useCallback(async () => {
    if (!retailerId) return;
    setLoading(true);
    try {
      const res = await api.get(
        `/api/field-team/retailer/${retailerId}/closing-summary?date=${viewDate}`
      );
      const payload = res.data || {};
      const ps = payload.products || [];
      setProducts(ps);
      // Seed edited + lastSaved maps from the server's closings so the user
      // can see what was last recorded and adjust without re-typing.
      const seed = {};
      const seedSaved = {};
      ps.forEach((p) => {
        if (p.has_closing) {
          const s = String(p.closing_qty ?? '');
          seed[p.product_id] = s;
          seedSaved[p.product_id] = s;
        }
      });
      setEdited(seed);
      lastSavedRef.current = seedSaved;
      // Reset status indicators on reload.
      setSaveStatus({});
    } catch (err) {
      const msg = err?.response?.data?.detail || 'Failed to load closing summary';
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  }, [retailerId, viewDate]);

  useEffect(() => {
    loadSummary();
  }, [loadSummary]);

  // Save ONE product's closing. Returns true on success, false on failure.
  // Reads the current `edited` value directly from state via a ref-free
  // path (handleQtyChange sets state synchronously inside this handler is
  // not necessary; we just read the latest value from the updater).
  const saveOne = useCallback(
    async (product, rawValue) => {
      if (isHistorical) return;
      // Validate: allow empty string to be a no-op (user cleared the field).
      const trimmed = (rawValue ?? '').trim();
      if (trimmed === '') {
        // Nothing to persist; mark idle.
        setSaveStatus((prev) => ({ ...prev, [product.product_id]: 'idle' }));
        return;
      }
      const n = Number(trimmed);
      if (!isFinite(n) || n < 0) {
        setSaveStatus((prev) => ({ ...prev, [product.product_id]: 'error' }));
        toast.error(`${product.product_name}: enter a non-negative number`);
        return;
      }
      // Skip if value unchanged from last successful save (avoids duplicate
      // POSTs on blur-after-focus-no-change).
      if (lastSavedRef.current[product.product_id] === String(n)) {
        setSaveStatus((prev) => ({ ...prev, [product.product_id]: 'saved' }));
        return;
      }
      setSaveStatus((prev) => ({ ...prev, [product.product_id]: 'saving' }));
      try {
        await api.post(`/api/field-team/retailer/${retailerId}/record-closing`, {
          closing_date: today,
          products: [
            {
              product_id: product.product_id,
              product_name: product.product_name,
              closing_qty: n,
            },
          ],
        });
        lastSavedRef.current[product.product_id] = String(n);
        setSaveStatus((prev) => ({ ...prev, [product.product_id]: 'saved' }));
        // Fade the "saved" dot back to idle after 2s so the row looks calm.
        if (savedBadgeTimersRef.current[product.product_id]) {
          clearTimeout(savedBadgeTimersRef.current[product.product_id]);
        }
        savedBadgeTimersRef.current[product.product_id] = setTimeout(() => {
          setSaveStatus((prev) => {
            if (prev[product.product_id] !== 'saved') return prev;
            const next = { ...prev };
            delete next[product.product_id];
            return next;
          });
          delete savedBadgeTimersRef.current[product.product_id];
        }, 2000);
      } catch (err) {
        setSaveStatus((prev) => ({ ...prev, [product.product_id]: 'error' }));
        const msg = err?.response?.data?.detail || 'Save failed';
        toast.error(`${product.product_name}: ${msg}`);
      }
    },
    [retailerId, today, isHistorical]
  );

  const handleQtyChange = (product, value) => {
    if (isHistorical) return;
    const pid = product.product_id;
    setEdited((prev) => ({ ...prev, [pid]: value }));
    // Mark pending immediately so the user sees feedback while typing.
    setSaveStatus((prev) => ({ ...prev, [pid]: 'saving' }));
    // Debounce the actual save.
    if (timersRef.current[pid]) clearTimeout(timersRef.current[pid]);
    timersRef.current[pid] = setTimeout(() => {
      delete timersRef.current[pid];
      saveOne(product, value);
    }, AUTOSAVE_DEBOUNCE_MS);
  };

  const handleBlur = (product) => {
    if (isHistorical) return;
    const pid = product.product_id;
    // Flush the pending debounce immediately on blur so switching rows
    // doesn't swallow the last keystroke.
    if (timersRef.current[pid]) {
      clearTimeout(timersRef.current[pid]);
      delete timersRef.current[pid];
      saveOne(product, edited[pid]);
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

  const renderStatusDot = (pid) => {
    const s = saveStatus[pid];
    if (!s || s === 'idle') return <span className="inline-block w-4 h-4" />;
    if (s === 'saving')
      return (
        <span title="Saving..." className="inline-flex items-center">
          <Loader2 className="w-4 h-4 text-blue-500 animate-spin" />
        </span>
      );
    if (s === 'saved')
      return (
        <span title="Saved" className="inline-flex items-center">
          <Check className="w-4 h-4 text-emerald-600" />
        </span>
      );
    if (s === 'error')
      return (
        <span title="Save failed" className="inline-flex items-center">
          <AlertCircle className="w-4 h-4 text-red-600" />
        </span>
      );
    return null;
  };

  return (
    <Card data-testid="ft-closing-tab">
      <CardHeader className="border-b py-3 px-4">
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
          <CardTitle className="text-base flex items-center gap-2">
            <ClipboardList className="text-green-600" size={18} />
            Closing Inventory - {retailerName || 'Retailer'}
          </CardTitle>
          <div className="flex items-center gap-2 flex-wrap">
            <div className="flex items-center gap-1.5">
              <Calendar size={14} className="text-gray-500" />
              <Input
                type="date"
                value={viewDate}
                max={today}
                onChange={(e) => setViewDate(e.target.value || today)}
                className="h-9 text-sm w-[160px]"
                data-testid="ft-closing-date-picker"
              />
              {viewDate !== today && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setViewDate(today)}
                  className="h-9 text-xs"
                  data-testid="ft-closing-today-btn"
                >
                  Today
                </Button>
              )}
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={loadSummary}
              disabled={loading}
              data-testid="ft-closing-refresh-btn"
            >
              <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
            </Button>
          </div>
        </div>
        {isHistorical ? (
          <div className="mt-2 flex items-center gap-2 text-xs bg-amber-50 border border-amber-200 text-amber-800 rounded px-2 py-1">
            <Lock size={12} />
            Viewing <span className="font-semibold">{viewDate}</span> - read only.
            Only today's closing can be edited.
          </div>
        ) : (
          <p className="text-xs text-gray-500 mt-2">
            One line per product. Values auto-save as you type (combined closing is
            split proportionally across variants on the server). You can only edit today's closing.
          </p>
        )}
      </CardHeader>
      <CardContent className="p-0">
        {loading ? (
          <div className="flex items-center justify-center py-10 text-gray-500">
            <RefreshCw className="w-5 h-5 animate-spin mr-2" />
            Loading...
          </div>
        ) : ordered.length === 0 ? (
          <div className="text-center py-10 text-gray-500 text-sm">
            {isHistorical
              ? 'No closing records for this date.'
              : 'No products supplied in the last 30 days.'}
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
                  <th className="p-2 text-right font-medium text-green-700">
                    Closing{!isHistorical ? ' *' : ''}
                  </th>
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
                        <div className="flex items-center justify-end gap-1.5">
                          {!isHistorical && (
                            <span
                              className="w-4 h-4 inline-flex items-center justify-center"
                              data-testid={`ft-closing-status-${p.product_id}`}
                            >
                              {renderStatusDot(p.product_id)}
                            </span>
                          )}
                          {isHistorical ? (
                            <span
                              className="text-gray-800 font-medium"
                              data-testid={`ft-closing-readonly-${p.product_id}`}
                            >
                              {p.has_closing ? (p.closing_qty || 0).toFixed(2) : '-'}
                            </span>
                          ) : (
                            <Input
                              type="number"
                              step="0.01"
                              min="0"
                              placeholder="0"
                              className="h-8 w-24 text-sm text-right"
                              value={edited[p.product_id] ?? ''}
                              onChange={(e) => handleQtyChange(p, e.target.value)}
                              onBlur={() => handleBlur(p)}
                              data-testid={`ft-closing-input-${p.product_id}`}
                            />
                          )}
                        </div>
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
