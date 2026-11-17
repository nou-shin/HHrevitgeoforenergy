#! python3
"""
MASS_AtticBoolean (EZ_AtticUnion)
---------------------------------
Per-zone boolean union of zone + attic solids. One solid out per zone in.

Rhino 8 Grasshopper Python 3 component. The same script drives two components:

    MASS_AtticBoolean   Z + R + mode + names wired: builds the final massing
                        from MASS_ExtrudeReader's routing (see ZONE MODES)
    MASS_AtticBoolean   Z + R wired, single = True (default), mode unwired
    MASS_AtticBoolean2  R only, single = False. Plain per-branch union of one
                        tree; every resulting solid is kept (was WNDW_Clean).

COMPONENT SETUP
    Input   Z       Brep   Access = TREE    zone solids, one branch per zone (optional)
    Input   R       Brep   Access = TREE    attic solids, same paths as Z
    Input   single  bool   Access = ITEM    consolidate to one solid per path (optional,
                                            default True). Ignored when mode is wired.
    Input   mode    str    Access = TREE    (optional) MASS_ExtrudeReader's modes
    Input   names   str    Access = TREE    (optional) MASS_ExtrudeReader's names
    Input   run     bool   Access = ITEM

    Output  A     unioned solids per path. With single, exactly one per path
                  (null if the branch produced none). With mode: the final
                  massing, see ZONE MODES.
    Output  N     with mode: the zone name of every solid in A, same paths
    Output  D     discarded geometry - fragments and unmergeable leftovers
    Output  L     per-branch log

APPROACH
    1. Branches are matched BY PATH across Z and R and processed together. A path
       in only one tree still works.
    2. One cleanup pass, measuring volume and area once and caching it.
    3. Fragment removal by relative volume and equivalent slab thickness (2V/A).
       Zone-derived breps are never dropped, only attic-derived ones.
    4. Clustering by RTree bounding-box overlap. No surface intersection is
       computed, so clusters are a superset of true adjacency.
    5. With zone geometry on the path, the attic pieces are first merged among
       themselves, then with the zone: the order that works by hand when the
       pieces share faces with each other and with the zone top.
    6. Per cluster: one whole-cluster CreateBooleanUnion. If that validates, done.
       On failure, pairwise merging that keeps going while anything merges: a
       pair that failed is tried again once either side has grown. Every union
       is tried at the document tolerance, then 10x and 0.1x of it, first on the
       cleaned-up breps and then on the untouched inputs (the cleanup itself can
       be what breaks a union), and only a result that passes validate() is
       taken. Why the last attempt failed goes to the log.
    7. CONSOLIDATION: if a branch still holds more than one solid, the same
       pairwise merge across all of them. If solids still remain, the one with
       the greatest bounding-box overlap against the ZONE input wins and the
       rest go to D. A always carries exactly one item per path. Skipped when
       single is False.

WHY THE ZONE INPUT MATTERS
    Clustering is by bounding-box overlap, so an attic piece whose box touches
    nothing becomes its own cluster and is emitted as its own solid. That is
    correct for genuinely detached geometry but inflates the solid count on attic
    fragments. Anchoring on the zone makes "which of these is the zone" answerable
    instead of a guess by size.

ZONE MODES
    With mode wired, Z is MASS_ExtrudeReader's zones and R is what Solid
    Intersection cut from its probes (the attics, or the To Roof masses), all
    on the zone paths. Per zone:
        none      the zone solid, as is
        attached  zone and attic pieces unioned into one solid
        detached  the zone, plus the attic pieces merged among themselves,
                  each on a sub-path {zone;k} named "<zone> Attic k+1"
        to_roof   the roof intersection merged into one solid with the zone's
                  name (any separate extra solids on sub-paths, "<zone> Part 2"...)
    A and N then hold exactly one solid and its name per branch, with no nulls:
    a zone that fails is left out of both, and logged. So they can be
    flattened, FMerged and SolidIntersected side by side and still pair up
    in CFG_Bake. This replaces the ATTIC PARSING cluster, the attached/detached
    culls, the second AtticBoolean and CFG_ZoneName.

TUNING
    Everything is in the CONFIG block below. REL_VOL_FRAGMENT is the one most
    likely to need adjusting: a real dormer can be well under 1% of the largest
    piece, so raise it cautiously.
"""

import Rhino
import Rhino.Geometry as rg
from System.Collections.Generic import List
from Grasshopper import DataTree

# --------------------------------------------------------------------------
# CONFIG
# --------------------------------------------------------------------------

