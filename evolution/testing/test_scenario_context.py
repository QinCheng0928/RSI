"""Offline tests of the actual model-request payloads for both task domains."""
import copy
import json
import math
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evolution.config import ModelProfile, load_config
from evolution.framework import ProblemSpec
from evolution.llm import OpenAIClient
from evolution.models import Scenario, ScenarioProposal
from evolution.storage import Store
from evolution.testing.tester import Tester

ROOT = Path(__file__).resolve().parents[2]


class PromptContextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from problems.port_route_planning.spec import SPEC as port
        from problems.uav_adversarial.spec import SPEC as uav
        cls.specs = {'port_route_planning':port,'uav_adversarial':uav}
        cls.configs = {name:load_config(ROOT/'problems'/name/'problem.yaml') for name in cls.specs}
        cls.contexts = {name:spec.scenario_generation_context(cls.configs[name].scenario_space)
                        for name,spec in cls.specs.items()}

    def test_default_hook_is_backward_compatible(self):
        class ExistingSpec(ProblemSpec):
            def validate_scenario(self, scenario):pass
            def check_correctness(self, scenario, result):pass
            def sanitize_feedback(self, confirmed):return []
        self.assertEqual(ExistingSpec().scenario_generation_context(None),{})

    def test_port_dimensions_and_lane_lengths_come_from_validator_data(self):
        from problems.port_route_planning.environment.world import SPECS, road_map
        context = self.contexts['port_route_planning']
        for (kind,loaded),spec in SPECS.items():
            entry=context['vehicle_specs'][kind]['loaded' if loaded else 'empty']
            self.assertEqual(entry['length_m'],spec.length)
            self.assertEqual(entry['width_m'],spec.width)
        lanes={row['lane_id']:row for row in context['lane_catalog']}
        self.assertIn('14001_2.0.-1.-1',lanes)
        self.assertEqual(lanes['14001_2.0.-1.-1']['length_m'],
                         road_map().line_stations['14001_2.0.-1.-1'][-1])
        self.assertEqual(context['scenario_inputs_schema']['additionalProperties'],False)
        self.assertLess(len(json.dumps(context).encode()),60000)

    def test_suggested_placements_fit_all_bodies_and_are_pairwise_disjoint(self):
        from problems.port_route_planning.environment.native.geometry import boxes_overlap
        from problems.port_route_planning.environment.world import SPECS, box, off_road, PLACEMENT_MARGIN_M
        slots=self.contexts['port_route_planning']['suggested_placement_layout']
        self.assertGreaterEqual(len(slots),16)
        largest=SimpleNamespace(length=max(s.length for s in SPECS.values()),
                                width=max(s.width for s in SPECS.values()))
        for index,slot in enumerate(slots):
            for spec in SPECS.values():
                self.assertIsNone(off_road(slot,spec))
            for peer in slots[index+1:]:
                self.assertFalse(boxes_overlap(box(slot,largest),box(peer,largest),PLACEMENT_MARGIN_M))

    def test_bad_spacing_example_explains_the_real_rejection(self):
        config=self.configs['port_route_planning']
        inputs=copy.deepcopy(config.core_scenarios[2]['inputs'])
        inputs['controlled_vehicles'][0]['goal']['fraction']=0.75
        scenario=Scenario(scenario_id='bad_parking',inputs=inputs,seed=1,purpose='regression')
        with self.assertRaisesRegex(ValueError,'station gap=.*straight aligned bodies need >'):
            self.specs['port_route_planning'].validate_scenario(scenario)
        example=self.contexts['port_route_planning']['worked_spacing_examples'][0]
        self.assertTrue(example['violates_straight_longitudinal_gap_rule'])
        self.assertGreater(example['required_center_gap_m_exclusive'],example['station_gap_m'])
        inputs['controlled_vehicles'][0]['goal']['fraction']=0.70
        self.specs['port_route_planning'].validate_scenario(scenario.model_copy(update={'inputs':inputs}))

    def test_uav_schema_and_numeric_context_match_actual_rules(self):
        from problems.uav_adversarial.spec import FlightScenario, POS_MIN, POS_MAX, SPAWN_Z_MIN, SPAWN_Z_MAX
        context=self.contexts['uav_adversarial']
        self.assertEqual(context['scenario_inputs_schema'],FlightScenario.model_json_schema())
        self.assertEqual(context['airspace'],{'min':list(POS_MIN),'max':list(POS_MAX)})
        self.assertEqual(context['spawn_z_m']['min'],SPAWN_Z_MIN)
        self.assertEqual(context['spawn_z_m']['max'],SPAWN_Z_MAX)
        example=context['worked_examples'][0]['inputs']
        FlightScenario.model_validate(example)
        self.assertEqual(example['initial_positions'][0][:2],example['initial_positions'][1][:2])
        invalid=copy.deepcopy(example)
        invalid['initial_positions']=context['worked_examples'][1]['invalid_spawn_pair']
        with self.assertRaises(ValueError):FlightScenario.model_validate(invalid)

    def call_real_prompt_builder(self,name,proposals):
        config=self.configs[name]
        requests=[]
        def create(**request):
            requests.append(request)
            content=proposals[len(requests)-1].model_dump_json()
            return SimpleNamespace(model_dump=lambda **kwargs:{'choices':[{'message':{'content':content}}]},
                choices=[SimpleNamespace(finish_reason='stop',
                    message=SimpleNamespace(refusal=None,content=content))])
        with tempfile.TemporaryDirectory() as temporary:
            store=Store(Path(temporary))
            profile=ModelProfile(base_url='http://unused.invalid/v1',model='offline-test')
            with patch.dict(os.environ,{'LLM_PROMPT_TEST_API_KEY_ENV':'PROMPT_TEST_KEY','PROMPT_TEST_KEY':'test-only'}):
                llm=OpenAIClient({'prompt_test':profile},store)
                llm.clients['prompt_test']=SimpleNamespace(chat=SimpleNamespace(
                    completions=SimpleNamespace(create=create)))
                tester=Tester(config.task,config.scenario_space,config.rubric,'prompt_test',
                              self.specs[name],llm,store)
                core=[Scenario.model_validate(config.core_scenarios[0])]
                suite=tester.build(0,core,[],[],{},[],'gen_0000')
            saved=[json.loads(path.read_text()) for path in sorted(Path(temporary).rglob('request.json'))]
            self.assertEqual(len(saved),len(requests))
            for request in saved:
                payload=json.loads(request['messages'][1]['content'])
                self.assertEqual(payload['domain_context'],self.contexts[name])
                self.assertNotIn('individual',payload)
                self.assertNotIn('code',payload)
                self.assertIn('domain_context',request['messages'][0]['content'])
            return requests,suite

    def test_both_domains_contexts_reach_saved_model_requests(self):
        for name in self.specs:
            with self.subTest(problem=name):
                core=Scenario.model_validate(self.configs[name].core_scenarios[0])
                proposal=ScenarioProposal(scenarios=[core.model_copy(update={'scenario_id':'generated_example','seed':17})])
                requests,suite=self.call_real_prompt_builder(name,[proposal])
                self.assertEqual(len(requests),1)
                self.assertEqual(len(suite.scenarios),2)

    def test_port_correction_receives_numeric_gap_details_and_context(self):
        raw=copy.deepcopy(self.configs['port_route_planning'].core_scenarios[2])
        raw['scenario_id']='parking_retry'
        raw['inputs']['controlled_vehicles'][0]['goal']['fraction']=0.75
        bad=Scenario.model_validate(raw)
        fixed=copy.deepcopy(raw)
        fixed['inputs']['controlled_vehicles'][0]['goal']['fraction']=0.70
        requests,suite=self.call_real_prompt_builder('port_route_planning',[
            ScenarioProposal(scenarios=[bad]),ScenarioProposal(scenarios=[Scenario.model_validate(fixed)])])
        self.assertEqual(len(requests),2)
        retry=json.loads(requests[1]['messages'][1]['content'])
        self.assertIn('station gap=',retry['output_correction']['validation_error'])
        self.assertIn('straight aligned bodies need >',retry['output_correction']['validation_error'])
        self.assertEqual(suite.scenarios[-1].inputs['controlled_vehicles'][0]['goal']['fraction'],0.70)

    def test_uav_correction_preserves_schema_and_strict_distance_rules(self):
        raw=copy.deepcopy(self.configs['uav_adversarial'].core_scenarios[0])
        raw['scenario_id']='uav_retry'
        raw['inputs']['initial_positions']=[[0,-10,-4],[1,-10,-4]]
        bad=Scenario.model_validate(raw)
        fixed=copy.deepcopy(raw)
        fixed['inputs']['initial_positions'][1][0]=1.5
        requests,suite=self.call_real_prompt_builder('uav_adversarial',[
            ScenarioProposal(scenarios=[bad]),ScenarioProposal(scenarios=[Scenario.model_validate(fixed)])])
        self.assertEqual(len(requests),2)
        retry=json.loads(requests[1]['messages'][1]['content'])
        self.assertIn('strictly more than 1 m',retry['output_correction']['validation_error'])
        self.assertEqual(retry['domain_context']['spawn_pair_distance_m']['minimum_exclusive'],1.0)
        self.assertEqual(len(suite.scenarios),2)


if __name__=='__main__':
    unittest.main()
