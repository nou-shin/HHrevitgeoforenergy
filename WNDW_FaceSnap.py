#! python3
import math
import Rhino
import Rhino.Geometry as rg

# Inputs:
# bbox_breps     - list of window bounding box Breps
# massing_breps  - list of floor massing Breps
# ray_tolerance  - (optional) max search distance from window center to a
#                  face (default 2.0)
# overlap_thresh - (optional) fraction of smaller bbox volume that must be
#                  contained in larger to trigger dedup (default 0.6)
# Output:
# a - aperture rectangle surfaces
# b - area of each aperture (see AREA_MODE_FITTED below)
# c - debug lines (window center to hit point)
#
# Pipeline:
#  1. Drop window boxes that mostly sit inside a bigger one.
#  2. Snap each window to the exterior massing face directly in front of it.
#  3. Fit each face's windows inside the face's true trimmed outline, merging
#     any that end up overlapping, and build the aperture surfaces.
#
# FACE FRAME
#  Every face is worked in its own 2D frame: u runs horizontally along the
#  face, v runs up its slope, and the normal points out of the building. On
#  a wall v is world Z, so walls behave exactly as they always have; on a
#  pitched roof v runs up the pitch, so roof windows fit and build in the
#  roof plane instead of being rejected.


def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


ray_tolerance = opt('ray_tolerance', 2.0)
overlap_thresh = opt('overlap_thresh', 0.6)

# Report the fitted aperture area (matches the exported surface 'a').
# Set to False to report the original glazing-box area instead.
AREA_MODE_FITTED = True

REVEAL = 0.97          # keep a small reveal off the trim edges
MIN_WIN_H = 0.2        # skip windows that can't fit at least this tall
MIN_WIN_W = 0.05
FIT_TOL = 0.001
TOL = Rhino.RhinoDoc.ActiveDoc.ModelAbsoluteTolerance

# ── Face-candidate gating ─────────────────────────────────────────
DOWN_MAX_NZ = -0.10         # outward normal.Z below this is a floor/soffit
MIN_FACE_AREA = 0.25        # ignore faces smaller than this
NORMAL_ALIGN_MIN = 0.80     # face normal vs window axis, absolute dot
THIN_RATIO = 0.5            # a window box gives a usable axis only when its
                            # thinnest side is under this * the next one; a
                            # world-aligned box of a tilted roof window, or of
                            # a window in a 45deg wall, doesn't, and is then
                            # matched on position alone
PLANAR_TOL = max(TOL * 20.0, 0.01)  # slightly warped Revit faces still count
FOOT_TOL = max(TOL * 10.0, 0.01)
FOOT_REACH = 0.25           # the face must lie in front of the window to within
                            # this fraction of the window's smaller side - so a
                            # window straddling a split in a wall still sees
                            # both pieces, but a face entirely above or beside
                            # it (the inset part over a lip) doesn't qualify
PROBE = max(TOL * 10.0, 0.005)     # step off a face for the exterior test
MIN_FACE_AREA_RATIO = 0.8   # prefer faces at least this * window area
DIST_TIE = 0.01             # candidates this close in distance are a tie,
                            # broken by area (coplanar split faces)


# ── Step 1: dedup ─────────────────────────────────────────────────

def bbox_volume(bb):
    dv = bb.Max - bb.Min
    return abs(dv.X * dv.Y * dv.Z)


def bbox_intersection_volume(bb_a, bb_b):
    ix = max(0, min(bb_a.Max.X, bb_b.Max.X) - max(bb_a.Min.X, bb_b.Min.X))
    iy = max(0, min(bb_a.Max.Y, bb_b.Max.Y) - max(bb_a.Min.Y, bb_b.Min.Y))
    iz = max(0, min(bb_a.Max.Z, bb_b.Max.Z) - max(bb_a.Min.Z, bb_b.Min.Z))
    return ix * iy * iz


