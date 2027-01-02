"""Actual read-only SQLite parser, synthetic rows only; no live process/provider."""
import argparse
from contextlib import ExitStack, closing
from dataclasses import asdict
from datetime import datetime, timezone
import importlib.util
import json
import math
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

def load(root, name):
    package = root / "agents"
    spec = importlib.util.spec_from_file_location(name, package / "__init__.py",
                                                  submodule_search_locations=[str(package)])
    obj = importlib.util.module_from_spec(spec)
    sys.modules[name] = obj
    spec.loader.exec_module(obj)
    return obj.antigravity

def stats(values):
    values=sorted(values)
    return [round(values[math.ceil(len(values)*p)-1],6) for p in (.5,.95,.99)]

def main():
    cli=argparse.ArgumentParser()
    cli.add_argument("baseline",type=Path)
    cli.add_argument("--pairs",type=int,default=100)
    args=cli.parse_args()
    modules=[load(args.baseline,"baseline_agents"),load(ROOT,"candidate_agents")]
    now=datetime(2026,1,2,tzinfo=timezone.utc).timestamp()
    rows=[(f"fixture-{i}",f"Synthetic {i}","CASCADE_RUN_STATUS_RUNNING" if i%3==0 else "",
           int(i%3==0),f"2026-01-01T23:59:{59-i:02d}Z",json.dumps([f"file:///fixture/group-{i%5}"]),0,"")
          for i in range(30)]
    with tempfile.TemporaryDirectory() as tmp:
        db=Path(tmp)/"synthetic.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE conversation_summaries (conversation_id, title, status, not_fully_idle, last_modified_time, workspace_uris, killed, parent_conversation_id)")
            conn.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?)",rows)
        original=db.read_bytes()
        with ExitStack() as stack:
            for m in modules:
                stack.enter_context(patch.object(m,"_CLI_DB",str(db)))
                stack.enter_context(patch.object(m,"_cli_alive",return_value=True))
                stack.enter_context(patch.object(m,"_cli_context",return_value=("Synthetic",.25)))
            stack.enter_context(patch.object(time,"time",return_value=now))
            expected=list(map(asdict,modules[0]._cli_sessions()))
            assert len(expected)==30 and expected==list(map(asdict,modules[1]._cli_sessions()))
            times=[[],[]]
            for i in range(-5,args.pairs):
                for side in (i%2,1-i%2):
                    begin=time.perf_counter_ns()
                    for _ in range(10): result=modules[side]._cli_sessions()
                    elapsed=(time.perf_counter_ns()-begin)/1e6
                    assert list(map(asdict,result))==expected
                    if i>=0:times[side].append(elapsed)
            print("30 valid synthetic rows, ten reads, P50/P95/P99 ms",list(map(stats,times)))
        assert db.read_bytes()==original
if __name__=="__main__":main()
