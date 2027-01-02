"""Synthetic paired local cache hit/cold snapshot checks, no real sessions."""
import argparse
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from agents import watch as candidate

def load(path):
    spec=importlib.util.spec_from_file_location("agents._snapshot_baseline",path/"agents/watch.py")
    module=importlib.util.module_from_spec(spec)
    sys.modules[spec.name]=module
    spec.loader.exec_module(module)
    return module

def stats(values):
    ordered=sorted(values)
    return [round(ordered[(len(ordered)*q+99)//100-1],6) for q in (50,95,99)]

def main():
    cli=argparse.ArgumentParser()
    cli.add_argument("before",type=Path)
    cli.add_argument("--pairs",type=int,default=100)
    args=cli.parse_args()
    if not 1<=args.pairs<=200:cli.error("pairs must be 1–200")
    modules=[load(args.before),candidate]
    with tempfile.TemporaryDirectory(prefix="agentmon-snapshot-bench-") as temp:
        path=Path(temp)/"synthetic.jsonl"
        path.write_text("".join(json.dumps({"id":i})+"\n" for i in range(10000)))
        for name,repetitions in (("tail-hit",2000),("tail-cold",100),("jsonl-hit",2000),("jsonl-cold",1)):
            managers=[m.FileWatchManager() for m in modules]
            reader=lambda lines: lines[-1]
            def run(side):
                m=managers[side]
                if name=="tail-cold":
                    for state in m._jsonl.values():state.identity=None
                elif name=="jsonl-cold":
                    m=modules[side].FileWatchManager()
                if name.startswith("tail"):
                    return m.read_tail_cached(str(path),reader,size=1024,reader_key="fixture")
                records=m.read_jsonl(str(path),json.loads,key="fixture")
                return (len(records),records[0],records[-1])
            expected=run(0)
            assert run(1)==expected
            wall=[[],[]];cpu=[[],[]]
            for i in range(-10,args.pairs):
                for side in (i%2,1-i%2):
                    start=time.perf_counter_ns();used=time.process_time_ns()
                    for _ in range(repetitions): actual=run(side)
                    elapsed=(time.perf_counter_ns()-start)/1e6
                    consumed=(time.process_time_ns()-used)/1e6
                    assert actual==expected
                    if i>=0:wall[side].append(elapsed);cpu[side].append(consumed)
            print(name,repetitions,"wall P50/P95/P99 ms",list(map(stats,wall)),"CPU",list(map(stats,cpu)),flush=True)
if __name__=="__main__":main()