def dedup_windows(boxes, thresh):
    """Indices of the boxes to keep: of any pair where the overlap is at
    least thresh of the smaller box, the smaller one is dropped."""
    vols = [bbox_volume(bb) for bb in boxes]
    drop = [False] * len(boxes)
    for ia in range(len(boxes)):
        for ib in range(ia + 1, len(boxes)):
            if drop[ia] or drop[ib]:
                continue
            smaller = min(vols[ia], vols[ib])
            if smaller < 1e-10:
                continue
            if bbox_intersection_volume(boxes[ia], boxes[ib]) / smaller >= thresh:
                drop[ia if vols[ia] <= vols[ib] else ib] = True
    return [k for k in range(len(boxes)) if not drop[k]]


# ── Windows ───────────────────────────────────────────────────────

def window_record(idx, brep):
    """Center, corners, a rough area and - when the box is clearly thin in
    one direction - the window's axis (its normal, either sign)."""
    bb = brep.GetBoundingBox(True)
    edges = sorted(((edge.GetLength(), edge.PointAtEnd - edge.PointAtStart)
                    for edge in brep.Edges), key=lambda le: le[0])

    # Distinct edge directions, shortest first (a box has three).
    sides = []
    for length, vec in edges:
        if length < 1e-9 or not vec.Unitize():
            continue
        if all(abs(vec * sv) < 0.99 for _, sv in sides):
            sides.append((length, vec))

    axis = None
    if len(sides) >= 2 and sides[0][0] < THIN_RATIO * sides[1][0]:
        axis = sides[0][1]
    area = sides[-1][0] * sides[-2][0] if len(sides) >= 2 else 0.0

    # The box's own corners, not its world-aligned bbox, so a rotated box
    # isn't measured as bigger than it is.
    corners = [vx.Location for vx in brep.Vertices] or list(bb.GetCorners())
    return {'idx': idx, 'center': bb.Center, 'corners': corners,
            'axis': axis, 'area': area}


# ── Faces ─────────────────────────────────────────────────────────

def outward_normal(brep, face, pt):
    """(unit normal at pt, is_solid). For a closed brep the normal is
    flipped to point out of the solid, decided by probing the geometry
    rather than trusting the face/solid orientation flags. For an open brep
    outward is unknown and the raw normal comes back."""
    ok, u, v = face.ClosestPoint(pt)
    if not ok:
        return None, False
    n = face.NormalAt(u, v)
    if not n.Unitize():
        return None, False
    if not brep.IsSolid:
        return n, False
    if brep.IsPointInside(pt + n * PROBE, TOL, False):
        n.Reverse()
    return n, True


def face_frame(origin, normal):
    """Plane for a face: X horizontal along it, Y up its slope (world Z on
    a wall). A flat face has no horizontal direction, so X falls back to
    world X."""
    x = rg.Vector3d.CrossProduct(rg.Vector3d.ZAxis, normal)
    if not x.Unitize():
        x = rg.Vector3d.XAxis - normal * (rg.Vector3d.XAxis * normal)
        x.Unitize()
    y = rg.Vector3d.CrossProduct(normal, x)
    y.Unitize()
    return rg.Plane(origin, x, y)


def to_uv(rec, pt):
    plane = rec['plane']
    dv = pt - plane.Origin
    return dv * plane.XAxis, dv * plane.YAxis


def from_uv(rec, u, v):
    plane = rec['plane']
    return plane.Origin + plane.XAxis * u + plane.YAxis * v


def collect_faces(massing_breps):
    """Every planar, non-downward face worth snapping to, with its frame,
    area and bounding box. Built once and reused by every window."""
    recs = []
    n_curved = 0
    for m_idx, brep in enumerate(massing_breps):
        if brep is None:
            continue
        for f_idx in range(brep.Faces.Count):
            face = brep.Faces[f_idx]
            dup = face.DuplicateFace(False)
            amp = rg.AreaMassProperties.Compute(dup) if dup else None
            if amp is None or abs(amp.Area) < MIN_FACE_AREA:
                continue
            if not face.IsPlanar(PLANAR_TOL):
                n_curved += 1
                continue

            # Normal at the point of the trimmed face nearest its centroid:
            # the middle of the surface domain, or the centroid of an
            # L-shaped face, can sit outside the face entirely.
            n_out, solid = outward_normal(
                brep, face, dup.ClosestPoint(amp.Centroid))
            if n_out is None:
                continue
            if solid and n_out.Z < DOWN_MAX_NZ:
                continue                    # floors, soffits, overhang undersides

            recs.append({
                'key': (m_idx, f_idx),
                'brep_idx': m_idx,
                'face': face,
                'dup': dup,
                'area': abs(amp.Area),
                'bbox': dup.GetBoundingBox(True),
                'normal': n_out,
                'solid': solid,
                'plane': face_frame(amp.Centroid, n_out),
            })
    print("Faces indexed: {} ({} curved faces skipped)".format(
        len(recs), n_curved))
    return recs


