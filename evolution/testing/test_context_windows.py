"""Full raw-trace coverage, bounded requests and stable evidence for window analysis."""
import copy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from evolution.config import ModelProfile
from evolution.context import TraceContext, evidence_refs
from evolution.errors import ContractError, InfrastructureError
from evolution.llm import build_request
from evolution.models import (AnalystOutput, AnomalyClaim, ExecutionKey, ExecutionRecord,
                              Scenario, SimulatorResult, Status, TraceSummary, canonical)
from evolution.storage import Store
from evolution.testing.executor import Executor


class RecordingLLM:
    def __init__(self, profile, bad_reference=False):
        self.profile, self.calls = profile, []
        self.bad_reference = bad_reference

    def ask(self, profile, role, payload, schema, prefix, validate=None):
        size = len(canonical(build_request(self.profile,role,payload,schema)).encode())
        assert size <= self.profile.max_input_bytes, (size,self.profile.max_input_bytes)
        self.calls.append({'role':role,'payload':copy.deepcopy(payload),'prefix':prefix,'bytes':size})
        supplied=[item['evidence_id'] for item in payload['observations']]
        if not supplied:
            supplied=sorted(evidence_refs(payload.get('parts',[])))
        refs=list(dict.fromkeys(supplied[:1]+supplied[-1:]))
        if self.bad_reference:
            # A real record alias that is absent from the current window.
            refs=[self.bad_reference if isinstance(self.bad_reference,str) else 'E999999']
        if schema is AnalystOutput:
            result=AnalystOutput(summary='A partial, evidence-grounded interpretation.',evidence_refs=refs,
                claims=[AnomalyClaim(claim_id='same_local_id',scenario_id=payload['scenario_id'],
                    claim='Possible waiting requires review.',alternative_explanations=['Normal queueing'],
                    evidence_refs=refs,hypothesis_only=True)] if refs else [])
        else:
            result=TraceSummary(summary='Normal motion and possible waiting; incomplete causal evidence.',
                                evidence_refs=refs)
        if validate:
            validate(result)
        return result


class ContextWindowTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store=Store(Path(self.temporary.name))

    def record(self,steps=60,episodes=(None,),vehicles=3,padding=180,context=None,unstepped=False):
        decisions,frames=[],[]
        for episode in episodes:
            for step in range(steps+1):
                states=[{'id':'car_%d'%i,'x':step*0.1+i*8,'y':i*5,'speed':0.1234567891234567,
                         'heading':0.00234567891234567,'detail':'轨迹'*padding} for i in range(vehicles)]
                row={'step':step,'time':step*.1,'vehicles':states}
                if episode is not None:row['episode']=episode
                if unstepped:row.pop('step')
                frames.append(row)
                if step<steps:
                    row={'step':step,'time':step*.1,'requested_controls':[
                        {'vehicle_id':'car_%d'%i,'acceleration':.1,'steering_rate':.01} for i in range(vehicles)]}
                    if episode is not None:row['episode']=episode
                    if unstepped:row.pop('step')
                    decisions.append(row)
        scenario=Scenario(scenario_id='fixture',inputs={'count':vehicles},seed=1,purpose='regression')
        result=SimulatorResult(status=Status.EXECUTABLE,decisions=decisions,trajectories=frames,
                               context=context or {'summary':{'simulation_seconds':steps*.1}},stdout='logs')
        record=ExecutionRecord(individual_id='candidate',execution_key=ExecutionKey(code_hash='test',
            scenario_content_hash=scenario.content_hash,simulator_version='test',config_hash='test',seed=1,
            harness_hash='test',observation_schema_version='test',external_inputs_hash='test'),
            run_id='fixture-run',scenario_id=scenario.scenario_id,result=result,
            evidence=Executor.evidence(result,scenario,'fixture-run'),stdout_ref='log',stderr_ref='log')
        return self.store.save_execution(record),record

    def context(self,budget=20000,bad_reference=False):
        profile=ModelProfile(base_url='http://unused.invalid',model='offline',max_input_bytes=budget)
        llm=RecordingLLM(profile,bad_reference)
        return TraceContext(SimpleNamespace(models={'offline':profile}),llm,self.store),llm

    def analyze(self,ctx,ref,schema=AnalystOutput,prefix='analysis'):
        return ctx.analyze(ref,'offline',{'task':{'goal':'all cars arrive'}},
                           'Analyze motion and decisions using supplied evidence.',prefix,schema)

    def test_small_request_keeps_original_single_call_and_schema(self):
        ref,record=self.record(steps=2,padding=0)
        ctx,llm=self.context(budget=100000)
        result=self.analyze(ctx,ref)
        self.assertEqual(len(llm.calls),1)
        self.assertEqual(llm.calls[0]['prefix'],'analysis/joint_analysis')
        self.assertIsInstance(result,AnalystOutput)
        self.assertFalse(self.store.path('analysis/window_coverage.json').exists())
        self.assertTrue(set(result.evidence_refs)<={e.evidence_id for e in record.evidence})

    def test_all_raw_records_are_sent_unchanged_and_citations_are_resolved(self):
        ref,record=self.record()
        before=self.store.read(ref)
        ctx,llm=self.context()
        result=self.analyze(ctx,ref)
        leaves=[call for call in llm.calls if '/windows/' in call['prefix']]
        reviews=[call for call in llm.calls if '/window_review/' in call['prefix']]
        self.assertGreater(len(leaves),1)
        self.assertTrue(reviews)
        expected={'E%d'%i:{k:v for k,v in e.observation.items() if k!='context'}
                  for i,e in enumerate(record.evidence)}
        seen={}
        for call in leaves:
            for item in call['payload']['observations']:
                self.assertEqual(item['observation'],expected[item['evidence_id']])
                seen[item['evidence_id']]=item
        self.assertEqual(set(seen),set(expected))
        self.assertEqual(self.store.read(ref),before)
        coverage=self.store.read('analysis/window_coverage.json')
        self.assertTrue(coverage['complete'])
        self.assertEqual(coverage['covered_evidence'],len(record.evidence))
        self.assertTrue(all(c['bytes']<=20000 for c in llm.calls))
        resolved={e.evidence_id for e in record.evidence}
        self.assertTrue(set(result.evidence_refs)<=resolved)
        self.assertTrue(all(set(claim.evidence_refs)<=resolved for claim in result.claims))
        self.assertEqual(len({c.claim_id for c in result.claims}),len(result.claims))
        self.assertEqual(len(result.claims),len(llm.calls))

    def test_decisions_states_and_all_cars_stay_together_with_closing_state(self):
        ref,_=self.record(steps=45,vehicles=5,padding=80)
        ctx,llm=self.context()
        self.analyze(ctx,ref)
        leaves=[call['payload'] for call in llm.calls if '/windows/' in call['prefix']]
        self.assertGreater(len(leaves),1)
        for part in leaves:
            by_kind={'decision':set(),'trajectory':set()}
            for item in part['observations']:
                obs=item['observation'];data=obs['data']
                by_kind[obs['kind']].add(data['step'])
                if obs['kind']=='trajectory':self.assertEqual(len(data['vehicles']),5)
            for step in by_kind['decision']:
                self.assertIn(step,by_kind['trajectory'])
                self.assertIn(step+1,by_kind['trajectory'])
        self.assertTrue(any(set(x['evidence_id'] for x in a['observations']) &
                            set(x['evidence_id'] for x in b['observations'])
                            for a,b in zip(leaves,leaves[1:])))

    def test_uav_episode_windows_never_mix_flights(self):
        ref,record=self.record(steps=20,episodes=(0,1,2),padding=80)
        ctx,llm=self.context()
        self.analyze(ctx,ref)
        for call in llm.calls:
            if '/windows/' not in call['prefix']:continue
            episodes={i['observation']['data']['episode'] for i in call['payload']['observations']}
            self.assertEqual(len(episodes),1)
            self.assertEqual(call['payload']['window']['episode'],next(iter(episodes)))
        final=llm.calls[-1]['payload']
        represented={window['episode'] for part in final['parts']
                     for window in ([part['window']] if 'window' in part else part.get('windows',[]))}
        self.assertEqual(represented,{0,1,2})

    def test_summary_callers_work_without_changing_their_interface(self):
        ref,record=self.record(steps=35)
        ctx,llm=self.context()
        result=self.analyze(ctx,ref,TraceSummary)
        self.assertIsInstance(result,TraceSummary)
        self.assertGreater(len(llm.calls),1)
        self.assertTrue(set(result.evidence_refs)<={e.evidence_id for e in record.evidence})

    def test_missing_step_records_are_not_silently_dropped(self):
        ref,record=self.record(steps=12,padding=140,unstepped=True)
        ctx,llm=self.context()
        self.analyze(ctx,ref,TraceSummary)
        report=self.store.read('analysis/window_coverage.json')
        self.assertEqual(report['covered_evidence'],len(record.evidence))
        self.assertTrue(all(call['payload']['window']['first_step'] is None for call in llm.calls
                            if '/windows/' in call['prefix']))

    def test_out_of_window_citations_are_rejected(self):
        ref,_=self.record()
        # E120 is a real final-state alias, absent from the first window.
        ctx,llm=self.context(bad_reference='E120')
        with self.assertRaisesRegex(ContractError,'analysis must cite supplied evidence'):
            self.analyze(ctx,ref)
        self.assertFalse(self.store.path('analysis/window_coverage.json').exists())

    def test_indivisible_step_fails_before_sending_partial_vehicle_state(self):
        ref,_=self.record(steps=1,padding=20000)
        ctx,llm=self.context(budget=12000)
        with self.assertRaisesRegex(InfrastructureError,'one complete analysis time step'):
            self.analyze(ctx,ref)
        self.assertFalse(llm.calls)

    def test_oversized_fixed_context_is_reported_instead_of_truncated(self):
        ref,_=self.record(steps=1,padding=0,context={'events':'context'*10000})
        ctx,llm=self.context(budget=12000)
        with self.assertRaisesRegex(InfrastructureError,'fixed analysis context/logs'):
            self.analyze(ctx,ref)
        self.assertFalse(llm.calls)

    def test_empty_evidence_uses_existing_path(self):
        ref,record=self.record(steps=0)
        # A zero-step record still has its initial trajectory state.
        ctx,llm=self.context(budget=100000)
        self.analyze(ctx,ref,TraceSummary)
        self.assertEqual(len(llm.calls),1)

    def test_many_reports_reduce_hierarchically_without_replaying_all_raw_data(self):
        ref,record=self.record(steps=160,vehicles=3,padding=100)
        ctx,llm=self.context(budget=14000)
        self.analyze(ctx,ref,TraceSummary)
        reviews=[call for call in llm.calls if '/window_review/' in call['prefix']]
        self.assertGreater(len(reviews),1)
        self.assertTrue(any('/level_01/' in call['prefix'] for call in reviews))
        self.assertTrue(all(call['bytes']<=14000 for call in llm.calls))
        self.assertEqual(self.store.read('analysis/window_coverage.json')['covered_evidence'],len(record.evidence))


if __name__=='__main__':
    unittest.main()
