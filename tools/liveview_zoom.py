#!/usr/bin/env python3
"""Check whether the host can zoom the live view and choose the zoomed area.

The commands below come from disassembling Phocus (CCameraDeviceVideo::ChangeMode); no
trace has caught Phocus using them, so this script is what tests them on a camera:

  zoom in    op 1 / 0x0007   0d 00 <point u32 LE> 00 00 00 00
  zoom out   op 1 / 0x0007   0c 00 00 00 00 00 00 00 00 00
  move       op 3 / 0x0050   ZoomPoint = point, only while zoomed

  point = (round(y * 10000) << 16) | round(x * 10000), with x and y from 0.0 to 1.0

The zoomed stream keeps the 2756x2064 frame size, so the size does not show the mode (Phocus
tests for a height under 1000, which never happens on an X1D II). A new SPS does: the
encoder restarts at each switch. For each step this prints the acks, frame rate, frame
sizes and how soon an SPS arrived, and saves the last frame as a PNG so the area actually
shown can be compared.

  .venv/bin/python tools/liveview_zoom.py [--hold SECONDS] [--out DIR]

Needs the screen awake, no menu open, not in Mq, and Phocus and the tether app closed.
Starts live view, zooms, moves, zooms out and stops live view. Changes no settings, and
takes no picture. The PNGs and streams go to captures/, which git ignores.
"""
import argparse
import collections
import os
import shutil
import statistics
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import hbctl, liveview  # noqa: E402

CODE_LIVE_VIDEO_ZOOM = 0x0085
CODE_LIVE_VIDEO_ZOOM_FACTOR = 0x0087
ACK_OK = bytes(4)
SPS = b"\x00\x00\x01\x67"
IDR = b"\x00\x00\x01\x65"
DRAG_INTERVAL = 0.08               # Phocus sends a move at most every 75 ms
DRAG_SECONDS = 2.0


def ack_text(reply):
    if reply is None:
        return "no reply"
    return reply[1].hex(" ") or "(empty)"


def accepted(reply):
    return reply is not None and reply[1] == ACK_OK


class Recorder(threading.Thread):
    """Reads the stream, noting each frame under the step that is running."""

    def __init__(self, cam):
        super().__init__(daemon=True)
        self.cam = cam
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.step = "start"
        self.log = []                  # (time, step, width, height, bytes, has SPS)
        self.headers = b""             # SPS and PPS: sent once per encoder start
        self.gop = []                  # payloads since the latest keyframe, enough to decode
        self.last_size = None
        self.error = None

    def begin(self, step):
        with self.lock:
            self.step = step

    def snapshot(self):
        with self.lock:
            return b"".join(self.gop)

    def frames_in(self, step):
        with self.lock:
            return [f for f in self.log if f[1] == step]

    def _take(self, frame):
        now = time.monotonic()
        width = int.from_bytes(frame[16:20], "little")
        height = int.from_bytes(frame[20:24], "little")
        data = liveview.payload(frame)
        with self.lock:
            has_sps = SPS in data
            self.log.append((now, self.step, width, height, len(data), has_sps))
            if has_sps:
                keyframe = data.find(IDR)
                self.headers = data if keyframe < 0 else data[:keyframe]
                self.gop = [data]
            elif IDR in data and self.headers:
                self.gop = [self.headers, data]
            elif self.gop:
                self.gop.append(data)
            changed = (width, height) != self.last_size
            self.last_size = (width, height)
        if changed:
            print("    frame size now %dx%d; first 64 bytes: %s"
                  % (width, height, frame[:64].hex(" ")), flush=True)

    def run(self):
        buf = b""
        while not self.done.is_set():
            try:
                buf += bytes(self.cam.dev.read(hbctl.EP_DATA, 1 << 18, timeout=80))
            except hbctl.usb.core.USBTimeoutError:
                continue
            except hbctl.usb.core.USBError as exc:
                self.error = exc
                return
            frames, buf = liveview.frames_from(buf)
            for frame in frames:
                self._take(frame)

    def stop(self):
        self.done.set()
        self.join(2.0)


def report_step(rec, step, began, held, previous):
    """Print one step's frames. Returns the frame size it ended on."""
    frames = rec.frames_in(step)
    if not frames:
        print("    no frames", flush=True)
        return previous
    sizes = collections.Counter((f[2], f[3]) for f in frames)
    listed = ", ".join("%dx%d (%d)" % (w, h, n) for (w, h), n in sizes.most_common())
    last = (frames[-1][2], frames[-1][3])
    print("    %d frames, %.1f fps, median %.0f KB, sizes: %s"
          % (len(frames), len(frames) / held,
             statistics.median(f[4] for f in frames) / 1024, listed), flush=True)
    if previous and last != previous:
        first = next(f for f in frames if (f[2], f[3]) == last)
        print("    switched to %dx%d after %.0f ms"
              % (last[0], last[1], 1000 * (first[0] - began)), flush=True)
    sps = [f for f in frames if f[5]]
    if sps:
        print("    new SPS %.0f ms after the command" % (1000 * (sps[0][0] - began)), flush=True)
    return last


