from dataclasses import dataclass, field, asdict
from typing import Optional
import math


@dataclass(frozen=True)
class VehicleSpec:
    length: float
    width: float
    front_axle: float
    rear_axle: float
    min_radius: float
    acceleration: float
    braking: float
    max_speed: float
    turn_speed: float
    steering_rate: float
    gap: float
    headway: float = 4.0
    four_wheel_steer: bool = False
    max_steer: float = 1.2
    lateral_accel_limit: Optional[float] = None
    corner_steering_utilization: float = 1.0

    @property
    def effective_wheelbase(self):
        return (self.front_axle + self.rear_axle) / (2 if self.four_wheel_steer else 1)

    @property
    def corner_curvature_rate(self):
        return self.steering_rate / (self.effective_wheelbase * self.turn_speed)

    def steering(self, curvature):
        return math.atan(self.effective_wheelbase * curvature)


def load_specs(path):
    import json
    with open(path, encoding='utf-8') as stream: data = json.load(stream)
    return {(k, loaded): VehicleSpec(**v['loaded' if loaded else 'empty'])
            for k, v in data['vehicles'].items() for loaded in (False, True)}


@dataclass
class Task:
    id: str
    pickup: str
    dropoff: str
    assigned_at: float
    exit: Optional[str] = None
    phase: str = 'pickup'
    loaded: bool = False
    operation: str = 'transport'
    origin: Optional[str] = None
    pattern: str = ''


@dataclass
class Vehicle:
    id: str
    kind: str
    x: float
    y: float
    heading: float
    lane_id: str
    loaded: bool = False
    speed: float = 0.0
    steering: float = 0.0
    acceleration: float = 0.0
    task: Optional[Task] = None
    path: object = None
    progress: float = 0.0
    target_speed: float = 0.0
    terminal: bool = True
    wait_until: float = 0.0
    dwell_started_at: Optional[float] = None
    pickup_service_s: Optional[float] = None
    dropoff_service_s: Optional[float] = None
    status: str = 'idle'
    blocked_for: float = 0.0
    deadlock_reported: bool = False
    next_behavior: float = 0.0
    queue_reroute_key: Optional[tuple] = None
    plan_revision: int = 0
    last_error: str = ''
    plan_failure_since: Optional[float] = None
    behavior: str = 'normal'
    route_lane_ids: list = field(default_factory=list)
    art_target_pose: Optional[dict] = None
    lane_refresh_slot: int = 0
    yield_to: Optional[str] = None
    yield_zone: Optional[str] = None
    route_polyline: tuple = ()
    art_reference: object = None
    art_reference_start: float = 0.0
    art_command_prefix_m: float = 0.0
    control_version: int = 1
    art_points: tuple = ()
    art_point_ends: tuple = ()
    art_point_index: int = 0
    art_extension_failure: object = None
    art_corridor_lane_ids: tuple = ()
    next_algorithm_update: float = 0.0
    global_reference: object = None
    future_reference: object = None
    future_lane_ids: tuple = ()
    future_route_error: str = ''
    algorithm_command: object = None
    human_plan: object = None
    next_local_plan: float = 0.0
    local_commit_until: float = 0.0
    local_maneuver: str = 'keep_lane'
    local_replans: int = 0
    local_candidates: int = 0
    local_cost: float = 0.0
    tracking_error_m: float = 0.0
    tracking_heading_error_rad: float = 0.0
    driver_policy: object = None

    def public(self):
        return {k: getattr(self, k) for k in (
            'id','kind','x','y','heading','lane_id','loaded','speed','steering',
            'acceleration','status','blocked_for','plan_revision','last_error','behavior','yield_to','yield_zone')}