def massing_index(massing_breps):
    """(index, brep, bbox) of every closed massing solid. Open ones can't
    answer IsPointInside, so a face buried in one isn't caught - reported,
    since that silently brings back the wrong-face snapping."""
    solids = [(k, mb, mb.GetBoundingBox(True))
              for k, mb in enumerate(massing_breps)
              if mb is not None and mb.IsSolid]
    n_open = sum(1 for mb in massing_breps if mb is not None) - len(solids)
    if n_open:
        print("WARNING: {} massing brep(s) are not closed solids - faces "
              "buried inside them can't be detected".format(n_open))
    return solids


def inside_other_mass(pt, owner_idx, solids):
    for k, brep, bb in solids:
        if k != owner_idx and bb.Contains(pt) and brep.IsPointInside(pt, TOL, True):
            return True
    return False


def is_exterior(rec, pt, solids):
    """A face is exterior where the space just outside it isn't inside
    another massing solid. This is what rejects a face buried in another
    zone - the inset to-roof extrusion sitting inside the main zone's walls,
    or a wall shared between two zones. With no known outward side, either
    side being free counts."""
    n = rec['normal']
    sides = (n,) if rec['solid'] else (n, -n)
    return any(not inside_other_mass(pt + s * PROBE, rec['brep_idx'], solids)
               for s in sides)


def face_hit(rec, win):
    """(foot, on_face) for a face in front of the window, else None.

    foot is the window center dropped perpendicular onto the face's plane;
    on_face is the nearest point to it on the TRIMMED face. They match when
    the face is directly in front of the window center, and may differ by
    up to FOOT_REACH of the window's size when the window straddles the
    face's edge. Any further and the face is above or beside the window,
    not in front of it. face.ClosestPoint used to clamp to the face's edge
    and accept exactly those faces."""
    foot = rec['plane'].ClosestPoint(win['center'])
    on_face = rec['dup'].ClosestPoint(foot)
    apt_w, apt_h = window_size_on_face(win, rec)
    reach = FOOT_TOL + FOOT_REACH * min(apt_w, apt_h)
    if on_face.DistanceTo(foot) > reach:
        return None
    return foot, on_face


def choose_face(win, faces, solids, max_dist):
    """The exterior face directly in front of the window: nearest first,
    preferring one big enough to host the window, area breaking ties
    between coplanar pieces of a split wall.

    If the window's box axis rejects every face it is retried without it:
    a narrow tilted skylight's world-aligned box can look thinnest across
    its width rather than through its glass."""
    cands = face_candidates(win, faces, solids, max_dist, win['axis'])
    if not cands and win['axis'] is not None:
        cands = face_candidates(win, faces, solids, max_dist, None)
    if not cands:
        return None

    adequate = [cd for cd in cands
                if cd['rec']['area'] >= win['area'] * MIN_FACE_AREA_RATIO]
    pool = adequate or cands
    nearest = min(cd['dist'] for cd in pool)
    tied = [cd for cd in pool if cd['dist'] <= nearest + DIST_TIE]
    return max(tied, key=lambda cd: cd['rec']['area'])


def face_candidates(win, faces, solids, max_dist, axis):
    """Every exterior face in front of the window within max_dist, gated
    on the window axis when one is given."""
    center = win['center']
    query = rg.BoundingBox(center, center)
    query.Inflate(max_dist)

    cands = []
    for rec in faces:
        if not rg.BoundingBox.Intersection(rec['bbox'], query).IsValid:
            continue
        if axis is not None and abs(rec['normal'] * axis) < NORMAL_ALIGN_MIN:
            continue
        hit = face_hit(rec, win)
        if hit is None:
            continue
        foot, on_face = hit
        dist = center.DistanceTo(foot)
        if dist > max_dist or not is_exterior(rec, on_face, solids):
            continue
        cands.append({'rec': rec, 'pt': foot, 'dist': dist})
    return cands


