"""Synchronous multi-vehicle start/goal episodes, independent of port_sim."""
import copy
import math

from .collision import interpolate, swept_overlap
from .dynamics import advance, steering_limit
from .human_driver import HumanDriver
from .native.geometry import wrap
from .world import SETTINGS, SPECS, footprint, public_map, road_map, validate_inputs


def validate_controls(action, expected):
    if not isinstance(action, dict) or set(action) != {'controls'} or not isinstance(action['controls'], list):
        raise ValueError('return exactly {controls: [vehicle_id, acceleration, steering_rate objects]}')
    controls = {}
    for row in action['controls']:
        if not isinstance(row, dict) or set(row) != {'vehicle_id','acceleration','steering_rate'}:
            raise ValueError('each control requires vehicle_id, acceleration, steering_rate only')
        key = row['vehicle_id']
        if not isinstance(key, str) or key not in expected or key in controls:
            raise ValueError('duplicate, human, arrived or unknown controlled vehicle: %r' % key)
        for name in ('acceleration','steering_rate'):
            value = row[name]
            if type(value) not in (int,float) or not math.isfinite(value) or abs(value) > 10000:
                raise ValueError('%s must be a finite number of magnitude <=10000' % name)
        controls[key] = dict(row)
    if set(controls) != set(expected):
        raise ValueError('exactly one control required for every active controlled vehicle')
    return controls


