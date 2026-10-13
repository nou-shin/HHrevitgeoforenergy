#! python3
"""
MASS_AtticBoolean (EZ_AtticUnion)
---------------------------------
Per-zone boolean union of zone + attic solids. One solid out per zone in.

Rhino 8 Grasshopper Python 3 component. The same script drives two components:

    MASS_AtticBoolean   Z + R wired, single = True (default)
    MASS_AtticBoolean2  R only, single = False. Plain per-branch union of one
                        tree; every resulting solid is kept (was WNDW_Clean).

COMPONENT SETUP
    Input   Z       Brep   Access = TREE    zone solids, one branch per zone (optional)
    Input   R       Brep   Access = TREE    attic solids, same paths as Z
    Input   single  bool   Access = ITEM    consolidate to one solid per path (optional,
                                            default True)
    Input   run     bool   Access = ITEM

    Output  A     unioned solids per path. With single, exactly one per path
                  (null if the branch produced none)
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
    5. Per cluster: one whole-cluster CreateBooleanUnion. If that validates, done.
       On failure, greedy piece-by-piece merge, one attempt per piece, no retries.
    6. CONSOLIDATION: if a branch still holds more than one solid, one final union
       attempt across all of them. If that fails, the solid with the greatest
       bounding-box overlap against the ZONE input wins and the rest go to D.
       A always carries exactly one item per path. Skipped when single is False.

WHY THE ZONE INPUT MATTERS
    Clustering is by bounding-box overlap, so an attic piece whose box touches
    nothing becomes its own cluster and is emitted as its own solid. That is
    correct for genuinely detached geometry but inflates the solid count on attic
    fragments. Anchoring on the zone makes "which of these is the zone" answerable
    instead of a guess by size.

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


def prepare(b, tol):
    """One cleanup pass. Duplicated because MergeCoplanarFaces mutates in place."""
    if b is None:
        return None
    try:
        d = b.DuplicateBrep()
    except Exception:
        return None
    if d is None:
        return None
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


def validate(result, in_breps, in_vols, in_boxes, tol):
    """
    Reject a union that lost geometry. Two independent checks:
      volume must sit between the largest input and the sum of inputs
      every input bounding box must be covered by some result bounding box
    The second is what catches a union that returns successfully having quietly
    skipped a piece, since a dropped piece leaves its box uncovered.
    """
    if not result:
        return False
    if len(result) > len(in_breps):
        return False

    want_solid = all(b.IsSolid for b in in_breps)
    if want_solid and not all(r.IsSolid for r in result):
        return False

    v_res = sum(fast_volume(r) for r in result)
    v_max = max(in_vols) if in_vols else 0.0
    v_sum = sum(in_vols)
    if v_res < v_max * (1.0 - VOLUME_SLACK):
        return False
    if v_res > v_sum * (1.0 + VOLUME_SLACK):
        return False

    res_boxes = [r.GetBoundingBox(True) for r in result]
    pad = tol * 10.0
    for bb in in_boxes:
        if not any(box_contains(rb, bb, pad) for rb in res_boxes):
            return False
    return True


def merge_cluster(breps, vols, boxes, tol, log):
    """
    Fast path: one union across the whole cluster.
    Slow path: greedy accumulation, one attempt per piece, no retries.
    """
    if len(breps) == 1:
        return list(breps)

    res = run_union(breps, tol)
    if res is not None and validate(res, breps, vols, boxes, tol):
        return res

    log.append("cluster of %d failed whole-set union, falling back to sequential"
               % len(breps))

    order = sorted(range(len(breps)), key=lambda i: vols[i], reverse=True)
    remaining = list(order)
    out = []
    stranded = 0

    while remaining:
        seed = remaining.pop(0)
        acc = breps[seed]
        acc_vol = vols[seed]
        acc_box = boxes[seed]

        merged_something = True
        while merged_something and remaining:
            merged_something = False
            for pos, idx in enumerate(remaining):
                if not boxes_overlap(acc_box, boxes[idx], tol * BBOX_PAD_FACTOR):
                    continue

                pair = [acc, breps[idx]]
                pair_vols = [acc_vol, vols[idx]]
                pair_boxes = [acc_box, boxes[idx]]

                res = run_union(pair, tol)
                ok = (res is not None and len(res) == 1 and
                      validate(res, pair, pair_vols, pair_boxes, tol))

                if ok:
                    acc = res[0]
                    acc_vol = fast_volume(acc)
                    acc_box = acc.GetBoundingBox(True)
                    remaining.pop(pos)
                    merged_something = True
                    break
                else:
                    # No second attempt. Set it aside and move on.
                    out.append(breps[idx])
                    remaining.pop(pos)
                    stranded += 1
                    merged_something = True
                    break

        out.append(acc)

    if stranded:
        log.append("%d piece(s) could not be unioned, emitted unmerged" % stranded)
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

    # One last attempt across everything the branch still holds.
    res = run_union(solids, tol)
    if res is not None and len(res) == 1 and \
            validate(res, solids, vols, boxes, tol):
        log.append("consolidated %d solids into 1" % len(solids))
        return res[0], []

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


if run:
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