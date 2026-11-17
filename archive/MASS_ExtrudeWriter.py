#! python3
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
# CONVERSION      - unit conversion factor (from CFG_Units)
# UNITLABEL       - unit label string (from CFG_Units)
# fallback_folder - (optional) folder path to use when the document
#                    has no usable local path, e.g. a model opened
#                    from Autodesk Construction Cloud. Must match
#                    the same input on MASS_ExtrudeReader.
# max_sag         - (optional) max facet deviation from a true arc, in
#                    MODEL units. Default 0.1.
# max_seg         - (optional) hard cap on facets per arc. Default 10.
# Output:
# a - confirmation string
#
# After saving, the component nicknamed READER_NICKNAME is expired so it
# re-reads the file straight away.

READER_NICKNAME = "MASS_ExtrudeReader"


def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


fallback_folder = opt('fallback_folder', None)

# Faceting controls. These decide the vertex density that lands in the JSON,
# and therefore the segment density every downstream script sees - the
# snapper's clustering and the window mapper's face selection both inherit
# whatever is decided here.
MAX_SAG = float(opt('max_sag', 0.1))
MAX_SEG = int(opt('max_seg', 10))
MIN_ARC_SEG = 2

# Default text in the "Custom" height boxes when nothing was saved.
DEFAULT_CUSTOM_HEIGHT = "3.0"

# Top-constraint choice for a zone that sits entirely under roof geometry:
# no level to extrude to first, the mass goes straight up to the roof above
# its footprint. Saved with height 0 and a to_roof flag; MASS_ExtrudeReader
# gives such a zone mode "to_roof" and a probe from its base instead of a
# level extrusion, so its mass is cut from the roof. Extruding such
# a zone to a level first overshoots the roof wherever the roof is lower than
# that level, leaving only slivers below it to attach upward.
TO_ROOF = "To Roof"


def stored_folder(doc):
    """
    Save folder chosen with the HH Energy pyRevit plugin (Zone Plans or
    Setup All), kept in the model's extensible storage on Project
    Information, or None. The GUID and field name must match
    lib/hh_energy_settings.py in the plugin.
    """
    try:
        import clr
        clr.AddReference('RevitAPI')
        from Autodesk.Revit.DB.ExtensibleStorage import Schema
        from System import Guid, String
        schema = Schema.Lookup(Guid("7be241c8-c630-4c0e-8e9a-1c8f71215fd4"))
        if schema is None:
            return None
        entity = doc.ProjectInformation.GetEntity(schema)
        if entity is None or not entity.IsValid():
            return None
        return entity.Get[String]("SaveFolder") or None
    except Exception as err:
        # Said out loud: a silent miss would send this script to a
        # different folder than the plugin writes to.
        print("Could not read the HH Energy save folder from the model: {}".format(err))
        return None


def resolve_project_folder(doc, fallback_folder):
    """
    Directory + base filename used for this file's companion JSON.
    In order: the fallback_folder input whenever it is set (an explicit
    folder is a deliberate choice), then the folder stored in the model
    by the HH Energy plugin, then the document's own saved location.
    Every script that reads or writes a companion JSON uses an
    identical copy of this function (and stored_folder) so they all
    resolve to the same folder, as does the plugin.
    """
    folder = ((fallback_folder or "").strip().strip('"') or
              (stored_folder(doc) or "").strip())
    if folder:
        if os.path.isdir(folder):
            base_name = os.path.splitext(doc.Title)[0]
            return folder, base_name, None
        return None, None, (
            "Save folder does not exist: {}".format(folder))

    doc_path = doc.PathName
    if doc_path and os.path.isdir(os.path.dirname(doc_path)):
        folder = os.path.dirname(doc_path)
        base_name = os.path.splitext(os.path.basename(doc_path))[0]
        return folder, base_name, None

    return None, None, (
        "Document has no local path (likely a cloud model) and no "
        "save folder is set. Pick one with the HH Energy plugin's Zone "
        "Plans button, save the Revit file locally, or connect a "
        "folder path to fallback_folder.")


def expire_reader(nickname):
    """Expire the paired reader component so it recomputes immediately."""
    try:
        gh_doc = ghenv.Component.OnPingDocument()
        for obj in gh_doc.Objects:
            if getattr(obj, 'NickName', None) == nickname:
                obj.ExpireSolution(True)
                print("Reader component expired and updated")
                return
        print("Reader component '{0}' not found - set its nickname "
              "to '{0}' in GH to enable auto-update".format(nickname))
    except Exception as err:
        print("Could not expire reader: {}".format(err))


