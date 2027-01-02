"""Paired offline Pillow bar benchmark; only synthetic pixels and values."""
import argparse
import importlib.util
import pathlib
import time
from functools import lru_cache
from types import SimpleNamespace
from PIL import Image, ImageDraw, ImageFont

ROOT = pathlib.Path(__file__).resolve().parents[2]
def load(root, name):
    spec = importlib.util.spec_from_file_location(name, root / "panel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def stats(values):
    ordered = sorted(values)
    return tuple(round(ordered[max(0, (len(ordered) * n + 99) // 100 - 1)], 4) for n in (50, 95, 99))

def run(functions, repetitions, pairs, name):
    expected = functions[0]()
    assert functions[1]() == expected, name
    wall = [[], []]
    cpu = [[], []]
    for i in range(-10, pairs):
        for side in (i & 1, 1 - (i & 1)):
            start = time.perf_counter_ns()
            used = time.process_time_ns()
            for _ in range(repetitions):
                output = functions[side]()
            elapsed = (time.perf_counter_ns() - start) / 1e6
            consumed = (time.process_time_ns() - used) / 1e6
            assert output == expected, name
            if i >= 0:
                wall[side].append(elapsed)
                cpu[side].append(consumed)
    print(name, repetitions, "wall P50/P95/P99 ms", list(map(stats, wall)), "CPU", list(map(stats, cpu)), flush=True)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline", type=pathlib.Path)
    parser.add_argument("--pairs", type=int, default=100)
    parser.add_argument("--font", required=True)
    args = parser.parse_args()
    if not 1 <= args.pairs <= 200:
        parser.error("pairs must be 1–200")
    modules = [load(args.baseline, "baseline_panel"), load(ROOT, "candidate_panel")]
    palette = [("#ff0088", "#123456"), ("#ffffff", "#000000"), ("#3366aa", "#eeff11")]
    ratios = [None, -0.1, 0, 0.001, 0.25, 0.5, 1.0, 2.0]
    def bars(module, colors, count):
        image = Image.new("RGB", (128, 32))
        draw = ImageDraw.Draw(image)
        for i in range(count):
            color, track = colors[i % len(colors)]
            module._bar(draw, 4, 4, 114, 20, ratios[i % len(ratios)], color, track)
        return image.tobytes()
    run([lambda m=m: bars(m, palette, 1000) for m in modules], 1, args.pairs, "stable palette 1000 bars")
    churn = [(f"#{i:06x}", "#123456") for i in range(256)]
    run([lambda m=m: bars(m, churn, 1000) for m in modules], 1, args.pairs, "churn 256 colors 1000 bars")

    @lru_cache(maxsize=32)
    def font(size, bold=False):
        return ImageFont.truetype(args.font, size)
    for module in modules:
        module._f = font
    rows = [(f"local {i}", color, track,
             [SimpleNamespace(hours=5, label="5H", window=SimpleNamespace(used_percent=45+i, resets_at=None))])
            for i, (color, track) in enumerate(palette)]
    run([lambda m=m: m.render_usage_panel_wide(rows) for m in modules], 6, args.pairs, "complete synthetic PNG")
    print("candidate retained cache entries", modules[1]._bar_palette.cache_info())

if __name__ == "__main__":
    main()
