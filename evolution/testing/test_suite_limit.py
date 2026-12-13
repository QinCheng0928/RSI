"""Bounded FIFO scenario suites, including duplicates and checkpoint recovery."""
from pathlib import Path
import tempfile
import unittest

from pydantic import ValidationError

from evolution.config import Rubric, ScenarioSpace, TaskSpec, load_config
from evolution.errors import ContractError
from evolution.framework import ProblemSpec
from evolution.models import Correctness, Scenario, ScenarioProposal, ScenarioSuite
from evolution.storage import Store
from evolution.testing.tester import Tester


class SimpleSpec(ProblemSpec):
    def validate_scenario(self, scenario):
        if 'case' not in scenario.inputs:
            raise ValueError('case is required')

    def check_correctness(self, scenario, result):
        return Correctness(passed=True,explanation='test fixture')

    def sanitize_feedback(self, confirmed):
        return confirmed


def case(index):
    return Scenario(scenario_id='s%d' % index,inputs={'case':index},seed=1,purpose='coverage')


class ProposalLLM:
    def __init__(self):
        self.scenarios=[]
        self.payloads=[]

    def ask(self,profile,role,payload,schema,prefix,validate=None):
        self.payloads.append(payload)
        proposal=ScenarioProposal(scenarios=self.scenarios)
        validate(proposal)
        return proposal


class ScenarioLimitTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store=Store(Path(self.temporary.name))
        self.llm=ProposalLLM()
        self.space=ScenarioSpace(version='test-v1',types=['coverage'],parameter_ranges={},validity_rules=[])
        self.tester=Tester(TaskSpec(goal='test',inputs={},outputs={},hard_constraints=[],allowed_changes=['algorithm.py']),
            self.space,Rubric(rubric_version='v1',principles=[],tradeoff_guidance=''),
            'offline',SimpleSpec(),self.llm,self.store)

    def build(self,generation,new,core=(),previous=(),regression=(),feedback=()):
        self.llm.scenarios=list(new)
        return self.tester.build(generation,list(core),list(previous),list(regression),{},list(feedback),
                                 'gen_%04d' % generation)

    def ids(self,suite):
        return [s.scenario_id for s in suite.scenarios]

    def test_initial_core_and_new_cases_share_one_five_case_limit(self):
        suite=self.build(0,[case(4),case(5)],core=[case(i) for i in range(4)])
        self.assertEqual(self.ids(suite),['s1','s2','s3','s4','s5'])
        report=self.store.read('gen_0000/testing/scenario_selection.json')
        self.assertEqual(report['evicted_ids'],['s0'])
        self.assertEqual(report['retained_ids'],self.ids(suite))

    def test_old_core_and_regression_cannot_resurrect_evicted_scenarios(self):
        first=self.build(0,[case(4),case(5)],core=[case(i) for i in range(4)])
        second=self.build(1,[case(6),case(7)],core=[case(i) for i in range(4)],previous=first.scenarios,
                          regression=[case(0),case(1),case(5)])
        self.assertEqual(self.ids(second),['s3','s4','s5','s6','s7'])
        regression=self.store.read('gen_0001/testing/regression_suite.json')
        self.assertEqual([s['scenario_id'] for s in regression],['s5'])
        self.assertEqual(self.llm.payloads[-1]['suite_policy']['eviction'],'oldest_first')
        self.assertFalse(self.llm.payloads[-1]['suite_policy']['core_and_regression_are_pinned'])

    def test_duplicates_do_not_refresh_age_or_consume_slots(self):
        first=self.build(0,[case(i) for i in range(5)])
        alias=case(1).model_copy(update={'scenario_id':'alias_for_s1'})
        second=self.build(1,[case(0),alias,case(5)],previous=first.scenarios)
        self.assertEqual(self.ids(second),['s1','s2','s3','s4','s5'])

    def test_larger_single_proposal_keeps_last_five_in_proposal_order(self):
        suite=self.build(0,[case(i) for i in range(9)])
        self.assertEqual(self.ids(suite),['s4','s5','s6','s7','s8'])
        self.assertEqual(self.store.read('gen_0000/testing/scenario_selection.json')['evicted_ids'],
                         ['s0','s1','s2','s3'])

    def test_small_suites_are_not_padded_and_seed_order_is_preserved(self):
        suite=self.build(0,[case(2)],core=[case(0),case(1)])
        self.assertEqual(self.ids(suite),['s0','s1','s2'])

    def test_checkpoint_roundtrip_preserves_fifo_age(self):
        suite=self.build(0,[case(i) for i in range(5)])
        restored=ScenarioSuite.model_validate(self.store.read('gen_0000/testing/suite.json'))
        next_suite=self.build(1,[case(5)],previous=restored.scenarios)
        self.assertEqual(self.ids(next_suite),['s1','s2','s3','s4','s5'])

    def test_oversized_legacy_history_is_bounded_in_prompt_and_execution(self):
        suite=self.build(2,[case(10)],core=[case(0)],previous=[case(i) for i in range(10)],
                         regression=[case(0)],feedback=[{'scenario_id':'s0','symptom':'old'},
                                                      {'scenario_id':'s9','symptom':'current'}])
        self.assertEqual(self.ids(suite),['s6','s7','s8','s9','s10'])
        payload=self.llm.payloads[-1]
        self.assertEqual([s['scenario_id'] for s in payload['known_scenarios']],['s5','s6','s7','s8','s9'])
        self.assertEqual(payload['sanitized_feedback'],[{'scenario_id':'s9','symptom':'current'}])

    def test_id_content_conflicts_remain_errors(self):
        previous=[case(i) for i in range(5)]
        invalid=case(3).model_copy(update={'inputs':{'case':'changed'}})
        with self.assertRaises(ContractError):
            self.build(1,[invalid],previous=previous)

    def test_many_generations_stay_bounded(self):
        previous=[]
        for generation in range(12):
            suite=self.build(generation,[case(2*generation),case(2*generation+1)],
                             core=[case(0)],previous=previous,regression=previous[:1])
            count=min(5,2*(generation+1))
            self.assertEqual(self.ids(suite),['s%d'%i for i in range(2*generation+2-count,2*generation+2)])
            previous=suite.scenarios

    def test_config_and_suite_enforce_the_hard_cap(self):
        self.assertEqual(self.space.max_scenarios,5)
        for value in (0,-1,6,True):
            with self.subTest(value=value),self.assertRaises(ValidationError):
                ScenarioSpace(version='v1',max_scenarios=value,types=[],parameter_ranges={},validity_rules=[])
        with self.assertRaises(ValidationError):
            ScenarioSuite(generation=0,scenarios=[case(i) for i in range(6)],
                          scenario_space_version='v1',rubric_version='v1')
        root=Path(__file__).resolve().parents[2]
        for problem in ('port_route_planning','uav_adversarial'):
            config=load_config(root/'problems'/problem/'problem.yaml')
            self.assertEqual(config.scenario_space.max_scenarios,5)

    def test_lower_configured_limit_is_respected(self):
        self.tester.space=self.space.model_copy(update={'max_scenarios':3})
        suite=self.build(0,[case(i) for i in range(5)])
        self.assertEqual(self.ids(suite),['s2','s3','s4'])


if __name__=='__main__':
    unittest.main()
