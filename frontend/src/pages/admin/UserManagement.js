import React, { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import Layout from '../../components/Layout';
import api from '../../utils/api';
import { getUser } from '../../utils/auth';
import { toast } from 'sonner';
import { Card, CardContent, CardHeader, CardTitle } from '../../components/ui/card';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../../components/ui/dialog';
import { 
  Users, Plus, Edit, Trash2, Shield, UserCheck, Store, 
  Search, Eye, EyeOff, Mail, Phone, X, MapPin, ChevronDown, ChevronUp,
  ChevronRight,
  UserPlus, UserCheck2, Activity, UserX, Clock,
  Sparkles, Moon, History, HelpCircle, Download
} from 'lucide-react';
import ZonesPanel from './ZonesPanel';
import { zoneBgClass } from '../../utils/zoneColors';

const ROLE_CONFIG = {
  admin: { label: 'Admin', color: 'bg-red-100 text-red-700', icon: Shield },
  staff: { label: 'Staff', color: 'bg-blue-100 text-blue-700', icon: UserCheck },
  retailer: { label: 'Retailer', color: 'bg-green-100 text-green-700', icon: Store },
  field_team: { label: 'Field Team', color: 'bg-orange-100 text-orange-700', icon: Users }
};

// Lifecycle buckets used to bifurcate retailers inside each zone's
// collapsible group (user ask, Dec 2026). Colours mirror the stat cards
// at the top of the Retailer tab so admins can quickly link a sub-group
// to the matching headline count. Order is intentional: Live first,
// Churned last, exactly like the cards.
const LIFECYCLE_BUCKETS = [
  { key: 'live', label: 'Live', icon: Activity,
    headerBg: 'bg-emerald-50 hover:bg-emerald-100', badgeBg: 'bg-emerald-100 text-emerald-800' },
  { key: 'new', label: 'New', icon: Sparkles,
    headerBg: 'bg-sky-50 hover:bg-sky-100', badgeBg: 'bg-sky-100 text-sky-800' },
  { key: 'onboarded_not_live', label: 'Onboarded Not Live', icon: UserPlus,
    headerBg: 'bg-indigo-50 hover:bg-indigo-100', badgeBg: 'bg-indigo-100 text-indigo-800' },
  { key: 'dormant', label: 'Dormant', icon: Moon,
    headerBg: 'bg-amber-50 hover:bg-amber-100', badgeBg: 'bg-amber-100 text-amber-800' },
  { key: 'old_leads', label: 'Old Leads', icon: History,
    headerBg: 'bg-orange-50 hover:bg-orange-100', badgeBg: 'bg-orange-100 text-orange-800' },
  { key: 'churned', label: 'Churned', icon: UserX,
    headerBg: 'bg-gray-100 hover:bg-gray-200', badgeBg: 'bg-gray-200 text-gray-700' },
];

export default function UserManagement() {
  const { t } = useTranslation();
  const currentUser = getUser();
  const isAdmin = currentUser?.role === 'admin';
  const [users, setUsers] = useState([]);
  const [loading, setLoading] = useState(true);
  const [searchQuery, setSearchQuery] = useState('');
  const [filterRole, setFilterRole] = useState('all');
  const [showModal, setShowModal] = useState(false);
  const [editingUser, setEditingUser] = useState(null);
  const [showPassword, setShowPassword] = useState(false);
  const [isExportingRetailers, setIsExportingRetailers] = useState(false);
  const [formData, setFormData] = useState({
    name: '',
    email: '',
    password: '',
    role: 'staff',
    contact: '',
    company_name: '',
    address: '',
    city: 'Pune',
    // Retailer-specific fields
    area: '',
    state: 'Maharashtra',
    zone: '',
    latitude: '',
    longitude: '',
    category: '',
    shop_type: '',
    shop_type_remark: '',
    assigned_to: '',
    commission_percentage: 15,
    upfront_collection_percentage: 100,
    model_changed_at: '',
    status: 'active',
    // Mandatory remark when the admin marks a retailer as churned (user
    // ask, Nov 2026). Backend rejects the update if this is blank.
    churn_remark: '',
    // Delivery route planning (Feb 2026, user ask):
    // - delivery_sequence_num: 1-100, blank by default; higher-priority
    //   hint used first by the route-plan builder.
    // - delivery_after_retailer_id: fallback hint — this retailer sits
    //   right after that other retailer in the day's delivery list.
    delivery_sequence_num: '',
    delivery_after_retailer_id: ''
  });
  
  const [assignableUsers, setAssignableUsers] = useState([]);
  const [expandedRows, setExpandedRows] = useState({});  // Track which rows are expanded
  const [retailerStats, setRetailerStats] = useState(null);
  const [showPendingToGoLiveModal, setShowPendingToGoLiveModal] = useState(false);
  const [pendingToGoLiveRetailers, setPendingToGoLiveRetailers] = useState([]);
  const [loadingPendingRetailers, setLoadingPendingRetailers] = useState(false);
  // "Moved to this category in the last N days" modal, reused for both the
  // Dormant and Old Leads cards. Backend endpoint returns the transition_date
  // per retailer so the table can show when exactly they slipped in.
  const [recentTransitionModal, setRecentTransitionModal] = useState(null); // { bucket, days } | null
  const [recentTransitionRetailers, setRecentTransitionRetailers] = useState([]);
  const [loadingRecentTransitions, setLoadingRecentTransitions] = useState(false);
  // Master localities feed the "Area" combobox when creating/editing a
  // retailer, so only pre-approved localities can be picked (user ask, Nov
  // 2026) and the Zone field auto-populates from the chosen locality.
  // Deduped (case-insensitive) in `uniqueMasterLocalities` so edits in the
  // Zones tab (incl. deletes) are reflected in the retailer form straight
  // away.
  const [masterLocalities, setMasterLocalities] = useState([]);
  const [areaSearch, setAreaSearch] = useState('');
  const [showAreaDropdown, setShowAreaDropdown] = useState(false);
  const areaInputRef = useRef(null);
  const [areaDropdownRect, setAreaDropdownRect] = useState(null);
  const uniqueMasterLocalities = useMemo(() => {
    const seen = new Set();
    const out = [];
    for (const l of masterLocalities) {
      const k = (l.name || '').trim().toLowerCase();
      if (!k || seen.has(k)) continue;
      seen.add(k);
      out.push(l);
    }
    return out;
  }, [masterLocalities]);

  const loadUsers = useCallback(async () => {
    setLoading(true);
    try {
      const response = await api.get('/api/users');
      setUsers(response.data);
    } catch (error) {
      console.error('Failed to load users:', error);
      toast.error('Failed to load users');
    } finally {
      setLoading(false);
    }
  }, []);
  
  const loadAssignableUsers = useCallback(async () => {
    try {
      const response = await api.get('/api/assignable-users');
      setAssignableUsers(response.data);
    } catch (error) {
      console.error('Failed to load assignable users:', error);
    }
  }, []);

  const loadRetailerStats = useCallback(async () => {
    try {
      const response = await api.get('/api/retailer-stats');
      setRetailerStats(response.data);
    } catch (error) {
      console.error('Failed to load retailer stats:', error);
    }
  }, []);

  // Per-retailer lifecycle bucket map ({retailer_id -> {bucket, ...}}),
  // used to split each zone in the Retailer tab into the same 6 buckets
  // the top stat cards show (Live / New / Onboarded Not Live / Dormant /
  // Old Leads / Churned) instead of just Active / Churned.
  const [retailerLifecycleMap, setRetailerLifecycleMap] = useState({});
  const loadRetailerLifecycleMap = useCallback(async () => {
    try {
      const response = await api.get('/api/retailer-lifecycle-map');
      setRetailerLifecycleMap(response.data || {});
    } catch (error) {
      console.error('Failed to load retailer lifecycle map:', error);
    }
  }, []);

  const loadPendingToGoLiveRetailers = useCallback(async () => {
    setLoadingPendingRetailers(true);
    try {
      const response = await api.get('/api/retailers-pending-to-go-live');
      setPendingToGoLiveRetailers(response.data.retailers || []);
    } catch (error) {
      console.error('Failed to load pending retailers:', error);
      toast.error('Failed to load pending retailers');
    } finally {
      setLoadingPendingRetailers(false);
    }
  }, []);

  // Fetch retailers that transitioned into `bucket` within the last `days` days.
  const loadRecentTransitions = useCallback(async (bucket, days) => {
    setLoadingRecentTransitions(true);
    try {
      const response = await api.get(
        `/api/retailers-recent-transitions?bucket=${bucket}&days=${days}`,
      );
      setRecentTransitionRetailers(response.data.retailers || []);
    } catch (error) {
      console.error('Failed to load recent transitions:', error);
      toast.error('Failed to load recent transitions');
      setRecentTransitionRetailers([]);
    } finally {
      setLoadingRecentTransitions(false);
    }
  }, []);

  // Load pending retailers when modal opens
  useEffect(() => {
    if (showPendingToGoLiveModal) {
      loadPendingToGoLiveRetailers();
    }
  }, [showPendingToGoLiveModal, loadPendingToGoLiveRetailers]);

  // Reload the recent-transition list whenever the modal's bucket/days change.
  useEffect(() => {
    if (recentTransitionModal) {
      loadRecentTransitions(recentTransitionModal.bucket, recentTransitionModal.days);
    }
  }, [recentTransitionModal, loadRecentTransitions]);

  const loadMasterLocalities = useCallback(async () => {
    try {
      const response = await api.get('/api/master-localities');
      setMasterLocalities(response.data || []);
    } catch (error) {
      console.error('Failed to load master localities:', error);
    }
  }, []);

  useEffect(() => {
    loadUsers();
    loadAssignableUsers();
    loadRetailerStats();
    loadRetailerLifecycleMap();
    loadMasterLocalities();
  }, [loadUsers, loadAssignableUsers, loadRetailerStats, loadRetailerLifecycleMap, loadMasterLocalities]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    
    if (!formData.name || !formData.email) {
      toast.error('Name and email are required');
      return;
    }

    if (!editingUser && !formData.password) {
      toast.error('Password is required for new users');
      return;
    }
    
    // Retailer-specific validation
    if (formData.role === 'retailer') {
      if (!formData.area || !formData.city || !formData.state) {
        toast.error('Area, City and State are required for retailers');
        return;
      }
      if (formData.shop_type === 'Others' && !formData.shop_type_remark) {
        toast.error('Please provide remark for "Others" shop type');
        return;
      }
    }
    
    // Field Team validation
    if (formData.role === 'field_team') {
      if (!formData.contact || !formData.address || !formData.city) {
        toast.error('Contact, Address and City are required for Field Team');
        return;
      }
    }

    // Retailer transitioning to churned must carry a reason. The backend
    // enforces the same rule; this pre-check gives immediate feedback.
    if (
      formData.role === 'retailer'
      && formData.status === 'churned'
      && editingUser
      && (editingUser.status || 'active') !== 'churned'
      && !(formData.churn_remark || '').trim()
    ) {
      toast.error('Please add a churn remark before marking the retailer as churned.');
      return;
    }

    try {
      // Clean up form data - remove empty strings for optional numeric fields
      const cleanFormData = { ...formData };

      // Commission / Upfront can now be blank in local state (user cleared
      // the input with backspace). Default to safe values at submit time:
      //  - commission: 0 (no commission)
      //  - upfront collection: 50 (existing historical default)
      if (cleanFormData.commission_percentage === '' || cleanFormData.commission_percentage == null || Number.isNaN(cleanFormData.commission_percentage)) {
        cleanFormData.commission_percentage = 0;
      }
      if (cleanFormData.upfront_collection_percentage === '' || cleanFormData.upfront_collection_percentage == null || Number.isNaN(cleanFormData.upfront_collection_percentage)) {
        cleanFormData.upfront_collection_percentage = 50;
      }
      
      // Convert empty strings to null for optional numeric fields
      if (cleanFormData.latitude === '' || cleanFormData.latitude === null) {
        delete cleanFormData.latitude;
      } else if (cleanFormData.latitude) {
        cleanFormData.latitude = parseFloat(cleanFormData.latitude);
      }
      
      if (cleanFormData.longitude === '' || cleanFormData.longitude === null) {
        delete cleanFormData.longitude;
      } else if (cleanFormData.longitude) {
        cleanFormData.longitude = parseFloat(cleanFormData.longitude);
      }

      // Delivery route planning fields.
      // - Empty sequence num -> omit (clears on update), else cast to int + validate 1-100.
      // - Empty after-retailer id -> omit, else send as-is.
      if (cleanFormData.delivery_sequence_num === '' || cleanFormData.delivery_sequence_num == null) {
        if (editingUser) {
          cleanFormData.delivery_sequence_num = 0;  // 0 = backend clears to null
        } else {
          delete cleanFormData.delivery_sequence_num;
        }
      } else {
        const n = parseInt(cleanFormData.delivery_sequence_num, 10);
        if (Number.isNaN(n) || n < 1 || n > 100) {
          toast.error('Delivery Route Sequence Num must be between 1 and 100');
          return;
        }
        cleanFormData.delivery_sequence_num = n;
      }
      if (!cleanFormData.delivery_after_retailer_id) {
        if (editingUser) {
          cleanFormData.delivery_after_retailer_id = '';  // '' = backend clears to null
        } else {
          delete cleanFormData.delivery_after_retailer_id;
        }
      }
      
      // Remove empty optional string fields for cleaner data
      ['zone', 'category', 'shop_type', 'shop_type_remark', 'assigned_to'].forEach(field => {
        if (!cleanFormData[field]) {
          delete cleanFormData[field];
        }
      });
      
      if (editingUser) {
        // Update existing user
        if (!cleanFormData.password) {
          delete cleanFormData.password; // Don't send empty password
        }
        await api.put(`/api/users/${editingUser.id}`, cleanFormData);
        toast.success('User updated successfully');
      } else {
        // Create new user
        await api.post('/api/users', cleanFormData);
        toast.success('User created successfully');
      }
      
      setShowModal(false);
      resetForm();
      loadUsers();
    } catch (error) {
      console.error('Failed to save user:', error);
      // Handle Pydantic validation errors (array of objects)
      const detail = error.response?.data?.detail;
      if (Array.isArray(detail)) {
        // Extract first error message
        const firstError = detail[0];
        const errorMsg = firstError?.msg || firstError?.message || 'Validation error';
        const field = firstError?.loc?.slice(-1)[0] || '';
        toast.error(field ? `${field}: ${errorMsg}` : errorMsg);
      } else if (typeof detail === 'string') {
        toast.error(detail);
      } else {
        toast.error('Failed to save user');
      }
    }
  };

  const handleEdit = (user) => {
    // Always pull the latest master localities — admins may have just
    // deleted / renamed / re-zoned something in the Zones tab.
    loadMasterLocalities();
    setEditingUser(user);
    setFormData({
      name: user.name || '',
      email: user.email || '',
      password: '',
      role: user.role || 'staff',
      contact: user.contact || '',
      company_name: user.company_name || '',
      address: user.address || '',
      city: user.city || '',
      // Retailer-specific fields
      area: user.area || '',
      state: user.state || '',
      zone: user.zone || '',
      latitude: user.latitude || '',
      longitude: user.longitude || '',
      category: user.category || '',
      shop_type: user.shop_type || '',
      shop_type_remark: user.shop_type_remark || '',
      assigned_to: user.assigned_to || '',
      commission_percentage: user.commission_percentage || 0,
      upfront_collection_percentage: user.upfront_collection_percentage ?? 50,
      model_changed_at: user.model_changed_at || '',
      status: user.status || 'active',
      // Only used when transitioning TO churned; blank on load so the
      // admin has to type the reason afresh each time.
      churn_remark: '',
      delivery_sequence_num: user.delivery_sequence_num ?? '',
      delivery_after_retailer_id: user.delivery_after_retailer_id || ''
    });
    setShowModal(true);
  };

  const handleDelete = async (userId) => {
    if (!window.confirm('Are you sure you want to delete this user?')) return;

    try {
      await api.delete(`/api/users/${userId}`);
      toast.success('User deleted successfully');
      loadUsers();
    } catch (error) {
      console.error('Failed to delete user:', error);
      toast.error('Failed to delete user');
    }
  };

  const resetForm = () => {
    setEditingUser(null);
    setFormData({
      name: '',
      email: '',
      password: '',
      role: 'staff',
      contact: '',
      company_name: '',
      address: '',
      city: 'Pune',
      // Retailer-specific fields
      area: '',
      state: 'Maharashtra',
      zone: '',
      latitude: '',
      longitude: '',
      category: '',
      shop_type: '',
      shop_type_remark: '',
      assigned_to: '',
      commission_percentage: 15,
      upfront_collection_percentage: 100,
      model_changed_at: '',
      status: 'active',
      churn_remark: '',
      delivery_sequence_num: '',
      delivery_after_retailer_id: ''
    });
    setShowPassword(false);
  };
  
  const toggleRowExpanded = (userId) => {
    setExpandedRows(prev => ({
      ...prev,
      [userId]: !prev[userId]
    }));
  };
  
  // Get assigned user name by ID
  const getAssignedUserName = (assignedToId) => {
    if (!assignedToId) return '-';
    const user = assignableUsers.find(u => u.id === assignedToId);
    return user ? `${user.name} (${user.role === 'field_team' ? 'Field Team' : 'Staff'})` : assignedToId;
  };

  const openNewUserModal = () => {
    // Always pull the latest master localities — admins may have just
    // deleted / renamed / re-zoned something in the Zones tab.
    loadMasterLocalities();
    resetForm();
    setShowModal(true);
  };

  // Admin-only: download an Excel of every retailer with the columns
  // requested by the user (S no, shop, owner, locality, zone, status,
  // onboarding date, address, phone, num of orders, first payment status).
  const handleDownloadRetailersExcel = async () => {
    if (!isAdmin) return;
    setIsExportingRetailers(true);
    try {
      const res = await api.get('/api/users/retailers/export', {
        responseType: 'blob',
        timeout: 120000,
      });
      const blob = new Blob([res.data], {
        type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      const today = new Date().toISOString().slice(0, 10);
      a.download = `Retailers_${today}.xlsx`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      toast.success('Retailer list downloaded');
    } catch (error) {
      console.error('Retailer export failed:', error);
      toast.error('Failed to download: ' + (error.response?.data?.detail || error.message));
    } finally {
      setIsExportingRetailers(false);
    }
  };

  // Filter users. For Retailer tab the search also looks into contact
  // (mobile) and area (locality) so the admin can find a shop by any of
  // the four identifiers shown on the row.
  const filteredUsers = users.filter(user => {
    const q = searchQuery.toLowerCase();
    const matchesSearch =
      !q ||
      user.name?.toLowerCase().includes(q) ||
      user.email?.toLowerCase().includes(q) ||
      user.company_name?.toLowerCase().includes(q) ||
      user.contact?.toLowerCase().includes(q) ||
      user.area?.toLowerCase().includes(q);
    const matchesRole = filterRole === 'all' || user.role === filterRole;
    return matchesSearch && matchesRole;
  });

  // Count by role
  const roleCounts = {
    all: users.length,
    admin: users.filter(u => u.role === 'admin').length,
    staff: users.filter(u => u.role === 'staff').length,
    retailer: users.filter(u => u.role === 'retailer').length,
    field_team: users.filter(u => u.role === 'field_team').length
  };

  // ============================================================================
  // Retailer tab only: group retailers by their `zone` field so the user can
  // expand/collapse per zone. Each zone splits further into the 6 lifecycle
  // buckets shown on the top cards (Live, New, Onboarded Not Live, Dormant,
  // Old Leads, Churned). The Unassigned zone gets an extra level: Locality →
  // 6 lifecycle buckets. Everything starts collapsed so the admin sees only
  // the zone headers by default. Serial numbers are 1-based inside each
  // innermost group.
  // ============================================================================
  // Single keyed map holds the expansion state of every group:
  //   'zone:<zoneName>'                       — zone header
  //   'zone:<zoneName>:<bucket>'              — lifecycle bucket under a zone
  //   'loc:<zoneName>:<locality>'             — locality header under Unassigned
  //   'loc:<zoneName>:<locality>:<bucket>'    — lifecycle bucket under a locality
  // Absent key = collapsed. Search auto-expands everything so matches show.
  const [expandedKeys, setExpandedKeys] = useState({});
  const toggleExpandedKey = useCallback((key) => {
    setExpandedKeys(prev => ({ ...prev, [key]: !prev[key] }));
  }, []);
  // Sort state for Sequence Num + Onboarding Date columns (user ask).
  // Click once → asc, click again → desc, click a third time → clear sort.
  // Applies both to the grouped (Retailer tab) view (sorts inside each
  // zone) and the flat view (sorts the whole table).
  const [retailerSort, setRetailerSort] = useState({ column: null, dir: 'asc' });
  const toggleRetailerSort = useCallback((column) => {
    setRetailerSort(prev => {
      if (prev.column !== column) return { column, dir: 'asc' };
      if (prev.dir === 'asc') return { column, dir: 'desc' };
      return { column: null, dir: 'asc' };
    });
  }, []);
  // Sort comparator for the two new columns. Nulls / undefined values
  // always sort to the bottom regardless of direction so empty rows don't
  // dominate the top when the admin clicks "ascending".
  const compareUsersBy = useCallback((a, b, column, dir) => {
    const sign = dir === 'desc' ? -1 : 1;
    if (column === 'seq') {
      const av = a.delivery_sequence_num;
      const bv = b.delivery_sequence_num;
      const aNull = av == null || av === '';
      const bNull = bv == null || bv === '';
      if (aNull && bNull) return 0;
      if (aNull) return 1;
      if (bNull) return -1;
      return (Number(av) - Number(bv)) * sign;
    }
    if (column === 'onboarding') {
      const av = a.created_at;
      const bv = b.created_at;
      if (!av && !bv) return 0;
      if (!av) return 1;
      if (!bv) return -1;
      return (new Date(av) - new Date(bv)) * sign;
    }
    return 0;
  }, []);

  const retailerZoneGroups = useMemo(() => {
    if (filterRole !== 'retailer') return null;
    const buckets = {};
    for (const u of filteredUsers) {
      const z = (u.zone || '').trim() || 'Unassigned';
      if (!buckets[z]) buckets[z] = [];
      buckets[z].push(u);
    }
    // Sort: Unassigned last, everything else alphabetical.
    const names = Object.keys(buckets).sort((a, b) => {
      if (a === 'Unassigned') return 1;
      if (b === 'Unassigned') return -1;
      return a.localeCompare(b);
    });
    const sortRetailers = (list) => list.slice().sort((a, b) => {
      // Apply the chosen column sort if active; otherwise keep the
      // previous alphabetical-by-name ordering as the stable default.
      if (retailerSort.column) {
        const c = compareUsersBy(a, b, retailerSort.column, retailerSort.dir);
        if (c !== 0) return c;
      }
      return (a.name || '').localeCompare(b.name || '');
    });
    // Split a flat retailer list into the 6 lifecycle buckets used on the
    // top cards (Live, New, Onboarded Not Live, Dormant, Old Leads,
    // Churned). Falls back to a status-based guess when the lifecycle
    // map hasn't loaded yet so the UI never renders an empty zone.
    const splitByLifecycle = (list) => {
      const out = {};
      for (const b of LIFECYCLE_BUCKETS) out[b.key] = [];
      list.forEach(u => {
        const mapped = retailerLifecycleMap[u.id]?.bucket;
        let key;
        if (mapped && out[mapped]) {
          key = mapped;
        } else {
          // Fallback while the lifecycle map is loading / out-of-sync:
          // use the stored status so we never silently drop a row.
          const s = (u.status || 'active').toLowerCase();
          if (s === 'churned') key = 'churned';
          else if (s === 'old_leads') key = 'old_leads';
          else key = 'live';
        }
        out[key].push(u);
      });
      for (const k of Object.keys(out)) out[k] = sortRetailers(out[k]);
      return out;
    };
    return names.map(name => {
      const all = buckets[name];
      if (name === 'Unassigned') {
        // Unassigned: group first by locality (user.area), then by status.
        const byLocality = {};
        all.forEach(u => {
          const loc = (u.area || '').trim() || 'No locality';
          if (!byLocality[loc]) byLocality[loc] = [];
          byLocality[loc].push(u);
        });
        const locNames = Object.keys(byLocality).sort((a, b) => {
          if (a === 'No locality') return 1;
          if (b === 'No locality') return -1;
          return a.localeCompare(b);
        });
        return {
          zone: name,
          total: all.length,
          kind: 'unassigned',
          localities: locNames.map(loc => ({
            locality: loc,
            total: byLocality[loc].length,
            buckets: splitByLifecycle(byLocality[loc]),
          })),
        };
      }
      return {
        zone: name,
        total: all.length,
        kind: 'zone',
        buckets: splitByLifecycle(all),
      };
    });
  }, [filterRole, filteredUsers, retailerSort, compareUsersBy, retailerLifecycleMap]);

  // Flat list used by the non-retailer tabs. Sorts across everyone when
  // the admin clicks one of the two sortable headers.
  const sortedFlatUsers = useMemo(() => {
    if (!retailerSort.column) return filteredUsers;
    return filteredUsers.slice().sort((a, b) => compareUsersBy(a, b, retailerSort.column, retailerSort.dir));
  }, [filteredUsers, retailerSort, compareUsersBy]);

  return (
    <Layout title="User Management">
      <div data-testid="user-management-page">
        {/* Header */}
        <div className="flex flex-col md:flex-row justify-between items-start md:items-center gap-4 mb-6">
          <div>
            <h1 className="text-xl font-bold text-gray-900">User Management</h1>
            <p className="text-sm text-gray-500">
              Manage admin, staff, and retailer accounts
            </p>
          </div>
          <div className="flex gap-2 flex-wrap">
            {isAdmin && (
              <Button
                onClick={handleDownloadRetailersExcel}
                disabled={isExportingRetailers}
                variant="outline"
                className="border-emerald-700 text-emerald-700 hover:bg-emerald-50"
                data-testid="download-retailers-excel-btn"
                title="Download Excel of all retailers"
              >
                <Download size={16} className="mr-1" />
                {isExportingRetailers ? 'Preparing…' : 'Download Retailers (Excel)'}
              </Button>
            )}
            <Button 
              onClick={openNewUserModal}
              className="bg-[#14532D] hover:bg-[#166534]"
              data-testid="add-user-btn"
            >
              <Plus size={16} className="mr-1" /> Add User
            </Button>
          </div>
        </div>

        {/* Role Filter Tabs */}
        <div className="flex flex-wrap gap-2 mb-4">
          {['all', 'admin', 'staff', 'retailer', 'field_team'].map(role => (
            <Button
              key={role}
              variant={filterRole === role ? 'default' : 'outline'}
              size="sm"
              onClick={() => setFilterRole(role)}
              className={filterRole === role ? 'bg-[#14532D]' : ''}
            >
              {role === 'all' ? 'All Users' : ROLE_CONFIG[role]?.label || role}
              <span className="ml-1.5 px-1.5 py-0.5 rounded-full bg-white/20 text-xs">
                {roleCounts[role]}
              </span>
            </Button>
          ))}
          {/* Zones tab - manages master localities + zone → locality → retailer
              auto-tagging. Sits next to Field Team per user ask. */}
          <Button
            variant={filterRole === 'zones' ? 'default' : 'outline'}
            size="sm"
            onClick={() => setFilterRole('zones')}
            className={filterRole === 'zones' ? 'bg-emerald-700 hover:bg-emerald-800' : ''}
            data-testid="zones-tab-btn"
          >
            <MapPin size={14} className="mr-1" />
            Zones
          </Button>
        </div>

        {/* Zones tab renders its own panel; everything below is for user-list tabs. */}
        {filterRole === 'zones' ? (
          <ZonesPanel />
        ) : (
          <>

        {/* Retailer Summary Cards — compact 7-column layout so the lifecycle
            fits in one row on desktop (~1366px+) without horizontal scroll.
            Order: Live → New → Onboarded Not Live → Dormant → Old Leads →
            Churned → Total. Dormant / Old Leads each expose two sub-links
            (7-day and 15-day windows) that open a modal listing the retailers
            that moved into the bucket within that window. */}
        {filterRole === 'retailer' && retailerStats && (() => {
          // Shared card — tight padding, icon + label on top, big number,
          // optional footer area for sub-links, and a per-bucket "X/Y
          // indents for tomorrow" chip (user ask, Nov 2026).
          const StatCard = ({ bg, border, labelText, iconBg, iconColor, Icon, value, footer, titleTooltip, testId, tomorrowIndentCount }) => (
            <Card className={`${bg} ${border}`} data-testid={testId}>
              <CardContent className="p-2.5">
                <div className="flex items-center justify-between gap-1">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <div className={`p-1 ${iconBg} rounded`}>
                      <Icon className={`w-3 h-3 ${iconColor}`} />
                    </div>
                    <p className={`text-[9px] font-semibold uppercase tracking-wide truncate ${iconColor}`}>
                      {labelText}
                    </p>
                  </div>
                  {titleTooltip && (
                    <span title={titleTooltip} className="shrink-0">
                      <HelpCircle className="w-3 h-3 text-gray-400" />
                    </span>
                  )}
                </div>
                <p className={`text-2xl font-bold mt-1 ${iconColor}`}>{value ?? 0}</p>
                {Number.isFinite(tomorrowIndentCount) && (value ?? 0) > 0 && (
                  <p className="text-[9px] text-gray-600 mt-0.5 truncate" data-testid={`${testId}-tomorrow-indent`}>
                    <span className={`font-semibold ${iconColor}`}>{tomorrowIndentCount}</span>
                    <span className="text-gray-500">/{value} indents for tomorrow</span>
                  </p>
                )}
                <div className="h-4 mt-0.5">{footer}</div>
              </CardContent>
            </Card>
          );
          const RecentLinks = ({ bucket, color }) => (
            <div className={`flex items-center gap-2 text-[10px] ${color}`}>
              <span className="text-gray-500">Moved in</span>
              <button
                type="button"
                onClick={() => setRecentTransitionModal({ bucket, days: 7 })}
                className={`${color} hover:underline font-semibold`}
                data-testid={`${bucket}-moved-7d`}
              >
                7d
              </button>
              <span className="text-gray-400">·</span>
              <button
                type="button"
                onClick={() => setRecentTransitionModal({ bucket, days: 15 })}
                className={`${color} hover:underline font-semibold`}
                data-testid={`${bucket}-moved-15d`}
              >
                15d
              </button>
            </div>
          );
          return (
            <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-7 gap-2 mb-4">
              <StatCard
                testId="stat-live"
                bg="bg-emerald-50" border="border-emerald-200"
                labelText="Live" iconBg="bg-emerald-100" iconColor="text-emerald-700"
                Icon={Activity} value={retailerStats.live_retailers}
                titleTooltip="Active retailers who had at least one delivery in the last 15 days"
                tomorrowIndentCount={retailerStats.tomorrow_indents_by_bucket?.live}
              />
              <StatCard
                testId="stat-new"
                bg="bg-sky-50" border="border-sky-200"
                labelText="New" iconBg="bg-sky-100" iconColor="text-sky-700"
                Icon={Sparkles} value={retailerStats.new_retailers}
                titleTooltip="Active retailers onboarded in the last 15 days with at least one delivery"
                tomorrowIndentCount={retailerStats.tomorrow_indents_by_bucket?.new}
              />
              <StatCard
                testId="stat-onboarded-not-live"
                bg="bg-indigo-50" border="border-indigo-200"
                labelText="Onboarded Not Live" iconBg="bg-indigo-100" iconColor="text-indigo-700"
                Icon={UserPlus} value={retailerStats.onboarded_not_live}
                titleTooltip="Onboarded in the last 15 days but no orders yet"
                tomorrowIndentCount={retailerStats.tomorrow_indents_by_bucket?.onboarded_not_live}
              />
              <StatCard
                testId="stat-dormant"
                bg="bg-amber-50" border="border-amber-200"
                labelText="Dormant" iconBg="bg-amber-100" iconColor="text-amber-700"
                Icon={Moon} value={retailerStats.dormant_retailers}
                titleTooltip="Delivered before but nothing in the last 15 days"
                tomorrowIndentCount={retailerStats.tomorrow_indents_by_bucket?.dormant}
                footer={<RecentLinks bucket="dormant" color="text-amber-700" />}
              />
              <StatCard
                testId="stat-old-leads"
                bg="bg-orange-50" border="border-orange-200"
                labelText="Old Leads" iconBg="bg-orange-100" iconColor="text-orange-700"
                Icon={History} value={retailerStats.old_leads}
                titleTooltip="Onboarded more than 15 days ago and no orders yet"
                tomorrowIndentCount={retailerStats.tomorrow_indents_by_bucket?.old_leads}
                footer={<RecentLinks bucket="old_leads" color="text-orange-700" />}
              />
              <StatCard
                testId="stat-churned"
                bg="bg-gray-100" border="border-gray-300"
                labelText="Churned" iconBg="bg-gray-200" iconColor="text-gray-700"
                Icon={UserX} value={retailerStats.churned_retailers}
                tomorrowIndentCount={retailerStats.tomorrow_indents_by_bucket?.churned}
              />
              <StatCard
                testId="stat-total"
                bg="bg-blue-50" border="border-blue-200"
                labelText="Total" iconBg="bg-blue-100" iconColor="text-blue-700"
                Icon={Users} value={retailerStats.total_onboarded}
                tomorrowIndentCount={retailerStats.tomorrow_indents_by_bucket?.total}
              />
            </div>
          );
        })()}

        {/* Search */}
        <div className="relative mb-4">
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
          <Input
            placeholder={filterRole === 'retailer'
              ? 'Search by shop name, owner name, mobile or locality…'
              : 'Search by name, email, or company...'}
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="pl-9 max-w-md"
            data-testid="search-users"
          />
        </div>

        {/* Users Table */}
        <Card>
          <CardContent className="p-0">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead className="bg-gray-50 border-b">
                  <tr>
                    <th className="p-3 text-left font-medium text-gray-500 w-14">S NO</th>
                    <th className="p-3 text-left font-medium text-gray-500">USER</th>
                    <th className="p-3 text-left font-medium text-gray-500">EMAIL</th>
                    <th className="p-3 text-left font-medium text-gray-500">ROLE</th>
                    <th className="p-3 text-center font-medium text-gray-500">STATUS</th>
                    <th className="p-3 text-left font-medium text-gray-500">CONTACT</th>
                    <th className="p-3 text-left font-medium text-gray-500">COMPANY/CITY</th>
                    <th className="p-3 text-center font-medium text-gray-500">COMMISSION</th>
                    <th className="p-3 text-center font-medium text-gray-500">UPFRONT %</th>
                    {/* Two new sortable columns: Sequence Num + Onboarding
                        Date. Clicking cycles asc → desc → off. */}
                    <th
                      className="p-3 text-center font-medium text-gray-500 cursor-pointer hover:text-gray-900 select-none"
                      onClick={() => toggleRetailerSort('seq')}
                      data-testid="th-sort-seq"
                    >
                      <span className="inline-flex items-center gap-1">
                        SEQUENCE NUM
                        {retailerSort.column === 'seq' ? (
                          retailerSort.dir === 'asc' ? <ChevronUp size={12} /> : <ChevronDown size={12} />
                        ) : (
                          <span className="opacity-30 text-[10px]">↕</span>
                        )}
                      </span>
                    </th>
                    <th
                      className="p-3 text-center font-medium text-gray-500 cursor-pointer hover:text-gray-900 select-none"
                      onClick={() => toggleRetailerSort('onboarding')}
                      data-testid="th-sort-onboarding"
                    >
                      <span className="inline-flex items-center gap-1">
                        ONBOARDING DATE
                        {retailerSort.column === 'onboarding' ? (
                          retailerSort.dir === 'asc' ? <ChevronUp size={12} /> : <ChevronDown size={12} />
                        ) : (
                          <span className="opacity-30 text-[10px]">↕</span>
                        )}
                      </span>
                    </th>
                    <th className="p-3 text-center font-medium text-gray-500">REFERRAL</th>
                    <th className="p-3 text-center font-medium text-gray-500">ACTIONS</th>
                  </tr>
                </thead>
                <tbody>
                  {loading ? (
                    <tr>
                      <td colSpan={13} className="p-8 text-center text-gray-400">
                        Loading users...
                      </td>
                    </tr>
                  ) : filteredUsers.length === 0 ? (
                    <tr>
                      <td colSpan={13} className="p-8 text-center text-gray-400">
                        No users found
                      </td>
                    </tr>
                  ) : (
                    (() => {
                      // Build either the retailer-zone-grouped render or the flat
                      // render. Each user row gets a 1-based serial — global for
                      // all-tabs, per-zone for the retailer tab (user ask).
                      const renderUserRow = (user, serialNo) => {
                        const roleConfig = ROLE_CONFIG[user.role] || ROLE_CONFIG.staff;
                        const RoleIcon = roleConfig.icon;
                        return (
                        <React.Fragment key={user.id}>
                        <tr className="border-b hover:bg-gray-50" data-testid={`user-row-${user.id}`}>
                          <td className="p-3 text-gray-500 tabular-nums text-xs">{serialNo}</td>
                          <td className="p-3">
                            <div className="flex items-center gap-2">
                              <div className="w-8 h-8 rounded-full bg-[#14532D] flex items-center justify-center text-white text-xs font-medium">
                                {user.name?.charAt(0)?.toUpperCase() || '?'}
                              </div>
                              <span className="font-medium">{user.name}</span>
                            </div>
                          </td>
                          <td className="p-3 text-gray-600">{user.email}</td>
                          <td className="p-3">
                            <span className={`inline-flex items-center gap-1 px-2 py-1 rounded-full text-xs font-medium ${roleConfig.color}`}>
                              <RoleIcon size={12} />
                              {roleConfig.label}
                            </span>
                          </td>
                          <td className="p-3 text-center">
                            {user.role === 'retailer' ? (() => {
                              const s = (user.status || 'active').toLowerCase();
                              if (s === 'churned') {
                                return <span className="px-2 py-1 rounded text-xs font-medium bg-gray-200 text-gray-600">Churned</span>;
                              }
                              if (s === 'old_leads') {
                                return <span className="px-2 py-1 rounded text-xs font-medium bg-orange-100 text-orange-700" title="Portal login blocked — reactivate from the edit modal">Old Leads</span>;
                              }
                              return <span className="px-2 py-1 rounded text-xs font-medium bg-green-100 text-green-700">Active</span>;
                            })() : '-'}
                          </td>
                          <td className="p-3 text-gray-600">{user.contact || '-'}</td>
                          <td className="p-3 text-gray-600">
                            {user.role === 'field_team' 
                              ? (user.city ? `${user.city}` : '-')
                              : (user.company_name || '-')
                            }
                          </td>
                          <td className="p-3 text-center">
                            {user.role === 'retailer' ? (
                              <span className="px-2 py-1 bg-amber-100 text-amber-700 rounded text-xs font-medium">
                                {user.commission_percentage || 0}%
                              </span>
                            ) : user.role === 'field_team' ? '' : '-'}
                          </td>
                          <td className="p-3 text-center">
                            {user.role === 'retailer' ? (
                              <span className={`px-2 py-1 rounded text-xs font-medium ${
                                user.upfront_collection_percentage === 100 
                                  ? 'bg-purple-100 text-purple-700' 
                                  : 'bg-blue-100 text-blue-700'
                              }`}>
                                {user.upfront_collection_percentage ?? 50}%
                              </span>
                            ) : user.role === 'field_team' ? '' : '-'}
                          </td>
                          {/* Sequence Num + Onboarding Date (sortable). */}
                          <td className="p-3 text-center tabular-nums">
                            {user.role === 'retailer' ? (
                              user.delivery_sequence_num != null && user.delivery_sequence_num !== '' ? (
                                <span className="px-2 py-1 bg-indigo-50 text-indigo-700 rounded text-xs font-medium">
                                  {user.delivery_sequence_num}
                                </span>
                              ) : (
                                <span className="text-gray-300 text-xs">—</span>
                              )
                            ) : '-'}
                          </td>
                          <td className="p-3 text-center">
                            {user.created_at ? (
                              <span className="text-xs text-gray-700 tabular-nums">
                                {new Date(user.created_at).toLocaleDateString('en-IN', {
                                  day: '2-digit', month: 'short', year: '2-digit',
                                })}
                              </span>
                            ) : (
                              <span className="text-gray-300 text-xs">—</span>
                            )}
                          </td>
                          <td className="p-3 text-center">
                            {user.role === 'retailer' && user.referral_code ? (
                              <span className="px-2 py-1 bg-blue-100 text-blue-700 rounded text-sm font-mono font-bold">
                                {user.referral_code}
                              </span>
                            ) : user.role === 'retailer' ? (
                              <span className="text-gray-400 text-xs">Not set</span>
                            ) : user.role === 'field_team' ? '' : '-'}
                          </td>
                          <td className="p-3">
                            <div className="flex items-center justify-center gap-1">
                              {/* Expand button for retailers */}
                              {user.role === 'retailer' && (
                                <Button
                                  variant="ghost"
                                  size="sm"
                                  onClick={() => toggleRowExpanded(user.id)}
                                  className="h-8 w-8 p-0"
                                  data-testid={`expand-user-${user.id}`}
                                >
                                  {expandedRows[user.id] ? (
                                    <ChevronUp size={14} className="text-gray-600" />
                                  ) : (
                                    <ChevronDown size={14} className="text-gray-600" />
                                  )}
                                </Button>
                              )}
                              <Button
                                variant="ghost"
                                size="sm"
                                onClick={() => handleEdit(user)}
                                className="h-8 w-8 p-0"
                                data-testid={`edit-user-${user.id}`}
                              >
                                <Edit size={14} className="text-blue-600" />
                              </Button>
                              <Button
                                variant="ghost"
                                size="sm"
                                onClick={() => handleDelete(user.id)}
                                className="h-8 w-8 p-0"
                                data-testid={`delete-user-${user.id}`}
                              >
                                <Trash2 size={14} className="text-red-600" />
                              </Button>
                            </div>
                          </td>
                        </tr>
                        
                        {/* Expanded row details for retailers */}
                        {user.role === 'retailer' && expandedRows[user.id] && (
                          <tr className="bg-gray-50 border-b">
                            <td colSpan="11" className="p-4">
                              <div className="grid grid-cols-4 gap-4 text-sm">
                                <div>
                                  <span className="text-gray-500 block text-xs">Address</span>
                                  <span className="font-medium">{user.address || '-'}</span>
                                </div>
                                <div>
                                  <span className="text-gray-500 block text-xs">Area</span>
                                  <span className="font-medium">{user.area || '-'}</span>
                                </div>
                                <div>
                                  <span className="text-gray-500 block text-xs">City</span>
                                  <span className="font-medium">{user.city || '-'}</span>
                                </div>
                                <div>
                                  <span className="text-gray-500 block text-xs">State</span>
                                  <span className="font-medium">{user.state || '-'}</span>
                                </div>
                                <div>
                                  <span className="text-gray-500 block text-xs">Zone</span>
                                  <span className="font-medium">{user.zone || '-'}</span>
                                </div>
                                <div>
                                  <span className="text-gray-500 block text-xs">Shop Type</span>
                                  <span className="font-medium">
                                    {user.shop_type || '-'}
                                    {user.shop_type === 'Others' && user.shop_type_remark && (
                                      <span className="text-gray-500 text-xs ml-1">({user.shop_type_remark})</span>
                                    )}
                                  </span>
                                </div>
                                <div>
                                  <span className="text-gray-500 block text-xs">Category</span>
                                  <span className={`inline-block px-2 py-0.5 rounded text-xs font-medium ${
                                    user.category === 'Platinum' ? 'bg-purple-100 text-purple-700' :
                                    user.category === 'Gold' ? 'bg-yellow-100 text-yellow-700' :
                                    user.category === 'Silver' ? 'bg-gray-200 text-gray-700' :
                                    user.category === 'Bronze' ? 'bg-orange-100 text-orange-700' :
                                    'bg-gray-100 text-gray-600'
                                  }`}>
                                    {user.category || 'Not set'}
                                  </span>
                                </div>
                                <div>
                                  <span className="text-gray-500 block text-xs">Assigned To</span>
                                  <span className="font-medium">{getAssignedUserName(user.assigned_to)}</span>
                                </div>
                                {(user.latitude || user.longitude) && (
                                  <>
                                    <div>
                                      <span className="text-gray-500 block text-xs">Latitude</span>
                                      <span className="font-medium">{user.latitude || '-'}</span>
                                    </div>
                                    <div>
                                      <span className="text-gray-500 block text-xs">Longitude</span>
                                      <span className="font-medium">{user.longitude || '-'}</span>
                                    </div>
                                  </>
                                )}
                              </div>
                            </td>
                          </tr>
                        )}
                      </React.Fragment>
                        );
                      };
                      // Branch: retailer tab → grouped by zone with the 6
                      // lifecycle sub-groups (and an extra Locality level under
                      // Unassigned); else → flat list.
                      if (filterRole === 'retailer' && retailerZoneGroups) {
                        // Any typed search auto-opens every group so matches
                        // are visible without the admin having to click through
                        // each zone.
                        const searchActive = !!searchQuery.trim();
                        const isOpen = (key) => searchActive || !!expandedKeys[key];

                        // Shared sub-group renderer: a lifecycle header row
                        // ("Live (3)" / "New (1)" / ...) and, when open, the
                        // retailer rows underneath. `indent` controls the
                        // left-padding so sub-groups under Unassigned →
                        // Locality nest visibly.
                        const renderLifecycleBucket = (key, cfg, list, indent) => {
                          if (list.length === 0) return null;
                          const open = isOpen(key);
                          const Icon = cfg.icon;
                          return (
                            <React.Fragment key={key}>
                              <tr
                                className={`${cfg.headerBg} cursor-pointer border-b`}
                                onClick={() => toggleExpandedKey(key)}
                                data-testid={`sub-group-${key}`}
                              >
                                <td colSpan={13} className="py-1.5" style={{ paddingLeft: `${indent}px` }}>
                                  <div className="flex items-center gap-2 text-xs font-medium text-gray-700">
                                    {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                                    <Icon size={12} className="text-gray-700" />
                                    <span>{cfg.label}</span>
                                    <span className={`text-[10px] font-semibold ${cfg.badgeBg} px-1.5 py-0.5 rounded`}>
                                      {list.length}
                                    </span>
                                  </div>
                                </td>
                              </tr>
                              {open && list.map((user, idx) => renderUserRow(user, idx + 1))}
                            </React.Fragment>
                          );
                        };

                        return retailerZoneGroups.map(group => {
                          const zoneKey = group.zone;
                          const zoneExpKey = `zone:${zoneKey}`;
                          const zoneOpen = isOpen(zoneExpKey);
                          // Each zone picks its own colour from the shared
                          // palette so the Retailers tab mirrors Indent /
                          // Dispatch / Invoice colouring.
                          const bg = zoneBgClass(zoneKey);
                          return (
                            <React.Fragment key={`zg-${zoneKey}`}>
                              <tr
                                className={`${bg} cursor-pointer border-y-2 font-semibold`}
                                onClick={() => toggleExpandedKey(zoneExpKey)}
                                data-testid={`zone-group-row-${zoneKey}`}
                              >
                                <td colSpan={13} className="p-2 pl-3">
                                  <div className="flex items-center gap-2">
                                    {zoneOpen ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                                    <MapPin size={14} className="text-gray-700" />
                                    <span className="text-gray-900">{zoneKey}</span>
                                    <span className="text-xs font-normal text-gray-700 bg-white/70 px-1.5 py-0.5 rounded">
                                      {group.total} retailer{group.total === 1 ? '' : 's'}
                                    </span>
                                  </div>
                                </td>
                              </tr>
                              {zoneOpen && group.kind === 'zone' && (
                                <>
                                  {LIFECYCLE_BUCKETS.map(cfg => renderLifecycleBucket(
                                    `${zoneExpKey}:${cfg.key}`,
                                    cfg,
                                    group.buckets[cfg.key] || [],
                                    32,
                                  ))}
                                </>
                              )}
                              {zoneOpen && group.kind === 'unassigned' && group.localities.map(loc => {
                                const locExpKey = `loc:${zoneKey}:${loc.locality}`;
                                const locOpen = isOpen(locExpKey);
                                return (
                                  <React.Fragment key={locExpKey}>
                                    <tr
                                      className="bg-slate-100 hover:bg-slate-200 cursor-pointer border-b"
                                      onClick={() => toggleExpandedKey(locExpKey)}
                                      data-testid={`locality-group-row-${loc.locality}`}
                                    >
                                      <td colSpan={13} className="py-1.5" style={{ paddingLeft: '32px' }}>
                                        <div className="flex items-center gap-2 text-xs font-semibold text-slate-800">
                                          {locOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                                          <MapPin size={12} className="text-slate-600" />
                                          <span>{loc.locality}</span>
                                          <span className="text-[10px] font-medium text-slate-700 bg-white/80 px-1.5 py-0.5 rounded">
                                            {loc.total} retailer{loc.total === 1 ? '' : 's'}
                                          </span>
                                        </div>
                                      </td>
                                    </tr>
                                    {locOpen && (
                                      <>
                                        {LIFECYCLE_BUCKETS.map(cfg => renderLifecycleBucket(
                                          `${locExpKey}:${cfg.key}`,
                                          cfg,
                                          loc.buckets[cfg.key] || [],
                                          56,
                                        ))}
                                      </>
                                    )}
                                  </React.Fragment>
                                );
                              })}
                            </React.Fragment>
                          );
                        });
                      }
                      return sortedFlatUsers.map((user, idx) => renderUserRow(user, idx + 1));
                    })()
                  )}
              </tbody>
              </table>
            </div>
          </CardContent>
        </Card>
          </>
        )}

        {/* Add/Edit User Modal */}
        {showModal && (
          <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
            <div className="bg-white rounded-lg shadow-xl w-full max-w-md max-h-[90vh] overflow-y-auto">
              <div className="flex items-center justify-between p-4 border-b">
                <h3 className="text-lg font-semibold">
                  {editingUser ? 'Edit User' : 'Add New User'}
                </h3>
                <button onClick={() => setShowModal(false)} className="p-1 hover:bg-gray-100 rounded">
                  <X size={20} />
                </button>
              </div>
              
              <form onSubmit={handleSubmit} className="p-4 space-y-4">
                {/* Role Selection */}
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">Role *</label>
                  <div className="flex flex-wrap gap-2">
                    {['admin', 'staff', 'retailer', 'field_team'].map(role => {
                      const config = ROLE_CONFIG[role];
                      const RoleIcon = config.icon;
                      return (
                        <button
                          key={role}
                          type="button"
                          onClick={() => setFormData(prev => ({ ...prev, role }))}
                          className={`flex-1 min-w-[100px] flex items-center justify-center gap-1 px-3 py-2 rounded-lg border-2 transition-colors ${
                            formData.role === role 
                              ? 'border-[#14532D] bg-green-50' 
                              : 'border-gray-200 hover:border-gray-300'
                          }`}
                        >
                          <RoleIcon size={14} />
                          <span className="text-sm font-medium">{config.label}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* Name */}
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">Name *</label>
                  <Input
                    value={formData.name}
                    onChange={(e) => setFormData(prev => ({ ...prev, name: e.target.value }))}
                    placeholder="Enter full name"
                    required
                    data-testid="user-name-input"
                  />
                </div>

                {/* Email */}
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">Email *</label>
                  <div className="relative">
                    <Mail size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
                    <Input
                      type="email"
                      value={formData.email}
                      onChange={(e) => setFormData(prev => ({ ...prev, email: e.target.value }))}
                      placeholder="email@example.com"
                      className="pl-9"
                      required
                      data-testid="user-email-input"
                    />
                  </div>
                </div>

                {/* Password */}
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-1">
                    Password {editingUser ? '(leave blank to keep current)' : '*'}
                  </label>
                  <div className="relative">
                    <Input
                      type={showPassword ? 'text' : 'password'}
                      value={formData.password}
                      onChange={(e) => setFormData(prev => ({ ...prev, password: e.target.value }))}
                      placeholder={editingUser ? '••••••••' : 'Enter password'}
                      required={!editingUser}
                      data-testid="user-password-input"
                    />
                    <button
                      type="button"
                      onClick={() => setShowPassword(!showPassword)}
                      className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-600"
                    >
                      {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
                    </button>
                  </div>
                </div>

                {/* Contact (hide for field_team - they have specific fields below) */}
                {formData.role !== 'field_team' && (
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">Contact Number</label>
                    <div className="relative">
                      <Phone size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
                      <Input
                        type="tel"
                        value={formData.contact}
                        onChange={(e) => setFormData(prev => ({ ...prev, contact: e.target.value }))}
                        placeholder="Phone number"
                        className="pl-9"
                        data-testid="user-contact-input"
                      />
                    </div>
                  </div>
                )}

                {/* Company Name (show for retailer) */}
                {formData.role === 'retailer' && (
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">Company/Shop Name</label>
                    <Input
                      value={formData.company_name}
                      onChange={(e) => setFormData(prev => ({ ...prev, company_name: e.target.value }))}
                      placeholder="Enter company or shop name"
                      data-testid="user-company-input"
                    />
                  </div>
                )}

                {/* Address (show for retailer) */}
                {formData.role === 'retailer' && (
                  <div>
                    <label className="block text-sm font-medium text-gray-700 mb-1">Address</label>
                    <Input
                      value={formData.address}
                      onChange={(e) => setFormData(prev => ({ ...prev, address: e.target.value }))}
                      placeholder="Enter address"
                      data-testid="user-address-input"
                    />
                  </div>
                )}

                {/* Retailer Location Fields */}
                {formData.role === 'retailer' && (
                  <>
                    <div className="grid grid-cols-3 gap-2">
                      {/* Area is now a searchable dropdown of master
                          localities. Picking one auto-fills the zone (read
                          only below). Only pre-approved localities can be
                          selected — admins add new ones in Zones tab. */}
                      <div className="relative">
                        <label className="block text-sm font-medium text-gray-700 mb-1">Area *</label>
                        <Input
                          ref={areaInputRef}
                          value={showAreaDropdown ? areaSearch : (formData.area || '')}
                          onChange={(e) => {
                            setAreaSearch(e.target.value);
                            setShowAreaDropdown(true);
                          }}
                          onFocus={() => {
                            setAreaSearch('');
                            // Position the portal dropdown relative to the input.
                            if (areaInputRef.current) {
                              const r = areaInputRef.current.getBoundingClientRect();
                              setAreaDropdownRect({ top: r.bottom + 4, left: r.left, width: Math.max(r.width, 360) });
                            }
                            setShowAreaDropdown(true);
                          }}
                          onBlur={() => { setTimeout(() => setShowAreaDropdown(false), 150); }}
                          placeholder="Search locality…"
                          data-testid="retailer-area-input"
                          autoComplete="off"
                        />
                        {showAreaDropdown && areaDropdownRect && createPortal((
                          <div
                            style={{
                              position: 'fixed',
                              top: `${areaDropdownRect.top}px`,
                              left: `${areaDropdownRect.left}px`,
                              width: `${areaDropdownRect.width}px`,
                              zIndex: 9999,
                            }}
                            className="bg-white border border-gray-300 rounded shadow-xl max-h-56 overflow-y-auto text-sm"
                            data-testid="retailer-area-dropdown"
                          >
                            {(() => {
                              const q = (areaSearch || '').trim().toLowerCase();
                              const filtered = uniqueMasterLocalities
                                .filter(l => !q || (l.name || '').toLowerCase().includes(q))
                                .slice()
                                .sort((a, b) => (a.name || '').localeCompare(b.name || ''));
                              if (filtered.length === 0) {
                                return (
                                  <div className="py-3 px-3 text-xs text-gray-500 italic">
                                    No matching locality. Add it in the Zones tab first.
                                  </div>
                                );
                              }
                              return filtered.map(loc => (
                                <button
                                  key={loc.id}
                                  type="button"
                                  onMouseDown={(e) => {
                                    e.preventDefault();
                                    setFormData(prev => ({
                                      ...prev,
                                      area: loc.name,
                                      zone: loc.zone_name || '',
                                    }));
                                    setAreaSearch('');
                                    setShowAreaDropdown(false);
                                  }}
                                  className="w-full flex flex-col items-start gap-0.5 px-3 py-1.5 text-left hover:bg-blue-50"
                                  data-testid={`retailer-area-option-${loc.id}`}
                                >
                                  <span className="font-medium text-gray-900 text-sm whitespace-normal break-words">
                                    {loc.name}
                                  </span>
                                  {loc.zone_name ? (
                                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200 whitespace-normal break-words">
                                      {loc.zone_name}
                                    </span>
                                  ) : (
                                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200">
                                      Unassigned
                                    </span>
                                  )}
                                </button>
                              ));
                            })()}
                          </div>
                        ), document.body)}
                      </div>
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">City *</label>
                        <Input
                          value={formData.city}
                          onChange={(e) => setFormData(prev => ({ ...prev, city: e.target.value }))}
                          placeholder="City"
                          data-testid="retailer-city-input"
                        />
                      </div>
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">State *</label>
                        <Input
                          value={formData.state}
                          onChange={(e) => setFormData(prev => ({ ...prev, state: e.target.value }))}
                          placeholder="State"
                          data-testid="retailer-state-input"
                        />
                      </div>
                    </div>
                    <div className="grid grid-cols-3 gap-2">
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">Zone</label>
                        <Input
                          value={formData.zone}
                          readOnly
                          placeholder="Auto-filled from locality"
                          className="bg-gray-50 cursor-not-allowed"
                          data-testid="retailer-zone-input"
                          title="Zone is set automatically from the locality. Change the locality's zone in the Zones tab."
                        />
                      </div>
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">Latitude</label>
                        <Input
                          type="number"
                          step="any"
                          value={formData.latitude}
                          onChange={(e) => setFormData(prev => ({ ...prev, latitude: e.target.value }))}
                          placeholder="Latitude"
                          data-testid="retailer-lat-input"
                        />
                      </div>
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">Longitude</label>
                        <Input
                          type="number"
                          step="any"
                          value={formData.longitude}
                          onChange={(e) => setFormData(prev => ({ ...prev, longitude: e.target.value }))}
                          placeholder="Longitude"
                          data-testid="retailer-lng-input"
                        />
                      </div>
                    </div>

                    {/* Delivery route planning — both optional, used by the
                        route-plan builder (sequence num wins; otherwise fall
                        back to the "after this retailer" hint). */}
                    <div className="grid grid-cols-2 gap-2">
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">
                          Delivery Route Sequence Num
                          <span className="text-gray-400 font-normal text-xs ml-1">(optional, 1-100)</span>
                        </label>
                        <Input
                          type="number"
                          min={1}
                          max={100}
                          step={1}
                          value={formData.delivery_sequence_num}
                          onChange={(e) => setFormData(prev => ({ ...prev, delivery_sequence_num: e.target.value }))}
                          placeholder="Leave blank to skip"
                          data-testid="retailer-delivery-seq-input"
                        />
                      </div>
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">
                          Delivery After Retailer
                          <span className="text-gray-400 font-normal text-xs ml-1">(optional)</span>
                        </label>
                        <select
                          value={formData.delivery_after_retailer_id}
                          onChange={(e) => setFormData(prev => ({ ...prev, delivery_after_retailer_id: e.target.value }))}
                          className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-green-500 text-sm"
                          data-testid="retailer-delivery-after-select"
                        >
                          <option value="">— None —</option>
                          {users
                            .filter(u => u.role === 'retailer' && u.id !== editingUser?.id)
                            .slice()
                            .sort((a, b) => (a.company_name || a.name || '').localeCompare(b.company_name || b.name || ''))
                            .map(r => (
                              <option key={r.id} value={r.id}>
                                {(r.company_name || r.name)}{r.zone ? ` — ${r.zone}` : ''}
                              </option>
                            ))}
                        </select>
                      </div>
                    </div>
                    
                    {/* Shop Type and Category */}
                    <div className="grid grid-cols-2 gap-2">
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">Shop Type</label>
                        <select
                          value={formData.shop_type}
                          onChange={(e) => setFormData(prev => ({ ...prev, shop_type: e.target.value, shop_type_remark: e.target.value !== 'Others' ? '' : prev.shop_type_remark }))}
                          className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-green-500"
                          data-testid="retailer-shop-type-select"
                        >
                          <option value="">Select Shop Type</option>
                          <option value="Fruit Shop">Fruit Shop</option>
                          <option value="Vegetable Shop">Vegetable Shop</option>
                          <option value="Supermarket">Supermarket</option>
                          <option value="Grocery Shop">Grocery Shop</option>
                          <option value="Others">Others</option>
                        </select>
                      </div>
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">Category</label>
                        <select
                          value={formData.category}
                          onChange={(e) => setFormData(prev => ({ ...prev, category: e.target.value }))}
                          className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-green-500"
                          data-testid="retailer-category-select"
                        >
                          <option value="">Select Category</option>
                          <option value="Platinum">Platinum</option>
                          <option value="Gold">Gold</option>
                          <option value="Silver">Silver</option>
                          <option value="Bronze">Bronze</option>
                        </select>
                      </div>
                    </div>
                    
                    {/* Shop Type Remark (required if Others) */}
                    {formData.shop_type === 'Others' && (
                      <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">Shop Type Remark *</label>
                        <Input
                          value={formData.shop_type_remark}
                          onChange={(e) => setFormData(prev => ({ ...prev, shop_type_remark: e.target.value }))}
                          placeholder="Please specify the shop type"
                          data-testid="retailer-shop-remark-input"
                        />
                      </div>
                    )}
                    
                    {/* Assigned To */}
                    <div>
                      <label className="block text-sm font-medium text-gray-700 mb-1">Assigned To</label>
                      <select
                        value={formData.assigned_to}
                        onChange={(e) => setFormData(prev => ({ ...prev, assigned_to: e.target.value }))}
                        className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-green-500"
                        data-testid="retailer-assigned-to-select"
                      >
                        <option value="">Select Staff/Field Team</option>
                        {assignableUsers.map(u => (
                          <option key={u.id} value={u.id}>
                            {u.name} ({u.role === 'field_team' ? 'Field Team' : 'Staff'}{u.city ? ` - ${u.city}` : ''})
                          </option>
                        ))}
                      </select>
                    </div>
                  </>
                )}

                {/* Field Team specific fields */}
                {formData.role === 'field_team' && (
                  <>
                    <div>
                      <label className="block text-sm font-medium text-gray-700 mb-1">Contact Number *</label>
                      <div className="relative">
                        <Phone size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
                        <Input
                          type="tel"
                          value={formData.contact}
                          onChange={(e) => setFormData(prev => ({ ...prev, contact: e.target.value }))}
                          placeholder="Enter contact number"
                          className="pl-9"
                          data-testid="field-team-contact-input"
                        />
                      </div>
                    </div>
                    <div>
                      <label className="block text-sm font-medium text-gray-700 mb-1">Address *</label>
                      <Input
                        value={formData.address}
                        onChange={(e) => setFormData(prev => ({ ...prev, address: e.target.value }))}
                        placeholder="Enter full address"
                        data-testid="field-team-address-input"
                      />
                    </div>
                    <div>
                      <label className="block text-sm font-medium text-gray-700 mb-1">City *</label>
                      <Input
                        value={formData.city}
                        onChange={(e) => setFormData(prev => ({ ...prev, city: e.target.value }))}
                        placeholder="Enter city"
                        data-testid="field-team-city-input"
                      />
                    </div>
                  </>
                )}

                {/* Commission Percentage (show for retailer) */}
                {formData.role === 'retailer' && (
                  <>
                    <div>
                      <label className="block text-sm font-medium text-gray-700 mb-1">Commission %</label>
                      <div className="relative">
                        <Input
                          type="number"
                          min="0"
                          max="100"
                          step="0.5"
                          value={formData.commission_percentage === '' || formData.commission_percentage == null ? '' : formData.commission_percentage}
                          onChange={(e) => {
                            // Keep an empty string in state when the user
                            // clears the input so backspace actually blanks
                            // the field (old code collapsed "" -> 0, which
                            // left a stuck "0" prefixing further typing).
                            const raw = e.target.value;
                            setFormData(prev => ({
                              ...prev,
                              commission_percentage: raw === '' ? '' : parseFloat(raw),
                            }));
                          }}
                          placeholder="e.g., 20"
                          data-testid="user-commission-input"
                        />
                        <span className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-400 text-sm">%</span>
                      </div>
                      <p className="text-[10px] text-gray-500 mt-1">
                        Retailer pays {100 - (formData.commission_percentage || 0)}% of MRP
                      </p>
                      {editingUser && (
                        <p className="text-[10px] text-orange-600 mt-1">
                          ⚠️ Changing this will record the new rate from today. Historical dispatches keep their existing rate.
                        </p>
                      )}
                    </div>
                    
                    {/* Commission History (read-only, only when editing) */}
                    {editingUser && editingUser.commission_history && editingUser.commission_history.length > 0 && (
                      <div className="col-span-2">
                        <label className="block text-sm font-medium text-gray-700 mb-1">Commission History</label>
                        <div className="bg-gray-50 p-2 rounded border text-xs space-y-1 max-h-24 overflow-y-auto">
                          {editingUser.commission_history.map((h, idx) => (
                            <div key={idx} className="flex justify-between text-gray-600">
                              <span>{h.rate}%</span>
                              <span>{h.effective_from} to {h.effective_to || 'Present'}</span>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                    
                    {/* Status field for retailers */}
                    <div>
                      <label className="block text-sm font-medium text-gray-700 mb-1">Status</label>
                      <select
                        value={formData.status}
                        onChange={(e) => setFormData(prev => ({ ...prev, status: e.target.value }))}
                        className="w-full h-10 px-3 rounded-md border border-gray-200 text-sm"
                        data-testid="user-status-select"
                      >
                        <option value="active">Active</option>
                        <option value="old_leads">Old Leads</option>
                        <option value="churned">Churned</option>
                      </select>
                      {formData.status === 'churned' && (
                        <>
                          <p className="text-[10px] text-red-600 mt-1">
                            Churned retailers will not appear in dropdowns for new indents/dispatches
                          </p>
                          <div className="mt-2">
                            <label className="block text-xs font-medium text-gray-700 mb-1">
                              Churn remark <span className="text-red-600">*</span>
                            </label>
                            <textarea
                              value={formData.churn_remark}
                              onChange={(e) => setFormData(prev => ({ ...prev, churn_remark: e.target.value }))}
                              rows={2}
                              placeholder="Why is this retailer being marked as churned?"
                              className="w-full px-3 py-1.5 rounded-md border border-gray-200 text-xs focus:border-red-400 focus:outline-none"
                              data-testid="churn-remark-input"
                              required
                            />
                            <p className="text-[10px] text-gray-500 mt-0.5">
                              Required. Will be stored in the churn audit trail.
                            </p>
                          </div>
                        </>
                      )}
                      {formData.status === 'old_leads' && (
                        <p className="text-[10px] text-orange-600 mt-1">
                          Old Lead retailers are blocked from logging in. Set back to Active to restore access.
                        </p>
                      )}
                    </div>
                    
                    <div>
                      <label className="block text-sm font-medium text-gray-700 mb-1">Upfront Collection %</label>
                      <div className="relative">
                        <Input
                          type="number"
                          min="0"
                          max="100"
                          step="10"
                          value={formData.upfront_collection_percentage === '' || formData.upfront_collection_percentage == null ? '' : formData.upfront_collection_percentage}
                          onChange={(e) => {
                            // Keep an empty string in state on clear so the
                            // user can actually blank the field — see the
                            // Commission handler just above for the same
                            // rationale.
                            const raw = e.target.value;
                            const newValue = raw === '' ? '' : parseFloat(raw);
                            setFormData(prev => {
                              const shouldAutoFillDate = newValue === 100 && !prev.model_changed_at;
                              const todayDate = new Date().toISOString().split('T')[0];
                              return {
                                ...prev,
                                upfront_collection_percentage: newValue,
                                model_changed_at: shouldAutoFillDate ? todayDate : prev.model_changed_at
                              };
                            });
                          }}
                          placeholder="e.g., 50"
                          data-testid="user-upfront-input"
                        />
                        <span className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-400 text-sm">%</span>
                      </div>
                      <p className="text-[10px] text-gray-500 mt-1">
                        {formData.upfront_collection_percentage === 100 
                          ? '100% upfront = Auto Credit Notes on rejections' 
                          : `Collect ${formData.upfront_collection_percentage}% upfront, ${100 - (formData.upfront_collection_percentage || 50)}% on delivery`}
                      </p>
                    </div>
                    
                    {/* Model Changed At - Only show for 100% upfront retailers */}
                    {formData.upfront_collection_percentage === 100 && (
                      <div>
                        <Label className="text-xs text-gray-600">100% Upfront Effective From</Label>
                        <Input
                          type="date"
                          value={formData.model_changed_at || ''}
                          onChange={(e) => setFormData(prev => ({ ...prev, model_changed_at: e.target.value }))}
                          placeholder="YYYY-MM-DD"
                          data-testid="user-model-changed-at-input"
                        />
                        <p className="text-[10px] text-gray-500 mt-1">
                          Rejections before this date use 50% rule (reduce invoice). After this date, rejections create credit notes.
                        </p>
                      </div>
                    )}
                  </>
                )}

                {/* Actions */}
                <div className="flex gap-2 pt-4">
                  <Button
                    type="button"
                    variant="outline"
                    onClick={() => setShowModal(false)}
                    className="flex-1"
                  >
                    Cancel
                  </Button>
                  <Button
                    type="submit"
                    className="flex-1 bg-[#14532D] hover:bg-[#166534]"
                    data-testid="save-user-btn"
                  >
                    {editingUser ? 'Update User' : 'Create User'}
                  </Button>
                </div>
              </form>
            </div>
          </div>
        )}

        {/* Pending to Go Live Modal */}
        <Dialog open={showPendingToGoLiveModal} onOpenChange={setShowPendingToGoLiveModal}>
          <DialogContent className="max-w-2xl max-h-[80vh] overflow-hidden flex flex-col">
            <DialogHeader>
              <DialogTitle className="flex items-center gap-2 text-orange-700">
                <Clock size={20} />
                Pending to Go Live ({pendingToGoLiveRetailers.length})
              </DialogTitle>
            </DialogHeader>
            <p className="text-sm text-gray-500 mb-3">
              These retailers are active but have not received their first invoice yet.
            </p>
            
            {loadingPendingRetailers ? (
              <div className="flex items-center justify-center py-8">
                <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-orange-600"></div>
              </div>
            ) : pendingToGoLiveRetailers.length === 0 ? (
              <div className="text-center py-8 text-gray-500">
                <Activity size={48} className="mx-auto mb-2 text-green-500" />
                <p>All active retailers are live!</p>
              </div>
            ) : (
              <div className="overflow-y-auto flex-1">
                <table className="w-full text-sm">
                  <thead className="bg-orange-50 sticky top-0">
                    <tr>
                      <th className="p-2 text-left text-orange-700 font-medium">#</th>
                      <th className="p-2 text-left text-orange-700 font-medium">Shop Name</th>
                      <th className="p-2 text-left text-orange-700 font-medium">Contact</th>
                      <th className="p-2 text-left text-orange-700 font-medium">City</th>
                      <th className="p-2 text-left text-orange-700 font-medium">Onboarded</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pendingToGoLiveRetailers.map((retailer, idx) => (
                      <tr key={retailer.id} className="border-b hover:bg-orange-50">
                        <td className="p-2 text-gray-500">{idx + 1}</td>
                        <td className="p-2">
                          <div className="font-medium">{retailer.company_name || retailer.name}</div>
                          <div className="text-xs text-gray-500">{retailer.email}</div>
                        </td>
                        <td className="p-2 text-gray-600">{retailer.contact || '-'}</td>
                        <td className="p-2 text-gray-600">{retailer.city || '-'}</td>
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

        {/* Dormant / Old Leads "moved in last N days" modal */}
        <Dialog
          open={!!recentTransitionModal}
          onOpenChange={(open) => { if (!open) setRecentTransitionModal(null); }}
        >
          <DialogContent className="max-w-3xl max-h-[80vh] overflow-hidden flex flex-col">
            <DialogHeader>
              <DialogTitle className="flex items-center gap-2">
                {recentTransitionModal?.bucket === 'dormant' ? (
                  <Moon size={18} className="text-amber-700" />
                ) : (
                  <History size={18} className="text-orange-700" />
                )}
                <span className={recentTransitionModal?.bucket === 'dormant' ? 'text-amber-800' : 'text-orange-800'}>
                  {recentTransitionModal?.bucket === 'dormant' ? 'Dormant' : 'Old Leads'}
                  {' '}— moved in the last {recentTransitionModal?.days ?? 7} days
                  {' '}({recentTransitionRetailers.length})
                </span>
              </DialogTitle>
            </DialogHeader>

            <div className="flex items-center gap-2 mb-2">
              <span className="text-xs text-gray-500">Window:</span>
              {[7, 15].map(d => (
                <button
                  key={d}
                  type="button"
                  onClick={() => setRecentTransitionModal(prev => prev ? { ...prev, days: d } : prev)}
                  className={`text-xs px-2 py-0.5 rounded border ${
                    recentTransitionModal?.days === d
                      ? (recentTransitionModal?.bucket === 'dormant'
                          ? 'bg-amber-600 text-white border-amber-600'
                          : 'bg-orange-600 text-white border-orange-600')
                      : 'bg-white text-gray-700 border-gray-300 hover:bg-gray-50'
                  }`}
                  data-testid={`recent-transitions-window-${d}`}
                >
                  Last {d} days
                </button>
              ))}
            </div>
            <p className="text-xs text-gray-500 mb-3">
              {recentTransitionModal?.bucket === 'dormant'
                ? 'Transition date = last invoice + 15 days. These retailers slipped into Dormant in this window.'
                : 'Transition date = onboarding + 15 days. These leads crossed 15 days without an order in this window.'}
            </p>

            {loadingRecentTransitions ? (
              <div className="flex items-center justify-center py-8">
                <div className={`animate-spin rounded-full h-8 w-8 border-b-2 ${recentTransitionModal?.bucket === 'dormant' ? 'border-amber-600' : 'border-orange-600'}`}></div>
              </div>
            ) : recentTransitionRetailers.length === 0 ? (
              <div className="text-center py-8 text-gray-500 text-sm">
                No retailers moved into this bucket in the selected window.
              </div>
            ) : (
              <div className="overflow-y-auto flex-1">
                <table className="w-full text-sm">
                  <thead className={`${recentTransitionModal?.bucket === 'dormant' ? 'bg-amber-50' : 'bg-orange-50'} sticky top-0`}>
                    <tr>
                      <th className="p-2 text-left font-medium">#</th>
                      <th className="p-2 text-left font-medium">Shop</th>
                      <th className="p-2 text-left font-medium">Owner</th>
                      <th className="p-2 text-left font-medium">Mobile</th>
                      <th className="p-2 text-left font-medium">Zone / Locality</th>
                      <th className="p-2 text-left font-medium">Assigned</th>
                      <th className="p-2 text-left font-medium">Moved On</th>
                    </tr>
                  </thead>
                  <tbody>
                    {recentTransitionRetailers.map((r, idx) => (
                      <tr key={r.id} className={`border-b ${recentTransitionModal?.bucket === 'dormant' ? 'hover:bg-amber-50' : 'hover:bg-orange-50'}`}>
                        <td className="p-2 text-gray-500">{idx + 1}</td>
                        <td className="p-2">
                          <div className="font-medium">{r.company_name || r.name}</div>
                          <div className="text-xs text-gray-500">{r.email}</div>
                        </td>
                        <td className="p-2 text-gray-700">{r.name || '-'}</td>
                        <td className="p-2 text-gray-600">{r.contact || '-'}</td>
                        <td className="p-2 text-gray-700 text-xs">
                          <div>{r.zone || 'Unassigned'}</div>
                          <div className="text-gray-500">{r.area || '-'}</div>
                        </td>
                        <td className="p-2 text-gray-600 text-xs">{r.assigned_to || '-'}</td>
                        <td className="p-2 text-gray-700 text-xs">
                          {r.transition_date
                            ? new Date(r.transition_date).toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' })
                            : '-'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </DialogContent>
        </Dialog>
      </div>
    </Layout>
  );
}
