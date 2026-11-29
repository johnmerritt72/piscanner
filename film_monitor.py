#!/usr/bin/env python3
"""Take-up reel stall detection and phone notifications for scanner.py.

The AS5600 encoder on the take-up spindle tells whether the reel turned after
each frame advance. If the film jams, or runs out, the reel stops even though
the motor keeps turning. Notifications go through ntfy (https://ntfy.sh) to
the topic named in ntfy_topic.txt, next to this file.

Run it on its own to send a test notification:
    python3 film_monitor.py [image.jpg]
"""
import csv
import io
import os
import statistics
import sys
import urllib.request
from collections import deque
from datetime import datetime
from time import sleep

HERE = os.path.dirname(os.path.abspath(__file__))
TOPIC_FILE = os.path.join(HERE, "ntfy_topic.txt")
NTFY_SERVER = "https://ntfy.sh"
NOTIFY_IMAGE_SIZE = 800   # Longest side of the picture attached to a notification

COUNTS_PER_TURN = 4096    # AS5600 raw angle resolution


def delta(old, new):
    """Shortest signed change in counts from old to new, across the 0/4095 wrap."""
    d = (new - old) % COUNTS_PER_TURN
    if d >= COUNTS_PER_TURN / 2:
        d -= COUNTS_PER_TURN
    return d


class EncoderError(Exception):
    """The encoder can't be read, so the reel can't be watched."""


class TakeupEncoder:
    """The AS5600 magnetic angle sensor, on I2C bus 1 at address 0x36."""

    ADDRESS = 0x36
    REG_STATUS = 0x0B
    REG_RAW_ANGLE = 0x0C
    STATUS_MD = 0x20   # Magnet detected
    STATUS_ML = 0x10   # Field too weak
    STATUS_MH = 0x08   # Field too strong
    RETRIES = 5

    def __init__(self, bus_number=1):
        try:
            from smbus2 import SMBus
        except ImportError:
            try:
                from smbus import SMBus
            except ImportError:
                raise EncoderError("python3-smbus2 isn't installed")
        try:
            self.bus = SMBus(bus_number)
        except OSError as e:
            raise EncoderError("can't open I2C bus {} (is I2C turned on?): {}".format(
                bus_number, e))
        self.errors = 0   # Failed I2C transfers, including ones a retry recovered
        try:
            self.status()
        except EncoderError:
            self.bus.close()
            raise EncoderError("no AS5600 found at 0x36; check its wiring")

    def _xfer(self, call, *args):
        # A single failed transfer is usually a glitch, so retry a few times
        for attempt in range(self.RETRIES):
            try:
                return call(self.ADDRESS, *args)
            except OSError:
                self.errors += 1
                if attempt == self.RETRIES - 1:
                    raise EncoderError("I2C reads from the AS5600 keep failing; "
                                       "check its wiring")
                sleep(0.005)

    def status(self):
        """One of "OK", "TOO WEAK", "TOO STRONG" or "NO MAGNET"."""
        status = self._xfer(self.bus.read_byte_data, self.REG_STATUS)
        if not status & self.STATUS_MD:
            return "NO MAGNET"
        if status & self.STATUS_MH:
            return "TOO STRONG"
        if status & self.STATUS_ML:
            return "TOO WEAK"   # Still gives usable angles
        return "OK"

    def read_angle(self, samples=16):
        """Average several readings of the (still) spindle, in counts."""
        readings = []
        for _ in range(samples):
            high, low = self._xfer(self.bus.read_i2c_block_data, self.REG_RAW_ANGLE, 2)
            readings.append(((high & 0x0F) << 8) | low)
            sleep(0.002)
        offsets = [delta(readings[0], r) for r in readings]
        return (readings[0] + statistics.mean(offsets)) % COUNTS_PER_TURN

    def close(self):
        self.bus.close()


