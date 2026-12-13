"""Candidate-only JSON worker, executed by the adapter inside bubblewrap."""
import contextlib
import json
import sys
import traceback

sys.path.insert(0, '/harness')
from evolution.testing.loader import load_algorithm


def emit(value):
    print(json.dumps(value,allow_nan=False,separators=(',',':')),flush=True)


def main():
    try:
        with contextlib.redirect_stdout(sys.stderr):
            solve = load_algorithm('/candidate/algorithm.py')
        emit({'ready':True})
    except BaseException:
        emit({'error':traceback.format_exc()[-8000:],'category':'IMPORT_ERROR'})
        return
    while True:
        line = sys.stdin.buffer.readline(64*1024*1024+1)
        if not line:
            return
        if len(line)>64*1024*1024:
            emit({'error':'observation exceeds worker protocol limit','category':'PROTOCOL_ERROR'})
            return
        try:
            request = json.loads(line)
            with contextlib.redirect_stdout(sys.stderr):
                action = solve(request['observation'],request['seed'])
            emit({'action':action})
        except BaseException:
            emit({'error':traceback.format_exc()[-8000:],'category':'RUNTIME_ERROR'})
            return


if __name__=='__main__':
    main()
