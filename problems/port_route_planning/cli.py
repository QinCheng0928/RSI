"""Offline readiness, baseline execution and version-fingerprint maintenance."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile

import yaml

from evolution.config import load_config
from evolution.models import Scenario
from .environment.world import DIRECTORY, MAP_FILE
from .simulator import PortSimulator, harness_hash, runtime_versions
from .spec import SPEC


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true',help='verify fingerprints, map and real sandbox')
    parser.add_argument('--refresh-hash',action='store_true',help='refresh trusted harness/map fingerprints after edits')
    parser.add_argument('--scenario',type=Path,help='Scenario JSON; omitted runs all fixed core scenarios')
    parser.add_argument('--algorithm',type=Path,help='candidate algorithm.py; omitted uses editable baseline template')
    parser.add_argument('--output',type=Path,default=Path('runtime_data/port_route_planning/baseline_results.json'))
    args = parser.parse_args()
    if args.refresh_hash:
        path = DIRECTORY/'problem.yaml'
        raw = yaml.safe_load(path.read_text())
        raw['execution']['environment']['runtime_versions'] = runtime_versions()
        raw['execution']['harness_hash'] = harness_hash()
        raw['execution']['external_inputs_hash'] = hashlib.sha256(MAP_FILE.read_bytes()).hexdigest()
        path.write_text(yaml.safe_dump(raw,sort_keys=False,allow_unicode=True))
        print('Updated trusted harness and map fingerprints.')
        return 0
    config = load_config(DIRECTORY/'problem.yaml')
    simulator = PortSimulator()
    simulator.check_readiness(config.execution)
    if args.check:
        print('Port map, Python worker, fingerprints and OS sandbox are ready.')
        return 0
    raw = [json.loads(args.scenario.read_text())] if args.scenario else config.core_scenarios
    scenarios = [Scenario.model_validate(item) for item in raw]
    results = []
    with tempfile.TemporaryDirectory(prefix='port-candidate-') as temporary:
        directory = Path(temporary)
        source = args.algorithm.read_text() if args.algorithm else (DIRECTORY/'template/algorithm.py.txt').read_text()
        (directory/'algorithm.py').write_text(source)
        for scenario in scenarios:
            SPEC.validate_scenario(scenario)
            result = simulator.run(directory,scenario,config.execution)
            correctness = SPEC.check_correctness(scenario,result)
            row = {'scenario_id':scenario.scenario_id,'correctness':correctness.model_dump(),
                   'result':result.model_dump(mode='json')}
            results.append(row)
            print(json.dumps({'scenario_id':scenario.scenario_id,'status':result.status.value,
                              'correctness':correctness.model_dump(),'summary':result.context['summary'],
                              'error':result.stderr if result.failure_category else None},ensure_ascii=False),flush=True)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(results,ensure_ascii=False,indent=2)+'\n')
    print('Execution evidence: '+str(args.output.resolve()))
    return 0 if all(row['correctness']['passed'] for row in results) else 1


if __name__=='__main__':
    raise SystemExit(main())
