import Grasshopper as gh

# Inputs:
#   attic_geo   - DataTree of attic Breps (Tree access). Branches with no
#                 items = no attic for that zone; branches with 1+ Breps =
#                 that many unconditioned attic pieces to split into their
#                 own zones.
#   zone_names  - DataTree of zone name strings (Tree access), ONE item per
#                 branch, same path structure as the zone list
#                 (e.g. branch {1;3} = "Pro Shop").
# Outputs:
#   names  - DataTree of "<zone name> Attic <n>" strings, one item per
#            attic piece, on a NEW sub-path under the original zone path
#            (e.g. zone path {1;3} with 2 attics -> {1;3;0} and {1;3;1}).
#   geo    - DataTree of the corresponding attic Breps, on the SAME
#            sub-paths as `names`, so the two trees zip together 1:1
#            downstream without needing to re-match anything.
#   report - status string

# Matching is by exact GH_Path -- the attic branch {1;3} is assumed to
# correspond to the zone-name branch {1;3}, not by index/order, so this
# still works correctly if either tree has gaps.


def branch_dict(tree):
    """path string -> (GH_Path, [items]) for every branch in a DataTree."""
    out = {}
    try:
        n = tree.BranchCount
    except Exception:
        n = 0
    for i in range(n):
        p = tree.Path(i)
        items = list(tree.Branch(i))
        out[p.ToString()] = (p, items)
    return out


names = gh.DataTree[object]()
geo = gh.DataTree[object]()
report_lines = []

attic_branches = branch_dict(attic_geo)
name_branches = branch_dict(zone_names)

n_zones_with_attics = 0
n_attics_total = 0
n_missing_name = 0

for key, (path, items) in attic_branches.items():
    breps = [it for it in items if it is not None]
    if not breps:
        continue

    if key not in name_branches or not name_branches[key][1]:
        n_missing_name += 1
        report_lines.append(
            "  !! {}: has {} attic(s) but no matching zone name found"
            .format(key, len(breps)))
        continue

    zone_name = str(name_branches[key][1][0])
    n_zones_with_attics += 1

    for i, brep in enumerate(breps):
        sub_path = path.AppendElement(i)
        attic_name = "{} Attic {}".format(zone_name, i + 1)
        names.Add(attic_name, sub_path)
        geo.Add(brep, sub_path)
        n_attics_total += 1

report_lines.insert(0,
    "Attic naming: {} zone branch(es) with attics -> {} attic name(s) "
    "generated{}".format(
        n_zones_with_attics, n_attics_total,
        "; {} branch(es) missing a zone name".format(n_missing_name)
        if n_missing_name else ""))

report = "\n".join(report_lines)
print(report)