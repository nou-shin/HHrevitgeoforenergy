#! python3
import clr
clr.AddReference('System.Windows.Forms')
clr.AddReference('System.Drawing')
import System.Windows.Forms as WinForms
import System.Drawing as Drawing
import json
import os

# Inputs:
# run             - Boolean (Button)
# all_levels      - flat list of all Revit Level elements
# doc             - Revit document
# CONVERSION      - unit conversion factor (from CFG_Units)
# UNITLABEL       - unit label string (from CFG_Units)
# fallback_folder - (optional) folder path to use when the document
#                    has no usable local path, e.g. a model opened
#                    from Autodesk Construction Cloud. Must match
#                    the same input on MASS_ZoneReader.
# Output:
# a - confirmation string
#
# After saving, the component nicknamed READER_NICKNAME is expired so it
# re-reads the file straight away.

READER_NICKNAME = "MASS_ZoneReader"

try:
    fallback_folder
except NameError:
    fallback_folder = None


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


def get_level_elevation(level):
    """
    ProjectElevation, not Elevation. Level.Elevation's meaning
    depends on the level's "Elevation Base" type parameter -
    if that's set to Survey Point (common on real, site-
    coordinated projects), Elevation reports true geodetic
    elevation above sea level, far away from everything actually
    modeled near local origin. ProjectElevation always reports
    relative to the project origin regardless of what Elevation
    Base is set to, so it's the one that lines up with where
    converted geometry actually lands.
    """
    return level.ProjectElevation * CONVERSION


def load_saved_level_names(save_path):
    if not os.path.exists(save_path):
        return []
    try:
        with open(save_path, 'r', encoding='utf-8') as fh:
            return json.load(fh).get('level_names', [])
    except Exception:
        return []


