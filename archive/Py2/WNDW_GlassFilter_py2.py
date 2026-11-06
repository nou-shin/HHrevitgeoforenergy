# Inputs:
#   materials - tree of material names per door (one branch per door)
#   keywords  - list of strings to match against material names (e.g. ["glass", "glazing", "glaz"])
# Outputs:
#   a - list of booleans (True if door has a matching material)

kw_lower = [k.lower() for k in keywords]
results = []

for i in range(materials.BranchCount):
    door_materials = materials.Branch(i)
    matched = False
    for mat in door_materials:
        mat_name = str(mat).lower()
        for kw in kw_lower:
            if kw in mat_name:
                matched = True
                break
        if matched:
            break
    results.append(matched)

print("Checked {} branches, {} matched".format(materials.BranchCount, sum(results)))

a = results