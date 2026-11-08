"""Click-to-zoom on the live preview.

The picture is an ffplay process, so its window never tells this app about the mouse. macOS
does let any process read the pointer, count mouse presses and list the windows on screen,
without the Accessibility or Input Monitoring permissions a real event tap needs, so
clicks on the preview are noticed by polling those.

The controls work like the captures window: a click zooms in around that spot, a drag
looks around, and a click without dragging goes back to the whole frame.

ZoomGesture is the logic, free of the system and the camera so it can be tested alone.
"""
import ctypes
import math
from ctypes import byref, c_double, c_int32, c_int64, c_uint32, c_void_p

FRAME_ASPECT = 2756 / 2064
MAGNIFICATION = 8.125       # measured against the whole frame; the camera has only this one
EDGE = 0.5 / MAGNIFICATION  # the zoomed area stops at the frame edge: its centre cannot pass this
CLICK_SLOP = 4              # points the pointer may wander and still count as a click
TITLE_BAR = 28              # ffplay's window is reported with its title bar included


def _clamp(value):
    return min(max(value, EDGE), 1.0 - EDGE)


def video_rect(left, top, width, height):
    """Where the picture is inside ffplay's window, as (left, top, width, height).

    Takes the window's whole bounds. A window resized to another shape shows the picture
    with black bars, and those are not part of the frame.
    """
    top += TITLE_BAR
    height -= TITLE_BAR
    if height <= 0 or width <= 0:
        return (left, top, 0, 0)
    if width / height > FRAME_ASPECT:
        shown = height * FRAME_ASPECT
        return (left + (width - shown) / 2, top, shown, height)
    shown = width / FRAME_ASPECT
    return (left, top + (height - shown) / 2, width, shown)


class ZoomGesture:
    """Turns presses, moves and releases on the preview into zoom actions."""

    def __init__(self):
        self.zoomed = False
        self.center = (0.5, 0.5)
        self._press = None          # [x, y, video, centre at press, moved]

    @property
    def pressing(self):
        return self._press is not None

    def reset(self):
        """The stream restarted or stopped: it is showing the whole frame again."""
        self.zoomed = False
        self.center = (0.5, 0.5)
        self._press = None

    def press(self, x, y, video):
        left, top, width, height = video
        if left <= x < left + width and top <= y < top + height:
            self._press = [x, y, video, self.center, False]

    def motion(self, x, y):
        """The pointer's position. Returns a new (x, y) centre if the view should pan."""
        p = self._press
        if p is None:
            return None
        dx, dy = x - p[0], y - p[1]
        if not p[4] and math.hypot(dx, dy) < CLICK_SLOP:
            return None
        p[4] = True
        if not self.zoomed:
            return None
        # the picture follows the pointer, as a hand would move it
        _, _, width, height = p[2]
        center = (_clamp(p[3][0] - dx / width / MAGNIFICATION),
                  _clamp(p[3][1] - dy / height / MAGNIFICATION))
        if center == self.center:
            return None
        self.center = center
        return center

    def release(self, x, y):
        """The button came up. Returns ("in", x, y), ("out",) or None for a finished drag."""
        p, self._press = self._press, None
        if p is None or p[4]:
            return None
        if self.zoomed:
            self.reset()
            return ("out",)
        left, top, width, height = p[2]
        self.center = (_clamp((x - left) / width), _clamp((y - top) / height))
        self.zoomed = True
        return ("in",) + self.center


class _Point(ctypes.Structure):
    _fields_ = [("x", c_double), ("y", c_double)]


class _Rect(ctypes.Structure):
    _fields_ = [("origin", _Point), ("size", _Point)]


COMBINED_SESSION = 0        # kCGEventSourceStateCombinedSessionState
LEFT_MOUSE_DOWN, LEFT_MOUSE_UP = 1, 2
ON_SCREEN_ONLY = 1 | 16     # kCGWindowListOptionOnScreenOnly | ExcludeDesktopElements
NORMAL_AND_MENU_LAYERS = (0, 101)
NUMBER_SINT64 = 4           # kCFNumberSInt64Type