def run_ui(levels, previously_saved):
    """Level picker dialog. Returns the selected levels sorted by
    elevation, or None if cancelled."""
    results = {'selected': None}

    # ── Palette / fonts (shared visual language with the
    # MASS_ExtrudeWriter dialog) ─────────────────────────────────
    C_DARK = Drawing.Color.FromArgb(44, 62, 80)
    C_BTN_BAR = Drawing.Color.FromArgb(236, 240, 241)
    C_COLHDR_BG = Drawing.Color.FromArgb(223, 230, 237)
    C_ROW_A = Drawing.Color.FromArgb(250, 251, 252)
    C_ROW_B = Drawing.Color.FromArgb(239, 242, 246)
    C_TEXT = Drawing.Color.FromArgb(30, 30, 30)
    C_CONFIRM = Drawing.Color.FromArgb(39, 174, 96)
    C_CANCEL = Drawing.Color.FromArgb(231, 76, 60)
    C_TOGGLE = Drawing.Color.FromArgb(52, 100, 145)

    F_HEADER = Drawing.Font("Segoe UI", 12.0, Drawing.FontStyle.Bold)
    F_COLHDR = Drawing.Font("Segoe UI", 9.0, Drawing.FontStyle.Bold)
    F_ROW = Drawing.Font("Segoe UI", 9.0)
    F_BTN = Drawing.Font("Segoe UI", 9.0, Drawing.FontStyle.Bold)

    # Column proportions (percent of row width), shared by
    # the header row and every data row so they stay aligned
    # regardless of form width or font-driven DPI scaling.
    COL_NAME = 55.0
    COL_ELEV = 30.0
    COL_INCLUDE = 15.0
    ROW_H = 30

    def add_columns(panel):
        for pct in (COL_NAME, COL_ELEV, COL_INCLUDE):
            panel.ColumnStyles.Add(
                WinForms.ColumnStyle(WinForms.SizeType.Percent, pct))

    def make_button(text, width, x, anchor, color):
        btn = WinForms.Button()
        btn.Text = text
        btn.Size = Drawing.Size(width, 34)
        btn.Location = Drawing.Point(x, 8)
        btn.Anchor = WinForms.AnchorStyles.Bottom | anchor
        btn.BackColor = color
        btn.ForeColor = Drawing.Color.White
        btn.FlatStyle = WinForms.FlatStyle.Flat
        btn.FlatAppearance.BorderSize = 0
        btn.Font = F_BTN
        return btn

    form = WinForms.Form()
    form.Text = "Select Active Levels"
    form.Font = F_ROW
    form.AutoScaleMode = WinForms.AutoScaleMode.Font
    form.FormBorderStyle = WinForms.FormBorderStyle.Sizable
    form.BackColor = Drawing.Color.White
    form.MinimumSize = Drawing.Size(420, 320)

    # Open on whichever monitor the user is actually on, and
    # never larger than that monitor's working area - this is
    # what keeps the dialog from looking oversized, offset,
    # or inconsistently scaled on secondary/high-DPI screens.
    work = WinForms.Screen.FromPoint(WinForms.Cursor.Position).WorkingArea
    form.Width = min(520, work.Width - 40)
    form.Height = min(560, work.Height - 40)
    form.StartPosition = WinForms.FormStartPosition.Manual
    form.Location = Drawing.Point(
        work.X + (work.Width - form.Width) // 2,
        work.Y + (work.Height - form.Height) // 2)

    header = WinForms.Label()
    header.Text = "Select levels to include in the energy model"
    header.Font = F_HEADER
    header.Height = 40
    header.Dock = WinForms.DockStyle.Top
    header.TextAlign = Drawing.ContentAlignment.MiddleCenter
    header.BackColor = C_DARK
    header.ForeColor = Drawing.Color.White
    form.Controls.Add(header)

    colhdr = WinForms.TableLayoutPanel()
    colhdr.Dock = WinForms.DockStyle.Top
    colhdr.Height = 28
    colhdr.BackColor = C_COLHDR_BG
    colhdr.ColumnCount = 4
    colhdr.RowCount = 1
    add_columns(colhdr)
    # 4th column is a spacer matching the scroll panel's
    # scrollbar width, so header columns line up with rows.
    colhdr.ColumnStyles.Add(WinForms.ColumnStyle(
        WinForms.SizeType.Absolute,
        float(WinForms.SystemInformation.VerticalScrollBarWidth)))
    form.Controls.Add(colhdr)

    colhdr_items = [
        ("Level Name", Drawing.ContentAlignment.MiddleLeft),
        ("Elevation ({})".format(UNITLABEL), Drawing.ContentAlignment.MiddleLeft),
        ("Include", Drawing.ContentAlignment.MiddleCenter)]
    for col_idx, (col_text, align) in enumerate(colhdr_items):
        lbl = WinForms.Label()
        lbl.Text = col_text
        lbl.Font = F_COLHDR
        lbl.ForeColor = C_DARK
        lbl.Dock = WinForms.DockStyle.Fill
        lbl.TextAlign = align
        lbl.Padding = WinForms.Padding(8, 0, 4, 0)
        colhdr.Controls.Add(lbl, col_idx, 0)
    colhdr.Controls.Add(WinForms.Panel(), 3, 0)

    btn_panel = WinForms.Panel()
    btn_panel.Height = 50
    btn_panel.Dock = WinForms.DockStyle.Bottom
    btn_panel.BackColor = C_BTN_BAR
    form.Controls.Add(btn_panel)

    btn_toggle = make_button("Select None", 130, 10,
                             WinForms.AnchorStyles.Left, C_TOGGLE)
    btn_confirm = make_button("Confirm", 120, form.ClientSize.Width - 240,
                              WinForms.AnchorStyles.Right, C_CONFIRM)
    btn_cancel = make_button("Cancel", 100, form.ClientSize.Width - 110,
                             WinForms.AnchorStyles.Right, C_CANCEL)
    for btn in (btn_toggle, btn_confirm, btn_cancel):
        btn_panel.Controls.Add(btn)

    scroll_panel = WinForms.Panel()
    scroll_panel.Dock = WinForms.DockStyle.Fill
    scroll_panel.AutoScroll = True
    scroll_panel.BackColor = Drawing.Color.White
    form.Controls.Add(scroll_panel)
    # Dock layout resolves last-added -> first; bring Fill to
    # the front so it lays out after top/bottom docks have
    # claimed their space instead of filling the whole form.
    scroll_panel.BringToFront()

    def make_row(y, color):
        row = WinForms.TableLayoutPanel()
        row.Location = Drawing.Point(0, y)
        row.Size = Drawing.Size(scroll_panel.ClientSize.Width, ROW_H)
        row.Anchor = (WinForms.AnchorStyles.Top |
                      WinForms.AnchorStyles.Left |
                      WinForms.AnchorStyles.Right)
        row.BackColor = color
        row.ColumnCount = 3
        row.RowCount = 1
        add_columns(row)
        scroll_panel.Controls.Add(row)
        return row

    def make_label(text, padding_left):
        lbl = WinForms.Label()
        lbl.Text = text
        lbl.Font = F_ROW
        lbl.ForeColor = C_TEXT
        lbl.Dock = WinForms.DockStyle.Fill
        lbl.TextAlign = Drawing.ContentAlignment.MiddleLeft
        lbl.Padding = WinForms.Padding(padding_left, 0, 0, 0)
        return lbl

    checkboxes = []     # (checkbox, level), in elevation order
    for i, level in enumerate(levels):
        name = level.Name
        row = make_row(i * ROW_H, C_ROW_A if i % 2 == 0 else C_ROW_B)
        row.Controls.Add(make_label(name, 8), 0, 0)
        row.Controls.Add(make_label(
            "{:.2f}{}".format(get_level_elevation(level), UNITLABEL), 0), 1, 0)

        chk = WinForms.CheckBox()
        chk.Checked = (name in previously_saved) if previously_saved else True
        chk.Dock = WinForms.DockStyle.Fill
        chk.TextAlign = Drawing.ContentAlignment.MiddleCenter
        chk.CheckAlign = Drawing.ContentAlignment.MiddleCenter
        row.Controls.Add(chk, 2, 0)

        checkboxes.append((chk, level))

    def any_unchecked():
        return any(not chk.Checked for chk, _ in checkboxes)

    def update_toggle_text():
        btn_toggle.Text = "Select All" if any_unchecked() else "Select None"

    def on_toggle(sender, args):
        new_state = any_unchecked()
        for chk, _ in checkboxes:
            chk.Checked = new_state
        update_toggle_text()

    def on_confirm(sender, args):
        selected = [level for chk, level in checkboxes if chk.Checked]
        if not selected:
            WinForms.MessageBox.Show(
                "Please select at least one level.",
                "No Levels Selected",
                WinForms.MessageBoxButtons.OK,
                WinForms.MessageBoxIcon.Warning)
            return
        results['selected'] = selected
        form.DialogResult = WinForms.DialogResult.OK
        form.Close()

    def on_cancel(sender, args):
        form.DialogResult = WinForms.DialogResult.Cancel
        form.Close()

    btn_toggle.Click += on_toggle
    btn_confirm.Click += on_confirm
    btn_cancel.Click += on_cancel
    update_toggle_text()
    form.ShowDialog()
    return results['selected']


if not run:
    a = "Idle - click button to open level selector"
else:
    save_dir, doc_name, path_error = resolve_project_folder(doc, fallback_folder)
    if path_error:
        print(path_error)
        a = "Error: {}".format(path_error)
    else:
        save_path = os.path.join(save_dir, "{}_energy_zones.json".format(doc_name))

        selected = run_ui(sorted(all_levels, key=get_level_elevation),
                          load_saved_level_names(save_path))

        if selected is None:
            a = "Cancelled - no changes saved"
        else:
            data = {
                'level_names': [lvl.Name for lvl in selected],
                'level_elevations': {
                    lvl.Name: get_level_elevation(lvl) for lvl in selected}
            }
            with open(save_path, 'w', encoding='utf-8') as fh:
                json.dump(data, fh, indent=2)

            a = "Saved {} levels to {}".format(len(selected), save_path)
            print(a)
            for lvl in selected:
                print("  {} ({:.2f}{})".format(
                    lvl.Name, get_level_elevation(lvl), UNITLABEL))

            expire_reader(READER_NICKNAME)