class StallResult:
    """What StallDetector.check() found.

    kind is "ok", "stall" or "sensor" (the encoder couldn't be read). first is
    True on the first stall or sensor result after the reel was last seen
    moving, so a notification can be sent once rather than every frame.
    """

    def __init__(self, kind, message, moved=0.0, total=0.0, first=False):
        self.kind = kind
        self.message = message
        self.moved = moved   # Counts the spindle turned on this advance
        self.total = total   # Counts it turned over the last `frames` advances
        self.first = first
        self.slipping = False   # Reel turning at the drive's speed: film not gripping yet


class StallDetector:
    """Decides, after each frame advance, whether the take-up reel has stopped.

    The magnet sits slightly off-centre, so a reading over- or under-states
    each move depending on the spindle's angle. But the same position always
    gives the same reading, so a stopped reel reads the same however the
    magnet is mounted. The detector adds up the movement over the last
    `frames` advances and calls it a stall when the total is either:
      - below `threshold` counts, which catches a reel held completely still, or
      - below `fraction` of what the reel normally turns in that many frames
        (from the median of the `history` advances before them), which also
        catches a reel that's only creeping or rocking, as when held back by
        a finger, where the counts can add up to more than `threshold`.

    Slipping: the take-up is driven through a slip clutch at a fixed `drive`
    counts per advance (about 60 degrees). At the start of a reel the leader
    doesn't grip the hub, so the reel spins at that speed whatever the film
    does, and no reel sensor can tell a jam then. Once the film grips, the
    reel only turns as fast as film arrives: about 15 degrees per frame at
    an empty hub, falling as the reel fills. So the fraction rule only
    applies once the usual movement is below `slip` times `drive`. Otherwise
    the sudden slowdown when the leader grips would look like a stall.

    In the gripping phase, normal changes stay well above the fraction: the
    off-centre magnet can make a reading as low as 0.4 of the true move, and
    a filling reel slows far too gradually to matter.

    Each advance's movement is measured from the previous reading, never
    across several advances. A nearly empty reel can turn about 100 degrees
    per frame, so a reading three frames back could be more than half a turn
    away and be misread across the wrap.
    """

    MIN_HISTORY = 10   # Advances of history needed before the fraction rule applies

    def __init__(self, encoder, frames=3, threshold=10, fraction=0.15, history=30,
                 drive=683, slip=0.5, log_path=None):
        self.encoder = encoder
        self.frames = frames
        self.threshold = threshold
        self.fraction = fraction
        self.history = history
        self.drive = drive
        self.slip = slip
        self.log_path = log_path
        self.moves = deque(maxlen=history + frames)   # Signed counts per advance
        self.last = None
        self.alerted = False

    def _past(self):
        # Sizes of the moves before the current window, smallest first
        return sorted(abs(m) for m in list(self.moves)[:-self.frames])

    def expected(self):
        """Counts the reel normally turns in `frames` advances, or None if it's
        too early to know."""
        past = self._past()
        if len(past) < self.MIN_HISTORY:
            return None
        return statistics.median(past) * self.frames

    def gripping(self):
        """True once the film has been gripping the reel for most of the
        history. Requiring 75% rather than half keeps the fraction rule off
        while the history still mixes slipping and gripping advances, which
        would put the median somewhere in between."""
        past = self._past()
        if len(past) < self.MIN_HISTORY:
            return False
        return past[int(len(past) * 0.75)] < self.slip * self.drive

    def start(self, frame):
        """Takes the first reading. Returns None, or why the sensor can't be used."""
        self.moves.clear()
        self.last = None
        self.alerted = False
        try:
            status = self.encoder.status()
            if status == "NO MAGNET":
                return "the take-up sensor can't see its magnet"
            self.last = self.encoder.read_angle()
        except EncoderError as e:
            return str(e)
        self._log(frame, self.last, "", "", "", status, "start")
        return None

    def check(self, frame):
        """Call after each advance, once the film has settled. Returns a StallResult."""
        try:
            status = self.encoder.status()
            if status == "NO MAGNET":
                raise EncoderError("the take-up sensor can't see its magnet")
            angle = self.encoder.read_angle()
        except EncoderError as e:
            result = StallResult("sensor", str(e), first=not self.alerted)
            self.alerted = True
            self._log(frame, "", "", "", "", "", "sensor: " + str(e))
            return result

        moved = delta(self.last, angle) if self.last is not None else 0.0
        self.last = angle
        self.moves.append(moved)
        # The take-up reel only turns one way, so noise and rocking cancel out
        # in the sum
        window = list(self.moves)[-self.frames:]
        total = abs(sum(window))
        expected = self.expected()
        slipping_limit = self.slip * self.drive * len(window)
        gripping = self.gripping()
        stalled = len(window) == self.frames and (
            total < self.threshold or (gripping and total < self.fraction * expected))
        if stalled:
            normally = " (normally about {:.0f})".format(expected) if expected else ""
            result = StallResult(
                "stall",
                "The take-up reel has nearly stopped: it turned {:.0f} counts over the last "
                "{} advances{}. The film may be jammed, or it has run out.".format(
                    total, self.frames, normally),
                moved, total, first=not self.alerted)
            self.alerted = True
        else:
            result = StallResult("ok", "", moved, total)
            result.slipping = total >= slipping_limit
            self.alerted = False
        self._log(frame, angle, moved, total, expected, status,
                  "slipping" if result.slipping else result.kind)
        return result

    def _log(self, frame, angle, moved, total, expected, status, kind):
        if not self.log_path:
            return
        def fmt(v):
            return "{:.1f}".format(v) if isinstance(v, float) else v
        try:
            new = not os.path.exists(self.log_path)
            with open(self.log_path, "a", newline="") as f:
                writer = csv.writer(f)
                if new:
                    writer.writerow(["time", "frame", "angle", "moved", "window_total",
                                     "expected", "status", "result"])
                writer.writerow([datetime.now().isoformat(timespec="seconds"), frame,
                                 fmt(angle), fmt(moved), fmt(total),
                                 fmt(expected) if expected is not None else "", status, kind])
        except OSError as e:
            print("Couldn't write the stall log: {}".format(e))


