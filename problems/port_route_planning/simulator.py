"""Independent port simulator adapter and real candidate execution sandbox."""
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import sys
import time

from evolution.errors import AlgorithmExecutionError, InfrastructureError
from evolution.models import SimulatorResult, Status
from .environment.engine import Environment
from .environment.world import DIRECTORY, MAP_FILE, SETTINGS, public_map, road_map

SIMULATOR_VERSION = 'port-direct-control-v1'
OBSERVATION_VERSION = 'port-control-v1'
WORKER_ENV = {'PATH':'/usr/bin:/bin','LANG':'C.UTF-8','PYTHONHASHSEED':'0'}


def runtime_versions():
    versions = {'python': '%s.%s' % sys.version_info[:2]}
    for package in ('numpy', 'shapely'):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = 'absent'
    probe = subprocess.run(['/usr/bin/python3','-I','-S','-c',
                            'import sys;print("%s.%s" % sys.version_info[:2])'],
                           capture_output=True,check=True,text=True,timeout=5)
    versions['worker_python'] = probe.stdout.strip()
    return versions


def harness_hash():
    paths = [p for p in DIRECTORY.rglob('*') if p.is_file() and
             '__pycache__' not in p.parts and p.suffix in ('.py','.json','.txt')]
    root = DIRECTORY.parents[1]
    paths += [root/'evolution/testing/loader.py',root/'evolution/errors.py']
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(str(path.relative_to(root)).encode()+b'\0')
        digest.update(path.read_bytes())
    return digest.hexdigest()


def sandbox_command(config, bindings=()):
    command = ['bwrap','--unshare-all','--die-with-parent','--new-session','--cap-drop','ALL',
               '--setenv','PATH','/usr/bin','--setenv','PYTHONHASHSEED','0']
    for path in ('/usr','/lib','/lib64','/bin'):
        if Path(path).exists():
            command += ['--ro-bind',path,path]
    command += ['--proc','/proc','--dev','/dev','--dir','/tmp']
    for source,target in bindings:
        command += ['--ro-bind',str(source),target]
    command += ['--remount-ro','/','--chdir','/tmp','--','/usr/bin/prlimit',
                '--as=%d' % (config.memory_mb*1024*1024),
                '--cpu=%d' % math.ceil(config.timeout_seconds),'--fsize=0','--nofile=64','--nproc=16',
                '--','/usr/bin/python3','-I','-S','-B']
    return command


