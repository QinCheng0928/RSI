"""Editable multi-vehicle control algorithm. Python 3.8+, standard library only.

Priority-ordered route following with pure-pursuit steering, lateral-acceleration
limiting, swept road containment, conservative car following, conflict-based
priority yielding, stuck/deadlock overrides, and safe-control fallback.
"""
import heapq
import math

CLEARANCE = 0.34

_MAP = None
_POLYS = []
_POLY_BBOX = []
_ROUTES = {}
_STUCK = {}
_OVERRIDE = {}
_PROGRESS = {}


def wrap(angle):
    return (angle + math.pi) % (2.0 * math.pi) - math.pi


def clamp(value, lo, hi):
    return max(lo, min(hi, value))


def point_segment_distance(px, py, ax, ay, bx, by):
    dx = bx - ax
    dy = by - ay
    if dx == 0.0 and dy == 0.0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    cx = ax + t * dx
    cy = ay + t * dy
    return math.hypot(px - cx, py - cy)


def point_in_poly(x, y, poly):
    n = len(poly)
    if n < 3:
        return False
    inside = False
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if point_segment_distance(x, y, x1, y1, x2, y2) < 1e-6:
            return True
        if (y1 > y) != (y2 > y):
            xin = (x2 - x1) * (y - y1) / (y2 - y1 + 1e-12) + x1
            if x < xin:
                inside = not inside
    return inside


def point_in_any_poly(x, y):
    for idx, poly in enumerate(_POLYS):
        if not poly:
            continue
        bb = _POLY_BBOX[idx]
        if x < bb[0] - 1e-6 or x > bb[2] + 1e-6 or y < bb[1] - 1e-6 or y > bb[3] + 1e-6:
            continue
        if point_in_poly(x, y, poly):
            return True
    return False


def rect_corners(x, y, heading, length, width):
    c = math.cos(heading)
    s = math.sin(heading)
    hl = length * 0.5
    hw = width * 0.5
    local = [(-hl, -hw), (hl, -hw), (hl, hw), (-hl, hw)]
    return [(x + dx * c - dy * s, y + dx * s + dy * c) for dx, dy in local]


def segment_distance(p1, p2, p3, p4):
    def cross(ax, ay, bx, by, cx, cy):
        return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)

    d1 = cross(p3[0], p3[1], p4[0], p4[1], p1[0], p1[1])
    d2 = cross(p3[0], p3[1], p4[0], p4[1], p2[0], p2[1])
    d3 = cross(p1[0], p1[1], p2[0], p2[1], p3[0], p3[1])
    d4 = cross(p1[0], p1[1], p2[0], p2[1], p4[0], p4[1])
    cond1 = (d1 > 0.0 and d2 < 0.0) or (d1 < 0.0 and d2 > 0.0)
    cond2 = (d3 > 0.0 and d4 < 0.0) or (d3 < 0.0 and d4 > 0.0)
    if cond1 and cond2:
        return 0.0
    return min(
        point_segment_distance(p1[0], p1[1], p3[0], p3[1], p4[0], p4[1]),
        point_segment_distance(p2[0], p2[1], p3[0], p3[1], p4[0], p4[1]),
        point_segment_distance(p3[0], p3[1], p1[0], p1[1], p2[0], p2[1]),
        point_segment_distance(p4[0], p4[1], p1[0], p1[1], p2[0], p2[1]),
    )


def rect_distance(a, b):
    ra = math.hypot(a['length'] * 0.5, a['width'] * 0.5)
    rb = math.hypot(b['length'] * 0.5, b['width'] * 0.5)
    dc = math.hypot(a['x'] - b['x'], a['y'] - b['y'])
    if dc > ra + rb + CLEARANCE + 0.5:
        return dc - ra - rb

    ca = rect_corners(a['x'], a['y'], a['heading'], a['length'], a['width'])
    cb = rect_corners(b['x'], b['y'], b['heading'], b['length'], b['width'])
    for p in ca:
        if point_in_poly(p[0], p[1], cb):
            return 0.0
    for p in cb:
        if point_in_poly(p[0], p[1], ca):
            return 0.0

    best = float('inf')
    for i in range(4):
        for j in range(4):
            d = segment_distance(ca[i], ca[(i + 1) % 4], cb[j], cb[(j + 1) % 4])
            if d < best:
                best = d
    return best


