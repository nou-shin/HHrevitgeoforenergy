import clr
clr.AddReference('RevitAPI')
clr.AddReference('System.Windows.Forms')
clr.AddReference('System.Drawing')
from Autodesk.Revit.DB import (
    FilteredElementCollector, FilledRegion, TextNote, Arc, Line
)
import System.Windows.Forms as WinForms
import System.Drawing as Drawing
import Rhino.Geometry as rg
import Grasshopper as gh
import json
import math
import os

# Inputs:
# run             - Boolean (Button)
# views           - list of Energy Zone floor plan views
# all_levels      - flat list of all Revit Level elements
# doc             - Revit document
# CONVERSION      - unit conversion factor
# UNITLABEL       - unit label string
# fallback_folder - (optional) folder path to use when the document
#                    has no usable local path, e.g. a model opened
#                    from Autodesk Construction Cloud. Must match
#                    the same input on ConstraintsReader.
# max_sag         - (optional) max facet deviation from a true arc, in
#                    MODEL units. Default 0.1.
# max_seg         - (optional) hard cap on facets per arc. Default 10.
# Output:
# a - confirmation string

try:
    fallback_folder
except NameError:
    fallback_folder = None


# Faceting controls. These decide the vertex density that lands in the JSON,
# and therefore the segment density every downstream script sees - the
# snapper's clustering and the window mapper's face selection both inherit
# whatever is decided here.
MAX_SAG = 0.1
MAX_SEG = 10
MIN_ARC_SEG = 2


def resolve_project_folder(doc, fallback_folder):
    """
    Directory + base filename used for this file's companion JSON.
    fallback_folder wins whenever it is set, even if the document
    also has a local path - an explicit folder is a deliberate
    choice to keep everything in one place. Falls back to the
    document's own saved location only when fallback_folder is
    empty. Must stay identical to the copy of this function in the
    paired reader/writer script so both resolve to the same
    save_path.
    """
    folder = (fallback_folder or "").strip().strip('"')
    if folder:
        if os.path.isdir(folder):
            base_name = os.path.splitext(doc.Title)[0]
            return folder, base_name, None
        return None, None, (
            "fallback_folder does not exist: {}".format(folder))

    doc_path = doc.PathName
    if doc_path and os.path.isdir(os.path.dirname(doc_path)):
        folder = os.path.dirname(doc_path)
        base_name = os.path.splitext(os.path.basename(doc_path))[0]
        return folder, base_name, None

    return None, None, (
        "Document has no local path (likely a cloud model) and no "
        "usable fallback_folder was given. Either save the Revit "
        "file locally, or connect a valid folder path to "
        "fallback_folder.")

if not run:
    a = "Idle - click to refresh zones and edit constraints"
