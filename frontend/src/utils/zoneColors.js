/**
 * Deterministic zone → background colour map, shared across every
 * admin tab that groups rows by zone (Indent, Dispatch, Invoice,
 * Rejection Loss, User Management → Retailers). Keeping the mapping
 * in one place means the same zone always paints the same colour.
 *
 * Sub-zones (e.g. "Pune East 1 (Hadapsar)" vs "Pune East 2 (Keshavnagar)")
 * land on different palette slots based on the numeric suffix if present —
 * so three same-family zones never end up on identical green shades.
 */

const ZONE_FAMILY_PALETTES = {
  'Pune Central': ['bg-blue-100 border-blue-300', 'bg-sky-100 border-sky-300', 'bg-indigo-100 border-indigo-300'],
  'Pune East':    ['bg-green-100 border-green-300', 'bg-emerald-200 border-emerald-400', 'bg-lime-100 border-lime-300'],
  'Pune South':   ['bg-yellow-100 border-yellow-300', 'bg-amber-100 border-amber-300', 'bg-orange-100 border-orange-300'],
  'Pune West':    ['bg-purple-100 border-purple-300', 'bg-fuchsia-100 border-fuchsia-300', 'bg-violet-100 border-violet-300'],
  'Pune North':   ['bg-pink-100 border-pink-300', 'bg-rose-100 border-rose-300'],
};

// Hash fallback for any truly unknown zone.
const ZONE_PALETTE = [
  'bg-sky-100 border-sky-300',
  'bg-emerald-100 border-emerald-300',
  'bg-amber-100 border-amber-300',
  'bg-rose-100 border-rose-300',
  'bg-cyan-100 border-cyan-300',
  'bg-fuchsia-100 border-fuchsia-300',
  'bg-lime-100 border-lime-300',
  'bg-indigo-100 border-indigo-300',
  'bg-pink-100 border-pink-300',
  'bg-teal-100 border-teal-300',
];

const ZONE_BG = {
  'Pune Central': 'bg-blue-100 border-blue-300',
  'Pune East': 'bg-green-100 border-green-300',
  'Pune South': 'bg-yellow-100 border-yellow-300',
  'Pune West': 'bg-purple-100 border-purple-300',
  'Unassigned': 'bg-gray-100 border-gray-300',
};

export function zoneBgClass(zoneName) {
  if (!zoneName) return 'bg-gray-100 border-gray-300';
  if (ZONE_BG[zoneName]) return ZONE_BG[zoneName];
  const famMatch = zoneName.match(/^(Pune\s+(?:Central|East|South|West|North))/i);
  if (famMatch) {
    const family = famMatch[1].replace(/\s+/g, ' ').trim();
    const palette = ZONE_FAMILY_PALETTES[family];
    if (palette && palette.length) {
      const numMatch = zoneName.match(/\b(\d+)\b/);
      const idx = numMatch
        ? Math.max(0, Math.min(palette.length - 1, parseInt(numMatch[1], 10) - 1))
        : 0;
      return palette[idx];
    }
  }
  let hash = 0;
  for (let i = 0; i < zoneName.length; i += 1) {
    hash = (hash * 31 + zoneName.charCodeAt(i)) | 0;
  }
  return ZONE_PALETTE[Math.abs(hash) % ZONE_PALETTE.length];
}
