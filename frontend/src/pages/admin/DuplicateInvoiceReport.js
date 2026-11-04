import React, { useState, useEffect, useCallback } from 'react';
import { Card } from '../../components/ui/card';
import { Button } from '../../components/ui/button';
import Sidebar from '../../components/Sidebar';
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
    <div className="flex h-screen bg-gray-50">
      <Sidebar />
      <div className="flex-1 overflow-y-auto">
        <div className="p-6 space-y-4" data-testid="duplicate-invoice-report-page">
          <div className="flex items-center justify-between">
            <div>
              <h1 className="text-2xl font-semibold text-[#14532D] flex items-center gap-2">
                <AlertTriangle className="text-amber-600" size={22} />
                Duplicate Invoice Report
              </h1>
              <p className="text-sm text-gray-500 mt-1">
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
              <div className="grid grid-cols-3 gap-3">
                <Card className="p-4">
                  <p className="text-xs text-gray-500 uppercase tracking-wide">Duplicate invoice numbers</p>
                  <p className="text-3xl font-bold text-amber-700" data-testid="total-duplicate-numbers">
                    {report.total_duplicate_numbers}
                  </p>
                </Card>
                <Card className="p-4">
                  <p className="text-xs text-gray-500 uppercase tracking-wide">Extra rows to remove</p>
                  <p className="text-3xl font-bold text-red-700" data-testid="total-extra-rows">
                    {report.total_extra_rows}
                  </p>
                  <p className="text-[11px] text-gray-500 mt-1">Σ (count − 1) across all groups</p>
                </Card>
                <Card className="p-4">
                  <p className="text-xs text-gray-500 uppercase tracking-wide">Generated at</p>
                  <p className="text-sm font-medium mt-1" data-testid="generated-at">
                    {report.generated_at ? new Date(report.generated_at).toLocaleString() : '—'}
                  </p>
                </Card>
              </div>

              {report.groups.length === 0 ? (
                <Card className="p-10 text-center text-green-700 bg-green-50 border-green-200">
                  No duplicate invoice numbers found. ✅
                </Card>
              ) : (
                <Card className="p-0 overflow-hidden" data-testid="duplicate-groups-table">
                  <table className="w-full text-sm">
                    <thead className="bg-gray-100 text-gray-600 text-xs uppercase tracking-wide">
                      <tr>
                        <th className="p-3 text-left">#</th>
                        <th className="p-3 text-left">Invoice Number</th>
                        <th className="p-3 text-center">Copies</th>
                        <th className="p-3 text-left">Retailer</th>
                        <th className="p-3 text-right">Total Paid Across Copies</th>
                        <th className="p-3 text-right">Total Net Payable (first)</th>
                        <th className="p-3"></th>
                      </tr>
                    </thead>
                    <tbody>
                      {report.groups.map((g, idx) => {
                        const isOpen = !!expanded[g.invoice_number];
                        const retailer = g.copies[0]?.retailer_name || '—';
                        const totalPaid = g.copies.reduce(
                          (s, c) => s + (c.paid_amount || 0) + c.payments.reduce((ps, p) => ps + (p.amount || 0), 0) * 0,
                          0,
                        );
                        // paid_amount is stored on invoice; sum unique payment ids for across-copies
                        const uniquePayIds = new Set();
                        let totalPaidPayments = 0;
                        g.copies.forEach(c => c.payments.forEach(p => {
                          if (p.id && !uniquePayIds.has(p.id)) {
                            uniquePayIds.add(p.id);
                            totalPaidPayments += p.amount || 0;
                          }
                        }));
                        return (
                          <React.Fragment key={g.invoice_number}>
                            <tr
                              className="border-t cursor-pointer hover:bg-gray-50"
                              onClick={() => toggle(g.invoice_number)}
                              data-testid={`dup-group-row-${g.invoice_number}`}
                            >
                              <td className="p-3 text-gray-500">{idx + 1}</td>
                              <td className="p-3 font-mono text-[13px] text-[#14532D]">
                                <div className="flex items-center gap-2">
                                  {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                                  {g.invoice_number}
                                </div>
                              </td>
                              <td className="p-3 text-center">
                                <span className="inline-flex items-center justify-center min-w-[28px] px-2 py-0.5 rounded-full bg-amber-100 text-amber-800 text-xs font-medium">
                                  {g.count}
                                </span>
                              </td>
                              <td className="p-3">{retailer}</td>
                              <td className="p-3 text-right">{fmtMoney(totalPaidPayments)}</td>
                              <td className="p-3 text-right">{fmtMoney(g.copies[0]?.net_payable)}</td>
                              <td className="p-3 text-right text-xs text-gray-400">
                                {isOpen ? 'Hide' : 'Details'}
                              </td>
                            </tr>
                            {isOpen && (
                              <tr className="bg-gray-50">
                                <td colSpan={7} className="p-0">
                                  <div className="p-4 space-y-3" data-testid={`dup-group-detail-${g.invoice_number}`}>
                                    {g.copies.map((c, ci) => (
                                      <div key={c.id} className="bg-white rounded border p-3 text-xs">
                                        <div className="flex items-start justify-between flex-wrap gap-2">
                                          <div>
                                            <p className="font-mono text-[11px] text-gray-500">id: {c.id}</p>
                                            <p className="font-medium text-sm mt-1">
                                              Copy #{ci + 1} • {c.retailer_name || '—'}
                                            </p>
                                            <p className="text-gray-500">
                                              invoice_date: {c.invoice_date || '—'} • created_at: {c.created_at ? new Date(c.created_at).toLocaleString() : '—'}
                                            </p>
                                          </div>
                                          <div className="text-right space-y-0.5">
                                            <p>net_payable: <span className="font-semibold">{fmtMoney(c.net_payable)}</span></p>
                                            <p>final_payable: <span className="font-semibold">{fmtMoney(c.final_payable)}</span></p>
                                            <p>paid_amount: <span className="font-semibold">{fmtMoney(c.paid_amount)}</span></p>
                                            <p className="text-gray-500">status: {c.status || '—'} • rev: {c.revision_number}</p>
                                          </div>
                                        </div>

                                        <div className="grid grid-cols-1 md:grid-cols-3 gap-3 mt-3">
                                          <div>
                                            <p className="font-medium text-gray-700 mb-1">Dispatches ({c.dispatches.length})</p>
                                            {c.dispatches.length === 0 && <p className="text-gray-400">none</p>}
                                            {c.dispatches.map((d) => (
                                              <div key={d.id} className="font-mono text-[11px] text-gray-600 break-all">
                                                {d.id} <span className="text-gray-400">
                                                  {d.invoice_id === c.id ? '← points at this id' : `inv_id=${d.invoice_id || '-'}`}
                                                </span>
                                              </div>
                                            ))}
                                          </div>

                                          <div>
                                            <p className="font-medium text-gray-700 mb-1">Payments ({c.payments.length})</p>
                                            {c.payments.length === 0 && <p className="text-gray-400">none</p>}
                                            {c.payments.map((p) => (
                                              <div key={p.id} className="font-mono text-[11px] text-gray-600 break-all">
                                                {fmtMoney(p.amount)} on {p.payment_date?.slice(0, 10) || '—'}{' '}
                                                <span className="text-gray-400">
                                                  {p.invoice_id === c.id ? '← this id' : `inv_id=${p.invoice_id || '-'}`}
                                                </span>
                                              </div>
                                            ))}
                                          </div>

                                          <div>
                                            <p className="font-medium text-gray-700 mb-1">
                                              Credit Notes (from: {c.credit_notes_created_from.length}, into: {c.credit_notes_adjusted_in.length})
                                            </p>
                                            {c.credit_notes_created_from.length === 0 && c.credit_notes_adjusted_in.length === 0 && (
                                              <p className="text-gray-400">none</p>
                                            )}
                                            {c.credit_notes_created_from.map((cn) => (
                                              <div key={cn.id} className="text-[11px] text-gray-600">
                                                <span className="font-mono">{cn.credit_note_number}</span> {fmtMoney(cn.amount)}
                                                {cn.source && <span className="text-gray-400"> · src={cn.source}</span>}
                                                {cn.revision_number != null && <span className="text-gray-400"> · rev={cn.revision_number}</span>}
                                                <span className="text-gray-400"> · {cn.status}</span>
                                              </div>
                                            ))}
                                            {c.credit_notes_adjusted_in.map((cn) => (
                                              <div key={`adj-${cn.id}`} className="text-[11px] text-blue-700">
                                                adj-in <span className="font-mono">{cn.credit_note_number}</span> {fmtMoney(cn.amount)}
                                                <span className="text-gray-400"> · {cn.status}</span>
                                              </div>
                                            ))}
                                          </div>
                                        </div>
                                      </div>
                                    ))}
                                  </div>
                                </td>
                              </tr>
                            )}
                          </React.Fragment>
                        );
                      })}
                    </tbody>
                  </table>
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
      </div>
    </div>
  );
}
