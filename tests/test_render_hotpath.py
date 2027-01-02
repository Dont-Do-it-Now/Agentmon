"""Offline render hot-path contracts, no hardware or application startup."""
import unittest
from unittest.mock import patch

import d200
import dashboard
import panel
from PIL import Image, ImageDraw


class _Font:
    def __init__(self, size):
        self.size = size


class _Draw:
    def __init__(self):
        self.sizes = []
        self.rendered = []

    def textlength(self, text, *, font):
        if text.startswith("synthetic long title"):
            self.sizes.append(font.size)
        return len(text) * font.size

    def text(self, xy, text, *, font, **kwargs):
        self.rendered.append((xy, text, font.size))


class RenderHotpathTests(unittest.TestCase):
    def test_local_usage_tile_ignores_bad_measurement_but_retains_valid_other_window(self):
        from types import SimpleNamespace
        from datetime import datetime
        from agents.base import Limit, Window
        module = SimpleNamespace(KEY="fixture", SHORT="FIX", COLOR="#ffffff", BG="#000000")
        for invalid in (float("nan"), float("inf"), -1, 101, True, "bad", [], 10**1000):
            with self.subTest(invalid=type(invalid).__name__):
                usage=SimpleNamespace(limits=[Limit("5H", Window(invalid, None), 5),
                                              Limit("7D", Window(30, datetime(2026, 1, 1)), 168)])
                fixture=SimpleNamespace(usages={module.KEY:usage}, models={})
                tile=dashboard.Dashboard._limit_buttons(fixture,[module],False)[dashboard.LIMIT_BUTTONS[0]]
                self.assertEqual(tile.title,"70%")
                self.assertEqual(tile.bars,[("7D",.7,module.COLOR,"-")])
                self.assertIs(usage.limits[0].window.used_percent,invalid)

    def test_local_usage_panel_does_not_hide_valid_window_or_invent_reset_timezone(self):
        from datetime import datetime
        from agents.base import Limit, Window
        draw = _Draw()
        draw.line = draw.rounded_rectangle = draw.ellipse = lambda *args, **kwargs: None
        rows = [("fixture","#ffffff","#000000",
                 [Limit("5H", Window(float("nan"), None), 5),
                  Limit("7D", Window(30, datetime(2026, 1, 1)), 168)],
                 (Window(101,None),Window(True,None)))]
        with patch.object(panel, "_f", side_effect=lambda size, bold=False: _Font(size)), \
             patch.object(panel.ImageDraw, "Draw", return_value=draw):
            panel.render_usage_panel_wide(rows)
        labels=[text for _,text,_ in draw.rendered]
        self.assertIn("70%",labels)
        self.assertIn("남은 시간 -", labels)
        self.assertFalse(any("nan" in t.lower() or "-1%" in t or "99%" in t for t in labels))
        self.assertFalse(any(t.startswith("초기화 ") for t in labels))

    def test_local_model_family_titles_keep_only_valid_independent_measurements(self):
        from agents.antigravity import AgyUsage
        from agents.base import Window
        usage=AgyUsage(gemini_five_hour=Window(float("nan")),claude_five_hour=Window(0),
                       gemini_weekly=Window(120),claude_weekly=Window(25.0))
        self.assertEqual(usage.deck_weekly_title(False),"C 75%")
        self.assertEqual(usage.deck_weekly_title(True),"C 25%")
        self.assertEqual(usage.deck_bars(False),[("5H",1.0,"#8aadf4","C100"),("7D",.75,"#8aadf4","C75")])
        self.assertEqual(usage.deck_bars(True),[("5H",0.0,"#8aadf4","C0"),("7D",.25,"#8aadf4","C25")])
        self.assertEqual(usage.gemini_weekly.used_percent,120)

    def test_reset_labels_reject_naive_or_malformed_values_and_keep_valid_times(self):
        from datetime import datetime, timezone, timedelta
        from agents.base import until
        now=datetime(2026,1,1,tzinfo=timezone.utc)
        for invalid in (datetime(2026,1,1), "bad", 123, {}, True):
            with self.subTest(invalid=type(invalid).__name__):
                self.assertEqual(until(invalid,now), "-")
                self.assertEqual(panel._until(invalid), "")
                self.assertEqual(panel._until_ko(invalid), "")
                self.assertEqual(panel._reset_time_ko(invalid), "")
        reset=now+timedelta(hours=2,minutes=3)
        self.assertEqual(until(reset,now),"2h03m")
        self.assertEqual(until(now,now),"리셋됨")
        self.assertEqual(panel._reset_time_ko(reset),reset.astimezone().strftime("초기화 %H시 %M분"))
        self.assertEqual(until(reset,datetime(2026,1,1)),"-")

    def test_title_never_measures_font_sizes_below_visible_minimum(self):
        draw = _Draw()
        btn = d200.Button(title="synthetic long title", footer="DONE")
        with patch.object(d200, "_font", side_effect=lambda path, size: _Font(size)):
            d200._render_session(draw, btn)
        self.assertTrue(draw.sizes)
        self.assertTrue(all(size >= 24 for size in draw.sizes), draw.sizes)
        self.assertEqual(next(size for xy, _, size in draw.rendered if xy == (98, 64)), 24)

    def test_usage_bar_palette_is_bounded_and_reuses_identical_values(self):
        panel._bar_palette.cache_clear()
        image = Image.new("RGB", (128, 32))
        draw = ImageDraw.Draw(image)
        with patch.object(panel, "int", wraps=int, create=True) as conversions:
            for _ in range(20):
                panel._bar(draw, 4, 4, 114, 20, None, "#ff0088", "#123456")
        self.assertEqual(conversions.call_count, 6)
        info = panel._bar_palette.cache_info()
        self.assertEqual(info.misses, 1)
        self.assertEqual(info.hits, 19)
        self.assertLessEqual(info.maxsize, 128)

    def test_usage_bar_cached_palette_pixel_parity(self):
        colors = [("#ff0088", "#123456"), ("#ffffff", "#000000"), ("#3366aa", "#eeff11")]
        ratios = [None, -0.1, 0, 0.001, 0.25, 0.5, 1.0, 2.0]
        for color, track in colors:
            for ratio in ratios:
                with self.subTest(color=color, ratio=ratio):
                    actual = Image.new("RGB", (128, 32))
                    expected = actual.copy()
                    panel._bar(ImageDraw.Draw(actual), 4, 4, 114, 20, ratio, color, track)
                    d = ImageDraw.Draw(expected)
                    tinted = tuple(round(int(track[i:i+2], 16) * .65 + int(color[i:i+2], 16) * .35)
                                   for i in (1, 3, 5))
                    d.rounded_rectangle((4, 4, 114, 20), 5, fill=tinted)
                    if ratio and ratio > 0:
                        width = int(110 * min(1.0, ratio))
                        if width > 0:
                            d.rounded_rectangle((4, 4, 4 + width, 20), 5, fill=color)
                    self.assertEqual(actual.tobytes(), expected.tobytes())
        for i in range(256):
            panel._bar(ImageDraw.Draw(actual), 4, 4, 114, 20, None, f"#{i:06x}", "#123456")
        self.assertLessEqual(panel._bar_palette.cache_info().currsize, 128)

    def test_color_mix_is_bounded_and_reuses_identical_palette_values(self):
        dashboard._mix.cache_clear()
        expected = dashboard._mix("#123456", "#ffffff", 0.5)
        self.assertEqual(expected, "#889aaa")
        for _ in range(20):
            self.assertEqual(dashboard._mix("#123456", "#ffffff", 0.5), expected)
        info = dashboard._mix.cache_info()
        self.assertEqual(info.misses, 1)
        self.assertEqual(info.hits, 20)
        self.assertLessEqual(info.maxsize, 128)


if __name__ == "__main__":
    unittest.main()