# ── Face outline in the face frame ────────────────────────────────

def polygon_centroid(pts):
    n = len(pts)
    area2 = cx = cy = 0.0
    for k in range(n):
        x0, y0 = pts[k]
        x1, y1 = pts[(k + 1) % n]
        cr = x0 * y1 - x1 * y0
        area2 += cr
        cx += (x0 + x1) * cr
        cy += (y0 + y1) * cr
    if abs(area2) < 2e-9:
        return (sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n)
    return (cx / (3.0 * area2), cy / (3.0 * area2))


def face_outline(rec):
    """The face's OUTER boundary in its own frame, as a dict with the closed
    curve (on world XY, for Contains), centroid and uv bounds, or None."""
    loop = rec['face'].OuterLoop
    crv = loop.To3dCurve() if loop is not None else None
    if crv is None:
        return None
    # Massing loops are straight segments, so the exact polyline gives the
    # true corners (incl. a gable apex) with no sampling round-off.
    got, pline = crv.TryGetPolyline()
    if got and pline is not None and pline.Count >= 2:
        pts3d = [pline[k] for k in range(pline.Count)]
    else:
        params = crv.DivideByCount(120, True) or [crv.Domain.Min, crv.Domain.Max]
        pts3d = [crv.PointAt(t) for t in params]
    uv = [to_uv(rec, p) for p in pts3d]
    if len(uv) < 3:
        return None

    poly = list(uv)
    if math.hypot(poly[0][0] - poly[-1][0], poly[0][1] - poly[-1][1]) <= 1e-9:
        poly.pop()
    return {
        'poly': poly,
        'centroid': polygon_centroid(uv),
        'u_min': min(p[0] for p in uv), 'u_max': max(p[0] for p in uv),
        'v_min': min(p[1] for p in uv), 'v_max': max(p[1] for p in uv),
    }


# ── Rectangle-in-polygon fit (shrink + reposition) ─────────────────

def clamp(val, lo, hi):
    if lo > hi:
        return (lo + hi) / 2.0
    return max(lo, min(hi, val))


def rect_sample_pts(cu, cv, w, h, n_edge=3):
    """Perimeter + center samples of a rect, dense enough to catch a
    sloped/concave trim edge cutting across a side."""
    hw, hh = w / 2.0, h / 2.0
    pts = [(cu, cv)]
    for k in range(n_edge + 2):
        x = cu - hw + w * k / (n_edge + 1.0)
        pts += [(x, cv - hh), (x, cv + hh)]
    for k in range(1, n_edge + 1):
        y = cv - hh + h * k / (n_edge + 1.0)
        pts += [(cu - hw, y), (cu + hw, y)]
    return pts


def near_edge(poly, x, y, tol):
    n = len(poly)
    for k in range(n):
        x0, y0 = poly[k]
        x1, y1 = poly[(k + 1) % n]
        dx, dy = x1 - x0, y1 - y0
        len2 = dx * dx + dy * dy
        t = 0.0 if len2 < 1e-18 else max(0.0, min(1.0, ((x - x0) * dx + (y - y0) * dy) / len2))
        if math.hypot(x - (x0 + t * dx), y - (y0 + t * dy)) <= tol:
            return True
    return False


def point_in_poly(poly, x, y, tol):
    """Same answer as Curve.Contains(...) != Outside on the closed outline:
    inside it, or within tol of its boundary. Plain Python, since this runs
    thousands of times per window and each RhinoCommon call from Python 3
    costs more than the test itself."""
    inside = False
    n = len(poly)
    for k in range(n):
        x0, y0 = poly[k]
        x1, y1 = poly[(k + 1) % n]
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside or near_edge(poly, x, y, tol)


