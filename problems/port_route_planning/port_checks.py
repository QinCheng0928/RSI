"""Road checks shared by the port simulator and candidate workers."""

import math
from collections import defaultdict


ROAD_BOUNDARY_TOLERANCE_M = 0.1
GRID_SIZE_M = 20.0
EDGE_STRIP_HEIGHT_M = 4.0


def polygon_bounds(polygon):
    xs, ys = zip(*polygon)
    margin = ROAD_BOUNDARY_TOLERANCE_M
    return min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin


def polygon_on_road(x, y, polygon, bounds, strip_cache):
    """Ray crossing and distance to an edge, using the simulator's tolerance."""
    left, bottom, right, top = bounds
    if not (left <= x <= right and bottom <= y <= top):
        return False

    if len(polygon) > 32:
        key = id(polygon)
        if key not in strip_cache:
            strips = defaultdict(list)
            margin = ROAD_BOUNDARY_TOLERANCE_M
            for a, b in zip(polygon, polygon[1:] + polygon[:1]):
                first = math.floor((min(a[1], b[1]) - margin) / EDGE_STRIP_HEIGHT_M)
                last = math.floor((max(a[1], b[1]) + margin) / EDGE_STRIP_HEIGHT_M)
                for row in range(first, last + 1):
                    strips[row].append((a, b))
            strip_cache[key] = (polygon, strips)
        edges = strip_cache[key][1].get(math.floor(y / EDGE_STRIP_HEIGHT_M), ())
    else:
        edges = list(zip(polygon, polygon[1:] + polygon[:1]))

    inside = False
    for (a, b), (c, d) in edges:
        if (b > y) != (d > y) and x < (c - a) * (y - b) / (d - b) + a:
            inside = not inside
    if inside:
        return True

    for (a, b), (c, d) in edges:
        dx, dy = c - a, d - b
        span = dx * dx + dy * dy
        if span:
            t = max(0.0, min(1.0, ((x - a) * dx + (y - b) * dy) / span))
            if (x - a - t * dx) ** 2 + (y - b - t * dy) ** 2 <= ROAD_BOUNDARY_TOLERANCE_M ** 2:
                return True
    return False


def footprint_points(pose, length, width, spacing):
    """Sample the full oriented body, including its edges and interior."""
    nx, ny = math.ceil(length / spacing), math.ceil(width / spacing)
    co, si = math.cos(pose['heading']), math.sin(pose['heading'])
    x, y = pose['x'], pose['y']
    for i in range(nx + 1):
        u = -length / 2 + length * i / nx
        for j in range(ny + 1):
            v = -width / 2 + width * j / ny
            yield x + u * co - v * si, y + u * si + v * co, 0.0


class RoadCheck:
    """Index the public drivable polygons once per episode."""

    def __init__(self, static_map):
        self._spacing = static_map['footprint_spacing_m']
        self._cells = defaultdict(list)
        self._strips = {}
        for polygon in static_map['drivable_polygons']:
            bounds = polygon_bounds(polygon)
            left, bottom, right, top = bounds
            for x in range(math.floor(left / GRID_SIZE_M), math.floor(right / GRID_SIZE_M) + 1):
                for y in range(math.floor(bottom / GRID_SIZE_M), math.floor(top / GRID_SIZE_M) + 1):
                    self._cells[x, y].append((polygon, bounds))

    def point_on_road(self, x, y):
        cell = math.floor(x / GRID_SIZE_M), math.floor(y / GRID_SIZE_M)
        return any(polygon_on_road(x, y, polygon, bounds, self._strips)
                   for polygon, bounds in self._cells.get(cell, ()))

    def footprint_on_road(self, vehicle, pose=None):
        """Use a vehicle observation for dimensions and optionally a predicted pose."""
        pose = vehicle if pose is None else pose
        points = footprint_points(pose, vehicle['length'], vehicle['width'], self._spacing)
        return all(self.point_on_road(x, y) for x, y, _ in points)