def rect_inside_road(state):
    if not _POLYS:
        return True
    corners = rect_corners(state['x'], state['y'], state['heading'], state['length'], state['width'])
    points = []
    for i in range(4):
        x1, y1 = corners[i]
        x2, y2 = corners[(i + 1) % 4]
        points.append((x1, y1))
        for f in (0.25, 0.5, 0.75):
            points.append((x1 + (x2 - x1) * f, y1 + (y2 - y1) * f))
    points.append((state['x'], state['y']))
    for x, y in points:
        if not point_in_any_poly(x, y):
            return False
    return True


def interpolate_state(s0, s1, f):
    dh = wrap(s1['heading'] - s0['heading'])
    return {
        'x': s0['x'] + (s1['x'] - s0['x']) * f,
        'y': s0['y'] + (s1['y'] - s0['y']) * f,
        'heading': wrap(s0['heading'] + dh * f),
        'length': s0['length'],
        'width': s0['width'],
        'id': s0.get('id'),
    }


def road_ok_swept(s0, s1):
    if not _POLYS:
        return True
    for f in (0.2, 0.4, 0.6, 0.8, 1.0):
        if not rect_inside_road(interpolate_state(s0, s1, f)):
            return False
    return True


def swept_min_clearance(s0, s1, others):
    if not others:
        return float('inf')
    best = float('inf')
    for f in (0.0, 0.25, 0.5, 0.75, 1.0):
        our = interpolate_state(s0, s1, f)
        for o0, o1 in others:
            other = interpolate_state(o0, o1, f)
            d = rect_distance(our, other)
            if d < best:
                best = d
    return best


def dijkstra(lanes, start, target):
    if start == target:
        return [start]
    heap = [(0.0, start, [start])]
    best = {start: 0.0}
    while heap:
        cost, lane, path = heapq.heappop(heap)
        if lane == target:
            return path
        if cost > best.get(lane, float('inf')):
            continue
        for nxt in lanes.get(lane, {}).get('successors', []):
            if nxt not in lanes:
                continue
            new_cost = cost + lanes[nxt].get('length', 0.0)
            if new_cost < best.get(nxt, float('inf')):
                best[nxt] = new_cost
                heapq.heappush(heap, (new_cost, nxt, path + [nxt]))
    return None


def find_lane_path(lanes, first, last, start_frac, goal_frac):
    if first == last and goal_frac > start_frac + 1e-6:
        return [first]
    if first == last and goal_frac <= start_frac + 1e-6:
        best = None
        best_cost = float('inf')
        for succ in lanes.get(first, {}).get('successors', []):
            path = dijkstra(lanes, succ, first)
            if path:
                cost = sum(lanes[l].get('length', 0.0) for l in path) + lanes[first].get('length', 0.0)
                if cost < best_cost:
                    best_cost = cost
                    best = [first] + path
        if best is not None:
            return best
        return [first]
    path = dijkstra(lanes, first, last)
    if path is None:
        return [first]
    return path