REL_VOL_FRAGMENT = 0.001   # drop a piece under this fraction of the largest piece
MIN_THICK_FACTOR = 2.0     # drop a piece whose 2V/A is under this * doc tolerance
BBOX_PAD_FACTOR = 2.0      # bbox padding for clustering, * doc tolerance
PREMERGE_COPLANAR = True   # merge coplanar faces once before unioning
VOLUME_SLACK = 0.01        # tolerated fractional error in union volume validation
UNION_TOL_STEPS = (1.0, 10.0, 0.1)   # tolerance multipliers tried for each union


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def document_tolerance():
    try:
        t = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
        if t and t > 0:
            return t
    except Exception:
        pass
    return 0.001


def as_brep(obj):
    """Unwrap GH wrappers, Extrusions and Surfaces into a Brep."""
    if obj is None:
        return None
    if isinstance(obj, rg.Brep):
        return obj
    val = getattr(obj, "Value", None)
    if val is not None and val is not obj:
        return as_brep(val)
    if isinstance(obj, rg.Extrusion):
        return obj.ToBrep(True)
    if isinstance(obj, rg.Surface):
        return obj.ToBrep()
    return None


def fast_volume(b):
    """Brep.GetVolume skips centroid and moment computation."""
    if b is None:
        return 0.0
    try:
        return abs(b.GetVolume())
    except Exception:
        return 0.0


def fast_area(b):
    if b is None:
        return 0.0
    try:
        return abs(b.GetArea())
    except Exception:
        return 0.0


def boxes_overlap(a, b, pad):
    if a is None or b is None or not a.IsValid or not b.IsValid:
        return False
    if a.Max.X + pad < b.Min.X or b.Max.X + pad < a.Min.X:
        return False
    if a.Max.Y + pad < b.Min.Y or b.Max.Y + pad < a.Min.Y:
        return False
    if a.Max.Z + pad < b.Min.Z or b.Max.Z + pad < a.Min.Z:
        return False
    return True


def box_overlap_volume(a, b):
    """Volume of the intersection of two bounding boxes. Used to score which
    result solid corresponds to the zone."""
    if a is None or b is None or not a.IsValid or not b.IsValid:
        return 0.0
    dx = min(a.Max.X, b.Max.X) - max(a.Min.X, b.Min.X)
    dy = min(a.Max.Y, b.Max.Y) - max(a.Min.Y, b.Min.Y)
    dz = min(a.Max.Z, b.Max.Z) - max(a.Min.Z, b.Min.Z)
    if dx <= 0 or dy <= 0 or dz <= 0:
        return 0.0
    return dx * dy * dz


def box_contains(outer, inner, pad):
    if outer is None or inner is None:
        return False
    if not outer.IsValid or not inner.IsValid:
        return False
    return (inner.Min.X >= outer.Min.X - pad and inner.Max.X <= outer.Max.X + pad and
            inner.Min.Y >= outer.Min.Y - pad and inner.Max.Y <= outer.Max.Y + pad and
            inner.Min.Z >= outer.Min.Z - pad and inner.Max.Z <= outer.Max.Z + pad)


def union_boxes(boxes):
    out = rg.BoundingBox.Empty
    for bb in boxes:
        if bb is not None and bb.IsValid:
            out.Union(bb)
    return out


# id(prepared brep) -> (prepared brep, the untouched input it came from). The
# brep is kept so its id can't be reused by another object.
RAW = {}


def outward(b):
    """b, or a flipped copy if it is a solid with its normals pointing in:
    an inside-out solid makes unions fail or come out wrong."""
    try:
        if b.IsSolid and b.SolidOrientation == rg.BrepSolidOrientation.Inward:
            d = b.DuplicateBrep()
            d.Flip()
            return d
    except Exception:
        pass
    return b


def prepare(b, tol):
    """One cleanup pass. Duplicated because MergeCoplanarFaces mutates in place.
    The untouched input is kept in RAW for unions the cleanup breaks."""
    if b is None:
        return None
    try:
        d = b.DuplicateBrep()
    except Exception:
        return None
    if d is None:
        return None
    raw = outward(b)
    d = outward(d)
    if not d.IsValid:
        try:
            d.Repair(tol)
        except Exception:
            pass
    if not d.IsSolid:
        try:
            capped = d.CapPlanarHoles(tol)
            if capped is not None:
                d = capped
        except Exception:
            pass
    if PREMERGE_COPLANAR:
        try:
            d.MergeCoplanarFaces(tol)
        except Exception:
            pass
    RAW[id(d)] = (d, raw)
    return d


