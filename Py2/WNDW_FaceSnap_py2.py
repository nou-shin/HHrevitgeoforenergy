import Rhino.Geometry as rg
import math

# Inputs:
# bbox_breps     - list of window bounding box Breps
# massing_breps  - list of floor massing Breps
# ray_tolerance  - max search distance from window center to a wall face
#                  (default 2.0)
# overlap_thresh - fraction of smaller bbox volume that must be
#                  contained in larger to trigger dedup (default 0.6)
# Output:
# a - aperture rectangle surfaces
# b - area of each aperture (see AREA_MODE below)
# c - debug lines (window center to hit point)

if ray_tolerance is None:
    ray_tolerance = 2.0
if overlap_thresh is None:
    overlap_thresh = 0.6

# Report the fitted aperture area (matches the exported surface 'a').
# Set to False to report the original glazing-box area instead.
AREA_MODE_FITTED = True

REVEAL = 0.97          # keep a small reveal off the trim edges
MIN_WIN_H = 0.2        # skip windows that can't fit at least this tall
FIT_TOL = 0.001

# ── Face-candidate gating ─────────────────────────────────────────
# A window is only ever placed on a vertical face. make_surface builds the
# aperture on a vertical plane and face_polygon_uv treats v as world Z, so a
# sloped face is not merely a bad match, it is outside the frame both of
# those functions assume. Pitched roofs are rejected outright.
VERTICAL_MAX_NZ = 0.10      # |normal.Z| ceiling for a face to count as a wall
MIN_FACE_HEIGHT = 0.5       # ignore faces shorter than this
NORMAL_ALIGN_MIN = 0.80     # face normal vs window axis, absolute dot
OFFSET_ALIGN_MIN = 0.70     # window-to-face direction vs window axis
MIN_FACE_AREA_RATIO = 0.8   # prefer faces at least this * window area
MAJOR_RATIO = 0.5           # candidates within this fraction of the largest
                            # area are treated as equally "major", then
                            # resolved by distance


def bbox_volume(brep):
    bbox = brep.GetBoundingBox(True)
    d = bbox.Max - bbox.Min
    return abs(d.X * d.Y * d.Z)


def bbox_intersection_volume(brep_a, brep_b):
    a = brep_a.GetBoundingBox(True)
    b = brep_b.GetBoundingBox(True)
    ix = max(0, min(a.Max.X, b.Max.X) - max(a.Min.X, b.Min.X))
    iy = max(0, min(a.Max.Y, b.Max.Y) - max(a.Min.Y, b.Min.Y))
    iz = max(0, min(a.Max.Z, b.Max.Z) - max(a.Min.Z, b.Min.Z))
    return ix * iy * iz


def boxes_overlap(a, b):
    if a is None or b is None or not a.IsValid or not b.IsValid:
        return False
    if a.Max.X < b.Min.X or b.Max.X < a.Min.X:
        return False
    if a.Max.Y < b.Min.Y or b.Max.Y < a.Min.Y:
        return False
    if a.Max.Z < b.Min.Z or b.Max.Z < a.Min.Z:
        return False
    return True


def rects_overlap_2d(r1, r2, tol=0.01):
    """Check if two 2D rects (min_x, min_y, max_x, max_y) overlap"""
    return not (r1[2] <= r2[0] + tol or
                r2[2] <= r1[0] + tol or
                r1[3] <= r2[1] + tol or
                r2[3] <= r1[1] + tol)


def make_surface(placement_center, x_axis, apt_w, apt_h):
    aperture_plane = rg.Plane(
        placement_center, x_axis, rg.Vector3d.ZAxis)
    rect = rg.Rectangle3d(
        aperture_plane,
        rg.Interval(-apt_w / 2.0, apt_w / 2.0),
        rg.Interval(-apt_h / 2.0, apt_h / 2.0))
    rect_crv = rect.ToNurbsCurve()
    srfs = rg.Brep.CreatePlanarBreps([rect_crv])
    if srfs and len(srfs) > 0:
        return srfs[0]
    p0 = rect.Corner(0)
    p1 = rect.Corner(1)
    p2 = rect.Corner(2)
    p3 = rect.Corner(3)
    t1 = rg.Brep.CreateFromCornerPoints(p0, p1, p2, 0.001)
    t2 = rg.Brep.CreateFromCornerPoints(p0, p2, p3, 0.001)
    if t1 and t2:
        joined = rg.Brep.JoinBreps([t1, t2], 0.001)
        return joined[0] if joined else None
    return t1 or t2


# ── Wall-face index (built once, reused by every window) ───────────