def interpolate_lane(lane, frac):
    pts = lane.get('points', [])
    if not pts:
        return None
    if len(pts) == 1:
        return (pts[0][0], pts[0][1])
    stations = [0.0]
    for a, b in zip(pts, pts[1:]):
        stations.append(stations[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    total = stations[-1]
    target = max(0.0, min(1.0, frac)) * total
    for i in range(len(pts) - 1):
        if stations[i] <= target <= stations[i + 1]:
            f = (target - stations[i]) / max(1e-9, stations[i + 1] - stations[i])
            return (pts[i][0] + f * (pts[i + 1][0] - pts[i][0]),
                    pts[i][1] + f * (pts[i + 1][1] - pts[i][1]))
    return (pts[-1][0], pts[-1][1])


def build_route(vehicle, static_map):
    start = vehicle['start']
    goal = vehicle['goal']
    if not static_map or 'lanes' not in static_map:
        p0 = (start['x'], start['y'])
        p1 = (goal['x'], goal['y'])
        total = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        return {'points': [p0, p1], 'stations': [0.0, total], 'total': total}
    lanes = static_map['lanes']
    first = start.get('lane_id')
    last = goal.get('lane_id')
    if first not in lanes or last not in lanes:
        p0 = (start['x'], start['y'])
        p1 = (goal['x'], goal['y'])
        total = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        return {'points': [p0, p1], 'stations': [0.0, total], 'total': total}
    path = find_lane_path(lanes, first, last, start.get('fraction', 0.0), goal.get('fraction', 1.0))
    points = [(start['x'], start['y'])]
    for idx, lane_id in enumerate(path):
        lane = lanes[lane_id]
        pts = lane.get('points', [])
        stations = [0.0]
        for a, b in zip(pts, pts[1:]):
            stations.append(stations[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
        total = stations[-1] if stations else 0.0
        lo = start.get('fraction', 0.0) if idx == 0 else 0.0
        hi = goal.get('fraction', 1.0) if idx == len(path) - 1 else 1.0
        if total > 1e-9:
            for p, s in zip(pts, stations):
                frac = s / total
                if frac > lo + 1e-6 and frac < hi - 1e-6:
                    points.append((p[0], p[1]))
                elif idx > 0 and frac <= 1e-6 and hi > 1e-6:
                    points.append((p[0], p[1]))
        end = interpolate_lane(lane, hi)
        if end is not None:
            points.append(end)
    points.append((goal['x'], goal['y']))
    clean = []
    for p in points:
        if not clean or math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 1e-4:
            clean.append((float(p[0]), float(p[1])))
    if len(clean) >= 2 and _POLYS:
        prev = clean[-2]
        gh = goal['heading']
        ux = math.cos(gh)
        uy = math.sin(gh)
        proj_prev = (prev[0] - goal['x']) * ux + (prev[1] - goal['y']) * uy
        seg_dist = math.hypot(goal['x'] - prev[0], goal['y'] - prev[1])
        if seg_dist > 1e-6:
            seg_ang = math.atan2(goal['y'] - prev[1], goal['x'] - prev[0])
            misaligned = seg_dist < 1.2 or abs(wrap(seg_ang - gh)) > 0.25
        else:
            misaligned = True
        if proj_prev < -0.4 and misaligned:
            d = min(1.5, max(0.4, -proj_prev * 0.6))
            px = goal['x'] - d * ux
            py = goal['y'] - d * uy
            if point_in_any_poly(px, py) and math.hypot(px - prev[0], py - prev[1]) > 0.2:
                clean = clean[:-1] + [(px, py), clean[-1]]
    if len(clean) < 2:
        clean = [(start['x'], start['y']), (goal['x'], goal['y'])]
    stations = [0.0]
    for a, b in zip(clean, clean[1:]):
        stations.append(stations[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    return {'points': clean, 'stations': stations, 'total': stations[-1]}


def project_route(route_data, x, y, prev_station=None):
    points = route_data['points']
    stations = route_data['stations']
    total = route_data['total']
    best_dist = float('inf')
    best_station = 0.0
    best_x, best_y = points[0]
    min_station = -float('inf') if prev_station is None else prev_station - 1.0
    for i in range(len(points) - 1):
        if stations[i + 1] < min_station:
            continue
        ax, ay = points[i]
        bx, by = points[i + 1]
        dx = bx - ax
        dy = by - ay
        len2 = dx * dx + dy * dy
        if len2 < 1e-12:
            continue
        t = ((x - ax) * dx + (y - ay) * dy) / len2
        t = max(0.0, min(1.0, t))
        px = ax + t * dx
        py = ay + t * dy
        d = math.hypot(x - px, y - py)
        if d < best_dist:
            best_dist = d
            best_station = stations[i] + t * (stations[i + 1] - stations[i])
            best_x, best_y = px, py
    if best_dist == float('inf'):
        for i in range(len(points) - 1):
            ax, ay = points[i]
            bx, by = points[i + 1]
            dx = bx - ax
            dy = by - ay
            len2 = dx * dx + dy * dy
            if len2 < 1e-12:
                continue
            t = ((x - ax) * dx + (y - ay) * dy) / len2
            t = max(0.0, min(1.0, t))
            px = ax + t * dx
            py = ay + t * dy
            d = math.hypot(x - px, y - py)
            if d < best_dist:
                best_dist = d
                best_station = stations[i] + t * (stations[i + 1] - stations[i])
                best_x, best_y = px, py
    return best_station, best_x, best_y, max(0.0, total - best_station), total


def point_at_station(route_data, station):
    points = route_data['points']
    stations = route_data['stations']
    if station <= 0.0:
        return points[0]
    if station >= stations[-1]:
        return points[-1]
    for i in range(len(stations) - 1):
        if stations[i] <= station <= stations[i + 1]:
            f = (station - stations[i]) / max(1e-9, stations[i + 1] - stations[i])
            return (points[i][0] + f * (points[i + 1][0] - points[i][0]),
                    points[i][1] + f * (points[i + 1][1] - points[i][1]))
    return points[-1]


def apply_control(state, accel, steer_rate, dt):
    limits = state['limits']
    accel = clamp(accel, -limits['braking'], limits['acceleration'])
    steer_rate = clamp(steer_rate, -limits['steering_rate'], limits['steering_rate'])
    n_sub = max(1, int(math.ceil(dt / 0.05)))
    sub_dt = dt / n_sub
    x = state['x']
    y = state['y']
    heading = state['heading']
    speed = state['speed']
    steering = state['steering']
    for _ in range(n_sub):
        speed = clamp(speed + accel * sub_dt, 0.0, limits['max_speed'])
        steering = clamp(steering + steer_rate * sub_dt, -limits['steering_limit'], limits['steering_limit'])
        heading = wrap(heading + speed * math.tan(steering) / max(1e-6, limits['effective_wheelbase']) * sub_dt)
        x += speed * math.cos(heading) * sub_dt
        y += speed * math.sin(heading) * sub_dt
    new_state = dict(state)
    new_state['x'] = x
    new_state['y'] = y
    new_state['heading'] = heading
    new_state['speed'] = speed
    new_state['steering'] = steering
    return new_state


def vehicle_to_state(v):
    return {
        'id': v['id'],
        'x': v['x'], 'y': v['y'],
        'heading': v['heading'], 'speed': v['speed'],
        'steering': v['steering'],
        'length': v['length'], 'width': v['width'],
        'limits': v['limits'], 'goal': v['goal'], 'role': v['role'],
    }


def predict_next(v, dt):
    x = v['x'] + v['speed'] * math.cos(v['heading']) * dt
    y = v['y'] + v['speed'] * math.sin(v['heading']) * dt
    return {
        'id': v['id'],
        'x': x, 'y': y,
        'heading': v['heading'], 'speed': v['speed'],
        'steering': v['steering'],
        'length': v['length'], 'width': v['width'],
    }


def lateral_accel_ok(s0, s1):
    L = max(1e-6, s0['limits']['effective_wheelbase'])
    vmax = max(s0['speed'], s1['speed'])
    lat1 = abs(vmax * vmax * math.tan(s1['steering']) / L)
    lat0 = abs(s0['speed'] * s0['speed'] * math.tan(s0['steering']) / L)
    return max(lat0, lat1) <= s0['limits']['lateral_accel_limit'] * 0.95 + 1e-9


def seg_bearing(a, b):
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    if math.hypot(dx, dy) < 1e-6:
        return None
    return math.atan2(dy, dx)


def route_upcoming_turn(route_data, station, horizon=18.0):
    points = route_data['points']
    stations = route_data['stations']
    n = len(points)
    if n < 3:
        return None
    for i in range(1, n - 1):
        dist = stations[i] - station
        if dist <= 0.05:
            continue
        if dist > horizon:
            break
        b1 = seg_bearing(points[i - 1], points[i])
        b2 = seg_bearing(points[i], points[i + 1])
        if b1 is None or b2 is None:
            continue
        ang = abs(wrap(b2 - b1))
        if ang > 0.12:
            return dist, ang
    return None


def steer_rate_to_route(v, route_data, station, dt):
    total = route_data['total']
    target_station = min(total, station + 1.2)
    tx, ty = point_at_station(route_data, target_station)
    dx = tx - v['x']
    dy = ty - v['y']
    dist = math.hypot(dx, dy)
    limits = v['limits']
    L = max(1e-6, limits['effective_wheelbase'])
    if dist > 0.05:
        alpha = wrap(math.atan2(dy, dx) - v['heading'])
        delta = math.atan2(2.0 * L * math.sin(alpha), max(0.6, dist))
    else:
        delta = 0.0
    if v['speed'] > 0.2:
        max_tan = 0.8 * limits['lateral_accel_limit'] * L / (v['speed'] * v['speed'])
        max_delta = min(math.atan(max_tan), limits['steering_limit'])
        delta = clamp(delta, -max_delta, max_delta)
    delta = clamp(delta, -limits['steering_limit'], limits['steering_limit'])
    sr = (delta - v['steering']) / max(1e-6, dt)
    return clamp(sr, -limits['steering_rate'], limits['steering_rate'])


def conflict_time(v, ov, horizon=2.2):
    if v['speed'] < 0.08 and ov['speed'] < 0.08:
        return None
    sv = vehicle_to_state(v)
    so = vehicle_to_state(ov)
    n = max(1, int(math.ceil(horizon / 0.25)))
    cv = math.cos(v['heading'])
    svn = math.sin(v['heading'])
    co = math.cos(ov['heading'])
    son = math.sin(ov['heading'])
    for k in range(1, n + 1):
        t = k * 0.25
        pv = {
            'x': v['x'] + v['speed'] * cv * t,
            'y': v['y'] + v['speed'] * svn * t,
            'heading': v['heading'],
            'length': v['length'], 'width': v['width'],
        }
        po = {
            'x': ov['x'] + ov['speed'] * co * t,
            'y': ov['y'] + ov['speed'] * son * t,
            'heading': ov['heading'],
            'length': ov['length'], 'width': ov['width'],
        }
        if rect_distance(pv, po) < 0.70:
            return t
    return None


def compute_control(v, route_data, by_id, rank, override, dt, pos_tol, head_tol, speed_tol):
    limits = v['limits']
    x, y, heading, speed, steering = v['x'], v['y'], v['heading'], v['speed'], v['steering']
    station, cx, cy, remaining, total = project_route(route_data, x, y, _PROGRESS.get(v['id']))

    turn_info = route_upcoming_turn(route_data, station, horizon=max(10.0, speed * 3.0))
    look = clamp(1.6 + 0.55 * speed, 1.6, 4.8)
    if turn_info is not None:
        dist_turn, _ = turn_info
        look = min(look, max(0.9, dist_turn + 0.5))
    if remaining < 5.0:
        look = min(look, max(0.8, remaining * 0.55 + 0.2))
    target_station = min(total, station + look)
    tx, ty = point_at_station(route_data, target_station)
    dx = tx - x
    dy = ty - y
    dist = math.hypot(dx, dy)
    alpha = wrap(math.atan2(dy, dx) - heading) if dist > 1e-6 else 0.0
    L = max(1e-6, limits['effective_wheelbase'])
    if dist > 0.05:
        delta = math.atan2(2.0 * L * math.sin(alpha), max(0.6, dist))
    else:
        delta = 0.0
    delta = clamp(delta, -limits['steering_limit'], limits['steering_limit'])
    if speed > 0.2:
        max_tan = 0.7 * limits['lateral_accel_limit'] * L / (speed * speed)
        max_delta = min(math.atan(max_tan), limits['steering_limit'])
        delta = clamp(delta, -max_delta, max_delta)

    cruise = min(limits['max_speed'], 9.0)
    curvature = max(abs(math.tan(delta)) / L, abs(math.tan(steering)) / L, 1e-6)
    v_lat = math.sqrt(max(0.0, 0.55 * limits['lateral_accel_limit'] / curvature))
    desired = min(cruise, v_lat)

    brake = max(1e-6, limits['braking'])
    if turn_info is not None:
        dist_turn, angle = turn_info
        denom = max(2.0, min(6.0, dist_turn + 1.2))
        curv_turn = angle / denom
        v_turn = math.sqrt(0.45 * limits['lateral_accel_limit'] / max(0.05, curv_turn))
        v_turn = max(0.8, v_turn)
        v_allow = math.sqrt(v_turn * v_turn + 2.0 * 0.45 * brake * max(0.0, dist_turn - 0.3))
        desired = min(desired, v_allow)

    v_rem = math.sqrt(max(0.0, 2.0 * 0.5 * brake * max(0.0, remaining - 0.15)))
    desired = min(desired, v_rem)
    if abs(alpha) > 1.2:
        desired = min(desired, 0.6)
    elif abs(alpha) > 0.6:
        desired = min(desired, 1.2)
    cross = math.hypot(x - cx, y - cy)
    if cross > 1.2:
        desired = min(desired, 0.8)
    elif cross > 0.6:
        desired = min(desired, 1.8)

    goal = v['goal']
    dist_goal = math.hypot(goal['x'] - x, goal['y'] - y)
    heading_err = abs(wrap(goal['heading'] - heading))
    if dist_goal < 6.0:
        desired = min(desired, max(0.0, dist_goal * 0.7))
        if heading_err > 0.3 and dist_goal < 3.0:
            desired = min(desired, 0.6)

    if _POLYS:
        for ahead in (0.8, 1.6, 2.4, 3.2):
            px = x + ahead * math.cos(heading)
            py = y + ahead * math.sin(heading)
            if not point_in_any_poly(px, py):
                desired = min(desired, max(0.0, speed * 0.4))
                break

    for oid, ov in by_id.items():
        if oid == v['id']:
            continue
        dxo = ov['x'] - x
        dyo = ov['y'] - y
        forward = dxo * math.cos(heading) + dyo * math.sin(heading)
        lateral = -dxo * math.sin(heading) + dyo * math.cos(heading)
        length_sum = (v['length'] + ov['length']) * 0.5
        width_sum = (v['width'] + ov['width']) * 0.5
        clearance = forward - length_sum
        dist_other = math.hypot(dxo, dyo)
        if forward > -0.5 and abs(lateral) < width_sum + 0.45:
            safe_gap = 0.8 + 1.0 * speed
            if clearance < safe_gap:
                allowed = max(0.0, ov['speed'] + (clearance - 0.6) / 1.2)
                desired = min(desired, allowed)
            if clearance < 0.55:
                desired = 0.0
        is_human = ov.get('role') == 'human'
        higher_controlled = (not override) and (rank.get(oid, 9999) < rank.get(v['id'], 9999))
        if (is_human or higher_controlled) and dist_other < 15.0:
            heading_diff = abs(wrap(ov['heading'] - heading))
            if heading_diff > 0.35 or ov['speed'] < 0.5:
                tconf = conflict_time(v, ov, 2.2)
                if tconf is not None:
                    if tconf < 1.0:
                        desired = 0.0
                    else:
                        desired = min(desired, max(0.0, (tconf - 0.8) / 1.2))

    align_mode = False
    if dist_goal < pos_tol * 1.2 and speed < 0.25 and heading_err > head_tol * 1.2:
        atx = goal['x'] + 0.9 * math.cos(goal['heading'])
        aty = goal['y'] + 0.9 * math.sin(goal['heading'])
        adx = atx - x
        ady = aty - y
        adist = math.hypot(adx, ady)
        if adist > 0.05:
            aalpha = wrap(math.atan2(ady, adx) - heading)
            delta = math.atan2(2.0 * L * math.sin(aalpha), max(0.6, adist))
            delta = clamp(delta, -limits['steering_limit'], limits['steering_limit'])
        else:
            delta = 0.0
        desired = min(0.35, max(0.25, desired))
        align_mode = True

    if not align_mode and dist_goal < 0.5 and speed < 0.15:
        desired = 0.0
    if not align_mode and dist_goal < pos_tol * 0.6 and heading_err < head_tol * 0.6 and speed < speed_tol:
        desired = 0.0

    accel = (desired - speed) / max(1e-6, dt)
    accel = clamp(accel, -limits['braking'], limits['acceleration'])
    steer_rate = (delta - steering) / max(1e-6, dt)
    steer_rate = clamp(steer_rate, -limits['steering_rate'], limits['steering_rate'])
    return accel, steer_rate, desired, delta


def init_map(static_map):
    global _MAP, _POLYS, _POLY_BBOX
    _MAP = static_map
    _POLYS = []
    _POLY_BBOX = []
    if _MAP:
        _POLYS = _MAP.get('drivable_polygons', []) or []
        for poly in _POLYS:
            if not poly:
                _POLY_BBOX.append((0.0, 0.0, 0.0, 0.0))
            else:
                xs = [p[0] for p in poly]
                ys = [p[1] for p in poly]
                _POLY_BBOX.append((min(xs), min(ys), max(xs), max(ys)))


def solve(observation, seed):
    global _ROUTES, _STUCK, _OVERRIDE, _PROGRESS, _MAP
    step = observation.get('step', 0)
    if step == 0:
        init_map(observation.get('static_map'))
        _ROUTES = {}
        _STUCK = {}
        _OVERRIDE = {}
        _PROGRESS = {}
    elif _MAP is None and observation.get('static_map'):
        init_map(observation.get('static_map'))

    dt = observation['dt']
    time_now = observation['time']
    vehicles = observation['vehicles']
    by_id = {v['id']: v for v in vehicles}
    controlled_ids = list(observation['controlled_ids'])
    tolerances = observation.get('goal_tolerances', {})
    pos_tol = tolerances.get('position_m', 0.5)
    head_tol = tolerances.get('heading_rad', 0.2)
    speed_tol = tolerances.get('speed_mps', 0.1)

    for vid in controlled_ids:
        if vid not in _ROUTES:
            _ROUTES[vid] = build_route(by_id[vid], _MAP)
            _PROGRESS[vid] = None
        else:
            _PROGRESS.setdefault(vid, None)

    for vid in controlled_ids:
        v = by_id[vid]
        if v.get('arrived', False):
            _STUCK[vid] = 0.0
            continue
        goal = v['goal']
        dist_goal = math.hypot(v['x'] - goal['x'], v['y'] - goal['y'])
        if dist_goal < pos_tol and v['speed'] < speed_tol:
            _STUCK[vid] = 0.0
        elif v['speed'] < 0.12:
            _STUCK[vid] = _STUCK.get(vid, 0.0) + dt
        else:
            _STUCK[vid] = max(0.0, _STUCK.get(vid, 0.0) - 2.0 * dt)

    active_overrides = {}
    for vid, end in _OVERRIDE.items():
        if end > time_now:
            active_overrides[vid] = end
    _OVERRIDE = active_overrides
    if not _OVERRIDE:
        stuck_list = []
        for vid in controlled_ids:
            if by_id[vid].get('arrived', False):
                continue
            if _STUCK.get(vid, 0.0) > 2.0:
                stuck_list.append((_STUCK.get(vid, 0.0), vid))
        if stuck_list:
            stuck_list.sort(key=lambda item: (-item[0], controlled_ids.index(item[1])))
            chosen = stuck_list[0][1]
            _OVERRIDE[chosen] = time_now + 2.0
            _STUCK[chosen] = 0.0

    order_index = {vid: i for i, vid in enumerate(controlled_ids)}

    def priority_key(vid):
        v = by_id[vid]
        arrived = 1 if v.get('arrived', False) else 0
        over = 0 if vid in _OVERRIDE else 1
        return (arrived, over, -_STUCK.get(vid, 0.0), order_index.get(vid, 0))

    priority_ids = sorted(controlled_ids, key=priority_key)
    rank = {vid: i for i, vid in enumerate(priority_ids)}
    controls = []
    planned_next = {}

    for vid in priority_ids:
        v = by_id[vid]
        state = vehicle_to_state(v)
        if v.get('arrived', False):
            controls.append({'vehicle_id': vid, 'acceleration': 0.0, 'steering_rate': 0.0})
            planned_next[vid] = state
            continue

        goal = v['goal']
        dist_goal = math.hypot(v['x'] - goal['x'], v['y'] - goal['y'])
        heading_err = abs(wrap(goal['heading'] - v['heading']))
        if dist_goal < pos_tol * 0.8 and heading_err < head_tol * 0.8 and v['speed'] < speed_tol:
            accel = -min(v['limits']['braking'], v['speed'] / max(1e-6, dt))
            steer_rate = 0.0
            controls.append({
                'vehicle_id': vid,
                'acceleration': float(accel),
                'steering_rate': 0.0,
            })
            planned_next[vid] = apply_control(state, accel, steer_rate, dt)
            continue

        route = _ROUTES[vid]
        accel_int, sr_int, _, _ = compute_control(
            v, route, by_id, rank, vid in _OVERRIDE, dt, pos_tol, head_tol, speed_tol
        )
        station_now, _, _, _, _ = project_route(route, v['x'], v['y'], _PROGRESS.get(vid))

        others = []
        for oid, ov in by_id.items():
            if oid == vid:
                continue
            o0 = vehicle_to_state(ov)
            o1 = planned_next.get(oid)
            if o1 is None:
                o1 = predict_next(ov, dt)
            others.append((o0, o1))

        def evaluate(acc, sr):
            ns = apply_control(state, acc, sr, dt)
            lat_ok = lateral_accel_ok(state, ns)
            road_ok = (not _POLYS) or road_ok_swept(state, ns)
            min_clear = swept_min_clearance(state, ns, others)
            return ns, lat_ok, road_ok, min_clear

        def candidate_cost(acc, sr):
            denom_a = max(1.0, v['limits']['acceleration'] + v['limits']['braking'])
            denom_s = max(1.0, v['limits']['steering_rate'])
            return abs(acc - accel_int) / denom_a + 0.35 * abs(sr - sr_int) / denom_s

        ns_int, lat_ok, road_ok, min_clear = evaluate(accel_int, sr_int)
        if lat_ok and road_ok and min_clear >= CLEARANCE:
            chosen_acc = accel_int
            chosen_sr = sr_int
            chosen_ns = ns_int
        else:
            br = v['limits']['braking']
            ac = v['limits']['acceleration']
            srmax = v['limits']['steering_rate']
            sr_route = steer_rate_to_route(v, route, station_now, dt)
            acc_opts = [-br, -0.5 * br, 0.0, 0.5 * ac]
            sr_opts = [0.0, sr_route, 0.5 * srmax, -0.5 * srmax, srmax, -srmax]
            best_safe = None
            best_road = None
            for acc in acc_opts:
                acc = clamp(acc, -br, ac)
                for sr in sr_opts:
                    sr = clamp(sr, -srmax, srmax)
                    ns, lok, rok, md = evaluate(acc, sr)
                    if not lok:
                        continue
                    cost = candidate_cost(acc, sr)
                    if rok and md >= CLEARANCE:
                        if best_safe is None or cost < best_safe[0]:
                            best_safe = (cost, acc, sr, ns)
                    if rok:
                        key = (md, -cost)
                        if best_road is None or key > best_road[0]:
                            best_road = (key, acc, sr, ns)
            if best_safe is not None:
                _, chosen_acc, chosen_sr, chosen_ns = best_safe
            elif best_road is not None:
                _, chosen_acc, chosen_sr, chosen_ns = best_road
            else:
                chosen_acc = -br
                chosen_sr = clamp(sr_route, -srmax, srmax)
                chosen_ns = apply_control(state, chosen_acc, chosen_sr, dt)

        planned_next[vid] = chosen_ns
        _PROGRESS[vid] = station_now
        controls.append({
            'vehicle_id': vid,
            'acceleration': float(clamp(chosen_acc, -v['limits']['braking'], v['limits']['acceleration'])),
            'steering_rate': float(clamp(chosen_sr, -v['limits']['steering_rate'], v['limits']['steering_rate'])),
        })

    done = {c['vehicle_id'] for c in controls}
    for vid in controlled_ids:
        if vid not in done:
            controls.append({'vehicle_id': vid, 'acceleration': 0.0, 'steering_rate': 0.0})
    controls.sort(key=lambda c: order_index.get(c['vehicle_id'], 0))
    return {'controls': controls}