# ── Geometry helpers ──────────────────────────────────────────────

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
        half = math.acos(min(1.0, ratio))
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
            raw = [revit_curve.GetEndPoint(0), revit_curve.GetEndPoint(1)]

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
                raw = [revit_curve.Evaluate(sweep * i / float(n), False)
                       for i in range(n + 1)]

        else:
            # Ellipse, spline, hermite: no clean sagitta relation,
            # so just spend the cap.
            n = MAX_SEG
            raw = [revit_curve.Evaluate(i / float(n), True)
                   for i in range(n + 1)]

        pts = []
        for p in raw:
            q = rg.Point3d(p.X * CONVERSION, p.Y * CONVERSION, z)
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
    crv_flat = crv.Duplicate()
    crv_flat.Transform(rg.Transform.PlanarProjection(rg.Plane.WorldXY))
    result = crv_flat.Contains(
        rg.Point3d(pt.X, pt.Y, 0), rg.Plane.WorldXY, tol)
    return result == rg.PointContainment.Inside


def point_in_region(pt, outer, holes):
    """Inside the outer boundary and not in any of its holes - a text note in
    a courtyard belongs to the zone drawn there, not the plate around it."""
    return point_in_curve(pt, outer) and not any(
        point_in_curve(pt, hc) for hc in holes)


def curve_area(crv):
    amp = rg.AreaMassProperties.Compute(crv) if crv.IsClosed else None
    return amp.Area if amp else 0.0


def split_loops(loop_crvs):
    """(outer, holes, islands) from one filled region's boundary loops.

    Revit returns a region's loops in no guaranteed order, so the largest is
    taken as the outer boundary. A loop inside it is a hole - unless it sits
    inside one of those holes, i.e. an island drawn in the courtyard. Islands
    and loops entirely outside the outer one are separate pieces of the same
    region, which one zone mass can't represent."""
    ordered = sorted(loop_crvs, key=curve_area, reverse=True)
    outer, holes, islands = ordered[0], [], []
    for lc in ordered[1:]:
        p = lc.PointAtStart
        if point_in_curve(p, outer) and not any(
                point_in_curve(p, hc) for hc in holes):
            holes.append(lc)
        else:
            islands.append(lc)
    return outer, holes, islands


def curve_to_points(crv):
    """Polyline vertices as a serializable list, closing point included."""
    segs = crv.DuplicateSegments()
    if not segs:
        return []
    pts = [[s.PointAtStart.X, s.PointAtStart.Y, s.PointAtStart.Z]
           for s in segs]
    p = segs[-1].PointAtEnd
    pts.append([p.X, p.Y, p.Z])
    return pts


# ── Level helpers ─────────────────────────────────────────────────

def get_level_elevation(level):
    """
    ProjectElevation, not Elevation - must match view_level_z below
    and the MASS_ZoneWriter/Reader scripts. If the level's Elevation
    Base is set to Survey Point, Elevation reports geodetic height,
    so this dialog's displayed elevations and default top-constraint
    guesses would be in a different reference frame than the zone
    geometry. (Zone heights are differences, so a constant offset
    would cancel there - but the absolute values would not.)
    """
    return level.ProjectElevation * CONVERSION


def view_level_z(view):
    """Absolute Z of the view's level, used to place the zone boundary
    curves and text-note points. ProjectElevation for the same reason
    as get_level_elevation."""
    try:
        level = view.GenLevel
        if level:
            return level.ProjectElevation * CONVERSION
    except Exception:
        pass
    return 0.0


def view_level_name(view):
    try:
        level = view.GenLevel
        if level:
            return level.Name
    except Exception:
        pass
    return view.Name


# ── Zone collection ───────────────────────────────────────────────