def collect_wall_faces(massing_breps):
    """Precompute every vertical face worth considering, with its trimmed
    area, bounding box and horizontal normal. Doing this once removes a
    DuplicateFace / AreaMassProperties call per window per face."""
    recs = []
    rejected_sloped = 0

    for m_idx, mass_brep in enumerate(massing_breps):
        if mass_brep is None:
            continue
        for f_idx in range(mass_brep.Faces.Count):
            face = mass_brep.Faces[f_idx]

            dup = face.DuplicateFace(False)
            if dup is None:
                continue
            bbox = dup.GetBoundingBox(True)
            if bbox.Max.Z - bbox.Min.Z < MIN_FACE_HEIGHT:
                continue

            amp = rg.AreaMassProperties.Compute(dup)
            if amp is None:
                continue
            area = abs(amp.Area)
            if area <= 0.0:
                continue

            # Sample the normal at the trimmed centroid rather than at the
            # middle of the surface domain, which for a trimmed face can sit
            # outside the face entirely.
            ok, cu, cv = face.ClosestPoint(amp.Centroid)
            if not ok:
                continue
            n = face.NormalAt(cu, cv)

            if abs(n.Z) > VERTICAL_MAX_NZ:
                # Horizontal floors/ceilings and pitched roofs both land here.
                if abs(n.Z) < 0.9:
                    rejected_sloped += 1
                continue

            nh = rg.Vector3d(n.X, n.Y, 0)
            if not nh.Unitize():
                continue

            recs.append({
                'key': (m_idx, f_idx),
                'face': face,
                'area': area,
                'bbox': bbox,
                'nh': nh
            })

    print("Wall faces indexed: {} ({} sloped faces excluded)".format(
        len(recs), rejected_sloped))
    return recs


def choose_face(center, wall_normal, win_bbox, win_area,
                wall_faces, max_dist):
    """Pick the major vertical face this window belongs to.

    Gates, in order of how much junk they remove:
      - IsPointOnFace rejects a face whose underlying surface passes near the
        window but whose trimmed region does not. This is what stops a tiny
        coplanar sliver from stealing the match, since ClosestPoint evaluates
        the untrimmed surface and cannot tell them apart.
      - normal alignment rejects walls running the wrong way
      - offset alignment rejects a perpendicular return wall that happens to
        be within max_dist off to the side
    Ranking then prefers a face big enough to host the window, and among the
    faces of comparable size takes the nearest.
    """
    query = rg.BoundingBox(win_bbox.Min, win_bbox.Max)
    query.Inflate(max_dist)

    cands = []
    for rec in wall_faces:
        if not boxes_overlap(rec['bbox'], query):
            continue
        align = abs(rec['nh'] * wall_normal)
        if align < NORMAL_ALIGN_MIN:
            continue

        face = rec['face']
        ok, u, v = face.ClosestPoint(center)
        if not ok:
            continue

        # Must land inside the actual trimmed region, not just the plane.
        rel = face.IsPointOnFace(u, v)
        if rel == rg.PointFaceRelation.Exterior:
            continue

        pt = face.PointAt(u, v)
        d = center.DistanceTo(pt)
        if d > max_dist:
            continue

        if d > 1e-6:
            off = pt - center
            off.Unitize()
            if abs(off * wall_normal) < OFFSET_ALIGN_MIN:
                continue

        n = face.NormalAt(u, v)
        if abs(n.Z) > VERTICAL_MAX_NZ:
            continue

        cands.append({
            'rec': rec, 'pt': pt, 'dist': d,
            'normal': n, 'align': align
        })

    if not cands:
        return None

    # Prefer faces that can actually host the window. If none can, fall back
    # to the full set rather than dropping the window, since the fitting step
    # downstream will shrink it.
    adequate = [c for c in cands
                if c['rec']['area'] >= win_area * MIN_FACE_AREA_RATIO]
    pool = adequate if adequate else cands

    top_area = max(c['rec']['area'] for c in pool)
    major = [c for c in pool if c['rec']['area'] >= MAJOR_RATIO * top_area]
    major.sort(key=lambda c: (c['dist'], -c['align']))
    return major[0]


# ── Face-polygon helpers (true trimmed boundary in the face's 2D frame)

