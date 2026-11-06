#! python3
import re
from collections import Counter, OrderedDict
import Rhino
import Rhino.Geometry as rg

# Final review of the massing that goes to export. Reports:
#   OVERLAP   - two zone solids share volume (one inside the other included)
#   LIKELY    - the boolean failed, but a sampled point of one zone lies
#               inside the other; inspect by eye
#   DUPLICATE - the same zone name used more than once
#   COLLIDE   - different names that become the same identifier once
#               CFG_Export sanitizes them ("Zone A" / "Zone-A" -> ...)
#   UNNAMED   - a zone with no name
#   OPEN      - a zone that is not a closed, valid solid
# Writes nothing - drop it at the end of the graph.
#
# Inputs:
# massing      - zone solids (Brep). TREE access, same as CFG_Bake.
# names        - zone names. TREE access, paired with massing by branch
#                path exactly as CFG_Bake pairs them.
# min_fraction - (optional) overlaps smaller than this fraction of the
#                smaller solid's volume are ignored. Default 0.0001 - drops
#                the zero-volume results of zones that only touch, keeps
#                anything real.
# Output:
# a - report lines
# b - overlap solids (shade these, e.g. Custom Preview red)
# c - names of every zone involved in a problem
# d - True when nothing was found
#
# NOTE ON NAMES
#   'a'-'d' are OUTPUT variables. Don't reuse them as loop variables here.


def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


try:
    TOL = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
except Exception:
    TOL = 0.001
MIN_FRACTION = float(opt('min_fraction', 0.0001))
NUDGE = TOL * 10.0          # how far sample points are pushed into a solid


def unwrap(item):
    """Grasshopper goo -> RhinoCommon object."""
    return item.Value if hasattr(item, 'Value') and not isinstance(item, str) else item


def branches(tree):
    """[(path string, [items])] for a DataTree; a plain list or single item
    is treated as one branch."""
    if tree is None:
        return []
    if hasattr(tree, 'Paths'):
        return [(str(p), [unwrap(x) for x in tree.Branch(p)]) for p in tree.Paths]
    if isinstance(tree, (list, tuple)) or (hasattr(tree, '__iter__')
                                          and not isinstance(tree, str)):
        return [("{0}", [unwrap(x) for x in tree])]
    return [("{0}", [unwrap(tree)])]


def pair_names(geo_tree, name_tree):
    """[(geometry, name or None)] in geometry order - identical to
    CFG_Bake.pair_names so both components agree on which name is whose."""
    geo_br = branches(geo_tree)
    name_br = dict(branches(name_tree))
    out = []
    if name_br and all(p in name_br for p, _ in geo_br):
        for path, items in geo_br:
            nms = name_br[path]
            for k, g in enumerate(items):
                if k < len(nms):
                    out.append((g, nms[k]))
                else:
                    out.append((g, nms[0] if len(nms) == 1 else None))
        return out
    flat_names = [n for _, items in branches(name_tree) for n in items]
    flat_geo = [g for _, items in geo_br for g in items]
    if name_br:
        print("WARNING: massing and names trees have different paths - "
              "pairing them in flattened order instead")
    for k, g in enumerate(flat_geo):
        out.append((g, flat_names[k] if k < len(flat_names) else None))
    return out


def sanitize_id(s):
    """Same rule as CFG_Export: anything but letters, digits, _ and - -> _."""
    return re.sub(r'[^A-Za-z0-9_\-]', '_', s)


def as_brep(geo):
    if isinstance(geo, rg.Brep):
        return geo
    if isinstance(geo, (rg.Extrusion, rg.Surface)):
        return geo.ToBrep()
    return None


def volume(brep):
    try:
        vmp = rg.VolumeMassProperties.Compute(brep)
        return abs(vmp.Volume) if vmp else 0.0
    except Exception:
        return 0.0


