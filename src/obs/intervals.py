"""Intervals as (start, end) pairs: merged, or measured with overlaps counted once."""

__all__ = ["union", "union_ms"]


def union(intervals):
    result = []
    for a,b in sorted(intervals):
        if a >= b:
            continue
        if result and a <= result[-1][1]:
            result[-1] = (result[-1][0],max(result[-1][1],b))
        else:
            result.append((a,b))
    return result


def union_ms(intervals):
    """Total length covered by (start, end) intervals, overlaps counted once."""
    total, reach = 0, None
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if reach is None or start >= reach:
            total, reach = total + end - start, end
        elif end > reach:
            total, reach = total + end - reach, end
    return total