class Environment:
    def __init__(self, inputs, seed):
        self.duration, self.rows = validate_inputs(inputs, seed)
        self.seed, self.dt, self.time, self.step_index = seed, SETTINGS['dt'], 0.0, 0
        self.states = {}
        self.definitions = {row['id']: row for row in self.rows}
        self.humans = HumanDriver(self.rows, seed)
        self.hold = {row['id']:0.0 for row in self.rows}
        self.arrivals, self.distances, self.stopped = {}, {}, {}
        self.stall_origins, self.stall_since = {}, {}
        for row in self.rows:
            key = row['id']
            self.states[key] = dict(x=row['start']['x'], y=row['start']['y'],
                                   heading=row['start']['heading'], speed=row['speed'], steering=0.0)
            self.distances[key] = self.stopped[key] = 0.0
            self.stall_origins[key] = (row['start']['x'],row['start']['y'])
            self.stall_since[key] = 0.0
        self.previous_controls = {}
        self.events = []
        self.termination = None
        self.conflict_pairs = set()
        self.cycle_since, self.deadlock_cycles = {}, set()
        self.stalled = set()
        self.saturations, self.kinematic_violations = 0, 0
        self.trajectory = [self.frame()]
        self.decisions = []

    def spec(self, key):
        row = self.definitions[key]
        return SPECS[row['kind'],row['loaded']]

    def vehicles(self):
        output = []
        for key in sorted(self.states):
            spec, row = self.spec(key), self.definitions[key]
            output.append(dict(self.states[key], id=key, role=row['role'],kind=row['kind'],loaded=row['loaded'],
                start=dict(row['start']),goal=dict(row['goal']),arrived=key in self.arrivals,
                length=spec.length,width=spec.width,
                limits=dict(acceleration=spec.acceleration,braking=spec.braking,max_speed=spec.max_speed,
                            steering_rate=spec.steering_rate,steering_limit=steering_limit(spec),
                            effective_wheelbase=spec.effective_wheelbase,min_radius=spec.min_radius,
                            lateral_accel_limit=spec.lateral_accel_limit or 1.0)))
        return output

    @property
    def controlled_ids(self):
        return sorted(key for key,row in self.definitions.items()
                      if row['role']=='candidate' and key not in self.arrivals)

    def observation(self):
        return dict(step=self.step_index,time=self.time,dt=self.dt,
                    remaining_steps=max(0,math.ceil((self.duration-self.time)/self.dt)),
                    controlled_ids=self.controlled_ids,vehicles=self.vehicles(),
                    static_map=public_map() if self.step_index==0 else None,
                    previous_controls=copy.deepcopy(self.previous_controls),
                    goal_tolerances=dict(position_m=SETTINGS['goal_position_tolerance_m'],
                         heading_rad=SETTINGS['goal_heading_tolerance_rad'],
                         speed_mps=SETTINGS['goal_speed_tolerance_mps'],hold_s=SETTINGS['goal_hold_s']))

    def frame(self):
        return dict(step=self.step_index,time=self.time,vehicles=[dict(self.states[k],id=k,
                    role=self.definitions[k]['role'],arrived=k in self.arrivals)
                    for k in sorted(self.states)])

    def event(self, kind, **details):
        self.events.append(dict(type=kind,time=self.time,**details))

    def step(self, action):
        if self.termination:
            raise ValueError('episode has terminated')
        requested = validate_controls(action,self.controlled_ids)
        requested.update(self.humans.actions(self.vehicles(),self.dt))
        old = self.states
        proposals, traces, applied = {}, {}, {}
        max_step = min(0.01,SETTINGS['sweep_resolution_m']/max(s.max_speed for s in SPECS.values()))
        for key in sorted(old):
            control = requested.get(key,dict(vehicle_id=key,acceleration=0.0,steering_rate=0.0))
            if key in self.arrivals:
                proposals[key],traces[key] = dict(old[key],speed=0.0),[(1.0,dict(old[key],speed=0.0))]
                detail = dict(distance_m=0.0,saturated=False,max_lateral_acceleration=0.0,
                              applied_acceleration=0.0,applied_steering_rate=0.0)
            else:
                proposals[key],traces[key],detail = advance(old[key],control,self.spec(key),self.dt,max_step)
            self.distances[key] += detail['distance_m']
            self.stopped[key] += self.dt if proposals[key]['speed'] < 0.1 and key not in self.arrivals else 0.0
            self.saturations += int(detail['saturated'])
            limit = self.spec(key).lateral_accel_limit
            if limit and detail['max_lateral_acceleration'] > limit + 1e-6:
                self.kinematic_violations += 1
                self.event('lateral_acceleration',vehicle_id=key,actual=detail['max_lateral_acceleration'],limit=limit)
                self.termination = 'kinematic_violation'
            applied[key] = dict(requested=control,**detail)
        # Common time samples: integrate all cars from the same old snapshot.
        times = sorted({0.0,1.0} | {t for trace in traces.values() for t,_ in trace})
        cursors = {key:0 for key in old}
        def pose(key,t):
            trace = [(0.0,old[key])] + traces[key]
            i = cursors[key]
            while i+1 < len(trace)-1 and trace[i+1][0] < t-1e-12:
                i += 1
            cursors[key] = i
            ta,a = trace[i];tb,b = trace[i+1]
            return interpolate(a,b,max(0.0,min(1.0,(t-ta)/max(1e-12,tb-ta))))
        previous = {key:old[key] for key in old}
        keys = sorted(old)
        for t in times[1:]:
            current = {key:pose(key,t) for key in keys}
            for index,a in enumerate(keys):
                for b in keys[index+1:]:
                    sa,sb = self.spec(a),self.spec(b)
                    if swept_overlap(previous[a],current[a],sa,previous[b],current[b],sb):
                        self.event('collision',vehicles=[a,b],within_step=t*self.dt)
                        self.termination = 'collision'
                    elif swept_overlap(previous[a],current[a],sa,previous[b],current[b],sb,
                                       SETTINGS['conflict_margin_m']/2):
                        pair = (a,b)
                        if pair not in self.conflict_pairs:
                            self.event('conflict',vehicles=[a,b],within_step=t*self.dt)
                            self.conflict_pairs.add(pair)
            # Check sampled full footprints through the entire swept motion.
            for key in keys:
                bad = road_map().first_point_off_road(footprint(current[key],self.spec(key)))
                if bad is not None:
                    self.event('off_road',vehicle_id=key,point=list(bad),within_step=t*self.dt)
                    self.termination = self.termination or 'off_road'
            previous = current
            if self.termination:
                # Finish the already integrated physical tick. Detection never
                # rewinds, freezes, or replaces the actual requested motion.
                break
        self.states = proposals
        self.step_index += 1
        self.time = round(self.step_index*self.dt,10)
        self.previous_controls = applied
        self.decisions.append(dict(step=self.step_index-1,time=self.time-self.dt,
            requested_controls=copy.deepcopy(action['controls']),applied=copy.deepcopy(applied)))
        if not self.termination:
            self._arrivals()
            self._waiting()
            if not self.controlled_ids:
                self.termination = 'all_arrived'
            elif self.time >= self.duration-1e-9:
                self.termination = 'time_limit'
        # Every control step is retained; full map appears only in context.
        self.trajectory.append(self.frame())

    def _arrivals(self):
        for key,state in self.states.items():
            if key in self.arrivals:
                continue
            goal = self.definitions[key]['goal']
            good = (math.hypot(state['x']-goal['x'],state['y']-goal['y']) <= SETTINGS['goal_position_tolerance_m']
                    and abs(wrap(state['heading']-goal['heading'])) <= SETTINGS['goal_heading_tolerance_rad']
                    and state['speed'] <= SETTINGS['goal_speed_tolerance_mps'])
            self.hold[key] = self.hold[key]+self.dt if good else 0.0
            if self.hold[key] >= SETTINGS['goal_hold_s']-1e-9:
                # Do not freeze a nonzero-speed arrival. Continue physical
                # braking until effectively stationary before parking it.
                if state['speed'] > 1e-8:
                    continue
                self.arrivals[key] = self.time
                self.event('arrival',vehicle_id=key)

    def _waiting(self):
        graph = {}
        for key,state in self.states.items():
            if key in self.arrivals:
                continue
            origin = self.stall_origins[key]
            if math.hypot(state['x']-origin[0],state['y']-origin[1]) > 0.5:
                self.stall_origins[key] = state['x'],state['y']
                self.stall_since[key] = self.time
            if self.time-self.stall_since[key] >= SETTINGS['stall_seconds'] and key not in self.stalled:
                self.stalled.add(key)
                self.event('prolonged_stall',vehicle_id=key)
            if state['speed'] >= 0.1:
                continue
            graph[key] = set()
            co,si = math.cos(state['heading']),math.sin(state['heading'])
            for peer,other in self.states.items():
                if peer==key or other['speed']>=0.1:
                    continue
                dx,dy = other['x']-state['x'],other['y']-state['y']
                forward,lateral = dx*co+dy*si,-dx*si+dy*co
                if (0 < forward < (self.spec(key).length+self.spec(peer).length)/2+6
                        and abs(lateral)<(self.spec(key).width+self.spec(peer).width)/2+1):
                    graph[key].add(peer)
        # Strongly connected waiting components; polynomial even in dense traffic.
        reachable = {}
        for key in graph:
            seen, pending = set(), list(graph[key])
            while pending:
                peer = pending.pop()
                if peer not in seen:
                    seen.add(peer)
                    pending.extend(graph.get(peer, ()))
            reachable[key] = seen
        cycles = set()
        for key in graph:
            component = tuple(sorted(peer for peer in graph
                                     if peer in reachable[key] and key in reachable[peer]))
            if len(component) > 1:
                cycles.add(component)
        self.cycle_since = {cycle:self.cycle_since.get(cycle,self.time) for cycle in cycles}
        for cycle,since in self.cycle_since.items():
            if self.time-since >= SETTINGS['deadlock_seconds'] and cycle not in self.deadlock_cycles:
                self.deadlock_cycles.add(cycle)
                self.event('deadlock',vehicles=list(cycle))

    def summary(self):
        controlled = [k for k,r in self.definitions.items() if r['role']=='candidate']
        arrival_times = [self.arrivals[k] for k in controlled if k in self.arrivals]
        per_vehicle = {key:dict(role=self.definitions[key]['role'],arrival_s=self.arrivals.get(key),
                          distance_m=self.distances[key],stopped_s=self.stopped[key],
                          final_position_error_m=math.hypot(self.states[key]['x']-self.definitions[key]['goal']['x'],
                                                           self.states[key]['y']-self.definitions[key]['goal']['y']))
                       for key in sorted(self.states)}
        return dict(termination=self.termination,simulation_seconds=self.time,steps=self.step_index,
                    controlled_count=len(controlled),arrived_count=len(arrival_times),
                    arrival_rate=len(arrival_times)/len(controlled),
                    makespan_s=max(arrival_times) if len(arrival_times)==len(controlled) else None,
                    mean_arrival_s=sum(arrival_times)/len(arrival_times) if arrival_times else None,
                    collision_count=sum(e['type']=='collision' for e in self.events),
                    conflict_count=len(self.conflict_pairs),off_road_count=sum(e['type']=='off_road' for e in self.events),
                    kinematic_violations=self.kinematic_violations,actuator_saturations=self.saturations,
                    deadlock_count=len(self.deadlock_cycles),prolonged_stall_count=len(self.stalled),
                    per_vehicle=per_vehicle)
