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
