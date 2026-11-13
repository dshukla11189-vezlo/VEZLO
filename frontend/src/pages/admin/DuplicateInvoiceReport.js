import React, { useState, useEffect, useCallback } from 'react';
import { Card } from '../../components/ui/card';
import { Button } from '../../components/ui/button';
import Layout from '../../components/Layout';
import api from '../../utils/api';
import { toast } from 'sonner';
import { AlertTriangle, RefreshCw, FileText, Loader2, ChevronDown, ChevronRight } from 'lucide-react';

/**
 * Admin-only READ-ONLY page that lists every `invoice_number` in
 * `retailer_invoices` appearing more than once. Clicking a row expands it and
 * shows each copy's id, retailer, dates, linked dispatches, payments and
 * credit notes.
 *
 * This page never writes to the database. It calls
 * `GET /api/admin/duplicate-invoices-report` and renders the result verbatim.
 */
export default function DuplicateInvoiceReport() {
  const [report, setReport] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [expanded, setExpanded] = useState({}); // invoice_number -> bool

  const loadReport = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.get('/api/admin/duplicate-invoices-report');
      setReport(res.data);
    } catch (e) {
      const detail = e?.response?.data?.detail;
      const msg = typeof detail === 'string' ? detail : 'Failed to load duplicate invoice report';
      setError(msg);
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadReport();
  }, [loadReport]);

  const fmtMoney = (v) => `₹${Number(v || 0).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;

  const toggle = (num) => setExpanded((prev) => ({ ...prev, [num]: !prev[num] }));

  return (
    <Layout title="Duplicate Invoice Report">
      <div className="space-y-4" data-testid="duplicate-invoice-report-page">
          <div className="flex items-center justify-between">
            <div>
              <p className="text-sm text-gray-500 flex items-center gap-2">
                <AlertTriangle className="text-amber-600 shrink-0" size={16} />
                Read-only audit of <code className="text-xs bg-gray-100 px-1 rounded">retailer_invoices.invoice_number</code> values
                appearing more than once. This page never modifies any data.
              </p>
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={loadReport}
              disabled={loading}
              data-testid="refresh-report-btn"
            >
              <RefreshCw size={14} className={`mr-2 ${loading ? 'animate-spin' : ''}`} />
              Refresh
            </Button>
          </div>

          {loading && (
            <Card className="p-10 flex flex-col items-center gap-2 text-gray-500">
              <Loader2 className="animate-spin" />
              <span>Loading duplicate invoice report...</span>
            </Card>
          )}

          {!loading && error && (
            <Card className="p-6 bg-red-50 border-red-200 text-red-700" data-testid="report-error">
              {error}
            </Card>
          )}

          {!loading && !error && report && (
            <>
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                <Card className="p-4">
                  <p className="text-xs text-gray-500 uppercase tracking-wide">Duplicate groups</p>
                  <p className="text-3xl font-bold text-amber-700" data-testid="total-duplicate-groups">
                    {report.total_duplicate_groups}
                  </p>
                  <p className="text-[11px] text-gray-500 mt-1">grouped by retailer + invoice_number</p>
                </Card>
                <Card className="p-4">
                  <p className="text-xs text-gray-500 uppercase tracking-wide">True duplicates</p>
                  <p className="text-3xl font-bold text-red-700" data-testid="total-true-duplicates">
                    {report.total_true_duplicates}
                  </p>
                  <p className="text-[11px] text-gray-500 mt-1">same dispatch across copies</p>
                </Card>
                <Card className="p-4">
                  <p className="text-xs text-gray-500 uppercase tracking-wide">Number clashes</p>
                  <p className="text-3xl font-bold text-blue-700" data-testid="total-number-clashes">
                    {report.total_number_clashes}
                  </p>
                  <p className="text-[11px] text-gray-500 mt-1">different dispatches - not true duplicates</p>
                </Card>
              </div>
              <p className="text-[11px] text-gray-400">
                Generated at{' '}
                <span data-testid="generated-at">
                  {report.generated_at ? new Date(report.generated_at).toLocaleString() : '—'}
                </span>
              </p>

              <Card className="p-0 overflow-hidden" data-testid="rapid-pairs-card">
                <div className="px-4 py-3 border-b bg-amber-50">
                  <p className="text-sm font-semibold text-amber-900" data-testid="rapid-pairs-title">
                    Same order, invoices created within 60 seconds ({(report.same_order_rapid_pairs || []).length})
                  </p>
                  <p className="text-[11px] text-amber-800">
                    Usually a double click on &quot;Create Dispatch &amp; Generate Invoice&quot;. These copies have different
                    invoice numbers, so the table below cannot catch them. Do not delete either copy by hand.
                  </p>
                </div>
                {(report.same_order_rapid_pairs || []).length === 0 ? (
                  <div className="p-4 text-sm text-green-700" data-testid="rapid-pairs-empty">None found. ✅</div>
                ) : (
                  <div className="overflow-x-auto">
                    <table className="w-full text-xs" data-testid="rapid-pairs-table">
                      <thead className="bg-gray-50 text-gray-600">
                        <tr>
                          <th className="text-left px-3 py-2">Retailer</th>
                          <th className="text-left px-3 py-2">Invoices</th>
                          <th className="text-left px-3 py-2">Invoice date</th>
                          <th className="text-right px-3 py-2">Final payable</th>
                          <th className="text-right px-3 py-2">Gap (s)</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(report.same_order_rapid_pairs || []).map((pr, idx) => (
                          <tr key={`${pr.indent_id}-${idx}`} className="border-t">
                            <td className="px-3 py-2">{pr.retailer_name || pr.retailer_id}</td>
                            <td className="px-3 py-2 font-mono">
                              {pr.invoices.map((inv) => inv.invoice_number).join('  +  ')}
                            </td>
                            <td className="px-3 py-2">{pr.invoices[0]?.invoice_date}</td>
                            <td className="px-3 py-2 text-right">
                              {pr.invoices.map((inv) => Number(inv.final_payable || 0).toFixed(2)).join(' / ')}
                            </td>
                            <td className="px-3 py-2 text-right">{pr.gap_seconds}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </Card>

              {report.groups.length === 0 ? (
                <Card className="p-10 text-center text-green-700 bg-green-50 border-green-200">
                  No duplicate invoice numbers found. ✅
                </Card>
              ) : (
                <Card className="p-0 overflow-hidden" data-testid="duplicate-groups-table">
                  {/* Horizontal scroll on narrow screens; vertical scroll keeps header
                      sticky via `max-h` + `overflow-y-auto` on the wrapper and
                      `position: sticky; top: 0` on <thead>. */}
                  <div className="overflow-x-auto overflow-y-auto max-h-[70vh]">
                    <table className="text-sm" style={{ tableLayout: 'fixed', minWidth: '1100px', width: '100%' }}>
                      <colgroup>
                        <col style={{ width: '210px' }} />{/* Invoice Number */}
                        <col style={{ width: '200px' }} />{/* Retailer */}
                        <col style={{ width: '110px' }} />{/* Invoice Date */}
                        <col style={{ width: '70px' }} />{/* Copies */}
                        <col style={{ width: '220px' }} />{/* Type */}
                        <col style={{ width: '150px' }} />{/* Total Paid */}
                        <col style={{ width: '130px' }} />{/* Net Payable (First) */}
                        <col style={{ width: '100px' }} />{/* Details */}
                      </colgroup>
                      <thead className="bg-gray-100 text-gray-600 text-[11px] uppercase tracking-wide sticky top-0 z-10 shadow-sm">
                        <tr>
                          <th className="p-3 text-left font-semibold">Invoice Number</th>
                          <th className="p-3 text-left font-semibold">Retailer</th>
                          <th className="p-3 text-left font-semibold">Invoice Date</th>
                          <th className="p-3 text-center font-semibold">Copies</th>
                          <th className="p-3 text-left font-semibold">Type</th>
                          <th className="p-3 text-right font-semibold">Total Paid<br/>Across Copies</th>
                          <th className="p-3 text-right font-semibold">Net Payable<br/>(First)</th>
                          <th className="p-3 text-center font-semibold">Details</th>
                        </tr>
                      </thead>
                      <tbody>
                        {report.groups.map((g) => {
                          const groupKey = `${g.retailer_id || 'no-ret'}__${g.invoice_number}`;
                          const isOpen = !!expanded[groupKey];
                          const retailer = g.copies[0]?.retailer_name || '—';
                          const invoiceDate = g.copies[0]?.invoice_date || '—';
                          // Total paid across copies: sum unique payment ids
                          // (payments are already filtered strictly per copy, but
                          // if any payment id somehow appears in multiple copies
                          // we don't double-count).
                          const uniquePayIds = new Set();
                          let totalPaidPayments = 0;
                          g.copies.forEach(c => c.payments.forEach(p => {
                            if (p.id && !uniquePayIds.has(p.id)) {
                              uniquePayIds.add(p.id);
                              totalPaidPayments += p.amount || 0;
                            }
                          }));
                          const isTrue = g.classification === 'true_duplicate';
                          return (
                            <React.Fragment key={groupKey}>
                              <tr
                                className="border-t cursor-pointer hover:bg-gray-50"
                                onClick={() => toggle(groupKey)}
                                data-testid={`dup-group-row-${g.invoice_number}`}
                              >
                                <td className="p-3 font-mono text-[12px] text-[#14532D] truncate" title={g.invoice_number}>
                                  {g.invoice_number}
                                </td>
                                <td className="p-3 truncate" title={retailer}>
                                  {retailer}
                                </td>
                                <td className="p-3 text-gray-700 whitespace-nowrap">
                                  {invoiceDate}
                                </td>
                                <td className="p-3 text-center">
                                  <span className="inline-flex items-center justify-center min-w-[28px] px-2 py-0.5 rounded-full bg-amber-100 text-amber-800 text-xs font-medium">
                                    {g.count}
                                  </span>
                                </td>
                                <td className="p-3">
                                  <span
                                    className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium ${
                                      isTrue
                                        ? 'bg-red-100 text-red-800'
                                        : 'bg-blue-100 text-blue-800'
                                    }`}
                                    title={`${g.distinct_dispatch_count} distinct dispatch${g.distinct_dispatch_count === 1 ? '' : 'es'}`}
                                  >
                                    {isTrue ? '● ' : '◆ '}
                                    {g.classification_label}
                                  </span>
                                  <span className="ml-1 text-[10px] text-gray-500">
                                    ({g.distinct_dispatch_count} dispatch{g.distinct_dispatch_count === 1 ? '' : 'es'})
                                  </span>
                                </td>
                                <td className="p-3 text-right tabular-nums">
                                  {fmtMoney(totalPaidPayments)}
                                </td>
                                <td className="p-3 text-right tabular-nums">
                                  {fmtMoney(g.copies[0]?.net_payable)}
                                </td>
                                <td className="p-3 text-center">
                                  <button
                                    type="button"
                                    onClick={(e) => { e.stopPropagation(); toggle(groupKey); }}
                                    className="inline-flex items-center gap-1 text-xs font-medium text-[#14532D] hover:underline"
                                    data-testid={`details-toggle-${g.invoice_number}`}
                                  >
                                    {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                                    {isOpen ? 'Hide' : 'Details'}
                                  </button>
                                </td>
                              </tr>
                              {isOpen && (
                                <tr className="bg-gray-50">
                                  <td colSpan={8} className="p-0">
                                    <div className="p-4" data-testid={`dup-group-detail-${g.invoice_number}`}>
                                      <table className="w-full text-xs" style={{ tableLayout: 'fixed' }}>
                                        <colgroup>
                                          <col style={{ width: '270px' }} />{/* Invoice ID */}
                                          <col style={{ width: '70px' }} />{/* Rev */}
                                          <col style={{ width: '170px' }} />{/* Last Revised */}
                                          <col style={{ width: '120px' }} />{/* Paid */}
                                          <col />{/* Payments + Credit Notes */}
                                        </colgroup>
                                        <thead className="bg-white text-[10px] uppercase tracking-wide text-gray-500 border-b">
                                          <tr>
                                            <th className="p-2 text-left font-semibold">Invoice ID</th>
                                            <th className="p-2 text-center font-semibold">Rev</th>
                                            <th className="p-2 text-left font-semibold">Last Revised On</th>
                                            <th className="p-2 text-right font-semibold">Paid Amount</th>
                                            <th className="p-2 text-left font-semibold">This Copy&apos;s Payments &amp; Credit Notes</th>
                                          </tr>
                                        </thead>
                                        <tbody>
                                          {g.copies.map((c) => {
                                            const lastRev = c.last_revised_on;
                                            const lastRevFmt = lastRev
                                              ? new Date(lastRev).toLocaleString(undefined, {
                                                  day: '2-digit', month: 'short', year: 'numeric',
                                                  hour: '2-digit', minute: '2-digit',
                                                })
                                              : <span className="text-gray-400 italic">never revised</span>;
                                            const cnsFrom = c.credit_notes_created_from || [];
                                            const cnsIn = c.credit_notes_adjusted_in || [];
                                            const pays = c.payments || [];
                                            return (
                                              <tr key={c.id} className="border-b last:border-b-0 bg-white align-top">
                                                <td className="p-2 font-mono text-[11px] text-gray-700 break-all" title={c.id}>
                                                  {c.id}
                                                </td>
                                                <td className="p-2 text-center">
                                                  <span className="inline-flex items-center justify-center min-w-[22px] px-1.5 py-0.5 rounded bg-gray-100 text-gray-800 text-[10px] font-medium">
                                                    {c.revision_number ?? 0}
                                                  </span>
                                                </td>
                                                <td className="p-2 text-gray-700 whitespace-nowrap text-[11px]">
                                                  {lastRevFmt}
                                                  {c.last_revised_by_name && (
                                                    <div className="text-[10px] text-gray-400 truncate" title={c.last_revised_by_name}>
                                                      by {c.last_revised_by_name}
                                                    </div>
                                                  )}
                                                </td>
                                                <td className="p-2 text-right tabular-nums">
                                                  {fmtMoney(c.paid_amount)}
                                                </td>
                                                <td className="p-2 space-y-1">
                                                  {pays.length === 0 && cnsFrom.length === 0 && cnsIn.length === 0 && (
                                                    <span className="text-gray-400">no linked payments or credit notes</span>
                                                  )}
                                                  {pays.length > 0 && (
                                                    <div>
                                                      <span className="text-[10px] uppercase tracking-wide text-gray-500 mr-2">
                                                        Payments ({pays.length}):
                                                      </span>
                                                      <div className="inline-flex flex-wrap gap-1 align-middle">
                                                        {pays.map((p) => (
                                                          <span
                                                            key={p.id}
                                                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded border bg-green-50 border-green-200 text-green-800 text-[10px] font-mono"
                                                            title={`payment id ${p.id} · paid on ${p.payment_date?.slice(0, 10) || '—'}`}
                                                          >
                                                            {fmtMoney(p.amount)}
                                                          </span>
                                                        ))}
                                                      </div>
                                                    </div>
                                                  )}
                                                  {cnsFrom.length > 0 && (
                                                    <div>
                                                      <span className="text-[10px] uppercase tracking-wide text-gray-500 mr-2">
                                                        CN created from this copy ({cnsFrom.length}):
                                                      </span>
                                                      <div className="inline-flex flex-wrap gap-1 align-middle">
                                                        {cnsFrom.map((cn) => (
                                                          <span
                                                            key={cn.id}
                                                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded border bg-amber-50 border-amber-200 text-amber-800 text-[10px] font-mono"
                                                            title={`amount ${fmtMoney(cn.amount)} · status ${cn.status || '—'} · source ${cn.source || '—'}`}
                                                          >
                                                            {cn.credit_note_number}
                                                            <span className="opacity-70">{fmtMoney(cn.amount)}</span>
                                                          </span>
                                                        ))}
                                                      </div>
                                                    </div>
                                                  )}
                                                  {cnsIn.length > 0 && (
                                                    <div>
                                                      <span className="text-[10px] uppercase tracking-wide text-gray-500 mr-2">
                                                        CN adjusted into this copy ({cnsIn.length}):
                                                      </span>
                                                      <div className="inline-flex flex-wrap gap-1 align-middle">
                                                        {cnsIn.map((cn) => (
                                                          <span
                                                            key={cn.id}
                                                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded border bg-blue-50 border-blue-200 text-blue-800 text-[10px] font-mono"
                                                            title={`amount ${fmtMoney(cn.amount)} · status ${cn.status || '—'}`}
                                                          >
                                                            {cn.credit_note_number}
                                                            <span className="opacity-70">{fmtMoney(cn.amount)}</span>
                                                          </span>
                                                        ))}
                                                      </div>
                                                    </div>
                                                  )}
                                                </td>
                                              </tr>
                                            );
                                          })}
                                        </tbody>
                                      </table>
                                    </div>
                                  </td>
                                </tr>
                              )}
                            </React.Fragment>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </Card>
              )}

              <Card className="p-4 bg-blue-50 border-blue-200 text-xs text-blue-900 flex items-start gap-2">
                <FileText size={14} className="mt-0.5 shrink-0" />
                <div>
                  This is a <strong>read-only</strong> audit view. No invoice, payment, credit note, dispatch or any other
                  record is touched by opening or refreshing this page. The equivalent CLI report is
                  at <code className="bg-white/70 px-1 rounded">backend/scripts/dry_run_duplicate_invoices.py</code>.
                </div>
              </Card>
            </>
          )}
      </div>
    </Layout>
  );
}