class Mouse:
    """The pointer, the button and the window under the pointer, in screen points.

    Raises OSError or AttributeError where the frameworks cannot be loaded.
    """

    def __init__(self):
        self.cf = cf = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.cg = cg = ctypes.CDLL(
            "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf.CFRelease.argtypes = [c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetCount.argtypes = [c_void_p]
        cf.CFArrayGetValueAtIndex.restype = c_void_p
        cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, ctypes.c_long]
        cf.CFDictionaryGetValue.restype = c_void_p
        cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [c_void_p, ctypes.c_long, c_void_p]
        cg.CGEventCreate.restype = c_void_p
        cg.CGEventCreate.argtypes = [c_void_p]
        cg.CGEventGetLocation.restype = _Point
        cg.CGEventGetLocation.argtypes = [c_void_p]
        cg.CGEventSourceCounterForEventType.restype = c_uint32
        cg.CGEventSourceCounterForEventType.argtypes = [c_int32, c_uint32]
        cg.CGWindowListCopyWindowInfo.restype = c_void_p
        cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
        cg.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool
        cg.CGRectMakeWithDictionaryRepresentation.argtypes = [c_void_p, c_void_p]
        self.key_pid = c_void_p.in_dll(cg, "kCGWindowOwnerPID").value
        self.key_layer = c_void_p.in_dll(cg, "kCGWindowLayer").value
        self.key_bounds = c_void_p.in_dll(cg, "kCGWindowBounds").value
        self.downs, self.ups = self._counts()

    def _counts(self):
        count = self.cg.CGEventSourceCounterForEventType
        return (count(COMBINED_SESSION, LEFT_MOUSE_DOWN), count(COMBINED_SESSION, LEFT_MOUSE_UP))

    def poll(self):
        """(presses, releases, x, y): events since the last poll, and the pointer now.

        Counting events rather than reading the button's state, because a tap on a
        trackpad can go down and up again between two polls.
        """
        downs, ups = self._counts()
        presses, releases = downs - self.downs, ups - self.ups
        self.downs, self.ups = downs, ups
        event = self.cg.CGEventCreate(None)
        if not event:
            return presses, releases, 0.0, 0.0
        point = self.cg.CGEventGetLocation(event)
        self.cf.CFRelease(event)
        return presses, releases, point.x, point.y

    def _number(self, info, key):
        value = c_int64()
        number = self.cf.CFDictionaryGetValue(info, key)
        if number:
            self.cf.CFNumberGetValue(number, NUMBER_SINT64, byref(value))
        return value.value

    def window_under(self, x, y):
        """(pid, left, top, width, height) of the topmost window at x, y, or None.

        Popup menus count, so a click on a menu lying over the preview is not taken for
        a click on the preview. Other layers hold full-screen system windows nobody sees.
        """
        windows = self.cg.CGWindowListCopyWindowInfo(ON_SCREEN_ONLY, 0)
        if not windows:
            return None
        try:
            for i in range(self.cf.CFArrayGetCount(windows)):     # front to back
                info = self.cf.CFArrayGetValueAtIndex(windows, i)
                if self._number(info, self.key_layer) not in NORMAL_AND_MENU_LAYERS:
                    continue
                bounds = self.cf.CFDictionaryGetValue(info, self.key_bounds)
                rect = _Rect()
                if not bounds or not self.cg.CGRectMakeWithDictionaryRepresentation(
                        bounds, byref(rect)):
                    continue
                if (rect.origin.x <= x < rect.origin.x + rect.size.x
                        and rect.origin.y <= y < rect.origin.y + rect.size.y):
                    return (self._number(info, self.key_pid), rect.origin.x, rect.origin.y,
                            rect.size.x, rect.size.y)
        finally:
            self.cf.CFRelease(windows)
        return None