# --------------------------------------------------------------------------
# clustering, RTree over bounding boxes only
# --------------------------------------------------------------------------

def find_root(parent, i):
    while parent[i] != i:
        parent[i] = parent[parent[i]]
        i = parent[i]
    return i


def cluster_by_bbox(boxes, pad):
    """Union-find driven by RTree overlap queries. No surface intersection."""
    n = len(boxes)
    parent = list(range(n))
    if n < 2:
        return [[i] for i in range(n)]

    tree = rg.RTree()
    for i in range(n):
        tree.Insert(boxes[i], i)

    for i in range(n):
        query = rg.BoundingBox(boxes[i].Min, boxes[i].Max)
        query.Inflate(pad)

        hits = []

        def collect(sender, args):
            hits.append(args.Id)

        try:
            tree.Search(query, collect)
        except Exception:
            hits = [j for j in range(n) if boxes_overlap(boxes[i], boxes[j], pad)]

        ri = find_root(parent, i)
        for j in hits:
            if j == i:
                continue
            rj = find_root(parent, j)
            if ri != rj:
                parent[rj] = ri
                ri = find_root(parent, i)

    groups = {}
    for i in range(n):
        groups.setdefault(find_root(parent, i), []).append(i)
    return list(groups.values())


# --------------------------------------------------------------------------
# union with validation, single attempt
# --------------------------------------------------------------------------

def run_union(breps, tol):
    arr = List[rg.Brep]()
    for b in breps:
        arr.Add(b)
    try:
        res = rg.Brep.CreateBooleanUnion(arr, tol)
    except Exception:
        return None
    if res is None:
        return None
    out = [p for p in res if p is not None]
    return out if len(out) > 0 else None


def why_invalid(result, in_breps, in_vols, in_boxes, tol):
    """
    Why a union lost geometry, or None if it didn't. Two independent checks:
      volume must sit between the largest input and the sum of inputs
      every input bounding box must be covered by some result bounding box
    The second is what catches a union that returns successfully having quietly
    skipped a piece, since a dropped piece leaves its box uncovered.
    """
    if not result:
        return "union failed"
    if len(result) > 1:
        return "union gave %d separate solids (touching, not overlapping?)" % len(result)

    want_solid = all(b.IsSolid for b in in_breps)
    if want_solid and not all(r.IsSolid for r in result):
        return "union came out open"

    v_res = sum(fast_volume(r) for r in result)
    v_max = max(in_vols) if in_vols else 0.0
    v_sum = sum(in_vols)
    if v_res < v_max * (1.0 - VOLUME_SLACK):
        return "union lost volume (%.1f, largest input %.1f)" % (v_res, v_max)
    if v_res > v_sum * (1.0 + VOLUME_SLACK):
        return "union gained volume (%.1f, inputs %.1f)" % (v_res, v_sum)

    res_boxes = [r.GetBoundingBox(True) for r in result]
    pad = tol * 10.0
    for bb in in_boxes:
        if not any(box_contains(rb, bb, pad) for rb in res_boxes):
            return "union dropped a piece"
    return None


def validate(result, in_breps, in_vols, in_boxes, tol):
    return why_invalid(result, in_breps, in_vols, in_boxes, tol) is None


def try_union(breps, tol):
    """(one validated solid from unioning breps, None) or (None, why the
    last attempt failed). Each tolerance step on the cleaned-up breps, then
    on the untouched inputs where they differ."""
    variants = [list(breps)]
    raw = [RAW[id(b)][1] if RAW.get(id(b), (None,))[0] is b else b for b in breps]
    if any(r is not b for r, b in zip(raw, breps)):
        variants.append(raw)
    reason = "union failed"
    for variant in variants:
        vols = [fast_volume(b) for b in variant]
        boxes = [b.GetBoundingBox(True) for b in variant]
        for step in UNION_TOL_STEPS:
            res = run_union(variant, tol * step)
            reason = why_invalid(res, variant, vols, boxes, tol)
            if reason is None:
                return res[0], None
    return None, reason


