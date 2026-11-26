"""Deterministic camera-card placement; independent of scores, sessions and Tk."""
from __future__ import annotations


def boxes_conflict(first, second, gap=10):
    x, y, width, height = first
    bx, by, bw, bh = second
    return (x < bx+bw+gap and bx < x+width+gap
            and y < by+bh+gap and by < y+height+gap)


def _nearest_space(box, occupied, width, height, gap):
    """Search free horizontal intervals at rectangle edges, with a bottom fallback."""
    ox, oy, w, h = box
    width = max(width, w)
    rows = {0, oy}
    for bx, by, bw, bh in occupied:
        rows.add(by+bh+gap)
        rows.add(max(0, by-h-gap))
    best = None
    ordered = sorted(occupied)
    for y in sorted(rows):
        # First prefer positions inside the viewport, then the smallest movement.
        overflow = max(0, y+h-height)
        if best is not None and overflow > best[0][0]:
            continue
        left = 0
        spaces = []
        for bx, by, bw, bh in ordered:
            if y >= by+bh+gap or by >= y+h+gap:
                continue
            right = min(width, bx-gap)
            if right-left >= w:
                spaces.append((left, right-w))
            left = max(left, bx+bw+gap)
        if width-left >= w:
            spaces.append((left, width-w))
        for low, high in spaces:
            x = min(high, max(low, ox))
            key = (overflow, (x-ox)**2+(y-oy)**2, y, x)
            if best is None or key < best[0]:
                best = (key, (x, y, w, h))
    # The row below the lowest occupied rectangle always has a free interval.
    if best is None:
        raise RuntimeError('No camera placement found')
    return best[1]


def reflow_cameras(layouts, fixed_seat, viewport, *, hidden=(), gap=10):
    """Keep the manipulated card fixed and move conflicts without resizing cards.

    Unaffected cards reserve their locations first. Hidden cards do not occupy
    workspace. If the visible space is full, grow the scrollable area downward.
    Call with the gesture's initial layout to avoid repeated pushing while dragging.
    """
    result = dict(layouts)
    visible = [seat for seat in sorted(layouts) if seat not in hidden]
    if fixed_seat not in visible:
        return result
    placed = {fixed_seat: layouts[fixed_seat]}
    displaced = []
    for seat in visible:
        if seat == fixed_seat:
            continue
        box = layouts[seat]
        if any(boxes_conflict(box, other, gap) for other in placed.values()):
            displaced.append(seat)
        else:
            placed[seat] = box
    width = max([viewport[0], *[x+w for x, y, w, h in placed.values()]])
    for seat in displaced:
        box = _nearest_space(layouts[seat], list(placed.values()), width, viewport[1], gap)
        placed[seat] = result[seat] = box
        width = max(width, box[0]+box[2])
    return result