def rect_inside(outline, cu, cv, w, h):
    poly = outline['poly']
    return all(point_in_poly(poly, x, y, FIT_TOL)
               for x, y in rect_sample_pts(cu, cv, w, h))


def clamped_center(outline, cu, cv, w, h):
    return (clamp(cu, outline['u_min'] + w / 2.0, outline['u_max'] - w / 2.0),
            clamp(cv, outline['v_min'] + h / 2.0, outline['v_max'] - h / 2.0))


def max_scale(outline, cu, cv, want_w, want_h):
    """Largest scale (<=1) of the want-size rect that fits inside the
    outline, centered near (cu, cv) but clamped into its bounds."""
    tu, tv = clamped_center(outline, cu, cv, want_w, want_h)
    if rect_inside(outline, tu, tv, want_w, want_h):
        return 1.0, tu, tv
    lo, hi = 0.0, 1.0
    best = (tu, tv)
    for _ in range(14):
        mid = (lo + hi) / 2.0
        tu, tv = clamped_center(outline, cu, cv, want_w * mid, want_h * mid)
        if rect_inside(outline, tu, tv, want_w * mid, want_h * mid):
            lo, best = mid, (tu, tv)
        else:
            hi = mid
    return lo, best[0], best[1]


def fit_rect(outline, anchor_u, anchor_v, want_w, want_h):
    """Fit a want_w x want_h rectangle (aspect ratio preserved) inside the
    outline. Tries the anchor first to respect the window's real position,
    then blends toward the face centroid and nudges down so a window riding
    up into a gable drops back into the real face mass. The biggest fit
    wins; near-equal fits go to the one nearest the anchor.
    Returns a fitted-window dict."""
    cen_u, cen_v = outline['centroid']
    span_v = max(outline['v_max'] - outline['v_min'], 0.01)
    starts = [(bu, bv)
              for bu in (anchor_u, (anchor_u + cen_u) / 2.0, cen_u)
              for bv in (anchor_v, anchor_v - 0.15 * span_v,
                         (anchor_v + cen_v) / 2.0, cen_v)]

    best = None      # (scale, cu, cv, dist_to_anchor)
    for bu, bv in starts:
        s, cu, cv = max_scale(outline, bu, bv, want_w, want_h)
        dist = math.hypot(cu - anchor_u, cv - anchor_v)
        if best is None or s > best[0] + 0.02 or \
                (abs(s - best[0]) <= 0.02 and dist < best[3]):
            best = (s, cu, cv, dist)

    s, cu, cv, _ = best
    return fitted_window(cu, cv, want_w * s, want_h * s)


def fitted_window(cu, cv, w, h, glaze_area=0.0):
    return {'cu': cu, 'cv': cv, 'w': w, 'h': h, 'glaze_area': glaze_area,
            'rect': (cu - w / 2.0, cv - h / 2.0, cu + w / 2.0, cv + h / 2.0)}


def rects_overlap(r1, r2, tol=0.01):
    """Two (min_u, min_v, max_u, max_v) rects overlap."""
    return not (r1[2] <= r2[0] + tol or r2[2] <= r1[0] + tol or
                r1[3] <= r2[1] + tol or r2[3] <= r1[1] + tol)


def merge_overlapping(fitted, outline):
    """Merge fitted windows that overlap into their bounding rect, refit
    that back into the outline, and repeat until nothing overlaps."""
    merged = True
    while merged:
        merged = False
        out = []
        used = [False] * len(fitted)
        for ia, fa in enumerate(fitted):
            if used[ia]:
                continue
            used[ia] = True
            group = [fa]
            for ib in range(ia + 1, len(fitted)):
                if not used[ib] and rects_overlap(fa['rect'], fitted[ib]['rect']):
                    group.append(fitted[ib])
                    used[ib] = True
            if len(group) == 1:
                out.append(fa)
                continue
            merged = True
            u0 = min(gw['rect'][0] for gw in group)
            v0 = min(gw['rect'][1] for gw in group)
            u1 = max(gw['rect'][2] for gw in group)
            v1 = max(gw['rect'][3] for gw in group)
            refit = fit_rect(outline, (u0 + u1) / 2.0, (v0 + v1) / 2.0,
                             u1 - u0, v1 - v0)
            refit['glaze_area'] = sum(gw['glaze_area'] for gw in group)
            out.append(refit)
        fitted = out
    return fitted


