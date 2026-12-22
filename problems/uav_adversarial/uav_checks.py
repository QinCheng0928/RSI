"""Airspace membership shared by the simulator and candidate workers."""

import math


def in_airspace(position, airspace):
    """Check a finite three-dimensional NED position against inclusive bounds."""
    lower_bounds, upper_bounds = airspace['min'], airspace['max']
    return len(position) == len(lower_bounds) == len(upper_bounds) == 3 and all(
        math.isfinite(value) and lower <= value <= upper
        for value, lower, upper in zip(position, lower_bounds, upper_bounds)
    )
