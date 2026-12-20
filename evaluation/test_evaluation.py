"""Offline checks: real sandbox parity, validation, GUI replay and failure handling."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

DIRECTORY=Path(__file__).resolve().parent
sys.path.insert(0,str(DIRECTORY.parent))
sys.path.insert(0,str(DIRECTORY))
from runner import load_scenarios, run_batch
from evolution.config import load_config
from problems.port_route_planning.simulator import PortSimulator


class EvaluationTests(unittest.TestCase):
    def test_exact_production_result_and_replay(self):
        scenarios=load_scenarios([DIRECTORY/'scenarios/single_straight.json'])
        with tempfile.TemporaryDirectory() as temporary:
            out=Path(temporary)/'result'
            self.assertEqual(run_batch(DIRECTORY/'algorithm.py',scenarios,out),0)
            saved=json.loads((out/'case_000/result.json').read_text())
            config=load_config(DIRECTORY.parent/'problems/port_route_planning/problem.yaml').execution
            direct=PortSimulator().run(DIRECTORY,scenarios[0],config).model_dump(mode='json')
            self.assertEqual(saved['result'],direct)
            self.assertTrue(saved['correctness']['passed'])
            self.assertEqual(len(direct['trajectories']),len(direct['decisions'])+1)
            import tkinter as tk
            from viewer import Viewer
            from problems.port_route_planning.environment.world import public_map
            try:
                viewer=Viewer(public_map(),replay=out/'case_000/result.json')
            except tk.TclError as e:
                self.skipTest('No display: '+str(e))
            try:
                viewer.root.update()
                viewer.fit_case()
                viewer.cursor=10
                viewer.selected='ART-0'
                viewer.render_frame()
                viewer.single()
                self.assertEqual(viewer.cursor,11)
                self.assertTrue(viewer.canvas.find_withtag('vehicle'))
                self.assertEqual(viewer.cases[0]['frames'],direct['trajectories'])
                viewer.playing=False
                viewer.root.after(100,viewer.root.destroy)
                viewer.run()
            finally:
                try:viewer.root.destroy()
                except tk.TclError:pass

    def test_invalid_action_uses_production_failure_category(self):
        scenarios=load_scenarios([DIRECTORY/'scenarios/single_straight.json'])
        with tempfile.TemporaryDirectory() as temporary:
            p=Path(temporary)
            algorithm=p/'bad.py'
            algorithm.write_text('def solve(observation, seed):\n    return {"controls": []}\n')
            self.assertEqual(run_batch(algorithm,scenarios,p/'result'),1)
            result=json.loads((p/'result/case_000/result.json').read_text())
            self.assertEqual(result['result']['failure_category'],'ACTION_CONTRACT')
            self.assertFalse(result['correctness']['passed'])

    def test_invalid_scenario_is_rejected(self):
        scenario=json.loads((DIRECTORY/'scenarios/single_straight.json').read_text())
        scenario['inputs']['controlled_vehicles'][0]['start']['lane_id']='missing-lane'
        with tempfile.TemporaryDirectory() as temporary:
            p=Path(temporary)/'invalid.json';p.write_text(json.dumps(scenario))
            with self.assertRaisesRegex(ValueError,'unknown lane_id'):
                load_scenarios([p])

    def test_duplicate_scenarios_are_rejected(self):
        p=DIRECTORY/'scenarios/single_straight.json'
        with self.assertRaisesRegex(ValueError,'unique'):
            load_scenarios([p,p])


if __name__=='__main__':
    unittest.main()