def merge_all(breps, tol):
    """Union breps as far as they go. The whole set first; then pairs with
    touching boxes, largest first, starting over after every success so a
    pair that failed gets another try once either side has grown. A pair is
    never tried twice in the same state. Returns (the solids left, why the
    last pair that failed did)."""
    solids = [b for b in breps if b is not None]
    if len(solids) < 2:
        return solids, None
    whole, reason = try_union(solids, tol)
    if whole is not None:
        return [whole], None
    pad = tol * BBOX_PAD_FACTOR
    failed = set()
    merged = True
    while merged and len(solids) > 1:
        merged = False
        solids.sort(key=fast_volume, reverse=True)
        boxes = [b.GetBoundingBox(True) for b in solids]
        for i in range(len(solids)):
            for j in range(i + 1, len(solids)):
                key = (id(solids[i]), id(solids[j]))
                if key in failed or not boxes_overlap(boxes[i], boxes[j], pad):
                    continue
                res, why = try_union([solids[i], solids[j]], tol)
                if res is None:
                    failed.add(key)
                    reason = why
                    continue
                solids = [b for k, b in enumerate(solids) if k not in (i, j)] + [res]
                merged = True
                break
            if merged:
                break
    return solids, (reason if len(solids) > 1 else None)


def merge_cluster(breps, vols, boxes, tol, log):
    """Merge one cluster as far as it goes (see merge_all)."""
    if len(breps) == 1:
        return list(breps)
    out, reason = merge_all(breps, tol)
    if len(out) > 1:
        log.append("cluster of %d merged down to %d solid(s): %s" % (
            len(breps), len(out), reason))
    return out


# --------------------------------------------------------------------------
# consolidation to a single solid
# --------------------------------------------------------------------------

def consolidate(solids, zone_box, tol, log):
    """Return (chosen_solid, leftovers). A branch yields one solid, always."""
    if not solids:
        return None, []
    if len(solids) == 1:
        return solids[0], []

    vols = [fast_volume(s) for s in solids]
    boxes = [s.GetBoundingBox(True) for s in solids]

    # One last pairwise merge across everything the branch still holds.
    merged, reason = merge_all(solids, tol)
    if len(merged) == 1:
        log.append("consolidated %d solids into 1" % len(solids))
        return merged[0], []
    if len(merged) < len(solids):
        log.append("consolidated %d solids into %d" % (len(solids), len(merged)))
    solids = merged
    vols = [fast_volume(s) for s in solids]
    boxes = [s.GetBoundingBox(True) for s in solids]

    # Fall back to the zone anchor: the solid overlapping the zone input most.
    if zone_box is not None and zone_box.IsValid:
        scores = [box_overlap_volume(zone_box, b) for b in boxes]
        best = max(range(len(solids)), key=lambda i: (scores[i], vols[i]))
        reason = "zone overlap"
    else:
        best = max(range(len(solids)), key=lambda i: vols[i])
        reason = "largest volume (no zone geometry on this path)"

    leftovers = [s for i, s in enumerate(solids) if i != best]
    log.append("%d solids remained, kept 1 by %s, %d sent to D"
               % (len(solids), reason, len(leftovers)))
    return solids[best], leftovers


# --------------------------------------------------------------------------
# per-branch driver
# --------------------------------------------------------------------------

