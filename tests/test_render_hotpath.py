"""Offline render hot-path contracts, no hardware or application startup."""
import unittest
from unittest.mock import patch

import d200
import dashboard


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