def save_last_frame(stream, out, name):
    """Write the step's stream and decode its last frame to a PNG."""
    if not stream:
        print("    %s: nothing decodable to save (no SPS seen yet)" % name, flush=True)
        return
    h264 = os.path.join(out, name + ".h264")
    png = os.path.join(out, name + ".png")
    with open(h264, "wb") as fh:
        fh.write(stream)
    if not shutil.which("ffmpeg"):
        print("    saved %s (ffmpeg not found, no PNG)" % h264, flush=True)
        return
    run = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "h264", "-i", h264,
                          "-update", "1", png], capture_output=True, text=True)
    if os.path.exists(png):
        print("    saved %s" % png, flush=True)
    else:
        print("    could not decode %s: %s" % (h264, run.stderr.strip()[-300:]), flush=True)


def read_zoom_state(cam, when):
    """Print what the camera reports about zoom, raw so a surprise is visible."""
    print("%s:" % when, flush=True)
    for code in (hbctl.CODE_ZOOM_POINT, CODE_LIVE_VIDEO_ZOOM, CODE_LIVE_VIDEO_ZOOM_FACTOR):
        reply = cam.read_raw(code)
        print("    0x%04x %-20s %s  descriptor %r"
              % (code, hbctl.name_of(code),
                 repr(reply[1].decode("latin-1")) if reply else "no reply",
                 cam.describe(code)), flush=True)


def probe(cam, out, hold):
    def live(value):
        return cam.call(hbctl.OP_CMD, hbctl.CODE_LIVE_VIEW, value, retries=0)

    def move(x, y):
        return cam.zoom_move(x, y)

    def drag():
        acks = collections.Counter()
        end = time.monotonic() + DRAG_SECONDS
        start = time.monotonic()
        while time.monotonic() < end:
            x = 0.3 + 0.4 * (time.monotonic() - start) / DRAG_SECONDS
            acks[ack_text(move(x, 0.5))] += 1
            time.sleep(DRAG_INTERVAL)
        return acks

    moves = [
        ("move-x-left", 0.25, 0.5),        # only x changes: shows which half is x
        ("move-y-top", 0.5, 0.25),         # only y changes
        ("move-corner-top-left", 0.0, 0.0),        # centre or corner? and does it clamp
        ("move-corner-bottom-right", 1.0, 1.0),
        ("move-near-bottom-right", 0.85, 0.85),
    ]

    read_zoom_state(cam, "before live view")
    print("start live view (0c)", flush=True)
    reply = cam.start_live()
    print("    ack %s" % ack_text(reply), flush=True)
    if not accepted(reply):
        raise SystemExit("live view refused - wake the screen, leave menus, not Mq")

    rec = Recorder(cam)
    rec.start()
    previous = None
    number = [0]
    saved = []                         # decoded after the stream stops: it is slow

    def step(name, action=None):
        nonlocal previous
        number[0] += 1
        label = "%02d-%s" % (number[0], name)
        print(label, flush=True)
        began = time.monotonic()
        rec.begin(label)
        result = action() if action else None
        if isinstance(result, collections.Counter):
            print("    acks %s" % dict(result), flush=True)
        elif action:
            print("    ack %s" % ack_text(result), flush=True)
        time.sleep(hold)
        previous = report_step(rec, label, began, time.monotonic() - began, previous)
        saved.append((rec.snapshot(), label))
        return result

    def sequence():
        time.sleep(0.5)                # past the first frames, which may lack an SPS
        step("overview")
        reply = step("zoom-in-center", lambda: cam.zoom_in(0.5, 0.5))
        if not accepted(reply):
            print("zoom in was refused, stopping here", flush=True)
            return
        read_zoom_state(cam, "while zoomed")
        for name, x, y in moves:
            step(name, lambda x=x, y=y: move(x, y))
        step("move-center", lambda: move(0.5, 0.5))
        step("drag", drag)
        step("zoom-out", lambda: live(hbctl.LIVE_START))
        step("zoom-in-at-quarter", lambda: cam.zoom_in(0.25, 0.75))
        step("zoom-out-again", lambda: live(hbctl.LIVE_START))

    try:
        sequence()
    finally:
        try:
            live(hbctl.LIVE_START)     # never leave the body zoomed
            print("stop live view: ack %s" % ack_text(cam.stop_live()), flush=True)
        except Exception as exc:       # the original error matters more than this one
            print("could not stop live view: %s" % exc, flush=True)
        rec.stop()
        if rec.error:
            print("stream reader failed: %s" % rec.error, flush=True)
    for stream, label in saved:
        save_last_frame(stream, out, label)


def main():
    stamp = time.strftime("%Y%m%d-%H%M%S")
    parser = argparse.ArgumentParser(description="Test host control of live view zoom.")
    parser.add_argument("--hold", type=float, default=2.5, help="seconds to watch each step")
    parser.add_argument("--out", default=os.path.join(ROOT, "captures", "zoom-probe-" + stamp))
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    with hbctl.Camera(timeout=800) as cam:
        probe(cam, args.out, args.hold)
    print("results in %s" % args.out, flush=True)


if __name__ == "__main__":
    main()