def sample_points(brep):
    """Points just inside the solid: one per face (pushed in from a point on
    the face) and one per vertex (pulled towards the centroid). Points that
    don't land inside the solid - a concave corner, say - are dropped."""
    pts = []
    for face in brep.Faces:
        try:
            dup = face.DuplicateFace(False)
            amp = rg.AreaMassProperties.Compute(dup) if dup else None
            if amp is None:
                continue
            ok, u, v = face.ClosestPoint(amp.Centroid)
            if not ok:
                continue
            n = face.NormalAt(u, v)
            if face.OrientationIsReversed:
                n.Reverse()
            pts.append(face.PointAt(u, v) - n * NUDGE)
        except Exception:
            pass
    vmp = rg.VolumeMassProperties.Compute(brep)
    if vmp:
        for vert in brep.Vertices:
            to_c = vmp.Centroid - vert.Location
            if to_c.Unitize():
                pts.append(vert.Location + to_c * NUDGE)
    return [p for p in pts if brep.IsPointInside(p, TOL, True)]


def overlap(za, zb):
    """('OVERLAP', volume, [solids]) | ('LIKELY', None, []) | None."""
    try:
        res = rg.Brep.CreateBooleanIntersection(za['brep'], zb['brep'], TOL)
    except Exception:
        res = None

    if res is not None:
        pieces = [r for r in res if r is not None]
        vol = sum(volume(r) for r in pieces)
        floor = max(MIN_FRACTION * min(za['vol'], zb['vol']), TOL ** 3)
        return ('OVERLAP', vol, pieces) if vol > floor else None

    # Boolean failed - common on solids that share split faces. Fall back
    # to testing each zone's sample points against the other.
    for src, other in ((za, zb), (zb, za)):
        for p in src['samples']:
            if other['brep'].IsPointInside(p, TOL, True):
                return ('LIKELY', None, [])
    return None


# ── Main ──────────────────────────────────────────────────────────

a, b, c = [], [], []
d = False

items = pair_names(opt('massing', None), opt('names', None))
flagged = OrderedDict()


def flag(*zone_names):
    for nm in zone_names:
        flagged[nm] = True


zones = []
for n, (geo, name) in enumerate(items):
    label = str(name).strip() if name else ""
    shown = label or "<unnamed #{}>".format(n)
    brep = as_brep(geo)
    if brep is None:
        a.append("OPEN      '{}': no Brep geometry".format(shown))
        flag(shown)
        continue
    if not label:
        a.append("UNNAMED   zone #{}".format(n))
        flag(shown)
    if not (brep.IsValid and brep.IsSolid):
        a.append("OPEN      '{}': not a closed, valid solid".format(shown))
        flag(shown)
    zones.append({'name': shown, 'raw': label, 'brep': brep,
                  'vol': volume(brep), 'bbox': brep.GetBoundingBox(True),
                  'samples': None})

# ── Names ──
counts = Counter(z['raw'] for z in zones if z['raw'])
for nm, k in counts.items():
    if k > 1:
        a.append("DUPLICATE '{}' used {} times".format(nm, k))
        flag(nm)

by_id = {}
for nm in counts:
    by_id.setdefault(sanitize_id(nm), []).append(nm)
for ident, raws in by_id.items():
    if len(raws) > 1:
        a.append("COLLIDE   {} all export as '{}'".format(
            ", ".join("'{}'".format(r) for r in raws), ident))
        flag(*raws)

# ── Intersections ──
n_pairs = 0
for ia in range(len(zones)):
    for ib in range(ia + 1, len(zones)):
        za, zb = zones[ia], zones[ib]
        if not rg.BoundingBox.Intersection(za['bbox'], zb['bbox']).IsValid:
            continue
        n_pairs += 1
        for z in (za, zb):
            if z['samples'] is None:
                z['samples'] = sample_points(z['brep'])
        found = overlap(za, zb)
        if found is None:
            continue
        kind, vol, pieces = found
        if kind == 'OVERLAP':
            a.append("OVERLAP   '{}' x '{}': {:.4f} cubic units".format(
                za['name'], zb['name'], vol))
            b.extend(pieces)
        else:
            a.append("LIKELY    '{}' x '{}': boolean failed, but one zone's "
                     "points fall inside the other - check by eye".format(
                         za['name'], zb['name']))
        flag(za['name'], zb['name'])

c = list(flagged)
d = not a
print("Checked {} zone(s), {} touching pair(s)".format(len(zones), n_pairs))
for line in a:
    print("  " + line)
if d:
    a = ["No overlaps, duplicate names or open solids found"]
    print(a[0])
