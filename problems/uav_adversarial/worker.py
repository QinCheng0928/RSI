"""Candidate-only JSON worker, run in the UAV decision sandbox."""
import contextlib, io, json, sys, traceback
sys.path.insert(0, "/harness")
from pathlib import Path
from evolution.testing.loader import load_algorithm

class Log(io.TextIOBase):
    def __init__(self): self.value = ""
    def write(self, text):
        self.value = (self.value + text)[-4096:]
        return len(text)

log = Log()
def send(value):
    data = json.dumps(value, allow_nan=False, separators=(",", ":"))
    if len(data) > 65536: raise ValueError("decision output exceeds 64 KiB")
    sys.__stdout__.write(data + "\n")
    sys.__stdout__.flush()

try:
    with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        solve = load_algorithm(Path("/candidate/algorithm.py"))
    send({"ready": True})
    for line in sys.stdin:
        request = json.loads(line)
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            action = solve(request["observation"], request["seed"])
        send({"action": action, "log": log.value})
        log.value = ""
except BaseException:
    send({"error": traceback.format_exc(limit=5)[-4096:], "log": log.value})
