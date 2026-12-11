import React, { useEffect, useState, useCallback, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import Layout from '../../components/Layout';
import api from '../../utils/api';
import { toast } from 'sonner';
import { Card, CardContent, CardHeader, CardTitle } from '../../components/ui/card';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../../components/ui/dialog';
import { 
  Users, TrendingUp, AlertTriangle, IndianRupee, 
  ChevronDown, ChevronUp, ChevronRight, RefreshCw, Eye, Plus, 
  ShoppingCart, Calendar, X, Search, Menu, LogOut, User,
  DollarSign, Home, Truck, FileText, CreditCard, ClipboardList,
  ChevronLeft, Pencil, Trash2, Check, Package, UserPlus, UserCheck, Activity, UserX, Clock, Zap, Ticket, History
} from 'lucide-react';
import { useNavigate, useLocation } from 'react-router-dom';
import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer, Cell, LabelList } from 'recharts';
import RetailerDashboard from '../retailer/Dashboard';

// Lifecycle category metadata (keeps card + modal + list grouping in sync).
// Order drives card order AND the collapsible groups at the bottom of the page.
// Keep in the same order as the admin panel (Nov 2026):
//   Live → New → Onboarded Not Live → Dormant → Old Leads → Churned → Total.
// Colors also match the admin cards so the two portals read the same.
const LIFECYCLE_CATEGORIES = [
  { key: 'live', label: 'Live', shortLabel: 'Live Retailers', bgSoft: 'bg-emerald-50', border: 'border-emerald-200', text: 'text-emerald-800', textMuted: 'text-emerald-600', dot: 'bg-emerald-500', icon: 'Activity', help: 'Delivered in last 15 days' },
  { key: 'new', label: 'New', shortLabel: 'New Retailers', bgSoft: 'bg-sky-50', border: 'border-sky-200', text: 'text-sky-800', textMuted: 'text-sky-600', dot: 'bg-sky-500', icon: 'UserPlus', help: 'Onboarded ≤15d + delivered' },
  { key: 'onboarded_not_live', label: 'Onboarded, Not Live', shortLabel: 'Onboarded, Not Live', bgSoft: 'bg-indigo-50', border: 'border-indigo-200', text: 'text-indigo-800', textMuted: 'text-indigo-600', dot: 'bg-indigo-500', icon: 'UserCheck', help: 'Onboarded ≤15d, 0 deliveries yet' },
  { key: 'dormant', label: 'Dormant', shortLabel: 'Dormant Retailers', bgSoft: 'bg-amber-50', border: 'border-amber-200', text: 'text-amber-800', textMuted: 'text-amber-600', dot: 'bg-amber-500', icon: 'AlertTriangle', help: 'No delivery in last 15d' },
  { key: 'old_leads', label: 'Old Leads', shortLabel: 'Old Leads', bgSoft: 'bg-orange-50', border: 'border-orange-200', text: 'text-orange-800', textMuted: 'text-orange-600', dot: 'bg-orange-500', icon: 'History', help: 'Onboarded >15d, 0 deliveries yet' },
  { key: 'churned', label: 'Churned', shortLabel: 'Churned Retailers', bgSoft: 'bg-gray-100', border: 'border-gray-300', text: 'text-gray-700', textMuted: 'text-gray-500', dot: 'bg-gray-400', icon: 'UserX', help: 'Not transacting' },
  { key: 'total', label: 'Total', shortLabel: 'Total Retailers', bgSoft: 'bg-blue-50', border: 'border-blue-200', text: 'text-blue-800', textMuted: 'text-blue-600', dot: 'bg-blue-500', icon: 'Users', help: 'All assigned retailers' },
];
const LIFECYCLE_ICON_MAP = { Activity, UserPlus, UserCheck, UserX, AlertTriangle, History, Users };

