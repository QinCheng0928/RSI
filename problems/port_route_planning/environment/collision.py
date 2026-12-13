"""Swept oriented-body checks; no state is altered by these detectors."""
import math

from .native.geometry import boxes_overlap, wrap
from .world import box


def interpolate(a, b, fraction):
    return dict(a, x=a['x']+(b['x']-a['x'])*fraction,
                y=a['y']+(b['y']-a['y'])*fraction,
                heading=wrap(a['heading']+wrap(b['heading']-a['heading'])*fraction))


def separating_gap(a, b):
    """Maximum SAT axis separation is a lower bound on rectangle distance."""
    axes = [(math.cos(p[2]), math.sin(p[2])) for p in (a, b)]
    axes += [(-y, x) for x, y in axes]
    best = 0.0
    for x, y in axes:
        radii = []
        for p in (a, b):
            co, si = math.cos(p[2]), math.sin(p[2])
            radii.append(p[3]/2*abs(x*co+y*si)+p[4]/2*abs(-x*si+y*co))
        best = max(best, abs((b[0]-a[0])*x+(b[1]-a[1])*y)-sum(radii))
    return best


def swept_overlap(a0, a1, spec_a, b0, b1, spec_b, margin=0.0):
    """Conservative continuous test between integration samples.

    Interpolate integrated poses, bound corner travel, and subdivide uncertain
    intervals. Remaining ambiguity below 0.1 mm counts as contact. This prevents
    tunnelling and includes the swept rotation of long vehicle bodies.
    """
    radius_a = math.hypot(spec_a.length/2+margin, spec_a.width/2+margin)
    radius_b = math.hypot(spec_b.length/2+margin, spec_b.width/2+margin)
    speed_bound = (math.hypot(a1['x']-a0['x'], a1['y']-a0['y']) +
                   radius_a*abs(wrap(a1['heading']-a0['heading'])) +
                   math.hypot(b1['x']-b0['x'], b1['y']-b0['y']) +
                   radius_b*abs(wrap(b1['heading']-b0['heading'])))
    def inspect(lo, hi):
        mid = (lo+hi)/2
        a, b = interpolate(a0,a1,mid), interpolate(b0,b1,mid)
        ba, bb = box(a,spec_a), box(b,spec_b)
        ba = ba[:3]+(ba[3]+2*margin,ba[4]+2*margin)
        bb = bb[:3]+(bb[3]+2*margin,bb[4]+2*margin)
        gap = separating_gap(ba,bb)
        if gap > speed_bound*(hi-lo)/2 + 1e-9:
            return False
        if boxes_overlap(ba,bb) or speed_bound*(hi-lo) < 0.0001:
            return True
        return inspect(lo,mid) or inspect(mid,hi)
    return inspect(0.0,1.0)
