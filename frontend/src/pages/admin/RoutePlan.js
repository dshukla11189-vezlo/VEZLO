/**
 * Route Plan Component
 * =====================
 * Daily route planning for delivery operations.
 * Features:
 * - Date picker (default today)
 * - Zone-based grouping of retailers
 * - Drag-and-drop reordering
 * - Vehicle type selection (Auto/Tempo)
 * - Save and Print functionality
 */
import React, { useState, useEffect, useCallback, useRef } from 'react';
import { Calendar, Truck, Save, Printer, RefreshCw, GripVertical, ChevronDown, ChevronUp, RotateCcw } from 'lucide-react';
import { Button } from '../../components/ui/button';
import { toast } from 'sonner';
import api from '../../utils/api';
import {
  DndContext,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
  DragOverlay,
} from '@dnd-kit/core';
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';

// Sortable Retailer Row
const SortableRetailerRow = ({ retailer, index, zoneColor, isReadOnly, onCrateChange }) => {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: retailer.retailer_id, disabled: isReadOnly });

  const hasSeq = retailer.delivery_sequence_num !== null && retailer.delivery_sequence_num !== undefined && retailer.delivery_sequence_num !== '';
  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
  };

  return (
    <tr
      ref={setNodeRef}
      style={style}
      className={`border-b hover:bg-gray-50 ${isDragging ? 'bg-blue-50' : ''} ${!hasSeq ? 'bg-red-50/60' : ''}`}
      data-testid={`route-plan-row-${retailer.retailer_id}`}
    >
      <td className="px-1 py-1 text-center">
        {!isReadOnly && (
          <button
            {...attributes}
            {...listeners}
            className="cursor-grab active:cursor-grabbing p-0.5 hover:bg-gray-200 rounded"
          >
            <GripVertical className="w-3.5 h-3.5 text-gray-400" />
          </button>
        )}
      </td>
      <td className="px-2 py-1 text-xs text-center">{index + 1}</td>
      <td className="px-2 py-1 text-xs font-medium">
        <div className="flex flex-col leading-tight">
          <span>{retailer.retailer_name}</span>
          {!hasSeq && (
            <span className="text-[10px] text-red-600 font-semibold">Sequence # missing</span>
          )}
        </div>
      </td>
      <td className="px-2 py-1 text-xs text-gray-600">{retailer.area || '-'}</td>
      <td className="px-2 py-1 text-xs text-center font-semibold">
        {hasSeq ? (
          <span className="inline-block px-1.5 py-0.5 rounded bg-blue-50 text-blue-700 border border-blue-200">
            {retailer.delivery_sequence_num}
          </span>
        ) : (
          <span className="text-red-500">—</span>
        )}
      </td>
      <td className="px-2 py-1 text-xs text-center font-semibold">{retailer.qty}</td>
      <td className="px-1 py-1 text-center">
        <input
          type="number"
          min="0"
          step="1"
          value={retailer.crate_count === null || retailer.crate_count === undefined ? '' : retailer.crate_count}
          disabled={isReadOnly}
          onChange={(e) => {
            const raw = e.target.value;
            // Empty string = blank (user hasn't decided yet). We keep this
            // distinct from 0 so the Print guard can detect it.
            const parsed = raw === '' ? null : Math.max(0, parseInt(raw, 10) || 0);
            onCrateChange(retailer.retailer_id, parsed);
          }}
          placeholder=""
          className={`w-12 h-7 text-center text-xs font-bold text-orange-600 border rounded focus:outline-none focus:ring-2 focus:ring-orange-400 ${
            isReadOnly ? 'bg-gray-100 cursor-not-allowed' : 'bg-white border-orange-200'
          }`}
          data-testid={`crate-input-${retailer.retailer_id}`}
        />
      </td>
      <td className="px-2 py-1 text-xs text-center">{retailer.assigned_to_name || 'Unassigned'}</td>
      <td className="px-2 py-1 text-xs text-center text-gray-700">
        {retailer.contact ? (
          <a
            href={`tel:${retailer.contact}`}
            className="hover:underline text-blue-700"
            onClick={(e) => e.stopPropagation()}
          >
            {retailer.contact}
          </a>
        ) : (
          <span className="text-gray-400">—</span>
        )}
      </td>
    </tr>
  );
};