def face_polygon_uv(face, x_axis):
    """Return the face's OUTER boundary as a list of (u, v) points in the
    face's local 2D frame:  u = P . x_axis (horizontal along the wall),
    v = P.Z (world height).  This frame is undistorted only for vertical
    faces - which is why choose_face rejects anything sloped."""
    loop = face.OuterLoop
    if loop is None:
        return None
    crv = loop.To3dCurve()
    if crv is None:
        return None

    pts3d = []
    # Massing loops are straight segments, so the exact polyline gives the
    # true corners (incl. the gable apex) with no sampling round-off.
    got, pline = crv.TryGetPolyline()
    if got and pline is not None and pline.Count >= 2:
        pts3d = [pline[k] for k in range(pline.Count)]
    else:
        params = crv.DivideByCount(120, True)
        if not params:
            params = [crv.Domain.Min, crv.Domain.Max]
        pts3d = [crv.PointAt(t) for t in params]

    pts_uv = []
    for p in pts3d:
        u = p.X * x_axis.X + p.Y * x_axis.Y
        pts_uv.append((u, p.Z))
    return pts_uv


def build_poly_crv(pts_uv):
    pl_pts = [rg.Point3d(u, v, 0) for (u, v) in pts_uv]
    if pl_pts[0].DistanceTo(pl_pts[-1]) > 1e-9:
        pl_pts.append(pl_pts[0])
    return rg.PolylineCurve(pl_pts)


def polygon_centroid(pts):
    n = len(pts)
    A = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        cr = x0 * y1 - x1 * y0
        A += cr
        cx += (x0 + x1) * cr
        cy += (y0 + y1) * cr
    A *= 0.5
    if abs(A) < 1e-9:
        return (sum(p[0] for p in pts) / n,
                sum(p[1] for p in pts) / n)
    return (cx / (6.0 * A), cy / (6.0 * A))


# ── Rectangle-in-polygon fit (shrink + reposition) ─────────────────

def clamp(val, lo, hi):
    if lo > hi:
        return (lo + hi) / 2.0
    return max(lo, min(hi, val))


def rect_sample_pts(cu, cv, w, h, n_edge=3):
    """Perimeter + center samples of a rect, dense enough to catch a
    sloped/concave trim edge cutting across a side."""
    hw = w / 2.0
    hh = h / 2.0
    pts = []
    for k in range(n_edge + 2):
        t = k / (n_edge + 1.0)
        x = cu - hw + t * w
        pts.append((x, cv - hh))
        pts.append((x, cv + hh))
    for k in range(1, n_edge + 1):
        t = k / (n_edge + 1.0)
        y = cv - hh + t * h
        pts.append((cu - hw, y))
        pts.append((cu + hw, y))
    pts.append((cu, cv))
    return pts


def rect_inside(poly_crv, cu, cv, w, h, tol):
    for (x, y) in rect_sample_pts(cu, cv, w, h):
        pc = poly_crv.Contains(
            rg.Point3d(x, y, 0), rg.Plane.WorldXY, tol)
        if pc == rg.PointContainment.Outside:
            return False
    return True


def max_scale(poly_crv, cu, cv, want_w, want_h,
              u_min, u_max, v_min, v_max, tol):
    """Largest scale (<=1) of the want-size rect that is fully inside the
    polygon, centered near (cu, cv) but clamped into the uv bounds."""
    ccu = clamp(cu, u_min + want_w / 2.0, u_max - want_w / 2.0)
    ccv = clamp(cv, v_min + want_h / 2.0, v_max - want_h / 2.0)
    if rect_inside(poly_crv, ccu, ccv, want_w, want_h, tol):
        return 1.0, ccu, ccv
    lo, hi = 0.0, 1.0
    best_cu, best_cv = ccu, ccv
    for _ in range(14):
        mid = (lo + hi) / 2.0
        w = want_w * mid
        h = want_h * mid
        tu = clamp(cu, u_min + w / 2.0, u_max - w / 2.0)
        tv = clamp(cv, v_min + h / 2.0, v_max - h / 2.0)
        if rect_inside(poly_crv, tu, tv, w, h, tol):
            lo = mid
            best_cu, best_cv = tu, tv
        else:
            hi = mid
    return lo, best_cu, best_cv


def fit_rect(poly_crv, cen_u, cen_v, anchor_u, anchor_v,
             want_w, want_h, u_min, u_max, v_min, v_max, tol):
    """Fit a want_w x want_h rectangle (aspect ratio preserved) inside the
    polygon. Try the anchor first to respect the window's real position,
    then blends toward the face centroid and downward nudges so a window
    riding up into a gable/spike drops back into the real face mass.
    Returns (final_w, final_h, center_u, center_v)."""
    span_v = max(v_max - v_min, 0.01)
    cand = []
    for bu in (anchor_u, (anchor_u + cen_u) / 2.0, cen_u):
        for bv in (anchor_v,
                   anchor_v - 0.15 * span_v,
                   (anchor_v + cen_v) / 2.0,
                   cen_v):
            cand.append((bu, bv))

    best = None      # (scale, cu, cv, dist_to_anchor)
    for (bu, bv) in cand:
        s, cu, cv = max_scale(
            poly_crv, bu, bv, want_w, want_h,
            u_min, u_max, v_min, v_max, tol)
        d = ((cu - anchor_u) ** 2 + (cv - anchor_v) ** 2) ** 0.5
        if best is None:
            best = (s, cu, cv, d)
        elif s > best[0] + 0.02:
            best = (s, cu, cv, d)
        elif abs(s - best[0]) <= 0.02 and d < best[3]:
            best = (s, cu, cv, d)

    s, cu, cv, _ = best
    return want_w * s, want_h * s, cu, cv


