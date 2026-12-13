"""Scenario legality and deterministic correctness, separate from LLM judgment."""
import math

from evolution.framework import ProblemSpec
from evolution.models import Correctness, Status
from .environment.native.geometry import wrap
from .environment.world import SETTINGS, validate_inputs


class PortRoutePlanning(ProblemSpec):
    def scenario_generation_context(self, space):
        from .scenario_context import build_context
        return build_context(space)

    def validate_scenario(self, scenario):
        if not scenario.scenario_id:
            raise ValueError('scenario requires a nonempty ID')
        validate_inputs(scenario.inputs,scenario.seed)

    def check_correctness(self, scenario, result):
        if result.status != Status.EXECUTABLE:
            return Correctness(passed=False,explanation='candidate execution failed')
        duration,rows = validate_inputs(scenario.inputs,scenario.seed)
        summary = result.context.get('summary',{})
        required = {'termination','steps','simulation_seconds','controlled_count','arrived_count',
                    'collision_count','conflict_count','off_road_count','kinematic_violations','deadlock_count',
                    'per_vehicle'}
        if not required <= set(summary) or not result.decisions or not result.trajectories:
            return Correctness(passed=False,explanation='missing real execution summary/decision/trajectory evidence')
        if (len(result.decisions)!=summary['steps'] or len(result.trajectories)!=summary['steps']+1
                or result.context.get('seed')!=scenario.seed
                or result.context.get('scenario_id')!=scenario.scenario_id):
            return Correctness(passed=False,explanation='incomplete or mismatched episode evidence')
        failures = []
        for name in ('collision_count','conflict_count','off_road_count','kinematic_violations','deadlock_count'):
            if summary[name]!=0:
                failures.append('%s=%s' % (name,summary[name]))
        controlled = [r for r in rows if r['role']=='candidate']
        if (summary['termination']!='all_arrived' or summary['controlled_count']!=len(controlled)
                or summary['arrived_count']!=len(controlled)):
            failures.append('not all controlled vehicles reached their goals within the episode')
        final = {v['id']:v for v in result.trajectories[-1]['vehicles']}
        for row in controlled:
            key,goal = row['id'],row['goal']
            state = final.get(key)
            recorded = summary['per_vehicle'].get(key,{})
            if (state is None or not state.get('arrived') or recorded.get('arrival_s') is None
                    or recorded['arrival_s']>duration
                    or math.hypot(state['x']-goal['x'],state['y']-goal['y'])>SETTINGS['goal_position_tolerance_m']
                    or abs(wrap(state['heading']-goal['heading']))>SETTINGS['goal_heading_tolerance_rad']
                    or state['speed']>SETTINGS['goal_speed_tolerance_mps']):
                failures.append('invalid terminal state for '+key)
        return Correctness(passed=not failures,
                           explanation='; '.join(failures) if failures else
                           'all controlled vehicles arrived; no collision, conflict, off-road, kinematic or deadlock violation')

    def sanitize_feedback(self, confirmed):
        return [{'scenario_id':item['scenario_id'],'symptom':item['symptom']} for item in confirmed]


SPEC = PortRoutePlanning()
