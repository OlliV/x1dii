"""Tests for click-to-zoom and its camera commands. No camera needed.

    python3 -m unittest discover tests
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "capture"))

import preview_zoom as pz  # noqa: E402
from lib import hbctl  # noqa: E402

VIDEO = (100, 200, 800, 600)


class Commands(unittest.TestCase):
    def test_point_packs_y_high_and_x_low(self):
        self.assertEqual(hbctl.zoom_point(0.25, 0.75), (7500 << 16) | 2500)

    def test_point_is_clamped(self):
        self.assertEqual(hbctl.zoom_point(-1, 2), 10000 << 16)

    def test_zoom_in_value_at_center(self):
        self.assertEqual(hbctl.zoom_in_value(0.5, 0.5),
                         bytes.fromhex("0d00 88138813 00000000"))


class VideoRect(unittest.TestCase):
    def test_title_bar_is_not_picture(self):
        left, top, width, height = pz.video_rect(10, 20, 1000 * pz.FRAME_ASPECT,
                                                 1000 + pz.TITLE_BAR)
        self.assertEqual((left, top), (10, 20 + pz.TITLE_BAR))
        self.assertAlmostEqual(width / height, pz.FRAME_ASPECT, places=2)

    def test_wide_window_has_bars_at_the_sides(self):
        left, top, width, height = pz.video_rect(0, 0, 2000, 1000 + pz.TITLE_BAR)
        self.assertAlmostEqual(left, (2000 - width) / 2)
        self.assertEqual(height, 1000)

    def test_tall_window_has_bars_above_and_below(self):
        left, top, width, height = pz.video_rect(0, 0, 400, 1000 + pz.TITLE_BAR)
        self.assertEqual((left, width), (0, 400))
        self.assertAlmostEqual(top, pz.TITLE_BAR + (1000 - height) / 2)


class Gesture(unittest.TestCase):
    def click(self, g, x, y, video=VIDEO):
        g.press(x, y, video)
        g.motion(x, y)
        return g.release(x, y)

    def test_click_zooms_in_at_that_spot(self):
        g = pz.ZoomGesture()
        self.assertEqual(self.click(g, 300, 350), ("in", 0.25, 0.25))
        self.assertTrue(g.zoomed)

    def test_click_near_the_edge_stops_where_the_camera_does(self):
        g = pz.ZoomGesture()
        _, x, y = self.click(g, 100, 799)
        self.assertEqual(x, pz.EDGE)
        self.assertEqual(y, 1 - pz.EDGE)

    def test_second_click_zooms_out(self):
        g = pz.ZoomGesture()
        self.click(g, 500, 500)
        self.assertEqual(self.click(g, 500, 500), ("out",))
        self.assertFalse(g.zoomed)

    def test_press_outside_the_picture_is_ignored(self):
        g = pz.ZoomGesture()
        self.assertIsNone(self.click(g, 500, 199))
        self.assertFalse(g.zoomed)

    def test_drag_when_not_zoomed_does_nothing(self):
        g = pz.ZoomGesture()
        g.press(500, 500, VIDEO)
        self.assertIsNone(g.motion(600, 500))
        self.assertIsNone(g.release(600, 500))
        self.assertFalse(g.zoomed)

    def test_drag_moves_the_picture_with_the_pointer(self):
        g = pz.ZoomGesture()
        self.click(g, 500, 500)                   # the centre of the picture
        g.press(500, 500, VIDEO)
        x, y = g.motion(580, 440)
        self.assertAlmostEqual(x, 0.5 - 0.1 / pz.MAGNIFICATION)
        self.assertAlmostEqual(y, 0.5 + 0.1 / pz.MAGNIFICATION)

    def test_small_wobble_is_still_a_click(self):
        g = pz.ZoomGesture()
        self.click(g, 500, 500)
        g.press(500, 500, VIDEO)
        self.assertIsNone(g.motion(502, 501))
        self.assertEqual(g.release(502, 501), ("out",))

    def test_drag_end_keeps_the_zoom(self):
        g = pz.ZoomGesture()
        self.click(g, 500, 500)
        g.press(500, 500, VIDEO)
        g.motion(600, 500)
        self.assertIsNone(g.release(600, 500))
        self.assertTrue(g.zoomed)

    def test_drag_stops_at_the_frame_edge(self):
        g = pz.ZoomGesture()
        self.click(g, 500, 500)
        g.press(500, 500, VIDEO)
        self.assertEqual(g.motion(500 + 100000, 500)[0], pz.EDGE)

    def test_reset_forgets_the_zoom_and_the_press(self):
        g = pz.ZoomGesture()
        self.click(g, 500, 500)
        g.press(500, 500, VIDEO)
        g.reset()
        self.assertFalse(g.zoomed)
        self.assertFalse(g.pressing)
        self.assertIsNone(g.release(500, 500))


if __name__ == "__main__":
    unittest.main()