// Dragging Overlay Item
const DragOverlayItem = ({ retailer }) => (
  <div className="bg-white shadow-lg rounded p-3 border-2 border-blue-400">
    <div className="flex items-center gap-3">
      <GripVertical className="w-4 h-4 text-gray-400" />
      <span className="font-medium">{retailer?.retailer_name}</span>
      <span className="text-sm text-gray-500">({retailer?.qty} qty)</span>
    </div>
  </div>
);

// Zone Card Component
const ZoneCard = ({
  zone,
  zoneIndex,
  isReadOnly,
  onVehicleChange,
  onRetailersReorder,
  onCrateChange,
  onZoneSave,
  onZonePrint,
  collapsedZones,
  toggleZoneCollapse,
  autoSaveStatus,
}) => {
  const zoneColors = {
    'Pune Central': 'bg-blue-50 border-blue-200',
    'Pune East': 'bg-green-50 border-green-200',
    'Pune South': 'bg-yellow-50 border-yellow-200',
    'Pune West': 'bg-purple-50 border-purple-200',
    'Unassigned': 'bg-gray-50 border-gray-200',
  };
  
  const headerColors = {
    'Pune Central': 'bg-blue-100',
    'Pune East': 'bg-green-100',
    'Pune South': 'bg-yellow-100',
    'Pune West': 'bg-purple-100',
    'Unassigned': 'bg-gray-100',
  };

  const bgColor = zoneColors[zone.zone_name] || 'bg-gray-50 border-gray-200';
  const headerColor = headerColors[zone.zone_name] || 'bg-gray-100';
  const isCollapsed = collapsedZones[zone.zone_name];
  const avgQty = zone.retailers.length > 0 ? Math.round(zone.total_qty / zone.retailers.length) : 0;

  return (
    <div className={`rounded-lg border-2 ${bgColor} overflow-hidden mb-4`}>
      {/* Zone Header */}
      <div
        className={`${headerColor} px-4 py-3 flex items-center justify-between cursor-pointer`}
        onClick={() => toggleZoneCollapse(zone.zone_name)}
      >
        <div className="flex items-center gap-4">
          <button className="p-1">
            {isCollapsed ? <ChevronDown className="w-5 h-5" /> : <ChevronUp className="w-5 h-5" />}
          </button>
          <h3 className="text-lg font-bold">{zone.zone_name}</h3>
          <span className="text-sm text-gray-600">
            {zone.retailers.length} retailers | {zone.total_qty} qty | {zone.total_crates} crates | <span className="font-semibold text-blue-600">{avgQty} avg/retailer</span>
          </span>
        </div>
        <div className="flex items-center gap-3" onClick={(e) => e.stopPropagation()}>
          <span className="text-sm font-medium">Suggested Vehicle:</span>
          <select
            value={zone.vehicle_type}
            onChange={(e) => onVehicleChange(zoneIndex, e.target.value)}
            disabled={isReadOnly}
            className={`px-3 py-1.5 rounded-lg border font-semibold ${
              zone.vehicle_type === 'Auto'
                ? 'bg-green-100 border-green-300 text-green-800'
                : 'bg-orange-100 border-orange-300 text-orange-800'
            } ${isReadOnly ? 'cursor-not-allowed opacity-70' : 'cursor-pointer'}`}
          >
            <option value="Auto">🛺 Auto</option>
            <option value="Tempo">🚛 Tempo</option>
          </select>
          <Button
            variant="outline"
            size="sm"
            onClick={() => onZonePrint(zoneIndex)}
            disabled={zone.retailers.length === 0}
            className="h-8 px-3"
            data-testid={`zone-print-btn-${zone.zone_name}`}
          >
            <Printer className="w-3.5 h-3.5 mr-1.5" />
            Print
          </Button>
          <Button
            size="sm"
            onClick={() => onZoneSave(zoneIndex)}
            disabled={isReadOnly || autoSaveStatus === 'saving'}
            className="h-8 px-3 bg-green-600 hover:bg-green-700 text-white"
            data-testid={`zone-save-btn-${zone.zone_name}`}
          >
            <Save className="w-3.5 h-3.5 mr-1.5" />
            {autoSaveStatus === 'saving' ? 'Saving…' : 'Save'}
          </Button>
        </div>
      </div>

      {/* Zone Content - Retailers Table */}
      {!isCollapsed && (
        <div className="p-3">
          <table className="w-full">
            <thead>
              <tr className="bg-white/50 text-[10px] text-gray-600 uppercase">
                <th className="px-1 py-1 w-7"></th>
                <th className="px-2 py-1 text-center w-10">S.No</th>
                <th className="px-2 py-1 text-left">Retailer Name</th>
                <th className="px-2 py-1 text-left w-28">Area</th>
                <th className="px-2 py-1 text-center w-14">Seq #</th>
                <th className="px-2 py-1 text-center w-14">Qty</th>
                <th className="px-1 py-1 text-center w-16">Crates</th>
                <th className="px-2 py-1 text-center w-28">Assigned To</th>
                <th className="px-2 py-1 text-center w-24">Phone</th>
              </tr>
            </thead>
            <SortableContext
              items={zone.retailers.map(r => r.retailer_id)}
              strategy={verticalListSortingStrategy}
            >
              <tbody>
                {zone.retailers.map((retailer, idx) => (
                  <SortableRetailerRow
                    key={retailer.retailer_id}
                    retailer={retailer}
                    index={idx}
                    zoneColor={bgColor}
                    isReadOnly={isReadOnly}
                    onCrateChange={onCrateChange}
                  />
                ))}
              </tbody>
            </SortableContext>
          </table>
        </div>
      )}
    </div>
  );
};

