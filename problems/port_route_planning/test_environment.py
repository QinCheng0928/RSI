"""Python 3.8 unit, domain-contract and actual OS-sandbox regression tests."""
import copy
import hashlib
import json
import math
from pathlib import Path
import tempfile
import time
import unittest

from evolution.config import load_config
from evolution.errors import AlgorithmExecutionError
from evolution.models import Scenario, SimulatorResult, Status
from .environment.collision import swept_overlap
from .environment.dynamics import advance, steering_limit
from .environment.engine import Environment, validate_controls
from .environment.human_driver import HumanDriver
from .environment.native.geometry import Segment, wrap
from .environment.world import DIRECTORY, MAP_FILE, SETTINGS, SPECS, road_map
from .simulator import DecisionWorker, PortSimulator
from .spec import SPEC


class DynamicsTests(unittest.TestCase):
    def setUp(self):
        self.spec = SPECS['ART',False]
        self.state = dict(x=0.0,y=0.0,heading=0.0,speed=2.0,steering=0.0)

    def test_straight_acceleration_distance(self):
        final,_,detail = advance(self.state,dict(acceleration=1.0,steering_rate=0.0),self.spec,0.1)
        self.assertAlmostEqual(final['x'],0.205,places=10)
        self.assertAlmostEqual(final['speed'],2.1,places=10)
        self.assertAlmostEqual(detail['distance_m'],0.205,places=10)

    def test_braking_stops_without_reversing(self):
        self.state['speed'] = 0.1
        final,_,detail = advance(self.state,dict(acceleration=-4.0,steering_rate=0.0),self.spec,0.1)
        self.assertEqual(final['speed'],0.0)
        self.assertAlmostEqual(final['x'],0.00125,places=10)

    def test_constant_turn_matches_original_arc(self):
        self.state['steering'] = 0.1
        curvature = math.tan(0.1)/self.spec.effective_wheelbase
        expected = Segment(0.0,0.0,0.0,0.2,curvature).pose(0.2)
        final,_,_ = advance(self.state,dict(acceleration=0.0,steering_rate=0.0),self.spec,0.1)
        for key,value in zip(('x','y','heading'),expected):
            self.assertAlmostEqual(final[key],value,places=10)

    def test_steering_rate_at_rest_and_angle_limit(self):
        self.state.update(speed=0.0,steering=steering_limit(self.spec)-0.001)
        final,_,detail = advance(self.state,dict(acceleration=0.0,steering_rate=100.0),self.spec,0.1)
        self.assertEqual(final['x'],0.0)
        self.assertAlmostEqual(final['steering'],steering_limit(self.spec))
        self.assertTrue(detail['saturated'])

    def test_four_wheel_and_loaded_parameters(self):
        self.assertAlmostEqual(self.spec.effective_wheelbase,4.6)
        loaded = SPECS['ART',True]
        final,_,_ = advance(self.state,dict(acceleration=2.0,steering_rate=0.0),loaded,0.1)
        self.assertAlmostEqual(final['speed'],2.05)

    def test_speed_limit_and_lateral_measurement(self):
        self.state.update(speed=self.spec.max_speed,steering=0.1)
        final,_,detail = advance(self.state,dict(acceleration=2.0,steering_rate=0.0),self.spec,0.1)
        self.assertAlmostEqual(final['speed'],self.spec.max_speed)
        self.assertGreater(detail['max_lateral_acceleration'],self.spec.lateral_accel_limit)


class CollisionAndActionTests(unittest.TestCase):
    def test_swept_detection_prevents_tunnelling(self):
        spec = SPECS['ART',False]
        a0 = dict(x=-30.0,y=0.0,heading=0.0)
        a1 = dict(a0,x=30.0)
        b = dict(x=0.0,y=0.0,heading=math.pi/2)
        self.assertTrue(swept_overlap(a0,a1,spec,b,b,spec))
        self.assertFalse(swept_overlap(dict(a0,y=30),dict(a1,y=30),spec,b,b,spec))

    def test_body_rotation_is_included(self):
        spec = SPECS['ART',False]
        a = dict(x=0.0,y=0.0,heading=0.0)
        b = dict(x=6.0,y=6.0,heading=0.0)
        self.assertTrue(swept_overlap(a,dict(a,heading=math.pi/2),spec,b,b,spec))

    def test_missing_duplicate_human_and_nonfinite_controls(self):
        good = dict(vehicle_id='a',acceleration=0.0,steering_rate=0.0)
        self.assertEqual(set(validate_controls({'controls':[good]},['a'])),{'a'})
        bad = [{'controls':[]},{'controls':[good,good]},
               {'controls':[dict(good,vehicle_id='human')]},
               {'controls':[dict(good,acceleration=float('nan'))]},
               {'controls':[dict(good,acceleration=True)]}]
        for action in bad:
            with self.subTest(action=action),self.assertRaises(ValueError):
                validate_controls(action,['a'])


class DomainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_config(DIRECTORY/'problem.yaml')
        cls.scenario = Scenario.model_validate(cls.config.core_scenarios[0])
        road_map()

    def test_all_fixed_scenarios_are_legal(self):
        for raw in self.config.core_scenarios:
            SPEC.validate_scenario(Scenario.model_validate(raw))

    def test_original_map_snapshot_hash(self):
        manifest = json.loads((DIRECTORY/'data/source_manifest.json').read_text())
        self.assertEqual(hashlib.sha256(MAP_FILE.read_bytes()).hexdigest(),
                         manifest['sha256']['data/network0910_post_processed.json'])

    def test_invalid_lane_overlap_and_parameters(self):
        for change in ('lane','overlap','fraction','duration','unknown'):
            raw = copy.deepcopy(self.scenario.inputs)
            if change=='lane':raw['controlled_vehicles'][0]['start']['lane_id']='invented'
            if change=='overlap':
                peer = copy.deepcopy(raw['controlled_vehicles'][0]);peer['id']='duplicate_pose'
                raw['controlled_vehicles'].append(peer)
            if change=='fraction':raw['controlled_vehicles'][0]['start']['fraction']=1.1
            if change=='duration':raw['duration_s']=float('nan')
            if change=='unknown':raw['checks']={'ignore_collision':True}
            with self.subTest(change=change),self.assertRaises(ValueError):
                SPEC.validate_scenario(self.scenario.model_copy(update={'inputs':raw}))

    def test_controls_reach_dynamics_without_a_safety_freeze(self):
        env = Environment(self.scenario.inputs,self.scenario.seed)
        start = copy.deepcopy(env.states['ART-0'])
        env.step({'controls':[dict(vehicle_id='ART-0',acceleration=2.0,steering_rate=0.1)]})
        final = env.states['ART-0']
        self.assertAlmostEqual(final['speed'],0.2,places=8)
        self.assertAlmostEqual(final['steering'],0.01,places=8)
        self.assertGreater(math.hypot(final['x']-start['x'],final['y']-start['y']),0.009)
        self.assertEqual(len(env.decisions),1)
        self.assertFalse(env.termination)

    def test_collision_is_reported_without_freezing_or_rewinding(self):
        raw = self.config.core_scenarios[1]
        env = Environment(raw['inputs'],raw['seed'])
        a = env.states['ART-0']
        heading = a['heading']
        env.states['ART-1'] = dict(a,x=a['x']+16*math.cos(heading),
                                  y=a['y']+16*math.sin(heading),heading=wrap(heading+math.pi),speed=4.0)
        env.states['ART-0']['speed'] = 4.0
        before = copy.deepcopy(a)
        for _ in range(3):
            if env.termination:break
            env.step({'controls':[dict(vehicle_id=key,acceleration=0.0,steering_rate=0.0)
                                  for key in env.controlled_ids]})
        self.assertEqual(env.termination,'collision')
        self.assertEqual(env.states['ART-0']['speed'],4.0)
        self.assertGreater(math.hypot(a['x']-env.states['ART-0']['x'],
                                     a['y']-env.states['ART-0']['y']),0.3)
        self.assertGreater(env.summary()['collision_count'],0)

    def test_human_controls_are_seeded_and_independent(self):
        raw = self.config.core_scenarios[2]
        env = Environment(raw['inputs'],raw['seed'])
        driver = HumanDriver(env.rows,raw['seed'])
        self.assertEqual(driver.actions(env.vehicles(),env.dt),env.humans.actions(env.vehicles(),env.dt))
        self.assertEqual(set(driver.actions(env.vehicles(),env.dt)),{'human-0'})
        self.assertEqual(env.controlled_ids,['ART-0'])

    def test_empty_evidence_cannot_pass(self):
        result = SimulatorResult(status=Status.EXECUTABLE)
        self.assertFalse(SPEC.check_correctness(self.scenario,result).passed)

    def test_long_stop_is_not_called_deadlock(self):
        env = Environment(self.scenario.inputs,self.scenario.seed)
        env.time = SETTINGS['stall_seconds']+1
        env._waiting()
        self.assertEqual(len(env.stalled),1)
        self.assertFalse(env.deadlock_cycles)

    def test_baseline_reaches_goal_and_correctness_uses_real_evidence(self):
        from .environment.controller import follow
        env = Environment(self.scenario.inputs,self.scenario.seed)
        while not env.termination:
            vehicle = env.vehicles()[0]
            action = follow(vehicle,env.rows[0]['reference'],env.vehicles(),env.dt)
            env.step({'controls':[action]})
        result = SimulatorResult(status=Status.EXECUTABLE,decisions=env.decisions,
            trajectories=env.trajectory,context={'summary':env.summary(),
                'seed':self.scenario.seed,'scenario_id':self.scenario.scenario_id})
        self.assertTrue(SPEC.check_correctness(self.scenario,result).passed)
        self.assertLess(env.summary()['makespan_s'],30)
        result.context['summary']['collision_count']=1
        self.assertFalse(SPEC.check_correctness(self.scenario,result).passed)


