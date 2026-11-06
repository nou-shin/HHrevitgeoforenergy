#! python3
# Inputs:
#   templates - list of view template elements (or strings)
#   keywords  - list of keyword strings to search for (e.g. ["AREA_FP", "Area FP", "area_fp"])
# Outputs:
#   a - first matching template
#   b - all matching templates
#   c - match name (for debug)


def display_name(t):
    """Name of a Revit element, or the string itself for string inputs."""
    try:
        return t.Name
    except Exception:
        return str(t)


kw_lower = [k.lower() for k in keywords]
results = [t for t in templates
           if any(k in display_name(t).lower() for k in kw_lower)]

a = results[0] if results else None
b = results
c = display_name(results[0]) if results else "No match found"

print("Searched {} templates for {} keywords".format(len(templates), len(keywords)))
print("Found {} match(es)".format(len(results)))
for r in results:
    print("  - {}".format(display_name(r)))
