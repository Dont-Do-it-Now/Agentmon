"""Synthetic local title parsing only; no actual file/session discovery."""
import argparse
import gc
import importlib.util
import json
from pathlib import Path
import sys
import time
import tracemalloc
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from agents import cursor as candidate

def load(root):
    spec=importlib.util.spec_from_file_location("agents._cursor_title_baseline",root/"agents/cursor.py")
    module=importlib.util.module_from_spec(spec)
    sys.modules[spec.name]=module
    spec.loader.exec_module(module)
    return module

class FixtureWatch:
    def __init__(self,lines):self.lines=lines
    def read_tail_cached(self,path,reader,**kwargs):return reader(self.lines)

def record(text):
    return json.dumps({"role":"user","message":{"content":[{"text":text}]}},ensure_ascii=False)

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
    # Reproduce an injected decoder nesting failure without depending
    # on the host's recursion limit or exercising a native stack.
    malformed="synthetic nesting fixture"
    original=json.loads
    def decode(line):
        if line==malformed:raise RecursionError("synthetic decoder nesting limit")
        return original(line)
    for m in modules:m.WATCH=FixtureWatch([record("Previous valid title"),malformed])
    with patch.object(modules[0].json,"loads",side_effect=decode):
        try:modules[0]._title("synthetic.jsonl")
        except RecursionError:pass
        else:raise AssertionError("baseline did not expose the nesting failure")
        assert modules[1]._title("synthetic.jsonl")=="Previous valid title"
    title="synthetic 한글🙂 title"
    cases=[
        ("ordinary",title,1000),
        ("many pasted lines",title+"\n"+"synthetic detail\n"*6000,20),
        ("long single line",title+"x"*100000,20),
        ("leading blank lines","\n\u2028  "+title+"\n"+"detail\n"*3000,20),
    ]
    for name,text,repetitions in cases:
        for m in modules:m.WATCH=FixtureWatch([record("Older prompt"),record(text)])
        expected=[m._title("synthetic.jsonl") for m in modules]
        if name=="leading blank lines":
            assert expected==["Older prompt",title]
        else:assert expected[0]==expected[1]
        peaks=[]
        for m in modules:
            gc.collect();tracemalloc.start()
            m._title("synthetic.jsonl")
            peaks.append(tracemalloc.get_traced_memory()[1])
            tracemalloc.stop()
        wall=[[],[]];cpu=[[],[]]
        for i in range(-8,args.pairs):
            for side in (i%2,1-i%2):
                start=time.perf_counter_ns();used=time.process_time_ns()
                for _ in range(repetitions):actual=modules[side]._title("synthetic.jsonl")
                elapsed=(time.perf_counter_ns()-start)/1e6
                consumed=(time.process_time_ns()-used)/1e6
                assert actual==expected[side]
                if i>=0:wall[side].append(elapsed);cpu[side].append(consumed)
        print(name,repetitions,"peak traced bytes",peaks,"wall",list(map(stats,wall)),"CPU",list(map(stats,cpu)),flush=True)

if __name__=="__main__":main()
