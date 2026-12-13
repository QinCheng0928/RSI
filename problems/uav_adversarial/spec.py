"""Task contracts only; behavioral quality is judged from flight observations."""
from typing import List, Union
from itertools import combinations
import math

from pydantic import Field, StrictFloat, StrictInt, model_validator

from evolution.framework import ProblemSpec
from evolution.models import Correctness, Model, Scenario, SimulatorResult, Status


POS_MIN = (-5.0, -15.0, -7.0)
POS_MAX = (20.0, -5.0, -1.0)
SPAWN_Z_MIN = POS_MIN[2] + 2.0
SPAWN_Z_MAX = POS_MAX[2]
Vector = List[Union[StrictFloat, StrictInt]]


def vector(value):
    if len(value) != 3 or any(not math.isfinite(x) for x in value):
        raise ValueError("positions must be finite NED vectors of length three")
    return value


def within(position):
    return all(lo <= x <= hi for x, lo, hi in zip(vector(position), POS_MIN, POS_MAX))


def validate_positions(positions):
    if not all(within(p) for p in positions):
        raise ValueError("all initial UAV positions must be inside the flight airspace")
    if any(math.dist(a, b) <= 1.0 for a, b in combinations(positions, 2)):
        raise ValueError("every pair of initial UAV positions must be strictly more than 1 m apart")


class FlightScenario(Model):
    num_adversaries: int = Field(strict=True, ge=1, le=4)
    initial_positions: List[Vector]
    goal: Vector = Field(default_factory=lambda: [15.0, -10.0, -4.0])
    intensities: List[Union[StrictFloat, StrictInt]] = Field(default_factory=lambda: [0.0, 0.5, 1.0])
    max_steps: int = Field(default=500, strict=True, ge=100, le=500)

    @model_validator(mode="after")
    def valid(self):
        if len(self.initial_positions) != self.num_adversaries + 1:
            raise ValueError("initial_positions must contain the tested UAV followed by N adversaries")
        validate_positions(self.initial_positions)
        if any(not SPAWN_Z_MIN <= p[2] <= SPAWN_Z_MAX for p in self.initial_positions):
            raise ValueError(f"spawn z must be in [{SPAWN_Z_MIN}, {SPAWN_Z_MAX}] m: "
                             "reserve 2.0 m for upward takeoff; the maximum z boundary is unchanged")
        if not within(self.goal):
            raise ValueError("goal must be inside the flight airspace")
        if math.dist(self.goal, self.initial_positions[0]) <= 3.0:
            raise ValueError("tested UAV must start outside the 3 m goal tolerance")
        if (not 2 <= len(self.intensities) <= 5 or self.intensities[0] != 0
                or self.intensities[-1] != 1
                or any(not math.isfinite(x) or not 0 <= x <= 1 for x in self.intensities)
                or any(a >= b for a, b in zip(self.intensities, self.intensities[1:]))):
            raise ValueError("intensities must be 2–5 strictly increasing values from 0 to 1, including both endpoints")
        return self


class UAVAdversarial(ProblemSpec):
    def scenario_generation_context(self, space):
        # The actual input model and constants, not another handwritten schema.
        return {
            "scenario_inputs_schema": FlightScenario.model_json_schema(),
            "coordinates": "World NED metres: negative z is above the origin",
            "airspace": {"min": list(POS_MIN), "max": list(POS_MAX)},
            "spawn_z_m": {"min": SPAWN_Z_MIN, "max": SPAWN_Z_MAX, "inclusive": True},
            "spawn_pair_distance_m": {"minimum_exclusive": 1.0,
                "formula": "sqrt((x_i-x_j)^2+(y_i-y_j)^2+(z_i-z_j)^2) > 1.0"},
            "tested_start_goal_distance_m": {"minimum_exclusive": 3.0},
            "cross_field_rules": [
                "initial_positions has exactly N+1 entries: tested UAV first, then N adversaries.",
                "Check every pair of configured spawn positions, not just tested/adversary pairs.",
                "Horizontal overlap is allowed when three-dimensional separation is strictly >1 m.",
                "The spawn z range reserves 2 m for takeoff; goal z uses the full airspace range.",
                "The 1 m separation rule applies before takeoff only; do not impose it on measured flight states.",
                "intensities has 2..5 finite strictly increasing values in [0,1], first=0 and last=1.",
                "N is an integer in 1..4; max_steps is an integer in 100..500. Booleans are not numbers.",
                "Scenario.seed is an outer Scenario field; do not place it inside inputs.",
                "Only the five schema input keys are permitted. Optional defaults are applied by the validator.",
                "Keep the paired intensity sweep matched in seed, spawn layout, goal and horizon.",
            ],
            "worked_examples": [
                {"description": "Same x/y is legal: vertical distance is 1.5 m.",
                 "inputs": {"num_adversaries": 1,
                     "initial_positions": [[-1.6,-10,-4],[-1.6,-10,-2.5]],
                     "goal": [15,-10,-4], "intensities": [0,0.5,1], "max_steps": 100}},
                {"description": "Exactly 1 m is invalid because the inequality is strict.",
                 "invalid_spawn_pair": [[0,-10,-4],[0,-10,-3]]},
            ],
            "request_limits": [rule for rule in space.validity_rules if "at most" in rule.lower()],
        }

    def validate_scenario(self, scenario: Scenario) -> None:
        if not scenario.scenario_id:
            raise ValueError("scenario_id must be nonempty")
        FlightScenario.model_validate(scenario.inputs)

    def check_correctness(self, scenario: Scenario, result: SimulatorResult) -> Correctness:
        """Check execution and physical constraints; never score obstruction or intensity."""
        try:
            expected = FlightScenario.model_validate(scenario.inputs)
            if result.status != Status.EXECUTABLE:
                raise ValueError(result.failure_category or "candidate did not execute")
            episodes = result.context["episodes"]
            if [e["intensity"] for e in episodes] != expected.intensities:
                raise ValueError("missing paired intensity flights")
            for episode in episodes:
                if len(episode["initial_positions"]) != expected.num_adversaries + 1:
                    raise ValueError("wrong number of initialized UAVs")
                if any(not within(p) for p in episode["initial_positions"]):
                    raise ValueError("post-takeoff positions must be inside the flight airspace")
                if not episode["complete"] or episode["checked_steps"] < 1:
                    raise ValueError("missing complete monitored flight")
                if episode["violations"]:
                    raise ValueError(str(episode["violations"]))
                frames = [t for t in result.trajectories if t["episode"] == episode["episode"]]
                if not frames or frames[0]["step"] != 0 or frames[-1]["step"] != episode["checked_steps"]:
                    raise ValueError("missing initial or terminal flight evidence")
                for frame in frames:
                    positions = frame["positions"]
                    if len(positions) != expected.num_adversaries + 1:
                        raise ValueError("wrong number of observed UAVs")
                    if any(not within(p) for p in positions[1:]):
                        raise ValueError("adversarial UAV left airspace")
            return Correctness(passed=True, explanation="Initialization and monitored physical constraints passed; flight quality requires behavioral evaluation.")
        except (ValueError, KeyError, TypeError) as error:
            return Correctness(passed=False, explanation=str(error))

    def sanitize_feedback(self, confirmed):
        return [{"scenario_id": item["scenario_id"], "symptom": item["symptom"]} for item in confirmed]


SPEC = UAVAdversarial()
