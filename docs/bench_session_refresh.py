"""Synthetic passive session-page refresh comparison; no hardware or providers."""
import argparse
import importlib.util
import math
import random
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dashboard
from agents import AgentSession, MODULES


def load_old(path):
    spec = importlib.util.spec_from_file_location("old_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def quantiles(values):
    values = sorted(values)
    return [statistics.median(values), *[values[math.ceil(p * len(values)) - 1] for p in (.95, .99)]]


def fixture(module, sessions, provider):
    # Construct only the state used by the refresh method. Do not call the
    # dashboard constructor, start workers, read session files, or open HID.
    view = object.__new__(module.Dashboard)
    view.state_lock = threading.Lock()
    view.acks = {}
    view.sessions = sessions
    view.loaded = True
    view.page = 2
    view.session_filter = provider
    view._states = {s.key: (s.state, s.agent, s.project, s.seen) for s in sessions}
    view.request_render = lambda: None
    return view


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("before", type=Path)
    cli.add_argument("--pairs", type=int, default=100)
    args = cli.parse_args()
    old = load_old(args.before)
    provider = MODULES[0].KEY
    sessions = [AgentSession(m.KEY, str(i), "fixture", float(i), state="running")
                for m in MODULES for i in range(50)]
    removed = sessions[9:]  # preceding page of first provider disappeared
    views = [fixture(module, sessions, provider) for module in (old, dashboard)]
    visible = {s.key for s in views[0]._session_view()[18:27]}
    for view in views:
        view._apply_sessions(removed, True)
    retained = [len(visible & {s.key for s in view._session_view()[view.page*9:view.page*9+9]})
                for view in views]
    assert retained == [0, 9], retained
    print("previously visible sessions retained:", retained)
    original_states = fixture(dashboard, sessions, provider)._states
    rng = random.Random(1142)

    def measure(view, fixture, repeats=100):
        start = time.perf_counter_ns()
        for _ in range(repeats):
            view.sessions = sessions
            view.page = 2
            view._states = original_states
            view._apply_sessions(fixture, True)
        return (time.perf_counter_ns() - start) / repeats / 1000

    for name, fixture_sessions in (("unchanged", sessions), ("passive removal", removed)):
        samples = [[], []]
        for _ in range(8):
            for view in views:
                measure(view, fixture_sessions)
        for _ in range(args.pairs):
            order = [0, 1]
            rng.shuffle(order)
            for i in order:
                samples[i].append(measure(views[i], fixture_sessions))
        print(name, [list(map(lambda x: round(x, 3), quantiles(series))) for series in samples])


if __name__ == "__main__":
    main()
