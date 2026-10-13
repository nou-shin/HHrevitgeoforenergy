# Inputs:
# templates  - list of view template elements (or strings)
# keywords   - list of keyword strings to search for (e.g. ["AREA_FP", "Area FP", "area_fp"])
# Output:
# a - first matching template
# b - all matching templates
# c - match name (for debug)

results = []

for t in templates:
    # Handle both string inputs and Revit element inputs
    try:
        name = t.Name
    except:
        name = str(t)
    
    name_lower = name.lower()
    
    for keyword in keywords:
        if keyword.lower() in name_lower:
            results.append(t)
            break  # don't add same template twice if it matches multiple keywords

a = results[0] if results else None
b = results
c = results[0].Name if results else "No match found"

print("Searched {} templates for {} keywords".format(
    len(templates), len(keywords)))
print("Found {} match(es)".format(len(results)))
for r in results:
    try:
        print("  - {}".format(r.Name))
    except:
        print("  - {}".format(r))