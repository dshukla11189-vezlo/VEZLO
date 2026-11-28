/**
 * ZonesPanel
 * ==========
 * Admin UI for managing Zones + the master Localities list that feeds them.
 * Rendered as the "Zones" tab inside User Management, next to Field Team.
 *
 * Shape of data:
 * - A Zone has {id, name, localities:[{id, name}], locality_count, retailer_count}.
 * - A Locality has {id, name, zone_id, zone_name}.
 * - A Locality can belong to at most one Zone (server-enforced).
 * - Saving a Zone's locality list auto-updates every retailer's `zone`
 *   field whose `area` matches one of the localities in the new list.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import api from '../../utils/api';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { Card, CardContent } from '../../components/ui/card';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../../components/ui/dialog';
import {
  Plus, Edit, Trash2, Search, MapPin, ChevronDown, ChevronRight, X,
  Check as CheckIcon, RefreshCw,
} from 'lucide-react';

export default function ZonesPanel() {
  const [zones, setZones] = useState([]);
  const [localities, setLocalities] = useState([]);
  const [loading, setLoading] = useState(true);
  const [expandedZones, setExpandedZones] = useState({});
  // Zone create/edit modal.
  const [zoneModalOpen, setZoneModalOpen] = useState(false);
  const [editingZone, setEditingZone] = useState(null);  // null = create mode
  const [zoneFormName, setZoneFormName] = useState('');
  const [zoneFormLocIds, setZoneFormLocIds] = useState([]);
  const [zoneFormSearch, setZoneFormSearch] = useState('');
  const [saving, setSaving] = useState(false);
  // Locality add inline.
  const [newLocalityName, setNewLocalityName] = useState('');
  const [newLocalityZoneId, setNewLocalityZoneId] = useState('');
  const [addingLocality, setAddingLocality] = useState(false);
  const [localitySearch, setLocalitySearch] = useState('');
  // Locality edit modal (change its zone).
  const [editLocality, setEditLocality] = useState(null);  // locality doc or null
  const [editLocalityZoneId, setEditLocalityZoneId] = useState('');
  const [savingLocality, setSavingLocality] = useState(false);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [zRes, lRes] = await Promise.all([
        api.get('/api/zones'),
        api.get('/api/master-localities'),
      ]);
      setZones(zRes.data || []);
      setLocalities(lRes.data || []);
    } catch (e) {
      console.error('Failed to load zones/localities', e);
      toast.error(e?.response?.data?.detail || 'Could not load zones.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { loadAll(); }, [loadAll]);

  const openCreateZone = () => {
    setEditingZone(null);
    setZoneFormName('');
    setZoneFormLocIds([]);
    setZoneFormSearch('');
    setZoneModalOpen(true);
  };

  const openEditZone = (zone) => {
    setEditingZone(zone);
    setZoneFormName(zone.name || '');
    setZoneFormLocIds((zone.localities || []).map(l => l.id));
    setZoneFormSearch('');
    setZoneModalOpen(true);
  };

  const toggleZoneFormLocality = (id) => {
    setZoneFormLocIds(prev => prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id]);
  };

  const submitZoneForm = async () => {
    const name = zoneFormName.trim();
    if (!name) {
      toast.error('Zone name is required.');
      return;
    }
    setSaving(true);
    try {
      if (editingZone) {
        await api.put(`/api/zones/${editingZone.id}`, {
          name,
          locality_ids: zoneFormLocIds,
        });
        toast.success(`Zone "${name}" updated.`);
      } else {
        await api.post('/api/zones', {
          name,
          locality_ids: zoneFormLocIds,
        });
        toast.success(`Zone "${name}" created.`);
      }
      setZoneModalOpen(false);
      await loadAll();
    } catch (e) {
      console.error('Failed to save zone', e);
      toast.error(e?.response?.data?.detail || 'Could not save zone.');
    } finally {
      setSaving(false);
    }
  };

  const deleteZone = async (zone) => {
    const localityCount = (zone.localities || []).length;
    const retailerCount = zone.retailer_count || 0;
    const msg = `Delete zone "${zone.name}"?\n\n` +
      (localityCount > 0 ? `• ${localityCount} localit${localityCount === 1 ? 'y' : 'ies'} will be freed back to the unassigned pool.\n` : '') +
      (retailerCount > 0 ? `• ${retailerCount} retailer${retailerCount === 1 ? '' : 's'} will lose their zone tag.\n` : '') +
      '\nThis cannot be undone.';
    if (!window.confirm(msg)) return;
    try {
      await api.delete(`/api/zones/${zone.id}`);
      toast.success(`Zone "${zone.name}" deleted.`);
      await loadAll();
    } catch (e) {
      console.error('Failed to delete zone', e);
      toast.error(e?.response?.data?.detail || 'Could not delete zone.');
    }
  };

  const addLocality = async () => {
    const name = newLocalityName.trim();
    if (!name) { toast.error('Locality name is required.'); return; }
    setAddingLocality(true);
    try {
      await api.post('/api/master-localities', {
        name,
        zone_id: newLocalityZoneId || null,
      });
      const z = zones.find(x => x.id === newLocalityZoneId);
      toast.success(`Locality "${name}" added${z ? ` to ${z.name}` : ''}.`);
      setNewLocalityName('');
      setNewLocalityZoneId('');
      await loadAll();
    } catch (e) {
      console.error('Failed to add locality', e);
      toast.error(e?.response?.data?.detail || 'Could not add locality.');
    } finally {
      setAddingLocality(false);
    }
  };

  const deleteLocality = async (loc) => {
    const msg = `Delete locality "${loc.name}"?` + (loc.zone_name ? `\n\nIt will be removed from zone "${loc.zone_name}" and every retailer whose area is "${loc.name}" will lose their zone tag.` : '');
    if (!window.confirm(msg)) return;
    try {
      await api.delete(`/api/master-localities/${loc.id}`);
      toast.success(`Locality "${loc.name}" deleted.`);
      await loadAll();
    } catch (e) {
      console.error('Failed to delete locality', e);
      toast.error(e?.response?.data?.detail || 'Could not delete locality.');
    }
  };

  // Open the "change zone" modal for a locality.
  const openEditLocality = (loc) => {
    setEditLocality(loc);
    setEditLocalityZoneId(loc.zone_id || '');
  };

  const saveEditLocality = async () => {
    if (!editLocality) return;
    setSavingLocality(true);
    try {
      // PUT accepts zone_id=null → unassign, zone_id=<id> → move, empty
      // string → unassign per the backend contract.
      await api.put(`/api/master-localities/${editLocality.id}`, {
        zone_id: editLocalityZoneId || '',
      });
      const targetZone = zones.find(z => z.id === editLocalityZoneId);
      toast.success(
        targetZone
          ? `"${editLocality.name}" moved to ${targetZone.name}. Retailers synced.`
          : `"${editLocality.name}" is now unassigned. Retailers cleared.`
      );
      setEditLocality(null);
      await loadAll();
    } catch (e) {
      console.error('Failed to update locality', e);
      toast.error(e?.response?.data?.detail || 'Could not update locality.');
    } finally {
      setSavingLocality(false);
    }
  };

  // Localities visible in the zone form picker. In create mode, show all +
  // flag which ones are already in another zone (user can move them). In
  // edit mode, same behaviour but pre-select the current ones.
  const formLocalitySearch = zoneFormSearch.trim().toLowerCase();
  const formLocalities = useMemo(() => {
    let list = localities.slice();
    if (formLocalitySearch) {
      list = list.filter(l => (l.name || '').toLowerCase().includes(formLocalitySearch));
    }
    return list.sort((a, b) => (a.name || '').localeCompare(b.name || ''));
  }, [localities, formLocalitySearch]);

  const localitySearchLc = localitySearch.trim().toLowerCase();
  const filteredLocalities = useMemo(() => {
    let list = localities.slice();
    if (localitySearchLc) {
      list = list.filter(l => (l.name || '').toLowerCase().includes(localitySearchLc));
    }
    return list.sort((a, b) => (a.name || '').localeCompare(b.name || ''));
  }, [localities, localitySearchLc]);

  const unassignedCount = localities.filter(l => !l.zone_id).length;

  return (
    <div data-testid="zones-panel" className="space-y-6">
      {/* Header + summary */}
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div>
          <h2 className="text-lg font-bold text-gray-900 flex items-center gap-2">
            <MapPin size={18} className="text-emerald-600" />
            Zones & Localities
          </h2>
          <p className="text-xs text-gray-500">
            Group localities into zones. Every retailer whose `area` matches a locality gets that zone auto-assigned.
          </p>
        </div>
        <div className="flex items-center gap-2 text-xs">
          <span className="px-2 py-1 bg-emerald-50 text-emerald-700 rounded border border-emerald-200 font-medium">
            {zones.length} zone{zones.length === 1 ? '' : 's'}
          </span>
          <span className="px-2 py-1 bg-blue-50 text-blue-700 rounded border border-blue-200 font-medium">
            {localities.length} localit{localities.length === 1 ? 'y' : 'ies'}
          </span>
          {unassignedCount > 0 && (
            <span className="px-2 py-1 bg-amber-50 text-amber-700 rounded border border-amber-200 font-medium">
              {unassignedCount} unassigned
            </span>
          )}
        </div>
      </div>

      {/* Two columns: Zones (left) + Master Localities (right) */}
      <div className="grid grid-cols-1 lg:grid-cols-5 gap-4">
        {/* ----- Zones column (wider) ----- */}
        <Card className="lg:col-span-3">
          <CardContent className="p-4">
            <div className="flex items-center justify-between mb-3">
              <h3 className="font-semibold text-gray-800">Zones</h3>
              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  variant="outline"
                  onClick={async () => {
                    try {
                      const res = await api.post('/api/master-localities/sync-retailer-zones');
                      toast.success(`${res.data?.updated ?? 0} retailer${res.data?.updated === 1 ? '' : 's'} re-synced.`);
                      await loadAll();
                    } catch (e) {
                      console.error('sync failed', e);
                      toast.error('Could not sync retailer zones.');
                    }
                  }}
                  className="border-blue-300 text-blue-700 hover:bg-blue-50"
                  data-testid="zones-sync-retailers-btn"
                  title="Reapply the current zone from every retailer's locality in one click"
                >
                  <RefreshCw size={14} className="mr-1" /> Sync Retailer Zones
                </Button>
                <Button
                  size="sm"
                  onClick={openCreateZone}
                  className="bg-emerald-600 hover:bg-emerald-700"
                  data-testid="zones-add-btn"
                >
                  <Plus size={14} className="mr-1" /> Add Zone
                </Button>
              </div>
            </div>
            {loading ? (
              <div className="py-8 text-center text-gray-400 text-sm">Loading zones…</div>
            ) : zones.length === 0 ? (
              <div className="py-8 text-center text-gray-400 text-sm">
                No zones yet. Click "Add Zone" to create your first one.
              </div>
            ) : (
              <div className="space-y-2">
                {zones.map((zone, zoneIdx) => {
                  const expanded = !!expandedZones[zone.id];
                  return (
                    <div
                      key={zone.id}
                      className="border rounded-lg bg-white"
                      data-testid={`zone-row-${zone.id}`}
                    >
                      <div
                        className="flex items-center justify-between p-3 cursor-pointer hover:bg-gray-50"
                        onClick={() => setExpandedZones(p => ({ ...p, [zone.id]: !p[zone.id] }))}
                      >
                        <div className="flex items-center gap-2 min-w-0">
                          <span className="text-xs text-gray-500 tabular-nums w-6 shrink-0">{zoneIdx + 1}.</span>
                          {expanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                          <span className="font-medium text-gray-900 truncate">{zone.name}</span>
                          <span className="text-xs px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 shrink-0">
                            {zone.locality_count} localit{zone.locality_count === 1 ? 'y' : 'ies'}
                          </span>
                          <span className="text-xs px-1.5 py-0.5 rounded bg-blue-100 text-blue-700 shrink-0">
                            {zone.retailer_count} retailer{zone.retailer_count === 1 ? '' : 's'}
                          </span>
                        </div>
                        <div className="flex items-center gap-1" onClick={e => e.stopPropagation()}>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => openEditZone(zone)}
                            className="h-8 w-8 p-0"
                            data-testid={`zone-edit-${zone.id}`}
                            title="Edit zone"
                          >
                            <Edit size={14} className="text-blue-600" />
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => deleteZone(zone)}
                            className="h-8 w-8 p-0"
                            data-testid={`zone-delete-${zone.id}`}
                            title="Delete zone"
                          >
                            <Trash2 size={14} className="text-red-600" />
                          </Button>
                        </div>
                      </div>
                      {expanded && (
                        <div className="border-t px-3 py-2 bg-gray-50">
                          {zone.localities && zone.localities.length > 0 ? (
                            <div className="flex flex-wrap gap-1.5">
                              {zone.localities.map(loc => (
                                <span
                                  key={loc.id}
                                  className="inline-flex items-center gap-1 px-2 py-0.5 bg-white border rounded text-xs text-gray-700"
                                >
                                  {loc.name}
                                </span>
                              ))}
                            </div>
                          ) : (
                            <p className="text-xs text-gray-400 italic">No localities in this zone yet.</p>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </CardContent>
        </Card>

        {/* ----- Master Localities column ----- */}
        <Card className="lg:col-span-2">
          <CardContent className="p-4">
            <div className="flex items-center justify-between mb-3">
              <h3 className="font-semibold text-gray-800">Master Localities</h3>
            </div>
            {/* Add inline */}
            <div className="space-y-2 mb-3">
              <div className="flex items-center gap-2">
                <Input
                  placeholder="New locality name…"
                  value={newLocalityName}
                  onChange={e => setNewLocalityName(e.target.value)}
                  onKeyDown={e => { if (e.key === 'Enter') addLocality(); }}
                  className="text-sm"
                  data-testid="locality-add-input"
                />
                <Button
                  size="sm"
                  onClick={addLocality}
                  disabled={addingLocality || !newLocalityName.trim()}
                  className="bg-blue-600 hover:bg-blue-700 shrink-0"
                  data-testid="locality-add-btn"
                >
                  <Plus size={14} className="mr-1" /> Add
                </Button>
              </div>
              {/* Optional zone picker — if chosen the locality lands under
                  the zone immediately in the left list. */}
              <select
                value={newLocalityZoneId}
                onChange={e => setNewLocalityZoneId(e.target.value)}
                className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 text-xs"
                data-testid="locality-add-zone-select"
              >
                <option value="">— No zone (unassigned) —</option>
                {zones
                  .slice()
                  .sort((a, b) => (a.name || '').localeCompare(b.name || ''))
                  .map(z => (
                    <option key={z.id} value={z.id}>{z.name}</option>
                  ))}
              </select>
            </div>
            <div className="relative mb-2">
              <Search size={14} className="absolute left-2 top-1/2 -translate-y-1/2 text-gray-400" />
              <Input
                placeholder="Search localities…"
                value={localitySearch}
                onChange={e => setLocalitySearch(e.target.value)}
                className="pl-7 text-xs"
              />
            </div>
            <div className="max-h-96 overflow-y-auto border rounded">
              {filteredLocalities.length === 0 ? (
                <div className="py-6 text-center text-gray-400 text-xs">
                  {localities.length === 0 ? 'No localities yet.' : 'No matches.'}
                </div>
              ) : (
                <table className="w-full text-xs">
                  <tbody>
                    {filteredLocalities.map((loc, locIdx) => (
                      <tr
                        key={loc.id}
                        className="border-b last:border-b-0 hover:bg-gray-50"
                        data-testid={`locality-row-${loc.id}`}
                      >
                        <td className="p-2 w-8 text-gray-500 tabular-nums text-xs">{locIdx + 1}.</td>
                        <td className="p-2 font-medium text-gray-900">{loc.name}</td>
                        <td className="p-2 text-right">
                          {loc.zone_name ? (
                            <span className="text-[10px] px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200">
                              {loc.zone_name}
                            </span>
                          ) : (
                            <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200">
                              Unassigned
                            </span>
                          )}
                        </td>
                        <td className="p-1 w-8">
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => openEditLocality(loc)}
                            className="h-6 w-6 p-0"
                            data-testid={`locality-edit-${loc.id}`}
                            title={`Change zone for ${loc.name}`}
                          >
                            <Edit size={12} className="text-blue-600" />
                          </Button>
                        </td>
                        <td className="p-1 w-8">
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => deleteLocality(loc)}
                            className="h-6 w-6 p-0"
                            data-testid={`locality-delete-${loc.id}`}
                            title={`Delete ${loc.name}`}
                          >
                            <Trash2 size={12} className="text-red-500" />
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </CardContent>
        </Card>
      </div>

      {/* Zone create/edit modal */}
      <Dialog open={zoneModalOpen} onOpenChange={(open) => { if (!open && !saving) setZoneModalOpen(false); }}>
        <DialogContent className="max-w-2xl max-h-[85vh] overflow-hidden flex flex-col" data-testid="zone-modal">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              {editingZone ? <Edit size={18} /> : <Plus size={18} />}
              {editingZone ? `Edit Zone: ${editingZone.name}` : 'Create New Zone'}
            </DialogTitle>
          </DialogHeader>

          <div className="space-y-4 py-2">
            <div>
              <label className="block text-sm font-medium text-gray-700 mb-1">Zone name *</label>
              <Input
                value={zoneFormName}
                onChange={e => setZoneFormName(e.target.value)}
                placeholder="e.g. Pune East 1 (Hadapsar)"
                data-testid="zone-form-name"
                autoFocus
              />
            </div>

            <div>
              <div className="flex items-center justify-between mb-1">
                <label className="block text-sm font-medium text-gray-700">
                  Localities in this zone ({zoneFormLocIds.length})
                </label>
                <span className="text-xs text-gray-500">Tick the localities that belong to this zone</span>
              </div>
              <div className="relative mb-2">
                <Search size={14} className="absolute left-2 top-1/2 -translate-y-1/2 text-gray-400" />
                <Input
                  placeholder="Search master localities…"
                  value={zoneFormSearch}
                  onChange={e => setZoneFormSearch(e.target.value)}
                  className="pl-7 text-xs"
                />
              </div>
              <div className="border rounded max-h-72 overflow-y-auto">
                {formLocalities.length === 0 ? (
                  <div className="py-6 text-center text-gray-400 text-xs">
                    {localities.length === 0
                      ? 'No master localities yet. Add some first.'
                      : 'No localities match.'}
                  </div>
                ) : (
                  <table className="w-full text-xs">
                    <tbody>
                      {formLocalities.map(loc => {
                        const checked = zoneFormLocIds.includes(loc.id);
                        const ownedByOther = loc.zone_id && loc.zone_id !== editingZone?.id;
                        return (
                          <tr
                            key={loc.id}
                            className="border-b last:border-b-0 hover:bg-gray-50 cursor-pointer"
                            onClick={() => toggleZoneFormLocality(loc.id)}
                            data-testid={`zone-form-locality-${loc.id}`}
                          >
                            <td className="p-2 w-8 text-center">
                              <div className={`inline-flex items-center justify-center w-4 h-4 rounded border ${checked ? 'bg-emerald-600 border-emerald-600' : 'bg-white border-gray-300'}`}>
                                {checked && <CheckIcon size={12} className="text-white" />}
                              </div>
                            </td>
                            <td className="p-2 font-medium text-gray-900">{loc.name}</td>
                            <td className="p-2 text-right">
                              {ownedByOther ? (
                                <span className="text-[10px] px-1.5 py-0.5 rounded bg-yellow-50 text-yellow-700 border border-yellow-200" title={`Currently in "${loc.zone_name}". Ticking will move it here.`}>
                                  In: {loc.zone_name}
                                </span>
                              ) : loc.zone_id === editingZone?.id ? (
                                <span className="text-[10px] px-1.5 py-0.5 rounded bg-blue-50 text-blue-700 border border-blue-200">
                                  Current
                                </span>
                              ) : null}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}
              </div>
              {zoneFormLocIds.some(id => {
                const l = localities.find(x => x.id === id);
                return l && l.zone_id && l.zone_id !== editingZone?.id;
              }) && (
                <p className="text-[11px] text-amber-700 mt-1">
                  Heads up: some ticked localities are currently in another zone. Saving will move them here.
                </p>
              )}
            </div>
          </div>

          <div className="flex items-center justify-end gap-2 pt-3 border-t">
            <Button
              variant="outline"
              onClick={() => setZoneModalOpen(false)}
              disabled={saving}
              data-testid="zone-modal-cancel"
            >
              <X size={14} className="mr-1" /> Cancel
            </Button>
            <Button
              onClick={submitZoneForm}
              disabled={saving || !zoneFormName.trim()}
              className="bg-emerald-600 hover:bg-emerald-700"
              data-testid="zone-modal-save"
            >
              <CheckIcon size={14} className="mr-1" />
              {saving ? 'Saving…' : (editingZone ? 'Save changes' : 'Create zone')}
            </Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* Locality "change zone" modal — admin can re-assign a single
          locality to a different zone (or detach it). Saving triggers a
          server-side retailer resync so every shop whose area matches gets
          its zone updated in one shot. */}
      <Dialog
        open={!!editLocality}
        onOpenChange={(open) => { if (!open && !savingLocality) setEditLocality(null); }}
      >
        <DialogContent className="max-w-md" data-testid="locality-edit-modal">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Edit size={18} /> Edit Locality
            </DialogTitle>
          </DialogHeader>
          {editLocality && (
            <div className="space-y-4 py-2">
              <div>
                <label className="block text-xs font-medium text-gray-600 mb-1">Locality</label>
                <div className="px-3 py-2 bg-gray-50 border rounded font-medium text-gray-900">
                  {editLocality.name}
                </div>
              </div>
              <div>
                <label className="block text-xs font-medium text-gray-600 mb-1">Zone</label>
                <select
                  value={editLocalityZoneId}
                  onChange={(e) => setEditLocalityZoneId(e.target.value)}
                  className="w-full px-3 py-2 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 text-sm"
                  data-testid="locality-edit-zone-select"
                >
                  <option value="">— No zone (unassigned) —</option>
                  {zones
                    .slice()
                    .sort((a, b) => (a.name || '').localeCompare(b.name || ''))
                    .map(z => (
                      <option key={z.id} value={z.id}>{z.name}</option>
                    ))}
                </select>
                <p className="text-[11px] text-gray-500 mt-1">
                  Changing the zone updates every retailer whose area is "{editLocality.name}" to match.
                </p>
              </div>
            </div>
          )}
          <div className="flex items-center justify-end gap-2 pt-3 border-t">
            <Button
              variant="outline"
              onClick={() => setEditLocality(null)}
              disabled={savingLocality}
              data-testid="locality-edit-cancel"
            >
              <X size={14} className="mr-1" /> Cancel
            </Button>
            <Button
              onClick={saveEditLocality}
              disabled={savingLocality}
              className="bg-emerald-600 hover:bg-emerald-700"
              data-testid="locality-edit-save"
            >
              <CheckIcon size={14} className="mr-1" />
              {savingLocality ? 'Saving…' : 'Save'}
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}
