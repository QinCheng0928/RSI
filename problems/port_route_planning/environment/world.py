"""Original map geometry and independent start/goal episode validation."""
import hashlib
import json
import math
from functools import lru_cache
from pathlib import Path

from .native.geometry import boxes_overlap
from .native.models import load_specs
from .native.roadmap import RoadMap

DIRECTORY = Path(__file__).resolve().parents[1]
MAP_FILE = DIRECTORY / 'data/network0910_post_processed.json'
SETTINGS = json.loads((DIRECTORY / 'config/environment.json').read_text())
SPECS = load_specs(DIRECTORY / 'config/vehicles.json')
PLACEMENT_MARGIN_M = 0.5
DURATION_RANGE_S = (5.0, 1800.0)
MAX_CONTROLLED = 100
MAX_HUMANS = 8
MAX_TOTAL = MAX_CONTROLLED + MAX_HUMANS
MAX_INITIAL_SPEED = 4.0
MAX_SEED = 2147483647
ROUTE_DISTANCE_RANGE_M = (10.0, 2000.0)


@lru_cache(maxsize=1)
def road_map():
    # Exactly the original drivable-area construction and obstacle exclusions.
    return RoadMap(MAP_FILE, ignored_obstacle_subtypes=RoadMap.SOLID_TYPES,
                   geometry_settings=SETTINGS['map_geometry'])


def box(state, spec):
    return state['x'], state['y'], state['heading'], spec.length, spec.width


def footprint(state, spec, spacing=None):
    spacing = spacing or SETTINGS['footprint_spacing_m']
    # Sample the full body, including interior: a body can span a road hole.
    nx, ny = math.ceil(spec.length / spacing), math.ceil(spec.width / spacing)
    co, si = math.cos(state['heading']), math.sin(state['heading'])
    return [(state['x'] + u * co - v * si, state['y'] + u * si + v * co, 0.0)
            for u in (-spec.length / 2 + spec.length * i / nx for i in range(nx + 1))
            for v in (-spec.width / 2 + spec.width * j / ny for j in range(ny + 1))]


def off_road(state, spec):
    return road_map().first_point_off_road(footprint(state, spec))


def number(value, name, low, high):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError('%s must be finite and in [%s, %s]' % (name, low, high))
    return value


def endpoint(raw):
    if not isinstance(raw, dict) or set(raw) != {'lane_id', 'fraction'}:
        raise ValueError('endpoint requires exactly lane_id and fraction')
    road = road_map()
    lane = raw['lane_id']
    if not isinstance(lane, str) or lane not in road.lanes:
        raise ValueError('unknown lane_id: %r' % lane)
    fraction = number(raw['fraction'], 'fraction', 0.0, 1.0)
    return dict(road.lane_pose(lane, fraction), lane_id=lane, fraction=fraction)