// Main Route Plan Component
const RoutePlan = ({ userRole = 'admin' }) => {
  const [date, setDate] = useState(() => {
    const today = new Date();
    return today.toISOString().split('T')[0];
  });
  const [routePlan, setRoutePlan] = useState(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [hasChanges, setHasChanges] = useState(false);
  const [activeId, setActiveId] = useState(null);
  const [collapsedZones, setCollapsedZones] = useState({});
  // Autosave: 'idle' | 'saving' | 'saved' | 'error'
  const [autoSaveStatus, setAutoSaveStatus] = useState('idle');
  const autoSaveTimerRef = useRef(null);
  const latestPlanRef = useRef(null);

  // Keep a ref in sync with the current plan so the debounced save never
  // closes over stale state.
  useEffect(() => {
    latestPlanRef.current = routePlan;
  }, [routePlan]);

  // Clear any pending autosave on unmount.
  useEffect(() => () => {
    if (autoSaveTimerRef.current) clearTimeout(autoSaveTimerRef.current);
  }, []);

  // Check if date is historical (read-only for non-admin)
  const today = new Date().toISOString().split('T')[0];
  const isHistorical = date < today;
  const isReadOnly = isHistorical && userRole !== 'admin';

  // DnD sensors
  const sensors = useSensors(
    useSensor(PointerSensor, {
      activationConstraint: {
        distance: 8,
      },
    }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    })
  );

  // Load route plan for selected date
  const loadRoutePlan = useCallback(async (regenerate = false) => {
    setLoading(true);
    try {
      const url = regenerate 
        ? `/api/route-plan?date=${date}&regenerate=true`
        : `/api/route-plan?date=${date}`;
      const response = await api.get(url);
      setRoutePlan(response.data);
      setHasChanges(false);
      if (regenerate) {
        toast.success('Route plan regenerated from latest indent data');
      }
    } catch (error) {
      console.error('Error loading route plan:', error);
      toast.error('Failed to load route plan');
    } finally {
      setLoading(false);
    }
  }, [date]);

  useEffect(() => {
    loadRoutePlan();
  }, [loadRoutePlan]);

  // Toggle zone collapse
  const toggleZoneCollapse = (zoneName) => {
    setCollapsedZones(prev => ({
      ...prev,
      [zoneName]: !prev[zoneName]
    }));
  };

  // Handle vehicle type change
  const handleVehicleChange = (zoneIndex, newVehicle) => {
    setRoutePlan(prev => {
      const updated = { ...prev };
      updated.zones = [...updated.zones];
      updated.zones[zoneIndex] = {
        ...updated.zones[zoneIndex],
        vehicle_type: newVehicle
      };
      return updated;
    });
    setHasChanges(true);
    scheduleAutoSave();
  };

  // Handle inline crate-count edit for a retailer. `newCrateCount` is
  // either a non-negative integer OR null (blank).
  const handleCrateChange = (retailerId, newCrateCount) => {
    setRoutePlan(prev => {
      if (!prev) return prev;
      const updated = { ...prev, zones: prev.zones.map(z => ({ ...z, retailers: [...z.retailers] })) };
      for (const zone of updated.zones) {
        const idx = zone.retailers.findIndex(r => r.retailer_id === retailerId);
        if (idx !== -1) {
          zone.retailers[idx] = { ...zone.retailers[idx], crate_count: newCrateCount };
          // Zone total treats blank (null) as 0 for the chip display.
          zone.total_crates = zone.retailers.reduce((sum, r) => sum + (r.crate_count || 0), 0);
          break;
        }
      }
      return updated;
    });
    setHasChanges(true);
    scheduleAutoSave();
  };

  // Find which zone contains a retailer
  const findZoneByRetailerId = (retailerId) => {
    for (let i = 0; i < routePlan.zones.length; i++) {
      const idx = routePlan.zones[i].retailers.findIndex(r => r.retailer_id === retailerId);
      if (idx !== -1) {
        return { zoneIndex: i, retailerIndex: idx };
      }
    }
    return null;
  };

  // Handle drag start
  const handleDragStart = (event) => {
    setActiveId(event.active.id);
  };

  // Handle drag end
  const handleDragEnd = (event) => {
    const { active, over } = event;
    setActiveId(null);

    if (!over || active.id === over.id) return;

    const activeLocation = findZoneByRetailerId(active.id);
    const overLocation = findZoneByRetailerId(over.id);

    if (!activeLocation || !overLocation) return;

    setRoutePlan(prev => {
      const updated = { ...prev };
      updated.zones = updated.zones.map(z => ({ ...z, retailers: [...z.retailers] }));

      if (activeLocation.zoneIndex === overLocation.zoneIndex) {
        // Same zone - reorder
        const zone = updated.zones[activeLocation.zoneIndex];
        zone.retailers = arrayMove(
          zone.retailers,
          activeLocation.retailerIndex,
          overLocation.retailerIndex
        );
        // Update order numbers
        zone.retailers.forEach((r, i) => r.order = i + 1);
      } else {
        // Different zones - move retailer
        const sourceZone = updated.zones[activeLocation.zoneIndex];
        const destZone = updated.zones[overLocation.zoneIndex];
        const [movedRetailer] = sourceZone.retailers.splice(activeLocation.retailerIndex, 1);
        destZone.retailers.splice(overLocation.retailerIndex, 0, movedRetailer);
        
        // Update order numbers and totals
        sourceZone.retailers.forEach((r, i) => r.order = i + 1);
        destZone.retailers.forEach((r, i) => r.order = i + 1);
        
        // Recalculate zone totals
        sourceZone.total_qty = sourceZone.retailers.reduce((sum, r) => sum + r.qty, 0);
        sourceZone.total_crates = sourceZone.retailers.reduce((sum, r) => sum + r.crate_count, 0);
        destZone.total_qty = destZone.retailers.reduce((sum, r) => sum + r.qty, 0);
        destZone.total_crates = destZone.retailers.reduce((sum, r) => sum + r.crate_count, 0);
      }

      return updated;
    });
    setHasChanges(true);
    scheduleAutoSave();
  };

  // Get the active retailer for drag overlay
  const getActiveRetailer = () => {
    if (!activeId || !routePlan) return null;
    for (const zone of routePlan.zones) {
      const retailer = zone.retailers.find(r => r.retailer_id === activeId);
      if (retailer) return retailer;
    }
    return null;
  };

  // Debounced autosave. Fires 1 second after the last change.
  const scheduleAutoSave = useCallback(() => {
    if (isReadOnly) return;
    if (autoSaveTimerRef.current) clearTimeout(autoSaveTimerRef.current);
    autoSaveTimerRef.current = setTimeout(() => {
      runAutoSave();
    }, 1000);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isReadOnly]);

  const runAutoSave = async () => {
    const plan = latestPlanRef.current;
    if (!plan) return;
    setAutoSaveStatus('saving');
    try {
      await api.post('/api/route-plan', {
        date: plan.date,
        zones: plan.zones,
      });
      setHasChanges(false);
      setAutoSaveStatus('saved');
      // Flip back to idle after 1.5s so the "Saved" chip doesn't linger.
      setTimeout(() => setAutoSaveStatus(prev => (prev === 'saved' ? 'idle' : prev)), 1500);
    } catch (error) {
      console.error('Autosave failed:', error);
      setAutoSaveStatus('error');
      toast.error('Auto-save failed — click Save to retry');
    }
  };

  // Save route plan (manual Save button). Reloads from server to pick up
  // any server-side transforms.
  const handleSave = async () => {
    if (!routePlan) return;
    // Cancel any in-flight debounced save so we don't double-write.
    if (autoSaveTimerRef.current) clearTimeout(autoSaveTimerRef.current);

    setSaving(true);
    try {
      await api.post('/api/route-plan', {
        date: routePlan.date,
        zones: routePlan.zones,
      });
      toast.success('Route plan saved successfully');
      setHasChanges(false);
      setAutoSaveStatus('idle');
      loadRoutePlan(); // Reload to get server state
    } catch (error) {
      console.error('Error saving route plan:', error);
      toast.error(error.response?.data?.detail || 'Failed to save route plan');
    } finally {
      setSaving(false);
    }
  };

  // Save fired from a zone header. Same payload as handleSave but with a
  // zone-specific toast ("Pune East saved").
  const handleZoneSave = async (zoneIndex) => {
    if (!routePlan) return;
    if (autoSaveTimerRef.current) clearTimeout(autoSaveTimerRef.current);
    const zoneName = routePlan.zones[zoneIndex]?.zone_name || 'Zone';
    setSaving(true);
    setAutoSaveStatus('saving');
    try {
      await api.post('/api/route-plan', {
        date: routePlan.date,
        zones: routePlan.zones,
      });
      toast.success(`${zoneName} saved`);
      setHasChanges(false);
      setAutoSaveStatus('saved');
      setTimeout(() => setAutoSaveStatus(prev => (prev === 'saved' ? 'idle' : prev)), 1500);
    } catch (error) {
      console.error('Zone save failed:', error);
      setAutoSaveStatus('error');
      toast.error(error.response?.data?.detail || 'Failed to save zone');
    } finally {
      setSaving(false);
    }
  };

  // Returns the list of retailer names in `zones` whose crate count is
  // still blank (null/undefined). 0 is treated as a valid explicit value.
  const findRetailersWithBlankCrates = (zones) => {
    const blank = [];
    for (const z of zones) {
      for (const r of z.retailers) {
        if (r.crate_count === null || r.crate_count === undefined) {
          blank.push(`${r.retailer_name} (${z.zone_name})`);
        }
      }
    }
    return blank;
  };

  // Print a single zone's summary table (current zone only).
  const handleZonePrint = (zoneIndex) => {
    if (!routePlan) return;
    const zone = routePlan.zones[zoneIndex];
    if (!zone || zone.retailers.length === 0) {
      toast.error('No retailers in this zone to print');
      return;
    }
    const blank = findRetailersWithBlankCrates([zone]);
    if (blank.length > 0) {
      const preview = blank.slice(0, 3).join(', ');
      const extra = blank.length > 3 ? ` and ${blank.length - 3} more` : '';
      toast.error(`Fill crate count before printing — blank for: ${preview}${extra}`);
      return;
    }
    const content = buildPrintHtml(routePlan.date, [zone]);
    openPrintWindow(content);
  };

  // Shared print-HTML builder (used by the global "Print" button and by
  // each zone's own "Print" button). Pass a subset of zones to print just
  // those zones.
  const buildPrintHtml = (planDate, zones) => {
    const grandRetailers = zones.reduce((s, z) => s + z.retailers.length, 0);
    const grandQty = zones.reduce((s, z) => s + z.total_qty, 0);
    const grandCrates = zones.reduce((s, z) => s + (z.total_crates || 0), 0);
    return `
      <!DOCTYPE html>
      <html>
      <head>
        <title>Route Plan - ${planDate}</title>
        <style>
          body { font-family: Arial, sans-serif; padding: 20px; }
          h1 { text-align: center; margin-bottom: 5px; }
          .date { text-align: center; color: #666; margin-bottom: 20px; }
          .zone { margin-bottom: 30px; page-break-inside: avoid; }
          .zone-header { background: #f0f0f0; padding: 10px; margin-bottom: 10px; border-radius: 5px; }
          .zone-header h2 { margin: 0; display: inline; }
          .vehicle { float: right; font-weight: bold; padding: 5px 15px; border-radius: 4px; }
          .vehicle.auto { background: #d1fae5; color: #065f46; }
          .vehicle.tempo { background: #fed7aa; color: #9a3412; }
          table { width: 100%; border-collapse: collapse; }
          th, td { border: 1px solid #ddd; padding: 8px; text-align: left; }
          th { background: #f5f5f5; }
          .center { text-align: center; }
          .total-row { font-weight: bold; background: #f9f9f9; }
          @media print {
            .zone { page-break-inside: avoid; }
          }
        </style>
      </head>
      <body>
        <h1>Route Plan</h1>
        <div class="date">${new Date(planDate).toLocaleDateString('en-IN', { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' })}</div>

        ${zones.map(zone => `
          <div class="zone">
            <div class="zone-header">
              <h2>${zone.zone_name}</h2>
              <span class="vehicle ${zone.vehicle_type.toLowerCase()}">${zone.vehicle_type === 'Auto' ? '🛺' : '🚛'} ${zone.vehicle_type}</span>
            </div>
            <table>
              <thead>
                <tr>
                  <th class="center" style="width: 40px">S.No</th>
                  <th>Retailer Name</th>
                  <th>Area</th>
                  <th class="center" style="width: 50px">Seq #</th>
                  <th class="center" style="width: 50px">Qty</th>
                  <th class="center" style="width: 60px">Crates</th>
                  <th>Assigned To</th>
                  <th style="width: 90px">Phone</th>
                </tr>
              </thead>
              <tbody>
                ${zone.retailers.map((r, i) => `
                  <tr${(r.delivery_sequence_num === null || r.delivery_sequence_num === undefined || r.delivery_sequence_num === '') ? ' style="background:#FEF2F2"' : ''}>
                    <td class="center">${i + 1}</td>
                    <td>${r.retailer_name}${(r.delivery_sequence_num === null || r.delivery_sequence_num === undefined || r.delivery_sequence_num === '') ? '<br/><span style="color:#DC2626;font-size:10px;font-weight:600">Sequence # missing</span>' : ''}</td>
                    <td>${r.area || '-'}</td>
                    <td class="center">${(r.delivery_sequence_num !== null && r.delivery_sequence_num !== undefined && r.delivery_sequence_num !== '') ? r.delivery_sequence_num : '—'}</td>
                    <td class="center">${r.qty}</td>
                    <td class="center">${r.crate_count !== null && r.crate_count !== undefined ? r.crate_count : ''}</td>
                    <td>${r.assigned_to_name || 'Unassigned'}</td>
                    <td>${r.contact || '—'}</td>
                  </tr>
                `).join('')}
                <tr class="total-row">
                  <td colspan="4">Zone Total</td>
                  <td class="center">${zone.total_qty}</td>
                  <td class="center">${zone.total_crates || 0}</td>
                  <td></td>
                  <td></td>
                </tr>
              </tbody>
            </table>
          </div>
        `).join('')}

        <div style="margin-top: 30px; padding-top: 10px; border-top: 2px solid #333;">
          <strong>Grand Total:</strong>
          ${grandRetailers} retailers |
          ${grandQty} qty |
          ${grandCrates} crates
        </div>
      </body>
      </html>
    `;
  };

  const openPrintWindow = (html) => {
    const printWindow = window.open('', '_blank');
    printWindow.document.write(html);
    printWindow.document.close();
    printWindow.focus();
    setTimeout(() => {
      printWindow.print();
    }, 250);
  };

  // Print route plan (global button - all zones)
  const handlePrint = () => {
    if (!routePlan || routePlan.zones.length === 0) {
      toast.error('No data to print');
      return;
    }
    const blank = findRetailersWithBlankCrates(routePlan.zones);
    if (blank.length > 0) {
      const preview = blank.slice(0, 3).join(', ');
      const extra = blank.length > 3 ? ` and ${blank.length - 3} more` : '';
      toast.error(`Fill crate count before printing — blank for: ${preview}${extra}`);
      return;
    }
    openPrintWindow(buildPrintHtml(routePlan.date, routePlan.zones));
  };

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3 bg-white p-4 rounded-lg shadow-sm">
        <div className="flex items-center gap-3">
          <Calendar className="w-5 h-5 text-gray-500" />
          <input
            type="date"
            value={date}
            onChange={(e) => setDate(e.target.value)}
            className="px-3 py-2 border rounded-lg focus:outline-none focus:ring-2 focus:ring-green-500"
          />
          <Button
            variant="outline"
            size="sm"
            onClick={() => loadRoutePlan(false)}
            disabled={loading}
          >
            <RefreshCw className={`w-4 h-4 mr-2 ${loading ? 'animate-spin' : ''}`} />
            Refresh
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              if (window.confirm('This will discard any saved changes and regenerate from latest indent data. Continue?')) {
                loadRoutePlan(true);
              }
            }}
            disabled={loading}
            className="text-orange-600 border-orange-300 hover:bg-orange-50"
          >
            <RotateCcw className="w-4 h-4 mr-2" />
            Regenerate
          </Button>
        </div>
        
        <div className="flex items-center gap-2">
          {isReadOnly && (
            <span className="text-sm text-amber-600 bg-amber-50 px-3 py-1 rounded">
              Historical data (read-only)
            </span>
          )}
          {!isReadOnly && autoSaveStatus === 'saving' && (
            <span className="text-sm text-blue-600 bg-blue-50 px-3 py-1 rounded" data-testid="autosave-status">
              Auto-saving…
            </span>
          )}
          {!isReadOnly && autoSaveStatus === 'saved' && (
            <span className="text-sm text-green-700 bg-green-50 px-3 py-1 rounded" data-testid="autosave-status">
              ✓ Auto-saved
            </span>
          )}
          {!isReadOnly && autoSaveStatus === 'error' && (
            <span className="text-sm text-red-700 bg-red-50 px-3 py-1 rounded" data-testid="autosave-status">
              Auto-save failed
            </span>
          )}
          {!isReadOnly && autoSaveStatus === 'idle' && hasChanges && (
            <span className="text-sm text-blue-600 bg-blue-50 px-3 py-1 rounded" data-testid="autosave-status">
              Unsaved changes
            </span>
          )}
          <Button
            variant="outline"
            size="sm"
            onClick={handlePrint}
            disabled={!routePlan || routePlan.zones.length === 0}
          >
            <Printer className="w-4 h-4 mr-2" />
            Print
          </Button>
          <Button
            size="sm"
            onClick={handleSave}
            disabled={!hasChanges || saving || isReadOnly}
            className="bg-green-600 hover:bg-green-700"
          >
            <Save className="w-4 h-4 mr-2" />
            {saving ? 'Saving...' : 'Save'}
          </Button>
        </div>
      </div>

      {/* Loading State */}
      {loading && (
        <div className="flex items-center justify-center py-12">
          <RefreshCw className="w-8 h-8 animate-spin text-gray-400" />
        </div>
      )}

      {/* No Data */}
      {!loading && routePlan && routePlan.zones.length === 0 && (
        <div className="text-center py-12 bg-white rounded-lg shadow-sm">
          <Truck className="w-12 h-12 text-gray-300 mx-auto mb-4" />
          <p className="text-gray-500">{routePlan.message || 'No route plan data for this date'}</p>
        </div>
      )}

      {/* Route Plan Content */}
      {!loading && routePlan && routePlan.zones.length > 0 && (
        <DndContext
          sensors={sensors}
          collisionDetection={closestCenter}
          onDragStart={handleDragStart}
          onDragEnd={handleDragEnd}
        >
          <div className="space-y-4">
            {/* Summary Bar */}
            <div className="bg-white p-4 rounded-lg shadow-sm flex flex-wrap items-center gap-6">
              <div className="flex items-center gap-2">
                <span className="text-gray-500">Zones:</span>
                <span className="font-bold text-lg">{routePlan.zones.length}</span>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-gray-500">Retailers:</span>
                <span className="font-bold text-lg">
                  {routePlan.zones.reduce((sum, z) => sum + z.retailers.length, 0)}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-gray-500">Total Qty:</span>
                <span className="font-bold text-lg">
                  {routePlan.zones.reduce((sum, z) => sum + z.total_qty, 0)}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-gray-500">Total Crates:</span>
                <span className="font-bold text-lg text-orange-600">
                  {routePlan.zones.reduce((sum, z) => sum + z.total_crates, 0)}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <span className="text-gray-500">Avg/Retailer:</span>
                <span className="font-bold text-lg text-blue-600">
                  {(() => {
                    const totalRetailers = routePlan.zones.reduce((sum, z) => sum + z.retailers.length, 0);
                    const totalQty = routePlan.zones.reduce((sum, z) => sum + z.total_qty, 0);
                    return totalRetailers > 0 ? Math.round(totalQty / totalRetailers) : 0;
                  })()}
                </span>
              </div>
              <div className="flex items-center gap-4 ml-auto">
                <span className="text-sm flex items-center gap-1">
                  <span className="inline-block w-3 h-3 bg-green-200 rounded"></span>
                  Auto: {routePlan.zones.filter(z => z.vehicle_type === 'Auto').length}
                </span>
                <span className="text-sm flex items-center gap-1">
                  <span className="inline-block w-3 h-3 bg-orange-200 rounded"></span>
                  Tempo: {routePlan.zones.filter(z => z.vehicle_type === 'Tempo').length}
                </span>
              </div>
            </div>

            {/* Zone Cards */}
            {routePlan.zones.map((zone, zoneIndex) => (
              <ZoneCard
                key={zone.zone_name}
                zone={zone}
                zoneIndex={zoneIndex}
                isReadOnly={isReadOnly}
                onVehicleChange={handleVehicleChange}
                onCrateChange={handleCrateChange}
                onZoneSave={handleZoneSave}
                onZonePrint={handleZonePrint}
                collapsedZones={collapsedZones}
                toggleZoneCollapse={toggleZoneCollapse}
                autoSaveStatus={autoSaveStatus}
              />
            ))}
          </div>

          <DragOverlay>
            {activeId ? <DragOverlayItem retailer={getActiveRetailer()} /> : null}
          </DragOverlay>
        </DndContext>
      )}

      {/* Help Text */}
      {!isReadOnly && routePlan && routePlan.zones.length > 0 && (
        <div className="text-xs text-gray-500 text-center">
          💡 Tip: Drag retailers to reorder within a zone or move between zones. Type the number of crates per retailer — changes auto-save after 1 second. You can also use Save/Print inside each zone header.
        </div>
      )}
    </div>
  );
};

export default RoutePlan;