def process_branch(zone_items, attic_items, tol, single):
    """Returns (solids, discards, log). With single, solids holds at most one."""
    log = []
    discards = []

    clean = []
    is_zone = []
    for obj in zone_items:
        p = prepare(as_brep(obj), tol)
        if p is not None:
            clean.append(p)
            is_zone.append(True)
    n_zone = len(clean)
    for obj in attic_items:
        p = prepare(as_brep(obj), tol)
        if p is not None:
            clean.append(p)
            is_zone.append(False)

    zone_box = union_boxes(
        [clean[i].GetBoundingBox(True) for i in range(len(clean)) if is_zone[i]])
    if n_zone == 0 and single:
        log.append("no zone geometry on this path")

    if not clean:
        return [], [], ["empty branch"]
    if len(clean) == 1:
        return clean, [], ["single solid, passed through"]

    log.append("%d zone + %d attic piece(s) in" % (n_zone, len(clean) - n_zone))

    vols = [fast_volume(b) for b in clean]
    areas = [fast_area(b) for b in clean]
    largest = max(vols)
    big_i = vols.index(largest)
    min_thick = tol * MIN_THICK_FACTOR

    keep = []
    n_frag = 0
    for i, b in enumerate(clean):
        # Zone geometry is never a fragment, whatever its size.
        if i == big_i or is_zone[i]:
            keep.append(i)
            continue
        thick = (2.0 * vols[i] / areas[i]) if areas[i] > 0.0 else 0.0
        if (largest > 0.0 and vols[i] < REL_VOL_FRAGMENT * largest) or thick < min_thick:
            discards.append(b)
            n_frag += 1
        else:
            keep.append(i)

    if n_frag:
        log.append("removed %d attic fragment(s)" % n_frag)

    breps = [clean[i] for i in keep]
    vols = [vols[i] for i in keep]

    # Attic pieces first, among themselves, then with the zone.
    zones = [clean[i] for i in keep if is_zone[i]]
    pieces = [clean[i] for i in keep if not is_zone[i]]
    if zones and len(pieces) > 1:
        merged, reason = merge_all(pieces, tol)
        if len(merged) > 1:
            log.append("attic pieces left as %d solids: %s" % (len(merged), reason))
        if len(merged) < len(pieces):
            log.append("merged %d attic piece(s) into %d first" % (len(pieces), len(merged)))
        breps = zones + merged
        vols = [fast_volume(b) for b in breps]

    if len(breps) == 1:
        return breps, discards, log + ["single solid after filtering"]

    boxes = [b.GetBoundingBox(True) for b in breps]
    clusters = cluster_by_bbox(boxes, tol * BBOX_PAD_FACTOR)
    singles = len([c for c in clusters if len(c) == 1])
    log.append("%d piece(s) -> %d cluster(s), %d detached"
               % (len(breps), len(clusters), singles))

    solids = []
    for c in clusters:
        if len(c) == 1:
            solids.append(breps[c[0]])          # detached, no boolean attempted
            continue
        solids.extend(merge_cluster([breps[i] for i in c],
                                    [vols[i] for i in c],
                                    [boxes[i] for i in c],
                                    tol, log))

    if not single:
        log.append("%d solid(s) out" % len(solids))
        return solids, discards, log

    chosen, leftovers = consolidate(solids, zone_box, tol, log)
    discards.extend(leftovers)
    return [chosen], discards, log


# --------------------------------------------------------------------------
# zone modes (mode + names wired, from MASS_ExtrudeReader)
# --------------------------------------------------------------------------

NONE, ATTACHED, DETACHED, TO_ROOF = "none", "attached", "detached", "to_roof"


def attic_name(zone_name, i):
    """Name of the i-th (0-based) detached attic piece of a zone."""
    return "{} Attic {}".format(zone_name, i + 1)


def part_name(zone_name, i):
    """Name of the i-th (0-based) extra solid of a To Roof zone; the first
    solid keeps the zone's own name."""
    return zone_name if i == 0 else "{} Part {}".format(zone_name, i + 1)


def zone_outputs(mode, zone_name, zone_items, piece_items, merge, size, place):
    """
    What one zone contributes to the massing: [(sub, solid, name)], where
    sub is None for the zone's own path and k for the sub-path {path;k}.

    merge(zone_items, piece_items, single) -> (solids, discards, notes) is
    process_branch with the tolerance bound; size(solid) ranks solids (volume)
    and place(solid) orders them (left to right, front to back) so attic
    numbers don't change between runs. Returns (outputs, discards, notes).
    Nulls never reach the outputs: a solid that fails is left out together
    with its name, so massing and names stay in step.
    """
    zone_items = [z for z in zone_items if z is not None]
    piece_items = [p for p in piece_items if p is not None]
    notes = []
    discards = []
    zone = zone_items[0] if zone_items else None
    if len(zone_items) > 1:
        notes.append("%d zone solids on this path, kept the first" % len(zone_items))

    if mode == TO_ROOF:
        if not piece_items:
            notes.append("To Roof zone with no roof above it: left out")
            return [], discards, notes
        solids, discards, more = merge([], piece_items, False)
        notes.extend(more)
        solids = sorted([s for s in solids if s is not None], key=size, reverse=True)
        if len(solids) > 1:
            notes.append("roof intersection gave %d separate solids" % len(solids))
        return [(None if i == 0 else i, s, part_name(zone_name, i))
                for i, s in enumerate(solids)], discards, notes

    if zone is None:
        notes.append("no zone solid: left out")
        return [], discards, notes

    if mode == ATTACHED and piece_items:
        solids, discards, more = merge([zone], piece_items, True)
        notes.extend(more)
        solid = solids[0] if solids and solids[0] is not None else zone
        return [(None, solid, zone_name)], discards, notes

    out = [(None, zone, zone_name)]
    if mode == DETACHED and piece_items:
        solids, discards, more = merge([], piece_items, False)
        notes.extend(more)
        solids = sorted([s for s in solids if s is not None], key=place)
        out.extend((i, s, attic_name(zone_name, i)) for i, s in enumerate(solids))
    elif mode in (ATTACHED, DETACHED):
        notes.append("attic zone with no roof above it: zone only")
    elif piece_items:
        notes.append("%d attic piece(s) on a zone without an attic, ignored" % len(piece_items))
    return out, discards, notes


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