else:
    save_dir, doc_name, path_error = resolve_project_folder(
        doc, fallback_folder)
    if path_error:
        a = "Error: {}".format(path_error)
    else:
        save_path = os.path.join(
            save_dir,
            "{}_zone_constraints.json".format(doc_name))

        def arc_facet_count(radius, sweep):
            """Facets from the sagitta relation s = R(1 - cos(sweep / 2n)),
            clamped between MIN_ARC_SEG and MAX_SEG. Radius is in model
            units, sweep in radians."""
            if radius <= 0.0 or sweep <= 0.0:
                return MIN_ARC_SEG
            ratio = 1.0 - (MAX_SAG / radius)
            if ratio <= -1.0:
                n = MIN_ARC_SEG
            else:
                ratio = max(-1.0, min(1.0, ratio))
                half = math.acos(ratio)
                if half <= 1e-9:
                    n = MAX_SEG
                else:
                    n = int(math.ceil(sweep / (2.0 * half)))
            return max(MIN_ARC_SEG, min(MAX_SEG, n))

        def revit_curve_to_rhino(revit_curve, z):
            """Sample the curve deliberately instead of calling Tessellate().

            Tessellate() is a display-oriented approximation: it picks the
            vertex count and spacing itself, and those vertices are exactly
            what gets written to the JSON. Everything downstream then
            inherits them - the snapper clusters dozens of tiny near-parallel
            segments, and window mapping matches apertures to slivers of the
            approximated curve instead of one major wall face.

            A line needs two points. An arc gets a sagitta-derived facet
            count, capped. Anything else spends the cap."""
            try:
                if isinstance(revit_curve, Line):
                    raw = [revit_curve.GetEndPoint(0),
                           revit_curve.GetEndPoint(1)]

                elif isinstance(revit_curve, Arc):
                    radius = revit_curve.Radius * CONVERSION
                    if revit_curve.IsBound:
                        sweep = abs(revit_curve.GetEndParameter(1) -
                                    revit_curve.GetEndParameter(0))
                        n = arc_facet_count(radius, sweep)
                        raw = [revit_curve.Evaluate(i / float(n), True)
                               for i in range(n + 1)]
                    else:
                        # A full circle is unbound: GetEndParameter throws
                        # and normalised evaluation is unavailable, so sweep
                        # the raw angular parameter instead.
                        sweep = 2.0 * math.pi
                        n = arc_facet_count(radius, sweep)
                        raw = [revit_curve.Evaluate(
                            sweep * i / float(n), False)
                            for i in range(n + 1)]

                else:
                    # Ellipse, spline, hermite: no clean sagitta relation,
                    # so just spend the cap.
                    n = MAX_SEG
                    raw = [revit_curve.Evaluate(i / float(n), True)
                           for i in range(n + 1)]

                pts = []
                for p in raw:
                    q = rg.Point3d(p.X * CONVERSION,
                                   p.Y * CONVERSION, z)
                    if not pts or pts[-1].DistanceTo(q) > 1e-6:
                        pts.append(q)

                if len(pts) < 2:
                    return None
                crv = rg.PolylineCurve(pts)
                return crv if crv.IsValid else None
            except Exception:
                return None

        def point_in_curve(pt, crv, tol=0.01):
            if not crv.IsClosed:
                return False
            pt_flat = rg.Point3d(pt.X, pt.Y, 0)
            crv_flat = crv.Duplicate()
            xform = rg.Transform.PlanarProjection(
                rg.Plane(rg.Point3d(0, 0, 0),
                         rg.Vector3d.ZAxis))
            crv_flat.Transform(xform)
            result = crv_flat.Contains(
                pt_flat, rg.Plane.WorldXY, tol)
            return result == rg.PointContainment.Inside

        def get_level_z(view):
            """
            ProjectElevation, not Elevation - this is the one that
            actually places zone boundary curves and text-note points
            in absolute Z. If the level's Elevation Base is set to
            Survey Point, Elevation would put these curves thousands
            of feet away from the room/roof geometry converted
            elsewhere in the pipeline. ProjectElevation stays
            relative to the project origin regardless of that
            setting.
            """
            try:
                level = view.GenLevel
                if level:
                    return level.ProjectElevation * CONVERSION
            except Exception:
                pass
            return 0.0

        def get_level_name(view):
            try:
                level = view.GenLevel
                if level:
                    return level.Name
            except Exception:
                pass
            return view.Name

        def get_level_name_str(level):
            return level.Name

        def get_level_elevation(level):
            """
            ProjectElevation, not Elevation - must match get_level_z
            above and the reader/writer scripts, or this dialog's
            displayed elevations, default top-constraint guesses, and
            saved height math would be reading a different reference
            frame than the actual zone geometry. The zone-height
            subtraction below (top_elev - base_elev) would come out
            numerically correct either way, since a constant survey
            offset cancels out of a difference - but the absolute
            values shown in the UI and used for the default-constraint
            guess would still be wrong without this fix.
            """
            return level.ProjectElevation * CONVERSION

        def curve_to_points(crv):
            """Extract polyline vertices as serializable list"""
            segs = crv.DuplicateSegments()
            if not segs:
                return []
            pts = []
            for seg in segs:
                p = seg.PointAtStart
                pts.append([p.X, p.Y, p.Z])
            # Add last endpoint to close
            p = segs[-1].PointAtEnd
            pts.append([p.X, p.Y, p.Z])
            return pts

        # ── Query Filled Regions ──────────────────────────────────

        zones = []
        zone_curves = {}
        print("Querying zones from {} views...".format(
            len(views)))
        print("Faceting: max sagitta {}{}, cap {} facets per arc".format(
            MAX_SAG, UNITLABEL, MAX_SEG))

        for view_idx, view in enumerate(views):
            level_z = get_level_z(view)
            level_name = get_level_name(view)

            fr_collector = FilteredElementCollector(
                doc, view.Id).OfClass(FilledRegion)

            region_curves = []
            for fr in fr_collector:
                try:
                    loops = fr.GetBoundaries()
                    if not loops:
                        continue
                    outer_loop = loops[0]
                    loop_rhino = []
                    for seg in outer_loop:
                        rh = revit_curve_to_rhino(seg, level_z)
                        if rh:
                            loop_rhino.append(rh)
                    if not loop_rhino:
                        continue
                    joined = rg.Curve.JoinCurves(
                        loop_rhino, 0.01)
                    if not joined:
                        continue
                    boundary_crv = joined[0]
                    amp = rg.AreaMassProperties.Compute(
                        boundary_crv)
                    centroid = (amp.Centroid if amp
                                else boundary_crv.PointAtStart)
                    region_curves.append(
                        (boundary_crv, centroid))
                except Exception as e:
                    print("Region error: {}".format(e))

            text_collector = FilteredElementCollector(
                doc, view.Id).OfClass(TextNote)
            text_items = []
            for tn in text_collector:
                try:
                    text = tn.Text.strip()
                    coord = tn.Coord
                    pt = rg.Point3d(
                        coord.X * CONVERSION,
                        coord.Y * CONVERSION,
                        level_z)
                    text_items.append((text, pt))
                except Exception:
                    pass

            for zone_idx, (crv, centroid) in enumerate(
                    region_curves):
                inside_texts = []
                for text, pt in text_items:
                    if point_in_curve(pt, crv):
                        dist = centroid.DistanceTo(pt)
                        inside_texts.append((dist, text))

                if inside_texts:
                    inside_texts.sort(key=lambda x: x[0])
                    zone_name = inside_texts[0][1]
                elif text_items:
                    nearest = min(
                        text_items,
                        key=lambda x: centroid.DistanceTo(x[1]))
                    zone_name = nearest[1]
                else:
                    zone_name = "Zone_{}".format(zone_idx)

                path_str = str(
                    gh.Kernel.Data.GH_Path(view_idx, zone_idx))

                zones.append({
                    'name': zone_name,
                    'level': level_name,
                    'path': path_str,
                    'index': zone_idx
                })
                zone_curves[(view_idx, zone_idx)] = crv

        print("Found {} zones total".format(len(zones)))

        if not zones:
            a = ("No zones found - draw Filled Regions "
                 "in the Energy Zone views first")
        else:
            level_names = sorted(
                [get_level_name_str(l) for l in all_levels],
                key=lambda n: next(
                    (get_level_elevation(l) for l in all_levels
                     if get_level_name_str(l) == n), 0))
            level_elevations = {
                get_level_name_str(l): get_level_elevation(l)
                for l in all_levels}

            # One-time diagnostic, same as the Levels dialog - lets
            # you confirm ProjectElevation actually differs from the
            # old Elevation value for these levels before trusting
            # the rest of this dialog's math and Z-placement.
            print("Level elevation check (Elevation vs ProjectElevation):")
            for l in all_levels:
                old_elev = l.Elevation * CONVERSION
                new_elev = l.ProjectElevation * CONVERSION
                print("  {}: Elevation={:.2f}{}  ProjectElevation={:.2f}{}"
                      "  diff={:.2f}{}".format(
                          get_level_name_str(l), old_elev, UNITLABEL,
                          new_elev, UNITLABEL,
                          old_elev - new_elev, UNITLABEL))

            zones_by_level = {}
            for zone in zones:
                lev = zone['level']
                if lev not in zones_by_level:
                    zones_by_level[lev] = []
                zones_by_level[lev].append(zone)

            active_level_names = [n for n in level_names
                                  if n in zones_by_level]
            constraint_options = level_names + ["Custom"]

            prev_data = {}
            if os.path.exists(save_path):
                try:
                    with open(save_path, 'r') as fh:
                        prev_data = json.load(fh)
                except Exception:
                    pass

            prev_level_constraints = prev_data.get(
                'level_constraints', {})
            prev_zone_overrides = prev_data.get(
                'zone_overrides', {})
            prev_zone_customs = prev_data.get(
                'zone_custom_heights', {})
            prev_level_customs = prev_data.get(
                'level_custom_heights', {})
            prev_zone_roof = prev_data.get(
                'zone_roof_constraints', {})
            prev_zone_conditioned = prev_data.get(
                'zone_conditioned', {})

            def run_ui():
                results = {'confirmed': False, 'data': {}}

                form = WinForms.Form()
                form.Text = "Zone Extrusion Heights"
                form.FormBorderStyle = \
                    WinForms.FormBorderStyle.Sizable
                form.BackColor = Drawing.Color.White

                # ── Palette / fonts (same visual language as the
                # Levels dialog) ───────────────────────────────────
                C_DARK = Drawing.Color.FromArgb(44, 62, 80)
                C_LEGEND_BG = Drawing.Color.FromArgb(245, 247, 249)
                C_LEGEND_FG = Drawing.Color.FromArgb(90, 100, 110)
                C_COLHDR_BG = Drawing.Color.FromArgb(223, 230, 237)
                C_LEVEL_BAND = Drawing.Color.FromArgb(210, 223, 238)
                C_ZONE_A = Drawing.Color.FromArgb(250, 251, 252)
                C_ZONE_B = Drawing.Color.FromArgb(239, 242, 246)
                C_TEXT = Drawing.Color.FromArgb(30, 30, 30)
                C_MUTED = Drawing.Color.FromArgb(110, 118, 128)
                C_ACCENT = Drawing.Color.FromArgb(41, 128, 185)
                C_GROUP_BORDER = Drawing.Color.FromArgb(198, 214, 230)
                C_CONFIRM = Drawing.Color.FromArgb(39, 174, 96)
                C_CANCEL = Drawing.Color.FromArgb(231, 76, 60)

                F_TITLE = Drawing.Font(
                    "Segoe UI", 13, Drawing.FontStyle.Bold)
                F_LEGEND = Drawing.Font("Segoe UI", 8.5)
                F_COLHDR = Drawing.Font(
                    "Segoe UI", 9, Drawing.FontStyle.Bold)
                F_LEVEL = Drawing.Font(
                    "Segoe UI", 10, Drawing.FontStyle.Bold)
                F_INPUT = Drawing.Font("Segoe UI", 9)
                F_ZONE = Drawing.Font("Segoe UI", 9)
                F_BTN = Drawing.Font(
                    "Segoe UI", 9, Drawing.FontStyle.Bold)

                # Column proportions (percent of row width, except
                # COL_MARK which is a fixed-width accent strip) -
                # shared by the column header and every level/zone
                # row so columns always line up, regardless of form
                # width or font-driven DPI scaling.
                COL_MARK = 10
                COL_NAME = 33
                COL_CONSTRAINT = 20
                COL_CUSTOM = 12
                COL_ROOF = 9
                COL_ATTIC = 20

                def add_columns(panel):
                    panel.ColumnCount = 6
                    panel.ColumnStyles.Add(WinForms.ColumnStyle(
                        WinForms.SizeType.Absolute, COL_MARK))
                    panel.ColumnStyles.Add(WinForms.ColumnStyle(
                        WinForms.SizeType.Percent, COL_NAME))
                    panel.ColumnStyles.Add(WinForms.ColumnStyle(
                        WinForms.SizeType.Percent, COL_CONSTRAINT))
                    panel.ColumnStyles.Add(WinForms.ColumnStyle(
                        WinForms.SizeType.Percent, COL_CUSTOM))
                    panel.ColumnStyles.Add(WinForms.ColumnStyle(
                        WinForms.SizeType.Percent, COL_ROOF))
                    panel.ColumnStyles.Add(WinForms.ColumnStyle(
                        WinForms.SizeType.Percent, COL_ATTIC))

                form.Font = F_INPUT
                form.AutoScaleMode = WinForms.AutoScaleMode.Font

                # Open on whichever monitor the user is actually on,
                # and never larger than that monitor's working area -
                # this is what keeps the dialog from looking oversized,
                # offset, or inconsistently scaled on secondary/
                # high-DPI screens.
                screen = WinForms.Screen.FromPoint(
                    WinForms.Cursor.Position)
                work = screen.WorkingArea
                form.Width = min(800, work.Width - 40)
                form.Height = min(720, work.Height - 40)
                form.MinimumSize = Drawing.Size(
                    min(680, work.Width - 40),
                    min(480, work.Height - 40))
                form.StartPosition = WinForms.FormStartPosition.Manual
                form.Location = Drawing.Point(
                    work.X + (work.Width - form.Width) // 2,
                    work.Y + (work.Height - form.Height) // 2)

                tip = WinForms.ToolTip()
                tip.AutoPopDelay = 12000
                tip.InitialDelay = 400
                tip.ReshowDelay = 200

                # ── Top region (header + legend + column headers) ──
                # All three live inside ONE top-docked panel, positioned
                # absolutely and stretched via Anchor. Stacking three
                # separate Dock=Top controls is order-dependent and was
                # scrambling the layout, so keep the form to a single
                # Top + Bottom + Fill.
                H_HEADER = 40
                H_LEGEND = 70
                H_COLHDR = 26
                top_panel = WinForms.Panel()
                top_panel.Dock = WinForms.DockStyle.Top
                top_panel.Height = H_HEADER + H_LEGEND + H_COLHDR
                top_panel.BackColor = C_LEGEND_BG
                form.Controls.Add(top_panel)
                row_w = top_panel.ClientSize.Width

                header = WinForms.Label()
                header.Text = "Zone Top Constraints & Attic Setup"
                header.UseMnemonic = False
                header.Font = F_TITLE
                header.AutoSize = False
                header.Location = Drawing.Point(0, 0)
                header.Size = Drawing.Size(row_w, H_HEADER)
                header.Anchor = (
                    WinForms.AnchorStyles.Top |
                    WinForms.AnchorStyles.Left |
                    WinForms.AnchorStyles.Right)
                header.TextAlign = \
                    Drawing.ContentAlignment.MiddleCenter
                header.BackColor = C_DARK
                header.ForeColor = Drawing.Color.White
                top_panel.Controls.Add(header)

                legend = WinForms.Label()
                legend.AutoSize = False
                legend.Location = Drawing.Point(0, H_HEADER)
                legend.Size = Drawing.Size(row_w, H_LEGEND)
                legend.Anchor = (
                    WinForms.AnchorStyles.Top |
                    WinForms.AnchorStyles.Left |
                    WinForms.AnchorStyles.Right)
                legend.BackColor = C_LEGEND_BG
                legend.ForeColor = C_LEGEND_FG
                legend.Font = F_LEGEND
                legend.Padding = WinForms.Padding(14, 8, 14, 8)
                legend.Text = (
                    "Top constraint:  pick the upper level each level "
                    "extrudes up to, or Custom to type an exact "
                    "{0} height. Set this FIRST - zones inherit it "
                    "automatically.\n"
                    "Zones follow their level via \"Use Level\" unless "
                    "you override a single zone (dashed box below).\n"
                    "Roof:  check to add an attic on a zone, then pick "
                    "Attached (attic joins the zone below) or Detached "
                    "(attic becomes its own zone).".format(UNITLABEL))
                top_panel.Controls.Add(legend)

                colhdr = WinForms.Panel()
                colhdr.Location = Drawing.Point(
                    0, H_HEADER + H_LEGEND)
                colhdr.Size = Drawing.Size(row_w, H_COLHDR)
                colhdr.Anchor = (
                    WinForms.AnchorStyles.Top |
                    WinForms.AnchorStyles.Left |
                    WinForms.AnchorStyles.Right)
                colhdr.BackColor = C_COLHDR_BG
                top_panel.Controls.Add(colhdr)

                colhdr_table = WinForms.TableLayoutPanel()
                colhdr_table.Dock = WinForms.DockStyle.Fill
                colhdr_table.BackColor = C_COLHDR_BG
                colhdr_table.RowCount = 1
                add_columns(colhdr_table)
                colhdr.Controls.Add(colhdr_table)

                colhdr_items = [
                    (1, "Level / Zone",
                     Drawing.ContentAlignment.MiddleLeft),
                    (2, "Top constraint",
                     Drawing.ContentAlignment.MiddleLeft),
                    (3, "Custom ({})".format(UNITLABEL),
                     Drawing.ContentAlignment.MiddleLeft),
                    (4, "Roof",
                     Drawing.ContentAlignment.MiddleLeft),
                    (5, "Attic",
                     Drawing.ContentAlignment.MiddleLeft)]
                for col_idx, text, align in colhdr_items:
                    lbl = WinForms.Label()
                    lbl.Text = text
                    lbl.AutoSize = False
                    lbl.Font = F_COLHDR
                    lbl.ForeColor = C_DARK
                    lbl.Location = Drawing.Point(2, 2)
                    lbl.Size = Drawing.Size(150, H_COLHDR - 4)
                    lbl.Anchor = (
                        WinForms.AnchorStyles.Top |
                        WinForms.AnchorStyles.Left |
                        WinForms.AnchorStyles.Right)
                    lbl.TextAlign = align
                    lbl.Padding = WinForms.Padding(4, 0, 4, 0)
                    colhdr_table.Controls.Add(lbl, col_idx, 0)

                # ── Confirm / Cancel buttons ──────────────────────
                btn_panel = WinForms.Panel()
                btn_panel.Height = 52
                btn_panel.Dock = WinForms.DockStyle.Bottom
                btn_panel.BackColor = Drawing.Color.FromArgb(
                    236, 240, 241)
                form.Controls.Add(btn_panel)

                btn_confirm = WinForms.Button()
                btn_confirm.Text = "Confirm"
                btn_confirm.Size = Drawing.Size(120, 34)
                btn_confirm.Anchor = (
                    WinForms.AnchorStyles.Top |
                    WinForms.AnchorStyles.Right)
                btn_confirm.Location = Drawing.Point(
                    form.ClientSize.Width - 240, 9)
                btn_confirm.BackColor = C_CONFIRM
                btn_confirm.ForeColor = Drawing.Color.White
                btn_confirm.FlatStyle = WinForms.FlatStyle.Flat
                btn_confirm.FlatAppearance.BorderSize = 0
                btn_confirm.Font = F_BTN
                btn_panel.Controls.Add(btn_confirm)

                btn_cancel = WinForms.Button()
                btn_cancel.Text = "Cancel"
                btn_cancel.Size = Drawing.Size(100, 34)
                btn_cancel.Anchor = (
                    WinForms.AnchorStyles.Top |
                    WinForms.AnchorStyles.Right)
                btn_cancel.Location = Drawing.Point(
                    form.ClientSize.Width - 110, 9)
                btn_cancel.BackColor = C_CANCEL
                btn_cancel.ForeColor = Drawing.Color.White
                btn_cancel.FlatStyle = WinForms.FlatStyle.Flat
                btn_cancel.FlatAppearance.BorderSize = 0
                btn_cancel.Font = F_BTN
                btn_panel.Controls.Add(btn_cancel)

                # ── Scrollable body ───────────────────────────────
                scroll_panel = WinForms.Panel()
                scroll_panel.Dock = WinForms.DockStyle.Fill
                scroll_panel.AutoScroll = True
                scroll_panel.BackColor = Drawing.Color.White
                form.Controls.Add(scroll_panel)
                # Dock layout is resolved last-added -> first, and a Fill
                # control claims whatever space is left when it is
                # processed. Move it to the front of the z-order so it is
                # laid out AFTER top_panel/btn_panel have reserved their
                # edges -> it fills the space between them, not the whole
                # form.
                scroll_panel.BringToFront()

                def make_row(parent, y, h, color, is_zone):
                    row = WinForms.TableLayoutPanel()
                    row.Location = Drawing.Point(0, y)
                    row.Size = Drawing.Size(
                        parent.ClientSize.Width, h)
                    row.Anchor = (
                        WinForms.AnchorStyles.Top |
                        WinForms.AnchorStyles.Left |
                        WinForms.AnchorStyles.Right)
                    row.BackColor = color
                    row.RowCount = 1
                    add_columns(row)
                    if is_zone:
                        # Continuous accent strip along zone rows only
                        # (level rows leave column 0 blank) - a quiet
                        # visual cue that these rows hang off the level
                        # row above them.
                        mark = WinForms.Panel()
                        mark.Dock = WinForms.DockStyle.Fill
                        mark.BackColor = C_ACCENT
                        row.Controls.Add(mark, 0, 0)
                    parent.Controls.Add(row)
                    return row

                def make_group(y, content_height):
                    # A thin bordered box (via padding + background
                    # colour, since Panel has no native border weight
                    # control) around one level and all of its zones,
                    # so the level-to-zone hierarchy reads as a single
                    # visual unit rather than a flat list of rows.
                    outer = WinForms.Panel()
                    outer.Location = Drawing.Point(0, y)
                    outer.Size = Drawing.Size(
                        scroll_panel.ClientSize.Width,
                        content_height + 2)
                    outer.Anchor = (
                        WinForms.AnchorStyles.Top |
                        WinForms.AnchorStyles.Left |
                        WinForms.AnchorStyles.Right)
                    outer.BackColor = C_GROUP_BORDER
                    outer.Padding = WinForms.Padding(1)
                    scroll_panel.Controls.Add(outer)

                    inner = WinForms.Panel()
                    inner.Dock = WinForms.DockStyle.Fill
                    inner.BackColor = Drawing.Color.White
                    outer.Controls.Add(inner)
                    return inner

                def apply_combo_accent(cb, specials):
                    # Colour the closed combo so "Use Level" / "Custom"
                    # read as distinct from a plain level selection.
                    def upd(sender, e):
                        val = (str(cb.SelectedItem)
                               if cb.SelectedItem is not None
                               else "")
                        cb.ForeColor = (C_ACCENT if val in specials
                                        else C_TEXT)
                    cb.SelectedIndexChanged += upd
                    upd(None, None)

                level_combos = {}
                level_custom_entries = {}
                zone_controls = {}
                y_pos = [8]
                zone_stripe = [0]
                ROW_H = 30

                for level_name in active_level_names:
                    level_zones = zones_by_level[level_name]
                    lev_elev = level_elevations.get(
                        level_name, 0)

                    group_height = ROW_H + ROW_H * len(level_zones)
                    group_inner = make_group(y_pos[0], group_height)

                    lev_row = make_row(
                        group_inner, 0, ROW_H, C_LEVEL_BAND, False)

                    lbl_level = WinForms.Label()
                    lbl_level.Text = "{} ({:.2f}{})".format(
                        level_name, lev_elev, UNITLABEL)
                    lbl_level.AutoSize = False
                    lbl_level.Font = F_LEVEL
                    lbl_level.ForeColor = C_DARK
                    lbl_level.Location = Drawing.Point(2, 2)
                    lbl_level.Size = Drawing.Size(200, ROW_H - 4)
                    lbl_level.Anchor = (
                        WinForms.AnchorStyles.Top |
                        WinForms.AnchorStyles.Left |
                        WinForms.AnchorStyles.Right)
                    lbl_level.TextAlign = \
                        Drawing.ContentAlignment.MiddleLeft
                    lbl_level.Padding = WinForms.Padding(8, 0, 0, 0)
                    lev_row.Controls.Add(lbl_level, 1, 0)

                    lev_combo = WinForms.ComboBox()
                    lev_combo.Location = Drawing.Point(4, 2)
                    lev_combo.Size = Drawing.Size(100, 24)
                    lev_combo.Anchor = (
                        WinForms.AnchorStyles.Top |
                        WinForms.AnchorStyles.Left |
                        WinForms.AnchorStyles.Right)
                    lev_combo.DropDownStyle = \
                        WinForms.ComboBoxStyle.DropDownList
                    lev_combo.FlatStyle = WinForms.FlatStyle.Flat
                    lev_combo.Font = F_INPUT
                    for opt in constraint_options:
                        lev_combo.Items.Add(opt)

                    saved_lev = prev_level_constraints.get(
                        level_name)
                    if saved_lev and \
                            saved_lev in constraint_options:
                        lev_combo.SelectedItem = saved_lev
                    else:
                        try:
                            above = sorted(
                                [n for n in level_names
                                 if level_elevations.get(n, 0)
                                 > lev_elev],
                                key=lambda n: level_elevations[n])
                            lev_combo.SelectedItem = (
                                above[0] if above else "Custom")
                        except Exception:
                            lev_combo.SelectedItem = "Custom"
                    apply_combo_accent(lev_combo, ["Custom"])
                    lev_row.Controls.Add(lev_combo, 2, 0)
                    level_combos[level_name] = lev_combo

                    lev_entry = WinForms.TextBox()
                    lev_entry.Text = str(
                        prev_level_customs.get(
                            level_name, "3.0"))
                    lev_entry.Location = Drawing.Point(4, 3)
                    lev_entry.Size = Drawing.Size(60, 22)
                    lev_entry.Anchor = (
                        WinForms.AnchorStyles.Top |
                        WinForms.AnchorStyles.Left |
                        WinForms.AnchorStyles.Right)
                    lev_entry.Font = F_INPUT
                    lev_entry.Visible = (
                        lev_combo.SelectedItem == "Custom")
                    lev_row.Controls.Add(lev_entry, 3, 0)
                    level_custom_entries[level_name] = lev_entry

                    def make_lev_handler(cb, tb):
                        def handler(sender, e):
                            tb.Visible = (
                                cb.SelectedItem == "Custom")
                        return handler

                    lev_combo.SelectedIndexChanged += \
                        make_lev_handler(lev_combo, lev_entry)
                    # Roof/Attic columns (4, 5) are intentionally left
                    # blank on the level row - only zones carry a roof.

                    for zi, zone in enumerate(level_zones):
                        zone_key = "{}_{}".format(
                            zone['name'], zone['index'])

                        stripe = (C_ZONE_A
                                  if zone_stripe[0] % 2 == 0
                                  else C_ZONE_B)
                        zone_stripe[0] += 1
                        z_row = make_row(
                            group_inner, ROW_H + zi * ROW_H,
                            ROW_H, stripe, True)

                        lbl_zone = WinForms.Label()
                        lbl_zone.Text = zone['name']
                        lbl_zone.AutoSize = False
                        lbl_zone.Font = F_ZONE
                        lbl_zone.ForeColor = C_MUTED
                        lbl_zone.Location = Drawing.Point(2, 2)
                        lbl_zone.Size = Drawing.Size(200, ROW_H - 4)
                        lbl_zone.Anchor = (
                            WinForms.AnchorStyles.Top |
                            WinForms.AnchorStyles.Left |
                            WinForms.AnchorStyles.Right)
                        lbl_zone.TextAlign = \
                            Drawing.ContentAlignment.MiddleLeft
                        lbl_zone.Padding = WinForms.Padding(
                            12, 0, 0, 0)
                        z_row.Controls.Add(lbl_zone, 1, 0)

                        zone_combo = WinForms.ComboBox()
                        zone_combo.Location = Drawing.Point(4, 2)
                        zone_combo.Size = Drawing.Size(100, 24)
                        zone_combo.Anchor = (
                            WinForms.AnchorStyles.Top |
                            WinForms.AnchorStyles.Left |
                            WinForms.AnchorStyles.Right)
                        zone_combo.DropDownStyle = \
                            WinForms.ComboBoxStyle.DropDownList
                        zone_combo.FlatStyle = \
                            WinForms.FlatStyle.Flat
                        zone_combo.Font = F_INPUT
                        # "Use Level" pinned first, "Custom" last, so
                        # the two special behaviours aren't buried in
                        # the list of levels.
                        for opt in (["Use Level"] +
                                    constraint_options):
                            zone_combo.Items.Add(opt)

                        saved_ov = prev_zone_overrides.get(
                            zone_key, "Use Level")
                        zone_combo.SelectedItem = (
                            saved_ov
                            if saved_ov in
                            ["Use Level"] + constraint_options
                            else "Use Level")
                        apply_combo_accent(
                            zone_combo, ["Use Level", "Custom"])
                        tip.SetToolTip(
                            zone_combo,
                            "Use Level: inherit this level's top "
                            "constraint.\nCustom: type an exact "
                            "height for this zone only.")
                        z_row.Controls.Add(zone_combo, 2, 0)

                        zone_entry = WinForms.TextBox()
                        zone_entry.Text = str(
                            prev_zone_customs.get(
                                zone_key, "3.0"))
                        zone_entry.Location = Drawing.Point(4, 3)
                        zone_entry.Size = Drawing.Size(60, 22)
                        zone_entry.Anchor = (
                            WinForms.AnchorStyles.Top |
                            WinForms.AnchorStyles.Left |
                            WinForms.AnchorStyles.Right)
                        zone_entry.Font = F_INPUT
                        zone_entry.Visible = (
                            zone_combo.SelectedItem == "Custom")
                        z_row.Controls.Add(zone_entry, 3, 0)

                        def make_zone_handler(zc, tb):
                            def handler(sender, e):
                                tb.Visible = (
                                    zc.SelectedItem == "Custom")
                            return handler

                        zone_combo.SelectedIndexChanged += \
                            make_zone_handler(
                                zone_combo, zone_entry)

                        roof_check = WinForms.CheckBox()
                        roof_check.Text = "Roof"
                        roof_check.AutoSize = False
                        roof_check.Font = F_ZONE
                        roof_check.ForeColor = C_TEXT
                        roof_check.Location = Drawing.Point(2, 5)
                        roof_check.Size = Drawing.Size(80, 20)
                        roof_check.Anchor = (
                            WinForms.AnchorStyles.Top |
                            WinForms.AnchorStyles.Left |
                            WinForms.AnchorStyles.Right)
                        roof_check.Checked = bool(
                            prev_zone_roof.get(zone_key, False))
                        tip.SetToolTip(
                            roof_check,
                            "Add a sloped attic on top of this zone.")
                        z_row.Controls.Add(roof_check, 4, 0)

                        cond_combo = WinForms.ComboBox()
                        cond_combo.Location = Drawing.Point(4, 2)
                        cond_combo.Size = Drawing.Size(100, 24)
                        cond_combo.Anchor = (
                            WinForms.AnchorStyles.Top |
                            WinForms.AnchorStyles.Left |
                            WinForms.AnchorStyles.Right)
                        cond_combo.DropDownStyle = \
                            WinForms.ComboBoxStyle.DropDownList
                        cond_combo.FlatStyle = \
                            WinForms.FlatStyle.Flat
                        cond_combo.Font = F_INPUT
                        for opt in ["Attached", "Detached"]:
                            cond_combo.Items.Add(opt)
                        # Normalise saved value, incl. legacy
                        # Conditioned/Unconditioned, to the new labels.
                        saved_cond = prev_zone_conditioned.get(
                            zone_key, "Attached")
                        norm_cond = {
                            "attached": "Attached",
                            "detached": "Detached",
                            "conditioned": "Attached",
                            "unconditioned": "Detached",
                        }.get(str(saved_cond).strip().lower(),
                              "Attached")
                        cond_combo.SelectedItem = norm_cond
                        cond_combo.Enabled = roof_check.Checked
                        tip.SetToolTip(
                            cond_combo,
                            "Attached: attic joins the zone below as "
                            "one zone.\nDetached: attic becomes its "
                            "own separate zone.")
                        z_row.Controls.Add(cond_combo, 5, 0)

                        def make_roof_handler(rc, cc):
                            def handler(sender, e):
                                cc.Enabled = rc.Checked
                            return handler

                        roof_check.CheckedChanged += \
                            make_roof_handler(
                                roof_check, cond_combo)

                        zone_controls[zone_key] = {
                            'zone': zone,
                            'level': level_name,
                            'combo': zone_combo,
                            'entry': zone_entry,
                            'roof_check': roof_check,
                            'cond_combo': cond_combo
                        }

                    # +2 border padding, +10 gap before the next
                    # level's group.
                    y_pos[0] += group_height + 12

                def on_confirm(sender, e):
                    heights = []
                    names_out = []
                    levels_out = []
                    paths_out = []
                    curves_out = []
                    lev_constraints_save = {}
                    lev_customs_save = {}
                    zone_overrides_save = {}
                    zone_customs_save = {}
                    zone_roof_save = {}
                    zone_conditioned_save = {}
                    roof_flags_out = []
                    conditioned_out = []
                    valid = True

                    for level_name in active_level_names:
                        lev_constraints_save[level_name] = \
                            level_combos[level_name].SelectedItem
                        lev_customs_save[level_name] = \
                            level_custom_entries[level_name].Text

                    for level_name in active_level_names:
                        if not valid:
                            break
                        for zone in zones_by_level[level_name]:
                            zone_key = "{}_{}".format(
                                zone['name'], zone['index'])
                            ctrl = zone_controls[zone_key]
                            zone_override = \
                                ctrl['combo'].SelectedItem
                            zone_overrides_save[zone_key] = \
                                zone_override
                            zone_customs_save[zone_key] = \
                                ctrl['entry'].Text
                            roof_on = bool(
                                ctrl['roof_check'].Checked)
                            cond_val = (
                                ctrl['cond_combo'].SelectedItem
                                or "Attached")
                            zone_roof_save[zone_key] = roof_on
                            zone_conditioned_save[zone_key] = \
                                cond_val

                            if zone_override == "Use Level":
                                constraint = level_combos[
                                    level_name].SelectedItem
                                is_custom = (
                                    constraint == "Custom")
                                custom_text = \
                                    level_custom_entries[
                                        level_name].Text
                            else:
                                constraint = zone_override
                                is_custom = (
                                    constraint == "Custom")
                                custom_text = \
                                    ctrl['entry'].Text

                            if is_custom:
                                try:
                                    height = float(custom_text)
                                except Exception:
                                    WinForms.MessageBox.Show(
                                        "Invalid height for "
                                        "zone '{}'.".format(
                                            zone['name']),
                                        "Input Error",
                                        WinForms.MessageBoxButtons.OK,
                                        WinForms.MessageBoxIcon.Error)
                                    valid = False
                                    break
                            else:
                                top_elev = level_elevations.get(
                                    constraint, 0)
                                base_elev = level_elevations.get(
                                    level_name, 0)
                                height = top_elev - base_elev
                                if height <= 0:
                                    WinForms.MessageBox.Show(
                                        "Zone '{}': top '{}' "
                                        "is not above base "
                                        "level '{}'.".format(
                                            zone['name'],
                                            constraint,
                                            level_name),
                                        "Height Warning",
                                        WinForms.MessageBoxButtons.OK,
                                        WinForms.MessageBoxIcon.Warning)
                                    valid = False
                                    break

                            # Extract curve vertices for saving. These are
                            # already the deliberate facets chosen in
                            # revit_curve_to_rhino, so this just records
                            # them verbatim.
                            path_str = zone['path']
                            try:
                                nums = [int(x.strip())
                                        for x in
                                        path_str.strip(
                                            '{}').split(';')
                                        if x.strip()]
                            except Exception:
                                nums = [0, 0]
                            vi = nums[0] if nums else 0
                            zi = (nums[1] if len(nums) > 1
                                  else 0)
                            crv = zone_curves.get((vi, zi))
                            if crv:
                                curves_out.append(
                                    curve_to_points(crv))
                            else:
                                curves_out.append([])

                            heights.append(height)
                            names_out.append(zone['name'])
                            levels_out.append(level_name)
                            paths_out.append(zone['path'])
                            roof_flags_out.append(roof_on)
                            conditioned_out.append(cond_val)

                    if not valid:
                        return

                    results['data'] = {
                        'heights': heights,
                        'names': names_out,
                        'levels': levels_out,
                        'paths': paths_out,
                        'curves': curves_out,
                        'level_constraints':
                            lev_constraints_save,
                        'level_custom_heights':
                            lev_customs_save,
                        'zone_overrides':
                            zone_overrides_save,
                        'zone_custom_heights':
                            zone_customs_save,
                        'zone_roof_constraints':
                            zone_roof_save,
                        'zone_conditioned':
                            zone_conditioned_save,
                        'roof_flags': roof_flags_out,
                        'conditioned_flags': conditioned_out
                    }
                    results['confirmed'] = True
                    form.DialogResult = \
                        WinForms.DialogResult.OK
                    form.Close()

                def on_cancel(sender, e):
                    form.DialogResult = \
                        WinForms.DialogResult.Cancel
                    form.Close()

                btn_confirm.Click += on_confirm
                btn_cancel.Click += on_cancel
                form.ShowDialog()
                return results

            result = run_ui()

            if not result['confirmed']:
                a = "Cancelled - no changes saved"
            else:
                data = result['data']

                save_data = {
                    'heights': data['heights'],
                    'names': data['names'],
                    'levels': data['levels'],
                    'paths': data['paths'],
                    'curves': data['curves'],
                    'level_constraints':
                        data['level_constraints'],
                    'level_custom_heights':
                        data['level_custom_heights'],
                    'zone_overrides':
                        data['zone_overrides'],
                    'zone_custom_heights':
                        data['zone_custom_heights'],
                    'zone_roof_constraints':
                        data['zone_roof_constraints'],
                    'zone_conditioned':
                        data['zone_conditioned'],
                    'roof_flags': data['roof_flags'],
                    'conditioned_flags':
                        data['conditioned_flags']
                }

                write_ok = True
                try:
                    with open(save_path, 'w') as fh:
                        json.dump(save_data, fh, indent=2)
                except Exception as write_err:
                    write_ok = False
                    a = ("Error: could not write to {} - {}. "
                         "Check that fallback_folder is writable, "
                         "then re-open this dialog to re-enter your "
                         "changes.".format(save_path, write_err))
                    print(a)

                if write_ok:
                    total_verts = sum(
                        len(c) for c in data['curves'])
                    a = "Saved {} zones to {}".format(
                        len(data['heights']), save_path)
                    print(a)
                    print("Total saved vertices: {} "
                          "(avg {:.1f} per zone)".format(
                              total_verts,
                              total_verts /
                              float(max(len(data['curves']), 1))))
                    for name, lev, h in zip(
                            data['names'],
                            data['levels'],
                            data['heights']):
                        print("  '{}' on '{}': {:.2f}{}".format(
                            name, lev, h, UNITLABEL))

                if write_ok:
                    try:
                        ghDoc = gh.Instances.ActiveCanvas.Document
                        reader_nickname = "MASS_ExtrudeReader"
                        for obj in ghDoc.Objects:
                            if (hasattr(obj, 'NickName') and
                                    obj.NickName == reader_nickname):
                                obj.ExpireSolution(True)
                                print("Reader updated")
                                break
                        else:
                            print("Set reader nickname to '{}' "
                                  "to enable auto-update".format(
                                      reader_nickname))
                    except Exception as e:
                        print("Could not expire reader: "
                              "{}".format(e))