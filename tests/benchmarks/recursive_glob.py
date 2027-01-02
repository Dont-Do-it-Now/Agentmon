"""Pure synthetic path matching benchmark; no directory scans or reads."""
import argparse
import importlib.util
from pathlib import Path
import sys
import time
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from agents import watch as candidate

def load(path):
    spec=importlib.util.spec_from_file_location("agents._glob_baseline",path/"agents/watch.py")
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
    pathological="/synthetic/"+"**/[a]*/"*5+"missing.jsonl"
    failure="/synthetic/"+"alpha/"*14+"other.jsonl"
    calls=[]
    for module in modules:
        with patch.object(module.fnmatch,"fnmatchcase",wraps=module.fnmatch.fnmatchcase) as match:
            assert not module.FileWatchManager._matches(failure,pathological)
            calls.append(match.call_count)
    print("pathological fnmatch dispatches",calls,flush=True)
    paths=[f"/synthetic/group{i%17}/alpha/project{i%7}/"+("entry.jsonl" if i%3 else "entry.txt") for i in range(1000)]
    cases=[
        ("compiled common",paths,"/synthetic/**/alpha/**/*.jsonl",1),
        ("single bracket",paths,"/synthetic/**/[a]*/project?/*.jsonl",1),
        ("multi bracket",paths,"/synthetic/**/[a]*/**/*.jsonl",1),
        ("pathological no match",[failure],pathological,10),
        ("late match",[failure.replace("other.jsonl","missing.jsonl")],pathological,100),
    ]
    for name,paths,pattern,repetitions in cases:
        methods=[m.FileWatchManager._matches for m in modules]
        expected=[methods[0](p,pattern) for p in paths]
        assert [methods[1](p,pattern) for p in paths]==expected
        wall=[[],[]];cpu=[[],[]]
        for i in range(-8,args.pairs):
            for side in (i%2,1-i%2):
                start=time.perf_counter_ns();used=time.process_time_ns()
                for _ in range(repetitions):actual=[methods[side](p,pattern) for p in paths]
                elapsed=(time.perf_counter_ns()-start)/1e6
                consumed=(time.process_time_ns()-used)/1e6
                assert actual==expected
                if i>=0:wall[side].append(elapsed);cpu[side].append(consumed)
        print(name,len(paths),repetitions,"wall",list(map(stats,wall)),"CPU",list(map(stats,cpu)),flush=True)

if __name__=="__main__":main()