def validate_inputs(inputs, seed):
    if not isinstance(inputs, dict) or set(inputs) != {'duration_s', 'controlled_vehicles', 'human_vehicles'}:
        raise ValueError('inputs require duration_s, controlled_vehicles, human_vehicles only')
    number(seed, 'seed', 0, MAX_SEED)
    if type(seed) is not int:
        raise ValueError('seed must be an integer')
    duration = number(inputs['duration_s'], 'duration_s', *DURATION_RANGE_S)
    controlled, humans = inputs['controlled_vehicles'], inputs['human_vehicles']
    if not isinstance(controlled, list) or not 1 <= len(controlled) <= MAX_CONTROLLED:
        raise ValueError('controlled_vehicles must contain 1..%d vehicles' % MAX_CONTROLLED)
    if not isinstance(humans, list) or len(humans) > MAX_HUMANS or len(controlled) + len(humans) > MAX_TOTAL:
        raise ValueError('at most %d humans and %d total vehicles' % (MAX_HUMANS, MAX_TOTAL))
    rows, identifiers = [], set()
    required = {'id', 'kind', 'loaded', 'start', 'goal'}
    for role, vehicles in (('candidate', controlled), ('human', humans)):
        for raw in vehicles:
            if not isinstance(raw, dict) or not required <= set(raw) or set(raw) - required - {'speed', 'behavior'}:
                raise ValueError('vehicle requires id, kind, loaded, start, goal; optional speed/behavior')
            key = raw['id']
            if not isinstance(key, str) or not key or len(key) > 64 or key in identifiers:
                raise ValueError('vehicle IDs must be unique nonempty strings of <=64 characters')
            identifiers.add(key)
            if raw['kind'] not in ('ART', 'internal', 'external') or type(raw['loaded']) is not bool:
                raise ValueError('invalid kind or loaded flag')
            if role == 'human' and raw['kind'] == 'ART':
                raise ValueError('human vehicles use internal or external vehicle specifications')
            behavior = raw.get('behavior', 'normal')
            if behavior not in ('cautious', 'normal', 'assertive') or (role != 'human' and 'behavior' in raw):
                raise ValueError('behavior is a fixed human-only cautious/normal/assertive profile')
            spec = SPECS[raw['kind'], raw['loaded']]
            start, goal = endpoint(raw['start']), endpoint(raw['goal'])
            speed = number(raw.get('speed', 0.0), 'speed', 0.0, min(MAX_INITIAL_SPEED, spec.max_speed))
            road = road_map()
            if start['lane_id'] == goal['lane_id'] and goal['fraction'] <= start['fraction']:
                route = road.directed_cycle(start['lane_id'])
            else:
                route = road.route(start['lane_id'], goal['lane_id'])
            points = road.route_points(route, start, goal)
            length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:]))
            if not ROUTE_DISTANCE_RANGE_M[0] <= length <= ROUTE_DISTANCE_RANGE_M[1]:
                raise ValueError('route distance must be 10..2000 metres')
            for label, pose in (('start', start), ('goal', goal)):
                if off_road(pose, spec) is not None:
                    raise ValueError('%s %s footprint is outside the road' % (key, label))
            rows.append(dict(id=key, role=role, kind=raw['kind'], loaded=raw['loaded'],
                             start=start, goal=goal, speed=speed, behavior=behavior,
                             route=route, reference=points, route_length_m=length))
    for index, row in enumerate(rows):
        for other in rows[index + 1:]:
            a, b = SPECS[row['kind'], row['loaded']], SPECS[other['kind'], other['loaded']]
            # Parked goals remain physical obstacles. Reject overlapping slots.
            for label in ('start', 'goal'):
                if boxes_overlap(box(row[label], a), box(other[label], b), margin=PLACEMENT_MARGIN_M):
                    details = ''
                    lane = row[label]['lane_id']
                    if lane == other[label]['lane_id']:
                        separation = abs(row[label]['fraction']-other[label]['fraction'])*road_map().line_stations[lane][-1]
                        required = (a.length+b.length)/2+2*PLACEMENT_MARGIN_M
                        details = ('; same-lane station gap=%.3f m; straight aligned bodies need >%.3f m '
                                   '(half lengths plus %.3f m per-body margins); curved roads need full OBB checks'
                                   % (separation,required,PLACEMENT_MARGIN_M))
                    raise ValueError('overlapping %s footprints: %s / %s%s' % (label, row['id'], other['id'],details))
    return duration, rows


@lru_cache(maxsize=1)
def public_map():
    road = road_map()
    lanes = {key: {'points': [[p['x'], p['y']] for p in road.lines[key]],
                   'successors': road.successors[key], 'length': road.line_stations[key][-1]}
             for key in sorted(road.lanes)}
    polygons = [coords for _, (coords, _) in sorted(road.drivable_polygons.items())]
    return {'sha256': hashlib.sha256(MAP_FILE.read_bytes()).hexdigest(), 'lanes': lanes,
            'drivable_polygons': polygons, 'coordinate_system': 'local map metres; headings radians'}