def collect_zones(views):
    """One record per Filled Region in each energy-zone view, named by the
    text note inside it (nearest to its centroid), or the nearest text note
    in the view, or Zone_<n>."""
    zones = []
    for view_idx, view in enumerate(views):
        level_z = view_level_z(view)
        level_name = view_level_name(view)

        region_curves = []
        for fr in FilteredElementCollector(doc, view.Id).OfClass(FilledRegion):
            try:
                # Every loop, not just the first: a floor plate drawn around
                # a courtyard is one region with an inner loop, and dropping
                # it extrudes a solid block straight through the courtyard.
                loop_crvs = []
                for loop in fr.GetBoundaries():
                    loop_rhino = [rh for rh in (revit_curve_to_rhino(seg, level_z)
                                                for seg in loop) if rh]
                    joined = rg.Curve.JoinCurves(loop_rhino, 0.01) if loop_rhino else None
                    if joined:
                        loop_crvs.append(joined[0])
                if not loop_crvs:
                    continue
                boundary_crv, holes, islands = split_loops(loop_crvs)
                if islands:
                    print("WARNING: a filled region on '{}' has {} separate "
                          "piece(s) besides its main outline - only the main "
                          "outline is extruded. Draw each piece as its own "
                          "filled region.".format(level_name, len(islands)))
                amp = rg.AreaMassProperties.Compute(boundary_crv)
                centroid = amp.Centroid if amp else boundary_crv.PointAtStart
                region_curves.append((boundary_crv, holes, centroid))
            except Exception as err:
                print("Region error: {}".format(err))

        text_items = []
        for tn in FilteredElementCollector(doc, view.Id).OfClass(TextNote):
            try:
                coord = tn.Coord
                pt = rg.Point3d(coord.X * CONVERSION, coord.Y * CONVERSION, level_z)
                text_items.append((tn.Text.strip(), pt))
            except Exception:
                pass

        for zone_idx, (crv, holes, centroid) in enumerate(region_curves):
            inside = [(centroid.DistanceTo(pt), text)
                      for text, pt in text_items if point_in_region(pt, crv, holes)]
            if inside:
                zone_name = min(inside, key=lambda x: x[0])[1]
            elif text_items:
                zone_name = min(text_items,
                                key=lambda x: centroid.DistanceTo(x[1]))[0]
            else:
                zone_name = "Zone_{}".format(zone_idx)

            zones.append({
                'name': zone_name,
                'level': level_name,
                'path': str(gh.Kernel.Data.GH_Path(view_idx, zone_idx)),
                'index': zone_idx,
                'curve': crv,
                'holes': holes,
                # Key used for this zone's saved dialog settings.
                'key': "{}_{}".format(zone_name, zone_idx),
            })
    return zones


