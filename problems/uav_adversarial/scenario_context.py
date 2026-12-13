"""Public UAV constraints for scenario generation, derived from validation contracts."""
from .spec import FlightScenario, POS_MIN, POS_MAX, SPAWN_Z_MIN, SPAWN_Z_MAX


def build_context(space):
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
