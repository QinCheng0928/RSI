"""Use the production simulator unchanged; only observe completed physical ticks."""
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import queue
import shutil
import time
import traceback
from unittest.mock import patch

from evolution.config import load_config
from evolution.models import Scenario
from evolution.storage import atomic_text
from problems.port_route_planning import simulator as port
from problems.port_route_planning.environment.world import DIRECTORY as PROBLEM_DIRECTORY
from problems.port_route_planning.spec import SPEC

DIRECTORY = Path(__file__).resolve().parent


def resolve(value):
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (DIRECTORY/path).resolve()


def load_scenarios(paths):
    scenarios = [Scenario.model_validate(json.loads(path.read_text(encoding='utf-8-sig'))) for path in paths]
    ids = [s.scenario_id for s in scenarios]
    if len(set(ids)) != len(ids):
        raise ValueError('scenario_id must be unique within an evaluation batch')
    for scenario in scenarios:
        SPEC.validate_scenario(scenario)
    return scenarios


def save(path, value):
    atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n')


def run_batch(algorithm, scenarios, output, messages=None):
    """No LLM calls. This function also serves as a spawn-process target."""
    output = Path(output)
    def emit(packet):
        if messages is not None:
            try:
                messages.put_nowait(packet)
            except queue.Full:
                pass  # Only live display frames can be skipped; result retains EVERY tick.
    try:
        output.mkdir(parents=True, exist_ok=True)
        cfg = load_config(PROBLEM_DIRECTORY/'problem.yaml').execution
        simulator = port.PortSimulator()
        simulator.check_readiness(cfg)
        candidate = output/'candidate'
        candidate.mkdir()
        shutil.copy2(algorithm, candidate/'algorithm.py')
        save(output/'manifest.json', {
            'created_at':datetime.now(timezone.utc).isoformat(),
            'algorithm_source':str(algorithm),
            'algorithm_sha256':hashlib.sha256((candidate/'algorithm.py').read_bytes()).hexdigest(),
            'execution':cfg.model_dump(mode='json'),
            'scenarios':[s.model_dump(mode='json') for s in scenarios],
            'visualization':'port_sim presentation style; production port_route_planning simulator',
        })
        records = []
        original_environment = port.Environment
        for index, scenario in enumerate(scenarios):
            case = output/('case_%03d' % index)
            case.mkdir()
            save(case/'scenario.json', scenario.model_dump(mode='json'))
            emit({'type':'case', 'index':index, 'scenario':scenario.model_dump(mode='json')})
            class ObservedEnvironment(original_environment):
                def __init__(self, inputs, seed):
                    super().__init__(inputs, seed)
                    emit({'type':'initial','index':index,'definitions':copy.deepcopy(self.definitions),
                          'frame':self.frame()})
                def step(self, action):
                    super().step(action)
                    emit({'type':'frame','index':index,'frame':self.frame()})
            started = time.monotonic()
            # Child-process-local observation hook; no source changes, action overrides or pacing.
            # PortSimulator.run still owns worker, deadline, failures and result construction.
            with patch.object(port, 'Environment', ObservedEnvironment):
                result = simulator.run(candidate, scenario, cfg)
            correctness = SPEC.check_correctness(scenario, result)
            data = {'scenario':scenario.model_dump(mode='json'),
                    'result':result.model_dump(mode='json'), 'correctness':correctness.model_dump(),
                    'wall_seconds':time.monotonic()-started}
            save(case/'result.json', data)
            row = {'scenario_id':scenario.scenario_id,'passed':correctness.passed,
                   'explanation':correctness.explanation,'status':result.status.value,
                   'failure_category':result.failure_category, 'summary':result.context['summary'],
                   'wall_seconds':data['wall_seconds'], 'result_file':str(case/'result.json')}
            records.append(row)
            save(output/'summary.json', {'all_passed':all(r['passed'] for r in records),'cases':records})
            emit({'type':'result','index':index,'path':str(case/'result.json')})
            print(json.dumps(row,ensure_ascii=False), flush=True)
        save(output/'completed.json', {'all_passed':all(r['passed'] for r in records),'case_count':len(records)})
        emit({'type':'complete','output':str(output)})
        return 0 if all(r['passed'] for r in records) else 1
    except Exception as error:
        detail = traceback.format_exc()
        save(output/'error.json', {'type':type(error).__name__,'error':str(error),'traceback':detail})
        emit({'type':'error','error':str(error)})
        print(detail, flush=True)
        return 2
