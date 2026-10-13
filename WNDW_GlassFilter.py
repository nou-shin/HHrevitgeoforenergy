#! python3
# Inputs:
#   materials - tree of material names per door (one branch per door)
#   keywords  - list of strings to match against material names (e.g. ["glass", "glazing", "glaz"])
# Outputs:
#   a - list of booleans (True if door has a matching material)

kw_lower = [k.lower() for k in keywords]

a = [any(kw in str(mat).lower() for mat in materials.Branch(i) for kw in kw_lower)
     for i in range(materials.BranchCount)]

print("Checked {} branches, {} matched".format(materials.BranchCount, sum(a)))