class DecisionWorker:
    def __init__(self, directory, config, deadline):
        root = DIRECTORY.parents[1]
        self.config,self.deadline = config,deadline
        self.buffer,self.log = b'',b''
        self.total_output = 0
        self.selector = selectors.DefaultSelector()
        bindings = [(directory/'algorithm.py','/candidate/algorithm.py'),
                    (DIRECTORY/'worker.py','/worker.py'),
                    (DIRECTORY/'port_checks.py','/harness/port_checks.py'),
                    (root/'evolution/testing/loader.py','/harness/evolution/testing/loader.py'),
                    (root/'evolution/errors.py','/harness/evolution/errors.py')]
        self.process = subprocess.Popen(sandbox_command(config,bindings)+['/worker.py'],
                            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                            bufsize=0,env=WORKER_ENV)
        for stream in (self.process.stdin,self.process.stdout,self.process.stderr):
            os.set_blocking(stream.fileno(),False)
        self.selector.register(self.process.stdout,selectors.EVENT_READ,'stdout')
        self.selector.register(self.process.stderr,selectors.EVENT_READ,'stderr')
        try:
            packet = self.receive(min(deadline,time.monotonic()+10))
            if packet.get('ready') is not True:
                raise AlgorithmExecutionError(packet.get('error','worker did not become ready'),
                                              packet.get('category','IMPORT_ERROR'))
        except BaseException:
            self.close()
            raise

    def _pump(self, deadline, pending=None):
        remaining = min(deadline,self.deadline)-time.monotonic()
        if remaining <= 0:
            raise AlgorithmExecutionError('candidate exceeded decision/episode time budget','TIMEOUT')
        events = self.selector.select(remaining)
        if not events:
            raise AlgorithmExecutionError('candidate exceeded decision/episode time budget','TIMEOUT')
        sent = 0
        for key,mask in events:
            if key.data=='stdin':
                try:
                    sent = os.write(key.fd,pending[:65536])
                except BrokenPipeError:
                    raise AlgorithmExecutionError('candidate closed its input pipe','WORKER_EXIT')
                continue
            try:
                blob = os.read(key.fd,65536)
            except BlockingIOError:
                continue
            if not blob:
                self.selector.unregister(key.fileobj)
                if key.data=='stdout' and b'\n' not in self.buffer:
                    message = self.log.decode('utf8','replace')[-8000:]
                    if message.startswith(('bwrap:','prlimit:')):
                        raise InfrastructureError('decision sandbox failed: '+message)
                    raise AlgorithmExecutionError('candidate exited: '+message,'WORKER_EXIT')
                continue
            self.total_output += len(blob)
            if self.total_output > 16*1024*1024:
                raise AlgorithmExecutionError('candidate output exceeds episode limit','OUTPUT_LIMIT')
            if key.data=='stderr':
                self.log = (self.log+blob)[-65536:]
            else:
                self.buffer += blob
                if len(self.buffer)>1024*1024:
                    raise AlgorithmExecutionError('candidate response exceeds 1 MiB','OUTPUT_LIMIT')
        return sent

    def receive(self, deadline):
        while b'\n' not in self.buffer:
            self._pump(deadline)
        line,self.buffer = self.buffer.split(b'\n',1)
        try:
            packet = json.loads(line)
        except (ValueError,UnicodeError) as error:
            raise AlgorithmExecutionError('invalid worker JSON: '+str(error),'PROTOCOL_ERROR')
        if not isinstance(packet,dict):
            raise AlgorithmExecutionError('invalid worker response','PROTOCOL_ERROR')
        return packet

    def decide(self, observation, seed):
        deadline = min(self.deadline,time.monotonic()+self.config.environment['decision_timeout_seconds'])
        blob = json.dumps({'observation':observation,'seed':seed},allow_nan=False,
                          separators=(',',':')).encode()+b'\n'
        if len(blob)>64*1024*1024:
            raise InfrastructureError('observation exceeds protocol capacity')
        pending = memoryview(blob)
        self.selector.register(self.process.stdin,selectors.EVENT_WRITE,'stdin')
        try:
            while pending:
                pending = pending[self._pump(deadline,pending):]
        finally:
            self.selector.unregister(self.process.stdin)
        packet = self.receive(deadline)
        if 'error' in packet:
            raise AlgorithmExecutionError(packet['error'],packet.get('category','RUNTIME_ERROR'))
        if set(packet)!={'action'}:
            raise AlgorithmExecutionError('worker omitted action','PROTOCOL_ERROR')
        return packet['action']

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=5)
        self.selector.close()
        for stream in (self.process.stdin,self.process.stdout,self.process.stderr):
            stream.close()