def make_surface(plane, apt_w, apt_h):
    rect = rg.Rectangle3d(plane,
                          rg.Interval(-apt_w / 2.0, apt_w / 2.0),
                          rg.Interval(-apt_h / 2.0, apt_h / 2.0))
    srfs = rg.Brep.CreatePlanarBreps(rect.ToNurbsCurve(), FIT_TOL)
    if srfs:
        return srfs[0]
    p0, p1, p2, p3 = [rect.Corner(k) for k in range(4)]
    t1 = rg.Brep.CreateFromCornerPoints(p0, p1, p2, FIT_TOL)
    t2 = rg.Brep.CreateFromCornerPoints(p0, p2, p3, FIT_TOL)
    if t1 and t2:
        joined = rg.Brep.JoinBreps([t1, t2], FIT_TOL)
        return joined[0] if joined else None
    return t1 or t2


def window_size_on_face(win, rec):
    """Window width/height measured along the face's own u/v axes."""
    us, vs = zip(*(to_uv(rec, p) for p in win['corners']))
    apt_w = max(us) - min(us)
    apt_h = max(vs) - min(vs)
    if apt_w < 0.01:
        apt_w = math.sqrt(max(win['area'], 0.0))
    return apt_w, apt_h


# ── Main ──────────────────────────────────────────────────────────

n_win = len(bbox_breps)
active = dedup_windows([bb.GetBoundingBox(True) for bb in bbox_breps],
                       overlap_thresh)
print("Windows after dedup: {} / {}".format(len(active), n_win))

faces = collect_faces(massing_breps)
solids = massing_index(massing_breps)

# Step 2: snap each window to its face, grouped by face.
by_face = {}
debug_lines = [None] * n_win
for idx in active:
    win = window_record(idx, bbox_breps[idx])
    pick = choose_face(win, faces, solids, ray_tolerance)
    if pick is None:
        print("Window {}: NO MATCH (no exterior face within {})".format(
            idx, ray_tolerance))
        continue
    rec = pick['rec']
    debug_lines[idx] = rg.Line(win['center'], pick['pt'])
    apt_w, apt_h = window_size_on_face(win, rec)
    hit_u, hit_v = to_uv(rec, pick['pt'])
    by_face.setdefault(rec['key'], (rec, []))[1].append({
        'idx': idx, 'u': hit_u, 'v': hit_v,
        'w': apt_w, 'h': apt_h,
    })

# Step 3: fit each face's windows inside its outline and build surfaces.
aperture_surfaces = []
aperture_areas = []
for face_key, (rec, wins) in by_face.items():
    outline = face_outline(rec)
    if outline is None:
        print("Face {}: could not build outline".format(face_key))
        continue

    fitted = []
    for w in wins:
        fw = fit_rect(outline, w['u'], w['v'], w['w'], w['h'])
        if fw['h'] < MIN_WIN_H or fw['w'] < MIN_WIN_W:
            print("Face {}: window {} too small to fit".format(face_key, w['idx']))
            continue
        fw['glaze_area'] = w['w'] * w['h']
        fitted.append(fw)

    for fw in merge_overlapping(fitted, outline):
        apt_w, apt_h = fw['w'] * REVEAL, fw['h'] * REVEAL
        center = from_uv(rec, fw['cu'], fw['cv'])
        plane = rg.Plane(center, rec['plane'].XAxis, rec['plane'].YAxis)
        srf = make_surface(plane, apt_w, apt_h)
        if srf:
            aperture_surfaces.append(srf)
            aperture_areas.append(apt_w * apt_h if AREA_MODE_FITTED
                                  else fw['glaze_area'])
            print("Face {}: window {:.2f}x{:.2f} at z={:.2f}".format(
                face_key, apt_w, apt_h, center.Z))

a = aperture_surfaces
b = aperture_areas
c = debug_lines

print("\nApertures created: {}".format(len(aperture_surfaces)))
