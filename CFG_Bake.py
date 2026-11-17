#! python3
import Rhino
import Rhino.Geometry as rg
import System.Drawing as Drawing
from System import Guid

# Bakes one geometry stream onto its own layer in the Rhino document,
# replacing whatever is already there. The same script drives three
# components, one per stream, set by the `kind` input:
#
#     kind = "massing"    -> HH_ENERGY::Massing    beige
#     kind = "apertures"  -> HH_ENERGY::Apertures  cyan
#     kind = "shades"     -> HH_ENERGY::Shades     grey
#
# Every time the component solves (i.e. whenever its inputs update), every
# object on that layer is deleted and the current geometry is baked in its
# place, so the layer always mirrors the stream. Anything drawn or edited on
# these layers by hand is lost on the next update - keep manual work on
# other layers, or set bake to False to freeze the layer while editing.
#
# Inputs:
# kind   - "massing", "apertures" or "shades"
# geo    - geometry to bake (Brep / Surface / Extrusion / Mesh).
#          Set to TREE access - see PAIRING below.
# names  - (optional) object names, e.g. zone names for massing.
#          Set to TREE access. Missing names fall back to <Prefix>_<n>,
#          the same default ids CFG_Export uses (Room_0, Aperture_0, ...).
# bake   - (optional) False leaves the layer untouched. Default True.
# Output:
# a - status message
# b - ids of the baked Rhino objects
#
# PAIRING
#   geo and names must both be TREE access. With List/Item access Grasshopper
#   would run the component once per branch, and each run would wipe the
#   layer the previous run just baked. Names are matched to geometry by
#   branch path, so a zone-name tree (one name per branch) pairs with a
#   massing tree on the same paths even if a branch holds several solids -
#   each solid on the branch gets the branch's name. If the paths don't
#   match, both trees are flattened and zipped in order instead.
#
# Layer colours are only set when the layer is first created, so a colour
# changed by hand in the Layers panel afterwards sticks.

KINDS = {
    'massing':   ("HH_ENERGY::Massing",   Drawing.Color.FromArgb(246, 236, 215), "Room"),
    'apertures': ("HH_ENERGY::Apertures", Drawing.Color.FromArgb(0, 255, 255),   "Aperture"),
    'shades':    ("HH_ENERGY::Shades",    Drawing.Color.FromArgb(240, 130, 30),  "Shade"),
}


def opt(name, default):
    """Value of an optional component input, or default when the input is
    missing or not connected."""
    v = globals().get(name, None)
    return default if v is None else v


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
    """[(geometry, name or None)] in geometry order. See PAIRING above."""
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
        print("WARNING: geo and names trees have different paths - "
              "pairing them in flattened order instead")
    for k, g in enumerate(flat_geo):
        out.append((g, flat_names[k] if k < len(flat_names) else None))
    return out


def ensure_layer(doc, full_path, color):
    """Index of the layer at full_path ("A::B"), creating any missing level.
    Only the new leaf layer gets the colour."""
    idx = doc.Layers.FindByFullPath(full_path, -1)
    if idx >= 0:
        return idx
    parts = full_path.split("::")
    parent_id = None
    for depth in range(len(parts)):
        path = "::".join(parts[:depth + 1])
        idx = doc.Layers.FindByFullPath(path, -1)
        if idx < 0:
            layer = Rhino.DocObjects.Layer()
            layer.Name = parts[depth]
            if parent_id is not None:
                layer.ParentLayerId = parent_id
            if depth == len(parts) - 1:
                layer.Color = color
            idx = doc.Layers.Add(layer)
            if idx < 0:
                return -1
        parent_id = doc.Layers[idx].Id
    return idx


def clear_layer(doc, layer_idx):
    """Delete every object on the layer, hidden and locked ones included."""
    settings = Rhino.DocObjects.ObjectEnumeratorSettings()
    settings.LayerIndexFilter = layer_idx
    settings.HiddenObjects = True
    settings.LockedObjects = True
    removed = 0
    for obj in list(doc.Objects.GetObjectList(settings)):
        if doc.Objects.Delete(obj, True, True):
            removed += 1
    return removed


def add_geometry(doc, geo, attr):
    """Add one piece of geometry; returns the new object id or None."""
    if isinstance(geo, rg.Brep):
        oid = doc.Objects.AddBrep(geo, attr)
    elif isinstance(geo, rg.Extrusion):
        oid = doc.Objects.AddExtrusion(geo, attr)
    elif isinstance(geo, rg.Surface):
        oid = doc.Objects.AddSurface(geo, attr)
    elif isinstance(geo, rg.Mesh):
        oid = doc.Objects.AddMesh(geo, attr)
    elif isinstance(geo, rg.GeometryBase):
        oid = doc.Objects.Add(geo, attr)
    else:
        return None
    return oid if oid != Guid.Empty else None


# ── Main ──────────────────────────────────────────────────────────

a = ""
b = []

key = str(opt('kind', '')).strip().lower()
do_bake = bool(opt('bake', True))
doc = Rhino.RhinoDoc.ActiveDoc

if key not in KINDS:
    a = "Set kind to one of: {}".format(", ".join(sorted(KINDS)))
elif doc is None:
    a = "No active Rhino document"
elif not do_bake:
    a = "bake is False - {} left untouched".format(KINDS[key][0])
else:
    layer_path, color, prefix = KINDS[key]
    layer_idx = ensure_layer(doc, layer_path, color)
    if layer_idx < 0:
        a = "Could not create layer {}".format(layer_path)
    else:
        items = pair_names(opt('geo', None), opt('names', None))

        undo = doc.BeginUndoRecord("HH_ENERGY bake {}".format(key))
        try:
            removed = clear_layer(doc, layer_idx)
            skipped = 0
            for n, (g, name) in enumerate(items):
                if g is None:
                    skipped += 1
                    continue
                attr = Rhino.DocObjects.ObjectAttributes()
                attr.LayerIndex = layer_idx
                attr.ColorSource = Rhino.DocObjects.ObjectColorSource.ColorFromLayer
                attr.Name = str(name).strip() if name else "{}_{}".format(prefix, n)
                oid = add_geometry(doc, g, attr)
                if oid is None:
                    skipped += 1
                    print("Item {} ({}): could not be baked ({})".format(
                        n, attr.Name, type(g).__name__))
                else:
                    b.append(oid)
        finally:
            doc.EndUndoRecord(undo)

        doc.Views.Redraw()
        a = "{}: removed {}, baked {}{}".format(
            layer_path, removed, len(b),
            ", skipped {}".format(skipped) if skipped else "")

print(a)