class PortSimulator:
    sandboxed = True

    def check_readiness(self, config):
        if config.simulator_version != SIMULATOR_VERSION or config.harness_hash != harness_hash():
            raise InfrastructureError(
                'port simulator version/harness fingerprint mismatch; after reviewing environment changes, '
                'update execution.simulator_version and execution.harness_hash in '
                'problems/port_route_planning/problem.yaml, then use a new run ID. '
                'Print current values from the LLM root: python -c "from '
                'problems.port_route_planning.simulator import SIMULATOR_VERSION, harness_hash; '
                'print(SIMULATOR_VERSION); print(harness_hash())"')
        if config.environment.get('runtime_versions') != runtime_versions():
            raise InfrastructureError(
                'port runtime dependencies changed; after reviewing dependency changes, update '
                'execution.environment.runtime_versions in problems/port_route_planning/problem.yaml, '
                'then use a new run ID. Print current versions from the LLM root: python -c "from '
                'problems.port_route_planning.simulator import runtime_versions; print(runtime_versions())"')
        if config.observation_schema_version != OBSERVATION_VERSION:
            raise InfrastructureError('unsupported port observation schema')
        expected_map = hashlib.sha256(MAP_FILE.read_bytes()).hexdigest()
        if config.external_inputs_hash != expected_map:
            raise InfrastructureError(
                'port map fingerprint mismatch; after reviewing map changes, update '
                'execution.external_inputs_hash in problems/port_route_planning/problem.yaml to '
                + expected_map + ', and refresh execution.harness_hash; then use a new run ID')
        timeout = config.environment.get('decision_timeout_seconds')
        if type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout<=0:
            raise InfrastructureError('decision_timeout_seconds must be finite and positive')
        for binary in ('bwrap','prlimit','/usr/bin/python3'):
            if shutil.which(binary) is None:
                raise InfrastructureError('missing sandbox prerequisite: '+binary)
        probe = subprocess.run(sandbox_command(config)+['-c',
            "import os,socket; assert not os.path.exists('/home/qincheng/port_sim'); "
            "assert not os.path.exists('/home/qincheng/LLM'); "
            "assert not os.access('/tmp',os.W_OK); assert not os.environ.get('OPENAI_API_KEY'); "
            "s=socket.socket(); s.settimeout(.1); "
            "assert not any(os.path.exists(p) for p in ('/candidate','/harness'))"],
            capture_output=True,env=WORKER_ENV,timeout=10)
        if probe.returncode:
            raise InfrastructureError('port sandbox unavailable: '+probe.stderr.decode('utf8','replace')[-3000:])
        road_map()

    def run(self, code_directory, scenario, config):
        directory = Path(code_directory).resolve()
        if not (directory/'algorithm.py').is_file():
            raise AlgorithmExecutionError('algorithm.py is missing','IMPORT_ERROR')
        deadline = time.monotonic()+config.timeout_seconds
        try:
            env = Environment(scenario.inputs,scenario.seed)
        except ValueError as error:
            raise InfrastructureError('invalid scenario reached executor: '+str(error))
        worker = None
        status,category,error = Status.EXECUTABLE,None,''
        try:
            worker = DecisionWorker(directory,config,deadline)
            while not env.termination:
                if time.monotonic()>=deadline:
                    raise AlgorithmExecutionError('episode wall-clock budget exceeded','TIMEOUT')
                action = worker.decide(env.observation(),scenario.seed)
                try:
                    env.step(action)
                except ValueError as invalid:
                    raise AlgorithmExecutionError(str(invalid),'ACTION_CONTRACT')
        except AlgorithmExecutionError as failure:
            status,category,error = Status.INVALID,failure.category,str(failure)
            env.termination = 'algorithm_failure'
            env.event('algorithm_failure',category=category,message=error[-8000:])
        finally:
            if worker is not None:
                log = worker.log.decode('utf8','replace')
                worker.close()
            else:
                log = ''
        return SimulatorResult(status=status,failure_category=category,stderr=error or log,
            decisions=env.decisions,trajectories=env.trajectory,
            context={'summary':env.summary(),'events':env.events,
                     'map_sha256':public_map()['sha256'],'settings':SETTINGS,
                     'scenario_id':scenario.scenario_id,'seed':scenario.seed,
                     'simulator_version':SIMULATOR_VERSION,'observation_schema_version':OBSERVATION_VERSION,
                     'runtime_versions':config.environment.get('runtime_versions'),
                     'limitations':['Road membership samples full footprints at configured spatial resolution.',
                                    'Swept contact below 0.1 mm is conservatively treated as collision.',
                                    'Humans use a fixed reactive reference driver, not the original sampling planner.']})