A = DataTree[object]()
D = DataTree[object]()
L = DataTree[object]()
N = DataTree[object]()


def tree_branches(tree):
    """path string -> (GH_Path, [items]). Tolerates a missing tree."""
    out = {}
    if tree is None:
        return out
    try:
        paths = list(tree.Paths)
    except Exception:
        return out
    for p in paths:
        try:
            out[str(p)] = (p, list(tree.Branch(p)))
        except Exception:
            out[str(p)] = (p, [])
    return out


def path_sort_key(path_str):
    """'{0;10}' -> (0, 10), so paths sort numerically ({0;2} before {0;10})."""
    return tuple(int(x) for x in path_str.strip('{}').split(';') if x.strip())


def first_item(branch_map, key, default=None):
    items = branch_map.get(key, (None, []))[1]
    for item in items:
        if item is not None:
            return str(getattr(item, "Value", item))
    return default


def solid_volume(b):
    return fast_volume(b)


def solid_place(b):
    c = b.GetBoundingBox(True).Center
    return (round(c.X, 3), round(c.Y, 3), round(c.Z, 3))


def run_modes(tol):
    """Final massing and names from MASS_ExtrudeReader's routing."""
    zone_map = tree_branches(opt('Z', None))
    piece_map = tree_branches(opt('R', None))
    mode_map = tree_branches(opt('mode', None))
    name_map = tree_branches(opt('names', None))

    def merge(zone_items, piece_items, single):
        return process_branch(zone_items, piece_items, tol, single)

    counts = {}
    n_out = 0
    for k in sorted(mode_map, key=path_sort_key):
        path = mode_map[k][0]
        mode = first_item(mode_map, k, NONE).strip().lower()
        zone_name = first_item(name_map, k, "Zone " + k)
        outputs, discards, notes = zone_outputs(
            mode, zone_name, [as_brep(z) for z in zone_map.get(k, (None, []))[1]],
            [as_brep(p) for p in piece_map.get(k, (None, []))[1]],
            merge, solid_volume, solid_place)
        counts[mode] = counts.get(mode, 0) + 1
        for sub_index, solid, name in outputs:
            out_path = path if sub_index is None else path.AppendElement(sub_index)
            A.Add(solid, out_path)
            N.Add(name, out_path)
            n_out += 1
        for d in discards:
            D.Add(d, path)
        for n in notes:
            L.Add("%s (%s): %s" % (zone_name, mode, n), path)
            if "left out" in n:
                print("!! %s: %s" % (zone_name, n))
    stray = [k for k in piece_map if k not in mode_map]
    if stray:
        print("!! %d piece branch(es) on paths with no zone: %s" % (len(stray), ", ".join(stray[:5])))
    print("Zones: %d (%s), solids out: %d" % (
        len(mode_map), ", ".join("%d %s" % (v, m) for m, v in sorted(counts.items())), n_out))


# A copied component with mode added but unwired gets an empty tree, so it
# only switches over when mode actually carries data.
if run and tree_branches(opt('mode', None)):
    run_modes(document_tolerance())
elif run:
    _tol = document_tolerance()
    _single = bool(opt('single', True))

    zone_map = tree_branches(opt('Z', None))
    attic_map = tree_branches(opt('R', None))

    # Every path in either tree gets processed. With single, each gets exactly
    # one item in A.
    keys = sorted(set(zone_map) | set(attic_map), key=path_sort_key)

    n_out = 0
    n_null = 0
    for k in keys:
        path = (zone_map.get(k) or attic_map.get(k))[0]
        zone_items = zone_map.get(k, (None, []))[1]
        attic_items = attic_map.get(k, (None, []))[1]

        solids, discards, notes = process_branch(
            zone_items, attic_items, _tol, _single)

        # In single mode a null keeps A's structure aligned with the input paths.
        if _single and not solids:
            solids = [None]
        for s in solids:
            A.Add(s, path)
            if s is None:
                n_null += 1
            else:
                n_out += 1
        for d in discards:
            D.Add(d, path)
        for n in notes:
            L.Add(n, path)

    print("Branches: %d, solids out: %d, empty: %d"
          % (len(keys), n_out, n_null))