def load_previous(save_path):
    if not os.path.exists(save_path):
        return {}
    try:
        with open(save_path, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return {}


# Accepts the current Attached/Detached labels and the legacy
# Conditioned/Unconditioned ones.
ATTIC_MODE_LABELS = {
    "attached": "Attached",
    "detached": "Detached",
    "conditioned": "Attached",
    "unconditioned": "Detached",
}


# ── Dialog ────────────────────────────────────────────────────────

def run_ui(zones_by_level, active_level_names, level_names,
           level_elevations, prev):
    """Constraints dialog. Returns the data dict to save, or None if
    cancelled."""
    results = {'data': None}
    constraint_options = level_names + [TO_ROOF, "Custom"]
    zone_options = ["Use Level"] + constraint_options

    prev_level_constraints = prev.get('level_constraints', {})
    prev_level_customs = prev.get('level_custom_heights', {})
    prev_zone_overrides = prev.get('zone_overrides', {})
    prev_zone_customs = prev.get('zone_custom_heights', {})
    prev_zone_roof = prev.get('zone_roof_constraints', {})
    prev_zone_conditioned = prev.get('zone_conditioned', {})

    # ── Palette / fonts (same visual language as the
    # MASS_ZoneWriter dialog) ──────────────────────────────────
    C_DARK = Drawing.Color.FromArgb(44, 62, 80)
    C_LEGEND_BG = Drawing.Color.FromArgb(245, 247, 249)
    C_LEGEND_FG = Drawing.Color.FromArgb(90, 100, 110)
    C_COLHDR_BG = Drawing.Color.FromArgb(223, 230, 237)
    C_BTN_BAR = Drawing.Color.FromArgb(236, 240, 241)
    C_LEVEL_BAND = Drawing.Color.FromArgb(210, 223, 238)
    C_ZONE_A = Drawing.Color.FromArgb(250, 251, 252)
    C_ZONE_B = Drawing.Color.FromArgb(239, 242, 246)
    C_TEXT = Drawing.Color.FromArgb(30, 30, 30)
    C_MUTED = Drawing.Color.FromArgb(110, 118, 128)
    C_ACCENT = Drawing.Color.FromArgb(41, 128, 185)
    C_GROUP_BORDER = Drawing.Color.FromArgb(198, 214, 230)
    C_CONFIRM = Drawing.Color.FromArgb(39, 174, 96)
    C_CANCEL = Drawing.Color.FromArgb(231, 76, 60)

    F_TITLE = Drawing.Font("Segoe UI", 13.0, Drawing.FontStyle.Bold)
    F_LEGEND = Drawing.Font("Segoe UI", 8.5)
    F_COLHDR = Drawing.Font("Segoe UI", 9.0, Drawing.FontStyle.Bold)
    F_LEVEL = Drawing.Font("Segoe UI", 10.0, Drawing.FontStyle.Bold)
    F_INPUT = Drawing.Font("Segoe UI", 9.0)
    F_BTN = Drawing.Font("Segoe UI", 9.0, Drawing.FontStyle.Bold)

    # Column proportions (percent of row width, except COL_MARK which is a
    # fixed-width accent strip) - shared by the column header and every
    # level/zone row so columns always line up, regardless of form width
    # or font-driven DPI scaling.
    COLUMNS = [
        (WinForms.SizeType.Absolute, 10.0),   # accent mark
        (WinForms.SizeType.Percent, 33.0),    # level / zone name
        (WinForms.SizeType.Percent, 20.0),    # top constraint
        (WinForms.SizeType.Percent, 12.0),    # custom height
        (WinForms.SizeType.Percent, 9.0),     # roof
        (WinForms.SizeType.Percent, 20.0),    # attic mode
    ]
    ROW_H = 30
    H_HEADER = 40
    H_LEGEND = 86
    H_COLHDR = 26
    ANCHOR_TLR = (WinForms.AnchorStyles.Top |
                  WinForms.AnchorStyles.Left |
                  WinForms.AnchorStyles.Right)

    def add_columns(panel):
        panel.ColumnCount = len(COLUMNS)
        for size_type, value in COLUMNS:
            panel.ColumnStyles.Add(WinForms.ColumnStyle(size_type, value))

    def make_label(text, font, color, width, height, padding):
        lbl = WinForms.Label()
        lbl.Text = text
        lbl.AutoSize = False
        lbl.Font = font
        lbl.ForeColor = color
        lbl.Location = Drawing.Point(2, 2)
        lbl.Size = Drawing.Size(width, height)
        lbl.Anchor = ANCHOR_TLR
        lbl.TextAlign = Drawing.ContentAlignment.MiddleLeft
        lbl.Padding = padding
        return lbl

    def make_combo(options, selected):
        cb = WinForms.ComboBox()
        cb.Location = Drawing.Point(4, 2)
        cb.Size = Drawing.Size(100, 24)
        cb.Anchor = ANCHOR_TLR
        cb.DropDownStyle = WinForms.ComboBoxStyle.DropDownList
        cb.FlatStyle = WinForms.FlatStyle.Flat
        cb.Font = F_INPUT
        for o in options:
            cb.Items.Add(o)
        cb.SelectedItem = selected
        return cb

    def make_custom_entry(text, combo):
        """Height text box, visible only while combo is on "Custom"."""
        tb = WinForms.TextBox()
        tb.Text = str(text)
        tb.Location = Drawing.Point(4, 3)
        tb.Size = Drawing.Size(60, 22)
        tb.Anchor = ANCHOR_TLR
        tb.Font = F_INPUT

        def sync(sender, args):
            tb.Visible = (combo.SelectedItem == "Custom")
        combo.SelectedIndexChanged += sync
        sync(None, None)
        return tb

    def apply_combo_accent(cb, specials):
        # Colour the closed combo so "Use Level" / "Custom"
        # read as distinct from a plain level selection.
        def upd(sender, args):
            val = str(cb.SelectedItem) if cb.SelectedItem is not None else ""
            cb.ForeColor = C_ACCENT if val in specials else C_TEXT
        cb.SelectedIndexChanged += upd
        upd(None, None)

    def make_button(text, width, x, color):
        btn = WinForms.Button()
        btn.Text = text
        btn.Size = Drawing.Size(width, 34)
        btn.Anchor = WinForms.AnchorStyles.Top | WinForms.AnchorStyles.Right
        btn.Location = Drawing.Point(x, 9)
        btn.BackColor = color
        btn.ForeColor = Drawing.Color.White
        btn.FlatStyle = WinForms.FlatStyle.Flat
        btn.FlatAppearance.BorderSize = 0
        btn.Font = F_BTN
        return btn

    form = WinForms.Form()
    form.Text = "Zone Extrusion Heights"
    form.FormBorderStyle = WinForms.FormBorderStyle.Sizable
    form.BackColor = Drawing.Color.White
    form.Font = F_INPUT
    form.AutoScaleMode = WinForms.AutoScaleMode.Font

    # Open on whichever monitor the user is actually on, and never larger
    # than that monitor's working area - this is what keeps the dialog from
    # looking oversized, offset, or inconsistently scaled on secondary/
    # high-DPI screens.
    work = WinForms.Screen.FromPoint(WinForms.Cursor.Position).WorkingArea
    form.Width = min(800, work.Width - 40)
    form.Height = min(720, work.Height - 40)
    form.MinimumSize = Drawing.Size(
        min(680, work.Width - 40), min(480, work.Height - 40))
    form.StartPosition = WinForms.FormStartPosition.Manual
    form.Location = Drawing.Point(
        work.X + (work.Width - form.Width) // 2,
        work.Y + (work.Height - form.Height) // 2)

    tip = WinForms.ToolTip()
    tip.AutoPopDelay = 12000
    tip.InitialDelay = 400
    tip.ReshowDelay = 200

    # ── Top region (header + legend + column headers) ──
    # All three live inside ONE top-docked panel, positioned absolutely and
    # stretched via Anchor. Stacking three separate Dock=Top controls is
    # order-dependent and was scrambling the layout, so keep the form to a
    # single Top + Bottom + Fill.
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
    header.Anchor = ANCHOR_TLR
    header.TextAlign = Drawing.ContentAlignment.MiddleCenter
    header.BackColor = C_DARK
    header.ForeColor = Drawing.Color.White
    top_panel.Controls.Add(header)

    legend = WinForms.Label()
    legend.AutoSize = False
    legend.Location = Drawing.Point(0, H_HEADER)
    legend.Size = Drawing.Size(row_w, H_LEGEND)
    legend.Anchor = ANCHOR_TLR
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
        "{1}:  for a zone entirely under roof - it extrudes straight "
        "up to the roof above its footprint, with no level in between.\n"
        "Roof:  check to add an attic on a zone, then pick "
        "Attached (attic joins the zone below) or Detached "
        "(attic becomes its own zone).".format(UNITLABEL, TO_ROOF))
    top_panel.Controls.Add(legend)

    colhdr = WinForms.Panel()
    colhdr.Location = Drawing.Point(0, H_HEADER + H_LEGEND)
    colhdr.Size = Drawing.Size(row_w, H_COLHDR)
    colhdr.Anchor = ANCHOR_TLR
    colhdr.BackColor = C_COLHDR_BG
    top_panel.Controls.Add(colhdr)

    colhdr_table = WinForms.TableLayoutPanel()
    colhdr_table.Dock = WinForms.DockStyle.Fill
    colhdr_table.BackColor = C_COLHDR_BG
    colhdr_table.RowCount = 1
    add_columns(colhdr_table)
    colhdr.Controls.Add(colhdr_table)

    colhdr_items = ["Level / Zone", "Top constraint",
                    "Custom ({})".format(UNITLABEL), "Roof", "Attic"]
    for col_idx, text in enumerate(colhdr_items, start=1):
        colhdr_table.Controls.Add(
            make_label(text, F_COLHDR, C_DARK, 150, H_COLHDR - 4,
                       WinForms.Padding(4, 0, 4, 0)),
            col_idx, 0)

    # ── Confirm / Cancel buttons ──────────────────────
    btn_panel = WinForms.Panel()
    btn_panel.Height = 52
    btn_panel.Dock = WinForms.DockStyle.Bottom
    btn_panel.BackColor = C_BTN_BAR
    form.Controls.Add(btn_panel)

    btn_confirm = make_button("Confirm", 120, form.ClientSize.Width - 240, C_CONFIRM)
    btn_cancel = make_button("Cancel", 100, form.ClientSize.Width - 110, C_CANCEL)
    btn_panel.Controls.Add(btn_confirm)
    btn_panel.Controls.Add(btn_cancel)

    # ── Scrollable body ───────────────────────────────
    scroll_panel = WinForms.Panel()
    scroll_panel.Dock = WinForms.DockStyle.Fill
    scroll_panel.AutoScroll = True
    scroll_panel.BackColor = Drawing.Color.White
    form.Controls.Add(scroll_panel)
    # Dock layout is resolved last-added -> first, and a Fill control claims
    # whatever space is left when it is processed. Move it to the front of
    # the z-order so it is laid out AFTER top_panel/btn_panel have reserved
    # their edges -> it fills the space between them, not the whole form.
    scroll_panel.BringToFront()

    def make_row(parent, y, color, is_zone):
        row = WinForms.TableLayoutPanel()
        row.Location = Drawing.Point(0, y)
        row.Size = Drawing.Size(parent.ClientSize.Width, ROW_H)
        row.Anchor = ANCHOR_TLR
        row.BackColor = color
        row.RowCount = 1
        add_columns(row)
        if is_zone:
            # Continuous accent strip along zone rows only (level rows
            # leave column 0 blank) - a quiet visual cue that these rows
            # hang off the level row above them.
            mark = WinForms.Panel()
            mark.Dock = WinForms.DockStyle.Fill
            mark.BackColor = C_ACCENT
            row.Controls.Add(mark, 0, 0)
        parent.Controls.Add(row)
        return row

    def make_group(y, content_height):
        # A thin bordered box (via padding + background colour, since Panel
        # has no native border weight control) around one level and all of
        # its zones, so the level-to-zone hierarchy reads as a single visual
        # unit rather than a flat list of rows.
        outer = WinForms.Panel()
        outer.Location = Drawing.Point(0, y)
        outer.Size = Drawing.Size(scroll_panel.ClientSize.Width, content_height + 2)
        outer.Anchor = ANCHOR_TLR
        outer.BackColor = C_GROUP_BORDER
        outer.Padding = WinForms.Padding(1)
        scroll_panel.Controls.Add(outer)

        inner = WinForms.Panel()
        inner.Dock = WinForms.DockStyle.Fill
        inner.BackColor = Drawing.Color.White
        outer.Controls.Add(inner)
        return inner

    level_controls = {}     # level name -> (combo, custom entry)
    zone_controls = []      # (zone, combo, entry, roof_check, cond_combo)
    y_pos = 8
    zone_stripe = 0

    for level_name in active_level_names:
        level_zones = zones_by_level[level_name]
        lev_elev = level_elevations.get(level_name, 0)

        group_height = ROW_H * (1 + len(level_zones))
        group_inner = make_group(y_pos, group_height)

        lev_row = make_row(group_inner, 0, C_LEVEL_BAND, False)
        lev_row.Controls.Add(make_label(
            "{} ({:.2f}{})".format(level_name, lev_elev, UNITLABEL),
            F_LEVEL, C_DARK, 200, ROW_H - 4, WinForms.Padding(8, 0, 0, 0)),
            1, 0)

        saved_lev = prev_level_constraints.get(level_name)
        if saved_lev in constraint_options:
            lev_default = saved_lev
        else:
            # Default to the next level up, or Custom at the top.
            above = sorted((n for n in level_names
                            if level_elevations.get(n, 0) > lev_elev),
                           key=lambda n: level_elevations[n])
            lev_default = above[0] if above else "Custom"
        lev_combo = make_combo(constraint_options, lev_default)
        apply_combo_accent(lev_combo, [TO_ROOF, "Custom"])
        lev_row.Controls.Add(lev_combo, 2, 0)

        lev_entry = make_custom_entry(
            prev_level_customs.get(level_name, DEFAULT_CUSTOM_HEIGHT), lev_combo)
        lev_row.Controls.Add(lev_entry, 3, 0)
        level_controls[level_name] = (lev_combo, lev_entry)
        # Roof/Attic columns (4, 5) are intentionally left blank on the
        # level row - only zones carry a roof.

        for zi, zone in enumerate(level_zones):
            zone_key = zone['key']
            stripe = C_ZONE_A if zone_stripe % 2 == 0 else C_ZONE_B
            zone_stripe += 1
            z_row = make_row(group_inner, ROW_H * (1 + zi), stripe, True)

            z_row.Controls.Add(make_label(
                zone['name'], F_INPUT, C_MUTED, 200, ROW_H - 4,
                WinForms.Padding(12, 0, 0, 0)), 1, 0)

            # "Use Level" pinned first, "Custom" last, so the two special
            # behaviours aren't buried in the list of levels.
            saved_ov = prev_zone_overrides.get(zone_key, "Use Level")
            zone_combo = make_combo(
                zone_options, saved_ov if saved_ov in zone_options else "Use Level")
            apply_combo_accent(zone_combo, ["Use Level", TO_ROOF, "Custom"])
            tip.SetToolTip(
                zone_combo,
                "Use Level: inherit this level's top constraint.\n"
                "{}: extrude straight up to the roof above this zone.\n"
                "Custom: type an exact height for this zone only.".format(TO_ROOF))
            z_row.Controls.Add(zone_combo, 2, 0)

            zone_entry = make_custom_entry(
                prev_zone_customs.get(zone_key, DEFAULT_CUSTOM_HEIGHT), zone_combo)
            z_row.Controls.Add(zone_entry, 3, 0)

            roof_check = WinForms.CheckBox()
            roof_check.Text = "Roof"
            roof_check.AutoSize = False
            roof_check.Font = F_INPUT
            roof_check.ForeColor = C_TEXT
            roof_check.Location = Drawing.Point(2, 5)
            roof_check.Size = Drawing.Size(80, 20)
            roof_check.Anchor = ANCHOR_TLR
            roof_check.Checked = bool(prev_zone_roof.get(zone_key, False))
            tip.SetToolTip(roof_check, "Add a sloped attic on top of this zone.")
            z_row.Controls.Add(roof_check, 4, 0)

            cond_combo = make_combo(
                ["Attached", "Detached"],
                ATTIC_MODE_LABELS.get(
                    str(prev_zone_conditioned.get(zone_key, "Attached")).strip().lower(),
                    "Attached"))
            tip.SetToolTip(
                cond_combo,
                "Attached: attic joins the zone below as one zone.\n"
                "Detached: attic becomes its own separate zone.")
            z_row.Controls.Add(cond_combo, 5, 0)

            def make_roof_sync(zc, lc, rc, cc):
                # A To Roof zone already reaches the roof, so it can't take
                # an attic. Its effective constraint can come from the level
                # row, so this re-runs when either combo changes.
                def sync(sender, args):
                    eff = lc.SelectedItem if zc.SelectedItem == "Use Level" \
                        else zc.SelectedItem
                    to_roof = (eff == TO_ROOF)
                    rc.Enabled = not to_roof
                    cc.Enabled = rc.Checked and not to_roof
                return sync

            roof_sync = make_roof_sync(zone_combo, lev_combo, roof_check, cond_combo)
            roof_check.CheckedChanged += roof_sync
            zone_combo.SelectedIndexChanged += roof_sync
            lev_combo.SelectedIndexChanged += roof_sync
            roof_sync(None, None)

            zone_controls.append(
                (zone, zone_combo, zone_entry, roof_check, cond_combo))

        # +2 border padding, +10 gap before the next level's group.
        y_pos += group_height + 12

    def show_error(text, title, icon):
        WinForms.MessageBox.Show(text, title, WinForms.MessageBoxButtons.OK, icon)

    def on_confirm(sender, args):
        data = {
            'heights': [],
            'names': [],
            'levels': [],
            'paths': [],
            'curves': [],
            'level_constraints': {},
            'level_custom_heights': {},
            'zone_overrides': {},
            'zone_custom_heights': {},
            'zone_roof_constraints': {},
            'zone_conditioned': {},
            'roof_flags': [],
            'conditioned_flags': [],
            # Parallel to 'curves': each zone's inner loops (courtyards).
            'holes': [],
            'to_roof_flags': [],
        }

        for level_name, (combo, entry) in level_controls.items():
            data['level_constraints'][level_name] = combo.SelectedItem
            data['level_custom_heights'][level_name] = entry.Text

        for zone, combo, entry, roof_check, cond_combo in zone_controls:
            level_name = zone['level']
            zone_key = zone['key']
            zone_override = combo.SelectedItem
            roof_on = bool(roof_check.Checked)
            cond_val = cond_combo.SelectedItem or "Attached"
            data['zone_overrides'][zone_key] = zone_override
            data['zone_custom_heights'][zone_key] = entry.Text
            data['zone_roof_constraints'][zone_key] = roof_on
            data['zone_conditioned'][zone_key] = cond_val

            if zone_override == "Use Level":
                lev_combo, lev_entry = level_controls[level_name]
                constraint = lev_combo.SelectedItem
                custom_text = lev_entry.Text
            else:
                constraint = zone_override
                custom_text = entry.Text

            to_roof = (constraint == TO_ROOF)
            if to_roof:
                # No level top: Grasshopper finds the roof above instead.
                height = 0.0
            elif constraint == "Custom":
                try:
                    height = float(custom_text)
                except ValueError:
                    show_error("Invalid height for zone '{}'.".format(zone['name']),
                               "Input Error", WinForms.MessageBoxIcon.Error)
                    return
            else:
                height = (level_elevations.get(constraint, 0) -
                          level_elevations.get(level_name, 0))
                if height <= 0:
                    show_error(
                        "Zone '{}': top '{}' is not above base level '{}'.".format(
                            zone['name'], constraint, level_name),
                        "Height Warning", WinForms.MessageBoxIcon.Warning)
                    return

            # The curve vertices are already the deliberate facets chosen in
            # revit_curve_to_rhino, so this just records them verbatim.
            data['curves'].append(curve_to_points(zone['curve']))
            data['holes'].append([curve_to_points(hc) for hc in zone['holes']])
            data['heights'].append(height)
            data['names'].append(zone['name'])
            data['levels'].append(level_name)
            data['paths'].append(zone['path'])
            # The checkbox state is still kept in zone_roof_constraints so
            # switching back off To Roof restores it, but a To Roof zone
            # never gets an attic: a disabled checkbox can still be ticked.
            data['roof_flags'].append(roof_on and not to_roof)
            data['conditioned_flags'].append(cond_val)
            data['to_roof_flags'].append(to_roof)

        results['data'] = data
        form.DialogResult = WinForms.DialogResult.OK
        form.Close()

    def on_cancel(sender, args):
        form.DialogResult = WinForms.DialogResult.Cancel
        form.Close()

    btn_confirm.Click += on_confirm
    btn_cancel.Click += on_cancel
    form.ShowDialog()
    return results['data']


# ── Main ──────────────────────────────────────────────────────────

if not run:
    a = "Idle - click to refresh zones and edit constraints"
else:
    save_dir, doc_name, path_error = resolve_project_folder(doc, fallback_folder)
    if path_error:
        a = "Error: {}".format(path_error)
    else:
        save_path = os.path.join(save_dir, "{}_zone_constraints.json".format(doc_name))

        print("Querying zones from {} views...".format(len(views)))
        print("Faceting: max sagitta {}{}, cap {} facets per arc".format(
            MAX_SAG, UNITLABEL, MAX_SEG))
        zones = collect_zones(views)
        print("Found {} zones total".format(len(zones)))

        if not zones:
            a = ("No zones found - draw Filled Regions "
                 "in the Energy Zone views first")
        else:
            level_elevations = {lvl.Name: get_level_elevation(lvl)
                                for lvl in all_levels}
            level_names = sorted(level_elevations, key=level_elevations.get)

            zones_by_level = {}
            for zone in zones:
                zones_by_level.setdefault(zone['level'], []).append(zone)
            active_level_names = [n for n in level_names if n in zones_by_level]

            data = run_ui(zones_by_level, active_level_names, level_names,
                          level_elevations, load_previous(save_path))

            if data is None:
                a = "Cancelled - no changes saved"
            else:
                try:
                    with open(save_path, 'w', encoding='utf-8') as fh:
                        json.dump(data, fh, indent=2)
                except Exception as write_err:
                    a = ("Error: could not write to {} - {}. "
                         "Check that fallback_folder is writable, "
                         "then re-open this dialog to re-enter your "
                         "changes.".format(save_path, write_err))
                    print(a)
                else:
                    total_verts = sum(len(c) for c in data['curves'])
                    a = "Saved {} zones to {}".format(len(data['heights']), save_path)
                    print(a)
                    print("Total saved vertices: {} (avg {:.1f} per zone)".format(
                        total_verts,
                        total_verts / float(max(len(data['curves']), 1))))
                    for name, lev, h, to_roof, holes in zip(
                            data['names'], data['levels'], data['heights'],
                            data['to_roof_flags'], data['holes']):
                        print("  '{}' on '{}': {}{}".format(
                            name, lev,
                            TO_ROOF.lower() if to_roof
                            else "{:.2f}{}".format(h, UNITLABEL),
                            ", {} hole(s)".format(len(holes)) if holes else ""))

                    expire_reader(READER_NICKNAME)
