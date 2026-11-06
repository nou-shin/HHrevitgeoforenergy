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
# fallback_folder - (optional) folder path to use when the document
#                    has no usable local path, e.g. a model opened
#                    from Autodesk Construction Cloud. Must match
#                    the same input on LevelsReader.
# Output:
# a - confirmation string

try:
    fallback_folder
except NameError:
    fallback_folder = None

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
    a = "Idle - click button to open level selector"
else:
    save_dir, doc_name, path_error = resolve_project_folder(
        doc, fallback_folder)
    if path_error:
        print(path_error)
        a = "Error: {}".format(path_error)
    else:
        save_path = os.path.join(
            save_dir, "{}_energy_zones.json".format(doc_name))

        def get_level_name(level):
            return level.Name

        def get_level_elevation(level):
            """
            ProjectElevation, not Elevation. Level.Elevation's meaning
            depends on the level's "Elevation Base" type parameter -
            if that's set to Survey Point (common on real, site-
            coordinated projects), Elevation reports true geodetic
            elevation above sea level, which is why these levels were
            showing 3000+ ft while everything actually modeled sits
            near local origin. ProjectElevation always reports
            relative to the project origin regardless of what
            Elevation Base is set to, so it's the one that should
            line up with where converted geometry actually lands.
            """
            return level.ProjectElevation * CONVERSION

        def run_ui():
            results = {'confirmed': False, 'selected': []}

            # ── Palette / fonts (shared visual language with the
            # Constraints dialog) ──────────────────────────────────
            C_DARK = Drawing.Color.FromArgb(44, 62, 80)
            C_BTN_BAR = Drawing.Color.FromArgb(236, 240, 241)
            C_COLHDR_BG = Drawing.Color.FromArgb(223, 230, 237)
            C_ROW_A = Drawing.Color.FromArgb(250, 251, 252)
            C_ROW_B = Drawing.Color.FromArgb(239, 242, 246)
            C_TEXT = Drawing.Color.FromArgb(30, 30, 30)
            C_CONFIRM = Drawing.Color.FromArgb(39, 174, 96)
            C_CANCEL = Drawing.Color.FromArgb(231, 76, 60)
            C_TOGGLE = Drawing.Color.FromArgb(52, 100, 145)

            F_HEADER = Drawing.Font(
                "Segoe UI", 12, Drawing.FontStyle.Bold)
            F_COLHDR = Drawing.Font(
                "Segoe UI", 9, Drawing.FontStyle.Bold)
            F_ROW = Drawing.Font("Segoe UI", 9)
            F_BTN = Drawing.Font("Segoe UI", 9, Drawing.FontStyle.Bold)

            # Column proportions (percent of row width), shared by
            # the header row and every data row so they stay aligned
            # regardless of form width or font-driven DPI scaling.
            COL_NAME = 55
            COL_ELEV = 30
            COL_INCLUDE = 15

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
            screen = WinForms.Screen.FromPoint(WinForms.Cursor.Position)
            work = screen.WorkingArea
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
            colhdr.ColumnStyles.Add(WinForms.ColumnStyle(
                WinForms.SizeType.Percent, COL_NAME))
            colhdr.ColumnStyles.Add(WinForms.ColumnStyle(
                WinForms.SizeType.Percent, COL_ELEV))
            colhdr.ColumnStyles.Add(WinForms.ColumnStyle(
                WinForms.SizeType.Percent, COL_INCLUDE))
            colhdr.ColumnStyles.Add(WinForms.ColumnStyle(
                WinForms.SizeType.Absolute, float(
                    WinForms.SystemInformation.VerticalScrollBarWidth)))
            form.Controls.Add(colhdr)

            colhdr_items = [
                ("Level Name", Drawing.ContentAlignment.MiddleLeft),
                ("Elevation ({})".format(UNITLABEL),
                 Drawing.ContentAlignment.MiddleLeft),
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
            # 4th column is a spacer matching the scroll panel's
            # scrollbar width, so header columns line up with rows.
            colhdr.Controls.Add(WinForms.Panel(), 3, 0)

            btn_panel = WinForms.Panel()
            btn_panel.Height = 50
            btn_panel.Dock = WinForms.DockStyle.Bottom
            btn_panel.BackColor = C_BTN_BAR
            form.Controls.Add(btn_panel)

            btn_toggle = WinForms.Button()
            btn_toggle.Text = "Select None"
            btn_toggle.Size = Drawing.Size(130, 34)
            btn_toggle.Location = Drawing.Point(10, 8)
            btn_toggle.Anchor = (
                WinForms.AnchorStyles.Bottom |
                WinForms.AnchorStyles.Left)
            btn_toggle.BackColor = C_TOGGLE
            btn_toggle.ForeColor = Drawing.Color.White
            btn_toggle.FlatStyle = WinForms.FlatStyle.Flat
            btn_toggle.FlatAppearance.BorderSize = 0
            btn_toggle.Font = F_BTN
            btn_panel.Controls.Add(btn_toggle)

            btn_confirm = WinForms.Button()
            btn_confirm.Text = "Confirm"
            btn_confirm.Size = Drawing.Size(120, 34)
            btn_confirm.Anchor = (
                WinForms.AnchorStyles.Bottom |
                WinForms.AnchorStyles.Right)
            btn_confirm.Location = Drawing.Point(
                form.ClientSize.Width - 240, 8)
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
                WinForms.AnchorStyles.Bottom |
                WinForms.AnchorStyles.Right)
            btn_cancel.Location = Drawing.Point(
                form.ClientSize.Width - 110, 8)
            btn_cancel.BackColor = C_CANCEL
            btn_cancel.ForeColor = Drawing.Color.White
            btn_cancel.FlatStyle = WinForms.FlatStyle.Flat
            btn_cancel.FlatAppearance.BorderSize = 0
            btn_cancel.Font = F_BTN
            btn_panel.Controls.Add(btn_cancel)

            scroll_panel = WinForms.Panel()
            scroll_panel.Dock = WinForms.DockStyle.Fill
            scroll_panel.AutoScroll = True
            scroll_panel.BackColor = Drawing.Color.White
            form.Controls.Add(scroll_panel)
            # Dock layout resolves last-added -> first; bring Fill to
            # the front so it lays out after top/bottom docks have
            # claimed their space instead of filling the whole form.
            scroll_panel.BringToFront()

            checkboxes = {}
            sorted_levels = sorted(
                all_levels,
                key=lambda l: get_level_elevation(l))

            # One-time diagnostic so you can see directly in the GH
            # console whether ProjectElevation actually differs from
            # the old Elevation value for these levels, rather than
            # having to check by eye against converted geometry.
            print("Level elevation check (Elevation vs ProjectElevation):")
            for level in sorted_levels:
                old_elev = level.Elevation * CONVERSION
                new_elev = level.ProjectElevation * CONVERSION
                print("  {}: Elevation={:.2f}{}  ProjectElevation={:.2f}{}"
                      "  diff={:.2f}{}".format(
                          level.Name, old_elev, UNITLABEL,
                          new_elev, UNITLABEL,
                          old_elev - new_elev, UNITLABEL))

            previously_saved = []
            if os.path.exists(save_path):
                try:
                    with open(save_path, 'r') as f:
                        saved = json.load(f)
                    previously_saved = saved.get('level_names', [])
                except Exception:
                    pass

            ROW_H = 30

            def make_row(y, color):
                row = WinForms.TableLayoutPanel()
                row.Location = Drawing.Point(0, y)
                row.Size = Drawing.Size(
                    scroll_panel.ClientSize.Width, ROW_H)
                row.Anchor = (
                    WinForms.AnchorStyles.Top |
                    WinForms.AnchorStyles.Left |
                    WinForms.AnchorStyles.Right)
                row.BackColor = color
                row.ColumnCount = 3
                row.RowCount = 1
                row.ColumnStyles.Add(WinForms.ColumnStyle(
                    WinForms.SizeType.Percent, COL_NAME))
                row.ColumnStyles.Add(WinForms.ColumnStyle(
                    WinForms.SizeType.Percent, COL_ELEV))
                row.ColumnStyles.Add(WinForms.ColumnStyle(
                    WinForms.SizeType.Percent, COL_INCLUDE))
                scroll_panel.Controls.Add(row)
                return row

            for i, level in enumerate(sorted_levels):
                name = get_level_name(level)
                elev = get_level_elevation(level)
                stripe = C_ROW_A if i % 2 == 0 else C_ROW_B
                row = make_row(i * ROW_H, stripe)

                lbl_n = WinForms.Label()
                lbl_n.Text = name
                lbl_n.Font = F_ROW
                lbl_n.ForeColor = C_TEXT
                lbl_n.Dock = WinForms.DockStyle.Fill
                lbl_n.TextAlign = Drawing.ContentAlignment.MiddleLeft
                lbl_n.Padding = WinForms.Padding(8, 0, 0, 0)
                row.Controls.Add(lbl_n, 0, 0)

                lbl_e = WinForms.Label()
                lbl_e.Text = "{:.2f}{}".format(elev, UNITLABEL)
                lbl_e.Font = F_ROW
                lbl_e.ForeColor = C_TEXT
                lbl_e.Dock = WinForms.DockStyle.Fill
                lbl_e.TextAlign = Drawing.ContentAlignment.MiddleLeft
                row.Controls.Add(lbl_e, 1, 0)

                chk = WinForms.CheckBox()
                if previously_saved:
                    chk.Checked = name in previously_saved
                else:
                    chk.Checked = True
                chk.Dock = WinForms.DockStyle.Fill
                chk.TextAlign = Drawing.ContentAlignment.MiddleCenter
                chk.CheckAlign = Drawing.ContentAlignment.MiddleCenter
                row.Controls.Add(chk, 2, 0)

                checkboxes[name] = (chk, level)

            def update_toggle_text():
                any_off = any(
                    not chk.Checked for chk, _ in checkboxes.values())
                btn_toggle.Text = (
                    "Select All" if any_off else "Select None")

            def on_toggle(sender, e):
                any_off = any(
                    not chk.Checked for chk, _ in checkboxes.values())
                for chk, _ in checkboxes.values():
                    chk.Checked = any_off
                update_toggle_text()

            btn_toggle.Click += on_toggle
            update_toggle_text()

            def on_confirm(sender, e):
                selected = [(name, level)
                            for name, (chk, level)
                            in checkboxes.items() if chk.Checked]
                if not selected:
                    WinForms.MessageBox.Show(
                        "Please select at least one level.",
                        "No Levels Selected",
                        WinForms.MessageBoxButtons.OK,
                        WinForms.MessageBoxIcon.Warning)
                    return
                selected_sorted = sorted(
                    selected,
                    key=lambda x: get_level_elevation(x[1]))
                results['selected'] = [lvl for _, lvl
                                        in selected_sorted]
                results['confirmed'] = True
                form.DialogResult = WinForms.DialogResult.OK
                form.Close()

            def on_cancel(sender, e):
                form.DialogResult = WinForms.DialogResult.Cancel
                form.Close()

            btn_confirm.Click += on_confirm
            btn_cancel.Click += on_cancel
            form.ShowDialog()
            return results

        result = run_ui()

        if not result['confirmed']:
            a = "Cancelled - no changes saved"
        else:
            selected = result['selected']
            data = {
                'level_names': [get_level_name(l)
                                 for l in selected],
                'level_elevations': {
                    get_level_name(l): get_level_elevation(l)
                    for l in selected
                }
            }

            with open(save_path, 'w') as f:
                json.dump(data, f, indent=2)

            a = "Saved {} levels to {}".format(
                len(selected), save_path)
            print(a)
            for l in selected:
                print("  {} ({:.2f}{})".format(
                    get_level_name(l),
                    get_level_elevation(l),
                    UNITLABEL))
            
            # Expire the reader component so it recomputes immediately
            try:
                import Grasshopper as gh
                import Rhino

                ghDoc = gh.Instances.ActiveCanvas.Document
                
                # Find the reader component by its nickname
                # Set the reader component's nickname to "EZ_Reader" in GH
                reader_nickname = "MASS_ZoneReader"
                
                for obj in ghDoc.Objects:
                    if hasattr(obj, 'NickName') and obj.NickName == reader_nickname:
                        obj.ExpireSolution(True)
                        print("Reader component expired and updated")
                        break
                else:
                    print("Reader component '{}' not found - "
                        "set its nickname to '{}' in GH".format(
                            reader_nickname, reader_nickname))

            except Exception as e:
                print("Could not expire reader: {}".format(e))