export default function FieldTeamDashboard() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  
  // View mode: 'cumulative' for portfolio overview, or a specific retailer_id
  const [viewMode, setViewMode] = useState('cumulative');
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  
  // Current user info
  const [currentUser, setCurrentUser] = useState(null);
  
  // Portfolio data
  const [portfolioSummary, setPortfolioSummary] = useState(null);
  const [assignedRetailers, setAssignedRetailers] = useState([]);
  const [assignedRetailersDetails, setAssignedRetailersDetails] = useState([]); // Full retailer details
  
  // All indents for stats
  const [allIndents, setAllIndents] = useState([]);

  // Org-wide indents (all zones) for the "All Zones" Yesterday / Today /
  // Tomorrow cards and their zone-wise split modal (user ask, Dec 2026).
  // Separate state from `allIndents` because that is scoped to the field
  // team's own assigned retailers and drives the top-3 cards.
  const [orgIndents, setOrgIndents] = useState([]);           // flat array
  const [orgZoneSummary, setOrgZoneSummary] = useState([]);   // precomputed
  const [orgIndentsLoading, setOrgIndentsLoading] = useState(false);
  const [showOrgIndentsModal, setShowOrgIndentsModal] = useState(false);
  const [orgIndentsModalMode, setOrgIndentsModalMode] = useState('today'); // 'yesterday' | 'today' | 'tomorrow'
  const [orgZoneExpanded, setOrgZoneExpanded] = useState({});
  
  // Cumulative data for graphs
  const [allDispatches, setAllDispatches] = useState([]);
  const [allRejections, setAllRejections] = useState([]);
  const [portfolioCommissionPct, setPortfolioCommissionPct] = useState(0);
  
  // Products and Packagings for rejection recording
  const [products, setProducts] = useState([]);
  const [packagings, setPackagings] = useState([]);
  
  // Search filter for retailer cards
  const [searchTerm, setSearchTerm] = useState('');
  
  // Expanded sections
  const [expandedCards, setExpandedCards] = useState({});
  
  // Side menu
  const [sideMenuOpen, setSideMenuOpen] = useState(false);
  // Hamburger "My Retailers" sub-section: category expand state + search box
  const [sideMenuCategoryOpen, setSideMenuCategoryOpen] = useState({});
  const [sideMenuSearch, setSideMenuSearch] = useState('');

  // Lifecycle-category modal (opened by clicking any of the 6 breakdown cards)
  const [showCategoryModal, setShowCategoryModal] = useState(false);
  const [categoryModalKey, setCategoryModalKey] = useState(null);
  // When the "New" card is opened, we fetch an enriched list that carries
  // next_order_date + next_order_created_by for the two extra columns the
  // admin modal shows. Other buckets stay on the lightweight in-memory
  // filter against assignedRetailers.
  const [categoryModalExtras, setCategoryModalExtras] = useState({});
  const [categoryModalLoading, setCategoryModalLoading] = useState(false);

  // Bottom retailer list: category collapse state. All categories start collapsed.
  const [listCategoryOpen, setListCategoryOpen] = useState({});

  // Pending ticket count (small nudge badge on "My Tasks" button)
  const [pendingTicketCount, setPendingTicketCount] = useState(0);
  
  // Date range for charts
  const [dashboardDateFrom, setDashboardDateFrom] = useState('');
  const [dashboardDateTo, setDashboardDateTo] = useState('');
  const [chartViewMode, setChartViewMode] = useState('monthly');
  
  // ========== VIEW MODALS FOR AVG NET SALES & REJECTION % ==========
  const [showNetSalesModal, setShowNetSalesModal] = useState(false);
  const [showRejectionPctModal, setShowRejectionPctModal] = useState(false);
  
  // ========== PENDING TO GO LIVE MODAL ==========
  const [showPendingToGoLiveModal, setShowPendingToGoLiveModal] = useState(false);
  const [pendingToGoLiveRetailers, setPendingToGoLiveRetailers] = useState([]);
  const [loadingPendingRetailers, setLoadingPendingRetailers] = useState(false);
  
  // ========== ZERO ORDERS YESTERDAY MODAL ==========
  const [showZeroOrdersModal, setShowZeroOrdersModal] = useState(false);
  const [zeroOrdersRetailers, setZeroOrdersRetailers] = useState([]);
  const [loadingZeroOrders, setLoadingZeroOrders] = useState(false);
  const [zeroOrdersDate, setZeroOrdersDate] = useState('');
  const [zeroOrdersCount, setZeroOrdersCount] = useState(0);
  
  // ========== PENDING PAYMENTS MODAL (>2 pending invoices) ==========
  const [showPendingPaymentsModal, setShowPendingPaymentsModal] = useState(false);
  const [pendingPaymentsRetailers, setPendingPaymentsRetailers] = useState([]);
  const [loadingPendingPayments, setLoadingPendingPayments] = useState(false);
  const [pendingPaymentsCount, setPendingPaymentsCount] = useState(0);
  
  // ========== AUTO INDENT MODAL ==========
  const [showAutoIndentModal, setShowAutoIndentModal] = useState(false);
  const [autoIndentRetailer, setAutoIndentRetailer] = useState(null);
  const [autoIndentDate, setAutoIndentDate] = useState('');
  const [autoIndentLoading, setAutoIndentLoading] = useState(false);
  // Suggestion preview state (populated after fetching suggestions)
  const [autoIndentItems, setAutoIndentItems] = useState([]); // editable list
  const [autoIndentSuggestions, setAutoIndentSuggestions] = useState({}); // product_id -> original qty
  const [autoIndentMeta, setAutoIndentMeta] = useState(null); // tier, model_used, filtered_products_summary
  const [autoIndentStep, setAutoIndentStep] = useState('date'); // 'date' | 'review'
  
  // ========== INDENTS MODAL ==========
  const [showIndentsModal, setShowIndentsModal] = useState(false);
  const [indentsModalMode, setIndentsModalMode] = useState('today'); // 'yesterday', 'today', or 'tomorrow'
  const [selectedIndentRetailer, setSelectedIndentRetailer] = useState(null); // For drill-down to item details
  
  // ========== RECORD REJECTION WIZARD STATE ==========
  const [showRejectionModal, setShowRejectionModal] = useState(false);
  const [recordRejectionStep, setRecordRejectionStep] = useState(1); // 1=retailer, 2=product, 3=dates
  const [recordRejectionRetailer, setRecordRejectionRetailer] = useState(null);
  const [recordRejectionProduct, setRecordRejectionProduct] = useState(null);
  const [recordRejectionRetailerSearch, setRecordRejectionRetailerSearch] = useState('');
  const [recordRejectionProductSearch, setRecordRejectionProductSearch] = useState('');
  const [recordRejectionDateRows, setRecordRejectionDateRows] = useState([]);
  const [recordRejectionSubmitting, setRecordRejectionSubmitting] = useState(false);
  const [recordRejectionDrafts, setRecordRejectionDrafts] = useState([]);
  const [recordRejectionEditingDraftKey, setRecordRejectionEditingDraftKey] = useState(null);
  const [retailerDispatchesForRejection, setRetailerDispatchesForRejection] = useState([]);
  const [retailerRejectionsForRejection, setRetailerRejectionsForRejection] = useState([]);
  const [rejectionHistoryMap, setRejectionHistoryMap] = useState({}); // For detailed rejection history
  
  // Today's Rejections Modal - for viewing and deleting today's rejections
  const [showTodayRejectionsModal, setShowTodayRejectionsModal] = useState(false);
  const [todayRejections, setTodayRejections] = useState([]);
  const [loadingTodayRejections, setLoadingTodayRejections] = useState(false);
  const [deletingRejectionId, setDeletingRejectionId] = useState(null);

  // Today's Closings - counts and list for the field-team top-bar badge.
  // closingsDoneIds = retailer ids (assigned to this FT) that have at least
  // one closing recorded for today. Rendered as "X / Y" in the header.
  const [closingsDoneIds, setClosingsDoneIds] = useState([]);
  const [showTodayClosingsModal, setShowTodayClosingsModal] = useState(false);
  
  // Helper function to get IST date string
  const getLocalDateString = (date = new Date()) => {
    return new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Kolkata',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit'
    }).format(date);
  };

  // Get IST today date
  const getISTDate = () => getLocalDateString(new Date());
  
  // Get IST tomorrow date
  const getISTTomorrow = () => {
    const d = new Date();
    d.setDate(d.getDate() + 1);
    return getLocalDateString(d);
  };

  // Format currency
  const formatCurrency = (value) => {
    return new Intl.NumberFormat('en-IN', {
      style: 'currency',
      currency: 'INR',
      maximumFractionDigits: 0
    }).format(value || 0);
  };

  // Load current user from localStorage
  useEffect(() => {
    try {
      const userStr = localStorage.getItem('user');
      if (userStr) {
        setCurrentUser(JSON.parse(userStr));
      }
    } catch (e) {
      console.error('Error loading user:', e);
    }
  }, []);

  // Pending ticket count (badge on "My Tasks" button). Pending = anything
  // assigned to me whose status is neither completed nor cancelled.
  const loadPendingTicketCount = useCallback(async () => {
    try {
      const { data } = await api.get('/api/tickets');
      const uid = JSON.parse(localStorage.getItem('user') || '{}').id;
      const pending = (data || []).filter(
        (t) =>
          (t.assigned_to || []).includes(uid) &&
          !['completed', 'cancelled'].includes(t.status)
      ).length;
      setPendingTicketCount(pending);
    } catch (_) {
      // silent - badge is nice-to-have
    }
  }, []);

  useEffect(() => {
    loadPendingTicketCount();
  }, [loadPendingTicketCount]);

  // Deep-link support: the sidebar can open a specific retailer via
  // /field-team/dashboard?retailer=<id>. Sync viewMode to that param.
  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const rid = params.get('retailer');
    if (rid) {
      setViewMode(rid);
    }
  }, [location.search]);

  // Portfolio-level Payable-Now / Total-Overdue aggregates (user ask,
  // Dec 2026).  Top cards must match the retailer-card logic below:
  //   Payable Now   = Σ retailer.payable_now_amount   / count Σ payable_now_count
  //   Total Overdue = Σ retailer.total_overdue_amount / count Σ total_overdue_count
  const portfolioPayable = useMemo(() => {
    const rs = assignedRetailers || [];
    return {
      payableAmount: rs.reduce((s, r) => s + (r.payable_now_amount || 0), 0),
      payableCount:  rs.reduce((s, r) => s + (r.payable_now_count || 0), 0),
      overdueAmount: rs.reduce((s, r) => s + (r.total_overdue_amount || 0), 0),
      overdueCount:  rs.reduce((s, r) => s + (r.total_overdue_count || 0), 0),
      outstandingAmount: rs.reduce((s, r) => s + (r.outstanding || 0), 0),
    };
  }, [assignedRetailers]);

  // Fetch portfolio summary and all dispatches/rejections for graphs
  const fetchPortfolioData = useCallback(async () => {
    try {
      const summaryRes = await api.get('/api/field-team/portfolio-summary');
      setPortfolioSummary(summaryRes.data);
      setAssignedRetailers(summaryRes.data.retailer_summaries || []);
      
      // Fetch all dispatches and rejections for assigned retailers
      const retailerIds = (summaryRes.data.retailer_summaries || []).map(r => r.retailer_id);

      // Today's Closings count: pull the shared today-summary and keep
      // only retailers assigned to this FT (so admin's full list doesn't
      // leak into the badge). Done BEFORE the heavier dispatch batch so
      // the header updates quickly.
      try {
        const closingRes = await api.get('/api/retailer-closing-inventory/today-summary');
        const idSet = new Set(retailerIds);
        const doneIds = (closingRes.data?.retailers || [])
          .filter(x => (x.status || '').toLowerCase() === 'complete' && idSet.has(x.retailer_id))
          .map(x => x.retailer_id);
        setClosingsDoneIds(doneIds);
      } catch (_) {
        // non-fatal; badge just shows 0/Y
      }
      
      if (retailerIds.length > 0) {
        // Fetch dispatches, rejections, and indents for all assigned retailers
        const dispatchPromises = retailerIds.map(rid => 
          api.get(`/api/field-team/retailer/${rid}-dispatches`).catch(() => ({ data: [] }))
        );
        const rejectionPromises = retailerIds.map(rid => 
          api.get(`/api/field-team/retailer/${rid}-rejections`).catch(() => ({ data: [] }))
        );
        const indentPromises = retailerIds.map(rid => 
          api.get(`/api/field-team/retailer/${rid}-indents`).catch(() => ({ data: [] }))
        );
        
        const [dispatchResults, rejectionResults, indentResults] = await Promise.all([
          Promise.all(dispatchPromises),
          Promise.all(rejectionPromises),
          Promise.all(indentPromises)
        ]);
        
        // Combine all dispatches, rejections, and indents
        const combinedDispatches = dispatchResults.flatMap(r => r.data || []);
        const combinedRejections = rejectionResults.flatMap(r => r.data || []);
        const combinedIndents = indentResults.flatMap(r => r.data || []);
        
        setAllDispatches(combinedDispatches);
        setAllRejections(combinedRejections);
        setAllIndents(combinedIndents);
        
        // Calculate average commission percentage
        const totalCommPct = (summaryRes.data.retailer_summaries || [])
          .reduce((sum, r) => sum + (r.commission_percentage || 0), 0);
        const avgCommPct = retailerIds.length > 0 ? totalCommPct / retailerIds.length : 0;
        setPortfolioCommissionPct(avgCommPct);
        
        // Set initial date range
        if (combinedDispatches.length > 0) {
          const sortedDates = combinedDispatches
            .map(d => d.dispatch_date?.split('T')[0])
            .filter(Boolean)
            .sort();
          
          if (sortedDates.length > 0) {
            setDashboardDateFrom(sortedDates[0]);
            setDashboardDateTo(getLocalDateString());
          }
        }
      }
    } catch (error) {
      console.error('Error fetching portfolio data:', error);
      toast.error('Failed to load portfolio data');
    }
  }, []);

  // Fetch products and packagings for rejection recording
  useEffect(() => {
    const fetchProductsAndPackagings = async () => {
      try {
        const [productsRes, packagingsRes] = await Promise.all([
          api.get('/api/products'),
          api.get('/api/qc-packaging')
        ]);
        setProducts(productsRes.data || []);
        setPackagings(packagingsRes.data || []);
      } catch (error) {
        console.error('Error fetching products:', error);
      }
    };
    fetchProductsAndPackagings();
  }, []);

  // Fetch assigned retailers with full details
  useEffect(() => {
    const fetchAssignedRetailersDetails = async () => {
      try {
        const response = await api.get('/api/field-team/assigned-retailers');
        setAssignedRetailersDetails(response.data?.retailers || []);
      } catch (error) {
        console.error('Error fetching assigned retailers:', error);
      }
    };
    fetchAssignedRetailersDetails();
  }, []);

  // Load today's rejections when modal opens
  useEffect(() => {
    if (showTodayRejectionsModal && assignedRetailers.length > 0) {
      loadTodayRejections();
    }
  }, [showTodayRejectionsModal, assignedRetailers]);

  // Initial data fetch
  useEffect(() => {
    const loadInitialData = async () => {
      setLoading(true);
      await fetchPortfolioData();
      setLoading(false);
    };
    loadInitialData();
  }, [fetchPortfolioData]);

  // Load pending to go live retailers when modal opens
  const loadPendingToGoLiveRetailers = useCallback(async () => {
    setLoadingPendingRetailers(true);
    try {
      const response = await api.get('/api/field-team/pending-to-go-live');
      setPendingToGoLiveRetailers(response.data.retailers || []);
    } catch (error) {
      console.error('Failed to load pending retailers:', error);
      toast.error('Failed to load pending retailers');
    } finally {
      setLoadingPendingRetailers(false);
    }
  }, []);

  useEffect(() => {
    if (showPendingToGoLiveModal) {
      loadPendingToGoLiveRetailers();
    }
  }, [showPendingToGoLiveModal, loadPendingToGoLiveRetailers]);

  // Load retailers with zero orders yesterday
  const loadZeroOrdersRetailers = useCallback(async () => {
    setLoadingZeroOrders(true);
    try {
      const response = await api.get('/api/retailers-zero-orders-yesterday');
      setZeroOrdersRetailers(response.data.retailers || []);
      setZeroOrdersDate(response.data.date || '');
      setZeroOrdersCount(response.data.count || 0);
    } catch (error) {
      console.error('Failed to load zero orders retailers:', error);
      toast.error('Failed to load retailers data');
    } finally {
      setLoadingZeroOrders(false);
    }
  }, []);

  // Load zero orders count on component mount
  useEffect(() => {
    const fetchZeroOrdersCount = async () => {
      try {
        const response = await api.get('/api/retailers-zero-orders-yesterday');
        setZeroOrdersCount(response.data.count || 0);
      } catch (error) {
        console.error('Failed to load zero orders count:', error);
      }
    };
    fetchZeroOrdersCount();
  }, []);

  useEffect(() => {
    if (showZeroOrdersModal) {
      loadZeroOrdersRetailers();
    }
  }, [showZeroOrdersModal, loadZeroOrdersRetailers]);

  // Load retailers with pending payments (>2 pending invoices)
  const loadPendingPaymentsRetailers = useCallback(async () => {
    setLoadingPendingPayments(true);
    try {
      const response = await api.get('/api/retailers-pending-payments');
      setPendingPaymentsRetailers(response.data.retailers || []);
      setPendingPaymentsCount(response.data.count || 0);
    } catch (error) {
      console.error('Failed to load pending payments retailers:', error);
      toast.error('Failed to load pending payments data');
    } finally {
      setLoadingPendingPayments(false);
    }
  }, []);

  // Load pending payments count on component mount
  useEffect(() => {
    const fetchPendingPaymentsCount = async () => {
      try {
        const response = await api.get('/api/retailers-pending-payments');
        setPendingPaymentsCount(response.data.count || 0);
      } catch (error) {
        console.error('Failed to load pending payments count:', error);
      }
    };
    fetchPendingPaymentsCount();
  }, []);

  // Load pending payments retailers when modal opens
  useEffect(() => {
    if (showPendingPaymentsModal) {
      loadPendingPaymentsRetailers();
    }
  }, [showPendingPaymentsModal, loadPendingPaymentsRetailers]);

  // Refresh data
  const handleRefresh = async () => {
    setRefreshing(true);
    await fetchPortfolioData();
    setRefreshing(false);
    toast.success('Data refreshed');
  };

  // Deep-link target tab for the embedded RetailerDashboard. Set by the
  // "Closing Inventory" button so the panel opens directly on that tab.
  const [initialRetailerTab, setInitialRetailerTab] = useState(null);

  // Switch to individual retailer view. Optional `initialTab` lets a specific
  // button (e.g. "Closing Inventory") deep-link the embedded dashboard to a
  // non-default tab.
  const handleViewRetailer = (retailerId, initialTab = null) => {
    setInitialRetailerTab(initialTab);
    setViewMode(retailerId);
  };

  // Go back to cumulative view
  const handleBackToPortfolio = () => {
    setInitialRetailerTab(null);
    setViewMode('cumulative');
  };

  // Open Auto Indent modal
  const handleOpenAutoIndent = (retailer) => {
    setAutoIndentRetailer(retailer);
    // Default to tomorrow's date
    const tomorrow = new Date();
    tomorrow.setDate(tomorrow.getDate() + 1);
    setAutoIndentDate(tomorrow.toISOString().split('T')[0]);
    setAutoIndentItems([]);
    setAutoIndentSuggestions({});
    setAutoIndentMeta(null);
    setAutoIndentStep('date');
    setShowAutoIndentModal(true);
  };

  // Step 1: Fetch v2 model suggestions (read-only, no DB write)
  // If an indent already exists for (retailer, date), pre-fill from it so
  // FT edits the existing indent instead of duplicating.
  const handleLoadSuggestions = async () => {
    if (!autoIndentRetailer || !autoIndentDate) {
      toast.error('Please select a date');
      return;
    }
    setAutoIndentLoading(true);
    try {
      // Step A: look up any existing indent for this date
      let existingIndent = null;
      let existingLocked = false;
      try {
        const listResp = await api.get('/api/retailer-indents', {
          params: {
            retailer_id: autoIndentRetailer.retailer_id,
            start_date: autoIndentDate,
            end_date: autoIndentDate,
            limit: 5,
          },
        });
        const rows = (listResp.data || []).filter(
          r => String(r.indent_date || '').slice(0, 10) === autoIndentDate
        );
        if (rows.length > 0) {
          existingIndent = rows.sort((a, b) =>
            String(b.created_at || '').localeCompare(String(a.created_at || ''))
          )[0];
          const st = String(existingIndent.status || '').toLowerCase();
          existingLocked = ['partial', 'dispatched', 'invoiced', 'completed'].includes(st);
        }
      } catch (_) { /* non-fatal */ }

      if (existingLocked) {
        toast.error(
          `Order already dispatched for ${autoIndentDate}. Select a new date and create order.`
        );
        return;
      }

      // Step B: fetch AI suggestions (may or may not be used depending on existing)
      const resp = await api.get(`/api/order-suggestions/${autoIndentRetailer.retailer_id}`, {
        params: { target_date: autoIndentDate, buffer_pct: 0 },
      });
      const data = resp.data || {};

      // Build AI Sug map keyed by (product_id, variant_id) for overlay
      const sugMap = {};
      const sugByPidVid = {};
      (data.items || []).forEach(it => {
        sugMap[it.product_id] = it.quantity;
        sugByPidVid[`${it.product_id}||${it.variant_id || ''}`] = {
          suggested_qty: it.quantity,
          forecast_lower: it.forecast_lower,
          forecast_upper: it.forecast_upper,
          is_seasonal_pick: !!it.is_seasonal_pick,
        };
      });

      // Step C: if existing pending indent -> prefill from it, overlay AI suggestions
      if (existingIndent) {
        const existingKeys = new Set();
        const merged = (existingIndent.items || []).map(item => {
          const k = `${item.product_id}||${item.variant_id || ''}`;
          existingKeys.add(k);
          const sug = sugByPidVid[k] || {};
          return {
            product_id: item.product_id,
            product_name: item.product_name || '',
            variant_id: item.variant_id || '',
            variant_name: item.variant_name || '',
            quantity: item.quantity || 0,
            forecast_lower: sug.forecast_lower,
            forecast_upper: sug.forecast_upper,
            is_seasonal_pick: sug.is_seasonal_pick || false,
            from_existing_indent: true,
          };
        });
        // Append AI-suggested products the retailer hasn't yet indented
        (data.items || []).forEach(it => {
          if (!it.quantity || it.quantity <= 0) return;
          const k = `${it.product_id}||${it.variant_id || ''}`;
          if (existingKeys.has(k)) return;
          merged.push({
            product_id: it.product_id,
            product_name: it.product_name,
            variant_id: it.variant_id || '',
            variant_name: it.variant_name || '',
            quantity: 0,  // leave blank so FT can accept the Sug
            forecast_lower: it.forecast_lower,
            forecast_upper: it.forecast_upper,
            is_seasonal_pick: !!it.is_seasonal_pick,
          });
        });
        // Also overlay sugMap by product_id for the Sug column
        merged.forEach(it => {
          if (sugMap[it.product_id] != null) return;
          if (it.quantity > 0) sugMap[it.product_id] = it.quantity;
        });
        setAutoIndentItems(merged);
        setAutoIndentSuggestions(sugMap);
        setAutoIndentMeta({
          tier: data.tier || 'Unknown',
          model_used: data.model_used || 'existing',
          filtered_products_summary: data.filtered_products_summary,
          item_count: merged.length,
          from_existing_indent: true,
          existing_indent_id: existingIndent.id,
        });
        setAutoIndentStep('review');
        toast.success(
          `Loaded existing indent (${merged.length} items) for ${autoIndentDate}. Edit and re-submit to update.`
        );
        return;
      }

      // Step D: no existing -> normal AI pre-population
      if (!data.success) {
        toast.info(data.message || 'No suggestions available for this retailer.');
        return;
      }
      const items = (data.items || []).map(it => ({
        product_id: it.product_id,
        product_name: it.product_name,
        variant_id: it.variant_id || '',
        variant_name: it.variant_name || '',
        quantity: it.quantity,
        forecast_lower: it.forecast_lower,
        forecast_upper: it.forecast_upper,
        is_seasonal_pick: !!it.is_seasonal_pick,
      }));
      setAutoIndentItems(items);
      setAutoIndentSuggestions(sugMap);
      setAutoIndentMeta({
        tier: data.tier,
        model_used: data.model_used,
        filtered_products_summary: data.filtered_products_summary,
        item_count: items.length,
      });
      setAutoIndentStep('review');
    } catch (err) {
      console.error('Load suggestions error:', err);
      toast.error(err.response?.data?.detail || 'Failed to load suggestions');
    } finally {
      setAutoIndentLoading(false);
    }
  };

  const updateAutoIndentItemQty = (productId, newQty) => {
    const q = parseInt(newQty) || 0;
    setAutoIndentItems(prev => prev.map(it =>
      it.product_id === productId ? { ...it, quantity: q } : it
    ));
  };

  const removeAutoIndentItem = (productId) => {
    setAutoIndentItems(prev => prev.filter(it => it.product_id !== productId));
  };

  const resetItemToSuggestion = (productId) => {
    const suggQty = autoIndentSuggestions[productId];
    if (typeof suggQty === 'number') {
      updateAutoIndentItemQty(productId, suggQty);
    }
  };

  // Step 2: Confirm the indent -- creates retailer_indents doc with FT-edited items
  const handleConfirmAutoIndent = async () => {
    if (!autoIndentRetailer || !autoIndentDate) {
      toast.error('Missing retailer or date');
      return;
    }
    const nonZeroItems = autoIndentItems.filter(it => it.quantity > 0);
    if (nonZeroItems.length === 0) {
      toast.error('No products with positive quantities. Adjust the list first.');
      return;
    }
    setAutoIndentLoading(true);
    try {
      // Create the indent directly with FT-edited items (existing endpoint)
      const response = await api.post(
        `/api/field-team/retailer/${autoIndentRetailer.retailer_id}/indent`,
        {
          retailer_id: autoIndentRetailer.retailer_id,
          indent_date: autoIndentDate,
          items: nonZeroItems.map(it => ({
            product_id: it.product_id,
            product_name: it.product_name,
            variant_id: it.variant_id || '',
            variant_name: it.variant_name || '',
            quantity: it.quantity,
          })),
          remarks: `Field-team assisted (v2 model tier=${autoIndentMeta?.tier}, model=${autoIndentMeta?.model_used})`,
        }
      );
      if (response.data?.id) {
        if (response.data?.wasUpdate) {
          toast.success(`Existing indent for ${autoIndentRetailer.retailer_name} on ${autoIndentDate} updated (no duplicate created)`);
        } else {
          toast.success(`Indent created for ${autoIndentRetailer.retailer_name} with ${nonZeroItems.length} products`);
        }
        setShowAutoIndentModal(false);
        setAutoIndentRetailer(null);
        setAutoIndentItems([]);
        setAutoIndentSuggestions({});
        setAutoIndentMeta(null);
        setAutoIndentStep('date');
        await fetchPortfolioData();
      } else {
        toast.error(response.data?.message || 'Failed to create indent');
      }
    } catch (err) {
      console.error('Confirm indent error:', err);
      if (err?.response?.status === 409) {
        toast.error(err.response.data?.detail || 'Order already dispatched for the selected date. Select a new date and create order.');
      } else {
        toast.error(err.response?.data?.detail || 'Failed to create indent');
      }
    } finally {
      setAutoIndentLoading(false);
    }
  };

  // Generate Auto Indent
  const handleGenerateAutoIndent = async () => {
    if (!autoIndentRetailer || !autoIndentDate) {
      toast.error('Please select a date');
      return;
    }

    setAutoIndentLoading(true);
    try {
      const response = await api.post('/api/admin/generate-auto-indent', {
        retailer_id: autoIndentRetailer.retailer_id,
        date: autoIndentDate,
        method: 'historical',  // Always use historical method
        boost_percent: 0       // No boost for field team
      });

      if (response.data.success === false) {
        // Show info message for things like "indent already exists"
        toast.info(response.data.message);
      } else if (response.data.indent_id) {
        const itemsCount = response.data.products_count || response.data.items_count || 0;
        toast.success(`Indent generated for ${autoIndentRetailer.retailer_name} with ${itemsCount} products`);
        setShowAutoIndentModal(false);
        setAutoIndentRetailer(null);
        // Refresh portfolio data to show updated indent count
        await fetchPortfolioData();
      } else if (response.data.message) {
        toast.info(response.data.message);
      }
    } catch (error) {
      console.error('Auto indent error:', error);
      toast.error(error.response?.data?.detail || 'Failed to generate indent');
    } finally {
      setAutoIndentLoading(false);
    }
  };

  // Filter retailers by search term
  const filteredRetailers = useMemo(() => {
    if (!searchTerm) return assignedRetailers;
    const term = searchTerm.toLowerCase();
    return assignedRetailers.filter(r => 
      r.retailer_name?.toLowerCase().includes(term)
    );
  }, [assignedRetailers, searchTerm]);

  // Group the (search-filtered) retailer list by lifecycle bucket. Each bucket
  // keeps its own entry so the categories render collapsed by default and the
  // user can expand what they need.
  const groupedRetailersByCategory = useMemo(() => {
    const groups = new Map();
    LIFECYCLE_CATEGORIES.forEach(cat => groups.set(cat.key, []));
    filteredRetailers.forEach(r => {
      const bucket = r.bucket || 'onboarded_not_live';
      if (!groups.has(bucket)) groups.set(bucket, []);
      groups.get(bucket).push(r);
    });
    return groups;
  }, [filteredRetailers]);

  // Group all assigned retailers by category for the hamburger side menu. Uses
  // the side-menu-local search box independently from the page search.
  const sideMenuGroupedRetailers = useMemo(() => {
    const q = (sideMenuSearch || '').trim().toLowerCase();
    const groups = new Map();
    LIFECYCLE_CATEGORIES.forEach(cat => groups.set(cat.key, []));
    assignedRetailers.forEach(r => {
      if (q && !(r.retailer_name || '').toLowerCase().includes(q)) return;
      const bucket = r.bucket || 'onboarded_not_live';
      if (!groups.has(bucket)) groups.set(bucket, []);
      groups.get(bucket).push(r);
    });
    return groups;
  }, [assignedRetailers, sideMenuSearch]);

  // Get selected retailer info
  const selectedRetailer = useMemo(() => {
    if (viewMode === 'cumulative') return null;
    return assignedRetailers.find(r => r.retailer_id === viewMode);
  }, [viewMode, assignedRetailers]);

  // Toggle card expansion
  const toggleCardExpand = (cardId) => {
    setExpandedCards(prev => ({
      ...prev,
      [cardId]: !prev[cardId]
    }));
  };

  // Logout handler
  const handleLogout = () => {
    localStorage.removeItem('token');
    localStorage.removeItem('user');
    toast.success('Logged out successfully');
    navigate('/login');
  };

  // Menu items for side menu
  const menuItems = [
    { id: 'portfolio', label: 'My Portfolio', icon: Home },
  ];

  // Chart data calculations (same logic as Retailer Dashboard)
  const chartData = useMemo(() => {
    if (!dashboardDateFrom || allDispatches.length === 0) return [];
    
    const filteredDispatches = allDispatches.filter(d => {
      const dispDate = d.dispatch_date?.split('T')[0];
      return dispDate >= dashboardDateFrom && dispDate <= dashboardDateTo;
    });
    
    const filteredRejections = allRejections.filter(r => {
      const rejDate = r.rejection_date?.split('T')[0];
      return rejDate >= dashboardDateFrom && rejDate <= dashboardDateTo;
    });
    
    // Helper functions
    const getWeekStart = (dateStr) => {
      const date = new Date(dateStr);
      const day = date.getDay();
      const diff = date.getDate() - day + (day === 0 ? -6 : 1);
      const weekStart = new Date(date.setDate(diff));
      return weekStart.toISOString().split('T')[0];
    };
    
    const getMonthKey = (dateStr) => {
      const date = new Date(dateStr);
      return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}`;
    };
    
    const formatMonthLabel = (monthKey) => {
      const [year, month] = monthKey.split('-');
      const date = new Date(year, parseInt(month) - 1, 1);
      return date.toLocaleDateString('en-IN', { month: 'short', year: '2-digit' });
    };
    
    // Group data
    const groupedData = {};
    
    filteredDispatches.forEach(d => {
      const date = d.dispatch_date?.split('T')[0];
      if (!date) return;
      
      let key, label;
      if (chartViewMode === 'daily') {
        key = date;
        label = new Date(date).toLocaleDateString('en-IN', { day: '2-digit', month: 'short' });
      } else if (chartViewMode === 'weekly') {
        key = getWeekStart(date);
        label = new Date(key).toLocaleDateString('en-IN', { day: '2-digit', month: 'short' });
      } else {
        key = getMonthKey(date);
        label = formatMonthLabel(key);
      }
      
      if (!groupedData[key]) {
        groupedData[key] = { key, label, orderValue: 0, rejectionValue: 0, orderDays: new Set() };
      }
      const mrp = d.total_mrp_value > 0 ? d.total_mrp_value : 
        (d.items?.reduce((s, i) => s + ((i.supplied_qty || 0) * (i.mrp || 0)), 0) || 0);
      groupedData[key].orderValue += mrp;
      groupedData[key].orderDays.add(date);
    });
    
    filteredRejections.forEach(r => {
      const date = r.rejection_date?.split('T')[0];
      if (!date) return;
      
      let key;
      if (chartViewMode === 'daily') {
        key = date;
      } else if (chartViewMode === 'weekly') {
        key = getWeekStart(date);
      } else {
        key = getMonthKey(date);
      }
      
      if (groupedData[key]) {
        groupedData[key].rejectionValue += (r.rejection_value || 0);
      }
    });
    
    return Object.values(groupedData)
      .map(d => {
        const netValue = d.orderValue - d.rejectionValue;
        const earnings = Math.round(netValue * portfolioCommissionPct / 100);
        const daysCount = d.orderDays.size || 1;
        return {
          ...d,
          netOrderValue: Math.round(netValue),
          earnings: earnings,
          avgEarningsPerDay: Math.round(earnings / daysCount),
          daysCount: daysCount
        };
      })
      .sort((a, b) => a.key.localeCompare(b.key));
  }, [allDispatches, allRejections, dashboardDateFrom, dashboardDateTo, chartViewMode, portfolioCommissionPct]);

  // Calculate totals
  const totals = useMemo(() => {
    const totalGross = chartData.reduce((sum, d) => sum + (d.orderValue || 0), 0);
    const totalRejections = chartData.reduce((sum, d) => sum + (d.rejectionValue || 0), 0);
    const totalEarnings = chartData.reduce((sum, d) => sum + (d.earnings || 0), 0);
    const uniqueDays = new Set(allDispatches.map(d => d.dispatch_date?.split('T')[0]).filter(Boolean)).size;
    return {
      gross: totalGross,
      rejections: totalRejections,
      earnings: totalEarnings,
      avgPerDay: uniqueDays > 0 ? totalEarnings / uniqueDays : 0,
      orderDays: uniqueDays,
      rejectionPct: totalGross > 0 ? (totalRejections / totalGross * 100) : 0
    };
  }, [chartData, allDispatches]);

  // Load org-wide indents spanning yesterday → tomorrow in a single call.
  // The response is already enriched with zone/area/retailer_name + the
  // "created by" badge fields, so the modal renders without further fetches.
  const loadOrgIndents = useCallback(async () => {
    const today = getISTDate();
    const tomorrow = getISTTomorrow();
    const yesterday = (() => {
      const d = new Date();
      d.setDate(d.getDate() - 1);
      return d.toISOString().split('T')[0];
    })();
    setOrgIndentsLoading(true);
    try {
      const res = await api.get('/api/field-team/org-indents-summary', {
        params: { start_date: yesterday, end_date: tomorrow },
      });
      setOrgIndents(res.data?.indents || []);
      setOrgZoneSummary(res.data?.zone_summary || []);
    } catch (err) {
      console.error('Failed to load org indents', err);
    } finally {
      setOrgIndentsLoading(false);
    }
  }, []);

  useEffect(() => { loadOrgIndents(); }, [loadOrgIndents]);

  // Totals per date for the three "All Zones" cards. Derived from
  // `orgIndents` so the cards stay in sync with the modal without an
  // extra round-trip.
  const orgIndentStats = useMemo(() => {
    const today = getISTDate();
    const tomorrow = getISTTomorrow();
    const yesterday = (() => {
      const d = new Date();
      d.setDate(d.getDate() - 1);
      return d.toISOString().split('T')[0];
    })();
    const bucket = (dateStr) => {
      const rows = orgIndents.filter(r => (r.indent_date || '').split('T')[0] === dateStr);
      return {
        count: rows.length,
        qty: rows.reduce((s, r) => s + (r.total_qty || 0), 0),
        rows,
      };
    };
    return {
      yesterday: { date: yesterday, ...bucket(yesterday) },
      today:     { date: today,     ...bucket(today) },
      tomorrow:  { date: tomorrow,  ...bucket(tomorrow) },
    };
  }, [orgIndents]);

  // Zone grouping for the currently-selected day in the "All Zones" modal.
  // Each zone carries: indent_count / total_qty / unique retailers / avg
  // qty per retailer — this is what the collapsed zone header shows.
  const orgZonesForModal = useMemo(() => {
    const day = orgIndentStats[orgIndentsModalMode];
    if (!day) return [];
    const map = new Map();
    for (const r of day.rows) {
      const z = r.zone || 'Unassigned';
      if (!map.has(z)) map.set(z, { zone: z, rows: [], retailerIds: new Set() });
      const g = map.get(z);
      g.rows.push(r);
      if (r.retailer_id) g.retailerIds.add(r.retailer_id);
    }
    return Array.from(map.values())
      .map(g => ({
        zone: g.zone,
        rows: g.rows.sort((a, b) => (b.total_qty || 0) - (a.total_qty || 0)),
        indent_count: g.rows.length,
        total_qty: g.rows.reduce((s, r) => s + (r.total_qty || 0), 0),
        retailer_count: g.retailerIds.size,
        avg_qty_per_retailer: g.retailerIds.size ? (g.rows.reduce((s, r) => s + (r.total_qty || 0), 0) / g.retailerIds.size) : 0,
      }))
      .sort((a, b) => {
        if (a.zone === 'Unassigned') return 1;
        if (b.zone === 'Unassigned') return -1;
        return a.zone.localeCompare(b.zone);
      });
  }, [orgIndentStats, orgIndentsModalMode]);

  // Indent stats for Today and Tomorrow
  const indentStats = useMemo(() => {
    const today = getISTDate();
    const tomorrow = getISTTomorrow();
    const yesterday = (() => {
      const d = new Date();
      d.setDate(d.getDate() - 1);
      return d.toISOString().split('T')[0];
    })();
    
    const yesterdayIndents = allIndents.filter(i => (i.indent_date || '').split('T')[0] === yesterday);
    const todayIndents = allIndents.filter(i => (i.indent_date || '').split('T')[0] === today);
    const tomorrowIndents = allIndents.filter(i => (i.indent_date || '').split('T')[0] === tomorrow);
    
    const calcQty = (indents) => {
      return indents.reduce((sum, ind) => {
        return sum + (ind.items || []).reduce((s, item) => s + (item.quantity || item.indent_qty || 0), 0);
      }, 0);
    };
    
    return {
      yesterdayCount: yesterdayIndents.length,
      yesterdayQty: calcQty(yesterdayIndents),
      yesterdayIndents: yesterdayIndents,
      yesterdayDate: yesterday,
      todayCount: todayIndents.length,
      todayQty: calcQty(todayIndents),
      todayIndents: todayIndents,
      todayDate: today,
      tomorrowCount: tomorrowIndents.length,
      tomorrowQty: calcQty(tomorrowIndents),
      tomorrowIndents: tomorrowIndents,
      tomorrowDate: tomorrow
    };
  }, [allIndents]);

  // Get indents for modal based on mode
  const indentsForModal = useMemo(() => {
    if (indentsModalMode === 'yesterday') {
      return indentStats.yesterdayIndents;
    }
    if (indentsModalMode === 'today') {
      return indentStats.todayIndents;
    }
    return indentStats.tomorrowIndents;
  }, [indentsModalMode, indentStats]);
  
  // Get the date for the selected mode
  const selectedModeDate = useMemo(() => {
    if (indentsModalMode === 'yesterday') return indentStats.yesterdayDate;
    if (indentsModalMode === 'today') return indentStats.todayDate;
    return indentStats.tomorrowDate;
  }, [indentsModalMode, indentStats]);
  
  // Get dispatch data for selected date (for comparing indent vs dispatch)
  const dispatchesForModal = useMemo(() => {
    return allDispatches.filter(d => (d.dispatch_date || '').split('T')[0] === selectedModeDate);
  }, [allDispatches, selectedModeDate]);

  // W-21: Avg Net Sales (15d) and Rejection % (15d) for portfolio
  // Uses 15 oldest of last 21 delivered days (same logic as Retailer Dashboard)
  const netSalesAndRejection15d = useMemo(() => {
    // Fetch 21 distinct dispatch dates (delivered days), DESC
    const dispatchDateSet = new Set();
    (allDispatches || []).forEach(d => {
      const dd = (d.dispatch_date || '').split('T')[0];
      if (dd) dispatchDateSet.add(dd);
    });
    const top21 = Array.from(dispatchDateSet).sort((a, b) => b.localeCompare(a)).slice(0, 21);
    
    // Use only the 15 OLDEST of those 21 (drop the 6 most recent)
    const oldest15 = top21.slice(6, 21);
    const oldest15Set = new Set(oldest15);
    const deliveredDaysCount = oldest15.length;
    const windowSize = top21.length;

    // Per-day aggregation ONLY for dates in oldest15
    const dayData = {};
    oldest15.forEach(dd => { dayData[dd] = { grossValue: 0, grossQty: 0, rejValue: 0, rejQty: 0 }; });

    (allDispatches || []).forEach(d => {
      const dd = (d.dispatch_date || '').split('T')[0];
      if (!oldest15Set.has(dd)) return;
      const mrp = (d.total_mrp_value && d.total_mrp_value > 0)
        ? d.total_mrp_value
        : (d.items || []).reduce((s, i) => s + ((i.supplied_qty || 0) * (i.mrp || 0)), 0);
      dayData[dd].grossValue += mrp;
      (d.items || []).forEach(i => {
        const qty = i.supplied_qty || 0;
        dayData[dd].grossQty += qty;
      });
    });

    (allRejections || []).forEach(r => {
      const rd = (r.rejection_date || '').split('T')[0];
      if (!oldest15Set.has(rd)) return;
      if (!dayData[rd]) return;
      dayData[rd].rejValue += (r.rejection_value || 0);
      dayData[rd].rejQty += (r.quantity || 0);
    });

    // Avg Net Sales across the 15 oldest delivered days
    let totalNetSales = 0;
    oldest15.forEach(dd => { totalNetSales += dayData[dd].grossValue - dayData[dd].rejValue; });
    const avgNetSales = deliveredDaysCount > 0 ? totalNetSales / deliveredDaysCount : 0;

    // Rejection %: ALL 15 oldest days
    let rejQty = 0, supQty = 0;
    oldest15.forEach(dd => { supQty += dayData[dd].grossQty; rejQty += dayData[dd].rejQty; });
    const rejectionPct = supQty > 0 ? (rejQty / supQty) * 100 : null;

    return { avgNetSales, deliveredDaysCount, windowSize, rejectionPct };
  }, [allDispatches, allRejections]);

  // Retailer-wise breakdown for Net Sales and Rejection % modals
  const retailerWiseMetrics = useMemo(() => {
    return assignedRetailers.map(retailer => {
      const retailerId = retailer.retailer_id;
      
      // Get dispatches and rejections for this retailer
      const retailerDispatches = allDispatches.filter(d => d.retailer_id === retailerId);
      const retailerRejections = allRejections.filter(r => r.retailer_id === retailerId);
      
      // W-21 calculation for this retailer
      const dispatchDateSet = new Set();
      retailerDispatches.forEach(d => {
        const dd = (d.dispatch_date || '').split('T')[0];
        if (dd) dispatchDateSet.add(dd);
      });
      const top21 = Array.from(dispatchDateSet).sort((a, b) => b.localeCompare(a)).slice(0, 21);
      const oldest15 = top21.slice(6, 21);
      const oldest15Set = new Set(oldest15);
      
      // Per-day aggregation
      const dayData = {};
      oldest15.forEach(dd => { dayData[dd] = { grossValue: 0, grossQty: 0, rejValue: 0, rejQty: 0 }; });
      
      retailerDispatches.forEach(d => {
        const dd = (d.dispatch_date || '').split('T')[0];
        if (!oldest15Set.has(dd)) return;
        const mrp = (d.total_mrp_value && d.total_mrp_value > 0)
          ? d.total_mrp_value
          : (d.items || []).reduce((s, i) => s + ((i.supplied_qty || 0) * (i.mrp || 0)), 0);
        dayData[dd].grossValue += mrp;
        (d.items || []).forEach(i => {
          dayData[dd].grossQty += (i.supplied_qty || 0);
        });
      });
      
      retailerRejections.forEach(r => {
        const rd = (r.rejection_date || '').split('T')[0];
        if (!oldest15Set.has(rd) || !dayData[rd]) return;
        dayData[rd].rejValue += (r.rejection_value || 0);
        dayData[rd].rejQty += (r.quantity || 0);
      });
      
      // Calculate metrics
      let totalNetSales = 0;
      let rejQty = 0, supQty = 0;
      oldest15.forEach(dd => {
        totalNetSales += dayData[dd].grossValue - dayData[dd].rejValue;
        supQty += dayData[dd].grossQty;
        rejQty += dayData[dd].rejQty;
      });
      
      const avgNetSales = oldest15.length > 0 ? totalNetSales / oldest15.length : 0;
      const rejectionPct = supQty > 0 ? (rejQty / supQty) * 100 : null;
      
      return {
        retailer_id: retailerId,
        retailer_name: retailer.retailer_name,
        avgNetSales,
        rejectionPct,
        deliveredDays: oldest15.length,
        windowSize: top21.length
      };
    }).sort((a, b) => b.avgNetSales - a.avgNetSales);
  }, [assignedRetailers, allDispatches, allRejections]);

  // ========== REJECTION RECORDING FUNCTIONS ==========
  
  // Load today's rejections for the modal
  const loadTodayRejections = async () => {
    setLoadingTodayRejections(true);
    try {
      const today = getISTDate();
      // Fetch rejections RECORDED today (not by rejection_date which is the invoice date)
      // Using recorded_date parameter to filter by created_at field
      const rejectionPromises = assignedRetailers.map(retailer => 
        api.get(`/api/retailer-rejections?retailer_id=${retailer.retailer_id}&recorded_date=${today}`)
      );
      const results = await Promise.all(rejectionPromises);
      const allTodayRejections = results.flatMap(r => r.data || []);
      
      // Sort by created_at descending (newest first)
      allTodayRejections.sort((a, b) => new Date(b.created_at || 0) - new Date(a.created_at || 0));
      
      setTodayRejections(allTodayRejections);
    } catch (error) {
      console.error('Error loading today rejections:', error);
      toast.error('Failed to load today\'s rejections');
    } finally {
      setLoadingTodayRejections(false);
    }
  };
  
  // Delete a rejection (only today's)
  const handleDeleteRejection = async (rejectionId) => {
    if (!window.confirm('Are you sure you want to delete this rejection? The linked Credit Note will also be deleted.')) return;
    
    setDeletingRejectionId(rejectionId);
    try {
      const response = await api.delete(`/api/retailer-rejections/${rejectionId}`);
      toast.success(response.data?.message || 'Rejection deleted successfully');
      // Remove the deleted rejection from local state immediately for instant UI update
      setTodayRejections(prev => prev.filter(r => r.id !== rejectionId));
      // Also refresh all rejections for the charts in background
      fetchPortfolioData();
    } catch (error) {
      // Check if the error is actually a success (item already deleted)
      if (error.response?.status === 404) {
        toast.success('Rejection deleted successfully');
        setTodayRejections(prev => prev.filter(r => r.id !== rejectionId));
        fetchPortfolioData();
      } else {
        const errorMessage = error.response?.data?.detail || 'Failed to delete rejection';
        toast.error(errorMessage);
      }
    } finally {
      setDeletingRejectionId(null);
    }
  };
  
  // Reset rejection wizard
  const resetRecordRejectionWizard = () => {
    setRecordRejectionStep(1);
    setRecordRejectionRetailer(null);
    setRecordRejectionProduct(null);
    setRecordRejectionRetailerSearch('');
    setRecordRejectionProductSearch('');
    setRecordRejectionDateRows([]);
    setRecordRejectionDrafts([]);
    setRecordRejectionEditingDraftKey(null);
    setRetailerDispatchesForRejection([]);
    setRetailerRejectionsForRejection([]);
    setRejectionHistoryMap({});
  };

  // Fetch dispatches and rejections for selected retailer
  const fetchRetailerDataForRejection = async (retailerId) => {
    try {
      const [dispRes, rejRes] = await Promise.all([
        api.get(`/api/field-team/retailer/${retailerId}-dispatches`),
        api.get(`/api/field-team/retailer/${retailerId}-rejections`)
      ]);
      setRetailerDispatchesForRejection(dispRes.data || []);
      setRetailerRejectionsForRejection(rejRes.data || []);
    } catch (error) {
      console.error('Error fetching retailer data for rejection:', error);
      toast.error('Failed to load retailer dispatch data');
    }
  };

  // Fetch rejection history for a product (batch API) - same as Admin Portal
  const fetchRejectionHistoryForProduct = async (retailerId, productId, variantId) => {
    try {
      const response = await api.post('/api/retailer-rejections/history-batch', {
        retailer_id: retailerId,
        product_ids: [productId],
        variant_ids: variantId ? [variantId] : []
      });
      const history = response.data?.history || {};
      setRejectionHistoryMap(history);
    } catch (err) {
      console.error('Failed to fetch rejection history:', err);
      setRejectionHistoryMap({});
    }
  };

  // Rejection window constant (same as Admin Portal)
  const RECORD_REJECTION_WINDOW_DAYS = 30;

  // Product options for selected retailer (from their dispatches in last 30 days)
  // Matches Admin Portal logic exactly
  const recordRejectionProductOptions = useMemo(() => {
    if (!recordRejectionRetailer) return [];
    
    const cutoffTs = Date.now() - RECORD_REJECTION_WINDOW_DAYS * 24 * 60 * 60 * 1000;
    const seen = new Map();
    
    (retailerDispatchesForRejection || []).forEach(disp => {
      const d = new Date(disp.dispatch_date);
      if (isNaN(d.getTime()) || d.getTime() < cutoffTs) return;
      
      (disp.items || []).forEach(item => {
        if (!item.product_id) return;
        const key = `${item.product_id}__${item.variant_id || ''}`;
        if (!seen.has(key)) {
          seen.set(key, {
            product_id: item.product_id,
            product_name: item.product_name || 'Unknown',
            variant_id: item.variant_id || null,
            variant_name: item.variant_name || ''
          });
        }
      });
    });
    
    return Array.from(seen.values()).sort((a, b) => 
      (a.product_name || '').localeCompare(b.product_name || '')
    );
  }, [recordRejectionRetailer, retailerDispatchesForRejection]);

  // Available dates for rejection (dates with dispatches for selected product in last 30 days)
  // Matches Admin Portal logic exactly
  const recordRejectionAvailableDates = useMemo(() => {
    if (!recordRejectionRetailer || !recordRejectionProduct) return [];
    
    const cutoffTs = Date.now() - RECORD_REJECTION_WINDOW_DAYS * 24 * 60 * 60 * 1000;
    const pid = recordRejectionProduct.product_id;
    const vid = recordRejectionProduct.variant_id || null;
    
    // Get rejection history from batch API response
    const compositeKey = vid ? `${pid}|${vid}` : pid;
    const rejectionHistory = rejectionHistoryMap[compositeKey] || rejectionHistoryMap[pid] || { rejections: [], total_quantity: 0 };
    
    // Group rejections by date for quick lookup
    const rejectionsByDate = {};
    (rejectionHistory.rejections || []).forEach(rej => {
      const rejDate = (rej.rejection_date || '').split('T')[0];
      if (!rejectionsByDate[rejDate]) {
        rejectionsByDate[rejDate] = [];
      }
      rejectionsByDate[rejDate].push(rej);
    });
    
    const dateMap = new Map();
    
    (retailerDispatchesForRejection || []).forEach(disp => {
      const d = new Date(disp.dispatch_date);
      if (isNaN(d.getTime()) || d.getTime() < cutoffTs) return;
      
      const dateKey = String(disp.dispatch_date).slice(0, 10);
      let mrpForRow = 0;
      let suppliedForRow = 0;
      
      (disp.items || []).forEach(item => {
        if (item.product_id !== pid) return;
        if ((item.variant_id || null) !== vid) return;
        suppliedForRow += (item.supplied_qty || 0);
        if (item.mrp && item.mrp > 0) mrpForRow = item.mrp;
      });
      
      if (suppliedForRow <= 0) return;
      
      if (!dateMap.has(dateKey)) {
        dateMap.set(dateKey, { supplied_qty: 0, existing_rejection: 0, mrp: 0, previous_rejections: [] });
      }
      const entry = dateMap.get(dateKey);
      entry.supplied_qty += suppliedForRow;
      if (mrpForRow > 0 && entry.mrp === 0) entry.mrp = mrpForRow;
    });
    
    // Subtract existing rejections and attach detailed history
    (retailerRejectionsForRejection || []).forEach(rej => {
      if (rej.product_id !== pid) return;
      if ((rej.variant_id || null) !== vid) return;
      const rejDate = (rej.rejection_date || '').split('T')[0];
      if (dateMap.has(rejDate)) {
        dateMap.get(rejDate).existing_rejection += (rej.quantity || 0);
      }
    });
    
    // Attach detailed previous rejections from history API
    dateMap.forEach((data, dateKey) => {
      data.previous_rejections = rejectionsByDate[dateKey] || [];
    });
    
    // Convert to array. Keep rows where available_qty == 0 (fully rejected)
    // so the admin and field-team views stay consistent - the user asked to
    // see those too. The max constraint on the New Qty input (`max={maxAllowed}`)
    // already prevents entering any additional quantity on such rows, so no
    // over-rejection is possible.
    return Array.from(dateMap.entries())
      .map(([date, data]) => ({
        date,
        supplied_qty: data.supplied_qty,
        existing_rejection: data.existing_rejection,
        available_qty: Math.max(0, data.supplied_qty - data.existing_rejection),
        mrp: data.mrp,
        rejection_qty: 0,
        selected: false,
        previous_rejections: data.previous_rejections,
        total_previous_qty: data.existing_rejection
      }))
      .sort((a, b) => b.date.localeCompare(a.date));
  }, [recordRejectionRetailer, recordRejectionProduct, retailerDispatchesForRejection, retailerRejectionsForRejection, rejectionHistoryMap]);

  // Update date rows when available dates change
  useEffect(() => {
    setRecordRejectionDateRows(recordRejectionAvailableDates);
  }, [recordRejectionAvailableDates]);

  // Handle draft operations
  const handleAddToDraft = () => {
    const selected = recordRejectionDateRows.filter(r => r.selected && (r.rejection_qty || 0) > 0);
    if (selected.length === 0) {
      toast.error('Please select at least one date with rejection quantity');
      return;
    }
    
    // Validate reason is selected for all entries
    for (const row of selected) {
      if (!row.reason) {
        toast.error(`Please select a reason for the entry on ${row.date}`);
        return;
      }
    }
    
    const draftKey = `${recordRejectionProduct.product_id}__${recordRejectionProduct.variant_id || ''}`;
    const entries = selected.map(row => ({
      date: row.date,
      quantity: row.rejection_qty,
      reason: row.reason || '',
      remarks: row.remarks || '',
      mrp: row.mrp || 0  // Include MRP for rejection value calculation
    }));
    
    const newDraft = {
      key: draftKey,
      product_id: recordRejectionProduct.product_id,
      product_name: recordRejectionProduct.product_name,
      variant_id: recordRejectionProduct.variant_id || null,
      variant_name: recordRejectionProduct.variant_name || '',
      entries: entries
    };
    
    // Check if editing existing draft
    if (recordRejectionEditingDraftKey) {
      setRecordRejectionDrafts(prev => prev.map(d => d.key === recordRejectionEditingDraftKey ? newDraft : d));
    } else {
      // Check if draft already exists for this product
      const existingIdx = recordRejectionDrafts.findIndex(d => d.key === draftKey);
      if (existingIdx >= 0) {
        // Merge entries
        setRecordRejectionDrafts(prev => {
          const updated = [...prev];
          const existing = updated[existingIdx];
          const mergedEntries = [...existing.entries];
          entries.forEach(e => {
            const idx = mergedEntries.findIndex(m => m.date === e.date);
            if (idx >= 0) {
              mergedEntries[idx].quantity += e.quantity;
            } else {
              mergedEntries.push(e);
            }
          });
          updated[existingIdx] = { ...existing, entries: mergedEntries };
          return updated;
        });
      } else {
        setRecordRejectionDrafts(prev => [...prev, newDraft]);
      }
    }
    
    toast.success(recordRejectionEditingDraftKey ? 'Draft updated' : 'Added to draft');
    setRecordRejectionProduct(null);
    setRecordRejectionEditingDraftKey(null);
    setRecordRejectionStep(2);
  };

  const handleEditDraft = async (draftKey) => {
    const draft = recordRejectionDrafts.find(d => d.key === draftKey);
    if (!draft) return;
    
    setRecordRejectionProduct({
      product_id: draft.product_id,
      product_name: draft.product_name,
      variant_id: draft.variant_id,
      variant_name: draft.variant_name
    });
    setRecordRejectionEditingDraftKey(draftKey);
    
    // Fetch rejection history for this product when editing
    await fetchRejectionHistoryForProduct(
      recordRejectionRetailer.id,
      draft.product_id,
      draft.variant_id
    );
    
    setRecordRejectionStep(3);
  };

  const handleDeleteDraft = (draftKey) => {
    setRecordRejectionDrafts(prev => prev.filter(d => d.key !== draftKey));
    toast.success('Draft deleted');
  };

  // Submit all drafts
  const handleSubmitAllDrafts = async () => {
    if (recordRejectionDrafts.length === 0) {
      toast.error('No drafts to submit');
      return;
    }
    
    setRecordRejectionSubmitting(true);
    try {
      // Build rejection records from drafts
      const rejections = [];
      recordRejectionDrafts.forEach(draft => {
        draft.entries.forEach(entry => {
          const mrp = entry.mrp || 0;
          const quantity = entry.quantity || 0;
          rejections.push({
            retailer_id: recordRejectionRetailer.id,
            product_id: draft.product_id,
            product_name: draft.product_name,
            variant_id: draft.variant_id || null,
            variant_name: draft.variant_name || '',
            rejection_date: entry.date,
            quantity: quantity,
            mrp: mrp,
            rejection_value: mrp * quantity,  // Calculate rejection value
            reason: entry.reason || '',
            remarks: entry.remarks || ''
          });
        });
      });
      
      // Submit rejections one by one or in batch
      for (const rej of rejections) {
        await api.post('/api/retailer-rejections', rej);
      }
      
      toast.success(`${rejections.length} rejection(s) recorded successfully`);
      setShowRejectionModal(false);
      resetRecordRejectionWizard();
      
      // Refresh data
      await fetchPortfolioData();
    } catch (error) {
      console.error('Error submitting rejections:', error);
      toast.error(error.response?.data?.detail || 'Failed to submit rejections');
    } finally {
      setRecordRejectionSubmitting(false);
    }
  };

  // Format chart values
  const formatValue = (value) => {
    if (value >= 100000) return `₹${(value/100000).toFixed(1)}L`;
    if (value >= 1000) return `₹${(value/1000).toFixed(1)}k`;
    return `₹${value}`;
  };

  // Chart colors
  const orderColors = ['#3b82f6', '#60a5fa', '#93c5fd', '#bfdbfe', '#dbeafe', '#3b82f6', '#60a5fa'];
  const earningColors = ['#10b981', '#34d399', '#6ee7b7', '#a7f3d0', '#d1fae5', '#10b981', '#34d399'];
  const avgColors = ['#f59e0b', '#fbbf24', '#fcd34d', '#fde68a', '#fef3c7', '#f59e0b', '#fbbf24'];
  const rejectionColors = ['#ef4444', '#f87171', '#fca5a5', '#fecaca', '#fee2e2', '#ef4444', '#f87171'];

  // If individual retailer is selected, render the full Retailer Dashboard
  if (viewMode !== 'cumulative' && selectedRetailer) {
    return (
      <RetailerDashboard 
        fieldTeamMode={true}
        selectedRetailerId={viewMode}
        selectedRetailerName={selectedRetailer.retailer_name}
        onBackToPortfolio={handleBackToPortfolio}
        initialTab={initialRetailerTab}
      />
    );
  }

  if (loading && !portfolioSummary) {
    return (
      <Layout title="Field Team Portal" hideTitle hideSidebar>
        <div className="flex items-center justify-center h-64">
          <RefreshCw className="w-8 h-8 animate-spin text-green-600" />
        </div>
      </Layout>
    );
  }

  return (
    <Layout title="Field Team Portal" hideTitle hideSidebar>
      <div data-testid="field-team-dashboard" className="relative">
        {/* Side Menu Overlay */}
        {sideMenuOpen && (
          <div 
            className="fixed inset-0 bg-black/50 z-40"
            onClick={() => setSideMenuOpen(false)}
          />
        )}
        
        {/* Side Menu */}
        <div className={`fixed top-0 left-0 h-full w-64 bg-white shadow-xl z-50 transform transition-transform duration-300 flex flex-col overflow-hidden ${sideMenuOpen ? 'translate-x-0' : '-translate-x-full'}`}>
          <div className="p-4 border-b bg-[#14532D]">
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-bold text-white">Menu</h2>
              <Button variant="ghost" size="sm" onClick={() => setSideMenuOpen(false)} className="text-white hover:bg-white/20">
                <X size={20} />
              </Button>
            </div>
          </div>
          <nav className="p-2 flex-1 overflow-y-auto">
            {menuItems.map(item => {
              const Icon = item.icon;
              return (
                <button
                  key={item.id}
                  onClick={() => {
                    setViewMode('cumulative');
                    setSideMenuOpen(false);
                  }}
                  className="w-full flex items-center gap-3 px-4 py-3 rounded-lg text-left transition-colors bg-[#14532D] text-white"
                >
                  <Icon size={20} />
                  <span className="font-medium">{item.label}</span>
                </button>
              );
            })}

            {/* My Tasks (Tickets) */}
            <button
              onClick={() => {
                setSideMenuOpen(false);
                navigate('/tickets');
              }}
              className="w-full flex items-center gap-3 px-4 py-3 rounded-lg text-left transition-colors text-gray-700 hover:bg-gray-100 mt-1"
              data-testid="field-menu-my-tasks"
            >
              <Ticket size={20} />
              <span className="font-medium">My Tasks</span>
            </button>
            
            {/* Assigned Retailers - grouped by lifecycle category + search */}
            <div className="mt-4 pt-4 border-t">
              <p className="px-4 py-2 text-sm font-semibold text-gray-500 uppercase">My Retailers</p>
              <div className="px-3 pb-2">
                <div className="relative">
                  <Search size={14} className="absolute left-2 top-1/2 -translate-y-1/2 text-gray-400" />
                  <input
                    type="text"
                    value={sideMenuSearch}
                    onChange={(e) => setSideMenuSearch(e.target.value)}
                    placeholder="Search retailers..."
                    className="w-full pl-7 pr-7 py-1.5 text-xs border rounded"
                    data-testid="side-menu-retailer-search"
                  />
                  {sideMenuSearch && (
                    <button
                      type="button"
                      onClick={() => setSideMenuSearch('')}
                      className="absolute right-2 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-600"
                    >
                      <X size={12} />
                    </button>
                  )}
                </div>
              </div>
              {LIFECYCLE_CATEGORIES.filter(c => c.key !== 'total').map(cat => {
                const list = sideMenuGroupedRetailers.get(cat.key) || [];
                if (list.length === 0 && !sideMenuSearch) return null;
                if (list.length === 0 && sideMenuSearch) return null;
                const expanded = sideMenuSearch ? true : !!sideMenuCategoryOpen[cat.key];
                const withTomorrow = list.filter(r => r.has_tomorrow_indent).length;
                return (
                  <div key={cat.key} className="px-2">
                    <button
                      type="button"
                      onClick={() => setSideMenuCategoryOpen(prev => ({ ...prev, [cat.key]: !prev[cat.key] }))}
                      className={`w-full flex items-center justify-between px-3 py-2 rounded ${cat.bgSoft} mb-1`}
                      data-testid={`side-menu-cat-toggle-${cat.key}`}
                    >
                      <span className="flex items-center gap-2 min-w-0">
                        {expanded ? <ChevronDown size={12} className={cat.textMuted} /> : <ChevronUp size={12} className={cat.textMuted} />}
                        <span className={`text-xs font-semibold ${cat.text} truncate`}>{cat.label}</span>
                      </span>
                      <span className="flex items-center gap-1 shrink-0">
                        <span
                          className={`text-[9px] ${cat.text} bg-white/80 px-1.5 py-0.5 rounded-full`}
                          title="With indent for tomorrow / Total"
                          data-testid={`side-menu-cat-tomorrow-${cat.key}`}
                        >
                          <span className="font-bold">{withTomorrow}</span>/{list.length}
                        </span>
                      </span>
                    </button>
                    {expanded && list.map(r => (
                      <button
                        key={r.retailer_id}
                        onClick={() => {
                          setViewMode(r.retailer_id);
                          setSideMenuOpen(false);
                        }}
                        className={`w-full flex items-center gap-3 px-4 py-2 rounded-lg text-left transition-colors ${
                          viewMode === r.retailer_id
                            ? 'bg-[#14532D] text-white'
                            : 'text-gray-700 hover:bg-gray-100'
                        }`}
                      >
                        <ShoppingCart size={16} />
                        <span className="font-medium text-xs truncate flex-1">{r.retailer_name}</span>
                        {r.has_tomorrow_indent && (
                          <span
                            className={`text-[9px] px-1.5 py-0.5 rounded-full font-semibold ${
                              viewMode === r.retailer_id
                                ? 'bg-emerald-200 text-emerald-900'
                                : 'bg-emerald-100 text-emerald-700'
                            }`}
                            title="Indent placed for tomorrow"
                          >
                            Tmrw
                          </span>
                        )}
                      </button>
                    ))}
                  </div>
                );
              })}
            </div>
            
            {/* Logout Button */}
            <div className="border-t mt-4 pt-4">
              <button
                onClick={handleLogout}
                className="w-full flex items-center gap-3 px-4 py-3 rounded-lg text-left transition-colors text-red-600 hover:bg-red-50"
                data-testid="logout-btn"
              >
                <LogOut size={20} />
                <span className="font-medium">Logout</span>
              </button>
            </div>
          </nav>
        </div>

        {/* Main Content */}
        <div className="min-h-screen overflow-x-hidden">
          {/* Header
              Mobile layout (user ask, Dec 2026): the 5 action buttons used
              to overflow the right edge, so we now stack Welcome on row 1
              and all buttons on row 2 (full-width). On sm+ we fall back to
              a single row with Welcome left / buttons right, like before. */}
          <div className="mb-4 sm:mb-6 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
            <div className="flex items-center gap-2 sm:gap-4 min-w-0">
              <Button 
                variant="outline" 
                size="sm" 
                onClick={() => setSideMenuOpen(true)}
                className="p-2 flex-shrink-0"
                data-testid="hamburger-menu-btn"
              >
                <Menu size={20} />
              </Button>
              <h1 className="text-base sm:text-xl md:text-2xl font-bold text-gray-900 truncate">
                Welcome, {currentUser?.name || 'Field Team'}
              </h1>
            </div>
            {/* On mobile these sit on their own row, scrolling horizontally
                if needed so every action stays reachable without scroll. */}
            <div className="flex items-center gap-1.5 sm:gap-2 overflow-x-auto no-scrollbar sm:overflow-visible -mx-1 px-1 sm:mx-0 sm:px-0 sm:justify-end flex-shrink-0">
              <Button
                size="sm"
                variant="outline"
                className="border-emerald-300 text-emerald-700 hover:bg-emerald-50 px-2 sm:px-3 flex-shrink-0"
                onClick={() => setShowTodayClosingsModal(true)}
                data-testid="view-today-closings-btn"
              >
                <ClipboardList className="w-4 h-4 sm:mr-1" />
                <span className="hidden sm:inline">Today's Closings</span>
                <span
                  className="ml-1 sm:ml-1.5 inline-flex items-center justify-center min-w-[22px] h-5 px-1.5 rounded-full bg-emerald-100 text-emerald-800 text-[11px] font-semibold"
                  data-testid="today-closings-count"
                >
                  {closingsDoneIds.length}/{assignedRetailers.length}
                </span>
              </Button>
              <Button
                size="sm"
                variant="outline"
                className="border-red-300 text-red-700 hover:bg-red-50 px-2 sm:px-3 flex-shrink-0"
                onClick={() => setShowTodayRejectionsModal(true)}
                data-testid="view-today-rejections-btn"
              >
                <Eye className="w-4 h-4 sm:mr-1" />
                <span className="hidden sm:inline">Today's Rejections</span>
              </Button>
              <Button
                size="sm"
                className="bg-red-600 hover:bg-red-700 text-white px-2 sm:px-3 flex-shrink-0"
                onClick={() => setShowRejectionModal(true)}
                data-testid="record-rejection-btn"
              >
                <AlertTriangle className="w-4 h-4 sm:mr-1" />
                <span className="hidden sm:inline">Record Rejection</span>
              </Button>
              <Button
                variant="outline"
                size="sm"
                onClick={() => navigate('/tickets')}
                data-testid="field-header-my-tasks-btn"
                className="border-emerald-300 text-emerald-800 hover:bg-emerald-50 relative px-2 sm:px-3 flex-shrink-0"
              >
                <Ticket className="w-4 h-4 sm:mr-1" />
                <span className="hidden sm:inline">My Tasks</span>
                {pendingTicketCount > 0 && (
                  <span
                    className="absolute -top-1.5 -right-1.5 min-w-[18px] h-[18px] px-1 rounded-full bg-red-600 text-white text-[10px] font-bold flex items-center justify-center"
                    data-testid="field-pending-badge"
                  >
                    {pendingTicketCount}
                  </span>
                )}
              </Button>
              <Button
                variant="outline"
                size="sm"
                onClick={handleRefresh}
                disabled={refreshing}
                data-testid="refresh-btn"
                className="px-2 sm:px-3 flex-shrink-0"
              >
                <RefreshCw className={`w-4 h-4 sm:mr-1 ${refreshing ? 'animate-spin' : ''}`} />
                <span className="hidden sm:inline">Refresh</span>
              </Button>
            </div>
          </div>

          {/* Yesterday's, Today's and Tomorrow's Indents Cards */}
          <div className="grid grid-cols-3 gap-2 mb-4">
            {/* Yesterday's Indents */}
            <div className="bg-white rounded-lg border p-3">
              <div className="flex items-center gap-2 text-gray-500 text-xs mb-1">
                <Package size={14} />
                <span>Yesterday ({(() => { const d = new Date(); d.setDate(d.getDate() - 1); return d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' }); })()})</span>
              </div>
              <div className="space-y-1">
                <div className="flex items-center justify-between">
                  <span className="text-xs text-gray-600">Count:</span>
                  <span className="text-xs font-semibold">{indentStats.yesterdayCount} <span className="text-blue-600">({indentStats.yesterdayQty} qty)</span></span>
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => { setIndentsModalMode('yesterday'); setSelectedIndentRetailer(null); setShowIndentsModal(true); }}
                  className="h-6 text-[10px] mt-2 w-full border-gray-300 text-gray-700 hover:bg-gray-50"
                  data-testid="view-yesterday-indents-btn"
                >
                  <Eye size={12} className="mr-1" />
                  View
                </Button>
              </div>
            </div>
            
            {/* Today's Indents */}
            <div className="bg-white rounded-lg border p-3 border-blue-200">
              <div className="flex items-center gap-2 text-blue-600 text-xs mb-1">
                <Package size={14} />
                <span>Today ({new Date().toLocaleDateString('en-IN', { day: '2-digit', month: 'short' })})</span>
              </div>
              <div className="space-y-1">
                <div className="flex items-center justify-between">
                  <span className="text-xs text-gray-600">Count:</span>
                  <span className="text-xs font-semibold">{indentStats.todayCount} <span className="text-blue-600">({indentStats.todayQty} qty)</span></span>
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => { setIndentsModalMode('today'); setSelectedIndentRetailer(null); setShowIndentsModal(true); }}
                  className="h-6 text-[10px] mt-2 w-full border-blue-300 text-blue-700 hover:bg-blue-50"
                  data-testid="view-today-indents-btn"
                >
                  <Eye size={12} className="mr-1" />
                  View
                </Button>
              </div>
            </div>
            
            {/* Tomorrow's Indents */}
            <div className="bg-white rounded-lg border p-3">
              <div className="flex items-center gap-2 text-gray-500 text-xs mb-1">
                <Truck size={14} />
                <span>Tomorrow ({(() => { const d = new Date(); d.setDate(d.getDate() + 1); return d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' }); })()})</span>
              </div>
              <div className="space-y-1">
                <div className="flex items-center justify-between">
                  <span className="text-xs text-gray-600">Count:</span>
                  <span className="text-xs font-semibold">{indentStats.tomorrowCount} <span className="text-blue-600">({indentStats.tomorrowQty} qty)</span></span>
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => { setIndentsModalMode('tomorrow'); setSelectedIndentRetailer(null); setShowIndentsModal(true); }}
                  className="h-6 text-[10px] mt-2 w-full border-blue-300 text-blue-700 hover:bg-blue-50"
                  data-testid="view-tomorrow-indents-btn"
                >
                  <Eye size={12} className="mr-1" />
                  View
                </Button>
              </div>
            </div>
          </div>

          {/* All-Zones Indent Cards (user ask, Dec 2026) — same 3 dates but
              org-wide. Clicking any opens a zone-grouped, collapsed-by-
              default modal mirroring the admin "Indents by Zone" view. */}
          <div className="grid grid-cols-3 gap-2 mb-4">
            {[
              { k: 'yesterday', label: `All Zones · Yesterday (${(() => { const d = new Date(); d.setDate(d.getDate() - 1); return d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' }); })()})`, border: 'border-slate-200', bg: 'bg-slate-50', text: 'text-slate-600' },
              { k: 'today',     label: `All Zones · Today (${new Date().toLocaleDateString('en-IN', { day: '2-digit', month: 'short' })})`,                                                                              border: 'border-emerald-200', bg: 'bg-emerald-50', text: 'text-emerald-700' },
              { k: 'tomorrow',  label: `All Zones · Tomorrow (${(() => { const d = new Date(); d.setDate(d.getDate() + 1); return d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short' }); })()})`,         border: 'border-indigo-200', bg: 'bg-indigo-50', text: 'text-indigo-700' },
            ].map(c => {
              const s = orgIndentStats[c.k] || { count: 0, qty: 0 };
              return (
                <div
                  key={c.k}
                  className={`rounded-lg border p-2 ${c.border} ${c.bg}`}
                  data-testid={`ft-allzones-card-${c.k}`}
                >
                  <div className={`flex items-center gap-1 text-[10px] font-semibold ${c.text} leading-tight`}>
                    <Package size={11} />
                    <span className="truncate">{c.label}</span>
                  </div>
                  <div className="mt-1 text-[11px] text-gray-700">
                    <div><span className="font-semibold">{s.count}</span> indents · <span className="font-semibold">{Math.round(s.qty)}</span> qty</div>
                  </div>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      setOrgIndentsModalMode(c.k);
                      setOrgZoneExpanded({});          // collapsed by default
                      setShowOrgIndentsModal(true);
                    }}
                    className={`h-6 text-[10px] mt-2 w-full ${c.border} ${c.text} hover:opacity-90`}
                    data-testid={`view-allzones-${c.k}-btn`}
                  >
                    <Eye size={11} className="mr-1" />
                    Zone split
                  </Button>
                </div>
              );
            })}
          </div>

          {/* Summary Cards Row */}
          {/* Retailer Breakdown Cards (Nov 2026): kept in the same order as
              the admin panel → Live, New, Onboarded Not Live, Dormant, Old
              Leads, Churned, Total. Clicking any per-bucket card opens the
              drill-down modal; Total mirrors the admin behaviour and is
              display-only. */}
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-7 gap-2 mb-3">
            {LIFECYCLE_CATEGORIES.map(cat => {
              const Icon = LIFECYCLE_ICON_MAP[cat.icon] || UserPlus;
              const value = portfolioSummary?.[`${cat.key}_retailers`] ?? portfolioSummary?.[cat.key] ?? 0;
              const tomorrowCount = portfolioSummary?.tomorrow_indents_by_bucket?.[cat.key];
              const isClickable = cat.key !== 'total';
              return (
                <Card
                  key={cat.key}
                  className={`${cat.bgSoft} ${cat.border} ${isClickable ? 'cursor-pointer hover:ring-2 hover:ring-offset-1 transition' : ''}`}
                  onClick={isClickable ? async () => {
                    setCategoryModalKey(cat.key);
                    setShowCategoryModal(true);
                    // Fetch enriched rows (incl. next_order_date and
                    // next_order_created_by) for EVERY bucket so the modal
                    // can segregate retailers by "has indent for tomorrow"
                    // and show who created it (Admin / Field Team /
                    // Retailer / Auto). User ask, Nov 2026.
                    setCategoryModalLoading(true);
                    try {
                      const res = await api.get(`/api/retailers-by-category/${cat.key}`);
                      const map = {};
                      (res.data?.retailers || []).forEach(row => { map[row.id] = row; });
                      setCategoryModalExtras(map);
                    } catch (err) {
                      console.error('Failed to load category details', err);
                      setCategoryModalExtras({});
                    } finally {
                      setCategoryModalLoading(false);
                    }
                  } : undefined}
                  data-testid={`ft-retailer-card-${cat.key}`}
                >
                  <CardContent className="p-2">
                    <div className="flex items-start gap-2">
                      <div className="p-1.5 bg-white/70 rounded">
                        <Icon className={`w-3 h-3 ${cat.textMuted}`} />
                      </div>
                      <div className="min-w-0">
                        <p className={`text-[9px] ${cat.textMuted} font-medium uppercase truncate`}>{cat.shortLabel}</p>
                        <p className={`text-base font-bold ${cat.text} ${isClickable ? 'underline decoration-dotted' : ''}`}>{value}</p>
                        {Number.isFinite(tomorrowCount) && value > 0 && (
                          <p
                            className={`text-[9px] ${cat.textMuted} truncate`}
                            data-testid={`ft-retailer-card-${cat.key}-tomorrow`}
                          >
                            <span className={`font-semibold ${cat.text}`}>{tomorrowCount}</span>
                            <span>/{value} indents for tomorrow</span>
                          </p>
                        )}
                        <p className={`text-[9px] ${cat.textMuted} truncate`}>{cat.help}</p>
                      </div>
                    </div>
                  </CardContent>
                </Card>
              );
            })}
          </div>

          {/* Contextual chips kept from the old 4-card version so the Zero
              Indents link + Pending-to-go-live link remain discoverable. */}
          <div className="flex items-center gap-4 flex-wrap text-[10px] -mt-2 mb-3">
            {zeroOrdersCount > 0 && (
              <button
                onClick={() => setShowZeroOrdersModal(true)}
                className="text-red-600 hover:text-red-800 hover:underline cursor-pointer"
              >
                {zeroOrdersCount} Retailers with 0 Indents yesterday →
              </button>
            )}
            {(portfolioSummary?.pending_to_go_live || 0) > 0 && (
              <button
                onClick={() => setShowPendingToGoLiveModal(true)}
                className="text-orange-600 hover:text-orange-800 hover:underline cursor-pointer"
              >
                {portfolioSummary.pending_to_go_live} Pending to go live →
              </button>
            )}
          </div>

          {/* Financial Summary Cards
              Logic: Payable Now and Total Overdue mirror the retailer-card
              computation so top totals = Σ retailer cards (user ask, Dec 2026).
              Mobile layout: icon as a corner chip, caption on its own line
              and a stacked value+count row so long amounts (₹1,33,350 · 27 inv)
              never clip inside the 3-column grid on a 390px viewport. */}
          <div className="grid grid-cols-3 gap-2 sm:gap-3 mb-4">
            <Card className="bg-white" data-testid="immediately-payable-card">
              <CardContent className="p-2 sm:p-3">
                <div className="flex items-center justify-between gap-1 mb-1">
                  <p className="text-[9px] sm:text-xs text-gray-500 uppercase leading-tight">
                    Payable<br className="sm:hidden" /> Now
                  </p>
                  <div className="p-1 sm:p-1.5 bg-green-100 rounded-md flex-shrink-0">
                    <IndianRupee className="w-3 h-3 sm:w-4 sm:h-4 text-green-600" />
                  </div>
                </div>
                <p className="text-sm sm:text-lg font-bold text-green-600 leading-tight break-words" data-testid="immediately-payable-amount">
                  {formatCurrency(portfolioPayable.payableAmount)}
                </p>
                <p className="text-[9px] sm:text-[11px] text-green-700 bg-green-50 rounded-full inline-block px-1.5 py-0.5 mt-1 font-semibold">
                  {portfolioPayable.payableCount} inv
                </p>
              </CardContent>
            </Card>
            
            <Card className="bg-white" data-testid="overdue-card">
              <CardContent className="p-2 sm:p-3">
                <div className="flex items-center justify-between gap-1 mb-1">
                  <p className="text-[9px] sm:text-xs text-gray-500 uppercase leading-tight">
                    Total<br className="sm:hidden" /> Overdue
                  </p>
                  <div className="p-1 sm:p-1.5 bg-red-100 rounded-md flex-shrink-0">
                    <AlertTriangle className="w-3 h-3 sm:w-4 sm:h-4 text-red-600" />
                  </div>
                </div>
                <p className="text-sm sm:text-lg font-bold text-red-600 leading-tight break-words" data-testid="overdue-amount">
                  {formatCurrency(portfolioPayable.overdueAmount)}
                </p>
                <p className="text-[9px] sm:text-[11px] text-red-700 bg-red-50 rounded-full inline-block px-1.5 py-0.5 mt-1 font-semibold">
                  {portfolioPayable.overdueCount} inv
                </p>
              </CardContent>
            </Card>
            
            <Card className="bg-white" data-testid="total-outstanding-card">
              <CardContent className="p-2 sm:p-3">
                <div className="flex items-center justify-between gap-1 mb-1">
                  <p className="text-[9px] sm:text-xs text-gray-500 uppercase leading-tight">
                    Outstanding
                  </p>
                  <div className="p-1 sm:p-1.5 bg-orange-100 rounded-md flex-shrink-0">
                    <TrendingUp className="w-3 h-3 sm:w-4 sm:h-4 text-orange-600" />
                  </div>
                </div>
                <p className="text-sm sm:text-lg font-bold text-orange-600 leading-tight break-words" data-testid="total-outstanding-amount">
                  {formatCurrency(portfolioPayable.outstandingAmount || portfolioSummary?.summary?.total_outstanding)}
                </p>
                {pendingPaymentsCount > 0 && (
                  <button 
                    onClick={() => setShowPendingPaymentsModal(true)}
                    className="text-[9px] text-red-600 hover:text-red-800 hover:underline cursor-pointer text-left leading-tight mt-1 block"
                  >
                    {pendingPaymentsCount} retailers · 2+ pending →
                  </button>
                )}
              </CardContent>
            </Card>
          </div>

          {/* Avg Net Sales (15D) and Rejection % (15D) Cards */}
          <div className="grid grid-cols-2 gap-2 sm:gap-3 mb-4">
            {/* Avg Net Sales (15D) Card */}
            <Card className="bg-gradient-to-br from-blue-50 to-white border-blue-200 cursor-pointer hover:shadow-md transition-shadow" data-testid="avg-net-sales-card" onClick={() => setShowNetSalesModal(true)}>
              <CardContent className="p-2 sm:p-4">
                <div className="flex items-start justify-between gap-1 mb-1">
                  <p className="text-[10px] sm:text-xs text-blue-600 font-semibold uppercase leading-tight">Avg Net Sales (15D)</p>
                  <div className="p-1 sm:p-1.5 bg-blue-100 rounded-md flex-shrink-0">
                    <TrendingUp className="w-3.5 h-3.5 sm:w-5 sm:h-5 text-blue-600" />
                  </div>
                </div>
                <p className="text-base sm:text-xl font-bold text-blue-800 leading-tight break-words">{formatCurrency(netSalesAndRejection15d.avgNetSales)}</p>
                {netSalesAndRejection15d.deliveredDaysCount > 0 && (
                  <p className="text-[9px] sm:text-[10px] text-gray-500 mt-1 leading-tight">avg over 15 oldest of last {netSalesAndRejection15d.windowSize || 21}d</p>
                )}
                <button className="text-blue-600 text-[10px] sm:text-xs font-semibold hover:underline mt-1">View →</button>
              </CardContent>
            </Card>
            
            {/* Rejection % (15D) Card */}
            <Card className="bg-gradient-to-br from-red-50 to-white border-red-200 cursor-pointer hover:shadow-md transition-shadow" data-testid="rejection-pct-card" onClick={() => setShowRejectionPctModal(true)}>
              <CardContent className="p-2 sm:p-4">
                <div className="flex items-start justify-between gap-1 mb-1">
                  <p className="text-[10px] sm:text-xs text-red-600 font-semibold uppercase leading-tight">Rejection % (15D)</p>
                  <div className="p-1 sm:p-1.5 bg-red-100 rounded-md flex-shrink-0">
                    <AlertTriangle className="w-3.5 h-3.5 sm:w-5 sm:h-5 text-red-600" />
                  </div>
                </div>
                <p className="text-base sm:text-xl font-bold text-red-700 leading-tight">
                  {netSalesAndRejection15d.rejectionPct !== null ? `${netSalesAndRejection15d.rejectionPct.toFixed(1)}%` : '—'}
                </p>
                <p className="text-[9px] sm:text-[10px] text-gray-500 mt-1 leading-tight">
                  {netSalesAndRejection15d.deliveredDaysCount > 0
                    ? `15 oldest of last ${netSalesAndRejection15d.windowSize || 21}d`
                    : 'No delivered days'}
                </p>
                <button className="text-red-600 text-[10px] sm:text-xs font-semibold hover:underline mt-1">View →</button>
              </CardContent>
            </Card>
          </div>

          {/* Portfolio Earnings Card with Charts */}
          {chartData.length > 0 && (
            <Card className="mb-6 border-emerald-300 bg-gradient-to-br from-emerald-50 via-white to-emerald-50 shadow-lg">
              <CardContent className="p-6">
                <div className="flex flex-col md:flex-row md:items-start md:justify-between gap-4 mb-6">
                  <div className="flex items-start gap-4">
                    <div className="p-4 bg-emerald-100 rounded-xl">
                      <DollarSign size={36} className="text-emerald-600" />
                    </div>
                    <div>
                      <p className="text-sm text-emerald-600 font-semibold uppercase tracking-wide">Portfolio Earnings</p>
                      <p className="text-4xl md:text-5xl font-bold text-emerald-700">{formatCurrency(totals.earnings)}</p>
                      {totals.orderDays > 0 && (
                        <div className="mt-2 flex items-center gap-2">
                          <span className="text-xs text-emerald-600 font-medium">Avg. Per Day:</span>
                          <span className="text-sm font-bold text-emerald-600">{formatCurrency(totals.avgPerDay)}</span>
                          <span className="text-xs text-gray-500">({totals.orderDays} days with orders)</span>
                        </div>
                      )}
                    </div>
                  </div>
                  <div className="flex flex-col items-start gap-3 bg-white/70 p-3 rounded-xl border border-emerald-200">
                    <div className="flex items-center gap-2">
                      <Calendar size={18} className="text-emerald-600" />
                      <span className="text-sm font-medium text-gray-600">Period:</span>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <Input
                        type="date"
                        value={dashboardDateFrom}
                        onChange={(e) => setDashboardDateFrom(e.target.value)}
                        className="w-36 h-9 text-sm border-emerald-200 focus:border-emerald-400"
                      />
                      <span className="text-gray-400">to</span>
                      <Input
                        type="date"
                        value={dashboardDateTo}
                        onChange={(e) => setDashboardDateTo(e.target.value)}
                        className="w-36 h-9 text-sm border-emerald-200 focus:border-emerald-400"
                      />
                    </div>
                  </div>
                </div>

                {/* View Toggle */}
                <div className="flex items-center gap-2 mb-4">
                  <span className="text-sm text-gray-600">View:</span>
                  {['daily', 'weekly', 'monthly'].map(mode => (
                    <button
                      key={mode}
                      onClick={() => setChartViewMode(mode)}
                      className={`px-3 py-1 text-sm rounded-lg ${
                        chartViewMode === mode 
                          ? 'bg-[#14532D] text-white' 
                          : 'bg-gray-100 text-gray-700 hover:bg-gray-200'
                      }`}
                    >
                      {mode.charAt(0).toUpperCase() + mode.slice(1)}
                    </button>
                  ))}
                </div>

                {/* 4 Charts Grid */}
                <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
                  {/* Monthly Order Value */}
                  <div className="bg-white rounded-lg border p-3">
                    <h3 className="text-sm font-semibold text-gray-700 mb-2 flex items-center gap-2">
                      <BarChart size={16} className="text-blue-500" />
                      {chartViewMode.charAt(0).toUpperCase() + chartViewMode.slice(1)} Order Value
                    </h3>
                    <div className="h-40">
                      <ResponsiveContainer width="100%" height="100%">
                        <BarChart data={chartData.slice(-7)} margin={{ top: 15, right: 5, left: 5, bottom: 5 }}>
                          <XAxis dataKey="label" tick={{ fontSize: 9 }} interval={0} />
                          <YAxis hide />
                          <Tooltip formatter={(value) => formatValue(value)} />
                          <Bar dataKey="orderValue" radius={[4, 4, 0, 0]}>
                            {chartData.slice(-7).map((_, index) => (
                              <Cell key={index} fill={orderColors[index % orderColors.length]} />
                            ))}
                            <LabelList dataKey="orderValue" position="top" formatter={formatValue} style={{ fontSize: 9 }} />
                          </Bar>
                        </BarChart>
                      </ResponsiveContainer>
                    </div>
                  </div>

                  {/* Monthly Rejection MRP */}
                  <div className="bg-white rounded-lg border p-3">
                    <h3 className="text-sm font-semibold text-gray-700 mb-2 flex items-center gap-2">
                      <AlertTriangle size={16} className="text-red-500" />
                      {chartViewMode.charAt(0).toUpperCase() + chartViewMode.slice(1)} Rejection MRP
                    </h3>
                    <div className="h-40">
                      <ResponsiveContainer width="100%" height="100%">
                        <BarChart data={chartData.slice(-7)} margin={{ top: 15, right: 5, left: 5, bottom: 5 }}>
                          <XAxis dataKey="label" tick={{ fontSize: 9 }} interval={0} />
                          <YAxis hide />
                          <Tooltip formatter={(value) => formatValue(value)} />
                          <Bar dataKey="rejectionValue" radius={[4, 4, 0, 0]}>
                            {chartData.slice(-7).map((_, index) => (
                              <Cell key={index} fill={rejectionColors[index % rejectionColors.length]} />
                            ))}
                            <LabelList dataKey="rejectionValue" position="top" formatter={formatValue} style={{ fontSize: 9 }} />
                          </Bar>
                        </BarChart>
                      </ResponsiveContainer>
                    </div>
                    <p className="text-xs text-center text-gray-500 mt-1">
                      Total: {formatCurrency(totals.rejections)} | {totals.rejectionPct.toFixed(1)}% Rejection
                    </p>
                  </div>

                  {/* Monthly Earnings */}
                  <div className="bg-white rounded-lg border p-3">
                    <h3 className="text-sm font-semibold text-gray-700 mb-2 flex items-center gap-2">
                      <TrendingUp size={16} className="text-green-500" />
                      {chartViewMode.charAt(0).toUpperCase() + chartViewMode.slice(1)} Earnings
                    </h3>
                    <div className="h-40">
                      <ResponsiveContainer width="100%" height="100%">
                        <BarChart data={chartData.slice(-7)} margin={{ top: 15, right: 5, left: 5, bottom: 5 }}>
                          <XAxis dataKey="label" tick={{ fontSize: 9 }} interval={0} />
                          <YAxis hide />
                          <Tooltip formatter={(value) => formatValue(value)} />
                          <Bar dataKey="earnings" radius={[4, 4, 0, 0]}>
                            {chartData.slice(-7).map((_, index) => (
                              <Cell key={index} fill={earningColors[index % earningColors.length]} />
                            ))}
                            <LabelList dataKey="earnings" position="top" formatter={formatValue} style={{ fontSize: 9 }} />
                          </Bar>
                        </BarChart>
                      </ResponsiveContainer>
                    </div>
                  </div>

                  {/* Avg. Earning/Day */}
                  <div className="bg-white rounded-lg border p-3">
                    <h3 className="text-sm font-semibold text-gray-700 mb-2 flex items-center gap-2">
                      <DollarSign size={16} className="text-yellow-500" />
                      Avg. Earning/Day
                    </h3>
                    <div className="h-40">
                      <ResponsiveContainer width="100%" height="100%">
                        <BarChart data={chartData.slice(-7)} margin={{ top: 15, right: 5, left: 5, bottom: 5 }}>
                          <XAxis dataKey="label" tick={{ fontSize: 9 }} interval={0} />
                          <YAxis hide />
                          <Tooltip formatter={(value) => formatValue(value)} />
                          <Bar dataKey="avgEarningsPerDay" radius={[4, 4, 0, 0]}>
                            {chartData.slice(-7).map((_, index) => (
                              <Cell key={index} fill={avgColors[index % avgColors.length]} />
                            ))}
                            <LabelList dataKey="avgEarningsPerDay" position="top" formatter={formatValue} style={{ fontSize: 9 }} />
                          </Bar>
                        </BarChart>
                      </ResponsiveContainer>
                    </div>
                  </div>
                </div>
              </CardContent>
            </Card>
          )}

          {/* Retailer Search */}
          <div className="mb-4">
            <div className="relative max-w-md">
              <Search className="absolute left-3 top-1/2 transform -translate-y-1/2 w-4 h-4 text-gray-400" />
              <Input
                type="text"
                placeholder="Search retailers..."
                value={searchTerm}
                onChange={(e) => setSearchTerm(e.target.value)}
                className="pl-10"
                data-testid="retailer-search"
              />
            </div>
          </div>

          {/* Retailer Mini Cards grouped by lifecycle category. Groups collapse
              by default. Clicking a group header toggles that section. */}
          <div className="space-y-3">
            {filteredRetailers.length === 0 ? (
              <Card className="bg-white p-6 text-center text-gray-500">
                {searchTerm ? 'No retailers match your search' : 'No retailers assigned to you'}
              </Card>
            ) : (
              LIFECYCLE_CATEGORIES.filter(c => c.key !== 'total').map(cat => {
                const list = groupedRetailersByCategory.get(cat.key) || [];
                if (list.length === 0) return null;
                // When the user is searching, auto-expand every group that has
                // at least one match. Otherwise honour the manual toggle state.
                const expanded = searchTerm ? true : !!listCategoryOpen[cat.key];
                const withTomorrow = list.filter(r => r.has_tomorrow_indent).length;
                return (
                  <div key={cat.key} className={`rounded-lg border ${cat.border} overflow-hidden`} data-testid={`ft-list-group-${cat.key}`}>
                    <button
                      type="button"
                      onClick={() => setListCategoryOpen(prev => ({ ...prev, [cat.key]: !prev[cat.key] }))}
                      className={`w-full flex items-center justify-between px-3 py-2 ${cat.bgSoft} hover:brightness-95 transition`}
                      data-testid={`ft-list-group-toggle-${cat.key}`}
                    >
                      <span className="flex items-center gap-2 min-w-0">
                        {expanded ? <ChevronDown size={14} className={cat.textMuted} /> : <ChevronUp size={14} className={cat.textMuted} />}
                        <span className={`w-2 h-2 rounded-full ${cat.dot}`} />
                        <span className={`text-sm font-semibold ${cat.text}`}>{cat.label}</span>
                        <span className={`text-[10px] ${cat.textMuted} truncate hidden sm:inline`}>{cat.help}</span>
                      </span>
                      <span className="flex items-center gap-1.5 shrink-0">
                        <span
                          className={`text-[10px] px-1.5 py-0.5 rounded-full bg-white/80 ${cat.text}`}
                          title="With indent for tomorrow / Total"
                          data-testid={`ft-list-group-tomorrow-${cat.key}`}
                        >
                          <span className="font-bold">{withTomorrow}</span>/{list.length} for tomorrow
                        </span>
                      </span>
                    </button>
                    {expanded && (
                      <div className="space-y-2 p-2 bg-white">
                        {list.map(retailer => (
                <Card 
                  key={retailer.retailer_id} 
                  className="bg-white overflow-hidden"
                  data-testid={`retailer-card-${retailer.retailer_id}`}
                >
                  {/* Main Row */}
                  <div 
                    className="p-3 sm:p-4 cursor-pointer hover:bg-gray-50"
                    onClick={() => toggleCardExpand(retailer.retailer_id)}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex items-start gap-2 sm:gap-3 min-w-0 flex-1">
                        <div 
                          className={`w-2 h-2 rounded-full flex-shrink-0 mt-2 ${
                            retailer.status === 'active' ? 'bg-green-500' : 'bg-gray-400'
                          }`}
                        />
                        <div className="min-w-0 flex-1">
                          <h3 className="font-semibold text-gray-800 text-sm sm:text-base flex flex-wrap items-center gap-x-2 gap-y-0.5 leading-tight">
                            <span className="break-words">{retailer.retailer_name}</span>
                            {retailer.has_tomorrow_indent && (
                              <span
                                className="text-[9px] px-1.5 py-0.5 rounded-full bg-emerald-100 text-emerald-700 font-semibold whitespace-nowrap"
                                title="Indent placed for tomorrow"
                                data-testid={`ft-retailer-tomorrow-${retailer.retailer_id}`}
                              >
                                Tmrw indent
                              </span>
                            )}
                          </h3>
                          <div className="flex items-center gap-3 text-[11px] sm:text-xs text-gray-500 mt-0.5">
                            <span>{retailer.upfront_percentage}% Upfront</span>
                            <span>{retailer.commission_percentage}% Comm.</span>
                          </div>
                        </div>
                      </div>
                      <div className="flex items-start gap-2 flex-shrink-0">
                        {expandedCards[retailer.retailer_id] ? (
                          <ChevronUp className="w-5 h-5 text-gray-400 mt-1" />
                        ) : (
                          <ChevronDown className="w-5 h-5 text-gray-400 mt-1" />
                        )}
                      </div>
                    </div>

                    {/* Payment summary row: compact + count badges.
                        Logic (Dec 2026):
                          Payable Now   = pending total + count excluding
                                          the most recent pending invoice.
                          Total Overdue = pending total + count of all
                                          pending invoices. */}
                    <div className="mt-2 grid grid-cols-2 gap-2">
                      <div className="rounded-md bg-emerald-50 border border-emerald-100 px-2.5 py-1.5" data-testid={`ft-card-payable-now-${retailer.retailer_id}`}>
                        <div className="flex items-baseline justify-between gap-1">
                          <p className="text-[10px] uppercase tracking-wide text-emerald-700 font-medium">
                            Payable Now
                          </p>
                          <span className="text-[10px] font-semibold text-emerald-800 bg-emerald-100 rounded-full px-1.5 py-0.5">
                            {retailer.payable_now_count ?? 0} inv
                          </span>
                        </div>
                        <p className="text-sm sm:text-base font-bold text-emerald-700 mt-0.5 leading-tight">
                          {formatCurrency(retailer.payable_now_amount ?? 0)}
                        </p>
                      </div>
                      <div
                        className={`rounded-md border px-2.5 py-1.5 ${
                          (retailer.total_overdue_amount ?? 0) > 0
                            ? 'bg-red-50 border-red-100'
                            : 'bg-gray-50 border-gray-100'
                        }`}
                        data-testid={`ft-card-overdue-${retailer.retailer_id}`}
                      >
                        <div className="flex items-baseline justify-between gap-1">
                          <p className={`text-[10px] uppercase tracking-wide font-medium ${
                            (retailer.total_overdue_amount ?? 0) > 0 ? 'text-red-700' : 'text-gray-500'
                          }`}>
                            Total Overdue
                          </p>
                          <span className={`text-[10px] font-semibold rounded-full px-1.5 py-0.5 ${
                            (retailer.total_overdue_amount ?? 0) > 0
                              ? 'text-red-800 bg-red-100'
                              : 'text-gray-600 bg-gray-100'
                          }`}>
                            {retailer.total_overdue_count ?? 0} inv
                          </span>
                        </div>
                        <p className={`text-sm sm:text-base font-bold mt-0.5 leading-tight ${
                          (retailer.total_overdue_amount ?? 0) > 0 ? 'text-red-700' : 'text-gray-600'
                        }`}>
                          {formatCurrency(retailer.total_overdue_amount ?? 0)}
                        </p>
                      </div>
                    </div>
                  </div>
                  
                  {/* Expanded Details */}
                  {expandedCards[retailer.retailer_id] && (
                    <div className="border-t bg-gray-50 p-4">
                      <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-4">
                        <div>
                          <p className="text-xs text-gray-500">Outstanding</p>
                          <p className="font-semibold">{formatCurrency(retailer.outstanding)}</p>
                        </div>
                        <div>
                          <p className="text-xs text-gray-500">Pending Indents</p>
                          <p className="font-semibold">{retailer.pending_indents}</p>
                        </div>
                        <div>
                          <p className="text-xs text-gray-500">Today&apos;s Dispatches</p>
                          <p className="font-semibold">{retailer.today_dispatches}</p>
                        </div>
                        <div>
                          <p className="text-xs text-gray-500">Today&apos;s Value</p>
                          <p className="font-semibold">{formatCurrency(retailer.today_dispatch_value)}</p>
                        </div>
                      </div>
                      
                      <div className="flex gap-2 flex-wrap">
                        <Button
                          size="sm"
                          variant="outline"
                          className="border-orange-300 text-orange-700 hover:bg-orange-50"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleOpenAutoIndent(retailer);
                          }}
                          data-testid={`auto-indent-${retailer.retailer_id}`}
                        >
                          <Zap className="w-4 h-4 mr-1" />
                          Auto Indent
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          className="border-green-300 text-green-700 hover:bg-green-50"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleViewRetailer(retailer.retailer_id, 'closing');
                          }}
                          data-testid={`closing-inventory-${retailer.retailer_id}`}
                        >
                          <ClipboardList className="w-4 h-4 mr-1" />
                          Closing Inventory
                        </Button>
                        <Button
                          size="sm"
                          className="bg-[#14532D] hover:bg-[#166534]"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleViewRetailer(retailer.retailer_id);
                          }}
                          data-testid={`view-retailer-${retailer.retailer_id}`}
                        >
                          <Eye className="w-4 h-4 mr-1" />
                          View Dashboard
                        </Button>
                      </div>
                    </div>
                  )}
                </Card>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </div>

        {/* ==================== NET SALES MODAL (Retailer-wise) ==================== */}
        {showNetSalesModal && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
            <div className="bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[90vh] flex flex-col">
              <div className="flex items-center justify-between p-4 border-b">
                <div>
                  <h3 className="text-lg font-semibold">Avg Net Sales (15D) — Retailer Breakdown</h3>
                  <p className="text-xs text-gray-500">15 oldest of last 21 delivered days per retailer</p>
                </div>
                <button onClick={() => setShowNetSalesModal(false)} className="p-1 hover:bg-gray-100 rounded">
                  <X size={20} />
                </button>
              </div>
              <div className="p-4 overflow-y-auto flex-1">
                {retailerWiseMetrics.length === 0 ? (
                  <p className="text-center text-gray-500 py-8">No retailer data available</p>
                ) : (
                  <table className="w-full text-sm">
                    <thead className="bg-gray-50 sticky top-0">
                      <tr>
                        <th className="text-left p-2">Retailer</th>
                        <th className="text-right p-2">Avg Net Sales</th>
                        <th className="text-right p-2">Days</th>
                        <th className="text-center p-2">Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {retailerWiseMetrics.map(r => (
                        <tr key={r.retailer_id} className="border-t hover:bg-gray-50">
                          <td className="p-2 font-medium">{r.retailer_name}</td>
                          <td className="p-2 text-right text-blue-600 font-semibold">{formatCurrency(r.avgNetSales)}</td>
                          <td className="p-2 text-right text-gray-500">{r.deliveredDays}/{r.windowSize}</td>
                          <td className="p-2 text-center">
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => {
                                setShowNetSalesModal(false);
                                handleViewRetailer(r.retailer_id);
                              }}
                              className="text-xs"
                            >
                              View Dashboard
                            </Button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                    <tfoot className="bg-gray-100 font-semibold">
                      <tr>
                        <td className="p-2">Portfolio Total</td>
                        <td className="p-2 text-right text-blue-700">{formatCurrency(netSalesAndRejection15d.avgNetSales)}</td>
                        <td className="p-2 text-right">{netSalesAndRejection15d.deliveredDaysCount}/{netSalesAndRejection15d.windowSize}</td>
                        <td></td>
                      </tr>
                    </tfoot>
                  </table>
                )}
              </div>
            </div>
          </div>
        )}

        {/* ==================== REJECTION % MODAL (Retailer-wise) ==================== */}
        {showRejectionPctModal && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
            <div className="bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[90vh] flex flex-col">
              <div className="flex items-center justify-between p-4 border-b">
                <div>
                  <h3 className="text-lg font-semibold">Rejection % (15D) — Retailer Breakdown</h3>
                  <p className="text-xs text-gray-500">15 oldest of last 21 delivered days per retailer</p>
                </div>
                <button onClick={() => setShowRejectionPctModal(false)} className="p-1 hover:bg-gray-100 rounded">
                  <X size={20} />
                </button>
              </div>
              <div className="p-4 overflow-y-auto flex-1">
                {retailerWiseMetrics.length === 0 ? (
                  <p className="text-center text-gray-500 py-8">No retailer data available</p>
                ) : (
                  <table className="w-full text-sm">
                    <thead className="bg-gray-50 sticky top-0">
                      <tr>
                        <th className="text-left p-2">Retailer</th>
                        <th className="text-right p-2">Rejection %</th>
                        <th className="text-right p-2">Days</th>
                        <th className="text-center p-2">Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {[...retailerWiseMetrics].sort((a, b) => (b.rejectionPct || 0) - (a.rejectionPct || 0)).map(r => (
                        <tr key={r.retailer_id} className="border-t hover:bg-gray-50">
                          <td className="p-2 font-medium">{r.retailer_name}</td>
                          <td className={`p-2 text-right font-semibold ${(r.rejectionPct || 0) > 15 ? 'text-red-600' : 'text-orange-600'}`}>
                            {r.rejectionPct !== null ? `${r.rejectionPct.toFixed(1)}%` : '—'}
                          </td>
                          <td className="p-2 text-right text-gray-500">{r.deliveredDays}/{r.windowSize}</td>
                          <td className="p-2 text-center">
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => {
                                setShowRejectionPctModal(false);
                                handleViewRetailer(r.retailer_id);
                              }}
                              className="text-xs"
                            >
                              View Dashboard
                            </Button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                    <tfoot className="bg-gray-100 font-semibold">
                      <tr>
                        <td className="p-2">Portfolio Total</td>
                        <td className="p-2 text-right text-red-700">
                          {netSalesAndRejection15d.rejectionPct !== null ? `${netSalesAndRejection15d.rejectionPct.toFixed(1)}%` : '—'}
                        </td>
                        <td className="p-2 text-right">{netSalesAndRejection15d.deliveredDaysCount}/{netSalesAndRejection15d.windowSize}</td>
                        <td></td>
                      </tr>
                    </tfoot>
                  </table>
                )}
              </div>
            </div>
          </div>
        )}

        {/* ==================== TODAY'S REJECTIONS MODAL ==================== */}
        {showTodayRejectionsModal && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
            <div className="bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[90vh] flex flex-col">
              <div className="flex items-center justify-between p-4 border-b">
                <div>
                  <h3 className="text-lg font-semibold flex items-center gap-2">
                    <AlertTriangle className="w-5 h-5 text-red-600" />
                    Today's Rejections ({getISTDate()})
                  </h3>
                  <p className="text-xs text-gray-500">You can delete only today's rejections if the Credit Note is not adjusted</p>
                </div>
                <button onClick={() => setShowTodayRejectionsModal(false)} className="p-1 hover:bg-gray-100 rounded">
                  <X size={20} />
                </button>
              </div>
              <div className="p-4 overflow-y-auto flex-1">
                {loadingTodayRejections ? (
                  <div className="flex items-center justify-center py-8">
                    <RefreshCw className="w-6 h-6 animate-spin text-gray-400" />
                  </div>
                ) : todayRejections.length === 0 ? (
                  <p className="text-center text-gray-500 py-8">No rejections recorded today</p>
                ) : (
                  <div className="space-y-4">
                    {/* Group rejections by retailer */}
                    {Object.entries(
                      todayRejections.reduce((acc, rejection) => {
                        const retailerId = rejection.retailer_id;
                        if (!acc[retailerId]) {
                          acc[retailerId] = {
                            retailer_name: rejection.retailer_name || 'Unknown Retailer',
                            rejections: [],
                            total_value: 0,
                            total_qty: 0
                          };
                        }
                        acc[retailerId].rejections.push(rejection);
                        acc[retailerId].total_value += (rejection.rejection_value || 0);
                        acc[retailerId].total_qty += (rejection.quantity || 0);
                        return acc;
                      }, {})
                    ).map(([retailerId, group]) => (
                      <div key={retailerId} className="border rounded-lg overflow-hidden">
                        {/* Retailer Header */}
                        <div className="bg-orange-50 px-3 py-2 border-b">
                          <div className="flex items-center justify-between">
                            <span className="font-semibold text-sm text-gray-800">{group.retailer_name}</span>
                            <div className="text-xs text-gray-600">
                              <span className="text-red-600 font-semibold">{group.rejections.length}</span> item(s) | 
                              <span className="text-red-600 font-semibold ml-1">₹{group.total_value.toLocaleString()}</span>
                            </div>
                          </div>
                        </div>
                        {/* Rejection Items */}
                        <div className="divide-y">
                          {group.rejections.map(rejection => (
                            <div key={rejection.id} className="px-3 py-2 hover:bg-gray-50 flex items-center justify-between">
                              <div className="flex-1 min-w-0">
                                <div className="flex items-center gap-2 text-sm">
                                  <span className="font-medium truncate">{rejection.product_name}</span>
                                  {rejection.variant_name && (
                                    <span className="text-gray-400 text-xs">({rejection.variant_name})</span>
                                  )}
                                </div>
                                <div className="flex items-center gap-3 mt-1 text-xs">
                                  <span className="text-red-600 font-semibold">
                                    {rejection.quantity} qty
                                  </span>
                                  <span className="text-gray-700 font-medium">
                                    ₹{(rejection.rejection_value || 0).toLocaleString()}
                                  </span>
                                  {rejection.credit_note_number && (
                                    <span className="bg-blue-100 text-blue-700 px-2 py-0.5 rounded text-[10px]">
                                      CN: {rejection.credit_note_number}
                                    </span>
                                  )}
                                </div>
                              </div>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="text-red-600 hover:bg-red-50 hover:text-red-700 ml-2"
                                onClick={() => handleDeleteRejection(rejection.id)}
                                disabled={deletingRejectionId === rejection.id}
                              >
                                {deletingRejectionId === rejection.id ? (
                                  <RefreshCw className="w-4 h-4 animate-spin" />
                                ) : (
                                  <Trash2 className="w-4 h-4" />
                                )}
                              </Button>
                            </div>
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
              <div className="p-3 border-t bg-gray-50 flex-shrink-0">
                <div className="text-xs text-gray-500">
                  Total: <span className="font-semibold text-red-600">{todayRejections.length}</span> rejection(s) | 
                  Value: <span className="font-semibold">₹{todayRejections.reduce((sum, r) => sum + (r.rejection_value || 0), 0).toLocaleString()}</span>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* ==================== TODAY'S CLOSINGS MODAL ==================== */}
        {showTodayClosingsModal && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
            <div className="bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[90vh] flex flex-col" data-testid="today-closings-modal">
              <div className="flex items-center justify-between p-4 border-b">
                <div>
                  <h3 className="text-lg font-semibold flex items-center gap-2">
                    <ClipboardList className="w-5 h-5 text-emerald-600" />
                    Today's Closings ({getISTDate()})
                  </h3>
                  <p className="text-xs text-gray-500">
                    {closingsDoneIds.length} of {assignedRetailers.length} assigned retailers have recorded today's closing
                  </p>
                </div>
                <button
                  onClick={() => setShowTodayClosingsModal(false)}
                  className="p-1 hover:bg-gray-100 rounded"
                  data-testid="today-closings-close-btn"
                >
                  <X size={20} />
                </button>
              </div>
              <div className="p-4 overflow-y-auto flex-1">
                {assignedRetailers.length === 0 ? (
                  <p className="text-center text-gray-500 py-8">No retailers assigned</p>
                ) : (
                  <div className="space-y-2">
                    {(() => {
                      const doneSet = new Set(closingsDoneIds);
                      const sorted = [...assignedRetailers].sort((a, b) => {
                        const ad = doneSet.has(a.retailer_id) ? 1 : 0;
                        const bd = doneSet.has(b.retailer_id) ? 1 : 0;
                        if (ad !== bd) return ad - bd; // pending first
                        return (a.retailer_name || '').localeCompare(b.retailer_name || '');
                      });
                      return sorted.map((r) => {
                        const done = doneSet.has(r.retailer_id);
                        return (
                          <div
                            key={r.retailer_id}
                            className={`flex items-center justify-between gap-2 border rounded-lg px-3 py-2 ${
                              done ? 'bg-emerald-50 border-emerald-200' : 'bg-amber-50 border-amber-200'
                            }`}
                            data-testid={`today-closings-row-${r.retailer_id}`}
                          >
                            <div className="min-w-0 flex-1">
                              <div className="text-sm font-medium text-gray-800 truncate">
                                {r.retailer_name || r.company_name || 'Retailer'}
                              </div>
                              <div className="text-[11px] mt-0.5">
                                {done ? (
                                  <span className="inline-flex items-center gap-1 text-emerald-700 font-semibold">
                                    <Check size={12} /> Closing recorded
                                  </span>
                                ) : (
                                  <span className="inline-flex items-center gap-1 text-amber-700 font-semibold">
                                    <Clock size={12} /> Pending
                                  </span>
                                )}
                              </div>
                            </div>
                            <Button
                              size="sm"
                              variant={done ? 'outline' : 'default'}
                              className={
                                done
                                  ? 'border-emerald-300 text-emerald-700 hover:bg-emerald-50'
                                  : 'bg-emerald-600 hover:bg-emerald-700 text-white'
                              }
                              onClick={() => {
                                setShowTodayClosingsModal(false);
                                handleViewRetailer(r.retailer_id, 'closing');
                              }}
                              data-testid={`today-closings-open-${r.retailer_id}`}
                            >
                              <ClipboardList className="w-4 h-4 mr-1" />
                              {done ? 'View / Edit' : 'Record Now'}
                            </Button>
                          </div>
                        );
                      });
                    })()}
                  </div>
                )}
              </div>
              <div className="p-3 border-t bg-gray-50 flex-shrink-0 flex items-center justify-between">
                <div className="text-xs text-gray-500">
                  <span className="font-semibold text-emerald-700">{closingsDoneIds.length}</span> done /
                  <span className="font-semibold text-amber-700 ml-1">
                    {Math.max(assignedRetailers.length - closingsDoneIds.length, 0)}
                  </span>{' '}
                  pending
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={fetchPortfolioData}
                  data-testid="today-closings-refresh-btn"
                >
                  <RefreshCw className="w-4 h-4 mr-1" />
                  Refresh
                </Button>
              </div>
            </div>
          </div>
        )}

        {/* ==================== RECORD REJECTION MODAL (Wizard) ==================== */}
        {showRejectionModal && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-2 sm:p-4">
            <div className="bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[90vh] flex flex-col">
              {/* Header */}
              <div className="flex items-center justify-between p-3 sm:p-4 border-b flex-shrink-0">
                <div className="flex items-center gap-2">
                  {recordRejectionStep > 1 && (
                    <button
                      onClick={() => {
                        if (recordRejectionStep === 3) {
                          setRecordRejectionProduct(null);
                          setRecordRejectionEditingDraftKey(null);
                          setRecordRejectionStep(2);
                        } else if (recordRejectionStep === 2) {
                          if (recordRejectionDrafts.length > 0) {
                            if (!window.confirm('Drafts will be discarded if you switch retailer. Continue?')) return;
                            setRecordRejectionDrafts([]);
                          }
                          setRecordRejectionProduct(null);
                          setRecordRejectionRetailer(null);
                          setRetailerDispatchesForRejection([]);
                          setRetailerRejectionsForRejection([]);
                          setRecordRejectionStep(1);
                        }
                      }}
                      className="p-1 hover:bg-gray-100 rounded text-gray-500"
                    >
                      <ChevronLeft size={20} />
                    </button>
                  )}
                  <div>
                    <h3 className="text-base sm:text-lg font-semibold">Record Rejection</h3>
                    <p className="text-xs text-gray-500">
                      {recordRejectionStep === 1 && 'Step 1: Select Retailer'}
                      {recordRejectionStep === 2 && `${recordRejectionRetailer?.name} › Select Product`}
                      {recordRejectionStep === 3 && `${recordRejectionRetailer?.name} › ${recordRejectionProduct?.product_name}${recordRejectionProduct?.variant_name ? ' (' + recordRejectionProduct.variant_name + ')' : ''}`}
                    </p>
                  </div>
                </div>
                <button onClick={() => { setShowRejectionModal(false); resetRecordRejectionWizard(); }} className="p-1 hover:bg-gray-100 rounded">
                  <X size={20} />
                </button>
              </div>

              {/* Body */}
              <div className="p-3 sm:p-4 overflow-y-auto flex-1">
                {/* Step 1: Retailer Picker (ONLY assigned retailers) */}
                {recordRejectionStep === 1 && (
                  <div>
                    <input
                      type="text"
                      placeholder="Search retailer..."
                      value={recordRejectionRetailerSearch}
                      onChange={(e) => setRecordRejectionRetailerSearch(e.target.value)}
                      className="w-full px-3 py-2 mb-3 border border-gray-200 rounded-md text-sm focus:outline-none focus:ring-2 focus:ring-red-300"
                    />
                    {assignedRetailersDetails.length === 0 ? (
                      <div className="text-center py-8 text-gray-400">No retailers assigned to you</div>
                    ) : (
                      <div className="max-h-80 overflow-y-auto border rounded">
                        {assignedRetailersDetails
                          .filter(r => !recordRejectionRetailerSearch || (r.company_name || r.name || '').toLowerCase().includes(recordRejectionRetailerSearch.toLowerCase()))
                          .map(r => (
                            <div
                              key={r.id}
                              onClick={async () => {
                                setRecordRejectionRetailer({ id: r.id, name: r.company_name || r.name });
                                setRecordRejectionRetailerSearch('');
                                await fetchRetailerDataForRejection(r.id);
                                setRecordRejectionStep(2);
                              }}
                              className="p-3 hover:bg-red-50 cursor-pointer border-b last:border-b-0 text-sm"
                            >
                              {r.company_name || r.name}
                            </div>
                          ))
                        }
                        {assignedRetailersDetails.filter(r => !recordRejectionRetailerSearch || (r.company_name || r.name || '').toLowerCase().includes(recordRejectionRetailerSearch.toLowerCase())).length === 0 && (
                          <div className="p-4 text-center text-gray-400 text-sm">No retailer matches.</div>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {/* Step 2: Product Picker */}
                {recordRejectionStep === 2 && (
                  <div>
                    {/* Drafts Panel */}
                    {recordRejectionDrafts.length > 0 && (
                      <div className="mb-3 border rounded bg-green-50 p-2">
                        <div className="flex items-center justify-between mb-2">
                          <span className="text-xs font-semibold text-green-700">
                            Drafts ({recordRejectionDrafts.length} product{recordRejectionDrafts.length > 1 ? 's' : ''}, {recordRejectionDrafts.reduce((s, d) => s + d.entries.length, 0)} entries)
                          </span>
                        </div>
                        <table className="w-full text-xs">
                          <thead>
                            <tr className="text-left text-gray-600">
                              <th className="p-1">Product</th>
                              <th className="p-1">Variant</th>
                              <th className="p-1 text-center"># Entries</th>
                              <th className="p-1 text-center">Total Qty</th>
                              <th className="p-1 text-center">Actions</th>
                            </tr>
                          </thead>
                          <tbody>
                            {recordRejectionDrafts.map(draft => (
                              <tr key={draft.key} className="border-t">
                                <td className="p-1">{draft.product_name}</td>
                                <td className="p-1 text-gray-500">{draft.variant_name || '—'}</td>
                                <td className="p-1 text-center">{draft.entries.length}</td>
                                <td className="p-1 text-center">{draft.entries.reduce((s, e) => s + e.quantity, 0)}</td>
                                <td className="p-1 text-center">
                                  <button onClick={() => handleEditDraft(draft.key)} className="text-blue-600 hover:underline mr-2" title="Edit">
                                    <Pencil size={13} />
                                  </button>
                                  <button onClick={() => handleDeleteDraft(draft.key)} className="text-red-600 hover:underline" title="Delete">
                                    <Trash2 size={13} />
                                  </button>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}

                    <input
                      type="text"
                      placeholder="Search product dispatched to this retailer in last 30 days..."
                      value={recordRejectionProductSearch}
                      onChange={(e) => setRecordRejectionProductSearch(e.target.value)}
                      className="w-full px-3 py-2 mb-3 border border-gray-200 rounded-md text-sm focus:outline-none focus:ring-2 focus:ring-red-300"
                    />
                    <p className="text-xs text-gray-400 mb-2">Showing products supplied in the last 30 days.</p>
                    {recordRejectionProductOptions.length === 0 ? (
                      <div className="text-center py-8 text-gray-400">No products dispatched to this retailer in the last 30 days.</div>
                    ) : (
                      <div className="max-h-60 overflow-y-auto border rounded">
                        {recordRejectionProductOptions
                          .filter(p => !recordRejectionProductSearch || (p.product_name || '').toLowerCase().includes(recordRejectionProductSearch.toLowerCase()))
                          .map((p, idx) => (
                            <div
                              key={idx}
                              onClick={async () => {
                                setRecordRejectionProduct(p);
                                setRecordRejectionProductSearch('');
                                // Fetch rejection history for this product (same as Admin Panel)
                                await fetchRejectionHistoryForProduct(
                                  recordRejectionRetailer.id,
                                  p.product_id,
                                  p.variant_id
                                );
                                setRecordRejectionStep(3);
                              }}
                              className="p-3 hover:bg-red-50 cursor-pointer border-b last:border-b-0 text-sm flex justify-between"
                            >
                              <span>{p.product_name}</span>
                              {p.variant_name && <span className="text-gray-400">{p.variant_name}</span>}
                            </div>
                          ))
                        }
                        {recordRejectionProductOptions.filter(p => !recordRejectionProductSearch || (p.product_name || '').toLowerCase().includes(recordRejectionProductSearch.toLowerCase())).length === 0 && (
                          <div className="p-4 text-center text-gray-400 text-sm">No products match your search.</div>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {/* Step 3: Date Selection */}
                {recordRejectionStep === 3 && (
                  <div>
                    {recordRejectionDateRows.length === 0 ? (
                      <div className="text-center py-8 text-gray-400">No available dates for rejection (all dispatched quantity already rejected)</div>
                    ) : (
                      <div className="border rounded overflow-x-auto">
                        <table className="w-full text-sm min-w-[650px]">
                          <thead className="bg-gray-50">
                            <tr>
                              <th className="p-2 text-left w-8">
                                <input
                                  type="checkbox"
                                  checked={recordRejectionDateRows.every(r => r.selected)}
                                  onChange={(e) => {
                                    setRecordRejectionDateRows(prev => prev.map(r => ({ ...r, selected: e.target.checked })));
                                  }}
                                />
                              </th>
                              <th className="p-2 text-left">Date</th>
                              <th className="p-2 text-center">Supplied</th>
                              <th className="p-2 text-center">Existing Rej.</th>
                              <th className="p-2 text-center">New Qty</th>
                              <th className="p-2 text-left min-w-[100px]">Reason</th>
                              <th className="p-2 text-left min-w-[80px]">Remarks</th>
                            </tr>
                          </thead>
                          <tbody>
                            {recordRejectionDateRows.map((row, idx) => {
                              const maxAllowed = (row.supplied_qty || 0) - (row.total_previous_qty || 0);
                              return (
                              <tr key={row.date} className={`border-t ${row.selected ? 'bg-red-50' : 'hover:bg-gray-50'}`}>
                                <td className="p-2">
                                  <input
                                    type="checkbox"
                                    checked={row.selected}
                                    onChange={(e) => {
                                      setRecordRejectionDateRows(prev => {
                                        const updated = [...prev];
                                        updated[idx] = { 
                                          ...updated[idx], 
                                          selected: e.target.checked,
                                          rejection_qty: e.target.checked ? updated[idx].rejection_qty : 0,
                                          reason: e.target.checked ? updated[idx].reason : ''
                                        };
                                        return updated;
                                      });
                                    }}
                                  />
                                </td>
                                <td className="p-2 whitespace-nowrap text-sm">
                                  {new Date(row.date).toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: '2-digit' })}
                                </td>
                                <td className="p-2 text-center text-gray-600">{row.supplied_qty}</td>
                                <td className="p-2 text-center">
                                  {(row.total_previous_qty || 0) > 0 ? (
                                    <div className="relative group inline-block">
                                      <span className="font-medium text-red-600 cursor-help">{row.total_previous_qty}</span>
                                      <div className="absolute z-20 hidden group-hover:block bg-white border shadow-lg p-2 rounded text-xs w-48 left-0 top-full mt-1">
                                        <div className="font-medium text-gray-700 mb-1">Previous Rejections:</div>
                                        {(row.previous_rejections || []).map((pr, prIdx) => (
                                          <div key={prIdx} className="text-gray-600 py-0.5 border-b last:border-0">
                                            {pr.quantity} - {pr.reason || 'No reason'}
                                            {pr.created_at && (
                                              <div className="text-[10px] text-gray-400">
                                                {new Date(pr.created_at).toLocaleDateString('en-IN', { day: '2-digit', month: 'short' })}
                                              </div>
                                            )}
                                          </div>
                                        ))}
                                        {(!row.previous_rejections || row.previous_rejections.length === 0) && (
                                          <div className="text-gray-400 text-xs">Details loading...</div>
                                        )}
                                      </div>
                                    </div>
                                  ) : (
                                    <span className="text-gray-400">—</span>
                                  )}
                                </td>
                                <td className="p-2 text-center">
                                  <Input
                                    type="number"
                                    min="0"
                                    max={maxAllowed}
                                    value={row.rejection_qty || ''}
                                    onChange={(e) => {
                                      const val = Math.min(parseFloat(e.target.value) || 0, maxAllowed);
                                      setRecordRejectionDateRows(prev => {
                                        const updated = [...prev];
                                        updated[idx] = { ...updated[idx], rejection_qty: val, selected: val > 0 ? true : updated[idx].selected };
                                        return updated;
                                      });
                                    }}
                                    disabled={!row.selected}
                                    className="w-16 h-7 text-center text-sm disabled:bg-gray-100"
                                  />
                                </td>
                                <td className="p-2">
                                  <select
                                    value={row.reason || ''}
                                    onChange={(e) => {
                                      setRecordRejectionDateRows(prev => {
                                        const updated = [...prev];
                                        updated[idx] = { ...updated[idx], reason: e.target.value };
                                        return updated;
                                      });
                                    }}
                                    disabled={!row.selected}
                                    className="w-full min-w-[90px] h-7 px-1 rounded border text-sm disabled:bg-gray-100"
                                  >
                                    <option value="">Select</option>
                                    <option value="Rotten">Rotten</option>
                                    <option value="Damaged">Damaged</option>
                                    <option value="Quality Issue">Quality Issue</option>
                                    <option value="Expired">Expired</option>
                                    <option value="Other">Other</option>
                                  </select>
                                </td>
                                <td className="p-2">
                                  <input
                                    type="text"
                                    value={row.remarks || ''}
                                    onChange={(e) => {
                                      setRecordRejectionDateRows(prev => {
                                        const updated = [...prev];
                                        updated[idx] = { ...updated[idx], remarks: e.target.value };
                                        return updated;
                                      });
                                    }}
                                    disabled={!row.selected}
                                    placeholder="Optional"
                                    className="w-full min-w-[70px] h-7 px-2 rounded border text-sm disabled:bg-gray-100"
                                  />
                                </td>
                              </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </div>
                )}
              </div>

              {/* Footer */}
              {(recordRejectionStep === 3 || (recordRejectionStep === 2 && recordRejectionDrafts.length > 0)) && (
                <div className="p-3 sm:p-4 border-t flex justify-between items-center">
                  {recordRejectionStep === 3 && (
                    <Button variant="outline" onClick={handleAddToDraft}>
                      <Plus size={16} className="mr-1" /> Add to Draft
                    </Button>
                  )}
                  {recordRejectionStep === 2 && recordRejectionDrafts.length > 0 && (
                    <div></div>
                  )}
                  {recordRejectionDrafts.length > 0 && (
                    <Button
                      className="bg-red-600 hover:bg-red-700"
                      onClick={handleSubmitAllDrafts}
                      disabled={recordRejectionSubmitting}
                    >
                      {recordRejectionSubmitting ? 'Submitting...' : `Submit All (${recordRejectionDrafts.reduce((s, d) => s + d.entries.length, 0)} entries)`}
                    </Button>
                  )}
                </div>
              )}
            </div>
          </div>
        )}

        {/* ==================== INDENTS MODAL ==================== */}
        {showIndentsModal && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4" data-testid="indents-modal">
            <div className="bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[90vh] flex flex-col">
              <div className="flex items-center justify-between p-4 border-b">
                <h3 className="text-lg font-semibold flex items-center gap-2">
                  {selectedIndentRetailer ? (
                    <>
                      <button 
                        onClick={() => setSelectedIndentRetailer(null)} 
                        className="p-1 hover:bg-gray-100 rounded mr-1"
                        data-testid="back-to-retailers-btn"
                      >
                        <ChevronLeft size={20} />
                      </button>
                      {selectedIndentRetailer.retailer_name} — Item Details
                    </>
                  ) : (
                    <>
                      {indentsModalMode === 'yesterday' ? "Yesterday's" : indentsModalMode === 'today' ? "Today's" : "Tomorrow's"} Orders — Retailer List
                    </>
                  )}
                </h3>
                <button onClick={() => { setShowIndentsModal(false); setSelectedIndentRetailer(null); }} className="p-1 hover:bg-gray-100 rounded" data-testid="close-indents-modal-btn">
                  <X size={20} />
                </button>
              </div>
              <div className="p-4 overflow-y-auto flex-1">
                {selectedIndentRetailer ? (
                  // Item Details View - Compare Indent vs Dispatch
                  (() => {
                    const retailerId = selectedIndentRetailer.retailer_id;
                    
                    // Get indent items for this retailer
                    // Group by product_id ONLY (ignore variant) to handle cases where
                    // indent has one variant but dispatch has another variant of same product
                    const retailerIndents = indentsForModal.filter(i => i.retailer_id === retailerId);
                    const indentItemsMap = new Map();
                    retailerIndents.forEach(indent => {
                      (indent.items || []).forEach(item => {
                        const key = item.product_id; // Group by product_id only, ignore variant
                        if (indentItemsMap.has(key)) {
                          indentItemsMap.get(key).ordered_qty += (item.quantity || item.indent_qty || 0);
                        } else {
                          indentItemsMap.set(key, {
                            product_id: item.product_id,
                            product_name: item.product_name || item.name || 'Unknown',
                            ordered_qty: item.quantity || item.indent_qty || 0,
                            dispatched_qty: 0
                          });
                        }
                      });
                    });
                    
                    // Get dispatch items for this retailer on same date
                    const retailerDispatches = dispatchesForModal.filter(d => d.retailer_id === retailerId);
                    retailerDispatches.forEach(dispatch => {
                      (dispatch.items || []).forEach(item => {
                        const key = item.product_id; // Group by product_id only, ignore variant
                        if (indentItemsMap.has(key)) {
                          indentItemsMap.get(key).dispatched_qty += (item.supplied_qty || item.quantity || 0);
                        } else {
                          // Item was dispatched but not in indent (extra item dispatched)
                          indentItemsMap.set(key, {
                            product_id: item.product_id,
                            product_name: item.product_name || item.name || 'Unknown',
                            ordered_qty: 0,
                            dispatched_qty: item.supplied_qty || item.quantity || 0
                          });
                        }
                      });
                    });
                    
                    const itemsList = Array.from(indentItemsMap.values());
                    
                    if (itemsList.length === 0) {
                      return <p className="text-center text-gray-500 py-8">No items found</p>;
                    }
                    
                    const totalOrdered = itemsList.reduce((s, i) => s + i.ordered_qty, 0);
                    const totalDispatched = itemsList.reduce((s, i) => s + i.dispatched_qty, 0);
                    const totalPending = totalOrdered - totalDispatched;
                    
                    return (
                      <div>
                        {/* Summary Header */}
                        <div className="grid grid-cols-3 gap-3 mb-4 text-center">
                          <div className="bg-blue-50 rounded-lg p-2">
                            <p className="text-xs text-blue-600">Ordered</p>
                            <p className="text-lg font-bold text-blue-700">{totalOrdered}</p>
                          </div>
                          <div className="bg-green-50 rounded-lg p-2">
                            <p className="text-xs text-green-600">Dispatched</p>
                            <p className="text-lg font-bold text-green-700">{totalDispatched}</p>
                          </div>
                          <div className={`${totalPending > 0 ? 'bg-red-50' : 'bg-gray-50'} rounded-lg p-2`}>
                            <p className={`text-xs ${totalPending > 0 ? 'text-red-600' : 'text-gray-600'}`}>Pending</p>
                            <p className={`text-lg font-bold ${totalPending > 0 ? 'text-red-700' : 'text-gray-700'}`}>{totalPending}</p>
                          </div>
                        </div>
                        
                        {/* Items Table */}
                        <table className="w-full text-sm">
                          <thead className="bg-gray-50">
                            <tr className="text-left text-gray-600 border-b">
                              <th className="py-2 px-2 w-12">S.No</th>
                              <th className="py-2 px-2">Product</th>
                              <th className="py-2 px-2 text-center w-20">Ordered</th>
                              <th className="py-2 px-2 text-center w-20">Dispatched</th>
                              <th className="py-2 px-2 text-center w-20">Pending</th>
                            </tr>
                          </thead>
                          <tbody>
                            {itemsList.map((item, idx) => {
                              const pending = item.ordered_qty - item.dispatched_qty;
                              return (
                                <tr key={item.product_id} className="border-b hover:bg-gray-50">
                                  <td className="py-2 px-2 text-gray-500">{idx + 1}</td>
                                  <td className="py-2 px-2">
                                    <div className="font-medium">{item.product_name}</div>
                                  </td>
                                  <td className="py-2 px-2 text-center text-blue-600 font-semibold">{item.ordered_qty}</td>
                                  <td className="py-2 px-2 text-center text-green-600 font-semibold">{item.dispatched_qty}</td>
                                  <td className={`py-2 px-2 text-center font-semibold ${pending > 0 ? 'text-red-600' : 'text-gray-400'}`}>
                                    {pending > 0 ? pending : '-'}
                                  </td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    );
                  })()
                ) : (
                  // Retailer List View
                  (() => {
                    // Source priority (higher wins when a retailer has multiple indents
                    // for the same date): retailer > field_team_self > field_team_other > auto.
                    const SOURCE_PRIORITY = { retailer: 3, field_team_self: 2, field_team_other: 1, auto: 0 };
                    const currentUserId = currentUser?.id || currentUser?.user_id;
                    const resolveSource = (indent) => {
                      if (indent.created_by_retailer || indent.created_by_role === 'retailer') {
                        return { kind: 'retailer', label: 'Generated by Retailer' };
                      }
                      if (indent.created_by_field_team || indent.created_by_role === 'field_team') {
                        const ftId = indent.field_team_id || indent.created_by;
                        if (ftId && currentUserId && ftId === currentUserId) {
                          return { kind: 'field_team_self', label: `Generated by ${currentUser?.name || 'You'}` };
                        }
                        return { kind: 'field_team_other', label: 'Generated by Field Team' };
                      }
                      // is_auto_generated=true OR legacy docs with none of the above flags
                      return { kind: 'auto', label: 'Auto Generated' };
                    };
                    const sourceBadgeClass = (kind) => {
                      switch (kind) {
                        case 'retailer':          return 'bg-cyan-50 text-cyan-700 border border-cyan-200';
                        case 'field_team_self':   return 'bg-indigo-50 text-indigo-700 border border-indigo-200';
                        case 'field_team_other':  return 'bg-purple-50 text-purple-700 border border-purple-200';
                        default:                  return 'bg-gray-100 text-gray-600 border border-gray-200';
                      }
                    };

                    // Aggregate indents by retailer
                    const retailerMap = new Map();
                    indentsForModal.forEach(indent => {
                      const rid = indent.retailer_id;
                      const retailer = assignedRetailers.find(r => r.retailer_id === rid);
                      const retailerName = retailer?.retailer_name || indent.retailer_name || 'Unknown Retailer';
                      const qty = (indent.items || []).reduce((s, i) => s + (i.quantity || i.indent_qty || 0), 0);
                      const source = resolveSource(indent);

                      // Extract this indent's latest activity (modification if any, else creation)
                      const modAt = indent.last_modified_at;
                      const createdAt = indent.created_at;
                      const activityTs = modAt || createdAt;
                      const activityInfo = {
                        ts: activityTs,
                        was_modified: !!modAt,
                        modifier_role: indent.last_modified_by_role,
                        modifier_role_label: indent.last_modified_by_role_label,
                        modifier_name: indent.last_modified_by_name,
                      };

                      if (retailerMap.has(rid)) {
                        const cur = retailerMap.get(rid);
                        cur.qty += qty;
                        // Keep the highest-priority source across a retailer's indents
                        if (SOURCE_PRIORITY[source.kind] > SOURCE_PRIORITY[cur.source.kind]) {
                          cur.source = source;
                        }
                        // Keep the MOST RECENT activity across a retailer's indents so field team
                        // sees who last touched any of this retailer's orders.
                        if (activityInfo.ts && (!cur.activity.ts || new Date(activityInfo.ts) > new Date(cur.activity.ts))) {
                          cur.activity = activityInfo;
                        }
                      } else {
                        retailerMap.set(rid, {
                          retailer_id: rid,
                          retailer_name: retailerName,
                          qty: qty,
                          source,
                          activity: activityInfo,
                        });
                      }
                    });

                    // Sort by qty DESC so retailers with the biggest orders surface first.
                    const retailerList = Array.from(retailerMap.values())
                      .sort((a, b) => (b.qty || 0) - (a.qty || 0));

                    if (retailerList.length === 0) {
                      return <p className="text-center text-gray-500 py-8">No orders for {indentsModalMode === 'yesterday' ? 'yesterday' : indentsModalMode === 'today' ? 'today' : 'tomorrow'}</p>;
                    }
                    
                    return (
                      <table className="w-full">
                        <thead>
                          <tr className="text-left text-gray-600 border-b">
                            <th className="py-2 px-2 w-16">S No</th>
                            <th className="py-2 px-2">Retailer Name</th>
                            <th className="py-2 px-2 text-right">Order Qty</th>
                          </tr>
                        </thead>
                        <tbody>
                          {retailerList.map((r, idx) => (
                            <tr 
                              key={r.retailer_id} 
                              className="border-b hover:bg-blue-50 cursor-pointer transition-colors"
                              onClick={() => setSelectedIndentRetailer(r)}
                              data-testid={`retailer-row-${r.retailer_id}`}
                            >
                              <td className="py-3 px-2 text-gray-500">{idx + 1}</td>
                              <td className="py-3 px-2">
                                <div className="font-medium text-blue-700 hover:text-blue-900">{r.retailer_name} →</div>
                                <span
                                  className={`inline-block mt-1 text-[10px] font-medium px-2 py-0.5 rounded-full ${sourceBadgeClass(r.source.kind)}`}
                                  data-testid={`retailer-source-badge-${r.retailer_id}`}
                                >
                                  {r.source.label}
                                </span>
                                {/* Modification marker - mirrors admin panel: shows who
                                    last touched this retailer's order and when. Falls back
                                    to created_at when never modified. */}
                                {r.activity?.ts && (() => {
                                  const roleMap = { admin: 'Admin', staff: 'Staff', field_team: 'Field Team', retailer: 'Retailer' };
                                  const label = r.activity.modifier_role_label
                                    || (r.activity.modifier_role ? (roleMap[r.activity.modifier_role] || r.activity.modifier_role) : null);
                                  const name = r.activity.modifier_name;
                                  const prefix = r.activity.was_modified
                                    ? `Modified by ${label || 'Unknown'}${name ? ` (${name})` : ''}`
                                    : 'Created';
                                  let formatted = r.activity.ts;
                                  try {
                                    formatted = new Date(r.activity.ts).toLocaleString('en-IN', {
                                      day: '2-digit', month: 'short', year: '2-digit',
                                      hour: '2-digit', minute: '2-digit', hour12: true,
                                      timeZone: 'Asia/Kolkata'
                                    });
                                  } catch (e) { /* keep raw ts */ }
                                  return (
                                    <div
                                      className="mt-1 text-[10px] text-gray-500 font-normal"
                                      data-testid={`retailer-modified-marker-${r.retailer_id}`}
                                      title={`${prefix} • ${formatted}`}
                                    >
                                      <span className="italic">{prefix}</span>
                                      <span className="mx-1">•</span>
                                      <span>{formatted}</span>
                                    </div>
                                  );
                                })()}
                              </td>
                              <td className="py-3 px-2 text-right align-top">{r.qty || '-'}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    );
                  })()
                )}
              </div>
            </div>
          </div>
        )}

        {/* Lifecycle-category modal (New / Dormant / Live / Onboarded-not-Live / Churned)
            Opened from any of the 6 retailer breakdown cards. Field team sees a
            flat list filtered to their assigned retailers. Row design is kept
            compact so more shops fit on screen (user ask, Nov 2026). */}
        <Dialog open={showCategoryModal} onOpenChange={setShowCategoryModal}>
          <DialogContent className="w-[96vw] max-w-[96vw] sm:max-w-lg max-h-[85vh] overflow-hidden flex flex-col p-3 sm:p-4">
            <DialogHeader className="pb-2">
              {(() => {
                const cat = LIFECYCLE_CATEGORIES.find(c => c.key === categoryModalKey);
                const Icon = cat ? (LIFECYCLE_ICON_MAP[cat.icon] || UserPlus) : UserPlus;
                const list = cat ? (groupedRetailersByCategory.get(cat.key) || []).concat() : [];
                // When open from the card we show ALL assigned retailers in this
                // bucket, not just the search-filtered ones. Pull straight from
                // assignedRetailers so the modal count matches the card.
                const fullList = cat
                  ? assignedRetailers.filter(r => (r.bucket || 'onboarded_not_live') === cat.key)
                  : list;
                return (
                  <>
                    <DialogTitle className={`flex items-center gap-2 text-base ${cat?.text || 'text-gray-700'}`}>
                      <Icon size={16} />
                      {cat ? cat.shortLabel : 'Retailers'} ({fullList.length})
                    </DialogTitle>
                    {cat && <p className="text-[11px] text-gray-500 mt-0.5">{cat.help}</p>}
                  </>
                );
              })()}
            </DialogHeader>
            {(() => {
              const cat = LIFECYCLE_CATEGORIES.find(c => c.key === categoryModalKey);
              const fullList = cat
                ? assignedRetailers.filter(r => (r.bucket || 'onboarded_not_live') === cat.key)
                : [];
              if (fullList.length === 0) {
                return <p className="text-center text-gray-400 py-10 text-sm">No retailers in this category.</p>;
              }
              if (categoryModalLoading) {
                return (
                  <div className="flex items-center justify-center py-10">
                    <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-indigo-600"></div>
                  </div>
                );
              }

              // Compute tomorrow in IST so the "next day" bucket matches the
              // header card (Tomorrow (29 Nov) etc). Server returns indent
              // dates as YYYY-MM-DD strings, so we compare strings.
              const nowIst = new Date(new Date().toLocaleString('en-US', { timeZone: 'Asia/Kolkata' }));
              const tomorrowIst = new Date(nowIst);
              tomorrowIst.setDate(tomorrowIst.getDate() + 1);
              const tomorrowIso = tomorrowIst.toISOString().slice(0, 10);

              // Attach enriched data and split into two groups.
              const enriched = fullList.map(r => ({
                ...r,
                extra: categoryModalExtras[r.retailer_id] || null,
              }));
              const withIndent = enriched.filter(r => r.extra?.next_order_date === tomorrowIso);
              const withoutIndent = enriched.filter(r => r.extra?.next_order_date !== tomorrowIso);

              const renderRow = (r) => (
                <button
                  key={r.retailer_id}
                  onClick={() => {
                    setShowCategoryModal(false);
                    handleViewRetailer(r.retailer_id);
                  }}
                  className="w-full flex items-center justify-between px-2.5 py-1.5 hover:bg-gray-50 text-left"
                  data-testid={`ft-category-modal-row-${r.retailer_id}`}
                >
                  <div className="min-w-0 pr-2 flex-1">
                    <p className="font-medium text-[13px] text-gray-800 truncate leading-tight">
                      {r.retailer_name}
                    </p>
                    {r.extra?.next_order_created_by && r.extra?.next_order_date && (
                      <p className="text-[10px] text-gray-500 leading-tight truncate">
                        Created By: <span className="text-gray-700 font-medium">{r.extra.next_order_created_by}</span>
                        {r.extra.next_order_date !== tomorrowIso && (
                          <>
                            {' · '}
                            <span className="text-gray-500">For</span>{' '}
                            <span className="text-gray-700">
                              {new Date(r.extra.next_order_date).toLocaleDateString('en-IN', { day: '2-digit', month: 'short' })}
                            </span>
                          </>
                        )}
                      </p>
                    )}
                  </div>
                  <div className="text-right ml-2 flex-shrink-0 leading-tight">
                    <p className="text-[11px] text-green-700 font-semibold">{formatCurrency(r.payable_now_amount || 0)}</p>
                  </div>
                </button>
              );

              // Shared section header: coloured strip with count — compact.
              const SectionHeader = ({ bg, color, label, count }) => (
                <div
                  className={`sticky top-0 z-10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wide ${bg} ${color}`}
                >
                  {label} ({count})
                </div>
              );

              return (
                <div className="overflow-y-auto flex-1">
                  <SectionHeader
                    bg="bg-emerald-50"
                    color="text-emerald-700"
                    label="With indent for tomorrow"
                    count={withIndent.length}
                  />
                  {withIndent.length === 0 ? (
                    <p className="text-center text-gray-400 py-2 text-[11px] italic">None yet.</p>
                  ) : (
                    <div className="divide-y">{withIndent.map(renderRow)}</div>
                  )}

                  <SectionHeader
                    bg="bg-amber-50"
                    color="text-amber-700"
                    label="Without indent for tomorrow"
                    count={withoutIndent.length}
                  />
                  {withoutIndent.length === 0 ? (
                    <p className="text-center text-gray-400 py-2 text-[11px] italic">All caught up.</p>
                  ) : (
                    <div className="divide-y">{withoutIndent.map(renderRow)}</div>
                  )}
                </div>
              );
            })()}
          </DialogContent>
        </Dialog>

        {/* Pending to Go Live Modal */}
        <Dialog open={showPendingToGoLiveModal} onOpenChange={setShowPendingToGoLiveModal}>
          <DialogContent className="w-[96vw] max-w-[96vw] sm:max-w-lg max-h-[85vh] overflow-hidden flex flex-col p-3 sm:p-6">
            <DialogHeader>
              <DialogTitle className="flex items-center gap-2 text-orange-700">
                <Clock size={20} />
                Pending to Go Live ({pendingToGoLiveRetailers.length})
              </DialogTitle>
            </DialogHeader>
            <p className="text-sm text-gray-500 mb-3">
              Your assigned retailers who have not received their first invoice yet.
            </p>
            {loadingPendingRetailers ? (
              <div className="flex items-center justify-center py-8">
                <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-orange-600"></div>
              </div>
            ) : pendingToGoLiveRetailers.length === 0 ? (
              <div className="text-center py-8 text-gray-500">
                <Activity size={48} className="mx-auto mb-2 text-green-500" />
                <p>All your retailers are live!</p>
              </div>
            ) : (
              <div className="overflow-y-auto flex-1">
                <table className="w-full text-sm">
                  <thead className="bg-orange-50 sticky top-0">
                    <tr>
                      <th className="p-2 text-left text-orange-700 font-medium">#</th>
                      <th className="p-2 text-left text-orange-700 font-medium">Shop Name</th>
                      <th className="p-2 text-left text-orange-700 font-medium">Contact</th>
                      <th className="p-2 text-left text-orange-700 font-medium">Onboarded</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pendingToGoLiveRetailers.map((retailer, idx) => (
                      <tr 
                        key={retailer.id} 
                        className="border-b hover:bg-orange-50 cursor-pointer"
                        onClick={() => {
                          setShowPendingToGoLiveModal(false);
                          handleViewRetailer(retailer.id);
                        }}
                      >
                        <td className="p-2 text-gray-500">{idx + 1}</td>
                        <td className="p-2">
                          <div className="font-medium">{retailer.company_name || retailer.name}</div>
                          <div className="text-xs text-gray-500">{retailer.city || '-'}</div>
                        </td>
                        <td className="p-2 text-gray-600">{retailer.contact || '-'}</td>
                        <td className="p-2 text-gray-600 text-xs">
                          {retailer.created_at 
                            ? new Date(retailer.created_at).toLocaleDateString('en-IN', {day: '2-digit', month: 'short', year: 'numeric'})
                            : '-'
                          }
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </DialogContent>
        </Dialog>

        {/* ==================== ZERO INDENTS YESTERDAY MODAL ==================== */}
        <Dialog open={showZeroOrdersModal} onOpenChange={setShowZeroOrdersModal}>
          <DialogContent className="w-[96vw] max-w-[96vw] sm:max-w-xl max-h-[85vh] overflow-hidden flex flex-col p-3 sm:p-6">
            <DialogHeader>
              <DialogTitle className="flex items-center gap-2 text-red-700">
                <AlertTriangle size={20} />
                0 Indents Yesterday ({zeroOrdersRetailers.length})
              </DialogTitle>
            </DialogHeader>
            <p className="text-sm text-gray-500 mb-3">
              Your assigned retailers who did not place any indent on {zeroOrdersDate ? new Date(zeroOrdersDate + 'T00:00:00').toLocaleDateString('en-IN', {day: '2-digit', month: 'short', year: 'numeric'}) : 'yesterday'}.
            </p>
            
            {loadingZeroOrders ? (
              <div className="flex items-center justify-center py-8">
                <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-red-600"></div>
              </div>
            ) : zeroOrdersRetailers.length === 0 ? (
              <div className="text-center py-8 text-gray-500">
                <Activity size={48} className="mx-auto mb-2 text-green-500" />
                <p>All your retailers placed indents yesterday!</p>
              </div>
            ) : (
              <div className="overflow-y-auto flex-1">
                <table className="w-full text-sm">
                  <thead className="bg-red-50 sticky top-0">
                    <tr>
                      <th className="p-2 text-left text-red-700 font-medium">S.No</th>
                      <th className="p-2 text-left text-red-700 font-medium">Retailer Name</th>
                      <th className="p-2 text-left text-red-700 font-medium">Area</th>
                    </tr>
                  </thead>
                  <tbody>
                    {zeroOrdersRetailers.map((retailer, idx) => (
                      <tr 
                        key={retailer.id} 
                        className="border-b hover:bg-red-50 cursor-pointer"
                        onClick={() => {
                          setShowZeroOrdersModal(false);
                          handleViewRetailer(retailer.id);
                        }}
                      >
                        <td className="p-2 text-gray-500">{idx + 1}</td>
                        <td className="p-2 font-medium">{retailer.name || '-'}</td>
                        <td className="p-2 text-gray-600">{retailer.area || '-'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </DialogContent>
        </Dialog>

        {/* ==================== AUTO INDENT MODAL (2-step: Date -> Review) ==================== */}
        <Dialog open={showAutoIndentModal} onOpenChange={setShowAutoIndentModal}>
          <DialogContent className={autoIndentStep === 'review'
            ? "w-[96vw] max-w-[96vw] sm:max-w-3xl max-h-[90vh] flex flex-col p-3 sm:p-6"
            : "w-[96vw] max-w-[96vw] sm:max-w-md p-4 sm:p-6"}>
            <DialogHeader className="flex-shrink-0">
              <DialogTitle className="flex items-center gap-2 text-orange-700">
                <Zap size={20} />
                {autoIndentStep === 'review'
                  ? `Review AI-Suggested Order · ${autoIndentRetailer?.retailer_name || ''}`
                  : 'Create Order for Retailer'}
              </DialogTitle>
            </DialogHeader>

            {autoIndentRetailer && autoIndentStep === 'date' && (
              <div className="space-y-4">
                <div className="bg-gray-50 p-3 rounded-lg">
                  <p className="text-sm text-gray-600">Retailer</p>
                  <p className="font-semibold text-lg">{autoIndentRetailer.retailer_name}</p>
                </div>

                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Select Date for Indent
                  </label>
                  <Input
                    type="date"
                    value={autoIndentDate}
                    onChange={(e) => setAutoIndentDate(e.target.value)}
                    className="w-full"
                    data-testid="ft-auto-indent-date"
                  />
                </div>

                <div className="bg-blue-50 border border-blue-200 rounded-lg p-3">
                  <div className="flex items-start gap-2">
                    <Calendar className="w-5 h-5 text-blue-600 mt-0.5" />
                    <div>
                      <p className="font-medium text-blue-800">v2 Statistical Model</p>
                      <p className="text-sm text-blue-600 mt-1">
                        Products will be pre-filled with AI-suggested quantities based on
                        historical patterns, seasonality and rejection trends. You can
                        review and edit before creating the indent.
                      </p>
                    </div>
                  </div>
                </div>

                <div className="flex gap-3 pt-2">
                  <Button
                    variant="outline"
                    className="flex-1"
                    onClick={() => { setShowAutoIndentModal(false); setAutoIndentRetailer(null); }}
                    data-testid="ft-auto-indent-cancel"
                  >
                    Cancel
                  </Button>
                  <Button
                    className="flex-1 bg-orange-600 hover:bg-orange-700"
                    onClick={handleLoadSuggestions}
                    disabled={autoIndentLoading || !autoIndentDate}
                    data-testid="ft-auto-indent-load"
                  >
                    {autoIndentLoading ? (
                      <>
                        <div className="animate-spin rounded-full h-4 w-4 border-b-2 border-white mr-2"></div>
                        Loading...
                      </>
                    ) : (
                      <>
                        <Zap className="w-4 h-4 mr-1" />
                        Load Suggestions
                      </>
                    )}
                  </Button>
                </div>
              </div>
            )}

            {autoIndentRetailer && autoIndentStep === 'review' && (
              <>
                {/* Wastage/margin message + meta */}
                <div className="bg-gradient-to-r from-emerald-50 to-teal-50 border border-emerald-200 rounded-lg p-3 flex-shrink-0">
                  <div className="flex items-start gap-2">
                    <Zap className="w-5 h-5 text-emerald-700 mt-0.5 flex-shrink-0" />
                    <div className="flex-1">
                      <p className="text-sm font-semibold text-emerald-900">
                        {autoIndentMeta?.item_count} AI-suggested products for {autoIndentDate}
                        {autoIndentMeta?.filtered_products_summary?.seasonal_picks > 0 && (
                          <span className="ml-2 text-[10px] px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 font-medium">
                            {autoIndentMeta.filtered_products_summary.seasonal_picks} seasonal
                          </span>
                        )}
                      </p>
                      <p className="text-xs text-emerald-800 mt-0.5">
                        💡 Going ahead with suggested qty will reduce wastage and <strong>increase your margin</strong>.
                        You can adjust the quantities below before confirming.
                      </p>
                      <p className="text-[10px] text-emerald-700 mt-1">
                        Model: {autoIndentMeta?.model_used} · Tier: {autoIndentMeta?.tier}
                      </p>
                    </div>
                  </div>
                </div>

                {/* Editable items table */}
                <div className="overflow-y-auto flex-1 border rounded-lg" data-testid="ft-auto-indent-items">
                  <table className="w-full text-sm">
                    <thead className="bg-gray-100 sticky top-0 z-10">
                      <tr>
                        <th className="p-2 text-left">Product</th>
                        <th className="p-2 text-left">Variant</th>
                        <th className="p-2 text-center">Suggested</th>
                        <th className="p-2 text-center">Qty</th>
                        <th className="p-2 text-center">Range</th>
                        <th className="p-2 w-8"></th>
                      </tr>
                    </thead>
                    <tbody>
                      {autoIndentItems.map((it) => {
                        const suggQty = autoIndentSuggestions[it.product_id];
                        const differs = typeof suggQty === 'number' && it.quantity !== suggQty;
                        return (
                          <tr
                            key={it.product_id}
                            className={`border-t ${it.is_seasonal_pick ? 'bg-amber-50/40' : ''}`}
                            data-testid={`ft-item-row-${it.product_id}`}
                          >
                            <td className="p-2 font-medium">
                              {it.product_name}
                              {it.is_seasonal_pick && (
                                <span className="ml-1 text-[10px] px-1 py-0.5 rounded bg-amber-100 text-amber-800">seasonal</span>
                              )}
                            </td>
                            <td className="p-2 text-xs text-gray-600">{it.variant_name || '-'}</td>
                            <td className="p-2 text-center">
                              <button
                                type="button"
                                onClick={() => resetItemToSuggestion(it.product_id)}
                                title="Tap to reset to suggested qty"
                                className={`text-[11px] px-1.5 py-0.5 rounded font-medium ${
                                  differs ? 'bg-amber-100 text-amber-800 hover:bg-amber-200' : 'bg-emerald-100 text-emerald-800'
                                }`}
                                data-testid={`ft-suggested-${it.product_id}`}
                              >
                                {suggQty}
                              </button>
                            </td>
                            <td className="p-2 text-center">
                              <Input
                                type="number"
                                min="0"
                                value={it.quantity}
                                onChange={(e) => updateAutoIndentItemQty(it.product_id, e.target.value)}
                                className={`w-20 h-8 text-center text-sm mx-auto ${differs ? 'border-amber-400' : ''}`}
                                data-testid={`ft-qty-${it.product_id}`}
                              />
                            </td>
                            <td className="p-2 text-center text-[10px] text-gray-500">
                              [{it.forecast_lower?.toFixed?.(1) ?? '-'}, {it.forecast_upper?.toFixed?.(1) ?? '-'}]
                            </td>
                            <td className="p-2 text-center">
                              <button
                                type="button"
                                onClick={() => removeAutoIndentItem(it.product_id)}
                                className="text-gray-400 hover:text-red-600"
                                title="Remove this product"
                                data-testid={`ft-remove-${it.product_id}`}
                              >
                                <X size={14} />
                              </button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                  {autoIndentItems.length === 0 && (
                    <div className="p-6 text-center text-sm text-gray-500">
                      All products removed. Go back or reload suggestions.
                    </div>
                  )}
                </div>

                <div className="flex gap-2 pt-2 flex-shrink-0 border-t bg-white">
                  <Button
                    variant="outline"
                    onClick={() => setAutoIndentStep('date')}
                    disabled={autoIndentLoading}
                    data-testid="ft-review-back"
                  >
                    ← Back
                  </Button>
                  <Button
                    variant="outline"
                    className="flex-1"
                    onClick={() => { setShowAutoIndentModal(false); setAutoIndentRetailer(null); setAutoIndentStep('date'); }}
                    disabled={autoIndentLoading}
                    data-testid="ft-review-cancel"
                  >
                    Cancel
                  </Button>
                  <Button
                    className="flex-1 bg-orange-600 hover:bg-orange-700"
                    onClick={handleConfirmAutoIndent}
                    disabled={autoIndentLoading || autoIndentItems.filter(it => it.quantity > 0).length === 0}
                    data-testid="ft-review-confirm"
                  >
                    {autoIndentLoading ? 'Creating…' : `Confirm & Create (${autoIndentItems.filter(it => it.quantity > 0).length})`}
                  </Button>
                </div>
              </>
            )}
          </DialogContent>
        </Dialog>

        {/* ==================== PENDING PAYMENTS MODAL (>2 pending invoices) ==================== */}
        <Dialog open={showPendingPaymentsModal} onOpenChange={setShowPendingPaymentsModal}>
          <DialogContent className="w-[96vw] max-w-[96vw] sm:max-w-xl max-h-[85vh] overflow-hidden flex flex-col p-3 sm:p-6">
            <DialogHeader>
              <DialogTitle className="flex items-center gap-2 text-red-700">
                <AlertTriangle size={20} />
                More than 2 Pending Payments ({pendingPaymentsRetailers.length})
              </DialogTitle>
            </DialogHeader>
            <p className="text-sm text-gray-500 mb-3">
              Your assigned retailers with more than 2 pending invoices. Amount shown excludes the latest 2 invoices.
            </p>
            
            {loadingPendingPayments ? (
              <div className="flex items-center justify-center py-8">
                <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-red-600"></div>
              </div>
            ) : pendingPaymentsRetailers.length === 0 ? (
              <div className="text-center py-8 text-gray-500">
                <Activity size={48} className="mx-auto mb-2 text-green-500" />
                <p>No retailers with more than 2 pending payments!</p>
              </div>
            ) : (
              <div className="overflow-y-auto flex-1">
                <table className="w-full text-sm">
                  <thead className="bg-red-50 sticky top-0">
                    <tr>
                      <th className="p-2 text-left text-red-700 font-medium">S.No</th>
                      <th className="p-2 text-left text-red-700 font-medium">Name</th>
                      <th className="p-2 text-left text-red-700 font-medium">Locality</th>
                      <th className="p-2 text-right text-red-700 font-medium">Amount</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pendingPaymentsRetailers.map((retailer, idx) => (
                      <tr 
                        key={retailer.id} 
                        className="border-b hover:bg-red-50 cursor-pointer"
                        onClick={() => {
                          setShowPendingPaymentsModal(false);
                          handleViewRetailer(retailer.id);
                        }}
                      >
                        <td className="p-2 text-gray-500">{idx + 1}</td>
                        <td className="p-2 font-medium">{retailer.name || '-'}</td>
                        <td className="p-2 text-gray-600">{retailer.area || '-'}</td>
                        <td className="p-2 text-right font-semibold text-red-700">₹{retailer.amount?.toLocaleString('en-IN') || '0'}</td>
                      </tr>
                    ))}
                  </tbody>
                  <tfoot className="bg-red-100 font-semibold">
                    <tr>
                      <td colSpan="3" className="p-2 text-right text-red-800">Total:</td>
                      <td className="p-2 text-right text-red-800">
                        ₹{pendingPaymentsRetailers.reduce((sum, r) => sum + (r.amount || 0), 0).toLocaleString('en-IN')}
                      </td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            )}
          </DialogContent>
        </Dialog>

        {/* All-Zones Indents Modal (user ask, Dec 2026) — mobile-compact:
            fills the screen on phones, zones collapsed by default, each
            zone header carries indent count + qty + avg/retailer, and
            every row shows who generated it (retailer / field team /
            auto / admin). */}
        {showOrgIndentsModal && (
          <div
            className="fixed inset-0 z-[80] bg-black/60 flex items-end sm:items-center justify-center"
            onClick={() => setShowOrgIndentsModal(false)}
            data-testid="allzones-indents-modal"
          >
            <div
              className="bg-white w-full sm:max-w-xl rounded-t-xl sm:rounded-xl shadow-2xl max-h-[90vh] flex flex-col overflow-hidden"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="bg-emerald-600 px-4 py-2.5 flex items-center justify-between">
                <div className="min-w-0">
                  <div className="text-white text-xs font-semibold capitalize">
                    All Zones · {orgIndentsModalMode}
                  </div>
                  <div className="text-white/80 text-[10px]">
                    {(() => {
                      const s = orgIndentStats[orgIndentsModalMode] || { count: 0, qty: 0 };
                      return `${s.count} indents · ${Math.round(s.qty)} qty · ${orgZonesForModal.length} zone${orgZonesForModal.length === 1 ? '' : 's'}`;
                    })()}
                  </div>
                </div>
                <div className="flex items-center gap-1">
                  {['yesterday', 'today', 'tomorrow'].map(m => (
                    <button
                      key={m}
                      onClick={() => { setOrgIndentsModalMode(m); setOrgZoneExpanded({}); }}
                      className={`px-2 py-0.5 text-[10px] font-semibold rounded capitalize ${orgIndentsModalMode === m ? 'bg-white text-emerald-700' : 'text-white/80 hover:text-white'}`}
                      data-testid={`allzones-modal-tab-${m}`}
                    >
                      {m.slice(0, 3)}
                    </button>
                  ))}
                  <button
                    onClick={() => setShowOrgIndentsModal(false)}
                    className="ml-2 text-white/90 hover:text-white text-lg leading-none"
                    data-testid="allzones-modal-close"
                  >×</button>
                </div>
              </div>
              <div className="flex-1 overflow-y-auto">
                {orgIndentsLoading && <p className="p-5 text-center text-xs text-gray-500">Loading…</p>}
                {!orgIndentsLoading && orgZonesForModal.length === 0 && (
                  <p className="p-6 text-center text-xs text-gray-500">No indents on this date.</p>
                )}
                {!orgIndentsLoading && orgZonesForModal.map(z => {
                  const open = !!orgZoneExpanded[z.zone];
                  return (
                    <div key={z.zone} className="border-b last:border-b-0" data-testid={`allzones-zone-${z.zone}`}>
                      <button
                        className="w-full flex items-center justify-between gap-2 px-3 py-2 bg-gray-50 hover:bg-gray-100 text-left"
                        onClick={() => setOrgZoneExpanded(p => ({ ...p, [z.zone]: !p[z.zone] }))}
                        data-testid={`allzones-zone-toggle-${z.zone}`}
                      >
                        <div className="flex items-center gap-1.5 min-w-0">
                          {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                          <span className="text-xs font-semibold text-gray-900 truncate">{z.zone}</span>
                        </div>
                        <div className="text-[10px] text-gray-700 shrink-0 text-right">
                          <span className="font-semibold">{z.indent_count}</span> indents ·{' '}
                          <span className="font-semibold">{Math.round(z.total_qty)}</span> qty ·{' '}
                          avg <span className="font-semibold">{Math.round(z.avg_qty_per_retailer)}</span>/ret
                        </div>
                      </button>
                      {open && (
                        <div className="divide-y">
                          {z.rows.map(r => {
                            // Match admin panel "generated by" badges
                            let badge = null;
                            if (r.created_by_retailer) {
                              badge = { cls: 'bg-blue-100 text-blue-700', label: 'Retailer' };
                            } else if (r.is_auto_generated) {
                              badge = { cls: 'bg-purple-100 text-purple-700', label: `Auto${r.generated_by === 'Field Team' ? ` (${r.generated_by_name || 'FT'})` : ''}` };
                            } else if (r.created_by_field_team || r.generated_by === 'Field Team') {
                              badge = { cls: 'bg-teal-100 text-teal-700', label: `Field Team${r.generated_by_name ? ` (${r.generated_by_name})` : ''}` };
                            } else if (r.created_by_role === 'admin' || r.created_by_role === 'staff') {
                              badge = { cls: 'bg-rose-100 text-rose-700', label: 'Admin' };
                            }
                            return (
                              <div key={r.id} className="px-3 py-2" data-testid={`allzones-indent-row-${r.id}`}>
                                <div className="flex items-start justify-between gap-2">
                                  <div className="min-w-0 flex-1">
                                    <p className="text-[11px] font-medium text-gray-900 truncate">{r.retailer_name}</p>
                                    {r.area && <p className="text-[10px] text-gray-500 truncate">{r.area}</p>}
                                    {badge && (
                                      <span className={`inline-block mt-0.5 px-1.5 py-0 rounded text-[9px] font-medium ${badge.cls}`}>
                                        {badge.label}
                                      </span>
                                    )}
                                  </div>
                                  <div className="text-right shrink-0">
                                    <p className="text-[11px] font-semibold text-gray-900">{Math.round(r.total_qty)} qty</p>
                                    <p className="text-[10px] text-gray-500">{r.items_count} item{r.items_count === 1 ? '' : 's'}</p>
                                  </div>
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          </div>
        )}
      </div>
    </Layout>
  );
}
