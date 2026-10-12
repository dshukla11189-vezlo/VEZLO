"""Shared helper for normalizing a packaging / variant name into a canonical
match key.

The dispatch-planning auto-allocation and the qc-packaging dedupe guard both
need to recognise that "500 gm", "500+ gm", "500gm", "Pieces of 500+ gm" and
"Packets of 500 gm" all refer to the same packaging size. The exact id match
remains the first choice everywhere; `normalize_variant_key` is only used as
a fallback / dedupe check.

Design:
- Lowercase, trim, collapse whitespace.
- Strip common free-text prefixes ("pieces of", "packets of", ...).
- Normalise unit tokens: grams/gm/g -> "gm", kgs/kg -> "kg", pcs/pc/piece/pieces -> "pc".
- Drop the "+" suffix on quantities so '500gm' == '500+gm' (per product owner call).
- Collapse the final string to a tight, lower-case form with no separators
  between the number and its unit.

Keep the display name UNCHANGED. The normalised key is only ever compared;
it never replaces what the user typed.
"""
import re


# Free-text prefixes that admins / field team type before the actual size.
# Order matters: longer phrases first so "pieces of" is removed before "of".
_PREFIX_PATTERNS = [
    r'packets?\s+of\s+',
    r'packet\s+',
    r'pkts?\s+of\s+',
    r'pkt\s+',
    r'pieces?\s+of\s+',
    r'pcs?\s+of\s+',
    r'pack\s+of\s+',
    r'pack\s+',
    r'box\s+of\s+',
    r'bag\s+of\s+',
    r'bunch\s+of\s+',
    r'carton\s+of\s+',
]

# Canonical unit tokens: everything in a group collapses to the first token.
_UNIT_SYNONYMS = [
    (['grams', 'gram', 'gms', 'gm', 'g'], 'gm'),
    (['kilograms', 'kilogram', 'kilos', 'kilo', 'kgs', 'kg'], 'kg'),
    (['pieces', 'piece', 'pcs', 'pc'], 'pc'),
    (['litres', 'litre', 'liters', 'liter', 'ltrs', 'ltr', 'lts', 'lt', 'l'], 'l'),
    (['millilitres', 'millilitre', 'milliliters', 'milliliter', 'mls', 'ml'], 'ml'),
    (['dozens', 'dozen', 'doz', 'dz'], 'dz'),
    (['bunch', 'bunches'], 'bunch'),
    (['packet', 'packets', 'pkt', 'pkts'], 'pkt'),
]


def _strip_prefixes(s: str) -> str:
    """Strip 'Pieces of' / 'Packets of' / 'Pack of' etc from the front."""
    changed = True
    # Loop so chains like "Pack of Packet of 500 gm" also collapse.
    while changed:
        changed = False
        for pat in _PREFIX_PATTERNS:
            new = re.sub(r'^' + pat, '', s, count=1)
            if new != s:
                s = new
                changed = True
    return s


def _canonicalise_units(s: str) -> str:
    """Replace unit synonyms with their canonical token. Operates on whole
    words so '5kg' and '5 kg' both match 'kg'."""
    for group, canonical in _UNIT_SYNONYMS:
        # Longest synonym first inside the group so 'gms' is tried before 'gm'
        # (otherwise 'gm' would greedily eat the 'gm' inside 'gms' and leave
        # a stray 's').
        for syn in sorted(group, key=len, reverse=True):
            if syn == canonical:
                continue
            # Match on word boundary OR right after a digit (so '500gm' works).
            pat = r'(?<![a-z])' + re.escape(syn) + r'(?![a-z])'
            s = re.sub(pat, canonical, s)
    return s


def normalize_variant_key(name: str) -> str:
    """Return a canonical match-key for a packaging / variant name.

    Examples (treat as same key):
        "500 gm"         -> "500gm"
        "500+ gm"        -> "500gm"
        "500gm"          -> "500gm"
        "500 Grams"      -> "500gm"
        "Pieces of 500+ gm" -> "500gm"
        "Packets of 500 gm" -> "500gm"
        "Pack of 1 Kg"   -> "1kg"
        "1 kilogram"     -> "1kg"
        "250-260 gm"     -> "250-260gm"
        ""               -> ""
    """
    if not name:
        return ""
    s = str(name).strip().lower()
    # Collapse all whitespace runs to a single space before anything else.
    s = re.sub(r'\s+', ' ', s)
    # Drop any leading free-text prefix (pieces of / packets of / ...).
    s = _strip_prefixes(s).strip()
    # Canonicalise unit tokens.
    s = _canonicalise_units(s)
    # Drop the "+" that admins use to mean "or more" - user call: treat as same key.
    s = s.replace('+', '')
    # Remove whitespace between a number and its unit, and collapse residual spaces.
    s = re.sub(r'(\d)\s+([a-z])', r'\1\2', s)
    s = re.sub(r'\s+', ' ', s).strip()
    # Final tidy: drop any trailing descriptive words after the quantity+unit
    # so "500 gm packet" and "500 gm" both collapse. Only strip if we can
    # cleanly identify a leading quantity+unit token - otherwise leave the
    # whole string so unusual names don't accidentally collide.
    m = re.match(r'^(\d+(?:[-.]\d+)?)(gm|kg|ml|l|pc|dz|pkt|bunch)\b', s)
    if m:
        s = m.group(1) + m.group(2)
    return s


__all__ = ["normalize_variant_key"]