# ── Step 1: deduplicate overlapping window bboxes ─────────────────

n = len(bbox_breps)
volumes = [bbox_volume(b) for b in bbox_breps]
discard = [False] * n

for i in range(n):
    if discard[i]:
        continue
    for j in range(n):
        if i == j or discard[j]:
            continue
        overlap = bbox_intersection_volume(
            bbox_breps[i], bbox_breps[j])
        smaller_vol = min(volumes[i], volumes[j])
        if smaller_vol < 1e-10:
            continue
        if overlap / smaller_vol >= overlap_thresh:
            if volumes[i] <= volumes[j]:
                discard[i] = True
                break
            else:
                discard[j] = True

active_indices = [i for i in range(n) if not discard[i]]
print("Windows after dedup: {} / {}".format(
    len(active_indices), n))

# ── Step 2: match each active window to its major wall face ────────

wall_faces = collect_wall_faces(massing_breps)

face_results = {}
debug_lines = [None] * n

for i in active_indices:
    bbox_brep = bbox_breps[i]

    vmp = rg.VolumeMassProperties.Compute(bbox_brep)
    center = vmp.Centroid

    shortest_len = float('inf')
    shortest_edge = None
    for edge in bbox_brep.Edges:
        length = edge.GetLength()
        if length < shortest_len:
            shortest_len = length
            shortest_edge = edge

    if shortest_edge:
        wall_normal = (shortest_edge.PointAtEnd -
                       shortest_edge.PointAtStart)
        wall_normal.Unitize()
    else:
        wall_normal = rg.Vector3d.XAxis

    win_bbox = bbox_brep.GetBoundingBox(True)
    win_world_width = win_bbox.Max.X - win_bbox.Min.X
    win_world_depth = win_bbox.Max.Y - win_bbox.Min.Y
    win_world_height = win_bbox.Max.Z - win_bbox.Min.Z
    approx_area = math.sqrt(
        win_world_width ** 2 + win_world_depth ** 2) * win_world_height

    pick = choose_face(center, wall_normal, win_bbox, approx_area,
                       wall_faces, ray_tolerance)

    if pick is None:
        print("Window {}: NO MATCH (no vertical face within {})".format(
            i, ray_tolerance))
        continue

    best_face = pick['rec']['face']
    best_face_key = pick['rec']['key']
    best_face_normal = pick['normal']
    best_hit_pt = pick['pt']

    debug_lines[i] = rg.Line(center, best_hit_pt)

    face_normal_h = rg.Vector3d(
        best_face_normal.X, best_face_normal.Y, 0)
    face_normal_h.Unitize()
    x_axis = rg.Vector3d.CrossProduct(
        rg.Vector3d.ZAxis, face_normal_h)
    x_axis.Unitize()

    win_verts = []
    for corner_i in range(8):
        win_verts.append(win_bbox.Corner(
            corner_i % 2 == 1,
            (corner_i // 2) % 2 == 1,
            corner_i // 4 == 1))

    x_coords = [v.X * x_axis.X + v.Y * x_axis.Y
                 for v in win_verts]
    apt_w = max(x_coords) - min(x_coords)
    apt_h = win_bbox.Max.Z - win_bbox.Min.Z

    if apt_w < 0.01:
        apt_w = math.sqrt(
            win_world_width ** 2 + win_world_depth ** 2)

    if best_face_key not in face_results:
        face_results[best_face_key] = {
            'face': best_face,
            'face_normal': best_face_normal,
            'x_axis': x_axis,
            'windows': []
        }

    face_results[best_face_key]['windows'].append({
        'idx': i,
        'hit_pt': best_hit_pt,
        'hit_local_x': best_hit_pt.X * x_axis.X +
                       best_hit_pt.Y * x_axis.Y,
        'apt_w': apt_w,
        'apt_h': apt_h,
        'area': apt_w * apt_h
    })

# ── Step 3: fit windows to the true face polygon ──────────────────

aperture_surfaces = []
aperture_areas = []

for face_key, fr in face_results.items():
    face = fr['face']
    x_axis = fr['x_axis']
    windows = fr['windows']

    poly_uv = face_polygon_uv(face, x_axis)
    if not poly_uv or len(poly_uv) < 3:
        print("Face {}: could not build polygon".format(face_key))
        continue

    poly_crv = build_poly_crv(poly_uv)
    cen_u, cen_v = polygon_centroid(poly_uv)
    u_min = min(p[0] for p in poly_uv)
    u_max = max(p[0] for p in poly_uv)
    v_min = min(p[1] for p in poly_uv)
    v_max = max(p[1] for p in poly_uv)

    # Reference world point to rebuild world XY from a local-u coordinate.
    u_mid_dom = (face.Domain(0).Min + face.Domain(0).Max) / 2.0
    v_mid_dom = (face.Domain(1).Min + face.Domain(1).Max) / 2.0
    face_world_mid = face.PointAt(u_mid_dom, v_mid_dom)
    ref_local_u = (face_world_mid.X * x_axis.X +
                   face_world_mid.Y * x_axis.Y)

    # Fit each window against the real polygon (shrink + reposition).
    fitted = []
    for w in windows:
        au = w['hit_local_x']
        av = w['hit_pt'].Z
        fw, fh, cu, cv = fit_rect(
            poly_crv, cen_u, cen_v, au, av,
            w['apt_w'], w['apt_h'],
            u_min, u_max, v_min, v_max, FIT_TOL)
        if fh < MIN_WIN_H or fw < 0.05:
            print("Face {}: window {} too small to fit".format(
                face_key, w['idx']))
            continue
        fitted.append({
            'w': fw, 'h': fh, 'cu': cu, 'cv': cv,
            'glaze_area': w['area'],
            'rect': (cu - fw / 2.0, cv - fh / 2.0,
                     cu + fw / 2.0, cv + fh / 2.0)
        })

    # Merge fitted windows that overlap, then refit the merged rect back
    # into the polygon so the merged opening also respects the trim.
    merged = True
    while merged:
        merged = False
        new_fitted = []
        used = [False] * len(fitted)
        for fi in range(len(fitted)):
            if used[fi]:
                continue
            group = [fitted[fi]]
            used[fi] = True
            for fj in range(fi + 1, len(fitted)):
                if used[fj]:
                    continue
                if rects_overlap_2d(fitted[fi]['rect'],
                                    fitted[fj]['rect']):
                    group.append(fitted[fj])
                    used[fj] = True
                    merged = True
            if len(group) == 1:
                new_fitted.append(group[0])
            else:
                min_x = min(g['rect'][0] for g in group)
                min_y = min(g['rect'][1] for g in group)
                max_x = max(g['rect'][2] for g in group)
                max_y = max(g['rect'][3] for g in group)
                gcu = (min_x + max_x) / 2.0
                gcv = (min_y + max_y) / 2.0
                mfw, mfh, mcu, mcv = fit_rect(
                    poly_crv, cen_u, cen_v, gcu, gcv,
                    max_x - min_x, max_y - min_y,
                    u_min, u_max, v_min, v_max, FIT_TOL)
                new_fitted.append({
                    'w': mfw, 'h': mfh, 'cu': mcu, 'cv': mcv,
                    'glaze_area': sum(g['glaze_area'] for g in group),
                    'rect': (mcu - mfw / 2.0, mcv - mfh / 2.0,
                             mcu + mfw / 2.0, mcv + mfh / 2.0)
                })
        fitted = new_fitted

    # Build surfaces from the final fitted windows.
    for fwd in fitted:
        fw = fwd['w'] * REVEAL
        fh = fwd['h'] * REVEAL
        cu = fwd['cu']
        cv = fwd['cv']

        dx = cu - ref_local_u
        world_x = face_world_mid.X + dx * x_axis.X
        world_y = face_world_mid.Y + dx * x_axis.Y
        placement_center = rg.Point3d(world_x, world_y, cv)

        srf = make_surface(placement_center, x_axis, fw, fh)
        if srf:
            aperture_surfaces.append(srf)
            if AREA_MODE_FITTED:
                aperture_areas.append(fw * fh)
            else:
                aperture_areas.append(fwd['glaze_area'])
            print("Face {}: window {:.2f}x{:.2f}m at z={:.2f}".format(
                face_key, fw, fh, cv))

a = aperture_surfaces
b = aperture_areas
c = debug_lines

print("\nApertures created: {}".format(len(aperture_surfaces)))