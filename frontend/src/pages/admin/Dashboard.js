import React, { useEffect, useState, useCallback, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import Layout from '../../components/Layout';
import api from '../../utils/api';
import { Card, CardContent, CardHeader, CardTitle } from '../../components/ui/card';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { toast } from 'sonner';
import { 
  TrendingUp, TrendingDown, DollarSign, ShoppingCart, Package, Trash2, 
  Receipt, Calculator, Users, RefreshCw, Calendar, ArrowUp, ArrowDown,
  BarChart3, PieChart, ChevronDown, ChevronRight, Truck, Clock, Zap, Languages, X, Download, FileSpreadsheet, Building2, Store, ShoppingBag, Check, Eye, Database
} from 'lucide-react';
import { BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, Legend, LineChart, Line, PieChart as RePieChart, Pie, Cell } from 'recharts';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '../../components/ui/select';
import { Checkbox } from '../../components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '../../components/ui/dialog';
import * as XLSX from 'xlsx';
import {
  buildAliasResolver,
  buildRejectionMaps,
  convertRejectionToPurchase,
  sumLineItems,
  computeProductMetrics,
  formatInt,
  formatPct,
} from '../../utils/productPnl';

const COLORS = ['#14532D', '#D97706', '#3B82F6', '#8B5CF6', '#EF4444', '#10B981', '#F59E0B', '#6366F1'];

// Helper function to convert rejection from MRP basis to COGS (Purchase Price) basis
// Formula: rejection_at_cogs = rejection_at_mrp × (purchase / sales)
const convertRejectionToCOGS = (rejectionAtMRP, sales, purchase) => {
  if (!rejectionAtMRP || rejectionAtMRP === 0) return 0;
  if (!sales || sales === 0) return rejectionAtMRP; // Fallback to MRP if no sales data
  const cogsRatio = purchase / sales;
  return rejectionAtMRP * cogsRatio;
};

// Helper function to calculate number of days between two dates (inclusive)
const calculateDaysBetween = (fromDate, toDate) => {
  const from = new Date(fromDate);
  const to = new Date(toDate);
  const diffTime = Math.abs(to - from);
  const diffDays = Math.ceil(diffTime / (1000 * 60 * 60 * 24)) + 1; // +1 for inclusive
  return diffDays;
};

// Color-code inline percentages on P&L breakdown table.
// Uses Tailwind classes so no config change is needed.
const wastagePctClass = (pct) => {
  // <=5% dark green, <=10% light green, <=20% orange, >20% red
  if (pct <= 5) return 'text-green-700';
  if (pct <= 10) return 'text-green-500';
  if (pct <= 20) return 'text-orange-500';
  return 'text-red-600';
};
const purchasePctClass = (pct) => {
  // <=40% dark green, <=60% orange, >60% red
  if (pct <= 40) return 'text-green-700';
  if (pct <= 60) return 'text-orange-500';
  return 'text-red-600';
};

export default function AdminDashboard() {
  const { t } = useTranslation();
  const [pnlData, setPnlData] = useState(null);
  const [todaySummary, setTodaySummary] = useState(null);
  const [loading, setLoading] = useState(true);
  const [qcReceivables, setQcReceivables] = useState({ total: 0, received: 0, pending: 0 });
  const [retailReceivables, setRetailReceivables] = useState({ total: 0, received: 0, pending: 0 });
  // Store rejection data by date and retailer_id for exact customer-level rejection
  const [rejectionByDateRetailer, setRejectionByDateRetailer] = useState({});
  
  // Initialize dates from localStorage or default to current month
  const [dateFrom, setDateFrom] = useState(() => {
    const saved = localStorage.getItem('dashboard_dateFrom');
    if (saved) return saved;
    const d = new Date();
    d.setDate(1); // First day of current month
    return d.toISOString().split('T')[0];
  });
  const [dateTo, setDateTo] = useState(() => {
    const saved = localStorage.getItem('dashboard_dateTo');
    if (saved) return saved;
    return new Date().toISOString().split('T')[0];
  });
  const [activeTab, setActiveTab] = useState(() => {
    const saved = localStorage.getItem('dashboard_activeTab');
    return saved || 'overview';
  });
  const [populatingHindi, setPopulatingHindi] = useState(false);
  const [populatingMarathi, setPopulatingMarathi] = useState(false);
  const [populatingReferrals, setPopulatingReferrals] = useState(false);
  const [exportingExcel, setExportingExcel] = useState(false);
  const [runningCogsBackfill, setRunningCogsBackfill] = useState(false);
  const [cogsBackfillProgress, setCogsBackfillProgress] = useState('');
  
  // Customer Vertical View State
  const [selectedVertical, setSelectedVertical] = useState(null); // 'qc' or 'retail' or null
  const [selectedRetailers, setSelectedRetailers] = useState([]); // For multi-select comparison
  const [showVerticalModal, setShowVerticalModal] = useState(false);
  
  // Variable Expense Breakdown Modal State
  const [showVarExpModal, setShowVarExpModal] = useState(false);
  const [varExpVertical, setVarExpVertical] = useState(null); // 'qc' or 'retail'
  
  // COGS Tab State
  const [cogsSnapshotDate, setCogsSnapshotDate] = useState(new Date().toISOString().split('T')[0]);
  const [cogsSnapshot, setCogsSnapshot] = useState(null);
  const [cogsLoading, setCogsLoading] = useState(false);
  const [cogsSearch, setCogsSearch] = useState('');
  const [cogsSortField, setCogsSortField] = useState('product_name');
  const [cogsSortAsc, setCogsSortAsc] = useState(true);
  const [cogsSubTab, setCogsSubTab] = useState('all'); // 'all' | 'qc' | 'retail'
  const [cogsExportFromDate, setCogsExportFromDate] = useState('');
  const [cogsExportToDate, setCogsExportToDate] = useState('');
  const [cogsExporting, setCogsExporting] = useState(false);
  
  // ------------------------------------------------------------------
  // Header Cashflow box (next to Cash Burn).
  // Uses the /api/cashflow/actual endpoint - bank-hit based inflows and
  // outflows, NOT the accrual-based P&L number.
  // Own date range: quick presets Yesterday / Last 7 / Last 30 days.
  // When the user changes the main P&L date range below, this box mirrors
  // it (cashflowPreset switches to 'custom').
  // ------------------------------------------------------------------
  const getISODate = (d) => d.toISOString().split('T')[0];
  const [cashflowPreset, setCashflowPreset] = useState('yesterday'); // 'today' | 'yesterday' | 'last7' | 'last30' | 'custom'
  const [cashflowData, setCashflowData] = useState(null);
  const [cashflowLoading, setCashflowLoading] = useState(false);
  const cashflowRange = useMemo(() => {
    const today = new Date();
    const y = new Date(today);
    y.setDate(today.getDate() - 1);
    if (cashflowPreset === 'today') {
      return { from: getISODate(today), to: getISODate(today), label: 'Today' };
    }
    if (cashflowPreset === 'yesterday') {
      return { from: getISODate(y), to: getISODate(y), label: 'Yesterday' };
    }
    if (cashflowPreset === 'last7') {
      const start = new Date(today);
      start.setDate(today.getDate() - 6);
      return { from: getISODate(start), to: getISODate(today), label: 'Last 7 Days' };
    }
    if (cashflowPreset === 'last30') {
      const start = new Date(today);
      start.setDate(today.getDate() - 29);
      return { from: getISODate(start), to: getISODate(today), label: 'Last 30 Days' };
    }
    // 'custom' - mirror the P&L filter dates below.
    return { from: dateFrom, to: dateTo, label: 'Selected Range' };
  }, [cashflowPreset, dateFrom, dateTo]);

  useEffect(() => {
    let cancelled = false;
    async function fetchCashflow() {
      setCashflowLoading(true);
      try {
        const res = await api.get('/api/cashflow/actual', {
          params: { from_date: cashflowRange.from, to_date: cashflowRange.to },
        });
        if (!cancelled) setCashflowData(res.data);
      } catch (err) {
        if (!cancelled) setCashflowData(null);
      } finally {
        if (!cancelled) setCashflowLoading(false);
      }
    }
    fetchCashflow();
    return () => { cancelled = true; };
  }, [cashflowRange.from, cashflowRange.to]);
  
  // Persist filters to localStorage
  useEffect(() => {
    localStorage.setItem('dashboard_dateFrom', dateFrom);
  }, [dateFrom]);
  
  useEffect(() => {
    localStorage.setItem('dashboard_dateTo', dateTo);
  }, [dateTo]);
  
  useEffect(() => {
    localStorage.setItem('dashboard_activeTab', activeTab);
  }, [activeTab]);
  
  // Calculate number of days and daily average profit
  const daysInRange = useMemo(() => calculateDaysBetween(dateFrom, dateTo), [dateFrom, dateTo]);
  
  const dailyAvgProfit = useMemo(() => {
    if (!pnlData?.summary?.net_profit || daysInRange === 0) return { total: 0, qc: 0, retail: 0 };
    return {
      total: pnlData.summary.net_profit / daysInRange,
      qc: (pnlData.vertical_bifurcation?.qc?.net_profit || 0) / daysInRange,
      retail: (pnlData.vertical_bifurcation?.retail?.net_profit || 0) / daysInRange
    };
  }, [pnlData, daysInRange]);

  // Function to export P&L to Excel
  const exportPnlToExcel = async () => {
    setExportingExcel(true);
    try {
      const response = await api.get(`/api/reports/pnl/export-excel?from_date=${dateFrom}&to_date=${dateTo}`, {
        responseType: 'blob'
      });
      
      // Create download link
      const url = window.URL.createObjectURL(new Blob([response.data]));
      const link = document.createElement('a');
      link.href = url;
      link.setAttribute('download', `PnL_Report_${dateFrom}_to_${dateTo}.xlsx`);
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
      
      toast.success('P&L Report exported successfully!');
    } catch (error) {
      console.error('Error exporting P&L:', error);
      toast.error('Failed to export P&L report');
    } finally {
      setExportingExcel(false);
    }
  };
  
  // Function to populate Hindi product names
  const populateHindiNames = async () => {
    setPopulatingHindi(true);
    try {
      const response = await api.post('/api/admin/populate-hindi-names');
      if (response.data.success) {
        toast.success(`Hindi names updated for ${response.data.updated_count} products!`);
      } else {
        toast.error('Failed to update Hindi names');
      }
    } catch (error) {
      console.error('Error populating Hindi names:', error);
      toast.error('Error updating Hindi names: ' + (error.response?.data?.detail || error.message));
    } finally {
      setPopulatingHindi(false);
    }
  };
  
  // Function to populate Marathi product names
  const populateMarathiNames = async () => {
    setPopulatingMarathi(true);
    try {
      const response = await api.post('/api/admin/populate-marathi-names');
      if (response.data.success) {
        toast.success(`Marathi names updated for ${response.data.updated_count} products!`);
      } else {
        toast.error('Failed to update Marathi names');
      }
    } catch (error) {
      console.error('Error populating Marathi names:', error);
      toast.error('Error updating Marathi names: ' + (error.response?.data?.detail || error.message));
    } finally {
      setPopulatingMarathi(false);
    }
  };
  
  // Function to populate referral codes for retailers
  const populateReferralCodes = async () => {
    setPopulatingReferrals(true);
    try {
      const response = await api.post('/api/admin/populate-referral-codes');
      if (response.data.success) {
        toast.success(`Referral codes generated for ${response.data.updated_count} retailers!`);
      } else {
        toast.error('Failed to generate referral codes');
      }
    } catch (error) {
      console.error('Error populating referral codes:', error);
      toast.error('Error generating referral codes: ' + (error.response?.data?.detail || error.message));
    } finally {
      setPopulatingReferrals(false);
    }
  };

  // Run Daily COGS Backfill using background jobs with polling
  const runCogsBackfill = async () => {
    if (!window.confirm('This will recalculate Daily COGS data and dispatch quantities from April 2026 onwards. This may take a few minutes. Continue?')) {
      return;
    }
    
    setRunningCogsBackfill(true);
    setCogsBackfillProgress('Starting background jobs...');
    
    // Helper function to poll job status
    const pollJobStatus = async (jobId, jobName) => {
      let attempts = 0;
      const maxAttempts = 300; // 5 minutes max (1 second intervals)
      
      while (attempts < maxAttempts) {
        try {
          const response = await api.get(`/api/jobs/status/${jobId}`);
          const job = response.data;
          
          setCogsBackfillProgress(`${jobName}: ${job.progress_message} (${job.progress}%)`);
          
          if (job.status === 'completed') {
            return { success: true, result: job.result };
          } else if (job.status === 'failed') {
            return { success: false, error: job.error };
          }
          
          // Wait 1 second before polling again
          await new Promise(resolve => setTimeout(resolve, 1000));
          attempts++;
        } catch (error) {
          console.error('Poll error:', error);
          attempts++;
          await new Promise(resolve => setTimeout(resolve, 2000));
        }
      }
      
      return { success: false, error: 'Job timed out' };
    };
    
    try {
      // Step 1: Start recompute dispatches job
      setCogsBackfillProgress('Starting: Recomputing historical stock data...');
      
      let recomputeJobId;
      try {
        const recomputeResponse = await api.post('/api/jobs/recompute-dispatches?from_date=2026-04-01&to_date=2026-06-30');
        recomputeJobId = recomputeResponse.data.job_id;
        console.log('Recompute job started:', recomputeJobId);
      } catch (error) {
        console.error('Failed to start recompute job:', error);
        toast.error('Failed to start recompute job. Please try again.');
        setCogsBackfillProgress('Failed to start recompute job');
        return;
      }
      
      // Poll recompute job
      const recomputeResult = await pollJobStatus(recomputeJobId, 'Recomputing stock data');
      if (!recomputeResult.success) {
        toast.error(`Recompute failed: ${recomputeResult.error}`);
        setCogsBackfillProgress(`Failed: ${recomputeResult.error}`);
        return;
      }
      
      console.log('Recompute completed:', recomputeResult.result);
      
      // Small delay between jobs
      await new Promise(resolve => setTimeout(resolve, 500));
      
      // Step 2: Start COGS backfill job
      setCogsBackfillProgress('Starting: COGS backfill...');
      
      let cogsJobId;
      try {
        const cogsResponse = await api.post('/api/jobs/cogs-backfill?from_date=2026-03-18&to_date=2026-06-30');
        cogsJobId = cogsResponse.data.job_id;
        console.log('COGS backfill job started:', cogsJobId);
      } catch (error) {
        console.error('Failed to start COGS job:', error);
        toast.error('Failed to start COGS backfill job. Please try again.');
        setCogsBackfillProgress('Failed to start COGS job');
        return;
      }
      
      // Poll COGS job
      const cogsResult = await pollJobStatus(cogsJobId, 'COGS Backfill');
      if (!cogsResult.success) {
        toast.error(`COGS backfill failed: ${cogsResult.error}`);
        setCogsBackfillProgress(`Failed: ${cogsResult.error}`);
        return;
      }
      
      console.log('COGS backfill completed:', cogsResult.result);
      
      setCogsBackfillProgress('Complete!');
      toast.success(`Daily COGS data fixed! Processed ${cogsResult.result?.dates_processed || 'all'} dates.`);
      
      // Refresh the P&L data
      loadPnlData();
    } catch (error) {
      console.error('Error running COGS fix:', error);
      toast.error('Error during COGS fix: ' + (error.response?.data?.detail || error.message));
      setCogsBackfillProgress('Failed');
    } finally {
      setTimeout(() => {
        setRunningCogsBackfill(false);
        setCogsBackfillProgress('');
      }, 2000);
    }
  };
  
  // Fetch COGS Snapshot data
  const fetchCogsSnapshot = useCallback(async (date) => {
    setCogsLoading(true);
    try {
      const response = await api.get(`/api/cogs/snapshot?date=${date}`);
      setCogsSnapshot(response.data);
    } catch (error) {
      console.error('Error fetching COGS snapshot:', error);
      toast.error('Failed to load COGS data');
      setCogsSnapshot(null);
    } finally {
      setCogsLoading(false);
    }
  }, []);
  
  // Load COGS snapshot when date changes or tab becomes active
  useEffect(() => {
    if (activeTab === 'cogs' && cogsSnapshotDate) {
      fetchCogsSnapshot(cogsSnapshotDate);
    }
  }, [activeTab, cogsSnapshotDate, fetchCogsSnapshot]);
  
  // Filtered and sorted COGS products
  const filteredCogsProducts = useMemo(() => {
    if (!cogsSnapshot?.products) return [];

    // Step 1: filter "sold today" by sub-tab
    //   QC   = qc_sp_date === snapshotDate   (GRN-based, unchanged)
    //   Retail = retail_invoice_date === snapshotDate  (NEW invoice-based)
    //   All  = QC-sold OR Retail-sold on that date
    let filtered = cogsSnapshot.products.filter(p => {
      const soldQC = p.qc_sp_date === cogsSnapshotDate;
      const soldRetail = p.retail_invoice_date === cogsSnapshotDate;
      if (cogsSubTab === 'qc') return soldQC;
      if (cogsSubTab === 'retail') return soldRetail;
      return soldQC || soldRetail;
    });

    // Step 2: search filter
    if (cogsSearch) {
      filtered = filtered.filter(p => p.product_name.toLowerCase().includes(cogsSearch.toLowerCase()));
    }

    // Step 3: compute display_sp, sp_cp_multiplier, and dispatch_qty
    //   QC tab   → qc_sp_per_kg, qc_dispatch_qty
    //   Retail tab → retail_sp_per_kg, retail_dispatch_qty
    //   All tab  → average of qc_sp_per_kg and retail_sp_per_kg, sum of dispatch_qty
    filtered = filtered.map(p => {
      let display_sp = null;
      let dispatch_qty = null;
      
      if (cogsSubTab === 'qc') {
        display_sp = p.qc_sp_per_kg;
        dispatch_qty = p.qc_dispatch_qty;
      } else if (cogsSubTab === 'retail') {
        display_sp = p.retail_sp_per_kg;
        dispatch_qty = p.retail_dispatch_qty;
      } else {
        // All tab - average SP, sum dispatch qty
        const qc = (p.qc_sp_per_kg && p.qc_sp_per_kg > 0) ? p.qc_sp_per_kg : null;
        const rt = (p.retail_sp_per_kg && p.retail_sp_per_kg > 0) ? p.retail_sp_per_kg : null;
        if (qc != null && rt != null) display_sp = (qc + rt) / 2;
        else display_sp = qc != null ? qc : rt;
        
        // Sum dispatch qty from both
        const qcQty = p.qc_dispatch_qty || 0;
        const rtQty = p.retail_dispatch_qty || 0;
        dispatch_qty = (qcQty + rtQty) > 0 ? (qcQty + rtQty) : null;
      }

      const sp_cp_multiplier = (display_sp && p.pp_per_kg && p.pp_per_kg > 0)
        ? Math.round((display_sp / p.pp_per_kg) * 100) / 100 : null;

      return { ...p, display_sp, sp_cp_multiplier, dispatch_qty };
    });

    // Step 4: sort (unchanged from prior AA3)
    filtered.sort((a, b) => {
      let aVal = a[cogsSortField];
      let bVal = b[cogsSortField];
      if (aVal == null) aVal = cogsSortAsc ? Infinity : -Infinity;
      if (bVal == null) bVal = cogsSortAsc ? Infinity : -Infinity;
      if (cogsSortField === 'product_name' || cogsSortField === 'unit') {
        aVal = (aVal || '').toString().toLowerCase();
        bVal = (bVal || '').toString().toLowerCase();
        return cogsSortAsc ? aVal.localeCompare(bVal) : bVal.localeCompare(aVal);
      }
      return cogsSortAsc ? aVal - bVal : bVal - aVal;
    });

    return filtered;
  }, [cogsSnapshot, cogsSearch, cogsSortField, cogsSortAsc, cogsSubTab, cogsSnapshotDate]);

  const exportCogsToExcel = async () => {
    // If date range is provided, fetch data for each date in range
    const fromDate = cogsExportFromDate || cogsSnapshotDate;
    const toDate = cogsExportToDate || cogsSnapshotDate;
    
    if (!fromDate || !toDate) {
      toast.error('Please select date range for export');
      return;
    }
    
    setCogsExporting(true);
    
    try {
      const wb = XLSX.utils.book_new();
      const tabs = [
        { key: 'all', label: 'All' },
        { key: 'qc', label: 'QC' },
        { key: 'retail', label: 'Retail' },
      ];
      
      // Generate list of dates in range
      const dates = [];
      let currentDate = new Date(fromDate);
      const endDate = new Date(toDate);
      while (currentDate <= endDate) {
        dates.push(currentDate.toISOString().split('T')[0]);
        currentDate.setDate(currentDate.getDate() + 1);
      }
      
      // Fetch data for each date
      const allData = {};
      for (const date of dates) {
        try {
          const response = await api.get(`/api/cogs/snapshot?date=${date}`);
          allData[date] = response.data?.products || [];
        } catch (error) {
          console.warn(`Failed to fetch COGS for ${date}:`, error);
          allData[date] = [];
        }
      }
      
      tabs.forEach(tab => {
        const rows = [];
        
        for (const date of dates) {
          const products = allData[date] || [];
          
          // Filter products by tab type
          const tabProducts = products.filter(p => {
            const soldQC = p.qc_sp_date === date;
            const soldRetail = p.retail_invoice_date === date;
            if (tab.key === 'qc') return soldQC;
            if (tab.key === 'retail') return soldRetail;
            return soldQC || soldRetail;
          });
          
          tabProducts.forEach((p, idx) => {
            // Calculate SP based on tab
            let sp = null;
            let dispatchQty = null;
            
            if (tab.key === 'qc') {
              sp = p.qc_sp_per_kg;
              dispatchQty = p.qc_dispatch_qty;
            } else if (tab.key === 'retail') {
              sp = p.retail_sp_per_kg;
              dispatchQty = p.retail_dispatch_qty;
            } else {
              const qc = (p.qc_sp_per_kg && p.qc_sp_per_kg > 0) ? p.qc_sp_per_kg : null;
              const rt = (p.retail_sp_per_kg && p.retail_sp_per_kg > 0) ? p.retail_sp_per_kg : null;
              if (qc != null && rt != null) sp = (qc + rt) / 2;
              else sp = qc != null ? qc : rt;
              
              // Sum dispatch qty
              const qcQty = p.qc_dispatch_qty || 0;
              const rtQty = p.retail_dispatch_qty || 0;
              dispatchQty = (qcQty + rtQty) > 0 ? (qcQty + rtQty) : null;
            }
            
            const multiplier = (sp && p.pp_per_kg && p.pp_per_kg > 0)
              ? Math.round((sp / p.pp_per_kg) * 100) / 100 : '';

            // Mirror the on-screen Thin Margin flag so the export is
            // self-contained for review. Flagged when the dispatch is
            // wholesale-sized AND margin is thin (SP/CP < 2.5x).
            const minWQ = p.min_wholesale_qty ?? 15;
            const thinMarginFlag = (
              dispatchQty != null && dispatchQty >= minWQ &&
              typeof multiplier === 'number' && multiplier < 2.5
            ) ? 'Yes' : '';

            rows.push({
              'Date': date,
              'S No': idx + 1,
              'Item Name': p.product_name,
              'Purchase Price (₹/kg)': p.pp_per_kg ?? '',
              'Sales Price (₹/kg)': sp != null ? Math.round(sp * 100) / 100 : '',
              'Dispatched Qty (kg)': dispatchQty ?? '',
              'Purchase Qty (kg)': p.purchase_qty ?? '',
              'Min Wholesale Qty (kg)': minWQ,
              'Unit': p.unit || 'Kg',
              'SP/CP Multiplier': multiplier,
              'Thin Margin': thinMarginFlag,
              'Last Updated': p.last_updated || '',
            });
          });
        }
        
        const ws = XLSX.utils.json_to_sheet(rows);
        ws['!cols'] = [{wch:12},{wch:6},{wch:25},{wch:18},{wch:18},{wch:16},{wch:16},{wch:18},{wch:8},{wch:14},{wch:12},{wch:14}];
        XLSX.utils.book_append_sheet(wb, ws, tab.label);
      });
      
      const filename = fromDate === toDate 
        ? `COGS_Snapshot_${fromDate}.xlsx`
        : `COGS_Snapshot_${fromDate}_to_${toDate}.xlsx`;
      
      XLSX.writeFile(wb, filename);
      toast.success(`COGS data exported for ${dates.length} day(s)!`);
    } catch (error) {
      console.error('Export error:', error);
      toast.error('Failed to export COGS data');
    } finally {
      setCogsExporting(false);
    }
  };
  
  // Multi-level expansion states
  const [expandedDates, setExpandedDates] = useState({});        // Date → QC/Retail
  const [expandedVerticals, setExpandedVerticals] = useState({}); // Date_Vertical → Customers
  const [expandedCustomers, setExpandedCustomers] = useState({}); // Date_Vertical_Customer → Items
  const [pnlOverviewViewMode, setPnlOverviewViewMode] = useState('all'); // 'all' | 'qc' | 'retail'

  const toggleDateExpand = (date) => {
    setExpandedDates(prev => ({
      ...prev,
      [date]: !prev[date]
    }));
  };
  
  const toggleVerticalExpand = (key) => {
    setExpandedVerticals(prev => ({
      ...prev,
      [key]: !prev[key]
    }));
  };
  
  const toggleCustomerExpand = (key) => {
    setExpandedCustomers(prev => ({
      ...prev,
      [key]: !prev[key]
    }));
  };

  // Customer detail modal state - persist date filters
  const [selectedCustomer, setSelectedCustomer] = useState(null);
  const [customerDetailDateFrom, setCustomerDetailDateFrom] = useState(() => {
    const saved = localStorage.getItem('dashboard_customerDateFrom');
    if (saved) return saved;
    const d = new Date();
    d.setDate(1);
    return d.toISOString().split('T')[0];
  });
  const [customerDetailDateTo, setCustomerDetailDateTo] = useState(() => {
    const saved = localStorage.getItem('dashboard_customerDateTo');
    if (saved) return saved;
    return new Date().toISOString().split('T')[0];
  });
  const [customerDetailData, setCustomerDetailData] = useState(null);
  const [loadingCustomerDetail, setLoadingCustomerDetail] = useState(false);
  const [expandedCustomerDates, setExpandedCustomerDates] = useState({}); // For product dropdown
  
  // VE Detail View Modal State
  const [showVEDetailModal, setShowVEDetailModal] = useState(false);
  const [veDetailData, setVEDetailData] = useState(null);
  const [loadingVEDetail, setLoadingVEDetail] = useState(false);
  
  // Persist customer date filters
  useEffect(() => {
    localStorage.setItem('dashboard_customerDateFrom', customerDetailDateFrom);
  }, [customerDetailDateFrom]);
  
  useEffect(() => {
    localStorage.setItem('dashboard_customerDateTo', customerDetailDateTo);
  }, [customerDetailDateTo]);

  // Product P&L separate date state - persist in localStorage
  const [productDateFrom, setProductDateFrom] = useState(() => {
    const saved = localStorage.getItem('dashboard_productDateFrom');
    if (saved) return saved;
    const d = new Date();
    d.setDate(1);
    return d.toISOString().split('T')[0];
  });
  const [productDateTo, setProductDateTo] = useState(() => {
    const saved = localStorage.getItem('dashboard_productDateTo');
    if (saved) return saved;
    return new Date().toISOString().split('T')[0];
  });
  const [productPnlData, setProductPnlData] = useState([]);
  const [loadingProductPnl, setLoadingProductPnl] = useState(false);
  const [productVertical, setProductVertical] = useState('all'); // 'all', 'qc', 'retail'
  const [productPnlRawData, setProductPnlRawData] = useState([]); // Store raw line items for filtering
  const [productSortColumn, setProductSortColumn] = useState('sales_amount'); // Default sort by sales
  const [productSortDirection, setProductSortDirection] = useState('desc'); // 'asc' or 'desc'
  
  // Persist product date filters
  useEffect(() => {
    localStorage.setItem('dashboard_productDateFrom', productDateFrom);
  }, [productDateFrom]);
  
  useEffect(() => {
    localStorage.setItem('dashboard_productDateTo', productDateTo);
  }, [productDateTo]);

  // Product detail modal state
  const [selectedProduct, setSelectedProduct] = useState(null);
  const [productDetailData, setProductDetailData] = useState([]);
  const [loadingProductDetail, setLoadingProductDetail] = useState(false);

  // Handle product P&L table column sorting
  const handleProductSort = (column) => {
    if (productSortColumn === column) {
      // Toggle direction if same column
      setProductSortDirection(prev => prev === 'asc' ? 'desc' : 'asc');
    } else {
      // New column, default to descending (highest first)
      setProductSortColumn(column);
      setProductSortDirection('desc');
    }
  };

  // Sort productPnlData based on current sort settings
  const sortedProductPnlData = useMemo(() => {
    if (!productPnlData || productPnlData.length === 0) return [];
    
    return [...productPnlData].sort((a, b) => {
      let aVal, bVal;
      
      switch (productSortColumn) {
        case 'product':
          aVal = (a.product || '').toLowerCase();
          bVal = (b.product || '').toLowerCase();
          break;
        case 'sales_amount':
          aVal = a.sales_amount || 0;
          bVal = b.sales_amount || 0;
          break;
        case 'sales_qty':
          aVal = a.sales_qty || 0;
          bVal = b.sales_qty || 0;
          break;
        case 'purchase_amount':
          aVal = a.purchase_amount || 0;
          bVal = b.purchase_amount || 0;
          break;
        case 'purchase_qty':
          aVal = a.purchase_qty || 0;
          bVal = b.purchase_qty || 0;
          break;
        case 'wastage_amount':
          aVal = a.wastage_amount || 0;
          bVal = b.wastage_amount || 0;
          break;
        case 'rejection_amount':
          aVal = a.rejection_amount || 0;
          bVal = b.rejection_amount || 0;
          break;
        case 'commission_amount':
          aVal = a.commission_amount || 0;
          bVal = b.commission_amount || 0;
          break;
        case 'profit':
          aVal = a.profit || 0;
          bVal = b.profit || 0;
          break;
        case 'margin':
          aVal = a.margin || 0;
          bVal = b.margin || 0;
          break;
        case 'profit_per_unit':
          aVal = a.profit_per_unit || 0;
          bVal = b.profit_per_unit || 0;
          break;
        default:
          aVal = a.sales_amount || 0;
          bVal = b.sales_amount || 0;
      }
      
      // For strings, use localeCompare
      if (typeof aVal === 'string') {
        return productSortDirection === 'asc' 
          ? aVal.localeCompare(bVal) 
          : bVal.localeCompare(aVal);
      }
      
      // For numbers
      return productSortDirection === 'asc' ? aVal - bVal : bVal - aVal;
    });
  }, [productPnlData, productSortColumn, productSortDirection]);

  // ---- Product P&L Grouping (by Category → Product Type) ----
  // Expansion state (all collapsed by default)
  const [expandedProductGroups, setExpandedProductGroups] = useState({});
  const [expandedProductSubGroups, setExpandedProductSubGroups] = useState({});
  // Modal date-row expansion (retailer breakdown)
  const [expandedProductDates, setExpandedProductDates] = useState({});

  const CATEGORY_ORDER = ['Fruits', 'Vegetables', 'Exotic', 'Flowers', 'Sprouts', 'Others'];
  const PRODUCT_TYPE_ORDER = ['Hard', 'Semi Hard', 'Leafy', 'Unclassified'];
  // Explicit combo products that should bucket into a dedicated group
  const COMBO_PATTERN = /(fresh\s*spices\s*mix|herbs?\s*mix|immunity\s*booster)/i;

  const toggleProductGroup = (cat) => {
    setExpandedProductGroups((prev) => ({ ...prev, [cat]: !prev[cat] }));
  };
  const toggleProductSubGroup = (key) => {
    setExpandedProductSubGroups((prev) => ({ ...prev, [key]: !prev[key] }));
  };
  const toggleProductDate = (dateKey) => {
    setExpandedProductDates((prev) => ({ ...prev, [dateKey]: !prev[dateKey] }));
  };

  // Build grouped structure: [{ category, aggregate, subGroups: [{ name, aggregate, products }] }]
  const groupedProductPnl = useMemo(() => {
    const items = sortedProductPnlData || [];
    if (items.length === 0) return [];
    const meta = (productPnlRawData && productPnlRawData.productMetaByName) || {};

    // Bucket products into {category: {subGroup: [products]}}
    const buckets = {};
    items.forEach((p) => {
      const name = p.product || '';
      let category;
      let subGroup;
      if (COMBO_PATTERN.test(name)) {
        category = 'Combos/Mixes';
        subGroup = 'Combos/Mixes';
      } else {
        const m = meta[name] || {};
        category = m.category || 'Others';
        subGroup = (m.product_type && m.product_type.trim()) || 'Unclassified';
      }
      if (!buckets[category]) buckets[category] = {};
      if (!buckets[category][subGroup]) buckets[category][subGroup] = [];
      buckets[category][subGroup].push(p);
    });

    const aggregate = (list) => {
      const sales_amount = list.reduce((s, p) => s + (p.sales_amount || 0), 0);
      const sales_qty = list.reduce((s, p) => s + (p.sales_qty || 0), 0);
      const purchase_amount = list.reduce((s, p) => s + (p.purchase_amount || 0), 0);
      const purchase_qty = list.reduce((s, p) => s + (p.purchase_qty || 0), 0);
      const wastage_amount = list.reduce((s, p) => s + (p.wastage_amount || 0), 0);
      const rejection_amount = list.reduce((s, p) => s + (p.rejection_amount || 0), 0);
      const commission_amount = list.reduce((s, p) => s + (p.commission_amount || 0), 0);
      const profit = list.reduce((s, p) => s + (p.profit || 0), 0);
      const margin = sales_amount > 0 ? (profit / sales_amount) * 100 : 0;
      const profit_per_unit = sales_qty > 0 ? profit / sales_qty : 0;
      return {
        sales_amount, sales_qty, purchase_amount, purchase_qty,
        wastage_amount, rejection_amount, commission_amount,
        profit, margin, profit_per_unit, count: list.length,
      };
    };

    // Compose ordered categories: known order + Combos/Mixes + any extras alphabetically
    const knownCats = [...CATEGORY_ORDER, 'Combos/Mixes'];
    const extraCats = Object.keys(buckets).filter((c) => !knownCats.includes(c)).sort();
    const catOrder = [...knownCats, ...extraCats];

    const result = [];
    catOrder.forEach((cat) => {
      const sub = buckets[cat];
      if (!sub) return;
      const subNames = Object.keys(sub);
      let orderedSubNames;
      if (cat === 'Combos/Mixes') {
        orderedSubNames = subNames;
      } else {
        const extraSubs = subNames.filter((s) => !PRODUCT_TYPE_ORDER.includes(s)).sort();
        orderedSubNames = [...PRODUCT_TYPE_ORDER.filter((s) => subNames.includes(s)), ...extraSubs];
      }
      const subGroupsOut = orderedSubNames.map((s) => ({
        name: s,
        products: sub[s], // already sorted according to current sort column
        aggregate: aggregate(sub[s]),
      }));
      const allItems = Object.values(sub).reduce((acc, arr) => acc.concat(arr), []);
      result.push({
        category: cat,
        aggregate: aggregate(allItems),
        subGroups: subGroupsOut,
      });
    });

    return result;
  }, [sortedProductPnlData, productPnlRawData]);

  // Toggle customer date expand
  const toggleCustomerDateExpand = (date) => {
    setExpandedCustomerDates(prev => ({
      ...prev,
      [date]: !prev[date]
    }));
  };

  // Load customer detail data
  const loadCustomerDetail = useCallback(async (customerName) => {
    if (!customerName) return;
    setLoadingCustomerDetail(true);
    setExpandedCustomerDates({}); // Reset expanded states
    try {
      const response = await api.get(`/api/reports/pnl?from_date=${customerDetailDateFrom}&to_date=${customerDetailDateTo}`);
      const dailyPnl = response.data?.daily_pnl || [];
      const customerPnlList = response.data?.customer_pnl || [];
      // Get rejection_by_date_retailer from the RESPONSE, not from stale pnlData state
      const rejectionByDateRetailer = response.data?.rejection_by_date_retailer || {};
      
      // Find this customer's data from the customer_pnl list to get all financial details
      const customerPnlEntry = customerPnlList.find(c => 
        c.customer?.toLowerCase() === customerName.toLowerCase()
      );
      const customerType = customerPnlEntry?.type || 'QC';
      const grnLossShare = customerPnlEntry?.grn_loss_share || 0;
      const rejectionShare = customerPnlEntry?.rejection_share || 0;
      const retailerId = customerPnlEntry?.retailer_id || '';
      
      // Fetch rejection data by date for this retailer (if Retail type)
      let rejectionByDate = {};
      if (customerType === 'Retail' && retailerId) {
        try {
          const rejResponse = await api.get(`/api/retailer-rejections?start_date=${customerDetailDateFrom}&end_date=${customerDetailDateTo}&retailer_id=${encodeURIComponent(retailerId)}`);
          const rejections = rejResponse.data || [];
          rejections.forEach(rej => {
            if (rej.retailer_id === retailerId) {
              const rejDate = (rej.rejection_date || '').slice(0, 10);
              if (rejDate) {
                // Store rejection at MRP - will be converted to COGS later when we have day's sales/purchase
                rejectionByDate[rejDate] = (rejectionByDate[rejDate] || 0) + (rej.rejection_value || 0);
              }
            }
          });
        } catch (rejErr) {
          console.warn('Could not fetch rejection data:', rejErr);
        }
      }
      
      // NEW: Get variable expenses, fixed expenses, and commission from customer_pnl
      const variableExpenses = customerPnlEntry?.variable_expenses || 0;
      const fixedExpenses = customerPnlEntry?.fixed_expenses || 0;
      const commissionFromPnl = customerPnlEntry?.commission || 0;
      const customerNetProfit = customerPnlEntry?.net_profit || 0;
      const customerNetMargin = customerPnlEntry?.net_margin_pct || 0;
      
      // Get customer's total sales and purchase for COGS ratio calculation
      const customerSalesAmount = customerPnlEntry?.sales_amount || 0;
      const customerCogsAmount = customerPnlEntry?.cogs_share || 0;
      
      // Use rejection_cogs directly from the customer_pnl (already calculated at purchase price)
      const rejectionShareAtCOGS = Math.round(customerPnlEntry?.rejection_cogs || 0);
      
      // Filter daily data for the selected customer
      const customerDailyData = dailyPnl.map(day => {
        const customerItems = (day.line_items || []).filter(item => 
          item.customer?.toLowerCase() === customerName.toLowerCase()
        );
        
        if (customerItems.length === 0) return null;
        
        // Use correct field names: revenue, supplied_qty, supplied_kg
        const sales = customerItems.reduce((sum, item) => sum + (item.revenue || 0), 0);
        const qty = customerItems.reduce((sum, item) => sum + (item.supplied_qty || 0), 0);
        const kg = customerItems.reduce((sum, item) => sum + (item.supplied_kg || 0), 0);
        const purchase = customerItems.reduce((sum, item) => sum + (item.cogs || 0), 0);
        const wastage = customerItems.reduce((sum, item) => sum + (item.wastage_value || 0), 0);
        const commission = customerItems.reduce((sum, item) => sum + (item.commission || 0), 0);
        
        // Get EXACT rejection at both MRP and COGS for this date from rejection_by_date_retailer
        const rejKey = `${day.date}_${retailerId}`;
        const dayRejectionData = rejectionByDateRetailer[rejKey] || { value: 0, cogs: 0 };
        const dayRejectionMRP = Math.round(dayRejectionData.value || 0);   // Rejection at MRP
        const dayRejectionCOGS = Math.round(dayRejectionData.cogs || 0);   // Rejection at purchase price
        
        // NEW FORMULA (aligned with daily P&L requirements):
        // 1. Sales = Gross Value at MRP − Rejection Value at MRP
        const netSales = Math.max(0, sales - dayRejectionMRP);
        
        // 2. Gross P/L = Sales(MRP) − Purchase(COGS) − Wastage(COGS) − Rejection(COGS)
        // Note: Using original gross 'sales' here, then subtracting all costs at COGS
        const grossProfit = Math.round(sales - purchase - wastage - dayRejectionCOGS);
        const grossMargin = sales > 0 ? (grossProfit / sales * 100) : 0;
        
        // Rejection % relative to original dispatched sales
        const dayRejectionPct = sales > 0 ? (dayRejectionCOGS / sales * 100) : 0;
        
        // 3. Commission is calculated on net sales (after rejection at MRP)
        // The 'commission' from line items is already calculated this way
        
        // 4. Net P/L = Gross P/L - Commission - Variable Expenses
        // (Variable expenses are allocated at period level, not daily, so just subtract commission here)
        const netProfit = Math.round(grossProfit - commission);
        const netMargin = sales > 0 ? (netProfit / sales * 100) : 0;
        
        const profitPerUnit = qty > 0 ? (grossProfit / qty) : 0;
        
        return {
          date: day.date,
          sales: Math.round(sales),
          netSales: Math.round(netSales),  // Sales minus rejection at MRP
          qty,
          kg,
          purchase: Math.round(purchase),  // COGS at purchase price
          wastage: Math.round(wastage),
          rejection: dayRejectionCOGS,  // Rejection at COGS for display
          rejectionMRP: dayRejectionMRP,  // Rejection at MRP for reference
          rejectionPct: dayRejectionPct,  // Rejection % for this date
          grossProfit,
          grossMargin,
          commission: Math.round(commission),
          netProfit,
          netMargin,
          profitPerUnit,
          items: customerItems // Product-wise breakdown
        };
      }).filter(Boolean);
      
      // Calculate totals
      const totals = customerDailyData.reduce((acc, day) => ({
        sales: acc.sales + day.sales,
        qty: acc.qty + day.qty,
        kg: acc.kg + day.kg,
        purchase: acc.purchase + day.purchase,
        wastage: acc.wastage + day.wastage,
        rejection: acc.rejection + day.rejection,
        grossProfit: acc.grossProfit + day.grossProfit,
        commission: acc.commission + day.commission,
        netProfit: acc.netProfit + day.netProfit
      }), { sales: 0, qty: 0, kg: 0, purchase: 0, wastage: 0, rejection: 0, grossProfit: 0, commission: 0, netProfit: 0 });
      
      // Rejection is now already factored into each day's grossProfit calculation
      // (netSales - netCogs - wastage), so no separate adjustment needed
      const adjustedGrossProfit = totals.grossProfit;
      
      totals.grossMargin = totals.sales > 0 ? (adjustedGrossProfit / totals.sales * 100) : 0;
      totals.profitPerUnit = totals.qty > 0 ? (adjustedGrossProfit / totals.qty) : 0;
      totals.customerType = customerType;
      totals.retailerId = retailerId;  // Store retailerId for VE detail lookup
      totals.grnLossShare = grnLossShare;
      totals.rejectionShare = rejectionShareAtCOGS;  // Store COGS-based rejection for display
      // Add variable expenses and commission from customer_pnl
      totals.variableExpenses = variableExpenses;
      totals.commissionFromPnl = commissionFromPnl;
      
      // Use backend values directly for gross and net profit
      // Backend formula (aligned with daily P&L):
      // 1. Sales = Gross Value at MRP (displayed as Sales)
      // 2. Gross P/L = Sales − Purchase(COGS) − Wastage(COGS) − Rejection(COGS)
      // 3. Commission = calculated on net amount sold (Sales − Rejection at MRP)
      // 4. Net P/L = Gross P/L − Commission − Variable Expenses
      totals.grossProfit = Math.round(customerPnlEntry?.gross_profit || 0);
      totals.netProfit = Math.round(customerPnlEntry?.net_profit || 0);
      totals.netMarginPct = totals.sales > 0 ? Math.round((totals.netProfit / totals.sales * 100) * 10) / 10 : 0;
      
      // Calculate period days for Daily Avg (use total calendar days, not active days)
      // This ensures customer Daily Avgs sum up to match dashboard Daily Avg
      const periodDays = calculateDaysBetween(customerDetailDateFrom, customerDetailDateTo);
      
      setCustomerDetailData({
        daily: customerDailyData.sort((a, b) => new Date(b.date) - new Date(a.date)), // Sort latest date first
        totals,
        daysCount: customerDailyData.length,  // Active days for display
        periodDays: periodDays  // Total period days for Daily Avg calculation
      });
    } catch (error) {
      console.error('Failed to load customer detail:', error);
      toast.error('Failed to load customer details');
    } finally {
      setLoadingCustomerDetail(false);
    }
  }, [customerDetailDateFrom, customerDetailDateTo]);

  // Load VE Detail for a retailer
  const loadVEDetail = useCallback(async (retailerId) => {
    if (!retailerId) return;
    setLoadingVEDetail(true);
    try {
      const response = await api.get(`/api/expenses/variable/by-retailer/${retailerId}?from_date=${customerDetailDateFrom}&to_date=${customerDetailDateTo}`);
      setVEDetailData(response.data);
      setShowVEDetailModal(true);
    } catch (error) {
      console.error('Failed to load VE detail:', error);
      toast.error('Failed to load variable expense details');
    } finally {
      setLoadingVEDetail(false);
    }
  }, [customerDetailDateFrom, customerDetailDateTo]);

  // Open customer detail modal
  const openCustomerDetail = (customerName) => {
    setSelectedCustomer(customerName);
    setCustomerDetailDateFrom(dateFrom);
    setCustomerDetailDateTo(dateTo);
    loadCustomerDetail(customerName);
  };

  // Reload customer detail when dates change
  useEffect(() => {
    if (selectedCustomer) {
      loadCustomerDetail(selectedCustomer);
    }
  }, [selectedCustomer, loadCustomerDetail]);

  // Load product P&L data (separate from main dashboard)
  const loadProductPnlData = useCallback(async () => {
    setLoadingProductPnl(true);
    try {
      const [pnlResponse, productsResponse, rejectionsResponse, packagingResponse] = await Promise.all([
        api.get(`/api/reports/pnl?from_date=${productDateFrom}&to_date=${productDateTo}`),
        api.get('/api/products?include_images=false'),
        api.get(`/api/retailer-rejections?start_date=${productDateFrom}&end_date=${productDateTo}`),
        api.get('/api/qc-packaging'),
      ]);
      
      const dailyPnl = pnlResponse.data?.daily_pnl || [];
      const rejections = rejectionsResponse.data || [];
      const productList = productsResponse.data || [];
      // Packaging map used to convert rejection quantity -> kg so the kg-based
      // rejection % reconciles with weight, not labels.
      const packagingsById = {};
      (packagingResponse.data || []).forEach((p) => { if (p.id) packagingsById[p.id] = p; });

      // Shared alias resolver — a product with cost_alias_product_id rolls
      // its figures under the target product's name in Product-wise P&L.
      const { resolveName, productIdToName } = buildAliasResolver(productList);

      // Rejection map keyed by the ALIAS-TARGET product name so a row's
      // rejection and the popup's rejection draw from the same bucket. This
      // was broken for aliased products before: the rejection sat under the
      // child product name and never found its way to the aggregated row.
      const { byProduct: rejectionByProduct } = buildRejectionMaps(rejections, resolveName, { packagingsById });

      // First pass: Calculate average purchase price AND selling price per product from line items
      const productPriceData = {};
      dailyPnl.forEach(day => {
        const lineItems = day.line_items || [];
        lineItems.forEach(item => {
          // Only consider Retail items for price calculation
          if (item.customer_type !== 'Retail') return;

          const productName = resolveName(item.product);

          if (!productPriceData[productName]) {
            productPriceData[productName] = { totalCogs: 0, totalSales: 0, totalKg: 0 };
          }
          productPriceData[productName].totalCogs += item.cogs || 0;
          productPriceData[productName].totalSales += item.revenue || 0;
          productPriceData[productName].totalKg += item.supplied_kg || 0;
        });
      });

      // Calculate average purchase and selling prices per Kg for each product
      const avgPricesByProduct = {};
      for (const [prodName, data] of Object.entries(productPriceData)) {
        avgPricesByProduct[prodName] = {
          avgPurchasePrice: data.totalKg > 0 ? data.totalCogs / data.totalKg : 0,
          avgSellingPrice: data.totalKg > 0 ? data.totalSales / data.totalKg : 0
        };
      }

      // Now calculate rejection value at purchase price using the ratio.
      // Uses the shared convertRejectionToPurchase so the popup sees the same
      // conversion when it reuses this ratio per day.
      for (const [prodName, rejData] of Object.entries(rejectionByProduct)) {
        const prices = avgPricesByProduct[prodName] || { avgPurchasePrice: 0, avgSellingPrice: 0 };
        rejData.value = convertRejectionToPurchase(
          rejData.value_at_mrp,
          prices.avgPurchasePrice,
          prices.avgSellingPrice,
        );
      }

      // Collect all line items with customer_type for vertical filtering
      const allLineItems = [];
      dailyPnl.forEach(day => {
        const lineItems = day.line_items || [];
        lineItems.forEach(item => {
          allLineItems.push({
            ...item,
            product: resolveName(item.product), // Use aliased name
            customer_type: item.customer_type || 'Unknown',
            commission: item.commission || 0  // Commission from line item
          });
        });
      });

      // Build product metadata map (category, product_type) by name for grouping
      // Aliased products aggregate under alias target name, which already exists in productList
      const productMetaByName = {};
      productList.forEach(p => {
        if (p.name) {
          productMetaByName[p.name] = {
            category: p.category || 'Others',
            product_type: p.product_type || ''
          };
        }
      });
      // productIdToName is kept for parity with the previous raw-data shape in
      // case downstream code needs it.
      void productIdToName;

      // Store raw data and rejection data for filtering
      setProductPnlRawData({ lineItems: allLineItems, rejectionByProduct, avgPricesByProduct, productMetaByName });
      
    } catch (error) {
      console.error('Failed to load product P&L:', error);
      toast.error('Failed to load product P&L data');
    } finally {
      setLoadingProductPnl(false);
    }
  }, [productDateFrom, productDateTo]);

  // Process product P&L data based on selected vertical
  useEffect(() => {
    if (!productPnlRawData || !productPnlRawData.lineItems || productPnlRawData.lineItems.length === 0) {
      setProductPnlData([]);
      return;
    }
    
    const { lineItems, rejectionByProduct } = productPnlRawData;
    
    // Filter line items by vertical
    let filteredItems = lineItems;
    if (productVertical === 'qc') {
      filteredItems = lineItems.filter(item => item.customer_type === 'QC');
    } else if (productVertical === 'retail') {
      filteredItems = lineItems.filter(item => item.customer_type === 'Retail');
    }
    
    // Aggregate line items per product using the shared summation (so the
    // popup and this row stay in sync).
    const itemsByProduct = {};
    filteredItems.forEach(item => {
      const key = item.product;
      if (!itemsByProduct[key]) itemsByProduct[key] = [];
      itemsByProduct[key].push(item);
    });

    // Compute profit, margin and profit_per_unit for each product via the
    // shared metrics helper (no flat 20% anywhere).
    const productsWithProfit = Object.entries(itemsByProduct).map(([productName, items]) => {
      const sums = sumLineItems(items);

      const rejData = (productVertical === 'retail' && rejectionByProduct && rejectionByProduct[productName]) || null;
      const rejectionAmtAtPurchase = rejData?.value || 0;
      const rejectionQty = rejData?.qty || 0;
      const rejectionKg = rejData?.qty_kg || 0;
      const rejectionValueAtMrp = rejData?.value_at_mrp || 0;

      const metrics = computeProductMetrics({
        salesAmt: sums.salesAmt,
        salesQty: sums.salesQty,
        salesKg: sums.salesKg,
        cogsAmt: sums.cogsAmt,
        wastageAmt: sums.wastageAmt,
        commissionFromLineItems: sums.commissionFromLineItems,
        rejectionAmtAtPurchase,
        rejectionQty,
        rejectionKg,
        rejectionValueAtMrp,
        vertical: productVertical,
      });

      const profit_per_unit = sums.salesQty > 0 ? metrics.gross_profit / sums.salesQty : 0;

      return {
        product: productName,
        sales_amount: metrics.sales_amount,
        sales_qty: metrics.sales_qty,
        purchase_amount: metrics.purchase_amount,
        purchase_qty: metrics.sales_kg, // supplied Kg
        wastage_amount: metrics.wastage_amount,
        rejection_amount: metrics.rejection_amount,
        rejection_qty: metrics.rejection_qty,
        rejection_kg: metrics.rejection_kg,
        rejection_pct: metrics.rejection_pct,
        commission_amount: metrics.commission_amount,
        commission_pct: metrics.commission_pct,
        profit: metrics.gross_profit,
        margin: metrics.margin,
        profit_per_unit,
      };
    });
    
    // Sort by Sales descending (changed from Gross P/L)
    const sortedProducts = productsWithProfit.sort((a, b) => (b.sales_amount || 0) - (a.sales_amount || 0));
    setProductPnlData(sortedProducts);
  }, [productPnlRawData, productVertical]);

  // Load product P&L when tab is products and dates change
  useEffect(() => {
    if (activeTab === 'products') {
      loadProductPnlData();
    }
  }, [activeTab, loadProductPnlData]);

  // Load product detail (date-wise breakdown) - now accepts vertical parameter
  const loadProductDetail = useCallback(async (productName, vertical = 'all') => {
    if (!productName) return;
    setSelectedProduct(productName);
    setExpandedProductDates({}); // reset date-row expansion state for a fresh modal
    setLoadingProductDetail(true);
    
    try {
      const [pnlResponse, productsResponse, rejectionsResponse, packagingResponse] = await Promise.all([
        api.get(`/api/reports/pnl?from_date=${productDateFrom}&to_date=${productDateTo}`),
        api.get('/api/products?include_images=false'),
        api.get(`/api/retailer-rejections?start_date=${productDateFrom}&end_date=${productDateTo}`),
        api.get('/api/qc-packaging'),
      ]);
      const dailyPnl = pnlResponse.data?.daily_pnl || [];
      const rejections = rejectionsResponse.data || [];
      const productList = productsResponse.data || [];
      // Packaging map — same source the dispatch / plan overlay uses to
      // reconcile on kg. Lets rejection quantity convert to kg below.
      const packagingsById = {};
      (packagingResponse.data || []).forEach((p) => { if (p.id) packagingsById[p.id] = p; });

      // Shared alias resolver — matches the row aggregator (loadProductPnlData)
      // so the popup groups rejection and line items under the same target
      // product name.
      const { resolveName, aliasedProductsFor } = buildAliasResolver(productList);
      const aliasedProducts = aliasedProductsFor(productName);

      // Rejection map keyed by alias-target product name, so the popup looks
      // up rejection the same way the row does.
      const { byProductDate: rejectionByProductDate } = buildRejectionMaps(rejections, resolveName, { packagingsById });

      // First pass: compute the aggregate Retail avg purchase / selling price
      // for this product across the whole range. The row uses this ratio to
      // convert rejection from MRP to Purchase Price; the popup now reuses the
      // SAME ratio per day so daily rejection values add up to the row's.
      let aggRetailCogs = 0, aggRetailSales = 0, aggRetailKg = 0;
      dailyPnl.forEach(day => {
        (day.line_items || []).forEach(item => {
          if (item.customer_type !== 'Retail') return;
          if (!aliasedProducts.includes(item.product)) return;
          aggRetailCogs += item.cogs || 0;
          aggRetailSales += item.revenue || 0;
          aggRetailKg += item.supplied_kg || 0;
        });
      });
      const rowAvgPurchasePrice = aggRetailKg > 0 ? aggRetailCogs / aggRetailKg : 0;
      const rowAvgSellingPrice = aggRetailKg > 0 ? aggRetailSales / aggRetailKg : 0;

      // Extract date-wise data for this product and its aliases
      const productDailyData = [];
      
      dailyPnl.forEach(day => {
        const lineItems = day.line_items || [];
        const unsoldWastage = day.unsold_wastage || [];
        
        // Filter line items for this product AND any aliased products
        let productLineItems = lineItems.filter(item => aliasedProducts.includes(item.product));
        
        // Filter by vertical if specified
        if (vertical === 'qc') {
          productLineItems = productLineItems.filter(item => item.customer_type === 'QC');
        } else if (vertical === 'retail') {
          productLineItems = productLineItems.filter(item => item.customer_type === 'Retail');
        }
        
        // Also check for unsold wastage for this product (only for 'all' or 'qc' since wastage is primarily QC-related)
        const productUnsoldWastage = (vertical === 'retail') ? [] : unsoldWastage.filter(item => aliasedProducts.includes(item.product));
        
        // If no line items AND no unsold wastage, skip this day
        if (productLineItems.length === 0 && productUnsoldWastage.length === 0) return;
        
        // Aggregate data from line items using shared helper
        const sums = sumLineItems(productLineItems);

        // Add unsold wastage (products with wastage but no sales) - only for non-retail
        const unsoldWastageAmt = productUnsoldWastage.reduce((sum, item) => sum + (item.value || 0), 0);
        const wastageAmtWithUnsold = sums.wastageAmt + unsoldWastageAmt;

        // Get rejection data for this product on this date (for Retail).
        // Rejection is stored at MRP value; convert to Purchase Price basis
        // using the SAME aggregate ratio the row uses, so the days add up.
        // rejection_kg comes straight from the aggregated map — summing per
        // day MUST equal the row's rejection_kg by construction.
        let rejectionQty = 0;
        let rejectionKg = 0;
        let rejectionValueAtMrp = 0;
        if (vertical === 'retail') {
          // One lookup per day — the rejection map is already keyed by the
          // alias-target name.
          const key = `${productName}_${day.date}`;
          if (rejectionByProductDate[key]) {
            rejectionQty = rejectionByProductDate[key].qty || 0;
            rejectionKg = rejectionByProductDate[key].qty_kg || 0;
            rejectionValueAtMrp = rejectionByProductDate[key].value_at_mrp || 0;
          }
        }
        const rejectionAmtAtPurchase = vertical === 'retail'
          ? convertRejectionToPurchase(rejectionValueAtMrp, rowAvgPurchasePrice, rowAvgSellingPrice)
          : 0;

        // Commission per day is the sum of each line item's commission — no
        // flat 20% here; mixed retailer rates (15% / 20% / 0%) are honoured.
        const metrics = computeProductMetrics({
          salesAmt: sums.salesAmt,
          salesQty: sums.salesQty,
          salesKg: sums.salesKg,
          cogsAmt: sums.cogsAmt,
          wastageAmt: wastageAmtWithUnsold,
          commissionFromLineItems: sums.commissionFromLineItems,
          rejectionAmtAtPurchase,
          rejectionQty,
          rejectionKg,
          rejectionValueAtMrp,
          vertical,
        });

        // Get wastage % from product_wastage_summary if available (matches Wastage Dashboard formula)
        // product_wastage_summary has pre-calculated wastage_pct = Wastage / (Opening + Purchase) * 100
        const productWastageSummary = day.product_wastage_summary || {};

        // Check for the product (try exact name and aliased products)
        let productWastageData = productWastageSummary[productName] || {};
        if (!productWastageData.wastage_pct && aliasedProducts.length > 1) {
          // Try to find any aliased product's wastage data
          for (const alias of aliasedProducts) {
            if (productWastageSummary[alias]?.wastage_pct) {
              productWastageData = productWastageSummary[alias];
              break;
            }
          }
        }

        // Use pre-calculated wastage_pct from backend, or calculate as fallback
        let wastagePct = productWastageData.wastage_pct || 0;
        if (wastagePct === 0 && wastageAmtWithUnsold > 0) {
          // Fallback: calculate from line item data using correct formula: Wastage / (Opening + Purchase)
          const wastageKg = productLineItems.reduce((sum, item) => sum + (item.wastage_kg || 0), 0);
          const unsoldWastageKg = productUnsoldWastage.reduce((sum, item) => sum + (item.qty || 0), 0);
          const totalWastageKg = wastageKg + unsoldWastageKg;
          // Use total_input from backend if available, otherwise estimate
          const totalInput = productWastageData.total_input || (sums.salesKg + totalWastageKg);
          wastagePct = totalInput > 0 ? (totalWastageKg / totalInput) * 100 : 0;
        }

        productDailyData.push({
          date: day.date,
          sales_amount: metrics.sales_amount,
          sales_qty: metrics.sales_qty,
          sales_kg: metrics.sales_kg,
          purchase_amount: metrics.purchase_amount,  // COGS
          purchase_qty: metrics.sales_kg,            // Supplied Kg
          wastage_amount: metrics.wastage_amount,
          rejection_amount: metrics.rejection_amount,
          rejection_qty: metrics.rejection_qty,
          rejection_kg: metrics.rejection_kg,
          rejection_pct: metrics.rejection_pct,
          commission_amount: metrics.commission_amount,
          commission_pct: metrics.commission_pct,
          gross_profit: metrics.gross_profit,
          // Keep margin / wastage % / avg prices at FULL PRECISION. Display
          // formatting happens in JSX via formatInt / formatPct.
          margin: metrics.margin,
          wastage_pct: wastagePct,
          avg_purchase_price: metrics.avg_purchase_price,
          avg_selling_price: sums.salesKg > 0 ? (sums.salesAmt / sums.salesKg) : 0,
          is_wastage_only: productLineItems.length === 0 && productUnsoldWastage.length > 0,  // Flag for wastage-only days
          // Line items for this product on this date (filtered by vertical) — used by retailer breakdown
          line_items: productLineItems
        });
      });
      
      // Sort by date descending (most recent first)
      productDailyData.sort((a, b) => b.date.localeCompare(a.date));
      
      setProductDetailData(productDailyData);
    } catch (error) {
      console.error('Failed to load product detail:', error);
      toast.error('Failed to load product details');
    } finally {
      setLoadingProductDetail(false);
    }
  }, [productDateFrom, productDateTo]);

  const loadPnlData = useCallback(async () => {
    setLoading(true);
    try {
      const [pnlResponse, summaryResponse, qcGrnsResponse, retailInvoicesResponse] = await Promise.all([
        api.get(`/api/reports/pnl?from_date=${dateFrom}&to_date=${dateTo}`),
        api.get('/api/reports/today-summary'),
        api.get(`/api/qc-grns?from_date=${dateFrom}&to_date=${dateTo}&limit=100`),
        api.get(`/api/retailer-invoices?start_date=${dateFrom}&end_date=${dateTo}&limit=100`)
      ]);
      setPnlData(pnlResponse.data);
      setTodaySummary(summaryResponse.data);
      
      // Use rejection_by_date_retailer from the P&L API (already calculated at COGS)
      // Structure: { "2024-01-15_retailer123": { value: mrp_value, cogs: cogs_value, qty: quantity } }
      const rejectionMapFromApi = pnlResponse.data?.rejection_by_date_retailer || {};
      setRejectionByDateRetailer(rejectionMapFromApi);
      
      // Calculate QC receivables from GRN data (filter by date range)
      let qcTotal = 0, qcReceived = 0;
      (qcGrnsResponse.data || []).forEach(grn => {
        (grn.items || []).forEach(item => {
          const itemDate = (item.dispatch_date || item.date || '')?.split('T')[0];
          if (itemDate >= dateFrom && itemDate <= dateTo) {
            const amount = item.amount || 0;
            qcTotal += amount;
            if (item.payment_received) {
              qcReceived += amount;
            }
          }
        });
      });
      setQcReceivables({ total: qcTotal, received: qcReceived, pending: qcTotal - qcReceived });
      
      // Calculate Retail receivables from Invoice data (already filtered by API)
      let retailTotal = 0, retailReceived = 0;
      (retailInvoicesResponse.data || []).forEach(inv => {
        const invTotal = inv.net_payable || inv.total_amount || 0;
        const invPaid = inv.paid_amount || 0;
        retailTotal += invTotal;
        retailReceived += invPaid;
      });
      setRetailReceivables({ total: retailTotal, received: retailReceived, pending: retailTotal - retailReceived });
      
    } catch (error) {
      console.error('Failed to load data:', error);
    } finally {
      setLoading(false);
    }
  }, [dateFrom, dateTo]);

  useEffect(() => {
    loadPnlData();
  }, [loadPnlData]);

  const formatCurrency = (amount) => {
    if (amount >= 100000) return `₹${(amount / 100000).toFixed(1)}L`;
    if (amount >= 1000) return `₹${(amount / 1000).toFixed(1)}K`;
    return `₹${amount?.toFixed(0) || 0}`;
  };

  const formatDate = (dateStr) => {
    if (!dateStr) return '';
    const d = new Date(dateStr);
    return d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' });
  };

  // Extract data from pnlData (moved before conditional return to satisfy React hooks rules)
  const summary = pnlData?.summary || {};
  const dailyPnlRaw = pnlData?.daily_pnl || [];
  // Sort by date descending (latest date on top)
  const dailyPnl = useMemo(() => [...dailyPnlRaw].sort((a, b) => new Date(b.date) - new Date(a.date)), [dailyPnlRaw]);
  const customerPnl = pnlData?.customer_pnl || [];
  const productPnl = pnlData?.product_pnl || [];
  const expenses = pnlData?.expenses || {};
  const purchaseByFarmer = pnlData?.purchase_by_farmer || [];

  // Create customer name to retailer_id mapping from customerPnl
  const customerToRetailerId = useMemo(() => {
    const mapping = {};
    customerPnl.forEach(c => {
      if (c.customer && c.retailer_id) {
        mapping[c.customer] = c.retailer_id;
      }
    });
    return mapping;
  }, [customerPnl]);

  // Aggregate customer data by vertical (QC vs Retail) - Must be before conditional return
  const verticalData = useMemo(() => {
    const qcCustomers = customerPnl.filter(c => c.type === 'QC');
    const retailCustomers = customerPnl.filter(c => c.type === 'Retail');
    
    const aggregateCustomers = (customers) => {
      const sales_amount = customers.reduce((sum, c) => sum + (c.sales_amount || 0), 0);
      const sales_qty = customers.reduce((sum, c) => sum + (c.sales_qty || 0), 0);
      const cogs = customers.reduce((sum, c) => sum + (c.cogs_share || 0), 0);
      const wastage = customers.reduce((sum, c) => sum + (c.wastage_share || 0), 0);
      const rejection = customers.reduce((sum, c) => sum + (c.rejection_share || 0), 0);
      const commission = customers.reduce((sum, c) => sum + (c.commission || 0), 0);
      const invoices = customers.reduce((sum, c) => sum + (c.invoices || 0), 0);
      // Sum unique sales days across all customers (for vertical-level avg calc)
      const total_sales_days = customers.reduce((sum, c) => sum + (c.sales_days || 0), 0);
      // Use max sales days as proxy for days with any sales in this vertical
      const max_sales_days = Math.max(...customers.map(c => c.sales_days || 0), 1);
      
      // CORRECT FORMULAS:
      // Gross P/L = Sales - COGS - Wastage - Rejection
      const gross_profit = sales_amount - cogs - wastage - rejection;
      // Net P/L = Gross P/L - Commission
      const net_profit = gross_profit - commission;
      // GM% = Gross P/L / Sales * 100
      const gross_margin_pct = sales_amount > 0 ? (gross_profit / sales_amount * 100) : 0;
      // NM% = Net P/L / Sales * 100
      const net_margin_pct = sales_amount > 0 ? (net_profit / sales_amount * 100) : 0;
      // Profit per unit = Gross P/L / Qty
      const profit_per_unit = sales_qty > 0 ? (gross_profit / sales_qty) : 0;
      // Rejection % = Rejection / Sales * 100
      const rejection_pct = sales_amount > 0 ? (rejection / sales_amount * 100) : 0;
      // Avg Gross Profit/Day = Gross P/L / max_sales_days
      const avg_profit_per_day = max_sales_days > 0 ? (gross_profit / max_sales_days) : 0;
      
      return {
        count: customers.length,
        sales_amount,
        sales_qty,
        cogs,
        wastage,
        rejection,
        rejection_pct,
        commission,
        gross_profit,
        gross_margin_pct,
        net_profit,
        net_margin_pct,
        profit_per_unit,
        avg_profit_per_day,
        max_sales_days,
        invoices,
        customers: customers.map(c => {
          // Calculate correct values for each customer
          const cust_cogs = c.cogs_share || 0;
          const cust_wastage = c.wastage_share || 0;
          const cust_rejection = c.rejection_share || 0;
          const cust_commission = c.commission || 0;
          const cust_sales = c.sales_amount || 0;
          const cust_qty = c.sales_qty || 0;
          const cust_sales_days = c.sales_days || 1;
          
          // Use backend values directly for gross and net profit
          // Backend formula: gross = sales - cogs_share, net = gross - grn_loss - rejection - commission - variable_expenses
          // Wastage is display-only at customer level, not subtracted
          const cust_gross_profit = c.gross_profit || 0;
          const cust_net_profit = c.net_profit || 0;
          
          return {
            ...c,
            cogs: cust_cogs,
            wastage: cust_wastage,
            rejection: cust_rejection,
            rejection_pct: cust_sales > 0 ? (cust_rejection / cust_sales * 100) : 0,
            gross_profit: cust_gross_profit,
            gross_margin_pct: cust_sales > 0 ? (cust_gross_profit / cust_sales * 100) : 0,
            net_profit: cust_net_profit,
            net_margin_pct: cust_sales > 0 ? (cust_net_profit / cust_sales * 100) : 0,
            profit_per_unit: cust_qty > 0 ? (cust_gross_profit / cust_qty) : 0,
            sales_days: cust_sales_days,
            avg_sales_per_day: cust_sales / cust_sales_days
          };
        }).sort((a, b) => (b.sales_amount || 0) - (a.sales_amount || 0))
      };
    };
    
    return {
      qc: aggregateCustomers(qcCustomers),
      retail: aggregateCustomers(retailCustomers)
    };
  }, [customerPnl]);

  // Get comparison data for selected retailers - Must be before conditional return
  const comparisonData = useMemo(() => {
    if (selectedRetailers.length === 0) return [];
    return customerPnl
      .filter(c => selectedRetailers.includes(c.customer))
      .sort((a, b) => (b.sales_amount || 0) - (a.sales_amount || 0));
  }, [customerPnl, selectedRetailers]);

  // Toggle retailer selection for comparison
  const toggleRetailerSelection = (customerName) => {
    setSelectedRetailers(prev => 
      prev.includes(customerName)
        ? prev.filter(c => c !== customerName)
        : [...prev, customerName]
    );
  };

  if (loading) {
    return (
      <Layout title={t('app.dashboard')}>
        <div className="flex items-center justify-center h-64">
          <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-[#14532D]"></div>
        </div>
      </Layout>
    );
  }

  // Prepare pie chart data for expenses
  const variableExpenseData = Object.entries(expenses.variable_by_category || {}).map(([name, value]) => ({
    name, value
  }));
  const fixedExpenseData = Object.entries(expenses.fixed_by_category || {}).map(([name, value]) => ({
    name, value
  }));

  // Company Status Component for Layout header
  const companyStatusComponent = pnlData ? (
    <div className="flex items-center gap-3 flex-wrap">
      <div className="px-4 py-2 bg-gray-100 border border-gray-300 rounded-lg">
        <span className="text-sm font-bold text-gray-700 uppercase tracking-wide">Company Status</span>
      </div>
      <div className={`px-5 py-2 rounded-lg border-2 ${
        (summary.net_profit || 0) >= 0 
          ? 'bg-green-100 border-green-500' 
          : 'bg-red-100 border-red-500'
      }`}>
        <div className="flex flex-col items-center">
          <span className={`text-xl font-bold ${
            (summary.net_profit || 0) >= 0 ? 'text-green-700' : 'text-red-700'
          }`}>
            {(summary.net_profit || 0) < 0 ? '-' : '+'}₹{Math.abs(summary.net_profit || 0).toLocaleString()}
          </span>
          <span className={`text-xs font-medium ${
            (summary.net_profit || 0) >= 0 ? 'text-green-600' : 'text-red-600'
          }`}>
            {(summary.net_profit || 0) >= 0 ? '✓ Profitable' : '⚠ Cash Burn'}
          </span>
        </div>
      </div>
      {/* Cashflow box - actual bank-hit based. Same size as the Cash Burn
          box on the left; 3 preset buttons stack vertically to the right. */}
      <div className="flex items-stretch gap-1.5">
        <div
          data-testid="dashboard-cashflow-box"
          className={`px-5 py-2 rounded-lg border-2 flex items-center justify-center ${
            !cashflowData
              ? 'bg-gray-50 border-gray-300'
              : (cashflowData.net || 0) >= 0
                ? 'bg-blue-50 border-blue-500'
                : 'bg-orange-50 border-orange-500'
          }`}
          title={cashflowData
            ? `In: ₹${(cashflowData.inflows?.total || 0).toLocaleString()}  Out: ₹${(cashflowData.outflows?.total || 0).toLocaleString()}  (${cashflowRange.from} → ${cashflowRange.to})`
            : ''}
        >
          <div className="flex flex-col items-center">
            <span className={`text-xl font-bold ${
              !cashflowData
                ? 'text-gray-400'
                : (cashflowData.net || 0) >= 0
                  ? 'text-blue-700'
                  : 'text-orange-700'
            }`}>
              {cashflowLoading
                ? '…'
                : cashflowData
                  ? `${(cashflowData.net || 0) < 0 ? '-' : '+'}₹${Math.abs(cashflowData.net || 0).toLocaleString()}`
                  : '-'}
            </span>
            <span className={`text-xs font-medium ${
              !cashflowData
                ? 'text-gray-400'
                : (cashflowData.net || 0) >= 0
                  ? 'text-blue-600'
                  : 'text-orange-600'
            }`}>
              💰 Cashflow · {cashflowRange.label}
            </span>
          </div>
        </div>
        <div
          className="flex flex-col gap-1 justify-center"
          data-testid="dashboard-cashflow-preset-group"
        >
          {[
            { id: 'today', label: 'Today' },
            { id: 'yesterday', label: 'Yesterday' },
            { id: 'last7', label: 'Last 7 Days' },
            { id: 'last30', label: 'Last 30 Days' },
          ].map(p => (
            <button
              key={p.id}
              onClick={() => setCashflowPreset(p.id)}
              data-testid={`dashboard-cashflow-preset-${p.id}`}
              className={`text-[10px] leading-none px-2 py-1 rounded border transition-colors whitespace-nowrap ${
                cashflowPreset === p.id
                  ? 'bg-blue-600 text-white border-blue-600'
                  : 'bg-white text-gray-600 border-gray-300 hover:border-blue-400'
              }`}
            >
              {p.label}
            </button>
          ))}
        </div>
      </div>
    </div>
  ) : null;

  return (
    <Layout title={t('app.dashboard')} statusComponent={companyStatusComponent}>
      <div data-testid="pnl-dashboard">
        {/* Header with Date Filter */}
        <div className="flex flex-col md:flex-row justify-between items-start md:items-center gap-4 mb-4">
          <div>
            <h1 className="text-xl font-bold text-gray-900">Profit & Loss Dashboard</h1>
            <p className="text-sm text-gray-500">
              {formatDate(dateFrom)} - {formatDate(dateTo)}
            </p>
          </div>
          <div className="flex flex-wrap gap-2 items-center">
            <Input
              type="date"
              value={dateFrom}
              onChange={(e) => { setDateFrom(e.target.value); setCashflowPreset('custom'); }}
              className="w-36 h-8 text-sm"
            />
            <span className="text-gray-400">to</span>
            <Input
              type="date"
              value={dateTo}
              onChange={(e) => { setDateTo(e.target.value); setCashflowPreset('custom'); }}
              className="w-36 h-8 text-sm"
            />
            <Button variant="outline" size="sm" onClick={loadPnlData}>
              <RefreshCw size={14} className="mr-1" /> Refresh
            </Button>
            <Button 
              variant="default" 
              size="sm" 
              onClick={exportPnlToExcel}
              disabled={exportingExcel || !pnlData}
              className="bg-green-600 hover:bg-green-700 text-white"
              title="Export detailed P&L report to Excel for audit"
              data-testid="export-pnl-excel"
            >
              <FileSpreadsheet size={14} className="mr-1" />
              {exportingExcel ? 'Exporting...' : 'Export Excel'}
            </Button>
            <Button 
              variant="outline" 
              size="sm" 
              onClick={populateHindiNames}
              disabled={populatingHindi}
              className="border-purple-300 text-purple-600 hover:bg-purple-50"
              title="Update Hindi product names in database"
            >
              <Languages size={14} className="mr-1" />
              {populatingHindi ? 'Updating...' : 'Setup Hindi'}
            </Button>
            <Button 
              variant="outline" 
              size="sm" 
              onClick={populateMarathiNames}
              disabled={populatingMarathi}
              className="border-orange-300 text-orange-600 hover:bg-orange-50"
              title="Update Marathi product names in database"
            >
              <Languages size={14} className="mr-1" />
              {populatingMarathi ? 'Updating...' : 'Setup Marathi'}
            </Button>
            <Button 
              variant="outline" 
              size="sm" 
              onClick={populateReferralCodes}
              disabled={populatingReferrals}
              className="border-blue-300 text-blue-600 hover:bg-blue-50"
              title="Generate referral codes for retailers without one"
            >
              <Users size={14} className="mr-1" />
              {populatingReferrals ? 'Generating...' : 'Setup Referrals'}
            </Button>
            <Button 
              variant="outline" 
              size="sm" 
              onClick={runCogsBackfill}
              disabled={runningCogsBackfill}
              className="border-red-300 text-red-600 hover:bg-red-50"
              title="Recalculate Daily COGS data to fix wastage calculations"
              data-testid="run-cogs-backfill"
            >
              <Database size={14} className="mr-1" />
              {runningCogsBackfill ? cogsBackfillProgress : 'Fix COGS Data'}
            </Button>
          </div>
        </div>

        {/* Key P&L Summary Cards - Row 1 (4 cards) */}
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mb-3">
          {/* Sales */}
          <Card className="bg-gradient-to-br from-green-50 to-green-100 border-green-200">
            <CardContent className="p-3">
              <div className="flex items-center gap-2">
                <div className="p-2 bg-green-600 rounded-lg">
                  <ShoppingCart className="text-white" size={16} />
                </div>
                <div>
                  <p className="text-[10px] text-green-800 font-medium uppercase">Total Sales</p>
                  <p className="text-lg font-bold text-green-900">{formatCurrency(summary.total_sales - (summary.total_retail_rejection || 0))}</p>
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Purchase */}
          <Card className="bg-gradient-to-br from-orange-50 to-orange-100 border-orange-200">
            <CardContent className="p-3">
              <div className="flex items-center gap-2">
                <div className="p-2 bg-orange-600 rounded-lg">
                  <Package className="text-white" size={16} />
                </div>
                <div>
                  <p className="text-[10px] text-orange-800 font-medium uppercase">COGS</p>
                  <p className="text-lg font-bold text-orange-900">{formatCurrency(summary.total_cogs || summary.total_purchase)}</p>
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Wastage */}
          <Card className="bg-gradient-to-br from-red-50 to-red-100 border-red-200">
            <CardContent className="p-3">
              <div className="flex items-center gap-2">
                <div className="p-2 bg-red-600 rounded-lg">
                  <Trash2 className="text-white" size={16} />
                </div>
                <div>
                  <p className="text-[10px] text-red-800 font-medium uppercase">Wastage Loss</p>
                  <p className="text-lg font-bold text-red-900">{formatCurrency(summary.total_wastage_value)}</p>
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Gross Profit */}
          <Card className={`bg-gradient-to-br ${summary.gross_profit >= 0 ? 'from-emerald-50 to-emerald-100 border-emerald-200' : 'from-red-50 to-red-100 border-red-200'}`}>
            <CardContent className="p-3">
              <div className="flex items-center gap-2">
                <div className={`p-2 ${summary.gross_profit >= 0 ? 'bg-emerald-600' : 'bg-red-600'} rounded-lg`}>
                  {summary.gross_profit >= 0 ? <TrendingUp className="text-white" size={16} /> : <TrendingDown className="text-white" size={16} />}
                </div>
                <div>
                  <p className="text-[10px] font-medium uppercase" style={{ color: summary.gross_profit >= 0 ? '#065F46' : '#991B1B' }}>Gross Profit</p>
                  <p className="text-lg font-bold" style={{ color: summary.gross_profit >= 0 ? '#064E3B' : '#7F1D1D' }}>
                    {formatCurrency(summary.gross_profit)}
                  </p>
                  <p className="text-[10px]" style={{ color: summary.gross_profit >= 0 ? '#047857' : '#DC2626' }}>
                    {summary.gross_margin}% margin
                  </p>
                </div>
              </div>
            </CardContent>
          </Card>
        </div>

        {/* Key P&L Summary Cards - Row 2 (4 cards) */}
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4">
          {/* Variable Expenses */}
          <Card className="bg-gradient-to-br from-purple-50 to-purple-100 border-purple-200">
            <CardContent className="p-3">
              <div className="flex items-center gap-2">
                <div className="p-2 bg-purple-600 rounded-lg">
                  <Receipt className="text-white" size={16} />
                </div>
                <div>
                  <p className="text-[10px] text-purple-800 font-medium uppercase">Variable Exp</p>
                  <p className="text-lg font-bold text-purple-900">{formatCurrency(summary.total_variable_expenses)}</p>
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Fixed Expenses */}
          <Card className="bg-gradient-to-br from-orange-50 to-orange-100 border-orange-200">
            <CardContent className="p-3">
              <div className="flex items-center gap-2">
                <div className="p-2 bg-orange-600 rounded-lg">
                  <Building2 className="text-white" size={16} />
                </div>
                <div>
                  <p className="text-[10px] text-orange-800 font-medium uppercase">Fixed Exp</p>
                  <p className="text-lg font-bold text-orange-900">{formatCurrency(summary.total_fixed_expenses)}</p>
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Net Profit */}
          <Card className={`bg-gradient-to-br ${summary.net_profit >= 0 ? 'from-blue-50 to-blue-100 border-blue-200' : 'from-red-50 to-red-100 border-red-200'}`}>
            <CardContent className="p-3">
              <div className="flex items-center gap-2">
                <div className={`p-2 ${summary.net_profit >= 0 ? 'bg-blue-600' : 'bg-red-600'} rounded-lg`}>
                  <DollarSign className="text-white" size={16} />
                </div>
                <div>
                  <p className="text-[10px] font-medium uppercase" style={{ color: summary.net_profit >= 0 ? '#1E40AF' : '#991B1B' }}>Net Profit</p>
                  <p className="text-lg font-bold" style={{ color: summary.net_profit >= 0 ? '#1E3A8A' : '#7F1D1D' }}>
                    {formatCurrency(summary.net_profit)}
                  </p>
                  <p className="text-[10px]" style={{ color: summary.net_profit >= 0 ? '#2563EB' : '#DC2626' }}>
                    {summary.net_margin}% margin
                  </p>
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Daily Avg Profit */}
          <Card className={`bg-gradient-to-br ${dailyAvgProfit.total >= 0 ? 'from-indigo-50 to-indigo-100 border-indigo-200' : 'from-red-50 to-red-100 border-red-200'}`}>
            <CardContent className="p-3">
              <div className="flex items-center gap-2">
                <div className={`p-2 ${dailyAvgProfit.total >= 0 ? 'bg-indigo-600' : 'bg-red-600'} rounded-lg`}>
                  <Calculator className="text-white" size={16} />
                </div>
                <div>
                  <p className="text-[10px] font-medium uppercase" style={{ color: dailyAvgProfit.total >= 0 ? '#3730A3' : '#991B1B' }}>Daily Avg Profit</p>
                  <p className="text-lg font-bold" style={{ color: dailyAvgProfit.total >= 0 ? '#312E81' : '#7F1D1D' }}>
                    {formatCurrency(dailyAvgProfit.total)}
                  </p>
                  <p className="text-[10px]" style={{ color: dailyAvgProfit.total >= 0 ? '#4F46E5' : '#DC2626' }}>
                    {daysInRange} days
                  </p>
                </div>
              </div>
            </CardContent>
          </Card>
        </div>

        {/* Today's Quick Summary Widget */}
        {todaySummary && (
          <Card className="mb-4 border-l-4 border-l-[#14532D] bg-gradient-to-r from-green-50/50 to-white" data-testid="today-summary-widget">
            <CardContent className="py-4">
              <div className="flex items-center gap-2 mb-3">
                <Zap size={18} className="text-[#14532D]" />
                <h3 className="font-semibold text-gray-800">Today's Quick Summary</h3>
                <span className="text-xs text-gray-400 ml-auto">
                  {new Date().toLocaleDateString('en-IN', { weekday: 'short', day: '2-digit', month: 'short' })}
                </span>
              </div>
              
              <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-6 gap-3">
                {/* Today's Dispatches */}
                <div className="flex items-center gap-2 p-2 bg-white rounded-lg border">
                  <div className="p-1.5 bg-blue-100 rounded">
                    <Truck size={14} className="text-blue-600" />
                  </div>
                  <div>
                    <p className="text-[10px] text-gray-500 uppercase">Dispatches</p>
                    <p className="text-sm font-bold text-gray-800">{todaySummary.today_dispatches}</p>
                  </div>
                </div>

                {/* Dispatch Value */}
                <div className="flex items-center gap-2 p-2 bg-white rounded-lg border">
                  <div className="p-1.5 bg-green-100 rounded">
                    <DollarSign size={14} className="text-green-600" />
                  </div>
                  <div>
                    <p className="text-[10px] text-gray-500 uppercase">Dispatch ₹</p>
                    <p className="text-sm font-bold text-green-700">{formatCurrency(todaySummary.today_dispatch_value)}</p>
                  </div>
                </div>

                {/* Pending Indents */}
                <div className="flex items-center gap-2 p-2 bg-white rounded-lg border">
                  <div className="p-1.5 bg-orange-100 rounded">
                    <Clock size={14} className="text-orange-600" />
                  </div>
                  <div>
                    <p className="text-[10px] text-gray-500 uppercase">Pending</p>
                    <p className="text-sm font-bold text-orange-700">{todaySummary.pending_indents} indents</p>
                  </div>
                </div>

                {/* Today's Procurements */}
                <div className="flex items-center gap-2 p-2 bg-white rounded-lg border">
                  <div className="p-1.5 bg-purple-100 rounded">
                    <Package size={14} className="text-purple-600" />
                  </div>
                  <div>
                    <p className="text-[10px] text-gray-500 uppercase">Procurements</p>
                    <p className="text-sm font-bold text-gray-800">{todaySummary.today_procurements}</p>
                  </div>
                </div>

                {/* Procurement Value */}
                <div className="flex items-center gap-2 p-2 bg-white rounded-lg border">
                  <div className="p-1.5 bg-amber-100 rounded">
                    <ShoppingCart size={14} className="text-amber-600" />
                  </div>
                  <div>
                    <p className="text-[10px] text-gray-500 uppercase">Procure ₹</p>
                    <p className="text-sm font-bold text-amber-700">{formatCurrency(todaySummary.today_procurement_value)}</p>
                  </div>
                </div>

                {/* Top Selling Product Today */}
                <div className="flex items-center gap-2 p-2 bg-white rounded-lg border">
                  <div className="p-1.5 bg-emerald-100 rounded">
                    <TrendingUp size={14} className="text-emerald-600" />
                  </div>
                  <div className="overflow-hidden">
                    <p className="text-[10px] text-gray-500 uppercase">Top Product</p>
                    <p className="text-xs font-bold text-gray-800 truncate" title={todaySummary.top_products?.[0]?.name}>
                      {todaySummary.top_products?.[0]?.name || '-'}
                    </p>
                  </div>
                </div>
              </div>

              {/* Top Products Mini List */}
              {todaySummary.top_products?.length > 0 && (
                <div className="mt-3 pt-3 border-t">
                  <p className="text-[10px] text-gray-500 uppercase mb-2">Today's Top Selling Products</p>
                  <div className="flex flex-wrap gap-2">
                    {todaySummary.top_products.slice(0, 5).map((prod, idx) => (
                      <span 
                        key={idx} 
                        className="inline-flex items-center gap-1 px-2 py-1 bg-gray-100 rounded-full text-xs"
                        title={`${prod.qty} units • ₹${prod.amount.toLocaleString()}`}
                      >
                        <span className="w-4 h-4 rounded-full bg-[#14532D] text-white text-[10px] flex items-center justify-center">
                          {idx + 1}
                        </span>
                        <span className="font-medium truncate max-w-[100px]">{prod.name}</span>
                        <span className="text-gray-500">{prod.qty}</span>
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        )}

        {/* QC and Retail Sub-Dashboards - Full P&L Metrics */}
        {pnlData?.vertical_bifurcation && (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 mb-4">
            {/* Quick Commerce Dashboard */}
            <Card className="border-blue-200 bg-gradient-to-br from-blue-50 to-white">
              <CardHeader className="py-2 border-b border-blue-100">
                <CardTitle className="text-sm flex items-center gap-2 text-blue-800">
                  <div className="p-1.5 bg-blue-600 rounded">
                    <Zap className="text-white" size={14} />
                  </div>
                  Quick Commerce (QC)
                  <span className="ml-auto text-xs text-blue-600 font-normal">{pnlData.vertical_bifurcation.qc.percentage}% of total</span>
                </CardTitle>
              </CardHeader>
              <CardContent className="py-2">
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-center">
                  <div className="p-1.5 bg-blue-100/50 rounded">
                    <p className="text-[9px] text-blue-600 font-medium">SALES</p>
                    <p className="text-sm font-bold text-blue-900">{formatCurrency(pnlData.vertical_bifurcation.qc.sales)}</p>
                  </div>
                  <div className="p-1.5 bg-red-100/50 rounded">
                    <p className="text-[9px] text-red-600 font-medium">PURCHASE</p>
                    <p className="text-sm font-bold text-red-700">{formatCurrency(pnlData.vertical_bifurcation.qc.purchase)}</p>
                  </div>
                  <div className="p-1.5 bg-orange-100/50 rounded">
                    <p className="text-[9px] text-orange-600 font-medium">WASTAGE</p>
                    <p className="text-sm font-bold text-orange-700">{formatCurrency(pnlData.vertical_bifurcation.qc.wastage)}</p>
                  </div>
                  <div className="p-1.5 bg-pink-100/50 rounded">
                    <p className="text-[9px] text-pink-600 font-medium">GRN LOSS</p>
                    <p className="text-sm font-bold text-pink-700">{formatCurrency(pnlData.vertical_bifurcation.qc.grn_loss || 0)}</p>
                  </div>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-center mt-2">
                  <div className={`p-1.5 rounded ${pnlData.vertical_bifurcation.qc.gross_profit >= 0 ? 'bg-green-100/50' : 'bg-red-100/50'}`}>
                    <p className="text-[9px] text-gray-600 font-medium">GROSS PROFIT</p>
                    <p className={`text-sm font-bold ${pnlData.vertical_bifurcation.qc.gross_profit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                      {formatCurrency(pnlData.vertical_bifurcation.qc.gross_profit)}
                    </p>
                  </div>
                  <div className="p-1.5 bg-purple-100/50 rounded">
                    <p className="text-[9px] text-purple-600 font-medium">GROSS MARGIN %</p>
                    <p className="text-sm font-bold text-purple-700">{pnlData.vertical_bifurcation.qc.gross_margin_pct}%</p>
                  </div>
                  <div className="p-1.5 bg-gray-100/50 rounded relative group">
                    <div className="flex items-center justify-between">
                      <p className="text-[9px] text-gray-600 font-medium">VAR. EXP</p>
                      <button 
                        onClick={() => { setVarExpVertical('qc'); setShowVarExpModal(true); }}
                        className="p-0.5 hover:bg-gray-200 rounded opacity-0 group-hover:opacity-100 transition-opacity"
                        title="View breakdown"
                      >
                        <Eye size={12} className="text-gray-500" />
                      </button>
                    </div>
                    <p className="text-sm font-bold text-gray-700">{formatCurrency(pnlData.vertical_bifurcation.qc.variable_exp)}</p>
                  </div>
                  <div className={`p-1.5 rounded ${(pnlData.vertical_bifurcation.qc.gross_profit - pnlData.vertical_bifurcation.qc.variable_exp) >= 0 ? 'bg-green-100/50' : 'bg-red-100/50'}`}>
                    <p className="text-[9px] text-gray-600 font-medium">CONTRIBUTION</p>
                    <p className={`text-sm font-bold ${(pnlData.vertical_bifurcation.qc.gross_profit - pnlData.vertical_bifurcation.qc.variable_exp) >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                      {formatCurrency(pnlData.vertical_bifurcation.qc.gross_profit - pnlData.vertical_bifurcation.qc.variable_exp)}
                    </p>
                  </div>
                </div>
                <div className="flex justify-between mt-2 pt-2 border-t border-blue-100 text-xs text-blue-700">
                  <span>Qty: {(pnlData.vertical_bifurcation.qc.qty || 0).toLocaleString()}</span>
                  <span>Orders: {pnlData.vertical_bifurcation.qc.orders || 0}</span>
                </div>
                {/* Receivables Row */}
                <div className="grid grid-cols-3 gap-2 text-center mt-2 pt-2 border-t border-blue-100">
                  <div className="p-1.5 bg-indigo-100/50 rounded">
                    <p className="text-[9px] text-indigo-600 font-medium">NET RECEIVABLE</p>
                    <p className="text-sm font-bold text-indigo-700">{formatCurrency(qcReceivables.total)}</p>
                  </div>
                  <div className="p-1.5 bg-green-100/50 rounded">
                    <p className="text-[9px] text-green-600 font-medium">PAYMENTS</p>
                    <p className="text-sm font-bold text-green-700">{formatCurrency(qcReceivables.received)}</p>
                  </div>
                  <div className="p-1.5 bg-amber-100/50 rounded">
                    <p className="text-[9px] text-amber-600 font-medium">PENDING</p>
                    <p className="text-sm font-bold text-amber-700">{formatCurrency(qcReceivables.pending)}</p>
                  </div>
                </div>
              </CardContent>
            </Card>

            {/* Retail Dashboard */}
            <Card className="border-emerald-200 bg-gradient-to-br from-emerald-50 to-white">
              <CardHeader className="py-2 border-b border-emerald-100">
                <CardTitle className="text-sm flex items-center gap-2 text-emerald-800">
                  <div className="p-1.5 bg-emerald-600 rounded">
                    <ShoppingCart className="text-white" size={14} />
                  </div>
                  Retail
                  <span className="ml-auto text-xs text-emerald-600 font-normal">{pnlData.vertical_bifurcation.retail.percentage}% of total</span>
                </CardTitle>
              </CardHeader>
              <CardContent className="py-2">
                <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2 text-center">
                  <div className="p-1.5 bg-emerald-100/50 rounded">
                    <p className="text-[9px] text-emerald-600 font-medium">SALES</p>
                    <p className="text-sm font-bold text-emerald-900">{formatCurrency(pnlData.vertical_bifurcation.retail.sales - (pnlData.vertical_bifurcation.retail.rejection || 0))}</p>
                  </div>
                  <div className="p-1.5 bg-red-100/50 rounded">
                    <p className="text-[9px] text-red-600 font-medium">PURCHASE</p>
                    <p className="text-sm font-bold text-red-700">{formatCurrency(pnlData.vertical_bifurcation.retail.purchase - (pnlData.vertical_bifurcation.retail.rejection_cogs || 0))}</p>
                  </div>
                  <div className="p-1.5 bg-orange-100/50 rounded">
                    <p className="text-[9px] text-orange-600 font-medium">WASTAGE</p>
                    <p className="text-sm font-bold text-orange-700">{formatCurrency(pnlData.vertical_bifurcation.retail.wastage)}</p>
                  </div>
                  <div className="p-1.5 bg-amber-100/50 rounded">
                    <p className="text-[9px] text-amber-600 font-medium">COMMISSION</p>
                    <p className="text-sm font-bold text-amber-700">{formatCurrency(pnlData.vertical_bifurcation.retail.commission || 0)}</p>
                  </div>
                  <div className="p-1.5 bg-rose-100/50 rounded col-span-2 sm:col-span-1">
                    <p className="text-[9px] text-rose-600 font-medium">REJECTION (COGS)</p>
                    <p className="text-sm font-bold text-rose-700">{formatCurrency(Math.round(pnlData.vertical_bifurcation.retail.rejection_cogs || 0))}</p>
                  </div>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-center mt-2">
                  <div className={`p-1.5 rounded ${pnlData.vertical_bifurcation.retail.gross_profit >= 0 ? 'bg-green-100/50' : 'bg-red-100/50'}`}>
                    <p className="text-[9px] text-gray-600 font-medium">GROSS PROFIT</p>
                    <p className={`text-sm font-bold ${pnlData.vertical_bifurcation.retail.gross_profit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                      {formatCurrency(pnlData.vertical_bifurcation.retail.gross_profit)}
                    </p>
                  </div>
                  <div className="p-1.5 bg-purple-100/50 rounded">
                    <p className="text-[9px] text-purple-600 font-medium">GROSS MARGIN %</p>
                    <p className="text-sm font-bold text-purple-700">{pnlData.vertical_bifurcation.retail.gross_margin_pct}%</p>
                  </div>
                  <div className="p-1.5 bg-gray-100/50 rounded relative group">
                    <div className="flex items-center justify-between">
                      <p className="text-[9px] text-gray-600 font-medium">VAR. EXP</p>
                      <button 
                        onClick={() => { setVarExpVertical('retail'); setShowVarExpModal(true); }}
                        className="p-0.5 hover:bg-gray-200 rounded opacity-0 group-hover:opacity-100 transition-opacity"
                        title="View breakdown"
                      >
                        <Eye size={12} className="text-gray-500" />
                      </button>
                    </div>
                    <p className="text-sm font-bold text-gray-700">{formatCurrency(pnlData.vertical_bifurcation.retail.variable_exp)}</p>
                  </div>
                  <div className={`p-1.5 rounded ${(pnlData.vertical_bifurcation.retail.gross_profit - pnlData.vertical_bifurcation.retail.variable_exp) >= 0 ? 'bg-green-100/50' : 'bg-red-100/50'}`}>
                    <p className="text-[9px] text-gray-600 font-medium">CONTRIBUTION</p>
                    <p className={`text-sm font-bold ${(pnlData.vertical_bifurcation.retail.gross_profit - pnlData.vertical_bifurcation.retail.variable_exp) >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                      {formatCurrency(pnlData.vertical_bifurcation.retail.gross_profit - pnlData.vertical_bifurcation.retail.variable_exp)}
                    </p>
                  </div>
                </div>
                <div className="flex justify-between mt-2 pt-2 border-t border-emerald-100 text-xs text-emerald-700">
                  <span>Qty: {(pnlData.vertical_bifurcation.retail.qty || 0).toLocaleString()}</span>
                  <span>Orders: {pnlData.vertical_bifurcation.retail.orders || 0}</span>
                </div>
                {/* Receivables Row */}
                <div className="grid grid-cols-3 gap-2 text-center mt-2 pt-2 border-t border-emerald-100">
                  <div className="p-1.5 bg-indigo-100/50 rounded">
                    <p className="text-[9px] text-indigo-600 font-medium">NET RECEIVABLE</p>
                    <p className="text-sm font-bold text-indigo-700">{formatCurrency(retailReceivables.total)}</p>
                  </div>
                  <div className="p-1.5 bg-green-100/50 rounded">
                    <p className="text-[9px] text-green-600 font-medium">PAYMENTS</p>
                    <p className="text-sm font-bold text-green-700">{formatCurrency(retailReceivables.received)}</p>
                  </div>
                  <div className="p-1.5 bg-amber-100/50 rounded">
                    <p className="text-[9px] text-amber-600 font-medium">PENDING</p>
                    <p className="text-sm font-bold text-amber-700">{formatCurrency(retailReceivables.pending)}</p>
                  </div>
                </div>
              </CardContent>
            </Card>
          </div>
        )}

        {/* Tabs */}
        <div className="flex gap-2 mb-4 border-b pb-2">
          {[
            { key: 'overview', label: 'Overview', icon: '📊' },
            { key: 'customers', label: 'Customers', icon: '👥' },
            { key: 'products', label: 'Products', icon: '📦' },
            { key: 'costs', label: 'Costs', icon: '💰' },
            { key: 'cogs', label: 'COGS', icon: '📋' }
          ].map(tab => (
            <Button
              key={tab.key}
              variant={activeTab === tab.key ? 'default' : 'ghost'}
              size="sm"
              onClick={() => setActiveTab(tab.key)}
              className={activeTab === tab.key ? 'bg-[#14532D]' : ''}
            >
              {tab.label}
            </Button>
          ))}
        </div>

        {/* Tab Content */}
        {activeTab === 'overview' && (
          <div className="space-y-4">
            {/* Daily P&L Table - Multi-Level Expandable - AT THE TOP */}
            <Card>
              <CardHeader className="py-3">
                <CardTitle className="text-sm flex items-center justify-between">
                  <span>Daily P&L Breakdown</span>
                  <span className="text-[10px] font-normal text-gray-500">Date → QC/Retail → Customer → Products</span>
                </CardTitle>
                <div className="flex gap-1 mt-1">
                  {[
                    { key: 'all', label: 'All' },
                    { key: 'qc', label: 'QC' },
                    { key: 'retail', label: 'Retail' },
                  ].map(tab => (
                    <Button
                      key={tab.key}
                      variant={pnlOverviewViewMode === tab.key ? 'default' : 'ghost'}
                      size="sm"
                      onClick={(e) => {
                        e.stopPropagation();
                        setPnlOverviewViewMode(tab.key);
                        setExpandedDates({});
                        setExpandedVerticals({});
                        setExpandedCustomers({});
                      }}
                      className={`text-xs h-6 px-2 ${pnlOverviewViewMode === tab.key ? 'bg-[#14532D]' : ''}`}
                    >
                      {tab.label}
                    </Button>
                  ))}
                </div>
              </CardHeader>
              <CardContent className="p-0">
                <div className="overflow-x-auto max-h-[70vh] overflow-y-auto">
                  <table className="w-full text-xs">
                    <thead className="bg-gray-50 border-b sticky top-0 z-10">
                      <tr>
                        <th className="p-2 text-center font-medium text-gray-500 w-10 bg-gray-50">#</th>
                        <th className="p-2 text-left font-medium text-gray-500 w-8 bg-gray-50"></th>
                        <th className="p-2 text-left font-medium text-gray-500 bg-gray-50">DATE / VERTICAL / CUSTOMER</th>
                        <th className="p-2 text-right font-medium text-gray-500 bg-gray-50">SALES</th>
                        <th className="p-2 text-right font-medium text-gray-500 bg-gray-50">QTY</th>
                        <th className="p-2 text-right font-medium text-green-600 text-[10px] bg-gray-50">SP/Kg</th>
                        <th className="p-2 text-right font-medium text-gray-500 bg-gray-50">PURCHASE</th>
                        <th className="p-2 text-right font-medium text-orange-600 text-[10px] bg-gray-50">PP/Kg</th>
                        <th className="p-2 text-right font-medium text-gray-500 bg-gray-50">WASTAGE</th>
                        <th className="p-2 text-right font-medium text-red-500 bg-gray-50">REJECTION</th>
                        <th className="p-2 text-right font-medium text-amber-600 bg-gray-50">COMMISSION</th>
                        <th className="p-2 text-right font-medium text-indigo-600 bg-gray-50" data-testid="dpl-transport-header">TRANSPORT</th>
                        <th className="p-2 text-right font-medium text-gray-500 bg-gray-50">GROSS P/L</th>
                        <th className="p-2 text-right font-medium text-gray-500 bg-gray-50">GM %</th>
                        <th className="p-2 text-right font-medium text-gray-500 bg-gray-50">₹/UNIT</th>
                        {pnlOverviewViewMode === 'retail' && (
                          <th
                            className="p-2 text-right font-medium text-indigo-600 bg-gray-50"
                            title="Gross P/L divided by number of retailers who received orders that day"
                            data-testid="dpl-retail-pl-per-retailer-header"
                          >
                            P&L/RETAILER
                          </th>
                        )}
                      </tr>
                    </thead>
                    <tbody>
                      {dailyPnl.length === 0 ? (
                        <tr>
                          <td colSpan={pnlOverviewViewMode === 'retail' ? 16 : 15} className="p-4 text-center text-gray-400">No data</td>
                        </tr>
                      ) : (
                        dailyPnl.map((day, dayIdx) => {
                          // Group line items by vertical and customer
                          const qcItems = (day.line_items || []).filter(i => i.customer_type === 'QC');
                          const retailItems = (day.line_items || []).filter(i => i.customer_type !== 'QC');
                          
                          // QC aggregates
                          const qcSales = qcItems.reduce((sum, i) => sum + (i.revenue || 0), 0);
                          const qcQty = qcItems.reduce((sum, i) => sum + (i.supplied_qty || 0), 0);
                          const qcPurchase = qcItems.reduce((sum, i) => sum + (i.cogs || 0), 0);
                          const qcWastage = qcItems.reduce((sum, i) => sum + (i.wastage_value || 0), 0);
                          const qcGross = qcSales - qcPurchase - qcWastage;
                          const qcMargin = qcSales > 0 ? (qcGross / qcSales * 100) : 0;
                          
                          // Retail aggregates - use NET values from API (after rejections)
                          // retail_net_sales = retail_gross_mrp - retail_rejection (MRP)
                          // retail_net_cogs = retail_cogs - retail_rejection_cogs (purchase price)
                          const retailGrossSales = day.retail_gross_mrp || day.retail_sales || retailItems.reduce((sum, i) => sum + (i.revenue || 0), 0);
                          const retailNetSales = day.retail_net_sales || Math.max(0, retailGrossSales - (day.retail_rejection || 0));
                          const retailQty = retailItems.reduce((sum, i) => sum + (i.supplied_qty || 0), 0);
                          const retailGrossCogs = day.retail_cogs || retailItems.reduce((sum, i) => sum + (i.cogs || 0), 0);
                          const retailNetCogs = day.retail_net_cogs || Math.max(0, retailGrossCogs - (day.retail_rejection_cogs || 0));
                          const retailWastage = retailItems.reduce((sum, i) => sum + (i.wastage_value || 0), 0);
                          // Rejection at MRP (for display) and COGS (for P&L)
                          const retailRejectionMRP = Math.round(day.retail_rejection || 0);
                          const retailRejectionCOGS = Math.round(day.retail_rejection_cogs || 0);
                          const retailCommission = Math.round(day.retail_commission || 0);
                          // Transport = retail Transportation expenses attributed to this day.
                          // Pulled out of Variable Expenses for display; VE total and company
                          // Net Profit still account for it exactly once.
                          const retailTransport = Math.round(day.retail_transport || 0);
                          // Gross P/L = Net Sales - Net COGS - Rejection COGS - Wastage - Commission - Transport
                          // Rejection COGS is deducted as a separate line item
                          const retailGross = Math.round(retailNetSales - retailNetCogs - retailRejectionCOGS - retailWastage - retailCommission - retailTransport);
                          const retailMargin = retailNetSales > 0 ? (retailGross / retailNetSales * 100) : 0;

                          // Day total (rejection, commission and transport only apply to retail)
                          // Calculate day purchase from line items COGS, not procurement
                          // Use NET values for retail to reflect only what was actually sold
                          const dayPurchase = Math.round(qcPurchase + retailNetCogs);
                          const unsoldWastage = day.unsold_wastage_total || 0;
                          const dayWastage = Math.round(qcWastage + retailWastage + unsoldWastage);
                          // Day sales should also use net retail sales
                          const dayNetSales = Math.round(qcSales + retailNetSales);
                          const dayCommission = retailCommission;
                          const dayTransport = retailTransport;
                          // All-view Day row = Σ retailer headers + QC (user ask, Dec 2026).
                          // Profit = Day Net Sales − Day Net COGS − Rejection COGS − Wastage − Commission − Transport
                          // The Rejection COGS deduction was previously missing here, which is
                          // what made the All view appear to over-count profit by the day's
                          // retail rejection COGS value.
                          const dayGrossWithDeductions = Math.round(
                            dayNetSales - dayPurchase - retailRejectionCOGS - dayWastage - dayCommission - dayTransport
                          );
                          const dayMarginWithDeductions = dayNetSales > 0 ? (dayGrossWithDeductions / dayNetSales * 100) : 0;
                          
                          // Group by customer within each vertical
                          const qcByCustomer = qcItems.reduce((acc, item) => {
                            if (!acc[item.customer]) acc[item.customer] = [];
                            acc[item.customer].push(item);
                            return acc;
                          }, {});
                          
                          const retailByCustomer = retailItems.reduce((acc, item) => {
                            if (!acc[item.customer]) acc[item.customer] = [];
                            acc[item.customer].push(item);
                            return acc;
                          }, {});
                          
                          // Three-way view mode rendering
                          if (pnlOverviewViewMode === 'qc') {
                            // QC-ONLY PATH
                            if (qcItems.length === 0) return null;
                            const qcProfitPerUnit = qcQty > 0 ? (qcGross / qcQty) : 0;
                            return (
                              <React.Fragment key={`qc-${dayIdx}`}>
                                {/* L1 QC date row */}
                                <tr 
                                  className="border-b hover:bg-blue-50 cursor-pointer bg-white"
                                  onClick={() => toggleDateExpand(day.date)}
                                >
                                  <td className="p-2 text-center text-gray-500">{dayIdx + 1}</td>
                                  <td className="p-2 text-center">
                                    {expandedDates[day.date] ? <ChevronDown size={14} className="text-blue-500" /> : <ChevronRight size={14} className="text-blue-500" />}
                                  </td>
                                  <td className="p-2 font-semibold text-blue-800 align-middle whitespace-nowrap">
                                    <div className="flex items-center gap-2">
                                      <Zap size={12} className="text-blue-600 shrink-0" />
                                      <span>{formatDate(day.date)}</span>
                                    </div>
                                    <div className="pl-5 leading-tight">
                                      <span className="text-[10px] font-normal text-blue-500">({Object.keys(qcByCustomer).length} customers)</span>
                                    </div>
                                  </td>
                                  <td className="p-2 text-right text-blue-700 font-medium">₹{qcSales.toLocaleString()}</td>
                                  <td className="p-2 text-right text-blue-600">{qcQty.toLocaleString()}</td>
                                  <td className="p-2 text-right text-gray-400">-</td>
                                  <td className="p-2 text-right text-orange-600">
                                    ₹{qcPurchase.toLocaleString()}
                                    {qcSales > 0 && qcPurchase > 0 && (
                                      <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(qcPurchase / qcSales * 100)}`}>({(qcPurchase / qcSales * 100).toFixed(1)}%)</span>
                                    )}
                                  </td>
                                  <td className="p-2 text-right text-gray-400">-</td>
                                  <td className="p-2 text-right text-red-600">
                                    ₹{qcWastage.toLocaleString()}
                                    {qcPurchase > 0 && qcWastage > 0 && (
                                      <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((qcWastage + qcPurchase) > 0 ? qcWastage / (qcWastage + qcPurchase) * 100 : 0)}`}>({((qcWastage + qcPurchase) > 0 ? qcWastage / (qcWastage + qcPurchase) * 100 : 0).toFixed(1)}%)</span>
                                    )}
                                  </td>
                                  <td className="p-2 text-right text-gray-400">—</td>
                                  <td className="p-2 text-right text-gray-400">—</td>
                                  <td className="p-2 text-right text-gray-400" data-testid={`dpl-qc-transport-${day.date}`}>—</td>
                                  <td className={`p-2 text-right font-semibold ${qcGross >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                    {qcGross >= 0 ? '' : '-'}₹{Math.abs(qcGross).toLocaleString()}
                                  </td>
                                  <td className="p-2 text-right">
                                    <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${qcMargin >= 0 ? 'bg-blue-100 text-blue-700' : 'bg-red-100 text-red-700'}`}>
                                      {qcMargin.toFixed(1)}%
                                    </span>
                                  </td>
                                  <td className={`p-2 text-right font-medium ${qcProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                    {qcQty > 0 ? `${qcProfitPerUnit >= 0 ? '' : '-'}₹${Math.abs(qcProfitPerUnit).toFixed(1)}` : '-'}
                                  </td>
                                </tr>
                                {/* L3 QC customers when date is expanded */}
                                {expandedDates[day.date] && Object.entries(qcByCustomer).map(([customer, items]) => {
                                  const custSales = items.reduce((sum, i) => sum + (i.revenue || 0), 0);
                                  const custQty = items.reduce((sum, i) => sum + (i.supplied_qty || 0), 0);
                                  const custPurchase = items.reduce((sum, i) => sum + (i.cogs || 0), 0);
                                  const custWastage = items.reduce((sum, i) => sum + (i.wastage_value || 0), 0);
                                  const custGross = custSales - custPurchase - custWastage;
                                  const custMargin = custSales > 0 ? (custGross / custSales * 100) : 0;
                                  const custProfitPerUnit = custQty > 0 ? (custGross / custQty) : 0;
                                  const custKey = `${day.date}_QC_${customer}`;
                                  const sortedItems = [...items].sort((a, b) => (b.gross_margin || 0) - (a.gross_margin || 0));
                                  
                                  return (
                                    <React.Fragment key={custKey}>
                                      <tr 
                                        className="border-b bg-blue-100/50 hover:bg-blue-100 cursor-pointer"
                                        onClick={() => toggleCustomerExpand(custKey)}
                                      >
                                        <td className="p-2 text-center"></td>
                                        <td className="p-2 text-center pl-6">
                                          {expandedCustomers[custKey] ? <ChevronDown size={10} className="text-blue-400" /> : <ChevronRight size={10} className="text-blue-400" />}
                                        </td>
                                        <td className="p-2 pl-6">
                                          <span className="text-sm font-medium text-blue-700">{customer}</span>
                                          <span className="ml-2 text-xs text-gray-400">({items.length} items)</span>
                                        </td>
                                        <td className="p-2 text-right text-blue-600 text-sm">₹{custSales.toLocaleString()}</td>
                                        <td className="p-2 text-right text-gray-600 text-sm">{custQty.toLocaleString()}</td>
                                        <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                        <td className="p-2 text-right text-orange-500 text-sm">
                                          ₹{custPurchase.toLocaleString()}
                                          {custSales > 0 && custPurchase > 0 && (
                                            <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(custPurchase / custSales * 100)}`}>({(custPurchase / custSales * 100).toFixed(1)}%)</span>
                                          )}
                                        </td>
                                        <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                        <td className="p-2 text-right text-red-500 text-sm">
                                          ₹{custWastage.toLocaleString()}
                                          {custPurchase > 0 && custWastage > 0 && (
                                            <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((custWastage + custPurchase) > 0 ? custWastage / (custWastage + custPurchase) * 100 : 0)}`}>({((custWastage + custPurchase) > 0 ? custWastage / (custWastage + custPurchase) * 100 : 0).toFixed(1)}%)</span>
                                          )}
                                        </td>
                                        <td className="p-2 text-right text-gray-400 text-sm">—</td>
                                        <td className="p-2 text-right text-gray-400 text-sm">—</td>
                                        <td className="p-2 text-right text-gray-400 text-sm">—</td>
                                        <td className={`p-2 text-right text-sm font-semibold ${custGross >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                          {custGross >= 0 ? '' : '-'}₹{Math.abs(custGross).toLocaleString()}
                                        </td>
                                        <td className="p-2 text-right">
                                          <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${custMargin >= 20 ? 'bg-green-100 text-green-700' : custMargin >= 0 ? 'bg-yellow-100 text-yellow-700' : 'bg-red-100 text-red-700'}`}>
                                            {custMargin.toFixed(1)}%
                                          </span>
                                        </td>
                                        <td className={`p-2 text-right text-sm font-medium ${custProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                          {custProfitPerUnit >= 0 ? '' : '-'}₹{Math.abs(custProfitPerUnit).toFixed(1)}
                                        </td>
                                      </tr>
                                      {/* Level 4: Product/Item Details */}
                                      {expandedCustomers[custKey] && sortedItems.map((item, iidx) => {
                                        const itemGross = item.gross_profit || 0;
                                        const itemProfitPerUnit = item.supplied_qty > 0 ? (itemGross / item.supplied_qty) : 0;
                                        const itemGM = item.gross_margin || 0;
                                        const itemSPKg = item.selling_price_per_kg || (item.supplied_kg > 0 ? item.revenue / item.supplied_kg : 0);
                                        const itemPPKg = item.purchase_price_per_kg || (item.supplied_kg > 0 ? item.cogs / item.supplied_kg : 0);
                                        
                                        return (
                                          <tr key={iidx} className="border-b bg-white hover:bg-gray-50">
                                            <td className="p-2 pl-10"></td>
                                            <td className="p-2 pl-10"></td>
                                            <td className="p-2 pl-10">
                                              <span className="text-sm text-gray-800 font-medium">{item.product}</span>
                                              <span className="ml-1.5 text-xs text-gray-400">{item.unit}</span>
                                            </td>
                                            <td className="p-2 text-right text-green-600 text-sm">₹{item.revenue.toLocaleString()}</td>
                                            <td className="p-2 text-right text-gray-600 text-sm">{item.supplied_qty}</td>
                                            <td className="p-2 text-right text-green-700 text-sm font-medium">₹{itemSPKg.toFixed(1)}</td>
                                            <td className="p-2 text-right text-orange-500 text-sm">₹{item.cogs.toLocaleString()}</td>
                                            <td className="p-2 text-right text-orange-700 text-sm font-medium">₹{itemPPKg.toFixed(1)}</td>
                                            <td className="p-2 text-right text-red-500 text-sm">₹{item.wastage_value.toLocaleString()}</td>
                                            <td className="p-2 text-right text-gray-400 text-sm">—</td>
                                            <td className="p-2 text-right text-gray-400 text-sm">—</td>
                                            <td className="p-2 text-right text-gray-400 text-sm">—</td>
                                            <td className={`p-2 text-right text-sm font-semibold ${itemGross >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                              ₹{itemGross.toLocaleString()}
                                            </td>
                                            <td className="p-2 text-right">
                                              <span className={`px-1.5 py-0.5 rounded text-xs font-bold ${itemGM >= 20 ? 'bg-green-100 text-green-800' : itemGM >= 0 ? 'bg-yellow-100 text-yellow-800' : 'bg-red-100 text-red-800'}`}>
                                                {itemGM}%
                                              </span>
                                            </td>
                                            <td className={`p-2 text-right text-sm font-bold ${itemProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                              ₹{itemProfitPerUnit.toFixed(1)}
                                            </td>
                                          </tr>
                                        );
                                      })}
                                    </React.Fragment>
                                  );
                                })}
                              </React.Fragment>
                            );
                          }
                          
                          if (pnlOverviewViewMode === 'retail') {
                            // RETAIL-ONLY PATH
                            if (retailItems.length === 0 && (!day.unsold_wastage || day.unsold_wastage.length === 0)) return null;
                            const retailProfitPerUnit = retailQty > 0 ? (retailGross / retailQty) : 0;
                            return (
                              <React.Fragment key={`retail-${dayIdx}`}>
                                {/* L1 Retail date row */}
                                <tr 
                                  className="border-b hover:bg-emerald-50 cursor-pointer bg-white"
                                  onClick={() => toggleDateExpand(day.date)}
                                >
                                  <td className="p-2 text-center text-gray-500">{dayIdx + 1}</td>
                                  <td className="p-2 text-center">
                                    {expandedDates[day.date] ? <ChevronDown size={14} className="text-emerald-500" /> : <ChevronRight size={14} className="text-emerald-500" />}
                                  </td>
                                  <td className="p-2 font-semibold text-emerald-800 align-middle whitespace-nowrap">
                                    <div className="flex items-center gap-2">
                                      <ShoppingCart size={12} className="text-emerald-600 shrink-0" />
                                      <span>{formatDate(day.date)}</span>
                                    </div>
                                    <div className="pl-5 flex items-center gap-2 leading-tight">
                                      <span className="text-[10px] font-normal text-emerald-500">({Object.keys(retailByCustomer).length} customers)</span>
                                      {retailRejectionMRP > 0 && (
                                        <span className="text-[9px] font-normal text-red-500">Net of ₹{retailRejectionMRP.toLocaleString()} rejection</span>
                                      )}
                                    </div>
                                  </td>
                                  <td className="p-2 text-right text-emerald-700 font-medium">₹{Math.round(retailNetSales).toLocaleString()}</td>
                                  <td className="p-2 text-right text-emerald-600">{retailQty.toLocaleString()}</td>
                                  <td className="p-2 text-right text-gray-400">-</td>
                                  <td className="p-2 text-right text-orange-600">
                                    ₹{Math.round(retailNetCogs).toLocaleString()}
                                    {retailNetSales > 0 && retailNetCogs > 0 && (
                                      <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(retailNetCogs / retailNetSales * 100)}`}>({(retailNetCogs / retailNetSales * 100).toFixed(1)}%)</span>
                                    )}
                                  </td>
                                  <td className="p-2 text-right text-gray-400">-</td>
                                  <td className="p-2 text-right text-red-600">
                                    ₹{retailWastage.toLocaleString()}
                                    {retailNetCogs > 0 && retailWastage > 0 && (
                                      <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((retailWastage + retailNetCogs) > 0 ? retailWastage / (retailWastage + retailNetCogs) * 100 : 0)}`}>({((retailWastage + retailNetCogs) > 0 ? retailWastage / (retailWastage + retailNetCogs) * 100 : 0).toFixed(1)}%)</span>
                                    )}
                                  </td>
                                  <td className="p-2 text-right text-red-500">{retailRejectionCOGS > 0 ? `₹${retailRejectionCOGS.toLocaleString()}` : '-'}</td>
                                  <td className="p-2 text-right text-amber-600">
                                    {retailCommission > 0 ? (
                                      <>
                                        -₹{retailCommission.toLocaleString()}
                                        {retailNetSales > 0 && (
                                          <span className="ml-1 text-[9px] text-gray-500">({(retailCommission / retailNetSales * 100).toFixed(1)}%)</span>
                                        )}
                                      </>
                                    ) : '-'}
                                  </td>
                                  <td className="p-2 text-right text-indigo-600" data-testid={`dpl-retail-transport-${day.date}`}>
                                    {retailTransport > 0 ? (
                                      <>
                                        -₹{retailTransport.toLocaleString()}
                                        {retailNetSales > 0 && (
                                          <span className="ml-1 text-[9px] text-gray-500">({(retailTransport / retailNetSales * 100).toFixed(1)}%)</span>
                                        )}
                                      </>
                                    ) : '-'}
                                  </td>
                                  <td className={`p-2 text-right font-semibold ${retailGross >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                    {retailGross >= 0 ? '' : '-'}₹{Math.abs(retailGross).toLocaleString()}
                                  </td>
                                  <td className="p-2 text-right">
                                    <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${retailMargin >= 0 ? 'bg-emerald-100 text-emerald-700' : 'bg-red-100 text-red-700'}`}>
                                      {retailMargin.toFixed(1)}%
                                    </span>
                                  </td>
                                  <td className={`p-2 text-right font-medium ${retailProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                    {retailQty > 0 ? `${retailProfitPerUnit >= 0 ? '' : '-'}₹${Math.abs(retailProfitPerUnit).toFixed(1)}` : '-'}
                                  </td>
                                  {/* P&L per Retailer = Gross P/L divided by count of retail customers who received orders this day */}
                                  {(() => {
                                    const retailerCount = Object.keys(retailByCustomer).length;
                                    const plPerRetailer = retailerCount > 0 ? (retailGross / retailerCount) : 0;
                                    return (
                                      <td
                                        className={`p-2 text-right font-semibold ${plPerRetailer >= 0 ? 'text-green-700' : 'text-red-700'}`}
                                        data-testid={`dpl-retail-pl-per-retailer-${day.date}`}
                                        title={retailerCount > 0 ? `${retailGross >= 0 ? '' : '-'}₹${Math.abs(retailGross).toLocaleString()} ÷ ${retailerCount} retailer${retailerCount === 1 ? '' : 's'}` : 'No retailers received orders today'}
                                      >
                                        {retailerCount > 0
                                          ? `${plPerRetailer >= 0 ? '' : '-'}₹${Math.abs(Math.round(plPerRetailer)).toLocaleString()}`
                                          : '-'}
                                      </td>
                                    );
                                  })()}
                                </tr>
                                {/* L3 Retail customers when date is expanded */}
                                {expandedDates[day.date] && (
                                  <>
                                    {Object.entries(retailByCustomer).map(([customer, items]) => {
                                      // Retailer header rows now sum the retailer's product rows for
                                      // every column (user ask, Dec 2026). Previously the rejection
                                      // COGS came from rejection_by_date_retailer and was combined
                                      // with gross revenue, which stopped the header from equalling
                                      // Σ product rows whenever a rejection could not be matched to
                                      // a dispatched line.
                                      const custGrossSales   = items.reduce((sum, i) => sum + (i.revenue || 0), 0);
                                      const custQty          = items.reduce((sum, i) => sum + (i.supplied_qty || 0), 0);
                                      const custGrossCogs    = items.reduce((sum, i) => sum + (i.cogs || 0), 0);
                                      const custWastage      = items.reduce((sum, i) => sum + (i.wastage_value || 0), 0);
                                      const custCommission   = items.reduce((sum, i) => sum + (i.commission || 0), 0);
                                      const custTransport    = items.reduce((sum, i) => sum + (i.transport_amount || 0), 0);
                                      const custRejectionMRP = items.reduce((sum, i) => sum + (i.rejection_value || 0), 0);
                                      const custRejectionCogs= items.reduce((sum, i) => sum + (i.rejection_cogs || 0), 0);
                                      const custNetSales     = Math.max(0, custGrossSales - custRejectionMRP);
                                      const custNetCogs      = Math.max(0, custGrossCogs - custRejectionCogs);
                                      // Profit = Net Rev − Net COGS − Rejection COGS − Wastage − Commission − Transport
                                      const custGross = Math.round(
                                        custNetSales - custNetCogs - custRejectionCogs - custWastage - custCommission - custTransport
                                      );
                                      const custSales = custNetSales;      // alias so existing cells below stay compact
                                      const custPurchase = custNetCogs;
                                      const custRejection = Math.round(custRejectionCogs);
                                      const custMargin = custNetSales > 0 ? (custGross / custNetSales * 100) : 0;
                                      const custProfitPerUnit = custQty > 0 ? (custGross / custQty) : 0;
                                      const custKey = `${day.date}_Retail_${customer}`;
                                      const sortedItems = [...items].sort((a, b) => (b.gross_margin || 0) - (a.gross_margin || 0));
                                      
                                      return (
                                        <React.Fragment key={custKey}>
                                          <tr 
                                            className="border-b bg-emerald-100/50 hover:bg-emerald-100 cursor-pointer"
                                            onClick={() => toggleCustomerExpand(custKey)}
                                          >
                                            <td className="p-2 text-center"></td>
                                            <td className="p-2 text-center pl-6">
                                              {expandedCustomers[custKey] ? <ChevronDown size={10} className="text-emerald-400" /> : <ChevronRight size={10} className="text-emerald-400" />}
                                            </td>
                                            <td className="p-2 pl-6">
                                              <span className="text-sm font-medium text-emerald-700">{customer}</span>
                                              <span className="ml-2 text-xs text-gray-400">({items.length} items)</span>
                                            </td>
                                            <td className="p-2 text-right text-emerald-600 text-sm">₹{Math.round(custSales).toLocaleString()}</td>
                                            <td className="p-2 text-right text-gray-600 text-sm">{custQty.toLocaleString()}</td>
                                            <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                            <td className="p-2 text-right text-orange-500 text-sm">
                                              ₹{Math.round(custPurchase).toLocaleString()}
                                              {custSales > 0 && custPurchase > 0 && (
                                                <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(custPurchase / custSales * 100)}`}>({(custPurchase / custSales * 100).toFixed(1)}%)</span>
                                              )}
                                            </td>
                                            <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                            <td className="p-2 text-right text-red-500 text-sm">
                                              ₹{Math.round(custWastage).toLocaleString()}
                                              {custPurchase > 0 && custWastage > 0 && (
                                                <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((custWastage + custPurchase) > 0 ? custWastage / (custWastage + custPurchase) * 100 : 0)}`}>({((custWastage + custPurchase) > 0 ? custWastage / (custWastage + custPurchase) * 100 : 0).toFixed(1)}%)</span>
                                              )}
                                            </td>
                                            <td className="p-2 text-right text-red-500 text-sm">{custRejection > 0 ? `-₹${custRejection.toLocaleString()}` : '-'}</td>
                                            <td className="p-2 text-right text-amber-500 text-sm">
                                              {custCommission > 0 ? (
                                                <>
                                                  -₹{Math.round(custCommission).toLocaleString()}
                                                  {custSales > 0 && (
                                                    <span className="ml-1 text-[9px] text-gray-400">({(custCommission / custSales * 100).toFixed(1)}%)</span>
                                                  )}
                                                </>
                                              ) : '-'}
                                            </td>
                                            <td className="p-2 text-right text-indigo-500 text-sm">
                                              {custTransport > 0 ? (
                                                <>
                                                  -₹{Math.round(custTransport).toLocaleString()}
                                                  {custSales > 0 && (
                                                    <span className="ml-1 text-[9px] text-gray-400">({(custTransport / custSales * 100).toFixed(1)}%)</span>
                                                  )}
                                                </>
                                              ) : '-'}
                                            </td>
                                            <td className={`p-2 text-right text-sm font-semibold ${custGross >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                              {custGross >= 0 ? '' : '-'}₹{Math.abs(custGross).toLocaleString()}
                                            </td>
                                            <td className="p-2 text-right">
                                              <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${custMargin >= 20 ? 'bg-green-100 text-green-700' : custMargin >= 0 ? 'bg-yellow-100 text-yellow-700' : 'bg-red-100 text-red-700'}`}>
                                                {custMargin.toFixed(1)}%
                                              </span>
                                            </td>
                                            <td className={`p-2 text-right text-sm font-medium ${custProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                              {custProfitPerUnit >= 0 ? '' : '-'}₹{Math.abs(custProfitPerUnit).toFixed(1)}
                                            </td>
                                            {/* Retail-only P&L/Retailer column: per-retailer row means this = its own gross */}
                                            <td
                                              className={`p-2 text-right text-sm font-semibold ${custGross >= 0 ? 'text-green-600' : 'text-red-600'}`}
                                              title="This row is already a single retailer, so P&L/Retailer equals its Gross P/L."
                                            >
                                              {custGross >= 0 ? '' : '-'}₹{Math.abs(custGross).toLocaleString()}
                                            </td>
                                          </tr>
                                          {/* Level 4: Product/Item Details with net-of-rejection annotations */}
                                          {expandedCustomers[custKey] && sortedItems.map((item, iidx) => {
                                            const itemRejectionCogs  = item.rejection_cogs || 0;
                                            const itemRejectionValue = item.rejection_value || 0;
                                            const itemRejectionQty   = item.rejection_qty || 0;
                                            const itemGross          = item.gross_profit || 0;
                                            const itemNetRevenue     = (item.revenue || 0) - itemRejectionValue;
                                            const itemNetCogs        = (item.cogs || 0) - itemRejectionCogs;
                                            const itemNetQty         = (item.supplied_qty || 0) - itemRejectionQty;
                                            const itemCommission = item.commission || 0;
                                            const itemProfitPerUnit = item.supplied_qty > 0 ? (itemGross / item.supplied_qty) : 0;
                                            const itemGM = itemNetRevenue > 0 ? (itemGross / itemNetRevenue * 100) : (item.gross_margin || 0);
                                            const itemSPKg = item.selling_price_per_kg || (item.supplied_kg > 0 ? itemNetRevenue / item.supplied_kg : 0);
                                            const itemPPKg = item.purchase_price_per_kg || (item.supplied_kg > 0 ? itemNetCogs / item.supplied_kg : 0);
                                            
                                            return (
                                              <tr key={iidx} className="border-b bg-white hover:bg-gray-50">
                                                <td className="p-2 pl-10"></td>
                                                <td className="p-2 pl-10"></td>
                                                <td className="p-2 pl-10">
                                                  <span className="text-sm text-gray-800 font-medium">{item.product}</span>
                                                  <span className="ml-1.5 text-xs text-gray-400">{item.unit}</span>
                                                </td>
                                                <td className="p-2 text-right text-green-600 text-sm">
                                                  ₹{itemNetRevenue.toLocaleString()}
                                                  {itemRejectionValue > 0 && (
                                                    <span className="ml-1 text-xs text-gray-400">(-₹{itemRejectionValue.toLocaleString()})</span>
                                                  )}
                                                </td>
                                                <td className="p-2 text-right text-gray-600 text-sm">
                                                  {itemNetQty}
                                                  {itemRejectionQty > 0 && (
                                                    <span className="ml-1 text-xs text-gray-400">(-{itemRejectionQty})</span>
                                                  )}
                                                </td>
                                                <td className="p-2 text-right text-green-700 text-sm font-medium">₹{itemSPKg.toFixed(1)}</td>
                                                <td className="p-2 text-right text-orange-500 text-sm">₹{itemNetCogs.toLocaleString()}</td>
                                                <td className="p-2 text-right text-orange-700 text-sm font-medium">₹{itemPPKg.toFixed(1)}</td>
                                                <td className="p-2 text-right text-red-500 text-sm">₹{item.wastage_value.toLocaleString()}</td>
                                                <td className="p-2 text-right text-red-500 text-sm">{itemRejectionCogs > 0 ? `-₹${Math.round(itemRejectionCogs).toLocaleString()}` : '-'}</td>
                                                <td className="p-2 text-right text-amber-500 text-sm">{itemCommission > 0 ? `-₹${Math.round(itemCommission).toLocaleString()}` : '-'}</td>
                                                <td className="p-2 text-right text-indigo-500 text-sm">{(item.transport_amount || 0) > 0 ? `-₹${Math.round(item.transport_amount).toLocaleString()}` : '-'}</td>
                                                <td className={`p-2 text-right text-sm font-semibold ${itemGross >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                                  ₹{Math.round(itemGross).toLocaleString()}
                                                </td>
                                                <td className="p-2 text-right">
                                                  <span className={`px-1.5 py-0.5 rounded text-xs font-bold ${itemGM >= 20 ? 'bg-green-100 text-green-800' : itemGM >= 0 ? 'bg-yellow-100 text-yellow-800' : 'bg-red-100 text-red-800'}`}>
                                                    {itemGM.toFixed(1)}%
                                                  </span>
                                                </td>
                                                <td className={`p-2 text-right text-sm font-bold ${itemProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                                  ₹{itemProfitPerUnit.toFixed(1)}
                                                </td>
                                                {/* Retail P&L/Retailer column - not applicable at item level */}
                                                <td className="p-2 text-right text-xs text-gray-300">-</td>
                                              </tr>
                                            );
                                          })}
                                        </React.Fragment>
                                      );
                                    })}
                                    {/* Cumulative Unsold Wastage */}
                                    {day.unsold_wastage && day.unsold_wastage.length > 0 && (
                                      <>
                                        <tr className="bg-amber-50 border-t border-amber-200">
                                          <td className="p-2 pl-6 font-medium text-amber-800 text-xs" colSpan={8}>
                                            Cumulative Unsold Wastage (Products with no sales)
                                          </td>
                                          <td className="p-2 text-right text-amber-700 font-medium text-xs">
                                            ₹{day.unsold_wastage_total?.toLocaleString()}
                                          </td>
                                          <td colSpan={pnlOverviewViewMode === 'retail' ? 7 : 6}></td>
                                        </tr>
                                        {day.unsold_wastage.map((item, widx) => (
                                          <tr key={`uw-${widx}`} className="bg-amber-50/50 border-t border-amber-100">
                                            <td className="p-2 pl-10 text-xs text-amber-700" colSpan={7}>
                                              {item.product}
                                            </td>
                                            <td className="p-2 text-right text-xs text-amber-600">
                                              {item.qty} Kg @ ₹{item.avg_price}/Kg
                                            </td>
                                            <td className="p-2 text-right text-xs text-amber-700 font-medium">
                                              ₹{item.value?.toLocaleString()}
                                            </td>
                                            <td colSpan={pnlOverviewViewMode === 'retail' ? 7 : 6}></td>
                                          </tr>
                                        ))}
                                      </>
                                    )}
                                  </>
                                )}
                              </React.Fragment>
                            );
                          }
                          
                          // ALL PATH (pnlOverviewViewMode === 'all') - default, existing flow
                          return (
                            <React.Fragment key={dayIdx}>
                              {/* Level 1: Date Row */}
                              <tr 
                                className="border-b hover:bg-gray-50 cursor-pointer bg-white"
                                onClick={() => toggleDateExpand(day.date)}
                              >
                                <td className="p-2 text-center text-gray-500">{dayIdx + 1}</td>
                                <td className="p-2 text-center">
                                  {expandedDates[day.date] ? <ChevronDown size={14} className="text-gray-500" /> : <ChevronRight size={14} className="text-gray-500" />}
                                </td>
                                <td className="p-2 font-semibold text-gray-800">{formatDate(day.date)}</td>
                                <td className="p-2 text-right text-green-600 font-medium">
                                  ₹{dayNetSales.toLocaleString()}
                                  {retailRejectionMRP > 0 && (
                                    <span className="ml-1 text-[9px] font-medium text-red-400">
                                      net of ₹{retailRejectionMRP.toLocaleString()}
                                    </span>
                                  )}
                                </td>
                                <td className="p-2 text-right text-gray-600">{day.sales_qty?.toLocaleString() || 0}</td>
                                <td className="p-2 text-right text-gray-400">-</td>
                                <td className="p-2 text-right text-orange-600">
                                  ₹{dayPurchase.toLocaleString()}
                                  {dayNetSales > 0 && dayPurchase > 0 && (
                                    <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(dayPurchase / dayNetSales * 100)}`}>({(dayPurchase / dayNetSales * 100).toFixed(1)}%)</span>
                                  )}
                                </td>
                                <td className="p-2 text-right text-gray-400">-</td>
                                <td className="p-2 text-right text-red-600">
                                  ₹{dayWastage.toLocaleString()}
                                  {dayPurchase > 0 && dayWastage > 0 && (
                                    <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((dayWastage + dayPurchase) > 0 ? dayWastage / (dayWastage + dayPurchase) * 100 : 0)}`}>({((dayWastage + dayPurchase) > 0 ? dayWastage / (dayWastage + dayPurchase) * 100 : 0).toFixed(1)}%)</span>
                                  )}
                                </td>
                                <td className="p-2 text-right text-red-500">{retailRejectionCOGS > 0 ? `-₹${retailRejectionCOGS.toLocaleString()}` : '-'}</td>
                                <td className="p-2 text-right text-amber-600">
                                  {dayCommission > 0 ? (
                                    <>
                                      -₹{dayCommission.toLocaleString()}
                                      {dayNetSales > 0 && (
                                        <span className="ml-1 text-[9px] text-gray-500">({(dayCommission / dayNetSales * 100).toFixed(1)}%)</span>
                                      )}
                                    </>
                                  ) : '-'}
                                </td>
                                <td className="p-2 text-right text-indigo-600" data-testid={`dpl-all-transport-${day.date}`}>
                                  {dayTransport > 0 ? (
                                    <>
                                      -₹{dayTransport.toLocaleString()}
                                      {dayNetSales > 0 && (
                                        <span className="ml-1 text-[9px] text-gray-500">({(dayTransport / dayNetSales * 100).toFixed(1)}%)</span>
                                      )}
                                    </>
                                  ) : '-'}
                                </td>
                                <td className={`p-2 text-right font-semibold ${dayGrossWithDeductions >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                  {dayGrossWithDeductions >= 0 ? '' : '-'}₹{Math.abs(dayGrossWithDeductions).toLocaleString()}
                                </td>
                                <td className="p-2 text-right">
                                  <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                                    dayMarginWithDeductions >= 20 ? 'bg-green-100 text-green-700' : 
                                    dayMarginWithDeductions >= 0 ? 'bg-yellow-100 text-yellow-700' : 
                                    'bg-red-100 text-red-700'
                                  }`}>{dayMarginWithDeductions.toFixed(1)}%</span>
                                </td>
                                <td className={`p-2 text-right font-medium ${dayGrossWithDeductions >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                  {day.sales_qty > 0 ? `${dayGrossWithDeductions >= 0 ? '' : '-'}₹${Math.abs(dayGrossWithDeductions / day.sales_qty).toFixed(1)}` : '-'}
                                </td>
                              </tr>
                              
                              {/* Level 2: QC & Retail Rows (when date expanded) */}
                              {expandedDates[day.date] && (
                                <>
                                  {/* QC Vertical Row */}
                                  {qcItems.length > 0 && (
                                    <>
                                      <tr 
                                        className="border-b bg-blue-50 hover:bg-blue-100 cursor-pointer"
                                        onClick={() => toggleVerticalExpand(`${day.date}_QC`)}
                                      >
                                        <td className="p-2 text-center"></td>
                                        <td className="p-2 text-center pl-6">
                                          {expandedVerticals[`${day.date}_QC`] ? <ChevronDown size={12} className="text-blue-500" /> : <ChevronRight size={12} className="text-blue-500" />}
                                        </td>
                                        <td className="p-2 pl-6 align-middle whitespace-nowrap">
                                          <div className="flex items-center gap-2">
                                            <Zap size={12} className="text-blue-600 shrink-0" />
                                            <span className="font-medium text-blue-800">Quick Commerce (QC)</span>
                                          </div>
                                          <div className="pl-5 leading-tight">
                                            <span className="text-[10px] text-blue-500">({Object.keys(qcByCustomer).length} customers)</span>
                                          </div>
                                        </td>
                                        <td className="p-2 text-right text-blue-700 font-medium">₹{qcSales.toLocaleString()}</td>
                                        <td className="p-2 text-right text-blue-600">{qcQty.toLocaleString()}</td>
                                        <td className="p-2 text-right text-gray-400">-</td>
                                        <td className="p-2 text-right text-orange-600">
                                    ₹{qcPurchase.toLocaleString()}
                                    {qcSales > 0 && qcPurchase > 0 && (
                                      <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(qcPurchase / qcSales * 100)}`}>({(qcPurchase / qcSales * 100).toFixed(1)}%)</span>
                                    )}
                                  </td>
                                        <td className="p-2 text-right text-gray-400">-</td>
                                        <td className="p-2 text-right text-red-600">
                                    ₹{qcWastage.toLocaleString()}
                                    {qcPurchase > 0 && qcWastage > 0 && (
                                      <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((qcWastage + qcPurchase) > 0 ? qcWastage / (qcWastage + qcPurchase) * 100 : 0)}`}>({((qcWastage + qcPurchase) > 0 ? qcWastage / (qcWastage + qcPurchase) * 100 : 0).toFixed(1)}%)</span>
                                    )}
                                  </td>
                                        <td className="p-2 text-right text-gray-400">-</td>
                                        <td className="p-2 text-right text-gray-400">-</td>
                                        <td className="p-2 text-right text-gray-400">-</td>
                                        <td className={`p-2 text-right font-semibold ${qcGross >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                          {qcGross >= 0 ? '' : '-'}₹{Math.abs(qcGross).toLocaleString()}
                                        </td>
                                        <td className="p-2 text-right">
                                          <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${qcMargin >= 0 ? 'bg-blue-100 text-blue-700' : 'bg-red-100 text-red-700'}`}>
                                            {qcMargin.toFixed(1)}%
                                          </span>
                                        </td>
                                        <td className="p-2 text-right font-medium text-blue-700">
                                          {qcQty > 0 ? `₹${(qcGross / qcQty).toFixed(1)}` : '-'}
                                        </td>
                                      </tr>
                                      
                                      {/* Level 3: QC Customer Rows */}
                                      {expandedVerticals[`${day.date}_QC`] && Object.entries(qcByCustomer).map(([customer, items]) => {
                                        const custSales = items.reduce((sum, i) => sum + (i.revenue || 0), 0);
                                        const custQty = items.reduce((sum, i) => sum + (i.supplied_qty || 0), 0);
                                        const custPurchase = items.reduce((sum, i) => sum + (i.cogs || 0), 0);
                                        const custWastage = items.reduce((sum, i) => sum + (i.wastage_value || 0), 0);
                                        const custGross = custSales - custPurchase - custWastage;
                                        const custMargin = custSales > 0 ? (custGross / custSales * 100) : 0;
                                        const custProfitPerUnit = custQty > 0 ? (custGross / custQty) : 0;
                                        const custKey = `${day.date}_QC_${customer}`;
                                        
                                        // Sort items by gross margin descending
                                        const sortedItems = [...items].sort((a, b) => (b.gross_margin || 0) - (a.gross_margin || 0));
                                        
                                        return (
                                          <React.Fragment key={custKey}>
                                            <tr 
                                              className="border-b bg-blue-100/50 hover:bg-blue-100 cursor-pointer"
                                              onClick={() => toggleCustomerExpand(custKey)}
                                            >
                                              <td className="p-2 text-center"></td>
                                              <td className="p-2 text-center pl-10">
                                                {expandedCustomers[custKey] ? <ChevronDown size={10} className="text-blue-400" /> : <ChevronRight size={10} className="text-blue-400" />}
                                              </td>
                                              <td className="p-2 pl-10">
                                                <span className="text-sm font-medium text-blue-700">{customer}</span>
                                                <span className="ml-2 text-xs text-gray-400">({items.length} items)</span>
                                              </td>
                                              <td className="p-2 text-right text-blue-600 text-sm">₹{custSales.toLocaleString()}</td>
                                              <td className="p-2 text-right text-gray-600 text-sm">{custQty.toLocaleString()}</td>
                                              <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                              <td className="p-2 text-right text-orange-500 text-sm">
                                          ₹{custPurchase.toLocaleString()}
                                          {custSales > 0 && custPurchase > 0 && (
                                            <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(custPurchase / custSales * 100)}`}>({(custPurchase / custSales * 100).toFixed(1)}%)</span>
                                          )}
                                        </td>
                                              <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                              <td className="p-2 text-right text-red-500 text-sm">
                                          ₹{custWastage.toLocaleString()}
                                          {custPurchase > 0 && custWastage > 0 && (
                                            <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((custWastage + custPurchase) > 0 ? custWastage / (custWastage + custPurchase) * 100 : 0)}`}>({((custWastage + custPurchase) > 0 ? custWastage / (custWastage + custPurchase) * 100 : 0).toFixed(1)}%)</span>
                                          )}
                                        </td>
                                              <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                              <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                              <td className={`p-2 text-right text-sm font-semibold ${custGross >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                                {custGross >= 0 ? '' : '-'}₹{Math.abs(custGross).toLocaleString()}
                                              </td>
                                              <td className="p-2 text-right">
                                                <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${custMargin >= 20 ? 'bg-green-100 text-green-700' : custMargin >= 0 ? 'bg-yellow-100 text-yellow-700' : 'bg-red-100 text-red-700'}`}>
                                                  {custMargin.toFixed(1)}%
                                                </span>
                                              </td>
                                              <td className={`p-2 text-right text-sm font-medium ${custProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                                {custProfitPerUnit >= 0 ? '' : '-'}₹{Math.abs(custProfitPerUnit).toFixed(1)}
                                              </td>
                                            </tr>
                                            
                                            {/* Level 4: Product/Item Details - Sorted by GM% DESC */}
                                            {expandedCustomers[custKey] && sortedItems.map((item, iidx) => {
                                              const itemGross = item.gross_profit || 0;
                                              const itemProfitPerUnit = item.supplied_qty > 0 ? (itemGross / item.supplied_qty) : 0;
                                              const itemGM = item.gross_margin || 0;
                                              const itemSPKg = item.selling_price_per_kg || (item.supplied_kg > 0 ? item.revenue / item.supplied_kg : 0);
                                              const itemPPKg = item.purchase_price_per_kg || (item.supplied_kg > 0 ? item.cogs / item.supplied_kg : 0);
                                              
                                              return (
                                                <tr key={iidx} className="border-b bg-white hover:bg-gray-50">
                                                  <td className="p-2 pl-14"></td>
                                                  <td className="p-2 pl-14"></td>
                                                  <td className="p-2 pl-14">
                                                    <span className="text-sm text-gray-800 font-medium">{item.product}</span>
                                                    <span className="ml-1.5 text-xs text-gray-400">{item.unit}</span>
                                                  </td>
                                                  <td className="p-2 text-right text-green-600 text-sm">₹{item.revenue.toLocaleString()}</td>
                                                  <td className="p-2 text-right text-gray-600 text-sm">{item.supplied_qty}</td>
                                                  <td className="p-2 text-right text-green-700 text-sm font-medium">₹{itemSPKg.toFixed(1)}</td>
                                                  <td className="p-2 text-right text-orange-500 text-sm">₹{item.cogs.toLocaleString()}</td>
                                                  <td className="p-2 text-right text-orange-700 text-sm font-medium">₹{itemPPKg.toFixed(1)}</td>
                                                  <td className="p-2 text-right text-red-500 text-sm">₹{item.wastage_value.toLocaleString()}</td>
                                                  <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                                  <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                                  <td className={`p-2 text-right text-sm font-semibold ${itemGross >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                                    ₹{itemGross.toLocaleString()}
                                                  </td>
                                                  <td className="p-2 text-right">
                                                    <span className={`px-1.5 py-0.5 rounded text-xs font-bold ${itemGM >= 20 ? 'bg-green-100 text-green-800' : itemGM >= 0 ? 'bg-yellow-100 text-yellow-800' : 'bg-red-100 text-red-800'}`}>
                                                      {itemGM}%
                                                    </span>
                                                  </td>
                                                  <td className={`p-2 text-right text-sm font-bold ${itemProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                                    ₹{itemProfitPerUnit.toFixed(1)}
                                                  </td>
                                                </tr>
                                              );
                                            })}
                                          </React.Fragment>
                                        );
                                      })}
                                    </>
                                  )}
                                  
                                  {/* Retail Vertical Row */}
                                  {retailItems.length > 0 && (
                                    <>
                                      <tr 
                                        className="border-b bg-emerald-50 hover:bg-emerald-100 cursor-pointer"
                                        onClick={() => toggleVerticalExpand(`${day.date}_Retail`)}
                                      >
                                        <td className="p-2 text-center"></td>
                                        <td className="p-2 text-center pl-6">
                                          {expandedVerticals[`${day.date}_Retail`] ? <ChevronDown size={12} className="text-emerald-500" /> : <ChevronRight size={12} className="text-emerald-500" />}
                                        </td>
                                        <td className="p-2 pl-6 align-middle whitespace-nowrap">
                                          <div className="flex items-center gap-2">
                                            <ShoppingCart size={12} className="text-emerald-600 shrink-0" />
                                            <span className="font-medium text-emerald-800">Retail</span>
                                          </div>
                                          <div className="pl-5 flex items-center gap-2 leading-tight">
                                            <span className="text-[10px] text-emerald-500">({Object.keys(retailByCustomer).length} customers)</span>
                                            {retailRejectionMRP > 0 && (
                                              <span className="text-[9px] text-red-500" title={`Gross: ₹${retailGrossSales.toLocaleString()}, Rejection: ₹${retailRejectionMRP.toLocaleString()}`}>
                                                Net of ₹{retailRejectionMRP.toLocaleString()} rejection
                                              </span>
                                            )}
                                          </div>
                                        </td>
                                        <td className="p-2 text-right text-emerald-700 font-medium">₹{Math.round(retailNetSales).toLocaleString()}</td>
                                        <td className="p-2 text-right text-emerald-600">{retailQty.toLocaleString()}</td>
                                        <td className="p-2 text-right text-gray-400">-</td>
                                        <td className="p-2 text-right text-orange-600">
                                    ₹{Math.round(retailNetCogs).toLocaleString()}
                                    {retailNetSales > 0 && retailNetCogs > 0 && (
                                      <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(retailNetCogs / retailNetSales * 100)}`}>({(retailNetCogs / retailNetSales * 100).toFixed(1)}%)</span>
                                    )}
                                  </td>
                                        <td className="p-2 text-right text-gray-400">-</td>
                                        <td className="p-2 text-right text-red-600">
                                    ₹{retailWastage.toLocaleString()}
                                    {retailNetCogs > 0 && retailWastage > 0 && (
                                      <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((retailWastage + retailNetCogs) > 0 ? retailWastage / (retailWastage + retailNetCogs) * 100 : 0)}`}>({((retailWastage + retailNetCogs) > 0 ? retailWastage / (retailWastage + retailNetCogs) * 100 : 0).toFixed(1)}%)</span>
                                    )}
                                  </td>
                                        <td className="p-2 text-right text-red-500">
                                          {retailRejectionCOGS > 0 ? `₹${retailRejectionCOGS.toLocaleString()}` : '-'}
                                        </td>
                                        <td className="p-2 text-right text-amber-600">
                                    {retailCommission > 0 ? (
                                      <>
                                        -₹{retailCommission.toLocaleString()}
                                        {retailNetSales > 0 && (
                                          <span className="ml-1 text-[9px] text-gray-500">({(retailCommission / retailNetSales * 100).toFixed(1)}%)</span>
                                        )}
                                      </>
                                    ) : '-'}
                                  </td>
                                        <td className="p-2 text-right text-indigo-600" data-testid={`dpl-all-retail-transport-${day.date}`}>
                                          {retailTransport > 0 ? (
                                            <>
                                              -₹{retailTransport.toLocaleString()}
                                              {retailNetSales > 0 && (
                                                <span className="ml-1 text-[9px] text-gray-500">({(retailTransport / retailNetSales * 100).toFixed(1)}%)</span>
                                              )}
                                            </>
                                          ) : '-'}
                                        </td>
                                        <td className={`p-2 text-right font-semibold ${retailGross >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                          {retailGross >= 0 ? '' : '-'}₹{Math.abs(retailGross).toLocaleString()}
                                        </td>
                                        <td className="p-2 text-right">
                                          <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${retailMargin >= 0 ? 'bg-emerald-100 text-emerald-700' : 'bg-red-100 text-red-700'}`}>
                                            {retailMargin.toFixed(1)}%
                                          </span>
                                        </td>
                                        <td className="p-2 text-right font-medium text-emerald-700">
                                          {retailQty > 0 ? `₹${(retailGross / retailQty).toFixed(1)}` : '-'}
                                        </td>
                                      </tr>
                                      
                                      {/* Level 3: Retail Customer Rows */}
                                      {expandedVerticals[`${day.date}_Retail`] && Object.entries(retailByCustomer).map(([customer, items]) => {
                                        // Retailer header rows now sum the retailer's product rows for
                                        // every column (user ask, Dec 2026). Previously the rejection
                                        // COGS came from rejection_by_date_retailer and was combined
                                        // with gross revenue, which stopped the header from equalling
                                        // Σ product rows whenever a rejection could not be matched to
                                        // a dispatched line.
                                        const custGrossSales    = items.reduce((sum, i) => sum + (i.revenue || 0), 0);
                                        const custQty           = items.reduce((sum, i) => sum + (i.supplied_qty || 0), 0);
                                        const custGrossCogs     = items.reduce((sum, i) => sum + (i.cogs || 0), 0);
                                        const custWastage       = items.reduce((sum, i) => sum + (i.wastage_value || 0), 0);
                                        const custCommission    = items.reduce((sum, i) => sum + (i.commission || 0), 0);
                                        const custTransport     = items.reduce((sum, i) => sum + (i.transport_amount || 0), 0);
                                        const custRejectionMRP  = items.reduce((sum, i) => sum + (i.rejection_value || 0), 0);
                                        const custRejectionCogs = items.reduce((sum, i) => sum + (i.rejection_cogs || 0), 0);
                                        const custNetSales      = Math.max(0, custGrossSales - custRejectionMRP);
                                        const custNetCogs       = Math.max(0, custGrossCogs - custRejectionCogs);
                                        // Profit = Net Rev − Net COGS − Rejection COGS − Wastage − Commission − Transport
                                        const custGross = Math.round(
                                          custNetSales - custNetCogs - custRejectionCogs - custWastage - custCommission - custTransport
                                        );
                                        const custSales = custNetSales;     // aliases so the rendering cells below stay compact
                                        const custPurchase = custNetCogs;
                                        const custRejection = Math.round(custRejectionCogs);
                                        const custMargin = custNetSales > 0 ? (custGross / custNetSales * 100) : 0;
                                        const custProfitPerUnit = custQty > 0 ? (custGross / custQty) : 0;
                                        const custKey = `${day.date}_Retail_${customer}`;
                                        
                                        // Sort items by gross margin descending
                                        const sortedItems = [...items].sort((a, b) => (b.gross_margin || 0) - (a.gross_margin || 0));
                                        
                                        return (
                                          <React.Fragment key={custKey}>
                                            <tr 
                                              className="border-b bg-emerald-100/50 hover:bg-emerald-100 cursor-pointer"
                                              onClick={() => toggleCustomerExpand(custKey)}
                                            >
                                              <td className="p-2 text-center"></td>
                                              <td className="p-2 text-center pl-10">
                                                {expandedCustomers[custKey] ? <ChevronDown size={10} className="text-emerald-400" /> : <ChevronRight size={10} className="text-emerald-400" />}
                                              </td>
                                              <td className="p-2 pl-10">
                                                <span className="text-sm font-medium text-emerald-700">{customer}</span>
                                                <span className="ml-2 text-xs text-gray-400">({items.length} items)</span>
                                              </td>
                                              <td className="p-2 text-right text-emerald-600 text-sm">₹{Math.round(custSales).toLocaleString()}</td>
                                              <td className="p-2 text-right text-gray-600 text-sm">{custQty.toLocaleString()}</td>
                                              <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                              <td className="p-2 text-right text-orange-500 text-sm">
                                              ₹{Math.round(custPurchase).toLocaleString()}
                                              {custSales > 0 && custPurchase > 0 && (
                                                <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(custPurchase / custSales * 100)}`}>({(custPurchase / custSales * 100).toFixed(1)}%)</span>
                                              )}
                                            </td>
                                              <td className="p-2 text-right text-gray-400 text-sm">-</td>
                                              <td className="p-2 text-right text-red-500 text-sm">
                                              ₹{Math.round(custWastage).toLocaleString()}
                                              {custPurchase > 0 && custWastage > 0 && (
                                                <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((custWastage + custPurchase) > 0 ? custWastage / (custWastage + custPurchase) * 100 : 0)}`}>({((custWastage + custPurchase) > 0 ? custWastage / (custWastage + custPurchase) * 100 : 0).toFixed(1)}%)</span>
                                              )}
                                            </td>
                                              <td className="p-2 text-right text-red-500 text-sm">{custRejection > 0 ? `-₹${custRejection.toLocaleString()}` : '-'}</td>
                                              <td className="p-2 text-right text-amber-500 text-sm">
                                              {custCommission > 0 ? (
                                                <>
                                                  -₹{Math.round(custCommission).toLocaleString()}
                                                  {custSales > 0 && (
                                                    <span className="ml-1 text-[9px] text-gray-400">({(custCommission / custSales * 100).toFixed(1)}%)</span>
                                                  )}
                                                </>
                                              ) : '-'}
                                            </td>
                                              <td className="p-2 text-right text-indigo-500 text-sm">
                                                {custTransport > 0 ? (
                                                  <>
                                                    -₹{Math.round(custTransport).toLocaleString()}
                                                    {custSales > 0 && (
                                                      <span className="ml-1 text-[9px] text-gray-400">({(custTransport / custSales * 100).toFixed(1)}%)</span>
                                                    )}
                                                  </>
                                                ) : '-'}
                                              </td>
                                              <td className={`p-2 text-right text-sm font-semibold ${custGross >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                                {custGross >= 0 ? '' : '-'}₹{Math.abs(custGross).toLocaleString()}
                                              </td>
                                              <td className="p-2 text-right">
                                                <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${custMargin >= 20 ? 'bg-green-100 text-green-700' : custMargin >= 0 ? 'bg-yellow-100 text-yellow-700' : 'bg-red-100 text-red-700'}`}>
                                                  {custMargin.toFixed(1)}%
                                                </span>
                                              </td>
                                              <td className={`p-2 text-right text-sm font-medium ${custProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                                {custProfitPerUnit >= 0 ? '' : '-'}₹{Math.abs(custProfitPerUnit).toFixed(1)}
                                              </td>
                                            </tr>
                                            
                                            {/* Level 4: Product/Item Details - Sorted by GM% DESC */}
                                            {expandedCustomers[custKey] && sortedItems.map((item, iidx) => {
                                              // Calculate net values (adjusted for rejection)
                                              const itemRejectionCogs  = item.rejection_cogs || 0;
                                              const itemRejectionValue = item.rejection_value || 0;
                                              const itemRejectionQty   = item.rejection_qty || 0;
                                              const itemGross          = item.gross_profit || 0;
                                              const itemNetRevenue     = (item.revenue || 0) - itemRejectionValue;
                                              const itemNetCogs        = (item.cogs || 0) - itemRejectionCogs;
                                              const itemNetQty         = (item.supplied_qty || 0) - itemRejectionQty;
                                              const itemCommission = item.commission || 0;
                                              const itemProfitPerUnit = item.supplied_qty > 0 ? (itemGross / item.supplied_qty) : 0;
                                              const itemGM = itemNetRevenue > 0 ? (itemGross / itemNetRevenue * 100) : (item.gross_margin || 0);
                                              const itemSPKg = item.selling_price_per_kg || (item.supplied_kg > 0 ? itemNetRevenue / item.supplied_kg : 0);
                                              const itemPPKg = item.purchase_price_per_kg || (item.supplied_kg > 0 ? itemNetCogs / item.supplied_kg : 0);
                                              
                                              return (
                                                <tr key={iidx} className="border-b bg-white hover:bg-gray-50">
                                                  <td className="p-2 pl-14"></td>
                                                  <td className="p-2 pl-14"></td>
                                                  <td className="p-2 pl-14">
                                                    <span className="text-sm text-gray-800 font-medium">{item.product}</span>
                                                    <span className="ml-1.5 text-xs text-gray-400">{item.unit}</span>
                                                  </td>
                                                  <td className="p-2 text-right text-green-600 text-sm">
                                                    ₹{itemNetRevenue.toLocaleString()}
                                                    {itemRejectionValue > 0 && (
                                                      <span className="ml-1 text-xs text-gray-400">(-₹{itemRejectionValue.toLocaleString()})</span>
                                                    )}
                                                  </td>
                                                  <td className="p-2 text-right text-gray-600 text-sm">
                                                    {itemNetQty}
                                                    {itemRejectionQty > 0 && (
                                                      <span className="ml-1 text-xs text-gray-400">(-{itemRejectionQty})</span>
                                                    )}
                                                  </td>
                                                  <td className="p-2 text-right text-green-700 text-sm font-medium">₹{itemSPKg.toFixed(1)}</td>
                                                  <td className="p-2 text-right text-orange-500 text-sm">₹{itemNetCogs.toLocaleString()}</td>
                                                  <td className="p-2 text-right text-orange-700 text-sm font-medium">₹{itemPPKg.toFixed(1)}</td>
                                                  <td className="p-2 text-right text-red-500 text-sm">₹{item.wastage_value.toLocaleString()}</td>
                                                  <td className="p-2 text-right text-red-500 text-sm">{itemRejectionCogs > 0 ? `-₹${Math.round(itemRejectionCogs).toLocaleString()}` : '-'}</td>
                                                  <td className="p-2 text-right text-amber-500 text-sm">{itemCommission > 0 ? `-₹${Math.round(itemCommission).toLocaleString()}` : '-'}</td>
                                                  <td className="p-2 text-right text-indigo-500 text-sm">{(item.transport_amount || 0) > 0 ? `-₹${Math.round(item.transport_amount).toLocaleString()}` : '-'}</td>
                                                  <td className={`p-2 text-right text-sm font-semibold ${itemGross >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                                    ₹{Math.round(itemGross).toLocaleString()}
                                                  </td>
                                                  <td className="p-2 text-right">
                                                    <span className={`px-1.5 py-0.5 rounded text-xs font-bold ${itemGM >= 20 ? 'bg-green-100 text-green-800' : itemGM >= 0 ? 'bg-yellow-100 text-yellow-800' : 'bg-red-100 text-red-800'}`}>
                                                      {itemGM.toFixed(1)}%
                                                    </span>
                                                  </td>
                                                  <td className={`p-2 text-right text-sm font-bold ${itemProfitPerUnit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                                    ₹{itemProfitPerUnit.toFixed(1)}
                                                  </td>
                                                </tr>
                                              );
                                            })}
                                          </React.Fragment>
                                        );
                                      })}
                                    </>
                                  )}
                                  
                                  {/* Cumulative Unsold Wastage - Products with wastage but no sales */}
                                  {day.unsold_wastage && day.unsold_wastage.length > 0 && (
                                    <>
                                      <tr className="bg-amber-50 border-t border-amber-200">
                                        <td className="p-2 pl-6 font-medium text-amber-800 text-xs" colSpan={8}>
                                          Cumulative Unsold Wastage (Products with no sales)
                                        </td>
                                        <td className="p-2 text-right text-amber-700 font-medium text-xs">
                                          ₹{day.unsold_wastage_total?.toLocaleString()}
                                        </td>
                                        <td colSpan={6}></td>
                                      </tr>
                                      {day.unsold_wastage.map((item, widx) => (
                                        <tr key={`uw-${widx}`} className="bg-amber-50/50 border-t border-amber-100">
                                          <td className="p-2 pl-10 text-xs text-amber-700" colSpan={7}>
                                            {item.product}
                                          </td>
                                          <td className="p-2 text-right text-xs text-amber-600">
                                            {item.qty} Kg @ ₹{item.avg_price}/Kg
                                          </td>
                                          <td className="p-2 text-right text-xs text-amber-700 font-medium">
                                            ₹{item.value?.toLocaleString()}
                                          </td>
                                          <td colSpan={6}></td>
                                        </tr>
                                      ))}
                                    </>
                                  )}
                                  
                                  {/* No data message */}
                                  {qcItems.length === 0 && retailItems.length === 0 && (!day.unsold_wastage || day.unsold_wastage.length === 0) && (
                                    <tr className="bg-gray-50">
                                      <td colSpan={15} className="p-2 pl-8 text-xs text-gray-400 italic">
                                        No detailed line items available for this date
                                      </td>
                                    </tr>
                                  )}
                                </>
                              )}
                            </React.Fragment>
                          );
                        })
                      )}
                    </tbody>
                    {dailyPnl.length > 0 && (() => {
                      // Calculate totals based on view mode (tab)
                      let totalSales = 0, totalQty = 0, totalPurchase = 0, totalWastage = 0, totalRejection = 0, totalCommission = 0, totalTransport = 0;
                      
                      if (pnlOverviewViewMode === 'qc') {
                        // QC-only totals
                        dailyPnl.forEach(day => {
                          const qcItems = (day.line_items || []).filter(i => i.customer_type === 'QC');
                          totalSales += qcItems.reduce((s, i) => s + (i.revenue || 0), 0);
                          totalQty += qcItems.reduce((s, i) => s + (i.supplied_qty || 0), 0);
                          totalPurchase += qcItems.reduce((s, i) => s + (i.cogs || 0), 0);
                          totalWastage += qcItems.reduce((s, i) => s + (i.wastage_value || 0), 0);
                          // QC has no rejection, commission or transport
                        });
                      } else if (pnlOverviewViewMode === 'retail') {
                        // Retail-only totals (use net values)
                        dailyPnl.forEach(day => {
                          const retailItems = (day.line_items || []).filter(i => i.customer_type !== 'QC');
                          const unsoldWastage = day.unsold_wastage_total || 0;
                          totalSales += day.retail_net_sales || retailItems.reduce((s, i) => s + (i.revenue || 0), 0);
                          totalQty += retailItems.reduce((s, i) => s + (i.supplied_qty || 0), 0);
                          totalPurchase += day.retail_net_cogs || retailItems.reduce((s, i) => s + (i.cogs || 0), 0);
                          totalWastage += retailItems.reduce((s, i) => s + (i.wastage_value || 0), 0) + unsoldWastage;
                          totalRejection += day.retail_rejection_cogs || 0;
                          totalCommission += day.retail_commission || 0;
                          totalTransport += day.retail_transport || 0;
                        });
                      } else {
                        // All (existing logic)
                        totalSales = summary.total_sales || 0;
                        totalQty = summary.total_sales_qty || 0;
                        totalPurchase = dailyPnl.reduce((sum, day) => {
                          const lineItems = day.line_items || [];
                          return sum + lineItems.reduce((s, i) => s + (i.cogs || 0), 0);
                        }, 0);
                        totalWastage = dailyPnl.reduce((sum, day) => {
                          const lineItems = day.line_items || [];
                          const unsoldWastage = day.unsold_wastage_total || 0;
                          return sum + lineItems.reduce((s, i) => s + (i.wastage_value || 0), 0) + unsoldWastage;
                        }, 0);
                        totalRejection = dailyPnl.reduce((sum, d) => sum + (d.retail_rejection || 0), 0);
                        totalCommission = dailyPnl.reduce((sum, d) => sum + (d.retail_commission || 0), 0);
                        totalTransport = dailyPnl.reduce((sum, d) => sum + (d.retail_transport || 0), 0);
                      }
                      
                      // Gross P/L in the table subtracts Transport too, matching the per-day/per-row formulas.
                      const totalGross = totalSales - totalPurchase - totalWastage - totalRejection - totalCommission - totalTransport;
                      const totalMargin = totalSales > 0 ? (totalGross / totalSales * 100) : 0;
                      
                      return (
                        <tfoot className="bg-gray-100 font-semibold">
                          <tr>
                            <td className="p-2 text-center"></td>
                            <td className="p-2"></td>
                            <td className="p-2">TOTAL</td>
                            <td className="p-2 text-right text-green-700">₹{Math.round(totalSales).toLocaleString()}</td>
                            <td className="p-2 text-right text-gray-700">{Math.round(totalQty).toLocaleString()}</td>
                            <td className="p-2 text-right text-gray-400">-</td>
                            <td className="p-2 text-right text-orange-700">
                              ₹{Math.round(totalPurchase).toLocaleString()}
                              {totalSales > 0 && totalPurchase > 0 && (
                                <span className={`ml-1 text-[9px] font-medium ${purchasePctClass(totalPurchase / totalSales * 100)}`}>({(totalPurchase / totalSales * 100).toFixed(1)}%)</span>
                              )}
                            </td>
                            <td className="p-2 text-right text-gray-400">-</td>
                            <td className="p-2 text-right text-red-700">
                              ₹{Math.round(totalWastage).toLocaleString()}
                              {totalPurchase > 0 && totalWastage > 0 && (
                                <span className={`ml-1 text-[9px] font-medium ${wastagePctClass((totalWastage + totalPurchase) > 0 ? totalWastage / (totalWastage + totalPurchase) * 100 : 0)}`}>({((totalWastage + totalPurchase) > 0 ? totalWastage / (totalWastage + totalPurchase) * 100 : 0).toFixed(1)}%)</span>
                              )}
                            </td>
                            <td className="p-2 text-right text-red-500">
                              {pnlOverviewViewMode === 'qc' ? '—' : (totalRejection > 0 ? `-₹${Math.round(totalRejection).toLocaleString()}` : '-')}
                            </td>
                            <td className="p-2 text-right text-amber-600">
                              {pnlOverviewViewMode === 'qc' ? '—' : (
                                totalCommission > 0 ? (
                                  <>
                                    -₹{Math.round(totalCommission).toLocaleString()}
                                    {totalSales > 0 && (
                                      <span className="ml-1 text-[9px] text-gray-500">({(totalCommission / totalSales * 100).toFixed(1)}%)</span>
                                    )}
                                  </>
                                ) : '-'
                              )}
                            </td>
                            <td className="p-2 text-right text-indigo-600" data-testid="dpl-total-transport">
                              {pnlOverviewViewMode === 'qc' ? '—' : (
                                totalTransport > 0 ? (
                                  <>
                                    -₹{Math.round(totalTransport).toLocaleString()}
                                    {totalSales > 0 && (
                                      <span className="ml-1 text-[9px] text-gray-500">({(totalTransport / totalSales * 100).toFixed(1)}%)</span>
                                    )}
                                  </>
                                ) : '-'
                              )}
                            </td>
                            <td className={`p-2 text-right ${totalGross >= 0 ? 'text-green-800' : 'text-red-800'}`}>
                              ₹{Math.round(totalGross).toLocaleString()}
                            </td>
                            <td className="p-2 text-right">
                              <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                                totalMargin >= 20 ? 'bg-green-100 text-green-700' : 
                                totalMargin >= 0 ? 'bg-yellow-100 text-yellow-700' : 
                                'bg-red-100 text-red-700'
                              }`}>{totalMargin.toFixed(1)}%</span>
                            </td>
                            <td className={`p-2 text-right ${totalQty > 0 && (totalGross / totalQty) >= 0 ? 'text-green-800' : 'text-red-800'}`}>
                              {totalQty > 0 ? `${(totalGross / totalQty) >= 0 ? '' : '-'}₹${Math.abs(totalGross / totalQty).toFixed(1)}` : '-'}
                            </td>
                            {pnlOverviewViewMode === 'retail' && (() => {
                              // Total P&L/Retailer = totalGross / total retailer-days (sum of daily unique-retailer counts).
                              // This is the average per-retailer P&L across the range.
                              const totalRetailerDays = dailyPnl.reduce((s, d) => {
                                const retailCustomers = new Set(
                                  (d.line_items || [])
                                    .filter(i => i.customer_type !== 'QC')
                                    .map(i => i.customer)
                                );
                                return s + retailCustomers.size;
                              }, 0);
                              const avgPerRetailer = totalRetailerDays > 0 ? (totalGross / totalRetailerDays) : 0;
                              return (
                                <td
                                  className={`p-2 text-right ${avgPerRetailer >= 0 ? 'text-green-800' : 'text-red-800'}`}
                                  title={`Total Gross P/L ÷ ${totalRetailerDays} retailer-days`}
                                >
                                  {totalRetailerDays > 0
                                    ? `${avgPerRetailer >= 0 ? '' : '-'}₹${Math.abs(Math.round(avgPerRetailer)).toLocaleString()}`
                                    : '-'}
                                </td>
                              );
                            })()}
                          </tr>
                        </tfoot>
                      );
                    })()}
                  </table>
                </div>
              </CardContent>
            </Card>
            
            {/* Charts Row - Below P&L Table */}
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              {/* Daily P&L Chart */}
              <Card>
                <CardHeader className="py-3">
                  <CardTitle className="text-sm flex items-center gap-2">
                    <BarChart3 size={16} /> Daily P&L Trend
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  {dailyPnl.length > 0 ? (
                    <ResponsiveContainer width="100%" height={250}>
                      <BarChart data={dailyPnl}>
                        <CartesianGrid strokeDasharray="3 3" />
                        <XAxis dataKey="date" tickFormatter={formatDate} fontSize={10} />
                        <YAxis fontSize={10} tickFormatter={(v) => `₹${v/1000}K`} />
                        <Tooltip 
                          formatter={(value) => [`₹${value.toLocaleString()}`, '']}
                          labelFormatter={(label) => formatDate(label)}
                        />
                        <Legend />
                        <Bar dataKey="sales" name="Sales" fill="#14532D" />
                        <Bar dataKey="purchase" name="Purchase" fill="#D97706" />
                        <Bar dataKey="gross_profit" name="Gross Profit" fill="#3B82F6" />
                      </BarChart>
                    </ResponsiveContainer>
                  ) : (
                    <div className="h-[250px] flex items-center justify-center text-gray-400">
                      No data for selected period
                    </div>
                  )}
                </CardContent>
              </Card>

              {/* Net Profit Trend */}
              <Card>
                <CardHeader className="py-3">
                  <CardTitle className="text-sm flex items-center gap-2">
                    <TrendingUp size={16} /> Net Profit Trend
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  {dailyPnl.length > 0 ? (
                    <ResponsiveContainer width="100%" height={250}>
                      <LineChart data={dailyPnl}>
                        <CartesianGrid strokeDasharray="3 3" />
                        <XAxis dataKey="date" tickFormatter={formatDate} fontSize={10} />
                        <YAxis fontSize={10} tickFormatter={(v) => `₹${v/1000}K`} />
                        <Tooltip 
                          formatter={(value) => [`₹${value.toLocaleString()}`, '']}
                          labelFormatter={(label) => formatDate(label)}
                        />
                        <Legend />
                        <Line type="monotone" dataKey="gross_profit" name="Gross" stroke="#14532D" strokeWidth={2} />
                        <Line type="monotone" dataKey="net_profit" name="Net" stroke="#3B82F6" strokeWidth={2} />
                      </LineChart>
                    </ResponsiveContainer>
                  ) : (
                    <div className="h-[250px] flex items-center justify-center text-gray-400">
                      No data for selected period
                    </div>
                  )}
                </CardContent>
              </Card>
            </div>
          </div>
        )}

        {activeTab === 'customers' && (
          <div className="space-y-4">
            {/* Date Picker for Customers Tab */}
            <Card className="border-gray-200">
              <CardContent className="py-3 px-4">
                <div className="flex flex-wrap items-center gap-3">
                  <span className="text-sm font-medium text-gray-600">Date Range:</span>
                  <div className="flex items-center gap-2">
                    <Input
                      type="date"
                      value={dateFrom}
                      onChange={(e) => setDateFrom(e.target.value)}
                      className="w-36 h-8 text-sm"
                    />
                    <span className="text-gray-400">to</span>
                    <Input
                      type="date"
                      value={dateTo}
                      onChange={(e) => setDateTo(e.target.value)}
                      className="w-36 h-8 text-sm"
                    />
                    <Button variant="outline" size="sm" onClick={loadPnlData} className="ml-2">
                      <RefreshCw size={14} className="mr-1" /> Apply
                    </Button>
                  </div>
                  <span className="text-xs text-gray-400 ml-auto">
                    {daysInRange} days selected
                  </span>
                </div>
              </CardContent>
            </Card>

            {/* Vertical Cards - QC vs Retail */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              {/* Quick Commerce Card */}
              <Card 
                data-testid="qc-card"
                className={`cursor-pointer transition-all hover:shadow-lg border-2 ${
                  selectedVertical === 'qc' ? 'border-orange-500 bg-orange-50' : 'border-transparent hover:border-orange-200'
                }`}
                onClick={() => { setSelectedVertical('qc'); setShowVerticalModal(true); setSelectedRetailers([]); }}
              >
                <CardContent className="p-5">
                  <div className="flex items-center justify-between mb-4">
                    <div className="flex items-center gap-3">
                      <div className="w-12 h-12 rounded-xl bg-gradient-to-br from-orange-500 to-orange-600 flex items-center justify-center">
                        <Zap className="text-white" size={24} />
                      </div>
                      <div>
                        <h3 className="text-lg font-bold text-gray-800">Quick Commerce</h3>
                        <p className="text-xs text-gray-500">{verticalData.qc.count} customer(s) • {verticalData.qc.invoices} invoices</p>
                      </div>
                    </div>
                    <ChevronRight className="text-gray-400" size={24} />
                  </div>
                  {/* Row 1: Sales, COGS, Wastage */}
                  <div className="grid grid-cols-3 gap-2 mb-2">
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">Sales</p>
                      <p className="text-base font-bold text-green-700">{formatCurrency(verticalData.qc.sales_amount)}</p>
                    </div>
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">COGS</p>
                      <p className="text-base font-bold text-red-600">{formatCurrency(verticalData.qc.cogs)}</p>
                    </div>
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">Wastage</p>
                      <p className="text-base font-bold text-orange-600">{formatCurrency(verticalData.qc.wastage)}</p>
                    </div>
                  </div>
                  {/* Row 2: Gross P/L with %, ₹/Unit, Avg Profit/Day */}
                  <div className="grid grid-cols-3 gap-2">
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">Gross P/L</p>
                      <p className={`text-base font-bold ${verticalData.qc.gross_profit >= 0 ? 'text-green-700' : 'text-red-600'}`}>
                        {formatCurrency(verticalData.qc.gross_profit)}
                      </p>
                      <p className={`text-[10px] ${verticalData.qc.gross_profit >= 0 ? 'text-green-600' : 'text-red-500'}`}>
                        ({verticalData.qc.gross_margin_pct.toFixed(1)}%)
                      </p>
                    </div>
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">₹/Unit</p>
                      <p className={`text-base font-bold ${verticalData.qc.profit_per_unit >= 0 ? 'text-blue-700' : 'text-red-600'}`}>
                        ₹{verticalData.qc.profit_per_unit.toFixed(1)}
                      </p>
                    </div>
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">Avg Profit/Day</p>
                      <p className={`text-base font-bold ${verticalData.qc.avg_profit_per_day >= 0 ? 'text-indigo-700' : 'text-red-600'}`}>
                        {formatCurrency(verticalData.qc.avg_profit_per_day)}
                      </p>
                    </div>
                  </div>
                  <div className="mt-3 flex items-center justify-center">
                    <Button size="sm" variant="outline" className="text-orange-600 border-orange-300 hover:bg-orange-50">
                      <Eye size={14} className="mr-1" /> View Details
                    </Button>
                  </div>
                </CardContent>
              </Card>

              {/* Retail Card */}
              <Card 
                data-testid="retail-card"
                className={`cursor-pointer transition-all hover:shadow-lg border-2 ${
                  selectedVertical === 'retail' ? 'border-green-500 bg-green-50' : 'border-transparent hover:border-green-200'
                }`}
                onClick={() => { setSelectedVertical('retail'); setShowVerticalModal(true); setSelectedRetailers([]); }}
              >
                <CardContent className="p-5">
                  <div className="flex items-center justify-between mb-4">
                    <div className="flex items-center gap-3">
                      <div className="w-12 h-12 rounded-xl bg-gradient-to-br from-green-600 to-green-700 flex items-center justify-center">
                        <Store className="text-white" size={24} />
                      </div>
                      <div>
                        <h3 className="text-lg font-bold text-gray-800">Retail</h3>
                        <p className="text-xs text-gray-500">{verticalData.retail.count} customer(s) • {verticalData.retail.invoices} invoices</p>
                      </div>
                    </div>
                    <ChevronRight className="text-gray-400" size={24} />
                  </div>
                  {/* Row 1: Sales, COGS, Wastage */}
                  <div className="grid grid-cols-3 gap-2 mb-2">
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">Sales</p>
                      <p className="text-base font-bold text-green-700">{formatCurrency(verticalData.retail.sales_amount - (pnlData.vertical_bifurcation.retail.rejection || 0))}</p>
                    </div>
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">COGS</p>
                      <p className="text-base font-bold text-red-600">{formatCurrency(verticalData.retail.cogs)}</p>
                    </div>
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">Wastage</p>
                      <p className="text-base font-bold text-orange-600">{formatCurrency(verticalData.retail.wastage)}</p>
                    </div>
                  </div>
                  {/* Row 2: Gross P/L with %, ₹/Unit, Avg Profit/Day */}
                  <div className="grid grid-cols-3 gap-2">
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">Gross P/L</p>
                      <p className={`text-base font-bold ${verticalData.retail.gross_profit >= 0 ? 'text-green-700' : 'text-red-600'}`}>
                        {formatCurrency(verticalData.retail.gross_profit)}
                      </p>
                      <p className={`text-[10px] ${verticalData.retail.gross_profit >= 0 ? 'text-green-600' : 'text-red-500'}`}>
                        ({verticalData.retail.gross_margin_pct.toFixed(1)}%)
                      </p>
                    </div>
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">₹/Unit</p>
                      <p className={`text-base font-bold ${verticalData.retail.profit_per_unit >= 0 ? 'text-blue-700' : 'text-red-600'}`}>
                        ₹{verticalData.retail.profit_per_unit.toFixed(1)}
                      </p>
                    </div>
                    <div className="bg-white rounded-lg p-2 border">
                      <p className="text-[10px] text-gray-500 uppercase">Avg Profit/Day</p>
                      <p className={`text-base font-bold ${verticalData.retail.avg_profit_per_day >= 0 ? 'text-indigo-700' : 'text-red-600'}`}>
                        {formatCurrency(verticalData.retail.avg_profit_per_day)}
                      </p>
                    </div>
                  </div>
                  <div className="mt-3 flex items-center justify-center">
                    <Button size="sm" variant="outline" className="text-green-600 border-green-300 hover:bg-green-50">
                      <Eye size={14} className="mr-1" /> View Details
                    </Button>
                  </div>
                </CardContent>
              </Card>
            </div>

            {/* Comparison Section (when retailers are selected) - Just a notification */}
            {selectedRetailers.length > 0 && (
              <Card className="border-2 border-blue-200 bg-blue-50/30">
                <CardContent className="py-3">
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-2 text-sm text-blue-700">
                      <BarChart3 size={16} /> 
                      <span className="font-medium">{selectedRetailers.length} Retailer(s) selected for comparison:</span>
                      <span className="text-blue-600">{selectedRetailers.join(', ')}</span>
                    </div>
                    <Button 
                      size="sm" 
                      variant="ghost" 
                      onClick={() => setSelectedRetailers([])}
                      className="text-gray-500 hover:text-red-500 h-7"
                    >
                      <X size={14} className="mr-1" /> Clear
                    </Button>
                  </div>
                </CardContent>
              </Card>
            )}

            {/* All Customers Summary */}
            <Card>
              <CardHeader className="py-3">
                <CardTitle className="text-sm flex items-center gap-2">
                  <Users size={16} /> All Customers Summary
                </CardTitle>
              </CardHeader>
              <CardContent>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
                  <div className="bg-gray-50 rounded-lg p-4 text-center">
                    <p className="text-2xl font-bold text-gray-800">{customerPnl.length}</p>
                    <p className="text-xs text-gray-500">Total Customers</p>
                  </div>
                  <div className="bg-green-50 rounded-lg p-4 text-center">
                    <p className="text-2xl font-bold text-green-700">₹{(summary.total_sales / 1000).toFixed(0)}K</p>
                    <p className="text-xs text-gray-500">Total Sales</p>
                  </div>
                  <div className="bg-orange-50 rounded-lg p-4 text-center">
                    <p className="text-2xl font-bold text-orange-700">{verticalData.qc.count}</p>
                    <p className="text-xs text-gray-500">QC Customers</p>
                  </div>
                  <div className="bg-emerald-50 rounded-lg p-4 text-center">
                    <p className="text-2xl font-bold text-emerald-700">{verticalData.retail.count}</p>
                    <p className="text-xs text-gray-500">Retail Customers</p>
                  </div>
                </div>
              </CardContent>
            </Card>
          </div>
        )}

        {/* Vertical Detail Modal */}
        {showVerticalModal && selectedVertical && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4" onClick={() => setShowVerticalModal(false)}>
            <div 
              className="bg-white rounded-xl shadow-2xl w-full max-w-6xl max-h-[90vh] overflow-hidden"
              onClick={e => e.stopPropagation()}
            >
              {/* Modal Header */}
              <div className={`p-4 ${selectedVertical === 'qc' ? 'bg-gradient-to-r from-orange-500 to-orange-600' : 'bg-gradient-to-r from-green-600 to-green-700'}`}>
                <div className="flex items-center justify-between text-white">
                  <div className="flex items-center gap-3">
                    {selectedVertical === 'qc' ? <Zap size={24} /> : <Store size={24} />}
                    <div>
                      <h2 className="text-xl font-bold">{selectedVertical === 'qc' ? 'Quick Commerce' : 'Retail'} Details</h2>
                      <p className="text-sm opacity-90">
                        {selectedVertical === 'qc' ? verticalData.qc.count : verticalData.retail.count} customers • 
                        {selectedVertical === 'qc' ? verticalData.qc.invoices : verticalData.retail.invoices} invoices • 
                        {formatDate(dateFrom)} - {formatDate(dateTo)} ({daysInRange} days)
                      </p>
                    </div>
                  </div>
                  <button onClick={() => setShowVerticalModal(false)} className="p-1 hover:bg-white/20 rounded">
                    <X size={24} />
                  </button>
                </div>
              </div>

              {/* Modal Content */}
              <div className="p-4 overflow-y-auto max-h-[calc(90vh-100px)]">
                {/* Comprehensive Aggregated Summary - 2 rows */}
                <div className="grid grid-cols-3 sm:grid-cols-5 lg:grid-cols-10 gap-2 mb-4">
                  {/* Row 1 */}
                  <div className="bg-green-50 rounded-lg p-2 text-center border border-green-200">
                    <p className="text-lg font-bold text-green-700">
                      {formatCurrency(selectedVertical === 'qc' ? verticalData.qc.sales_amount : (verticalData.retail.sales_amount - (pnlData.vertical_bifurcation.retail.rejection || 0)))}
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">Sales</p>
                  </div>
                  <div className="bg-blue-50 rounded-lg p-2 text-center border border-blue-200">
                    <p className="text-lg font-bold text-blue-700">
                      {(selectedVertical === 'qc' ? verticalData.qc.sales_qty : verticalData.retail.sales_qty).toLocaleString()}
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">Qty</p>
                  </div>
                  <div className="bg-indigo-50 rounded-lg p-2 text-center border border-indigo-200">
                    <p className="text-lg font-bold text-indigo-700">
                      {formatCurrency((selectedVertical === 'qc' ? verticalData.qc.sales_amount : (verticalData.retail.sales_amount - (pnlData.vertical_bifurcation.retail.rejection || 0))) / (selectedVertical === 'qc' ? verticalData.qc.max_sales_days : verticalData.retail.max_sales_days))}
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">Avg Sales/Day</p>
                    <p className="text-[9px] text-gray-400">({selectedVertical === 'qc' ? verticalData.qc.max_sales_days : verticalData.retail.max_sales_days} active days)</p>
                  </div>
                  <div className="bg-red-50 rounded-lg p-2 text-center border border-red-200">
                    <p className="text-lg font-bold text-red-600">
                      {formatCurrency(selectedVertical === 'qc' ? verticalData.qc.cogs : verticalData.retail.cogs)}
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">COGS</p>
                  </div>
                  <div className="bg-orange-50 rounded-lg p-2 text-center border border-orange-200">
                    <p className="text-lg font-bold text-orange-600">
                      {formatCurrency(selectedVertical === 'qc' ? verticalData.qc.wastage : verticalData.retail.wastage)}
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">Wastage</p>
                  </div>
                  <div className="bg-rose-50 rounded-lg p-2 text-center border border-rose-200">
                    <p className="text-lg font-bold text-rose-600">
                      {formatCurrency(selectedVertical === 'qc' ? 0 : verticalData.retail.rejection)}
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">Rejection</p>
                  </div>
                  <div className={`rounded-lg p-2 text-center border ${(selectedVertical === 'qc' ? verticalData.qc.gross_profit : verticalData.retail.gross_profit) >= 0 ? 'bg-emerald-50 border-emerald-200' : 'bg-red-50 border-red-200'}`}>
                    <p className={`text-lg font-bold ${(selectedVertical === 'qc' ? verticalData.qc.gross_profit : verticalData.retail.gross_profit) >= 0 ? 'text-emerald-700' : 'text-red-600'}`}>
                      {formatCurrency(selectedVertical === 'qc' ? verticalData.qc.gross_profit : verticalData.retail.gross_profit)}
                    </p>
                    <p className={`text-[10px] ${(selectedVertical === 'qc' ? verticalData.qc.gross_profit : verticalData.retail.gross_profit) >= 0 ? 'text-emerald-600' : 'text-red-500'}`}>
                      ({(selectedVertical === 'qc' ? verticalData.qc.gross_margin_pct : verticalData.retail.gross_margin_pct).toFixed(1)}%)
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">Gross P/L</p>
                  </div>
                  <div className="bg-amber-50 rounded-lg p-2 text-center border border-amber-200">
                    <p className="text-lg font-bold text-amber-700">
                      {formatCurrency(selectedVertical === 'qc' ? 0 : verticalData.retail.commission)}
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">Commission</p>
                  </div>
                  <div className={`rounded-lg p-2 text-center border ${(selectedVertical === 'qc' ? verticalData.qc.net_profit : verticalData.retail.net_profit) >= 0 ? 'bg-green-100 border-green-300' : 'bg-red-100 border-red-300'}`}>
                    <p className={`text-lg font-bold ${(selectedVertical === 'qc' ? verticalData.qc.net_profit : verticalData.retail.net_profit) >= 0 ? 'text-green-800' : 'text-red-700'}`}>
                      {formatCurrency(selectedVertical === 'qc' ? verticalData.qc.net_profit : verticalData.retail.net_profit)}
                    </p>
                    <p className={`text-[10px] ${(selectedVertical === 'qc' ? verticalData.qc.net_profit : verticalData.retail.net_profit) >= 0 ? 'text-green-600' : 'text-red-500'}`}>
                      ({(selectedVertical === 'qc' ? verticalData.qc.net_margin_pct : verticalData.retail.net_margin_pct).toFixed(1)}%)
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">Net P/L</p>
                  </div>
                  <div className="bg-purple-50 rounded-lg p-2 text-center border border-purple-200">
                    <p className={`text-lg font-bold ${(selectedVertical === 'qc' ? verticalData.qc.profit_per_unit : verticalData.retail.profit_per_unit) >= 0 ? 'text-purple-700' : 'text-red-600'}`}>
                      ₹{(selectedVertical === 'qc' ? verticalData.qc.profit_per_unit : verticalData.retail.profit_per_unit).toFixed(1)}
                    </p>
                    <p className="text-[10px] text-gray-600 uppercase">₹/Unit</p>
                  </div>
                </div>

                {/* Retailer Multi-Select (only for Retail) */}
                {selectedVertical === 'retail' && verticalData.retail.customers.length > 1 && (
                  <div className="mb-4 p-3 bg-blue-50 rounded-lg border border-blue-200">
                    <p className="text-sm font-medium text-blue-800 mb-2 flex items-center gap-2">
                      <BarChart3 size={14} /> Select retailers to compare (click checkboxes)
                    </p>
                    <div className="flex flex-wrap gap-2">
                      {verticalData.retail.customers.map(c => (
                        <label 
                          key={c.customer}
                          className={`flex items-center gap-1.5 px-2 py-1 rounded-full text-xs cursor-pointer transition-all ${
                            selectedRetailers.includes(c.customer) 
                              ? 'bg-blue-600 text-white' 
                              : 'bg-white border border-gray-300 hover:border-blue-400'
                          }`}
                        >
                          <Checkbox
                            checked={selectedRetailers.includes(c.customer)}
                            onCheckedChange={() => toggleRetailerSelection(c.customer)}
                            className="w-3 h-3"
                          />
                          {c.customer}
                        </label>
                      ))}
                    </div>
                    {selectedRetailers.length > 0 && (
                      <p className="text-xs text-blue-600 mt-2">
                        {selectedRetailers.length} selected - Close modal to see comparison chart
                      </p>
                    )}
                  </div>
                )}

                {/* Customer List - Comprehensive Table */}
                <div className="border rounded-lg overflow-hidden">
                  <div className="overflow-x-auto">
                    <table className="w-full text-xs">
                      <thead className={`${selectedVertical === 'qc' ? 'bg-orange-100' : 'bg-green-100'}`}>
                        <tr>
                          {selectedVertical === 'retail' && <th className="p-2 text-center w-8 sticky left-0 bg-inherit">✓</th>}
                          <th className="p-2 text-left sticky left-0 bg-inherit">#</th>
                          <th className="p-2 text-left min-w-[140px]">Customer</th>
                          <th className="p-2 text-right">Sales</th>
                          <th className="p-2 text-right">Qty</th>
                          <th className="p-2 text-right">Avg/Day</th>
                          <th className="p-2 text-right">COGS</th>
                          <th className="p-2 text-right">Wastage</th>
                          <th className="p-2 text-right">Rejection</th>
                          <th className="p-2 text-right">Rej %</th>
                          <th className="p-2 text-right">Gross P/L</th>
                          <th className="p-2 text-right">GM %</th>
                          <th className="p-2 text-right">Commission</th>
                          <th className="p-2 text-right">Net P/L</th>
                          <th className="p-2 text-right">NM %</th>
                          <th className="p-2 text-right">₹/Unit</th>
                          <th className="p-2 text-center">Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(selectedVertical === 'qc' ? verticalData.qc.customers : verticalData.retail.customers).map((c, idx) => {
                          // Avg/Day = Sales / customer's actual sales days (from API)
                          const avgSalesDay = (c.sales_amount || 0) / (c.sales_days || 1);
                          return (
                            <tr key={c.customer} className="border-t hover:bg-gray-50">
                              {selectedVertical === 'retail' && (
                                <td className="p-2 text-center">
                                  <Checkbox
                                    checked={selectedRetailers.includes(c.customer)}
                                    onCheckedChange={() => toggleRetailerSelection(c.customer)}
                                    className="w-3 h-3"
                                  />
                                </td>
                              )}
                              <td className="p-2 text-gray-500">{idx + 1}</td>
                              <td className="p-2 font-medium">
                                {c.customer}
                                <span className="text-[10px] text-gray-400 ml-1">({c.sales_days || 0}d)</span>
                              </td>
                              <td className="p-2 text-right text-green-700 font-semibold">₹{(c.sales_amount || 0).toLocaleString()}</td>
                              <td className="p-2 text-right">{(c.sales_qty || 0).toLocaleString()}</td>
                              <td className="p-2 text-right text-indigo-600">₹{Math.round(avgSalesDay).toLocaleString()}</td>
                              <td className="p-2 text-right text-red-600">₹{Math.round(c.cogs || 0).toLocaleString()}</td>
                              <td className="p-2 text-right text-orange-600">₹{Math.round(c.wastage || 0).toLocaleString()}</td>
                              <td className="p-2 text-right text-rose-600">₹{Math.round(c.rejection || 0).toLocaleString()}</td>
                              <td className="p-2 text-right">
                                <span className={`px-1 py-0.5 rounded text-[10px] ${(c.rejection_pct || 0) > 10 ? 'bg-red-100 text-red-700' : 'bg-gray-100 text-gray-600'}`}>
                                  {(c.rejection_pct || 0).toFixed(1)}%
                                </span>
                              </td>
                              <td className={`p-2 text-right font-bold ${(c.gross_profit || 0) >= 0 ? 'text-green-700' : 'text-red-600'}`}>
                                ₹{Math.round(c.gross_profit || 0).toLocaleString()}
                              </td>
                              <td className="p-2 text-right">
                                <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                                  (c.gross_margin_pct || 0) >= 20 ? 'bg-green-100 text-green-700' : 
                                  (c.gross_margin_pct || 0) >= 0 ? 'bg-yellow-100 text-yellow-700' : 
                                  'bg-red-100 text-red-700'
                                }`}>
                                  {(c.gross_margin_pct || 0).toFixed(1)}%
                                </span>
                              </td>
                              <td className="p-2 text-right text-amber-600">₹{Math.round(c.commission || 0).toLocaleString()}</td>
                              <td className={`p-2 text-right font-bold ${(c.net_profit || 0) >= 0 ? 'text-green-800' : 'text-red-700'}`}>
                                ₹{Math.round(c.net_profit || 0).toLocaleString()}
                              </td>
                              <td className="p-2 text-right">
                                <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                                  (c.net_margin_pct || 0) >= 10 ? 'bg-green-100 text-green-700' : 
                                  (c.net_margin_pct || 0) >= 0 ? 'bg-yellow-100 text-yellow-700' : 
                                  'bg-red-100 text-red-700'
                                }`}>
                                  {(c.net_margin_pct || 0).toFixed(1)}%
                                </span>
                              </td>
                              <td className={`p-2 text-right ${(c.profit_per_unit || 0) >= 0 ? 'text-purple-600' : 'text-red-600'}`}>
                                ₹{(c.profit_per_unit || 0).toFixed(1)}
                              </td>
                              <td className="p-2 text-center">
                                <Button 
                                  size="sm" 
                                  variant="ghost" 
                                  className="h-6 text-blue-600 text-xs"
                                  onClick={() => { openCustomerDetail(c.customer); setShowVerticalModal(false); }}
                                >
                                  <Eye size={10} className="mr-1" /> Details
                                </Button>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                      {/* Totals Row */}
                      <tfoot className={`font-semibold ${selectedVertical === 'qc' ? 'bg-orange-50' : 'bg-green-50'} border-t-2`}>
                        <tr>
                          {selectedVertical === 'retail' && <td className="p-2"></td>}
                          <td className="p-2"></td>
                          <td className="p-2 font-bold">TOTAL</td>
                          <td className="p-2 text-right text-green-700">₹{(selectedVertical === 'qc' ? verticalData.qc.sales_amount : (verticalData.retail.sales_amount - (pnlData.vertical_bifurcation.retail.rejection || 0))).toLocaleString()}</td>
                          <td className="p-2 text-right">{(selectedVertical === 'qc' ? verticalData.qc.sales_qty : verticalData.retail.sales_qty).toLocaleString()}</td>
                          <td className="p-2 text-right text-indigo-600">₹{Math.round((selectedVertical === 'qc' ? verticalData.qc.sales_amount : (verticalData.retail.sales_amount - (pnlData.vertical_bifurcation.retail.rejection || 0))) / daysInRange).toLocaleString()}</td>
                          <td className="p-2 text-right text-red-600">₹{Math.round(selectedVertical === 'qc' ? verticalData.qc.cogs : verticalData.retail.cogs).toLocaleString()}</td>
                          <td className="p-2 text-right text-orange-600">₹{Math.round(selectedVertical === 'qc' ? verticalData.qc.wastage : verticalData.retail.wastage).toLocaleString()}</td>
                          <td className="p-2 text-right text-rose-600">₹{Math.round(selectedVertical === 'qc' ? verticalData.qc.rejection : verticalData.retail.rejection).toLocaleString()}</td>
                          <td className="p-2 text-right">
                            <span className="px-1 py-0.5 rounded text-[10px] bg-gray-100 text-gray-600">
                              {(selectedVertical === 'qc' ? verticalData.qc.rejection_pct : verticalData.retail.rejection_pct).toFixed(1)}%
                            </span>
                          </td>
                          <td className={`p-2 text-right ${(selectedVertical === 'qc' ? verticalData.qc.gross_profit : verticalData.retail.gross_profit) >= 0 ? 'text-green-700' : 'text-red-600'}`}>
                            ₹{Math.round(selectedVertical === 'qc' ? verticalData.qc.gross_profit : verticalData.retail.gross_profit).toLocaleString()}
                          </td>
                          <td className="p-2 text-right">
                            {(selectedVertical === 'qc' ? verticalData.qc.gross_margin_pct : verticalData.retail.gross_margin_pct).toFixed(1)}%
                          </td>
                          <td className="p-2 text-right text-amber-600">₹{Math.round(selectedVertical === 'qc' ? verticalData.qc.commission : verticalData.retail.commission).toLocaleString()}</td>
                          <td className={`p-2 text-right ${(selectedVertical === 'qc' ? verticalData.qc.net_profit : verticalData.retail.net_profit) >= 0 ? 'text-green-800' : 'text-red-700'}`}>
                            ₹{Math.round(selectedVertical === 'qc' ? verticalData.qc.net_profit : verticalData.retail.net_profit).toLocaleString()}
                          </td>
                          <td className="p-2 text-right">
                            {(selectedVertical === 'qc' ? verticalData.qc.net_margin_pct : verticalData.retail.net_margin_pct).toFixed(1)}%
                          </td>
                          <td className="p-2 text-right text-purple-600">
                            ₹{(selectedVertical === 'qc' ? verticalData.qc.profit_per_unit : verticalData.retail.profit_per_unit).toFixed(1)}
                          </td>
                          <td className="p-2"></td>
                        </tr>
                      </tfoot>
                    </table>
                  </div>
                </div>
              </div>
            </div>
          </div>
        )}

        {activeTab === 'products' && (
          <Card>
            <CardHeader className="py-3">
              <div className="flex flex-col gap-3">
                <div className="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-2">
                  <CardTitle className="text-sm flex items-center gap-2">
                    <Package size={16} /> Product-wise P&L
                    <span className="text-xs font-normal text-gray-500">
                      (Sorted by {
                        productSortColumn === 'product' ? 'Product' :
                        productSortColumn === 'sales_amount' ? 'Sales' :
                        productSortColumn === 'sales_qty' ? 'Sales Qty' :
                        productSortColumn === 'purchase_amount' ? 'COGS' :
                        productSortColumn === 'purchase_qty' ? 'COGS Qty' :
                        productSortColumn === 'wastage_amount' ? 'Wastage' :
                        productSortColumn === 'rejection_amount' ? 'Rejection' :
                        productSortColumn === 'commission_amount' ? 'Commission' :
                        productSortColumn === 'profit' ? 'Gross P/L' :
                        productSortColumn === 'margin' ? 'Margin' :
                        productSortColumn === 'profit_per_unit' ? '₹/Unit' : 'Sales'
                      } {productSortDirection === 'asc' ? '↑' : '↓'})
                    </span>
                    <span className="px-2 py-0.5 bg-gray-100 rounded text-xs text-gray-600">{sortedProductPnlData.length} items</span>
                  </CardTitle>
                  <div className="flex items-center gap-2">
                    <Calendar size={14} className="text-gray-400" />
                    <Input
                      type="date"
                      value={productDateFrom}
                      onChange={(e) => setProductDateFrom(e.target.value)}
                      className="h-8 w-36 text-sm"
                    />
                    <span className="text-gray-400 text-sm">to</span>
                    <Input
                      type="date"
                      value={productDateTo}
                      onChange={(e) => setProductDateTo(e.target.value)}
                      className="h-8 w-36 text-sm"
                    />
                    {loadingProductPnl && <RefreshCw size={14} className="animate-spin text-gray-400" />}
                  </div>
                </div>
                {/* Vertical Toggle Buttons */}
                <div className="flex items-center gap-2">
                  <span className="text-xs text-gray-500 mr-2">Filter by:</span>
                  <button
                    onClick={() => setProductVertical('all')}
                    className={`px-3 py-1.5 text-xs font-medium rounded-lg transition-all ${
                      productVertical === 'all'
                        ? 'bg-gray-800 text-white shadow-sm'
                        : 'bg-gray-100 text-gray-600 hover:bg-gray-200'
                    }`}
                    data-testid="product-vertical-all"
                  >
                    All
                  </button>
                  <button
                    onClick={() => setProductVertical('qc')}
                    className={`px-3 py-1.5 text-xs font-medium rounded-lg transition-all flex items-center gap-1.5 ${
                      productVertical === 'qc'
                        ? 'bg-emerald-600 text-white shadow-sm'
                        : 'bg-emerald-50 text-emerald-700 hover:bg-emerald-100 border border-emerald-200'
                    }`}
                    data-testid="product-vertical-qc"
                  >
                    <Truck size={12} />
                    Quick Commerce
                  </button>
                  <button
                    onClick={() => setProductVertical('retail')}
                    className={`px-3 py-1.5 text-xs font-medium rounded-lg transition-all flex items-center gap-1.5 ${
                      productVertical === 'retail'
                        ? 'bg-blue-600 text-white shadow-sm'
                        : 'bg-blue-50 text-blue-700 hover:bg-blue-100 border border-blue-200'
                    }`}
                    data-testid="product-vertical-retail"
                  >
                    <Store size={12} />
                    Retail
                  </button>
                </div>
              </div>
            </CardHeader>
            <CardContent className="p-0">
              {loadingProductPnl ? (
                <div className="flex items-center justify-center h-32">
                  <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-[#14532D]"></div>
                </div>
              ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-sm" data-testid="product-pnl-table">
                  <thead className="bg-gray-50 border-b">
                    <tr>
                      <th className="p-2.5 text-left font-medium text-gray-600 w-12">
                        <div className="text-xs">S.NO</div>
                      </th>
                      <th 
                        className="p-2.5 text-left font-medium text-gray-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('product')}
                      >
                        <div className="flex items-center gap-1">
                          PRODUCT
                          {productSortColumn === 'product' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />
                          )}
                        </div>
                      </th>
                      <th 
                        className="p-2.5 text-right font-medium text-gray-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('sales_amount')}
                      >
                        <div className="flex items-center justify-end gap-1">
                          SALES (₹)
                          {productSortColumn === 'sales_amount' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />
                          )}
                        </div>
                      </th>
                      {/* SP/kg sits next to Sales so admins can read the
                          realised selling rate per kg alongside the total
                          sales value. Non-sortable because it's a derived
                          ratio of two other columns. User ask, Feb 2026. */}
                      <th className="p-2.5 text-right font-medium text-gray-600">
                        <div className="flex items-center justify-end gap-1">SP/kg</div>
                      </th>
                      <th 
                        className="p-2.5 text-right font-medium text-gray-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('sales_qty')}
                      >
                        <div className="flex items-center justify-end gap-1">
                          SALES QTY
                          {productSortColumn === 'sales_qty' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />
                          )}
                        </div>
                      </th>
                      <th 
                        className="p-2.5 text-right font-medium text-orange-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('purchase_amount')}
                      >
                        <div className="flex items-center justify-end gap-1">
                          COGS (₹)
                          {productSortColumn === 'purchase_amount' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} className="text-orange-600" /> : <ArrowDown size={12} className="text-orange-600" />
                          )}
                        </div>
                      </th>
                      {/* PP/kg sits next to COGS so the landed cost per kg is
                          visible next to the total COGS value. Non-sortable
                          same reason as SP/kg. User ask, Feb 2026. */}
                      <th className="p-2.5 text-right font-medium text-orange-600">
                        <div className="flex items-center justify-end gap-1">PP/kg</div>
                      </th>
                      <th 
                        className="p-2.5 text-right font-medium text-gray-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('purchase_qty')}
                      >
                        <div className="flex items-center justify-end gap-1">
                          COGS QTY
                          {productSortColumn === 'purchase_qty' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />
                          )}
                        </div>
                      </th>
                      <th 
                        className="p-2.5 text-right font-medium text-gray-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('wastage_amount')}
                      >
                        <div className="flex items-center justify-end gap-1">
                          WASTAGE
                          {productSortColumn === 'wastage_amount' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />
                          )}
                        </div>
                      </th>
                      {productVertical === 'retail' && (
                        <>
                          <th 
                            className="p-2.5 text-right font-medium text-pink-600 cursor-pointer hover:bg-gray-100 select-none"
                            onClick={() => handleProductSort('rejection_amount')}
                          >
                            <div className="flex items-center justify-end gap-1">
                              REJECTION
                              {productSortColumn === 'rejection_amount' && (
                                productSortDirection === 'asc' ? <ArrowUp size={12} className="text-pink-600" /> : <ArrowDown size={12} className="text-pink-600" />
                              )}
                            </div>
                          </th>
                          <th 
                            className="p-2.5 text-right font-medium text-purple-600 cursor-pointer hover:bg-gray-100 select-none"
                            onClick={() => handleProductSort('commission_amount')}
                          >
                            <div className="flex items-center justify-end gap-1">
                              COMMISSION
                              {productSortColumn === 'commission_amount' && (
                                productSortDirection === 'asc' ? <ArrowUp size={12} className="text-purple-600" /> : <ArrowDown size={12} className="text-purple-600" />
                              )}
                            </div>
                          </th>
                        </>
                      )}
                      <th 
                        className="p-2.5 text-right font-medium text-gray-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('profit')}
                      >
                        <div className="flex items-center justify-end gap-1">
                          GROSS P/L
                          {productSortColumn === 'profit' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />
                          )}
                        </div>
                      </th>
                      <th 
                        className="p-2.5 text-right font-medium text-gray-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('margin')}
                      >
                        <div className="flex items-center justify-end gap-1">
                          MARGIN %
                          {productSortColumn === 'margin' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />
                          )}
                        </div>
                      </th>
                      <th 
                        className="p-2.5 text-right font-medium text-gray-600 cursor-pointer hover:bg-gray-100 select-none"
                        onClick={() => handleProductSort('profit_per_unit')}
                      >
                        <div className="flex items-center justify-end gap-1">
                          ₹/UNIT
                          {productSortColumn === 'profit_per_unit' && (
                            productSortDirection === 'asc' ? <ArrowUp size={12} /> : <ArrowDown size={12} />
                          )}
                        </div>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {sortedProductPnlData.length === 0 ? (
                      <tr>
                        <td colSpan={productVertical === 'retail' ? 14 : 12} className="p-4 text-center text-gray-400">No products</td>
                      </tr>
                    ) : (
                      groupedProductPnl.map((group) => {
                        const groupKey = group.category;
                        const groupOpen = !!expandedProductGroups[groupKey];
                        const a = group.aggregate;
                        return (
                          <React.Fragment key={`grp-${groupKey}`}>
                            {/* Category header row (aggregated) */}
                            <tr
                              className="border-b bg-amber-50/80 hover:bg-amber-100 cursor-pointer font-semibold"
                              onClick={() => toggleProductGroup(groupKey)}
                              data-testid={`product-group-${groupKey.replace(/[^a-zA-Z0-9]/g, '-')}`}
                            >
                              <td className="p-2.5" colSpan={2}>
                                <div className="flex items-center gap-1.5">
                                  {groupOpen ? <ChevronDown size={14} className="text-amber-700" /> : <ChevronRight size={14} className="text-amber-700" />}
                                  <span className="text-amber-900">{groupKey}</span>
                                  <span className="text-[11px] font-normal text-amber-700 bg-amber-100 px-1.5 py-0.5 rounded">{a.count}</span>
                                </div>
                              </td>
                              <td className="p-2.5 text-right text-green-700">₹{formatInt(a.sales_amount)}</td>
                              <td className="p-2.5 text-right text-gray-700">
                                {a.purchase_qty > 0 ? `₹${formatInt(a.sales_amount / a.purchase_qty)}` : '-'}
                              </td>
                              <td className="p-2.5 text-right">{formatInt(a.sales_qty)}</td>
                              <td className="p-2.5 text-right text-orange-700">₹{formatInt(a.purchase_amount)}</td>
                              <td className="p-2.5 text-right text-orange-700">
                                {a.purchase_qty > 0 ? `₹${formatInt(a.purchase_amount / a.purchase_qty)}` : '-'}
                              </td>
                              <td className="p-2.5 text-right">{formatInt(a.purchase_qty)} Kg</td>
                              <td className="p-2.5 text-right text-red-700">₹{formatInt(a.wastage_amount)}</td>
                              {productVertical === 'retail' && (
                                <>
                                  <td className="p-2.5 text-right text-pink-700">₹{formatInt(a.rejection_amount)}</td>
                                  <td className="p-2.5 text-right text-purple-700">₹{formatInt(a.commission_amount)}</td>
                                </>
                              )}
                              <td className={`p-2.5 text-right ${a.profit >= 0 ? 'text-green-800' : 'text-red-800'}`}>
                                {a.profit >= 0 ? '+' : ''}₹{formatInt(a.profit)}
                              </td>
                              <td className="p-2.5 text-right">
                                <span className={`px-2 py-0.5 rounded text-xs font-medium ${
                                  a.margin >= 20 ? 'bg-green-100 text-green-700' :
                                  a.margin >= 10 ? 'bg-yellow-100 text-yellow-700' :
                                  a.margin >= 0 ? 'bg-orange-100 text-orange-700' :
                                  'bg-red-100 text-red-700'
                                }`}>
                                  {formatPct(a.margin)}%
                                </span>
                              </td>
                              <td className={`p-2.5 text-right ${a.profit_per_unit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                ₹{formatInt(a.profit_per_unit)}
                              </td>
                            </tr>
                            {groupOpen && group.subGroups.map((sg) => {
                              const subKey = `${groupKey}||${sg.name}`;
                              const subOpen = !!expandedProductSubGroups[subKey];
                              const sa = sg.aggregate;
                              return (
                                <React.Fragment key={`sub-${subKey}`}>
                                  <tr
                                    className="border-b bg-slate-50 hover:bg-slate-100 cursor-pointer"
                                    onClick={() => toggleProductSubGroup(subKey)}
                                    data-testid={`product-subgroup-${subKey.replace(/[^a-zA-Z0-9]/g, '-')}`}
                                  >
                                    <td className="p-2 pl-4" colSpan={2}>
                                      <div className="flex items-center gap-1.5 pl-3">
                                        {subOpen ? <ChevronDown size={12} className="text-slate-600" /> : <ChevronRight size={12} className="text-slate-600" />}
                                        <span className="text-slate-800 font-medium text-xs uppercase tracking-wide">{sg.name}</span>
                                        <span className="text-[10px] font-normal text-slate-600 bg-slate-200 px-1.5 py-0.5 rounded">{sa.count}</span>
                                      </div>
                                    </td>
                                    <td className="p-2 text-right text-green-700 text-xs">₹{formatInt(sa.sales_amount)}</td>
                                    <td className="p-2 text-right text-gray-700 text-xs">
                                      {sa.purchase_qty > 0 ? `₹${formatInt(sa.sales_amount / sa.purchase_qty)}` : '-'}
                                    </td>
                                    <td className="p-2 text-right text-xs">{formatInt(sa.sales_qty)}</td>
                                    <td className="p-2 text-right text-orange-700 text-xs">₹{formatInt(sa.purchase_amount)}</td>
                                    <td className="p-2 text-right text-orange-700 text-xs">
                                      {sa.purchase_qty > 0 ? `₹${formatInt(sa.purchase_amount / sa.purchase_qty)}` : '-'}
                                    </td>
                                    <td className="p-2 text-right text-xs">{formatInt(sa.purchase_qty)} Kg</td>
                                    <td className="p-2 text-right text-red-700 text-xs">₹{formatInt(sa.wastage_amount)}</td>
                                    {productVertical === 'retail' && (
                                      <>
                                        <td className="p-2 text-right text-pink-700 text-xs">₹{formatInt(sa.rejection_amount)}</td>
                                        <td className="p-2 text-right text-purple-700 text-xs">₹{formatInt(sa.commission_amount)}</td>
                                      </>
                                    )}
                                    <td className={`p-2 text-right font-medium text-xs ${sa.profit >= 0 ? 'text-green-800' : 'text-red-800'}`}>
                                      {sa.profit >= 0 ? '+' : ''}₹{formatInt(sa.profit)}
                                    </td>
                                    <td className="p-2 text-right">
                                      <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                                        sa.margin >= 20 ? 'bg-green-100 text-green-700' :
                                        sa.margin >= 10 ? 'bg-yellow-100 text-yellow-700' :
                                        sa.margin >= 0 ? 'bg-orange-100 text-orange-700' :
                                        'bg-red-100 text-red-700'
                                      }`}>
                                        {formatPct(sa.margin)}%
                                      </span>
                                    </td>
                                    <td className={`p-2 text-right text-xs ${sa.profit_per_unit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                      ₹{formatInt(sa.profit_per_unit)}
                                    </td>
                                  </tr>
                                  {subOpen && sg.products.map((p, pIdx) => (
                                    <tr key={`${subKey}-${p.product}-${pIdx}`} className="border-b hover:bg-gray-50">
                                      <td className="p-2.5 text-center text-gray-500 text-xs">{pIdx + 1}</td>
                                      <td className="p-2.5 font-medium pl-8">
                                        <button
                                          onClick={() => loadProductDetail(p.product, productVertical)}
                                          className="text-left text-blue-600 hover:text-blue-800 hover:underline cursor-pointer"
                                          data-testid={`product-detail-btn-${groupKey}-${sg.name}-${pIdx}`.replace(/[^a-zA-Z0-9-]/g, '-')}
                                        >
                                          {p.product}
                                        </button>
                                      </td>
                                      <td className="p-2.5 text-right text-green-600">₹{formatInt(p.sales_amount)}</td>
                                      <td className="p-2.5 text-right text-gray-700">
                                        {p.purchase_qty > 0 ? `₹${formatInt(p.sales_amount / p.purchase_qty)}` : '-'}
                                      </td>
                                      <td className="p-2.5 text-right">{formatInt(p.sales_qty)}</td>
                                      <td className="p-2.5 text-right text-orange-600">₹{formatInt(p.purchase_amount)}</td>
                                      <td className="p-2.5 text-right text-orange-600">
                                        {p.purchase_qty > 0 ? `₹${formatInt(p.purchase_amount / p.purchase_qty)}` : '-'}
                                      </td>
                                      <td className="p-2.5 text-right">{formatInt(p.purchase_qty)} Kg</td>
                                      <td className="p-2.5 text-right text-red-600">₹{formatInt(p.wastage_amount)}</td>
                                      {productVertical === 'retail' && (
                                        <>
                                          <td className="p-2.5 text-right text-pink-600">
                                            <div>₹{formatInt(p.rejection_amount)}</div>
                                            <div className="text-xs text-pink-500">({formatPct(p.rejection_pct)}%)</div>
                                          </td>
                                          <td className="p-2.5 text-right text-purple-600">
                                            <div>₹{formatInt(p.commission_amount)}</div>
                                            <div className="text-xs text-purple-500">({formatPct(p.commission_pct)}%)</div>
                                          </td>
                                        </>
                                      )}
                                      <td className={`p-2.5 text-right font-semibold ${p.profit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                        {p.profit >= 0 ? '+' : ''}₹{formatInt(p.profit)}
                                      </td>
                                      <td className="p-2.5 text-right">
                                        <span className={`px-2 py-0.5 rounded text-xs font-medium ${
                                          p.margin >= 20 ? 'bg-green-100 text-green-700' :
                                          p.margin >= 10 ? 'bg-yellow-100 text-yellow-700' :
                                          p.margin >= 0 ? 'bg-orange-100 text-orange-700' :
                                          'bg-red-100 text-red-700'
                                        }`}>
                                          {formatPct(p.margin)}%
                                        </span>
                                      </td>
                                      <td className={`p-2.5 text-right ${p.profit_per_unit >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                        ₹{formatInt(p.profit_per_unit)}
                                      </td>
                                    </tr>
                                  ))}
                                </React.Fragment>
                              );
                            })}
                          </React.Fragment>
                        );
                      })
                    )}
                  </tbody>
                  {productPnlData.length > 0 && (
                    <tfoot className="bg-gray-100 font-semibold border-t-2">
                      {(() => {
                        // Pre-compute footer aggregates once so SP/kg and PP/kg
                        // can share denominators with the sum rows. Keeping the
                        // arithmetic inline would double the reduce() cost.
                        const totSales = productPnlData.reduce((s, p) => s + (p.sales_amount || 0), 0);
                        const totCogs = productPnlData.reduce((s, p) => s + (p.purchase_amount || 0), 0);
                        const totKg = productPnlData.reduce((s, p) => s + (p.purchase_qty || 0), 0);
                        const totSalesQty = productPnlData.reduce((s, p) => s + (p.sales_qty || 0), 0);
                        const totWastage = productPnlData.reduce((s, p) => s + (p.wastage_amount || 0), 0);
                        const totRejection = productPnlData.reduce((s, p) => s + (p.rejection_amount || 0), 0);
                        const totCommission = productPnlData.reduce((s, p) => s + (p.commission_amount || 0), 0);
                        const totProfit = productPnlData.reduce((s, p) => s + (p.profit || 0), 0);
                        return (
                          <tr>
                            <td className="p-2.5 text-center text-gray-400">-</td>
                            <td className="p-2.5">TOTAL ({productPnlData.length} products)</td>
                            <td className="p-2.5 text-right text-green-700">₹{formatInt(totSales)}</td>
                            <td className="p-2.5 text-right text-gray-700">{totKg > 0 ? `₹${formatInt(totSales / totKg)}` : '-'}</td>
                            <td className="p-2.5 text-right">{formatInt(totSalesQty)}</td>
                            <td className="p-2.5 text-right text-orange-700">₹{formatInt(totCogs)}</td>
                            <td className="p-2.5 text-right text-orange-700">{totKg > 0 ? `₹${formatInt(totCogs / totKg)}` : '-'}</td>
                            <td className="p-2.5 text-right">{formatInt(totKg)} Kg</td>
                            <td className="p-2.5 text-right text-red-700">₹{formatInt(totWastage)}</td>
                            {productVertical === 'retail' && (
                              <>
                                <td className="p-2.5 text-right text-pink-700">₹{formatInt(totRejection)}</td>
                                <td className="p-2.5 text-right text-purple-700">₹{formatInt(totCommission)}</td>
                              </>
                            )}
                            <td className={`p-2.5 text-right ${totProfit >= 0 ? 'text-green-700' : 'text-red-700'}`}>₹{formatInt(totProfit)}</td>
                            <td className="p-2.5 text-right">-</td>
                            <td className="p-2.5 text-right">-</td>
                          </tr>
                        );
                      })()}
                    </tfoot>
                  )}
                </table>
              </div>
              )}
            </CardContent>
          </Card>
        )}

        {activeTab === 'costs' && (
          <div className="space-y-4">
            {/* Summary Cards */}
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
              <Card className="bg-gradient-to-br from-blue-50 to-blue-100 border-blue-200">
                <CardContent className="p-4">
                  <div className="text-xs text-blue-700 font-medium">VARIABLE COSTS</div>
                  <div className="text-2xl font-bold text-blue-900">
                    ₹{(pnlData?.summary?.total_variable_expenses || 0).toLocaleString()}
                  </div>
                  <div className="text-xs text-blue-600">
                    Includes Labour: ₹{(pnlData?.summary?.total_labour_cost || 0).toLocaleString()}
                  </div>
                </CardContent>
              </Card>
              <Card className="bg-gradient-to-br from-orange-50 to-orange-100 border-orange-200">
                <CardContent className="p-4">
                  <div className="text-xs text-orange-700 font-medium">FIXED COSTS</div>
                  <div className="text-2xl font-bold text-orange-900">
                    ₹{(pnlData?.summary?.total_fixed_expenses || 0).toLocaleString()}
                  </div>
                  <div className="text-xs text-orange-600">Monthly recurring</div>
                </CardContent>
              </Card>
              <Card className="bg-gradient-to-br from-red-50 to-red-100 border-red-200">
                <CardContent className="p-4">
                  <div className="text-xs text-red-700 font-medium">TOTAL COSTS</div>
                  <div className="text-2xl font-bold text-red-900">
                    ₹{((pnlData?.summary?.total_variable_expenses || 0) + (pnlData?.summary?.total_fixed_expenses || 0)).toLocaleString()}
                  </div>
                  <div className="text-xs text-red-600">
                    {(((pnlData?.summary?.total_variable_expenses || 0) + (pnlData?.summary?.total_fixed_expenses || 0)) / (pnlData?.summary?.total_sales || 1) * 100).toFixed(1)}% of Sales
                  </div>
                </CardContent>
              </Card>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              {/* Variable Expenses */}
              <Card>
                <CardHeader className="py-3">
                  <CardTitle className="text-sm flex items-center gap-2 justify-between">
                    <span className="flex items-center gap-2">
                      <Receipt size={16} /> Variable Costs (incl. Labour)
                    </span>
                    <span className="text-xs font-normal text-blue-600">
                      ₹{(pnlData?.summary?.total_variable_expenses || 0).toLocaleString()}
                    </span>
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  {variableExpenseData.length > 0 ? (
                    <>
                      <ResponsiveContainer width="100%" height={200}>
                        <RePieChart>
                          <Pie
                            data={variableExpenseData}
                            cx="50%"
                            cy="50%"
                            labelLine={false}
                            outerRadius={70}
                            fill="#8884d8"
                            dataKey="value"
                            label={({ name, percent }) => `${name} ${(percent * 100).toFixed(0)}%`}
                          >
                            {variableExpenseData.map((entry, index) => (
                              <Cell key={`cell-${index}`} fill={COLORS[index % COLORS.length]} />
                            ))}
                          </Pie>
                          <Tooltip formatter={(value) => [`₹${value.toLocaleString()}`, '']} />
                        </RePieChart>
                      </ResponsiveContainer>
                      <div className="mt-2 space-y-1">
                        {variableExpenseData.map((exp, idx) => (
                          <div key={idx} className="flex justify-between text-xs">
                            <span className="flex items-center gap-1">
                              <span className="w-2 h-2 rounded" style={{ backgroundColor: COLORS[idx % COLORS.length] }}></span>
                              {exp.name}
                            </span>
                            <span className="font-medium">₹{exp.value.toLocaleString()}</span>
                          </div>
                        ))}
                      </div>
                    </>
                  ) : (
                    <div className="h-[250px] flex items-center justify-center text-gray-400">
                      No variable costs
                    </div>
                  )}
                </CardContent>
              </Card>

              {/* Fixed Expenses */}
              <Card>
                <CardHeader className="py-3">
                  <CardTitle className="text-sm flex items-center gap-2 justify-between">
                    <span className="flex items-center gap-2">
                      <Calculator size={16} /> Fixed Costs (Monthly)
                    </span>
                    <span className="text-xs font-normal text-orange-600">
                      ₹{(pnlData?.summary?.total_fixed_expenses || 0).toLocaleString()}
                    </span>
                  </CardTitle>
                </CardHeader>
                <CardContent>
                  {fixedExpenseData.length > 0 ? (
                    <>
                      <ResponsiveContainer width="100%" height={200}>
                        <RePieChart>
                          <Pie
                            data={fixedExpenseData}
                            cx="50%"
                            cy="50%"
                            labelLine={false}
                            outerRadius={70}
                            fill="#8884d8"
                            dataKey="value"
                            label={({ name, percent }) => `${name} ${(percent * 100).toFixed(0)}%`}
                          >
                            {fixedExpenseData.map((entry, index) => (
                              <Cell key={`cell-${index}`} fill={COLORS[(index + 3) % COLORS.length]} />
                            ))}
                          </Pie>
                          <Tooltip formatter={(value) => [`₹${value.toLocaleString()}`, '']} />
                        </RePieChart>
                      </ResponsiveContainer>
                      <div className="mt-2 space-y-1">
                        {fixedExpenseData.map((exp, idx) => (
                          <div key={idx} className="flex justify-between text-xs">
                            <span className="flex items-center gap-1">
                              <span className="w-2 h-2 rounded" style={{ backgroundColor: COLORS[(idx + 3) % COLORS.length] }}></span>
                              {exp.name}
                            </span>
                            <span className="font-medium">₹{exp.value.toLocaleString()}</span>
                          </div>
                        ))}
                      </div>
                    </>
                  ) : (
                    <div className="h-[250px] flex items-center justify-center text-gray-400">
                      No fixed costs
                    </div>
                  )}
                </CardContent>
              </Card>
            </div>

            {/* Purchase by Farmer */}
            <Card>
              <CardHeader className="py-3">
                <CardTitle className="text-sm flex items-center gap-2">
                  <Users size={16} /> Purchase by Farmer/Supplier
                </CardTitle>
              </CardHeader>
              <CardContent className="p-0">
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead className="bg-gray-50 border-b">
                      <tr>
                        <th className="p-2 text-left font-medium text-gray-500">#</th>
                        <th className="p-2 text-left font-medium text-gray-500">FARMER/SUPPLIER</th>
                        <th className="p-2 text-right font-medium text-gray-500">AMOUNT (₹)</th>
                        <th className="p-2 text-right font-medium text-gray-500">QUANTITY (Kg)</th>
                        <th className="p-2 text-right font-medium text-gray-500">AVG RATE (₹/Kg)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {purchaseByFarmer.length === 0 ? (
                        <tr>
                          <td colSpan={5} className="p-4 text-center text-gray-400">No purchases</td>
                        </tr>
                      ) : (
                        purchaseByFarmer.map((f, idx) => (
                          <tr key={idx} className="border-b hover:bg-gray-50">
                            <td className="p-2 text-gray-400">{idx + 1}</td>
                            <td className="p-2 font-medium">{f.farmer}</td>
                            <td className="p-2 text-right text-orange-600">₹{f.amount.toLocaleString()}</td>
                            <td className="p-2 text-right">{f.qty.toLocaleString()} Kg</td>
                            <td className="p-2 text-right">₹{(f.amount / f.qty || 0).toFixed(2)}</td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </CardContent>
            </Card>
          </div>
        )}

        {/* COGS Tab */}
        {activeTab === 'cogs' && (
          <div className="space-y-4">
            <Card>
              <CardHeader className="py-3">
                <div className="flex items-center justify-between flex-wrap gap-4">
                  <CardTitle className="text-sm flex items-center gap-2">
                    <Database size={16} /> COGS Snapshot — Sold Items
                  </CardTitle>
                  <div className="flex items-center gap-3">
                    <div className="flex items-center gap-2">
                      <Calendar size={14} className="text-gray-500" />
                      <Input type="date" value={cogsSnapshotDate}
                        onChange={(e) => setCogsSnapshotDate(e.target.value)}
                        className="h-8 text-xs w-36" />
                    </div>
                    <Button size="sm" variant="outline"
                      onClick={() => fetchCogsSnapshot(cogsSnapshotDate)}
                      disabled={cogsLoading}>
                      {cogsLoading ? <RefreshCw className="animate-spin" size={14} /> : <RefreshCw size={14} />}
                    </Button>
                  </div>
                </div>
                {/* Export Date Range Controls */}
                <div className="flex items-center gap-2 mt-2 flex-wrap">
                  <div className="flex items-center gap-1 text-xs text-gray-500">
                    <span>Export Range:</span>
                    <Input 
                      type="date" 
                      value={cogsExportFromDate || cogsSnapshotDate} 
                      onChange={(e) => setCogsExportFromDate(e.target.value)}
                      className="h-7 text-xs w-32"
                    />
                    <span>to</span>
                    <Input 
                      type="date" 
                      value={cogsExportToDate || cogsSnapshotDate} 
                      onChange={(e) => setCogsExportToDate(e.target.value)}
                      className="h-7 text-xs w-32"
                    />
                  </div>
                  <Button size="sm" variant="outline"
                    onClick={exportCogsToExcel}
                    disabled={cogsLoading || cogsExporting}
                    className="text-blue-600 border-blue-300 hover:bg-blue-50"
                    title="Export All / QC / Retail to Excel for date range">
                    {cogsExporting ? <RefreshCw className="animate-spin mr-1" size={14} /> : <FileSpreadsheet size={14} className="mr-1" />}
                    Export Excel
                  </Button>
                </div>
                {/* Sub-tabs mirror pnlOverviewViewMode pattern */}
                <div className="flex gap-1 mt-2">
                  {[
                    { key: 'all', label: 'All' },
                    { key: 'qc', label: 'QC' },
                    { key: 'retail', label: 'Retail' },
                  ].map(tab => (
                    <Button key={tab.key}
                      variant={cogsSubTab === tab.key ? 'default' : 'ghost'}
                      size="sm"
                      onClick={() => setCogsSubTab(tab.key)}
                      className={`text-xs h-6 px-2 ${cogsSubTab === tab.key ? 'bg-[#14532D]' : ''}`}>
                      {tab.label}
                    </Button>
                  ))}
                </div>
              </CardHeader>
              <CardContent className="pt-0">
                <div className="mb-4">
                  <Input placeholder="Search product..." value={cogsSearch}
                    onChange={(e) => setCogsSearch(e.target.value)}
                    className="h-8 text-xs max-w-xs" />
                </div>
                {cogsSnapshot && (
                  <div className="mb-4 text-xs text-gray-500">
                    Showing {filteredCogsProducts.length} sold items ({cogsSubTab === 'all' ? 'All' : cogsSubTab === 'qc' ? 'QC' : 'Retail'}) for {cogsSnapshot.date}
                  </div>
                )}
                {cogsLoading ? (
                  <div className="h-64 flex items-center justify-center">
                    <RefreshCw className="animate-spin text-gray-400" size={24} />
                  </div>
                ) : (
                  <div className="overflow-x-auto border rounded-lg">
                    <table className="w-full text-xs">
                      <thead className="bg-gray-50 border-b sticky top-0">
                        <tr>
                          <th className="p-2 text-center font-medium text-gray-500 w-10">S No</th>
                          <th className="p-2 text-left font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'product_name') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('product_name'); setCogsSortAsc(true); }
                              }}>
                            ITEM NAME {cogsSortField === 'product_name' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                          <th className="p-2 text-right font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'pp_per_kg') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('pp_per_kg'); setCogsSortAsc(true); }
                              }}>
                            PURCHASE PRICE {cogsSortField === 'pp_per_kg' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                          <th className="p-2 text-right font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'display_sp') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('display_sp'); setCogsSortAsc(true); }
                              }}>
                            SALES PRICE {cogsSortField === 'display_sp' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                          <th className="p-2 text-right font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'dispatch_qty') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('dispatch_qty'); setCogsSortAsc(false); }
                              }}>
                            DISPATCHED QTY {cogsSortField === 'dispatch_qty' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                          <th className="p-2 text-right font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'purchase_qty') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('purchase_qty'); setCogsSortAsc(false); }
                              }}
                              title="Quantity procured on this date (kg)">
                            PURCHASE QTY {cogsSortField === 'purchase_qty' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                          <th className="p-2 text-right font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'min_wholesale_qty') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('min_wholesale_qty'); setCogsSortAsc(false); }
                              }}>
                            MIN WHOLESALE QTY {cogsSortField === 'min_wholesale_qty' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                          <th className="p-2 text-center font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'unit') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('unit'); setCogsSortAsc(true); }
                              }}>
                            UNIT {cogsSortField === 'unit' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                          <th className="p-2 text-right font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'sp_cp_multiplier') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('sp_cp_multiplier'); setCogsSortAsc(false); }
                              }}>
                            SP/CP MULTIPLIER {cogsSortField === 'sp_cp_multiplier' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                          <th className="p-2 text-center font-medium text-gray-500 cursor-pointer hover:bg-gray-100"
                              onClick={() => {
                                if (cogsSortField === 'last_updated') setCogsSortAsc(!cogsSortAsc);
                                else { setCogsSortField('last_updated'); setCogsSortAsc(false); }
                              }}>
                            LAST UPDATED {cogsSortField === 'last_updated' && (cogsSortAsc ? '▲' : '▼')}
                          </th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredCogsProducts.length === 0 ? (
                          <tr><td colSpan={10} className="p-8 text-center text-gray-400">
                            {cogsSearch ? 'No products match your search' : 'No items sold on this date'}
                          </td></tr>
                        ) : (
                          filteredCogsProducts.map((product, idx) => {
                            // Row flag: dispatch is WHOLESALE-SIZED (>= min
                            // wholesale qty) AND margin is thin (SP/CP < 2.5x).
                            // These are the real risk rows - we moved a big
                            // qty at a thin margin, so the loss stings. Small
                            // sub-wholesale dispatches at thin margin are not
                            // flagged because the absolute exposure is tiny.
                            const minWQ = product.min_wholesale_qty ?? 15;
                            const dispQ = product.dispatch_qty ?? 0;
                            const mult = product.sp_cp_multiplier;
                            const wholesaleSized = (dispQ || 0) >= minWQ;
                            const thinMargin = mult != null && mult < 2.5;
                            const flagged = wholesaleSized && thinMargin;
                            return (
                            <tr
                              key={idx}
                              className={`border-b ${
                                flagged
                                  ? 'bg-red-50 border-l-4 border-l-red-500 hover:bg-red-100'
                                  : 'hover:bg-gray-50'
                              }`}
                              data-testid={flagged ? `cogs-row-flagged-${idx}` : `cogs-row-${idx}`}
                            >
                              <td className="p-2 text-center text-gray-400">{idx + 1}</td>
                              <td className="p-2 font-medium">
                                {product.product_name}
                                {flagged && (
                                  <span
                                    className="ml-2 inline-block px-1.5 py-0.5 text-[10px] font-semibold bg-red-500 text-white rounded"
                                    title="Wholesale-sized dispatch (>= min wholesale qty) sold at a thin margin (<2.5x SP/CP)"
                                  >
                                    THIN MARGIN
                                  </span>
                                )}
                              </td>
                              <td className="p-2 text-right">
                                {product.pp_per_kg != null
                                  ? <span className="font-medium">₹{product.pp_per_kg.toLocaleString()}</span>
                                  : <span className="text-gray-300">—</span>}
                              </td>
                              <td className="p-2 text-right">
                                {product.display_sp != null
                                  ? <span className="font-medium">₹{product.display_sp.toLocaleString()}</span>
                                  : <span className="text-gray-300">—</span>}
                              </td>
                              <td className="p-2 text-right">
                                {product.dispatch_qty != null
                                  ? <span className={`font-medium ${flagged ? 'text-red-700' : ''}`}>{product.dispatch_qty.toLocaleString()}</span>
                                  : <span className="text-gray-300">—</span>}
                              </td>
                              <td className="p-2 text-right">
                                {product.purchase_qty != null
                                  ? <span className="font-medium text-gray-700">{product.purchase_qty.toLocaleString()}</span>
                                  : <span className="text-gray-300">—</span>}
                              </td>
                              <td className="p-2 text-right">
                                <span className={`font-medium ${flagged ? 'text-red-700' : 'text-gray-600'}`}>
                                  {minWQ}
                                </span>
                              </td>
                              <td className="p-2 text-center text-gray-500">{product.unit || 'Kg'}</td>
                              <td className="p-2 text-right">
                                {product.sp_cp_multiplier != null
                                  ? <span className={`font-medium ${product.sp_cp_multiplier >= 2.5 ? 'text-green-600' : 'text-red-600'}`}>{product.sp_cp_multiplier.toFixed(2)}</span>
                                  : <span className="text-gray-300">—</span>}
                              </td>
                              <td className="p-2 text-center text-gray-400 text-[10px]">
                                {product.last_updated || '—'}
                              </td>
                            </tr>
                            );
                          })
                        )}
                      </tbody>
                    </table>
                  </div>
                )}
              </CardContent>
            </Card>
          </div>
        )}
      </div>

      {/* Customer Detail Modal */}
      {selectedCustomer && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-[60] p-4">
          <div className="bg-white rounded-lg shadow-xl w-full max-w-5xl max-h-[90vh] overflow-hidden flex flex-col">
            {/* Modal Header */}
            <div className="flex items-center justify-between p-4 border-b bg-gradient-to-r from-blue-50 to-white">
              <div>
                <h3 className="text-lg font-semibold text-blue-800 flex items-center gap-2">
                  <Users size={20} />
                  Customer P&L: {selectedCustomer}
                </h3>
                <p className="text-xs text-gray-500 mt-1">Date-wise breakdown of sales, purchases, and profit</p>
              </div>
              <button 
                onClick={() => { setSelectedCustomer(null); setCustomerDetailData(null); }} 
                className="p-2 hover:bg-gray-100 rounded-full"
              >
                <X size={20} />
              </button>
            </div>
            
            {/* Date Filters */}
            <div className="flex items-center gap-4 p-4 bg-gray-50 border-b">
              <div className="flex items-center gap-2">
                <Calendar size={16} className="text-gray-500" />
                <span className="text-sm text-gray-600">From:</span>
                <Input
                  type="date"
                  value={customerDetailDateFrom}
                  onChange={(e) => setCustomerDetailDateFrom(e.target.value)}
                  className="w-36 h-8 text-sm"
                />
              </div>
              <div className="flex items-center gap-2">
                <span className="text-sm text-gray-600">To:</span>
                <Input
                  type="date"
                  value={customerDetailDateTo}
                  onChange={(e) => setCustomerDetailDateTo(e.target.value)}
                  className="w-36 h-8 text-sm"
                />
              </div>
              <Button 
                variant="outline" 
                size="sm" 
                onClick={() => loadCustomerDetail(selectedCustomer)}
                disabled={loadingCustomerDetail}
              >
                <RefreshCw size={14} className={`mr-1 ${loadingCustomerDetail ? 'animate-spin' : ''}`} /> 
                {loadingCustomerDetail ? 'Loading...' : 'Apply'}
              </Button>
            </div>
            
            {/* Totals Summary */}
            {customerDetailData?.totals && (
              <div className="grid grid-cols-5 md:grid-cols-10 gap-2 p-4 bg-blue-50 border-b">
                {/* 1. SALES */}
                <div className="text-center p-2 bg-white rounded shadow-sm">
                  <p className="text-[10px] text-gray-500 font-medium">SALES</p>
                  <p className="text-sm font-bold text-green-600">₹{customerDetailData.totals.sales.toLocaleString()}</p>
                </div>
                {/* 2. QTY */}
                <div className="text-center p-2 bg-white rounded shadow-sm">
                  <p className="text-[10px] text-gray-500 font-medium">QTY</p>
                  <p className="text-sm font-bold">{customerDetailData.totals.qty.toLocaleString()}</p>
                </div>
                {/* 3. PURCHASE */}
                <div className="text-center p-2 bg-white rounded shadow-sm">
                  <p className="text-[10px] text-gray-500 font-medium">PURCHASE</p>
                  <p className="text-sm font-bold text-orange-600">₹{customerDetailData.totals.purchase.toLocaleString()}</p>
                </div>
                {/* 4. WASTAGE */}
                <div className="text-center p-2 bg-white rounded shadow-sm">
                  <p className="text-[10px] text-gray-500 font-medium">WASTAGE</p>
                  <p className="text-sm font-bold text-red-600">₹{customerDetailData.totals.wastage.toLocaleString()}</p>
                </div>
                {/* 5. REJECTION (for Retail) or GRN LOSS placeholder (for QC - shown in slot 7) */}
                <div className="text-center p-2 bg-white rounded shadow-sm">
                  <p className="text-[10px] text-gray-500 font-medium">REJECTION (COGS)</p>
                  <p className="text-sm font-bold text-amber-600">₹{(customerDetailData.totals.rejectionShare || 0).toLocaleString()}</p>
                </div>
                {/* 6. GROSS P/L with GM% = Sales - Purchase - Wastage - Rejection */}
                <div className="text-center p-2 bg-white rounded shadow-sm">
                  <p className="text-[10px] text-gray-500 font-medium">GROSS P/L</p>
                  <p className={`text-sm font-bold ${customerDetailData.totals.grossProfit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                    ₹{customerDetailData.totals.grossProfit.toLocaleString()}
                  </p>
                  <p className={`text-[9px] ${customerDetailData.totals.grossProfit >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                    ({customerDetailData.totals.sales > 0 ? ((customerDetailData.totals.grossProfit / customerDetailData.totals.sales) * 100).toFixed(1) : 0}%)
                  </p>
                </div>
                {/* 7. COMMISSION (for Retail) or GRN LOSS (for QC) */}
                <div className="text-center p-2 bg-white rounded shadow-sm">
                  <p className="text-[10px] text-gray-500 font-medium">
                    {customerDetailData.totals.customerType === 'QC' ? 'GRN LOSS' : 'COMMISSION'}
                  </p>
                  <p className="text-sm font-bold text-purple-600">
                    ₹{customerDetailData.totals.customerType === 'QC' 
                      ? (customerDetailData.totals.grnLossShare || 0).toLocaleString()
                      : (customerDetailData.totals.commissionFromPnl || 0).toLocaleString()}
                  </p>
                </div>
                {/* 8. VAR EXP */}
                <div className="text-center p-2 bg-white rounded shadow-sm relative" title="Only vertical-specific expenses (excludes shared 'All' expenses)">
                  <p className="text-[10px] text-gray-500 font-medium">VAR EXP</p>
                  <p className="text-sm font-bold text-pink-600">₹{(customerDetailData.totals.variableExpenses || 0).toLocaleString()}</p>
                  {/* View button for Retail customers with VE */}
                  {customerDetailData.totals.customerType === 'Retail' && customerDetailData.totals.retailerId && (customerDetailData.totals.variableExpenses || 0) > 0 && (
                    <button
                      onClick={() => loadVEDetail(customerDetailData.totals.retailerId)}
                      className="absolute -top-1 -right-1 w-5 h-5 bg-pink-100 hover:bg-pink-200 rounded-full flex items-center justify-center"
                      title="View VE Breakdown"
                    >
                      <Eye size={10} className="text-pink-600" />
                    </button>
                  )}
                </div>
                {/* 9. NET P/L = Gross P/L - Commission/GRN Loss - Variable Expense */}
                <div className="text-center p-2 bg-green-50 rounded shadow-sm border border-green-200">
                  <p className="text-[10px] text-green-600 font-medium">NET P/L</p>
                  <p className={`text-sm font-bold ${customerDetailData.totals.netProfit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                    ₹{customerDetailData.totals.netProfit.toLocaleString()}
                  </p>
                </div>
                {/* 10. AVG/DAY = Net P/L / Num of days */}
                <div className="text-center p-2 bg-indigo-50 rounded shadow-sm">
                  <p className="text-[10px] text-indigo-600 font-medium">AVG/DAY</p>
                  <p className={`text-sm font-bold ${(customerDetailData.totals.netProfit / (customerDetailData.periodDays || 1)) >= 0 ? 'text-indigo-700' : 'text-red-700'}`}>
                    ₹{(customerDetailData.totals.netProfit / (customerDetailData.periodDays || 1)).toLocaleString(undefined, { maximumFractionDigits: 0 })}
                  </p>
                </div>
              </div>
            )}
            
            {/* Daily Breakdown Table */}
            <div className="flex-1 overflow-auto p-4">
              {loadingCustomerDetail ? (
                <div className="flex items-center justify-center h-48">
                  <RefreshCw size={24} className="animate-spin text-blue-500" />
                  <span className="ml-2 text-gray-500">Loading customer data...</span>
                </div>
              ) : customerDetailData?.daily?.length > 0 ? (
                <table className="w-full text-xs">
                  <thead className="bg-gray-100 sticky top-0">
                    <tr>
                      <th className="p-2 text-left font-medium text-gray-600 w-8"></th>
                      <th className="p-2 text-left font-medium text-gray-600">DATE</th>
                      <th className="p-2 text-right font-medium text-green-600">SALES</th>
                      <th className="p-2 text-right font-medium text-gray-600">QTY</th>
                      <th className="p-2 text-right font-medium text-red-600">COGS</th>
                      <th className="p-2 text-right font-medium text-orange-600">WASTAGE</th>
                      <th className="p-2 text-right font-medium text-rose-600">REJECTION</th>
                      <th className="p-2 text-right font-medium text-emerald-600">GROSS P/L</th>
                      <th className="p-2 text-right font-medium text-gray-600">GM %</th>
                      <th className="p-2 text-right font-medium text-amber-600">COMMISSION</th>
                      <th className="p-2 text-right font-medium text-green-700">NET P/L</th>
                      <th className="p-2 text-right font-medium text-gray-600">NM %</th>
                      <th className="p-2 text-right font-medium text-purple-600">₹/UNIT</th>
                    </tr>
                  </thead>
                  <tbody>
                    {customerDetailData.daily.map((day, idx) => (
                      <React.Fragment key={idx}>
                        <tr 
                          className="border-b hover:bg-blue-50 cursor-pointer"
                          onClick={() => toggleCustomerDateExpand(day.date)}
                        >
                          <td className="p-2">
                            {expandedCustomerDates[day.date] ? (
                              <ChevronDown size={14} className="text-blue-500" />
                            ) : (
                              <ChevronRight size={14} className="text-gray-400" />
                            )}
                          </td>
                          <td className="p-2 font-medium">
                            {new Date(day.date).toLocaleDateString('en-IN', { day: '2-digit', month: 'short' })}
                          </td>
                          <td className="p-2 text-right text-green-600 font-medium">₹{day.sales.toLocaleString()}</td>
                          <td className="p-2 text-right">{day.qty.toLocaleString()}</td>
                          <td className="p-2 text-right text-red-600">₹{day.purchase.toLocaleString()}</td>
                          <td className="p-2 text-right text-orange-600">{day.wastage > 0 ? `₹${day.wastage.toLocaleString()}` : '-'}</td>
                          <td className="p-2 text-right text-rose-600">
                            {day.rejection > 0 ? (
                              <>
                                ₹{Math.round(day.rejection).toLocaleString()}
                                <span className="text-[9px] ml-0.5 text-rose-400">
                                  ({day.rejectionPct?.toFixed(1)}%)
                                </span>
                              </>
                            ) : '-'}
                          </td>
                          <td className={`p-2 text-right font-semibold ${day.grossProfit >= 0 ? 'text-emerald-700' : 'text-red-700'}`}>
                            ₹{Math.round(day.grossProfit).toLocaleString()}
                          </td>
                          <td className="p-2 text-right">
                            <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                              day.grossMargin >= 20 ? 'bg-green-100 text-green-700' : 
                              day.grossMargin >= 0 ? 'bg-yellow-100 text-yellow-700' :
                              'bg-red-100 text-red-700'
                            }`}>
                              {day.grossMargin.toFixed(1)}%
                            </span>
                          </td>
                          <td className="p-2 text-right text-amber-600">{day.commission > 0 ? `₹${Math.round(day.commission).toLocaleString()}` : '-'}</td>
                          <td className={`p-2 text-right font-semibold ${day.netProfit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                            ₹{Math.round(day.netProfit).toLocaleString()}
                          </td>
                          <td className="p-2 text-right">
                            <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                              day.netMargin >= 10 ? 'bg-green-100 text-green-700' : 
                              day.netMargin >= 0 ? 'bg-yellow-100 text-yellow-700' :
                              'bg-red-100 text-red-700'
                            }`}>
                              {day.netMargin.toFixed(1)}%
                            </span>
                          </td>
                          <td className={`p-2 text-right ${day.profitPerUnit >= 0 ? 'text-purple-600' : 'text-red-600'}`}>
                            ₹{day.profitPerUnit.toFixed(1)}
                          </td>
                        </tr>
                        {/* Product-wise breakdown row */}
                        {expandedCustomerDates[day.date] && day.items && day.items.length > 0 && (
                          <tr className="bg-blue-50/50">
                            <td colSpan={13} className="p-2">
                              <div className="bg-white rounded border overflow-hidden">
                                <table className="w-full text-[10px]">
                                  <thead className="bg-gray-50">
                                    <tr>
                                      <th className="p-1.5 text-left font-medium text-gray-600">PRODUCT</th>
                                      <th className="p-1.5 text-center font-medium text-gray-600">QTY</th>
                                      <th className="p-1.5 text-center font-medium text-gray-600">KG</th>
                                      <th className="p-1.5 text-right font-medium text-green-600">REVENUE</th>
                                      <th className="p-1.5 text-right font-medium text-orange-600">COGS</th>
                                      <th className="p-1.5 text-right font-medium text-red-600">WASTAGE</th>
                                      <th className="p-1.5 text-right font-medium text-amber-600">COMM.</th>
                                      <th className="p-1.5 text-right font-medium text-gray-600">PROFIT</th>
                                      <th className="p-1.5 text-right font-medium text-gray-600">GM %</th>
                                      <th className="p-1.5 text-right font-medium text-gray-600">₹/QTY</th>
                                    </tr>
                                  </thead>
                                  <tbody>
                                    {day.items.map((item, itemIdx) => (
                                      <tr key={itemIdx} className="border-t hover:bg-gray-50">
                                        <td className="p-1.5 font-medium">{item.product}</td>
                                        <td className="p-1.5 text-center">{item.supplied_qty}</td>
                                        <td className="p-1.5 text-center">{item.supplied_kg?.toFixed(2)}</td>
                                        <td className="p-1.5 text-right text-green-600">₹{item.revenue?.toLocaleString()}</td>
                                        <td className="p-1.5 text-right text-orange-600">₹{item.cogs?.toLocaleString()}</td>
                                        <td className="p-1.5 text-right text-red-600">
                                          {item.wastage_value > 0 ? `₹${item.wastage_value?.toLocaleString()}` : '-'}
                                        </td>
                                        <td className="p-1.5 text-right text-amber-600">
                                          {item.commission > 0 ? `₹${item.commission?.toLocaleString()}` : '-'}
                                        </td>
                                        <td className={`p-1.5 text-right font-medium ${item.gross_profit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                                          ₹{item.gross_profit?.toLocaleString()}
                                        </td>
                                        <td className="p-1.5 text-right">
                                          <span className={`px-1.5 py-0.5 rounded text-[9px] ${
                                            item.gross_margin >= 30 ? 'bg-green-100 text-green-700' : 
                                            item.gross_margin >= 15 ? 'bg-blue-100 text-blue-700' :
                                            item.gross_margin >= 0 ? 'bg-yellow-100 text-yellow-700' :
                                            'bg-red-100 text-red-700'
                                          }`}>
                                            {item.gross_margin?.toFixed(1)}%
                                          </span>
                                        </td>
                                        <td className={`p-1.5 text-right ${item.profit_per_qty >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                                          ₹{item.profit_per_qty?.toFixed(2)}
                                        </td>
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            </td>
                          </tr>
                        )}
                      </React.Fragment>
                    ))}
                  </tbody>
                </table>
              ) : (
                <div className="flex items-center justify-center h-48 text-gray-400">
                  No data found for this customer in the selected date range
                </div>
              )}
            </div>
            
            {/* Modal Footer */}
            <div className="p-3 border-t bg-gray-50 text-center">
              <Button variant="outline" onClick={() => { setSelectedCustomer(null); setCustomerDetailData(null); }}>
                Close
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* Product Detail Modal */}
      {selectedProduct && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4" onClick={() => setSelectedProduct(null)}>
          <div className="bg-white rounded-xl shadow-2xl w-full max-w-6xl max-h-[85vh] overflow-hidden" onClick={(e) => e.stopPropagation()}>
            {/* Modal Header */}
            <div className={`p-4 border-b text-white ${
              productVertical === 'qc' 
                ? 'bg-gradient-to-r from-emerald-600 to-emerald-500' 
                : productVertical === 'retail'
                  ? 'bg-gradient-to-r from-blue-600 to-blue-500'
                  : 'bg-gradient-to-r from-[#14532D] to-green-700'
            }`}>
              <div className="flex justify-between items-center">
                <div>
                  <h2 className="text-lg font-bold flex items-center gap-2">
                    <Package size={20} />
                    {selectedProduct} - Date-wise Details
                    {productVertical !== 'all' && (
                      <span className={`ml-2 px-2 py-0.5 rounded text-xs font-medium ${
                        productVertical === 'qc' 
                          ? 'bg-white/20' 
                          : 'bg-white/20'
                      }`}>
                        {productVertical === 'qc' ? 'Quick Commerce' : 'Retail'}
                      </span>
                    )}
                  </h2>
                  <p className="text-white/80 text-xs mt-1">
                    {productDateFrom} to {productDateTo} ({productDetailData.length} days with data)
                  </p>
                </div>
                <button 
                  onClick={() => setSelectedProduct(null)}
                  className="p-2 hover:bg-white/20 rounded-lg transition-colors"
                >
                  <X size={20} />
                </button>
              </div>
            </div>

            {/* Modal Content */}
            <div className="overflow-auto max-h-[calc(85vh-140px)]">
              {loadingProductDetail ? (
                <div className="flex items-center justify-center h-48">
                  <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-[#14532D]"></div>
                </div>
              ) : productDetailData.length > 0 ? (
                <table className="w-full text-sm">
                  <thead className="bg-gray-50 sticky top-0">
                    <tr>
                      <th className="p-2 text-left font-medium text-gray-600 text-xs">DATE</th>
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">SALES (₹)</th>
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">SALES QTY</th>
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">AVG SP</th>
                      <th className="p-2 text-right font-medium text-orange-600 text-xs">COGS (₹)</th>
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">COGS QTY</th>
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">AVG PP</th>
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">WASTAGE</th>
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">WASTAGE %</th>
                      {productVertical === 'retail' && (
                        <>
                          <th className="p-2 text-right font-medium text-pink-600 text-xs">REJECTION</th>
                          <th className="p-2 text-right font-medium text-purple-600 text-xs">COMMISSION</th>
                        </>
                      )}
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">GROSS P/L</th>
                      <th className="p-2 text-right font-medium text-gray-600 text-xs">MARGIN %</th>
                    </tr>
                  </thead>
                  <tbody>
                    {productDetailData.map((day, idx) => {
                      const dateKey = `pdate-${day.date}`;
                      const dateOpen = !!expandedProductDates[dateKey];
                      const detailColSpan = productVertical === 'retail' ? 13 : 11;
                      // Build retailer-wise breakdown for the expanded sub-row
                      const byCustomer = {};
                      (day.line_items || []).forEach((it) => {
                        const c = it.customer || 'Unknown';
                        if (!byCustomer[c]) {
                          byCustomer[c] = {
                            customer: c,
                            customer_type: it.customer_type || '',
                            sales_amount: 0, sales_qty: 0, sales_kg: 0,
                            purchase_amount: 0, wastage_amount: 0,
                            rejection_cogs_sum: 0,
                            commission_sum: 0,
                          };
                        }
                        byCustomer[c].sales_amount += it.revenue || 0;
                        byCustomer[c].sales_qty += it.supplied_qty || 0;
                        byCustomer[c].sales_kg += it.supplied_kg || 0;
                        byCustomer[c].purchase_amount += it.cogs || 0;
                        byCustomer[c].wastage_amount += it.wastage_value || 0;
                        byCustomer[c].rejection_cogs_sum += it.rejection_cogs || 0;
                        byCustomer[c].commission_sum += it.commission || 0;
                      });
                      // Scale per-customer rejection so children sum to the parent date-row rejection
                      const parentRejection = day.rejection_amount || 0;
                      const parentRejectionKg = day.rejection_kg || 0;
                      const totalChildRejCogs = Object.values(byCustomer)
                        .reduce((s, cr) => s + (cr.rejection_cogs_sum || 0), 0);
                      const parentSales = Object.values(byCustomer)
                        .reduce((s, cr) => s + (cr.sales_amount || 0), 0);
                      const customerRows = Object.values(byCustomer).map((cr) => {
                        const avgSP = cr.sales_kg > 0 ? (cr.sales_amount / cr.sales_kg) : 0;
                        const avgPP = cr.sales_kg > 0 ? (cr.purchase_amount / cr.sales_kg) : 0;
                        // Allocate rejection: proportional to rejection_cogs if any exist; else by sales
                        let allocationRatio = 0;
                        let rejection_amount = 0;
                        let rejection_kg = 0;
                        if (productVertical === 'retail' && (parentRejection > 0 || parentRejectionKg > 0)) {
                          if (totalChildRejCogs > 0) {
                            allocationRatio = (cr.rejection_cogs_sum || 0) / totalChildRejCogs;
                          } else if (parentSales > 0) {
                            allocationRatio = (cr.sales_amount || 0) / parentSales;
                          }
                          rejection_amount = parentRejection * allocationRatio;
                          rejection_kg = parentRejectionKg * allocationRatio;
                        }
                        // Commission = sum of this customer's line-item commissions (honours
                        // the retailer's real rate — 15% / 20% / 0%), never a flat 20%.
                        const commission_amount = productVertical === 'retail' ? (cr.commission_sum || 0) : 0;
                        const commission_pct = (commission_amount > 0 && cr.sales_amount > 0)
                          ? (commission_amount / cr.sales_amount) * 100
                          : 0;
                        const gross_profit = productVertical === 'retail'
                          ? cr.sales_amount - cr.purchase_amount - cr.wastage_amount - rejection_amount - commission_amount
                          : cr.sales_amount - cr.purchase_amount - cr.wastage_amount;
                        const margin = cr.sales_amount > 0 ? (gross_profit / cr.sales_amount) * 100 : 0;
                        // Use the parent day's wastage_pct for per-customer rows so the shown % stays
                        // consistent with the parent row's product-level Wastage % metric.
                        const wastagePct = parseFloat(day.wastage_pct || 0) || 0;
                        // Kg-based rejection % matches the day row and the product row.
                        const rejection_pct = cr.sales_kg > 0 ? (rejection_kg / cr.sales_kg) * 100 : 0;
                        return { ...cr, avgSP, avgPP, rejection_amount, rejection_kg, commission_amount, commission_pct, gross_profit, margin, wastagePct, rejection_pct };
                      }).sort((a, b) => b.sales_amount - a.sales_amount);

                      return (
                        <React.Fragment key={idx}>
                          <tr className={`border-b hover:bg-gray-50 ${idx % 2 === 0 ? 'bg-white' : 'bg-gray-50/50'}`}>
                            <td className="p-2 font-medium text-xs">
                              <button
                                type="button"
                                onClick={() => toggleProductDate(dateKey)}
                                disabled={customerRows.length === 0}
                                className={`flex items-center gap-1 ${customerRows.length === 0 ? 'opacity-50 cursor-default' : 'hover:text-blue-700'}`}
                                data-testid={`product-date-toggle-${day.date}`}
                              >
                                {customerRows.length > 0 && (
                                  dateOpen ? <ChevronDown size={12} className="text-blue-500" /> : <ChevronRight size={12} className="text-blue-500" />
                                )}
                                {new Date(day.date).toLocaleDateString('en-IN', { weekday: 'short', day: '2-digit', month: 'short' })}
                              </button>
                            </td>
                            <td className="p-2 text-right text-green-600 text-xs">₹{formatInt(day.sales_amount)}</td>
                            <td className="p-2 text-right text-xs">{formatInt(day.sales_qty)}</td>
                            <td className="p-2 text-right text-green-700 text-xs font-medium">₹{formatInt(day.avg_selling_price)}</td>
                            <td className="p-2 text-right text-orange-600 text-xs">₹{formatInt(day.purchase_amount)}</td>
                            <td className="p-2 text-right text-xs">{formatInt(day.purchase_qty)} Kg</td>
                            <td className="p-2 text-right text-orange-700 text-xs font-medium">₹{formatInt(day.avg_purchase_price)}</td>
                            <td className="p-2 text-right text-red-600 text-xs">₹{formatInt(day.wastage_amount)}</td>
                            <td className="p-2 text-right text-xs">
                              <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                                day.wastage_pct <= 5 ? 'bg-green-100 text-green-700' :
                                day.wastage_pct <= 15 ? 'bg-yellow-100 text-yellow-700' :
                                day.wastage_pct <= 25 ? 'bg-orange-100 text-orange-700' :
                                'bg-red-100 text-red-700'
                              }`}>
                                {formatPct(day.wastage_pct)}%
                              </span>
                            </td>
                            {productVertical === 'retail' && (
                              <>
                                <td className="p-2 text-right text-pink-600 text-xs">
                                  <div>₹{formatInt(day.rejection_amount)}</div>
                                  <div className="text-[10px] text-pink-500">({formatPct(day.rejection_pct)}%)</div>
                                </td>
                                <td className="p-2 text-right text-purple-600 text-xs">
                                  <div>₹{formatInt(day.commission_amount)}</div>
                                  <div className="text-[10px] text-purple-500">({formatPct(day.commission_pct)}%)</div>
                                </td>
                              </>
                            )}
                            <td className={`p-2 text-right font-semibold text-xs ${day.gross_profit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                              {day.gross_profit >= 0 ? '+' : ''}₹{formatInt(day.gross_profit)}
                            </td>
                            <td className="p-2 text-right text-xs">
                              <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                                day.margin >= 20 ? 'bg-green-100 text-green-700' :
                                day.margin >= 10 ? 'bg-yellow-100 text-yellow-700' :
                                day.margin >= 0 ? 'bg-orange-100 text-orange-700' :
                                'bg-red-100 text-red-700'
                              }`}>
                                {formatPct(day.margin)}%
                              </span>
                            </td>
                          </tr>
                          {dateOpen && customerRows.length > 0 && (
                            <tr className="bg-blue-50/40 border-b" data-testid={`product-date-retailers-${day.date}`}>
                              <td colSpan={detailColSpan} className="p-0">
                                <table className="w-full text-[11px]">
                                  <thead>
                                    <tr className="bg-blue-100/70 text-blue-900">
                                      <th className="p-1.5 text-left pl-6">CUSTOMER</th>
                                      <th className="p-1.5 text-right">SALES</th>
                                      <th className="p-1.5 text-right">SALES QTY</th>
                                      <th className="p-1.5 text-right">AVG SP</th>
                                      <th className="p-1.5 text-right">COGS</th>
                                      <th className="p-1.5 text-right">COGS QTY</th>
                                      <th className="p-1.5 text-right">AVG PP</th>
                                      <th className="p-1.5 text-right">WASTAGE</th>
                                      <th className="p-1.5 text-right">WASTAGE %</th>
                                      {productVertical === 'retail' && (
                                        <>
                                          <th className="p-1.5 text-right">REJECTION</th>
                                          <th className="p-1.5 text-right">COMMISSION</th>
                                        </>
                                      )}
                                      <th className="p-1.5 text-right">GROSS P/L</th>
                                      <th className="p-1.5 text-right">MARGIN %</th>
                                    </tr>
                                  </thead>
                                  <tbody>
                                    {customerRows.map((cr, cIdx) => (
                                      <tr key={cIdx} className="border-b border-blue-100 hover:bg-blue-100/40">
                                        <td className="p-1.5 pl-6 font-medium text-blue-900">
                                          {cr.customer}
                                          {cr.customer_type && (
                                            <span className="ml-1.5 text-[9px] bg-white/70 text-blue-700 px-1 rounded border border-blue-200">{cr.customer_type}</span>
                                          )}
                                        </td>
                                        <td className="p-1.5 text-right text-green-700">₹{formatInt(cr.sales_amount)}</td>
                                        <td className="p-1.5 text-right">{formatInt(cr.sales_qty)}</td>
                                        <td className="p-1.5 text-right text-green-700">₹{formatInt(cr.avgSP)}</td>
                                        <td className="p-1.5 text-right text-orange-700">₹{formatInt(cr.purchase_amount)}</td>
                                        <td className="p-1.5 text-right">{formatInt(cr.sales_kg)} Kg</td>
                                        <td className="p-1.5 text-right text-orange-700">₹{formatInt(cr.avgPP)}</td>
                                        <td className="p-1.5 text-right text-red-700">₹{formatInt(cr.wastage_amount)}</td>
                                        <td className="p-1.5 text-right">{formatPct(cr.wastagePct)}%</td>
                                        {productVertical === 'retail' && (
                                          <>
                                            <td className="p-1.5 text-right text-pink-700">
                                              <div>₹{formatInt(cr.rejection_amount)}</div>
                                              <div className="text-[9px] text-pink-500">({formatPct(cr.rejection_pct)}%)</div>
                                            </td>
                                            <td className="p-1.5 text-right text-purple-700">
                                              <div>₹{formatInt(cr.commission_amount)}</div>
                                              <div className="text-[9px] text-purple-500">({formatPct(cr.commission_pct)}%)</div>
                                            </td>
                                          </>
                                        )}
                                        <td className={`p-1.5 text-right font-semibold ${cr.gross_profit >= 0 ? 'text-green-800' : 'text-red-800'}`}>
                                          {cr.gross_profit >= 0 ? '+' : ''}₹{formatInt(cr.gross_profit)}
                                        </td>
                                        <td className="p-1.5 text-right">
                                          <span className={`px-1 py-0.5 rounded text-[9px] font-medium ${
                                            cr.margin >= 20 ? 'bg-green-100 text-green-700' :
                                            cr.margin >= 10 ? 'bg-yellow-100 text-yellow-700' :
                                            cr.margin >= 0 ? 'bg-orange-100 text-orange-700' :
                                            'bg-red-100 text-red-700'
                                          }`}>
                                            {formatPct(cr.margin)}%
                                          </span>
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
                  <tfoot className="bg-gray-100 font-semibold border-t-2 text-xs">
                    {(() => {
                      const totals = productDetailData.reduce((acc, d) => ({
                        sales: acc.sales + (d.sales_amount || 0),
                        salesQty: acc.salesQty + (d.sales_qty || 0),
                        salesKg: acc.salesKg + (d.sales_kg || 0),  // Use sales_kg for avg SP calculation
                        purchase: acc.purchase + (d.purchase_amount || 0),
                        purchaseQty: acc.purchaseQty + (d.purchase_qty || 0),
                        wastage: acc.wastage + (d.wastage_amount || 0),
                        rejection: acc.rejection + (d.rejection_amount || 0),
                        rejectionKg: acc.rejectionKg + (d.rejection_kg || 0),
                        commission: acc.commission + (d.commission_amount || 0),
                        grossProfit: acc.grossProfit + (d.gross_profit || 0)
                      }), { sales: 0, salesQty: 0, salesKg: 0, purchase: 0, purchaseQty: 0, wastage: 0, rejection: 0, rejectionKg: 0, commission: 0, grossProfit: 0 });

                      // Avg SP / PP per Kg + percentages — calculations stay at
                      // FULL precision, formatInt / formatPct round at display.
                      const avgSP = totals.salesKg > 0 ? (totals.sales / totals.salesKg) : 0;
                      const avgPP = totals.purchaseQty > 0 ? (totals.purchase / totals.purchaseQty) : 0;
                      const wastagePct = (totals.wastage + totals.purchase) > 0 ? ((totals.wastage / (totals.wastage + totals.purchase)) * 100) : 0;
                      // Kg-based rejection % at the total row too.
                      const rejectionPct = totals.salesKg > 0 ? ((totals.rejectionKg / totals.salesKg) * 100) : 0;
                      const commissionPct = totals.sales > 0 ? ((totals.commission / totals.sales) * 100) : 0;
                      const marginPct = totals.sales > 0 ? ((totals.grossProfit / totals.sales) * 100) : 0;
                      
                      return (
                        <tr>
                          <td className="p-2 font-bold">TOTAL</td>
                          <td className="p-2 text-right text-green-700">₹{formatInt(totals.sales)}</td>
                          <td className="p-2 text-right">{formatInt(totals.salesQty)}</td>
                          <td className="p-2 text-right text-green-700 font-bold">₹{formatInt(avgSP)}</td>
                          <td className="p-2 text-right text-orange-700">₹{formatInt(totals.purchase)}</td>
                          <td className="p-2 text-right">{formatInt(totals.purchaseQty)} Kg</td>
                          <td className="p-2 text-right text-orange-700 font-bold">₹{formatInt(avgPP)}</td>
                          <td className="p-2 text-right text-red-700">₹{formatInt(totals.wastage)}</td>
                          <td className="p-2 text-right">
                            <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                              wastagePct <= 5 ? 'bg-green-100 text-green-700' : 
                              wastagePct <= 15 ? 'bg-yellow-100 text-yellow-700' : 
                              wastagePct <= 25 ? 'bg-orange-100 text-orange-700' :
                              'bg-red-100 text-red-700'
                            }`}>
                              {formatPct(wastagePct)}%
                            </span>
                          </td>
                          {productVertical === 'retail' && (
                            <>
                              <td className="p-2 text-right text-pink-700">
                                <div>₹{formatInt(totals.rejection)}</div>
                                <div className="text-[10px]">({formatPct(rejectionPct)}%)</div>
                              </td>
                              <td className="p-2 text-right text-purple-700">
                                <div>₹{formatInt(totals.commission)}</div>
                                <div className="text-[10px]">({formatPct(commissionPct)}%)</div>
                              </td>
                            </>
                          )}
                          <td className={`p-2 text-right ${totals.grossProfit >= 0 ? 'text-green-700' : 'text-red-700'}`}>
                            ₹{formatInt(totals.grossProfit)}
                          </td>
                          <td className="p-2 text-right">
                            <span className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                              marginPct >= 20 ? 'bg-green-100 text-green-700' : 
                              marginPct >= 10 ? 'bg-yellow-100 text-yellow-700' : 
                              marginPct >= 0 ? 'bg-orange-100 text-orange-700' :
                              'bg-red-100 text-red-700'
                            }`}>
                              {formatPct(marginPct)}%
                            </span>
                          </td>
                        </tr>
                      );
                    })()}
                  </tfoot>
                </table>
              ) : (
                <div className="flex items-center justify-center h-48 text-gray-400">
                  No data found for this product in the selected date range
                </div>
              )}
            </div>
            
            {/* Modal Footer */}
            <div className="p-3 border-t bg-gray-50 text-center">
              <Button variant="outline" onClick={() => setSelectedProduct(null)}>
                Close
              </Button>
            </div>
          </div>
        </div>
      )}
      
      {/* VE Detail Modal */}
      {showVEDetailModal && veDetailData && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-[60]">
          <div className="bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[80vh] flex flex-col">
            {/* Modal Header */}
            <div className="p-4 border-b flex justify-between items-center">
              <div>
                <h3 className="text-lg font-bold">Variable Expense Breakdown</h3>
                <p className="text-sm text-gray-500">
                  {(veDetailData.total_share || 0) > 0 ? (
                    <>Direct allocation: ₹{(veDetailData.total_share || 0).toLocaleString()}</>
                  ) : (
                    <>All expenses allocated by sales proportion</>
                  )}
                </p>
              </div>
              <button
                onClick={() => setShowVEDetailModal(false)}
                className="p-2 hover:bg-gray-100 rounded-full"
              >
                <X size={18} />
              </button>
            </div>
            
            {/* Modal Content */}
            <div className="flex-1 overflow-auto p-4">
              {loadingVEDetail ? (
                <div className="flex items-center justify-center h-32">
                  <RefreshCw size={24} className="animate-spin text-pink-500" />
                </div>
              ) : veDetailData.expenses?.length > 0 ? (
                <table className="w-full text-xs">
                  <thead className="bg-gray-100 sticky top-0">
                    <tr>
                      <th className="p-2 text-left font-medium text-gray-600">DATE</th>
                      <th className="p-2 text-left font-medium text-gray-600">CATEGORY</th>
                      <th className="p-2 text-left font-medium text-gray-600">SPLIT TYPE</th>
                      <th className="p-2 text-center font-medium text-gray-600"># RETAILERS</th>
                      <th className="p-2 text-right font-medium text-gray-600">ORIGINAL AMT</th>
                      <th className="p-2 text-right font-medium text-pink-600">YOUR SHARE</th>
                    </tr>
                  </thead>
                  <tbody>
                    {veDetailData.expenses.map((exp, idx) => (
                      <tr key={idx} className="border-b hover:bg-gray-50">
                        <td className="p-2">
                          {new Date(exp.date).toLocaleDateString('en-IN', { day: '2-digit', month: 'short' })}
                        </td>
                        <td className="p-2">
                          <span className="px-2 py-0.5 bg-gray-100 rounded text-xs">{exp.category}</span>
                        </td>
                        <td className="p-2">
                          <span className={`px-2 py-0.5 rounded text-xs ${
                            exp.split_type === 'all_equal' ? 'bg-blue-100 text-blue-700' :
                            exp.split_type === 'selected' ? 'bg-purple-100 text-purple-700' :
                            'bg-green-100 text-green-700'
                          }`}>
                            {exp.split_type === 'all_equal' ? 'All Equal' :
                             exp.split_type === 'selected' ? 'Selected' : 'Proportional'}
                          </span>
                        </td>
                        <td className="p-2 text-center">
                          {exp.retailers_included === -1 ? (
                            <span className="text-gray-400 text-[10px]">By Sales</span>
                          ) : exp.retailers_included}
                        </td>
                        <td className="p-2 text-right text-gray-600">₹{exp.original_amount?.toLocaleString()}</td>
                        <td className="p-2 text-right font-medium text-pink-600">
                          {exp.split_type === 'proportional' ? (
                            <span className="text-gray-400 text-[10px]">% of sales</span>
                          ) : (
                            `₹${exp.retailer_share?.toLocaleString()}`
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <div className="flex items-center justify-center h-32 text-gray-400">
                  No variable expenses found for this retailer
                </div>
              )}
            </div>
            
            {/* Modal Footer */}
            <div className="p-3 border-t bg-gray-50 text-center">
              <Button variant="outline" onClick={() => setShowVEDetailModal(false)}>
                Close
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* Variable Expense Breakdown Modal */}
      <Dialog open={showVarExpModal} onOpenChange={setShowVarExpModal}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Eye size={18} />
              Variable Expenses - {varExpVertical === 'qc' ? 'Quick Commerce' : 'Retail'}
            </DialogTitle>
          </DialogHeader>
          <div className="space-y-4 py-2">
            {pnlData && varExpVertical && (
              <>
                {/* Labour Cost Section */}
                <div className="bg-blue-50 rounded-lg p-3">
                  <div className="flex items-center justify-between mb-2">
                    <span className="text-sm font-medium text-blue-800">Labour Cost</span>
                    <span className="text-sm font-bold text-blue-900">
                      {formatCurrency(pnlData.vertical_bifurcation[varExpVertical]?.labour_cost || 0)}
                    </span>
                  </div>
                  <div className="text-xs text-blue-600">
                    Based on {varExpVertical === 'qc' ? 'QC' : 'Retail'} hours allocation from attendance
                  </div>
                </div>

                {/* Other Variable Expenses */}
                <div className="bg-gray-50 rounded-lg p-3">
                  <div className="flex items-center justify-between mb-2">
                    <span className="text-sm font-medium text-gray-700">Other Variable Expenses</span>
                    <span className="text-sm font-bold text-gray-900">
                      {formatCurrency(
                        (pnlData.vertical_bifurcation[varExpVertical]?.variable_exp || 0) - 
                        (pnlData.vertical_bifurcation[varExpVertical]?.labour_cost || 0)
                      )}
                    </span>
                  </div>
                  
                  {/* Breakdown by category (excluding Labour) */}
                  <div className="space-y-1 mt-2 pt-2 border-t border-gray-200">
                    {Object.entries(pnlData.expenses?.variable_by_category || {})
                      .filter(([category]) => category !== 'Labour')
                      .map(([category, amount]) => (
                        <div key={category} className="flex justify-between text-xs">
                          <span className="text-gray-600">{category}</span>
                          <span className="text-gray-800">
                            {formatCurrency(amount / 2)} {/* Split equally for now */}
                          </span>
                        </div>
                      ))
                    }
                    {Object.entries(pnlData.expenses?.variable_by_category || {})
                      .filter(([category]) => category !== 'Labour').length === 0 && (
                      <div className="text-xs text-gray-500 text-center">No other expenses</div>
                    )}
                  </div>
                </div>

                {/* Total */}
                <div className="bg-purple-100 rounded-lg p-3">
                  <div className="flex items-center justify-between">
                    <span className="text-sm font-bold text-purple-800">Total Variable Expenses</span>
                    <span className="text-lg font-bold text-purple-900">
                      {formatCurrency(pnlData.vertical_bifurcation[varExpVertical]?.variable_exp || 0)}
                    </span>
                  </div>
                </div>

                {/* Labour Breakdown Info */}
                {pnlData.expenses?.labour_breakdown && (
                  <div className="text-xs text-gray-500 bg-gray-100 rounded p-2">
                    <div className="font-medium mb-1">Labour Cost Split:</div>
                    <div className="flex justify-between">
                      <span>Retail: {formatCurrency(pnlData.expenses.labour_breakdown.retail)}</span>
                      <span>QC: {formatCurrency(pnlData.expenses.labour_breakdown.qc)}</span>
                    </div>
                    <div className="mt-1 text-gray-400">
                      Total: {formatCurrency(pnlData.expenses.labour_breakdown.total)}
                    </div>
                  </div>
                )}
              </>
            )}
          </div>
        </DialogContent>
      </Dialog>
    </Layout>
  );
}
