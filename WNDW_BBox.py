#! python3
# Inputs:
#   bbox_breps - list of Brep bounding boxes from GH Bounding Box component
#   windows    - flat list of window elements (same order)
# Outputs:
#   a - deduplicated windows
#   b - deduplicated bbox breps

DEDUPE_TOLERANCE = 0.5  # model units, applied separately in plan and in Z

centers = [brep.GetBoundingBox(True).Center for brep in bbox_breps]


def is_duplicate(p, q):
    dx = p.X - q.X
    dy = p.Y - q.Y
    return ((dx * dx + dy * dy) ** 0.5 < DEDUPE_TOLERANCE and
            abs(p.Z - q.Z) < DEDUPE_TOLERANCE)


# Keep the first window at each location.
kept_indices = []
for i, center in enumerate(centers):
    if not any(is_duplicate(center, centers[k]) for k in kept_indices):
        kept_indices.append(i)

a = [windows[i] for i in kept_indices]
b = [bbox_breps[i] for i in kept_indices]

print("Input: {}  After dedup: {}  Removed: {}".format(
    len(windows), len(a), len(windows) - len(a)))
