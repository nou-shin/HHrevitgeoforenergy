"""
EZ_AtticUnion
-------------
Per-zone boolean union of attic solids. Single attempt per union, no retries.

GHPython (IronPython 2.7) component.

COMPONENT SETUP
    Input   G     Brep   Access = TREE    attic solids, one branch per zone
    Input   run   bool   Access = ITEM

    Output  A     unioned solids, same paths as input
    Output  F     discarded fragments, same paths (bake to inspect)
    Output  L     per-branch log

APPROACH
    1. One cleanup pass per branch, measuring volume and area once and caching it.
    2. Fragment removal by relative volume and by equivalent slab thickness (2V/A).
    3. Clustering by RTree bounding-box overlap. No surface intersection is computed,
       so clusters are a superset of true adjacency. Singleton clusters are detached
       geometry and pass through with no boolean attempted.
    4. Per cluster: one whole-cluster CreateBooleanUnion. If that validates, done.
    5. Only on failure, greedy piece-by-piece merge, one attempt per piece. Anything
       that fails is set aside and emitted unmerged. Nothing is retried, nothing is
       silently dropped.

TUNING
    Everything is in the CONFIG block below. REL_VOL_FRAGMENT is the one most likely
    to need adjusting: a real dormer can be well under 1% of the largest piece, so
    raise it cautiously.
"""

import Rhino
import Rhino.Geometry as rg
import scriptcontext as sc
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
run=True

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def document_tolerance():
    try:
        t = sc.doc.ModelAbsoluteTolerance
        if t and t > 0:
            return t
    except Exception:
        pass
    try:
        return Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance
    except Exception:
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


def box_contains(outer, inner, pad):
    if outer is None or inner is None:
        return False
    if not outer.IsValid or not inner.IsValid:
        return False
    return (inner.Min.X >= outer.Min.X - pad and inner.Max.X <= outer.Max.X + pad and
            inner.Min.Y >= outer.Min.Y - pad and inner.Max.Y <= outer.Max.Y + pad and
            inner.Min.Z >= outer.Min.Z - pad and inner.Max.Z <= outer.Max.Z + pad)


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
# per-branch driver
# --------------------------------------------------------------------------

def process_branch(items, tol):
    log = []
    fragments = []

    clean = []
    for obj in items:
        p = prepare(as_brep(obj), tol)
        if p is not None:
            clean.append(p)

    if not clean:
        return [], [], ["empty branch"]
    if len(clean) == 1:
        return clean, [], ["single solid, passed through"]

    vols = [fast_volume(b) for b in clean]
    areas = [fast_area(b) for b in clean]
    largest = max(vols)
    big_i = vols.index(largest)
    min_thick = tol * MIN_THICK_FACTOR

    keep = []
    for i, b in enumerate(clean):
        if i == big_i:
            keep.append(i)
            continue
        thick = (2.0 * vols[i] / areas[i]) if areas[i] > 0.0 else 0.0
        if (largest > 0.0 and vols[i] < REL_VOL_FRAGMENT * largest) or thick < min_thick:
            fragments.append(b)
        else:
            keep.append(i)

    if len(fragments):
        log.append("removed %d fragment(s)" % len(fragments))

    breps = [clean[i] for i in keep]
    vols = [vols[i] for i in keep]

    if len(breps) == 1:
        return breps, fragments, log + ["single solid after filtering"]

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

    log.append("%d solid(s) out" % len(solids))
    return solids, fragments, log


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

A = DataTree[object]()
F = DataTree[object]()
L = DataTree[object]()

if run and G is not None:
    _tol = document_tolerance()
    try:
        paths = list(G.Paths)
    except Exception:
        paths = []

    for path in paths:
        try:
            branch = list(G.Branch(path))
        except Exception:
            branch = []

        solids, frags, notes = process_branch(branch, _tol)

        for s in solids:
            A.Add(s, path)
        for f in frags:
            F.Add(f, path)
        for n in notes:
            L.Add(n, path)