def read_topic():
    """The ntfy topic from ntfy_topic.txt, or None if it's missing or empty."""
    try:
        with open(TOPIC_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _header(text):
    # HTTP headers must be plain ASCII on one line
    return " ".join(text.split()).encode("ascii", "replace").decode("ascii")


def _thumbnail(image_path):
    from PIL import Image
    with Image.open(image_path) as img:
        img = img.convert("RGB")
        img.thumbnail((NOTIFY_IMAGE_SIZE, NOTIFY_IMAGE_SIZE))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=80)
        return out.getvalue()


def notify(title, message, image_path=None, priority="default", tags=""):
    """Sends a push notification through ntfy, with an optional small copy of
    an image. Returns True if it was sent. Never raises, because a failed
    notification mustn't stop or crash the scanner.
    """
    topic = read_topic()
    if not topic:
        print("No notification sent: put the ntfy topic in " + TOPIC_FILE)
        return False
    headers = {"Title": _header(title), "Priority": priority}
    if tags:
        headers["Tags"] = tags
    body = message.encode("utf-8")
    if image_path:
        try:
            body = _thumbnail(image_path)
            headers["Filename"] = _header(os.path.basename(image_path))
            headers["Message"] = _header(message)   # The body is the image now
        except Exception as e:
            print("Couldn't attach {}: {}".format(image_path, e))
    request = urllib.request.Request(NTFY_SERVER + "/" + topic, data=body,
                                     headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return 200 <= response.status < 300
    except Exception as e:
        print("Couldn't send the notification: {}".format(e))
        return False


if __name__ == "__main__":
    image = sys.argv[1] if len(sys.argv) > 1 else None
    if notify("Scanner: test", "Test notification from the film scanner.", image,
              tags="film_projector"):
        print("Sent to topic " + read_topic())
    else:
        sys.exit(1)