class FrameworkScenarioTests(unittest.TestCase):
    def test_generated_scenarios_enter_shared_suite_after_domain_validation(self):
        from evolution.models import ScenarioProposal
        from evolution.storage import Store
        from evolution.testing.tester import Tester
        config = load_config(DIRECTORY/'problem.yaml')
        core = Scenario.model_validate(config.core_scenarios[0])
        generated = core.model_copy(update={'scenario_id':'generated_seed_variant','seed':17})
        class FakeLLM:
            def ask(self,profile,role,payload,model,location,validate=None):
                # The existing tester receives task/scenario evidence, no code.
                assert 'scenario_space' in payload and 'task' in payload
                assert 'individual' not in payload and 'code' not in payload
                proposal = ScenarioProposal(scenarios=[generated])
                validate(proposal)
                return proposal
        with tempfile.TemporaryDirectory() as temporary:
            tester = Tester(config.task,config.scenario_space,config.rubric,
                            config.agents.tester,SPEC,FakeLLM(),Store(Path(temporary)))
            suite = tester.build(0,[core],[],[],{},[],'gen_0000')
            self.assertEqual([s.scenario_id for s in suite.scenarios],
                             ['single_straight','generated_seed_variant'])



class SandboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_config(DIRECTORY/'problem.yaml').execution
        PortSimulator().check_readiness(cls.config)

    def worker(self,source,callback,timeout=5.0):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)
            (path/'algorithm.py').write_text(source)
            worker=DecisionWorker(path,self.config,time.monotonic()+timeout)
            try:
                return callback(worker)
            finally:
                worker.close()

    def test_filesystem_and_network_are_isolated(self):
        source='''import os, socket
count=0
def solve(observation,seed):
    global count
    count+=1
    assert not os.path.exists('/home/qincheng/port_sim')
    assert not os.path.exists('/home/qincheng/LLM/.env')
    assert not os.environ.get('OPENAI_API_KEY')
    try:
        open('/tmp/escape','w')
    except OSError:
        pass
    else:
        raise AssertionError('filesystem is writable')
    sock=socket.socket();sock.settimeout(.1)
    try:
        sock.connect(('192.0.2.1',443))
    except OSError:
        pass
    else:
        raise AssertionError('network is reachable')
    finally:
        sock.close()
    print('candidate logs stay out of protocol')
    return {'count':count}
'''
        def check(worker):
            self.assertEqual(worker.decide({},1),{'count':1})
            self.assertEqual(worker.decide({},1),{'count':2})
        self.worker(source,check)

    def test_missing_solve_is_an_algorithm_failure(self):
        with self.assertRaises(AlgorithmExecutionError) as caught:
            self.worker('x=1',lambda w:None)
        self.assertEqual(caught.exception.category,'IMPORT_ERROR')

    def test_hanging_algorithm_is_terminated(self):
        source='def solve(observation, seed):\n    while True: pass\n'
        with self.assertRaises(AlgorithmExecutionError) as caught:
            self.worker(source,lambda w:w.decide({},0),timeout=0.3)
        self.assertEqual(caught.exception.category,'TIMEOUT')

    def test_adapter_classifies_invalid_action_with_actual_episode_evidence(self):
        scenario = Scenario.model_validate(load_config(DIRECTORY/'problem.yaml').core_scenarios[0])
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary)
            (directory/'algorithm.py').write_text('def solve(observation,seed): return {"controls": []}\n')
            result=PortSimulator().run(directory,scenario,self.config)
        self.assertEqual(result.status,Status.INVALID)
        self.assertEqual(result.failure_category,'ACTION_CONTRACT')
        self.assertEqual(len(result.trajectories),1)
        self.assertEqual(result.context['summary']['steps'],0)
        self.assertFalse(SPEC.check_correctness(scenario,result).passed)

    def test_exception_and_nonserializable_action(self):
        for expression in ("1/0","{1,2}"):
            source='def solve(observation,seed): return '+expression+'\n'
            with self.subTest(expression=expression),self.assertRaises(AlgorithmExecutionError):
                self.worker(source,lambda w:w.decide({},0))


if __name__=='__main__':
    unittest.main()
