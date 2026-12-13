"""Fixed reference driver for human traffic and an editable candidate baseline.

Standard-library only. This controller is an example, not an environment safety
filter. Candidate vehicles never call it unless their generated code chooses to.
"""
import heapq
import math


def wrap(angle):
    return (angle + math.pi) % (2 * math.pi) - math.pi


def reference(lanes, start, goal):
    first, last = start['lane_id'], goal['lane_id']
    # Same-lane backwards goals require a directed cycle.
    queue = [(0.0, first, [first])]
    best = {}
    cycle = first == last and goal['fraction'] <= start['fraction']
    while queue:
        cost, lane, route = heapq.heappop(queue)
        if lane == last and (not cycle or len(route) > 1):
            break
        for nxt in lanes[lane]['successors']:
            score = cost + lanes[nxt]['length']
            if score < best.get(nxt, float('inf')):
                best[nxt] = score
                heapq.heappush(queue, (score, nxt, route + [nxt]))
    else:
        raise ValueError('no directed route to goal')
    points = [(start['x'], start['y'])]
    for index, key in enumerate(route):
        vertices = lanes[key]['points']
        stations = [0.0]
        for a, b in zip(vertices, vertices[1:]):
            stations.append(stations[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
        lo = start['fraction'] * stations[-1] if index == 0 else -1.0
        hi = goal['fraction'] * stations[-1] if index == len(route) - 1 else float('inf')
        points.extend(tuple(p) for p, s in zip(vertices, stations) if lo + 0.01 < s < hi - 0.01)
    points.append((goal['x'], goal['y']))
    return points


def follow(vehicle, points, traffic, dt, cruise=3.0, headway=2.0):
    x, y, speed = vehicle['x'], vehicle['y'], vehicle['speed']
    limits = vehicle['limits']
    segments, total = [], 0.0
    best = (float('inf'), 0.0)
    for a, b in zip(points, points[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        if length < 1e-9:
            continue
        fraction = max(0.0, min(1.0, ((x-a[0])*dx+(y-a[1])*dy)/(length*length)))
        gap = math.hypot(x-a[0]-fraction*dx, y-a[1]-fraction*dy)
        if gap < best[0]:
            best = gap, total + fraction * length
        segments.append((total, length, a, dx, dy))
        total += length
    remaining = max(0.0, total - best[1])
    lookahead = max(4.0, 1.2 * speed)
    target = points[-1]
    for begin, length, a, dx, dy in segments:
        if begin + length >= best[1] + lookahead:
            f = (best[1] + lookahead - begin) / length
            target = a[0] + f*dx, a[1] + f*dy
            break
    alpha = wrap(math.atan2(target[1]-y, target[0]-x) - vehicle['heading'])
    reach = max(1.0, math.hypot(target[0]-x, target[1]-y))
    delta = math.atan2(2*limits['effective_wheelbase']*math.sin(alpha), reach)
    delta = max(-limits['steering_limit'], min(limits['steering_limit'], delta))
    curvature = max(abs(math.tan(delta)), abs(math.tan(vehicle['steering']))) / limits['effective_wheelbase']
    lateral_speed = math.sqrt(0.7 * limits['lateral_accel_limit'] / max(1e-8, curvature))
    desired = min(cruise, limits['max_speed'], lateral_speed,
                  math.sqrt(2 * 0.7 * limits['braking'] * max(0.0, remaining - 0.15)))
    if remaining < 0.4:
        desired = 0.0
    co, si = math.cos(vehicle['heading']), math.sin(vehicle['heading'])
    for peer in traffic:
        if peer['id'] == vehicle['id']:
            continue
        dx, dy = peer['x']-x, peer['y']-y
        forward, lateral = dx*co+dy*si, -dx*si+dy*co
        clearance = forward - (vehicle['length']+peer['length'])/2
        if forward > 0 and abs(lateral) < (vehicle['width']+peer['width'])/2 + 0.5:
            desired = min(desired, max(0.0, (clearance-3.0) / headway))
        # Yield to lower-ID traffic on a predicted crossing; parked cars also
        # occupy their destination. There is no hidden environment intervention.
        if (peer['id'] < vehicle['id'] and math.hypot(dx,dy) < 40
                and abs(wrap(peer['heading']-vehicle['heading'])) > 0.3):
            for t in (1.0, 2.0, 3.0, 4.0):
                px = dx + peer['speed']*math.cos(peer['heading'])*t - speed*co*t
                py = dy + peer['speed']*math.sin(peer['heading'])*t - speed*si*t
                if math.hypot(px,py) < (vehicle['length']+peer['length'])/2 + 2.0:
                    desired = 0.0
                    break
    return {'vehicle_id': vehicle['id'],
            'acceleration': max(-limits['braking'], min(limits['acceleration'], (desired-speed)/dt)),
            'steering_rate': max(-limits['steering_rate'], min(limits['steering_rate'],
                                                            (delta-vehicle['steering'])/dt))}


_MAP = None
_ROUTES = {}


def solve(observation, seed):
    global _MAP
    if observation['step'] == 0:
        _MAP = observation['static_map']
        _ROUTES.clear()
    vehicles = observation['vehicles']
    by_id = {v['id']: v for v in vehicles}
    controls = []
    for key in observation['controlled_ids']:
        vehicle = by_id[key]
        if key not in _ROUTES:
            _ROUTES[key] = reference(_MAP['lanes'], vehicle['start'], vehicle['goal'])
        controls.append(follow(vehicle, _ROUTES[key], vehicles, observation['dt']))
    return {'controls': controls}
