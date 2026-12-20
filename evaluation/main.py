"""Standalone port evaluation. Edit SCENARIOS below, then run python evaluation/main.py."""
import argparse
import multiprocessing as mp
import queue
from pathlib import Path
import sys

DIRECTORY = Path(__file__).resolve().parent
sys.path.insert(0, str(DIRECTORY.parent))
sys.path.insert(0, str(DIRECTORY))

# Paths are relative to this directory, regardless of your terminal directory.
ALGORITHM = 'algorithm.py'
SCENARIOS = ['scenarios/explore_target_lane_human_88001_v1.json']
VISUALIZE = True


def process_run(*args):
    from runner import run_batch
    raise SystemExit(run_batch(*args))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--algorithm', default=ALGORITHM)
    parser.add_argument('--scenario', nargs='+', default=SCENARIOS,
                        help='one or more scenario JSON paths; alternatively edit SCENARIOS')
    parser.add_argument('--headless', action='store_true', help='run without a display')
    parser.add_argument('--output', help='output directory (default: results/<timestamp>)')
    parser.add_argument('--replay', help='open a previously saved result.json without rerunning')
    args = parser.parse_args()
    from runner import resolve, load_scenarios, run_batch
    from problems.port_route_planning.environment.world import public_map
    if args.replay:
        from viewer import Viewer
        Viewer(public_map(), replay=resolve(args.replay)).run()
        return 0
    algorithm = resolve(args.algorithm)
    if not algorithm.is_file():
        parser.error('algorithm file does not exist: '+str(algorithm))
    scenarios = load_scenarios([resolve(p) for p in args.scenario])
    from datetime import datetime
    output = resolve(args.output) if args.output else DIRECTORY/'results'/datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    if output.exists() and any(output.iterdir()):
        parser.error('output directory is not empty; choose a new directory')
    output.mkdir(parents=True, exist_ok=True)
    print('结果目录: '+str(output), flush=True)
    visual = VISUALIZE and not args.headless
    if not visual:
        return run_batch(algorithm, scenarios, output)
    # Construct Tk before starting tests so missing displays fail clearly.
    from viewer import Viewer
    ctx = mp.get_context('spawn')
    messages = ctx.Queue(maxsize=256)
    viewer = Viewer(public_map(), messages=messages, output=output)
    process = ctx.Process(target=process_run, args=(algorithm, scenarios, output, messages))
    process.start()
    viewer.process = process
    viewer.run()
    if process.is_alive():
        print('可视化已关闭，等待后台测试保存结果……', flush=True)
    while process.is_alive():
        # Drain visual messages so the producer can flush and exit after GUI close.
        try:
            while True:
                messages.get_nowait()
        except queue.Empty:
            pass
        process.join(0.1)
    messages.close()
    return process.exitcode or 0


if __name__ == '__main__':
    mp.freeze_support()
    raise SystemExit(main())
